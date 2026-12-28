#!/usr/bin/env python3
"""Private, read-only-source migration pilot and retrospective post-mortem study."""
import argparse
from contextlib import ExitStack
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
# The harnesses this study's pilot samples and requires, fixed when the study was built;
# Pi joined obs's public harnesses later (obs-5cff80) and is outside the study.
STUDY_HARNESSES = ('claude-code', 'codex', 'agy')
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'vendor/ops')]

from obs.harness import activity_runs
from obs.evidence import followups
from obs.index import db
from obs.work import join
from obs.work import names
from obs.work import off_task
from obs.views import apply
from obs.postmortem import eligibility
from obs.postmortem import metadata
from obs.harness import metadata as harness_metadata
from obs.harness import stores
from obs.harness.index import IndexAdapter
from obs import decoder
from obs.decoder.index import IndexClient
from obs.postmortem import filing as client
from obs.state import private, state_directory, write_private
from obs.work import activity
from obs.postmortem import task_profile
from obs.index.backup import copy_index

HOURS = (2, 4, 8, 12, 16)
DAY = 24 * activity.HOUR_MS
MARKER = '.postmortem-calibration.json'


def study_window(as_of_ms):
    end = as_of_ms // DAY * DAY
    return end - 60*DAY, end


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024*1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _read(path):
    return json.loads(Path(path).read_text())


def _code_identity(env):
    files = sorted({*(ROOT / 'src' / 'obs').rglob('*.py'), *apply.VIEWS.glob('*.sql'), Path(__file__).resolve()})
    paths = [p.relative_to(ROOT).as_posix() for p in files]
    return {'commit': client.git(ROOT, ['rev-parse','HEAD'], env, subprocess.run).strip(),
            'dirty': bool(client.git(ROOT, ['status','--porcelain','--',*paths], env, subprocess.run).strip()),
            'files': {name:_sha(ROOT/name) for name in paths}}


def _prepare(source_state, output, mode, env):
    source, out = Path(source_state).resolve(), Path(output).resolve()
    if source == out or source in out.parents or out in source.parents:
        raise ValueError('source and output must be separate, nonoverlapping directories')
    if not (source/'index.sqlite').is_file():
        raise ValueError('source index unavailable')
    marker = out/MARKER
    code = _code_identity(env)
    if out.exists() and any(out.iterdir()):
        if not marker.is_file() or marker.is_symlink():
            raise ValueError('nonempty unrecognized output; preserve it and select a new directory')
        saved = _read(marker)
        if (saved.get('schema') != 1 or saved.get('source_state') != str(source)
                or saved.get('mode') != mode):
            raise ValueError('output belongs to a different study')
        for directory in ('source', 'state'):
            path = out/directory/'index.sqlite'
            if (path.is_symlink() or not path.resolve().is_relative_to(out)
                    or os.path.samefile(source/'index.sqlite', path)):
                raise ValueError('owned index aliases source or leaves output')
        if code['files'] != saved['code']['files']:
            raise ValueError('study code changed; preserve this study and select a new output')
        if _sha(out/'source/index.sqlite') != saved['source_backup_sha256']:
            raise ValueError('frozen source backup changed')
        return out, saved
    fd = state_directory(out)
    os.close(fd)
    previous = os.umask(0o077)
    started = time.perf_counter()
    try:
        copy_index(source, out/'source')
        copy_index(out/'source', out/'state')
    finally:
        os.umask(previous)
    saved = {'schema': 1, 'mode': mode, 'source_state': str(source),
             'source_backup_sha256': _sha(out/'source/index.sqlite'),
             'backup_seconds': time.perf_counter()-started,
             'checkout': str(ROOT), 'code': code}
    write_private(out, MARKER, saved)
    return out, saved


def _table_bytes(conn):
    try:
        return conn.execute("SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name='activity_intervals'").fetchone()[0]
    except sqlite3.OperationalError:
        return None


def _task_projection(conn, env, asof, mode):
    stale = [r[0] for r in conn.execute('SELECT DISTINCT project FROM task_records WHERE evidence_version < ?',
                                        (join.EVIDENCE_VERSION,))]
    if mode == 'pilot' or not stale:
        return {'refreshed_projects': [], 'unknown_projects': [], 'basis': 'frozen indexed topology'}
    refreshed, unknown, roots = [], [], set()
    for prefix in stale:
        try:
            observed = client.collect(env, prefix)
            roots.add(observed['project']['prefix'])
            for key, show in observed['shows'].items():
                record, events, _ = join.task_index_rows(show, asof, show['_checkout'])
                if key in observed['divergent_task_ids']:
                    record['divergent'] = json.dumps(['fresh task copies disagree'])
                db.replace_task(conn, record, events, followups.mentions(show['task']))
            refreshed.append(prefix)
        except (client.Invalid, OSError, ValueError, KeyError, TypeError):
            unknown.append(prefix)
    if refreshed:
        try:
            names.canonicalize(conn, roots, env, names.Stats())
        except names.NamesError:
            raise ValueError('task identity refresh unavailable; preserve the private copy')
    return {'refreshed_projects': refreshed, 'unknown_projects': unknown,
            'basis': 'fresh task records for schema migration; frozen for retrospective study',
            'observed_at_ms': time.time_ns()//1000000}


class InputUnproven(ValueError):
    pass


def _input_path(out, file):
    return out/'inputs'/f"{int(file['file_id'])}.jsonl"


def _verify_input(path, size, expected):
    info = path.lstat()
    private(info, 0o600)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size or _sha(path) != expected:
        raise InputUnproven('frozen_input_changed')


def _freeze_input(out, file):
    target = _input_path(out, file)
    size, expected = file['byte_offset'], file['span_sha256']
    if not file['span_stable'] or not expected or type(size) is not int or size < 0:
        raise InputUnproven('indexed_prefix_unproven')
    directory = state_directory(target.parent)
    temp = '.'+target.name+'.'+uuid.uuid4().hex+'.tmp'
    try:
        if target.exists() or target.is_symlink():
            _verify_input(target, size, expected)
            return target
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
        try:
            digest, remaining = hashlib.sha256(), size
            with os.fdopen(descriptor, 'wb') as dest, open(file['read_path'] or file['path'], 'rb') as source:
                while remaining:
                    chunk = source.read(min(1024*1024, remaining))
                    if not chunk:
                        raise InputUnproven('indexed_prefix_incomplete')
                    dest.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                dest.flush()
                os.fsync(dest.fileno())
            if digest.hexdigest() != expected:
                raise InputUnproven('indexed_prefix_mismatch')
            os.rename(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
        return target
    finally:
        os.close(directory)


def _decoder_roots(env, harness, files):
    """The roots one harness's decoder client is given: its configured roots, plus, for each
    Codex input outside them, the input's parent as a neutral Codex root (the naming rule of
    `decoder.filename_claims`), so the decoder places it as Codex as the native reader did.
    One client per harness keeps a neutral root from placing another harness's file."""
    roots = [{'harness': harness, 'path': str(root)}
             for root in stores.store_roots(env, harnesses=(harness,))[harness]]
    if harness == 'codex':
        for file in files:
            path = Path(file['path'])
            if file['harness'] == harness and not any(path.is_relative_to(root['path']) for root in roots):
                roots.append({'harness': harness, 'path': str(path.parent)})
    return roots


def _migrate(out, env, mode):
    cache = out/'migration.json'
    if cache.exists():
        saved = _read(cache)
        if saved['state_sha256'] != _sha(out/'state/index.sqlite'):
            raise ValueError('migrated study state changed')
        directory = state_directory(out/'inputs')
        os.close(directory)
        for file in saved['files']:
            path = _input_path(out, file)
            if str(path) != file['input_path']:
                raise InputUnproven('frozen_input_changed')
            _verify_input(path, file['bytes'], file['input_sha256'])
        return saved
    phase_started = time.perf_counter()
    conn = db.open_index(out/'state')
    clients = ExitStack()
    clients.callback(conn.close)
    index_clients = {}
    # Closed as a context so a failing decode (a refused placement) stops its decoder and
    # surfaces, rather than waiting for an EOF the abandoned request never sends.
    with clients:
        run = activity.rows(conn, 'SELECT * FROM index_runs ORDER BY started_ms DESC LIMIT 1')
        if not run or not run[0]['complete'] or run[0]['finished_ms'] is None:
            raise ValueError('latest frozen index run must be complete')
        asof = run[0]['finished_ms']
        before = (out/'source/index.sqlite').stat().st_size
        source = sqlite3.connect((out/'source/index.sqlite').as_uri()+'?mode=ro&immutable=1', uri=True)
        try:
            source_schema = source.execute('PRAGMA user_version').fetchone()[0]
            files = activity.rows(source, 'SELECT f.*, COALESCE(SUM(s.active_seconds),0) AS old_active '
                                          'FROM files f LEFT JOIN sessions s USING(file_id) '
                                          'GROUP BY f.file_id ORDER BY f.file_id')
            original_scalars = defaultdict(list)
            for fid,sid,seconds in source.execute('SELECT file_id,session_id,active_seconds FROM sessions ORDER BY session_id'):
                original_scalars[fid].append((sid,seconds))
        finally:
            source.close()
        available = [f for f in files if Path(f['read_path'] or f['path']).is_file() or _input_path(out,f).is_file()]
        available_ids = {f['file_id'] for f in available}
        selected = available
        if mode == 'pilot':
            selected = []
            for harness in sorted(STUDY_HARNESSES):
                candidates = sorted((f for f in available if f['harness'] == harness and f['old_active'] > 0
                                     and f['missing_since_ms'] is None and not f['partial_tail'] and f['span_stable']),
                                    key=lambda f: (f['size'], f['file_id']))
                if candidates:
                    selected.append(candidates[len(candidates)//2])
        unknown = [{'file_id': f['file_id'], 'harness': f['harness'], 'reason': 'input_missing'}
                   for f in files if f['file_id'] not in available_ids]
        measurements, attempted = [], []
        inputs = state_directory(out/'inputs')
        os.close(inputs)
        parent = state_directory(out)
        os.fsync(parent)
        os.close(parent)
        for f in selected:
            prior = original_scalars[f['file_id']]
            counts = {'tick_records': 0, 'eligible_ticks': 0}
            original = activity_runs.tick
            def tick(state, session_id, at_ms, offset):
                last = state.get('activity_runs', {}).get(session_id, {}).get('at_ms')
                counts['tick_records'] += 1
                counts['eligible_ticks'] += int(last is not None and 0 < at_ms-last < 600000)
                return original(state, session_id, at_ms, offset)
            try:
                path = _freeze_input(out, f)
                input_hash = _sha(path)
                activity_runs.tick = tick
                started = time.perf_counter()
                if not index_clients:
                    declarations = harness_metadata.declarations(env, ROOT)
                if f['harness'] not in index_clients:
                    index_clients[f['harness']] = clients.enter_context(IndexClient(
                        env, ROOT, decoder.pinned_revision(ROOT), roots=_decoder_roots(env, f['harness'], selected),
                        harnesses=stores.HARNESSES))
                parsed = db.index_file(conn, f['harness'], Path(f['path']), None,
                    asof, full=True, read_path=path,
                    adapter_factory=lambda source: IndexAdapter(index_clients[f['harness']], source,
                                                                declaration=declarations[f['harness']], harness=f['harness']))
                # Replay's archival missing mark is not the frozen source's availability.
                if parsed.get('replay') == 'reparsed':
                    conn.execute('UPDATE files SET missing_since_ms=?, partial_tail=? WHERE file_id=?',
                                 (f['missing_since_ms'],f['partial_tail'],f['file_id']))
            except (OSError, ValueError) as exc:
                attempted.append({'file_id': f['file_id'], 'harness': f['harness'], 'reason': str(exc) if isinstance(exc,InputUnproven) else type(exc).__name__})
                unknown.append(attempted[-1])
                conn.execute('UPDATE files SET span_stable=0 WHERE file_id=?',(f['file_id'],))
                continue
            finally:
                activity_runs.tick = original
            elapsed = time.perf_counter()-started
            try:
                stable = input_hash == _sha(path)
            except OSError:
                attempted.append({'file_id': f['file_id'], 'harness': f['harness'], 'reason': 'input_missing_after_parse'})
                unknown.append(attempted[-1])
                conn.execute('UPDATE files SET span_stable=0 WHERE file_id=?',(f['file_id'],))
                continue
            input_size = conn.execute('SELECT size FROM files WHERE file_id=?',(f['file_id'],)).fetchone()[0]
            sessions = conn.execute('SELECT session_id, active_seconds FROM sessions WHERE file_id=? ORDER BY session_id',
                                    (f['file_id'],)).fetchall()
            intervals = conn.execute('SELECT session_id, start_ms, end_ms FROM activity_intervals WHERE file_id=?',
                                     (f['file_id'],)).fetchall()
            totals = Counter()
            for sid, start, end in intervals:
                totals[sid] += end-start
            parity = all(abs(seconds*1000-totals[sid]) <= .001 for sid,seconds in sessions)
            same_span = input_size == f['byte_offset'] and input_hash == f['span_sha256']
            old_parity = prior == sessions if same_span else None
            if not stable or not parity or old_parity is False or parsed.get('replay') in ('unverified', 'diverged'):
                unknown.append({'file_id': f['file_id'], 'harness': f['harness'], 'reason': 'input_or_clock_unproven'})
                conn.execute('UPDATE files SET span_stable=0 WHERE file_id=?',(f['file_id'],))
            measurements.append({'file_id': f['file_id'], 'harness': f['harness'], 'input_path': str(path),
                'input_sha256': input_hash, 'logical_source_path': f['path'], 'bytes': input_size, **counts,
                'extraction':'reparsed',
                'compact_rows': len(intervals), 'parse_seconds': elapsed, 'scalar_parity': parity,
                'old_scalar_parity': old_parity, 'old_scalar_comparison': 'verified_indexed_prefix' if same_span else 'unproven_indexed_prefix',
                'stable_during_parse': stable, 'parse': parsed})
        for f in files:
            if f['file_id'] not in available_ids:
                conn.execute('UPDATE files SET missing_since_ms=COALESCE(missing_since_ms,?) WHERE file_id=?',
                             (asof, f['file_id']))
        if mode == 'calibrate' and source_schema == db.CURRENT_SCHEMA:
            task_projection = {'refreshed_projects':[], 'unknown_projects':[
                r[0] for r in conn.execute('SELECT DISTINCT project FROM task_records WHERE evidence_version < ? ORDER BY project',
                                          (join.EVIDENCE_VERSION,))],
                'basis':'frozen current-schema rows/events; unknown_projects lists stale task evidence; no live refresh'}
        else:
            task_projection = _task_projection(conn, env, asof, mode)
        reused_count = sum(f['extraction'] != 'reparsed' for f in measurements)
        reparse_seconds = sum(f['parse_seconds'] for f in measurements)
        after = conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
        measured = {'files': measurements, 'unknown_sources': unknown, 'task_projection': task_projection,
                    'scalar_parity': all(f['scalar_parity'] for f in measurements),
                    'database_bytes_before': before, 'database_bytes_after': after,
                    'database_bytes_added': after-before, 'activity_table_bytes': _table_bytes(conn),
                    'source_schema':source_schema, 'reused_activity_files':reused_count,
                    'reparsed_files':len(measurements)-reused_count, 'input_population':len(selected),
                    # Selected inputs whose freeze, parse or post-parse check raised: unknown
                    # sources like inputs missing up front, never reused.
                    'unknown_inputs':attempted, 'unknown_input_count':len(attempted),
                    'parse_seconds':None if not measurements else reparse_seconds,
                    'measured_reparse_seconds':reparse_seconds,
                    'available_input_files': len(available), 'available_input_bytes': sum(f['byte_offset'] for f in available),
                    'selected_input_bytes': sum(f['bytes'] for f in measurements)}
    measured['wall_seconds'] = time.perf_counter()-phase_started
    measured['state_sha256'] = _sha(out/'state/index.sqlite')
    write_private(out, 'migration.json', measured)
    return measured


def _assert_reparsed(migration):
    """Revision 2 rebuilds every selected input with its own extractor (see docs/postmortems.md): each one is reparsed or recorded as an unknown input with
    its reason. A migration that reused activity, or accounts for fewer or more inputs than
    it selected, refuses before attribution."""
    population, unknown = migration.get('input_population'), migration.get('unknown_inputs')
    if (migration.get('reused_activity_files') != 0 or type(population) is not int
            or not isinstance(unknown, list) or migration.get('unknown_input_count') != len(unknown)
            or migration.get('reparsed_files', 0) + len(unknown) != population):
        raise ValueError(f"migration must reparse every input: reused {migration.get('reused_activity_files')}, "
                         f"reparsed {migration.get('reparsed_files')} and unknown "
                         f"{migration.get('unknown_input_count')} of {population}")


RESOLVER_MAP = 'resolver-map.json'
MAP_REFUSED = 'frozen resolver map missing or mismatched'


def _resolver_map(out, marker, snapshot, env):
    """The study's frozen resolver answers: written once,
    from a fresh `names.resolve` over every call candidate input, with the registry
    fingerprint, the home `~` candidates expand against and the resolver's warnings (a stale
    link or missing root can turn answers unregistered); the marker records its SHA-256.
    Every later run reads only this map. Returns (map, sha256)."""
    path = out/RESOLVER_MAP
    calls = [call for found in snapshot['calls'].values() for call in found]
    if 'resolver_map_sha256' not in marker:
        if path.exists() or path.is_symlink():
            raise ValueError(MAP_REFUSED)
        if 'HOME' not in env:
            raise ValueError('call targets need HOME to expand home-anchored candidates')
        registry = names.fingerprint(env)
        try:
            results, warnings = names.resolve(off_task.inputs(calls, env['HOME']), env)
        except names.NamesError as exc:
            raise ValueError(f'call targets unresolvable: {exc}') from exc
        if names.fingerprint(env) != registry:
            raise ValueError('registry changed while resolving the frozen map')
        write_private(out, RESOLVER_MAP, {'schema':1,'registry_fingerprint':registry,
                                          'home':env['HOME'],'results':results,'warnings':warnings})
        marker['resolver_map_sha256'] = _sha(path)
        write_private(out, MARKER, marker)
    if path.is_symlink() or not path.is_file() or _sha(path) != marker['resolver_map_sha256']:
        raise ValueError(MAP_REFUSED)
    try:
        saved = _read(path)
        valid = (isinstance(saved, dict)
                 and set(saved) == {'schema','registry_fingerprint','home','results','warnings'}
                 and saved['schema'] == 1 and isinstance(saved['registry_fingerprint'], str)
                 and isinstance(saved['warnings'], list) and all(isinstance(w, str) for w in saved['warnings'])
                 and isinstance(saved['home'], str) and isinstance(saved['results'], dict)
                 and all(isinstance(v, dict) and v.get('input') == k for k,v in saved['results'].items())
                 and off_task.inputs(calls, saved['home']) <= set(saved['results']))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(MAP_REFUSED)
    return saved, marker['resolver_map_sha256']


def _baseline(path, expected):
    """Revision 1's results (the frozen study's calibration-results.json.gz: its method
    window, five comparisons' would-file rows and audited sample), verified by SHA-256
    before it is read."""
    if _sha(path) != expected:
        raise ValueError('baseline sha256 mismatch')
    try:
        with gzip.open(path, 'rt') as handle:
            data = json.load(handle)
        comparisons, selected = data['comparisons'], data['sample']['selected']
        window = data['method']['window']
        keys = {r['candidate_key'] for c in comparisons for r in c['would_file']}
        valid = (isinstance(window, dict) and [c['threshold_hours'] for c in comparisons] == list(HOURS)
                 and all(isinstance(r['task_id'], str) and type(r['as_of_ms']) is int
                         and type(r['activation_cutoff_ms']) is int and isinstance(r['task_ids'], list)
                         and r['threshold_hours'] == c['threshold_hours']
                         and type(r['eligible_activity_hours']) in (int, float)
                         for c in comparisons for r in c['would_file'])
                 and isinstance(selected, list) and all(r['candidate_key'] in keys for r in selected))
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('baseline malformed') from exc
    if not valid:
        raise ValueError('baseline malformed')
    return data


def _covered(rows):
    """Filings as the obs-postmortem/1 investigations that mask their scopes."""
    return [{'id': f'sim-{n:06x}', 'source': metadata.SOURCE+r['task_id'],
             'body': '```obs-postmortem/1\n'+json.dumps({
                 'source_task_id': r['task_id'], 'covered_task_ids': r['task_ids'],
                 **{k:r[k] for k in ('activation_cutoff_ms','as_of_ms','threshold_hours')},
                 'method_version': metadata.METHOD_VERSION})+'\n```'}
            for n,r in enumerate(rows)]


def _unknown_share(snapshot, rows):
    """Calls with unknown targets as a share of the calls in each row's sessions between
    its cutoff and filing hour, each call counted once; None without calls."""
    seen = {}
    for row in rows:
        for session in row['per_session']:
            key = session['session_key']
            for call in snapshot['calls'][key]:
                if row['activation_cutoff_ms'] <= call['at_ms'] < row['as_of_ms']:
                    seen[(key, call['record_offset'], call['seq'])] = off_task.targets(
                        call, snapshot['resolutions'], snapshot['home']) is None
    return sum(seen.values())/len(seen) if seen else None


REVISION_BASIS = ("revision 2 decides each revision-1 filing at its filing hour under the coverage "
                  "revision 1 applied there (its earlier filings and same-hour descendants); "
                  "unknown_tasks lists revision 1's would-file tasks whose revision-2 state is unknown; "
                  "retained_eligible_share and off_task_hours sum over the other revision-1 would-file "
                  "tasks, off_task_hours as the off-task time removed from each one's eligible clock (after "
                  "its cutoff, outside its masks), and unknown_target_share counts their sessions' calls "
                  "from the cutoff to each filing hour")


def _revise(snapshot, attributed, baseline, comparisons, window):
    if baseline['method']['window'] != window:
        raise ValueError('baseline window differs from this study window')
    tasks = snapshot['tasks']
    if any(r['task_id'] not in tasks for c in baseline['comparisons'] for r in c['would_file']):
        raise ValueError('baseline filings name tasks outside the frozen topology')
    cutoffs = {r['project']: window['cutoff_ms'] for r in tasks.values()}
    prepared = eligibility.prepare(snapshot, attributed, set(cutoffs))
    paths = prepared[0]
    rows, decided = [], {}
    for old, new in zip(baseline['comparisons'], comparisons, strict=True):
        filed, revised = old['would_file'], []
        for r in filed:
            bound = r['as_of_ms']
            masks = [s for s in filed if s['as_of_ms'] < bound or (
                s['as_of_ms'] == bound and s['task_id'] != r['task_id'] and r['task_id'] in paths[s['task_id']])]
            result = eligibility.decide_prepared(snapshot, attributed, old['threshold_hours'], cutoffs,
                                                 _covered(masks), bound, prepared, bound)
            row = next(d for d in result['decisions'] if d['task_id'] == r['task_id'])
            decided[r['candidate_key']] = (r, row)
            revised.append(row)
        before = {r['task_id'] for r in filed}
        after = {r['task_id'] for r in new['would_file']}
        known = [(r, row) for r, row in zip(filed, revised) if row['state'] != 'unknown']
        denominator = sum(r['eligible_activity_hours'] for r, _ in known)
        rows.append({'threshold_hours': old['threshold_hours'], 'revision1_filings': len(filed),
                     'revision2_filings': len(new['would_file']),
                     'dropped': sorted(before-after), 'added': sorted(after-before),
                     'unknown_tasks': sorted({row['task_id'] for row in revised if row['state'] == 'unknown'}),
                     'retained_eligible_share': (sum(row['eligible_activity_hours'] for _, row in known)/denominator
                                                 if denominator else None),
                     'off_task_hours': sum(row['eligible_off_task_hours'] for _, row in known),
                     'unknown_target_share': _unknown_share(snapshot, [row for _, row in known])})
    return rows, decided


def _revision_comparison(out, identity, baseline, conn, snapshot, attributed, comparisons, window, *, declarations):
    """Revision 1 against revision 2 per H, and each revision-1 sampled case under
    revision 2, cached and verified like the comparisons."""
    path = out/'revision-comparison.json'
    data, digest = baseline
    if path.exists():
        saved = _read(path)
        if (not isinstance(saved, dict) or saved.get('schema') != 1 or saved.get('study_sha256') != identity
                or saved.get('baseline_sha256') != digest
                or saved.get('revision_comparison_sha256') != _digest(saved.get('revision_comparison'))):
            raise ValueError('invalid frozen revision comparison cache')
        return saved['revision_comparison']
    rows, decided = _revise(snapshot, attributed, data, comparisons, window)
    cases = []
    for sampled in data['sample']['selected']:
        old, row = decided[sampled['candidate_key']]
        profile = _profile_at(conn, snapshot, row, declarations=declarations)
        cases.append({'candidate_key': sampled['candidate_key'], 'task_id': row['task_id'],
                      'as_of_ms': row['as_of_ms'], 'threshold_hours': row['threshold_hours'],
                      'revision1_eligible_hours': old['eligible_activity_hours'],
                      'eligible_activity_hours': row['eligible_activity_hours'],
                      'state': row['state'], 'threshold_crossed_ms': row['threshold_crossed_ms'],
                      'off_task_stretches': profile['off_task_stretches']})
    result = {'baseline_sha256': digest, 'basis': REVISION_BASIS, 'rows': rows, 'cases': cases}
    write_private(out, 'revision-comparison.json', {'schema':1,'study_sha256':identity,
        'baseline_sha256':digest,'revision_comparison':result,'revision_comparison_sha256':_digest(result)})
    return _read(path)['revision_comparison']


def _strata(row):
    return {('project', row['project']), ('kind', row['kind']),
            *(('harness', h) for h in row['harnesses'])}


def select_sample(candidates):
    rows = sorted(candidates, key=lambda r: r['candidate_key'])
    if len(rows) <= 20:
        selected = rows
    else:
        selected = sorted((r for r in rows if r['longest_still_open_ms'] > 0),
                          key=lambda r: (-r['longest_still_open_ms'], r['candidate_key']))[:3]
        have = set().union(*(_strata(r) for r in selected)) if selected else set()
        remaining = [r for r in rows if r not in selected]
        while remaining and (len(selected) < 20 or any(_strata(r)-have for r in remaining)):
            choice = min(remaining, key=lambda r: (-len(_strata(r)-have), r['candidate_key']))
            selected.append(choice)
            have.update(_strata(choice))
            remaining.remove(choice)
        selected.sort(key=lambda r: r['candidate_key'])
    all_strata = set().union(*(_strata(r) for r in rows)) if rows else set()
    represented = set().union(*(_strata(r) for r in selected)) if selected else set()
    return {'selected': selected, 'population_count': len(rows), 'unsampled_count': len(rows)-len(selected),
            'unrepresented_strata': sorted(all_strata-represented),
            'method': 'all through 20; otherwise longest three open windows, then new marginal strata, then canonical id; at least 20'}


# Revision 2's window fields; an unknown-target share of
# None is shown: the window has no calls.
REVISION_2_FIELDS = ('off_task_hours', 'longest_without_own_call_hours', 'unknown_target_share')


def diagnostic_visible(profile):
    return bool(profile['source_anchors']['total'] and profile['windows'] and all(
        (w['source_anchors']['total'] or (w.get('empty') is True and w['attributed_hours'] == 0))
        and 'longest_gap' in w and 'attributed_hours' in w
        and all(field in w for field in REVISION_2_FIELDS)
        and (w.get('last_task_event') is not None or w.get('missing_event_evidence') is True)
        and w['evaluation_bound_ms'] >= w['open_ms'] for w in profile['windows']))


def assess(selected, records, *, named_checks=()):
    if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
        raise ValueError('audit records must be objects')
    observed = defaultdict(list)
    for row in records:
        observed[row.get('candidate_key')].append(row)
    attribution, burden, cases = Counter(), Counter(), []
    for row in selected:
        found = observed[row['candidate_key']]
        valid = (len(found) == 1 and row.get('anchors_available', True)
                 and all(found[0].get(k) == row[k] for k in ('task_id', 'as_of_ms', 'source_anchors'))
                 and found[0].get('attribution') in ('confirmed', 'leakage', 'unresolved')
                 and found[0].get('investigation') in ('warranted', 'normal', 'uncertain')
                 and isinstance(found[0].get('evidence'), str) and found[0]['evidence'].strip())
        attribution[found[0]['attribution'] if valid else 'unresolved'] += 1
        burden[found[0]['investigation'] if valid else 'uncertain'] += 1
        cases.append({'candidate_key':row['candidate_key'], 'binding':'validated' if valid else 'unresolved',
                      'attribution':found[0]['attribution'] if valid else 'unresolved',
                      'investigation':found[0]['investigation'] if valid else 'uncertain'})
    state = ('unvalidated' if not selected else 'blocked_attribution'
             if attribution['leakage'] or attribution['unresolved'] else 'ready_for_human_review')
    return {'state': state, 'confirmed_attribution_count': attribution['confirmed'],
            'false_positive_attribution_count': attribution['leakage'],
            'unresolved_attribution_count': attribution['unresolved'],
            'warranted_investigation_count': burden['warranted'],
            'expected_normal_duration_count': burden['normal'], 'uncertain_burden_count': burden['uncertain'],
            'cases':cases, 'attribution_basis':'analyst judgments; tool checks snapshot/candidate/source binding',
            'named_checks': list(named_checks), 'meaning': 'named synthetic visibility never exempts a real sample member'}


def _candidate(row, snapshot):
    tasks = snapshot['tasks']
    key = row['task_id']
    root = key
    for parent in activity.lineage(tasks, key, 'parent')[0][1:]:
        if tasks[parent]['lane'] or tasks[parent]['process'] != 'planned':
            break
        root = parent
    bound = row['as_of_ms']
    open_ms = max((bound-w['open_ms'] for w in snapshot['windows']
                   if w['task_id'] in row['task_ids'] and w['basis'] == 'window'
                   and w['open_ms'] < bound
                   and (w['close_ms'] is None or w['close_ms'] > bound)), default=0)
    return {**row, 'candidate_key': f"{key}@{row['as_of_ms']}:H{row['threshold_hours']}", 'effort_tree_id': root,
            'harnesses': sorted({s['session_key'].split(':',1)[0] for s in row['per_session']}),
            'kind': 'leaf' if len(row['task_ids']) == 1 else 'planned_parent',
            'size': tasks[key]['size'], 'complexity': tasks[key]['complexity'],
            'longest_still_open_ms': open_ms}


def _compare(snapshot, attributed, hours, cutoff, until):
    simulated = eligibility.simulate(snapshot, attributed, hours, cutoff, until)
    rows = [_candidate(r, snapshot) for r in simulated['would_file']]
    final = eligibility.decide({**snapshot,'as_of_ms':until}, attributed,hours=hours,
        cutoffs={r['project']:cutoff for r in snapshot['tasks'].values()}, investigations=_covered(rows),
        observation_hour_ms=until)
    filed = {r['task_id'] for r in rows}
    suppressed = [r for r in final['decisions'] if r['task_id'] not in filed
                  and r['state'] in ('covered','below_limit') and r['initial_eligible_activity_hours'] > hours]
    weeks = Counter()
    coverage = {k: Counter() for k in ('harness','kind','project','size','complexity')}
    for row in rows:
        day = datetime.fromtimestamp(row['as_of_ms']/1000,timezone.utc).date()
        weeks[(row['project'], (day-timedelta(days=day.weekday())).isoformat())] += 1
        for harness in row['harnesses']:
            coverage['harness'][harness] += 1
        for field in ('kind','project','size','complexity'):
            coverage[field][row[field] or 'unassessed'] += 1
    return {**simulated, 'would_file': rows, 'suppressed': suppressed,
            'total_qualifying_tasks': len(rows), 'distinct_effort_trees': len({r['effort_tree_id'] for r in rows}),
            'per_project_week': [{'project':p,'week_start_utc':w,'count':n} for (p,w),n in sorted(weeks.items())],
            'coverage': {k:dict(v) for k,v in coverage.items()}}


def _comparisons(out, identity, map_sha256, snapshot, attributed, cutoff, until):
    path = out/'comparisons.json'
    rows = []
    if path.exists():
        saved = _read(path)
        rows = saved.get('comparisons') if isinstance(saved, dict) else None
        if (not isinstance(rows, list) or saved.get('schema') != 1
                or saved.get('study_sha256') != identity or saved.get('resolver_map_sha256') != map_sha256
                or any(not isinstance(r,dict) for r in rows)
                or [r.get('threshold_hours') for r in rows] != list(HOURS[:len(rows)])
                or len(rows) > len(HOURS) or saved.get('comparisons_sha256') != _digest(rows)):
            raise ValueError('invalid frozen comparison cache')
    for hours in HOURS[len(rows):]:
        rows.append(_compare(snapshot, attributed, hours, cutoff, until))
        write_private(out, 'comparisons.json', {'schema':1,'study_sha256':identity,
            'resolver_map_sha256':map_sha256,'comparisons':rows,'comparisons_sha256':_digest(rows)})
    return rows


def _profile_at(conn, snapshot, row, *, declarations):
    frozen = {k:v for k,v in snapshot.items() if k not in ('attributed','profile_evidence')}
    frozen['as_of_ms'] = row['as_of_ms']
    return task_profile.assemble(conn, row['task_id'], snapshot=frozen, declarations=declarations)


def _study(source_state, output, env, mode, baseline=None):
    declarations = harness_metadata.declarations(env, Path(__file__).resolve().parents[1])
    call_started = time.perf_counter()
    out, marker = _prepare(source_state, output, mode, env)
    migration = _migrate(out, env, mode)
    _assert_reparsed(migration)
    started = time.perf_counter()
    conn = db.open_index_readonly(out/'state')
    try:
        with db.read_snapshot(conn):
            apply.apply_views(conn, any_status=True, declarations=declarations)
            snapshot = activity.load(conn)
            conn.execute('UPDATE report_params SET now_ms=?',(snapshot['as_of_ms'],))
            resolver_map, map_sha256 = _resolver_map(out, marker, snapshot, env)
            # Classification reads only the frozen map, expanding `~` against its home.
            activity.resolve_calls(snapshot, conn, {'HOME': resolver_map['home']},
                                   frozen=resolver_map['results'],
                                   fingerprint=resolver_map['registry_fingerprint'])
            attributed = activity.attribute(snapshot)
            snapshot['attributed'] = attributed
            with apply.frozen_turn_owners(conn, declarations=declarations):
                profile = (task_profile.assemble(conn,next(iter(snapshot['tasks'])),snapshot=snapshot, declarations=declarations)
                           if snapshot['tasks'] else None)
                report_seconds = time.perf_counter()-started
                cutoff, until = study_window(snapshot['as_of_ms'])
                method = {'schema':1,'method_version':metadata.METHOD_VERSION,'retrospective':True,'topology':'frozen_snapshot',
                    'index_run':snapshot['index_run'],'as_of_ms':snapshot['as_of_ms'],
                    'window':{'cutoff_ms':cutoff,'until_ms':until},'threshold_candidates':list(HOURS),
                    'code':marker['code'],
                    'source_backup_sha256':marker['source_backup_sha256'],
                    'source_state':marker['source_state'],
                    'activity_evidence':{k:migration[k] for k in (
                        'source_schema','reused_activity_files','reparsed_files')},
                    'state_sha256':migration['state_sha256'],'task_projection':migration['task_projection'],
                    'clock':'recorded gaps strictly between zero and 600000 ms; not verified productive time',
                    'inputs':'verified indexed byte prefixes; original missing/partial readiness retained',
                    'effort_tree':'source and consecutive planned non-lane ancestors',
                    'commands':{'pilot':f'python3 {ROOT}/scripts/postmortem_calibrate.py --source-state {Path(source_state).resolve()} --output {out} --pilot',
                                'calibrate':f'python3 {ROOT}/scripts/postmortem_calibrate.py --source-state {Path(source_state).resolve()} --output {out} --calibrate'
                                             ' --baseline <calibration-results.json.gz> --baseline-sha256 <sha256>'}}
                identity = _digest({'method':method,'inputs':migration['files'],'resolver_map_sha256':map_sha256})
                payload = {'schema':1,'mode':mode,'method':method,'study_sha256':identity,
                    'resolver_map':{'sha256':map_sha256,'registry_fingerprint':resolver_map['registry_fingerprint'],
                                    'inputs':len(resolver_map['results']),'warnings':resolver_map['warnings']},
                    'migration':{**migration,'report_seconds':report_seconds,'backup_seconds':marker['backup_seconds']},
                    'population':{'tasks':len(snapshot['tasks']),'sessions':len(snapshot['sessions']),
                                  'coverage':snapshot['coverage']},'activation_approved':False}
                if mode == 'pilot':
                    payload['complete'] = (migration['scalar_parity']
                        and {f['harness'] for f in migration['files']} == set(STUDY_HARNESSES)
                        and all(f['eligible_ticks'] and f['stable_during_parse'] for f in migration['files']))
                    payload['profile_verdict'] = {'available':profile is not None,
                        'measurement_availability':profile['measurement_availability'] if profile else 'no_tasks'}
                else:
                    payload['comparisons'] = _comparisons(out,identity,map_sha256,snapshot,attributed,cutoff,until)
                    payload['revision_comparison'] = _revision_comparison(out,identity,baseline,conn,snapshot,
                        attributed,payload['comparisons'],method['window'], declarations=declarations)
                    audit_path = out/'audit.json'
                    audit = _read(audit_path) if audit_path.exists() else None
                    payload['sample'] = {'selected':[],'population_count':0,'unsampled_count':0}
                    payload['verdict'] = {'state':'awaiting_analyst_threshold'}
                    payload['provisional_hours'] = None
                    if audit is not None:
                        if (audit.get('schema') != 1 or audit.get('study_sha256') != identity
                                or type(audit.get('threshold_hours')) not in (int,float)
                                or audit['threshold_hours'] not in HOURS
                                or not isinstance(audit.get('records'),list)
                                or not isinstance(audit.get('named_checks'),list)):
                            raise ValueError('audit must match this frozen study and one candidate H')
                        hours = audit['threshold_hours']
                        candidates = next(c['would_file'] for c in payload['comparisons'] if c['threshold_hours']==hours)
                        selection = select_sample(candidates)
                        for row in selection['selected']:
                            p = _profile_at(conn,snapshot,row, declarations=declarations)
                            row['profile'] = p
                            row['source_anchors'] = row['eligible_source_anchors']['rows']
                            row['source_anchor_basis'] = 'residual ordinary activity after cutoff and coverage'
                            row['profile_anchor_basis'] = 'lifetime context through simulated filing time'
                            files = {f['file_id']:f for f in migration['files']}
                            row['anchors_available'] = bool(row['source_anchors']) and all(
                                a['file_id'] in files and Path(files[a['file_id']]['input_path']).is_file()
                                for a in row['source_anchors'])
                            row['diagnostic_visible'] = diagnostic_visible(p)
                        payload.update(provisional_hours=hours, sample=selection, audit=audit,
                            verdict=assess(selection['selected'],audit['records'],named_checks=audit['named_checks']))
                    payload['complete'] = migration['scalar_parity']
    finally:
        conn.close()
    payload['elapsed_report_seconds'] = time.perf_counter()-started
    payload['evaluation_wall_seconds'] = time.perf_counter()-call_started
    write_private(out, mode+'.json', payload)
    return payload


def pilot(source_state, output, env):
    return _study(source_state, output, env, 'pilot')


def calibrate(source_state, output, env, baseline, baseline_sha256):
    """The re-audit against revision 1's results, whose SHA-256 is verified before any work."""
    data = _baseline(baseline, baseline_sha256)
    return _study(source_state, output, env, 'calibrate', baseline=(data, baseline_sha256))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-state',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--pilot',action='store_true')
    mode.add_argument('--calibrate',action='store_true')
    parser.add_argument('--baseline',type=Path,help="revision 1's calibration-results.json.gz (with --calibrate)")
    parser.add_argument('--baseline-sha256',help="the baseline's expected SHA-256 (with --calibrate)")
    args = parser.parse_args(argv)
    given = (args.baseline is not None, args.baseline_sha256 is not None)
    if args.calibrate and not all(given):
        parser.error('--calibrate requires --baseline and --baseline-sha256')
    if args.pilot and any(given):
        parser.error('--pilot takes no baseline')
    try:
        if args.pilot:
            result = pilot(args.source_state,args.output,dict(os.environ))
        else:
            result = calibrate(args.source_state,args.output,dict(os.environ),args.baseline,args.baseline_sha256)
    except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
        print(json.dumps({'error':type(exc).__name__,'detail':str(exc)}),file=sys.stderr)
        return 1
    print(json.dumps(result,sort_keys=True,allow_nan=False))
    return 0 if result['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
