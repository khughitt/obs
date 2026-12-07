"""Fresh-process application worker; select the frozen package before importing obs."""
from contextlib import contextmanager
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import sqlite3
import sys
import subprocess
import tempfile
import time
from unittest.mock import patch

# The harness population the frozen cutover and index-window pilots were recorded over
# (pilots.index_window.WINDOW_HARNESSES). Kept here because the worker imports `obs` from
# a frozen build that may predate that constant; Pi joined obs's public harnesses later
# (obs-5cff80) and stays outside these pilots.
WINDOW_HARNESSES = ('claude-code', 'codex', 'agy')


def _bind(now_ms, hostname):
    observed = {'now_ms': now_ms, 'hostname': hostname, 'time_reads': 0, 'host_reads': 0}
    def seconds():
        observed['time_reads'] += 1
        return now_ms / 1000
    def nanoseconds():
        observed['time_reads'] += 1
        return now_ms * 1_000_000
    def host():
        observed['host_reads'] += 1
        return hostname
    original = os.uname()
    time.time, time.time_ns = seconds, nanoseconds
    socket.gethostname = host
    os.uname = lambda: os.uname_result((original.sysname, host(), original.release,
                                       original.version, original.machine))
    original_datetime = datetime.datetime
    class FixedDateTime(original_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(seconds(), tz)
    datetime.datetime = FixedDateTime
    return observed


def _read(entry):
    if entry is None:
        return None
    raw = Path(entry['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry['sha256']:
        raise ValueError('frozen dependency changed')
    return raw


def _reset_run_log(state, now_ms):
    """Preserve/reset only the excluded operational row for the fixed scratch clock."""
    conn = sqlite3.connect(Path(state) / 'index.sqlite')
    try:
        before = conn.execute('SELECT started_ms,finished_ms,complete FROM index_runs '
                              'WHERE started_ms=?', (now_ms,)).fetchall()
        conn.execute('DELETE FROM index_runs WHERE started_ms=?', (now_ms,))
        conn.commit()
        return [list(row) for row in before]
    finally:
        conn.close()


@contextmanager
def _dependencies(data):
    """Only replace dependency reads. Original logical names and algorithms remain intact."""
    from obs.work import names, registry, task_records
    from obs.harness import stores
    roots = {prefix: Path(path) for prefix, path in data['registry_roots'].items()}
    records, configs = data['records'], data['configs']
    links, removed = data['links'], data['removed']
    original_fingerprint = names.fingerprint
    original_worktrees = stores.worktrees
    original_is_file, original_read = Path.is_file, Path.read_bytes
    registry_file = str(Path(data['registry']['path']))

    def registry_roots(env):
        _read(data['registry'])
        return dict(roots)

    def record_bytes(home, task_id):
        key = str(Path(home) / 'tasks' / (task_id + '.md'))
        if key not in records:
            raise ValueError('undeclared frozen record read: ' + key)
        return _read(records[key])

    def fingerprint(env):
        # Restrict the original fingerprint's two config-file operations, not Path globally
        # for the pipeline. Registry bytes and logical link observations are unchanged.
        def is_file(path):
            key = str(path)
            if key == registry_file:
                return original_is_file(path)
            if key not in configs:
                raise ValueError('undeclared frozen config observation: ' + key)
            return configs[key] is not None
        def read_bytes(path):
            key = str(path)
            if key == registry_file:
                return original_read(path)
            if key not in configs or configs[key] is None:
                raise ValueError('undeclared frozen config read: ' + key)
            entry = configs[key]
            raw = original_read(Path(entry['path']))
            if hashlib.sha256(raw).hexdigest() != entry['sha256']:
                raise ValueError('frozen config changed')
            return raw
        with patch.object(Path, 'is_file', is_file), patch.object(Path, 'read_bytes', read_bytes):
            return original_fingerprint(env)

    def link_target(directory):
        key = str(directory)
        if key not in links:
            raise ValueError('undeclared frozen link observation: ' + key)
        return links[key]

    def is_removed(checkout):
        key = str(checkout)
        if key not in removed:
            raise ValueError('undeclared frozen checkout observation: ' + key)
        return removed[key]

    def worktrees(roots):
        def resolve(path, strict=False):
            key = str(path)
            if key not in data['resolved_paths']:
                raise ValueError('undeclared frozen worktree resolution: ' + key)
            return Path(data['resolved_paths'][key])
        def exists(path):
            key = str(path.parent)
            if path.name != '.git' or key not in removed:
                raise ValueError('undeclared frozen worktree observation: ' + str(path))
            return not removed[key]
        with patch.object(Path, 'resolve', resolve), patch.object(Path, 'exists', exists):
            return original_worktrees(roots)

    with patch.object(registry, 'registry', registry_roots), \
         patch.object(task_records, 'record_bytes', record_bytes), \
         patch.object(task_records, 'removed', is_removed), \
         patch.object(stores, 'worktrees', worktrees), \
         patch.object(names, '_link_target', link_target), \
         patch.object(names, 'fingerprint', fingerprint):
        yield


# Runs inside the stock old command process; no native data or checkpoint is read.
_PRESENCE_BOOTSTRAP = r"""
import hashlib, json, runpy, sys
from pathlib import Path
import harness_evidence
from harness_evidence import index_events, index_stream
journal, root, revision = sys.argv[1:4]
sys.argv = ['harness_evidence', 'decode']
root = Path(root).resolve()
def source_guard():
    for name, module in tuple(sys.modules.items()):
        if name == 'harness_evidence' or name.startswith('harness_evidence.'):
            if not Path(module.__file__).resolve().is_relative_to(root / 'harness_evidence'):
                raise ValueError('mixed old presence producer package')
    if harness_evidence.revision() != revision:
        raise ValueError('wrong old presence producer revision')
def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()
with open(journal, 'a', encoding='utf-8') as output:
    def write(value):
        output.write(json.dumps(value, sort_keys=True, allow_nan=False) + '\n')
        output.flush()
    original_objects, original_applied = index_stream.objects, index_events.applied
    current = None
    def applied(state, session, day, site, inputs):
        result = original_applied(state, session, day, site, inputs)
        if site == 'usage':
            if current is None:
                raise ValueError('old presence outside file framing')
            write({**current, 'object': 'applied', 'session_id': session,
                   'day': day, 'site': site, 'inputs': inputs})
        return result
    def objects(request, envelope):
        global current
        source_guard()
        write({'object': 'request', 'request': request['id'], 'root': str(root),
               'decoder': envelope['decoder'], 'sha256': digest(request)})
        try:
            for value in original_objects(request, envelope):
                kind = value['object']
                if kind == 'file_start':
                    if current is not None:
                        raise ValueError('overlapping old presence files')
                    current = {key: value[key] for key in ('request', 'file', 'path')}
                    write({**current, 'object': kind})
                elif kind == 'file_end':
                    write({**current, 'object': kind, 'status': value['status'],
                           'restart': value['restart'] is not None})
                    current = None
                elif kind == 'request_end':
                    source_guard()
                    write({key: value[key] for key in ('object', 'request', 'files')})
                yield value
        finally:
            current = None
    index_events.applied, index_stream.objects = applied, objects
    runpy.run_module('harness_evidence', run_name='__main__', alter_sys=True)
"""


def _presence_request(records, client, source, request_id, sent):
    """Bind a completed side-channel request to its unchanged public client call.

    `sent` is the file list `events` itself put on the wire: the client owns what it strips
    from the caller's source (such as the expected `harness`), and nothing else may differ."""
    if (len(sent) != 1 or sent[0].get('path') != source['path']
            or any(key not in source or source[key] != value for key, value in sent[0].items())):
        raise ValueError('old presence request/source framing differs')
    request = {'id': request_id, 'files': sent, 'roots': client.roots,
               'extract': 'index', 'cross_file': False, 'raw': False, 'text': True}
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, allow_nan=False).encode()).hexdigest()
    prefix = {'request': request_id, 'file': 0, 'path': source['path']}
    expected = {'object': 'request', 'request': request_id, 'root': str(client.root.resolve()),
                'decoder': {'revision': client.commit, 'version': client.version}, 'sha256': digest}
    if (len(records) < 4 or records[0] != expected
            or records[1] != {**prefix, 'object': 'file_start'}
            or records[-1] != {'object': 'request_end', 'request': request_id, 'files': 1}
            or records[-2].keys() != (prefix.keys() | {'object', 'status', 'restart'})
            or any(records[-2].get(key) != value for key, value in prefix.items())
            or records[-2].get('object') != 'file_end' or records[-2].get('status') != 'ok'
            or type(records[-2].get('restart')) is not bool):
        raise ValueError('old presence request/source framing differs')
    usage = []
    for row in records[2:-2]:
        if (row.keys() != (prefix.keys() | {'object', 'session_id', 'day', 'site', 'inputs'})
                or any(row.get(key) != value for key, value in prefix.items())
                or row.get('object') != 'applied' or row.get('site') != 'usage'
                or not isinstance(row.get('session_id'), str) or not isinstance(row.get('day'), str)
                or not isinstance(row.get('inputs'), dict)
                or not all(isinstance(key, str) and type(value) is bool for key, value in row['inputs'].items())):
            raise ValueError('old presence usage facts differ')
        usage.append({key: row[key] for key in ('session_id', 'day', 'inputs')})
    return {'path': source['path'], 'usage': usage}


@contextmanager
def _presence_observer(directory):
    """Observe public old producer calls in its owned command, one channel per client."""
    from obs.decoder.index import IndexClient
    original_events, original_popen = IndexClient.events, subprocess.Popen
    channels, completed = {}, {}
    with tempfile.TemporaryDirectory(prefix='.old-presence-', dir=directory) as temp:
        def events(client, source, **kwargs):
            if client.route != 'command':
                raise ValueError('old presence requires the stock command route')
            if client not in channels:
                if client.process is not None:
                    raise ValueError('old presence client started before observation')
                journal = Path(temp) / str(len(channels))
                journal.touch(mode=0o600)
                channels[client] = [journal, 0, 0]
            channel = channels[client]
            channel[1] += 1
            command = [sys.executable, '-S', '-m', 'harness_evidence', 'decode']
            def launch(argv, *args, **kwargs):
                # Only argv changes; all streams, env, cwd and process-group ownership remain stock.
                if (argv[-5:] != command or Path(kwargs['cwd']).resolve() != client.root.resolve()
                        or kwargs['env'] != client.env):
                    raise ValueError('unexpected old presence command launch')
                wrapped = [*argv[:-5], sys.executable, '-S', '-c', _PRESENCE_BOOTSTRAP,
                           str(channel[0]), str(client.root.resolve()), client.commit]
                return original_popen(wrapped, *args, **kwargs)
            requests, original_objects = [], client._objects
            def objects(request, *args):
                # Snapshot the request exactly as this call sends it; the stream is unchanged.
                requests.append(copy.deepcopy(request))
                return original_objects(request, *args)
            with patch.object(subprocess, 'Popen', launch), patch.object(client, '_objects', objects):
                yield from original_events(client, source, **kwargs)
            if len(requests) != 1:
                raise ValueError('old presence request/source framing differs')
            # The observer flushes its terminal before the same command emits request_end.
            with channel[0].open(encoding='utf-8') as stream:
                stream.seek(channel[2])
                records = [json.loads(line) for line in stream]
                channel[2] = stream.tell()
            completed[client] = _presence_request(records, client, source, channel[1],
                                                  requests[0]['files'])
        with patch.object(IndexClient, 'events', events):
            yield completed


@contextmanager
def _flush_trace(path, declaration):
    """Pair successful old consumer flushes with actual same-pass producer presence."""
    from obs.evidence import coverage
    from obs.harness import index as mapper
    from obs.index import db
    bindings = {}
    for name in ('input_uncached', 'cache_write', 'cache_read', 'output', 'thinking'):
        keys = declaration['fields'].get('response.usage.' + name, {}).get('coverage_keys', [])
        if len(keys) != 1 or not keys[0].startswith('applied:usage/input:'):
            raise ValueError('old usage coverage binding is missing or ambiguous')
        bindings[name] = keys[0].removeprefix('applied:usage/input:')
    if (len(set(bindings.values())) != len(bindings)
            or set(bindings.values()) != set(declaration['applied']['usage'])):
        raise ValueError('old usage coverage bindings do not cover declared inputs exactly')
    path = Path(path)
    trace = json.loads(path.read_text()) if path.exists() else {}
    original_parse, original_index = mapper.IndexAdapter.parse, db.index_file
    observed = []
    current = None

    def parse(adapter, lines, state):
        if current is None:
            # agy (and any other non-Claude file) decoded by the same old client passes
            # through untouched; its side-channel request carries no Claude presence.
            try:
                yield from original_parse(adapter, lines, state)
            finally:
                completed.pop(adapter.client, None)
            return
        attempt = []
        try:
            for row in original_parse(adapter, lines, state):
                if row['table'] == 'turns' and current is not None:
                    attempt.append({'path': current, 'session_id': row['session_id'],
                                    'response_id': row['response_id'], 'at_ms': row['at_ms'],
                                    'day': coverage.day_of(row['at_ms'])})
                yield row
            facts = completed.get(adapter.client)
            if facts is None or facts['path'] != current or len(facts['usage']) != len(attempt):
                raise ValueError('old presence missing or ambiguous for successful flushes')
            for row, fact in zip(attempt, facts['usage']):
                if (row['session_id'] != fact['session_id'] or row['day'] != fact['day']
                        or set(fact['inputs']) != set(bindings.values())
                        or not all(type(value) is bool for value in fact['inputs'].values())):
                    raise ValueError('old presence does not match ordered successful flushes')
                row['inputs'] = fact['inputs']
            # Restart, decoder faults and failed insertion never commit attempt contributions.
            observed.extend(attempt)
        finally:
            completed.pop(adapter.client, None)

    def totals(events):
        values = {}
        for event in events:
            for name, present in event['inputs'].items():
                key = (event['session_id'], event['day'], 'input:' + name)
                seen, count = values.get(key, (0, 0))
                values[key] = seen + 1, count + int(present)
        return values

    def index(conn, harness, logical, *args, **kwargs):
        nonlocal current
        if harness != 'claude-code':
            return original_index(conn, harness, logical, *args, **kwargs)
        current = str(logical)
        observed.clear()
        try:
            result = original_index(conn, harness, logical, *args, **kwargs)
            expected = {(session, day, field): (seen, present)
                        for session, day, field, seen, present in conn.execute(
                            'SELECT session_id,day,field,seen,present FROM field_presence '
                            'WHERE file_id=(SELECT file_id FROM files WHERE path=?) '
                            "AND record_kind='applied:usage'", (current,))}
            combined = trace.get(current, []) + observed
            if totals(combined) == expected:
                trace[current] = combined
            elif totals(observed) == expected:
                trace[current] = list(observed)
            else:
                raise ValueError('old flush contributions disagree with stored coverage')
            return result
        finally:
            current = None

    with _presence_observer(path.parent) as completed, \
         patch.object(mapper.IndexAdapter, 'parse', parse), \
         patch.object(db, 'index_file', index):
        yield
    path.write_text(json.dumps(trace, sort_keys=True) + '\n')


def _completion_checks(report):
    return [code for code, failed in (
        ('task_refresh_failed', report['tasks']['failed']),
        ('name_resolution_failed', report['names']['status'] != 'ok'),
        ('outcomes_skipped', 'skipped' in report.get('outcomes', {})),
        ('archive_replay_refused', any(row['refused'] for row in report.get('replay', []))),
    ) if failed]


def _pipeline(job):
    from contextlib import nullcontext
    from obs.collect import pipeline
    from obs.harness import stores
    from obs.index import db
    state = Path(job['state'])
    env = dict(os.environ)
    _read(job['dependencies']['tt'])
    _read(job['dependencies']['judgments'])
    for entry in job['files']:
        physical = Path(entry.get('read_path') or entry['path'])
        info = physical.stat()
        sha = hashlib.sha256()
        with physical.open('rb') as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b''):
                sha.update(chunk)
        if (info.st_size != entry['size'] or sha.hexdigest() != entry['sha256']
                or {'device': info.st_dev, 'inode': info.st_ino} != entry['identity']):
            raise ValueError('materialized source span/identity differs')
    harnesses = list(WINDOW_HARNESSES)
    expected_roots = {harness: sorted(row['path'] for row in job['roots'] if row['harness'] == harness)
                      for harness in harnesses}
    actual_roots = {key: sorted(map(str, value)) for key, value in stores.store_roots(env, harnesses=harnesses).items()}
    if expected_roots != actual_roots:
        raise ValueError('declared roots do not cover actual pipeline roots')
    # Both frozen builds own normalized discovery for every harness. The selected
    # population includes labelled copies, which the collector then skips.
    from obs.harness import metadata
    # A build whose population is already the window's (7a2804ce and its peers) predates
    # discover's `harnesses` parameter; only a grown population needs pinning.
    pinned = {} if tuple(stores.HARNESSES) == WINDOW_HARNESSES else {'harnesses': harnesses}
    discovered = stores.discover(env, Path(job['checkout']), **pinned)
    listed = stores.discovered_files(discovered)  # Refuses failed roots and sources.
    found = {str(path) for path in listed} | {row['path'] for row in discovered
                                              if row['object'] == 'file' and row.get('copy') is not None}
    expected = {row['path'] for row in job['files'] if not row.get('read_path')}
    if found != expected:
        raise ValueError('discovery population differs from declared complete capture')
    declarations = metadata.declarations(env, Path(job['checkout']))
    kwargs = {'declarations': declarations}

    phases = {'initial_pipeline': {}}
    if job['archives']:
        phases['archive_replay'] = {'replay': [(row['archive'], row['root']) for row in job['archives']]}
    receipt = Path(job['receipt'])
    operational_resets = []
    failures = {}
    def save_progress():
        progress = {'status': 'running', 'operational_resets': operational_resets}
        if failures:
            progress['completion_failures'] = failures
        receipt.write_text(json.dumps(progress, sort_keys=True) + '\n')

    with _dependencies(job['dependencies']), \
         (_flush_trace(job['trace'], declarations['claude-code']) if job['side'] == 'old' else nullcontext()):
        for phase, options in phases.items():
            operational_resets.append(_reset_run_log(state, job['now_ms']))
            save_progress()
            report = pipeline.run(state, env, harnesses, None, job['full'],
                                  job['now_ms'], clock=lambda: job['now_ms'], **kwargs, **options)
            checks = _completion_checks(report)
            if checks:
                failures[phase] = checks
                save_progress()
    if failures:
        raise ValueError('complete task/postprocessing pipeline failed')
    conn = db.open_index_readonly(state)
    try:
        found = {row[0] for row in conn.execute('SELECT path FROM files WHERE missing_since_ms IS NULL OR read_path IS NOT NULL')}
        expected = {row['path'] for row in job['files'] if row['harness'] in harnesses and row.get('copy') is None}
        if not expected <= found:
            raise ValueError('pipeline failed to index complete source population')
        unstable = {row[0] for row in conn.execute('SELECT path FROM files WHERE span_stable != 1')}
        if expected & unstable:
            raise ValueError('pipeline accepted an unstable source span')
    finally:
        conn.close()
    return {'complete': True, 'files': len(job['files']), 'postprocessing_runs': len(phases),
            'operational_resets': operational_resets}



def _live_pipeline(job):
    """One production update of a scratch backup, with this worker's bound clock/host."""
    from obs.collect import pipeline
    from obs.harness import metadata
    state = Path(job['state'])
    if (state / 'index.sqlite').exists():
        _reset_run_log(state, job['now_ms'])
    report = pipeline.run(state, dict(os.environ), list(WINDOW_HARNESSES), None, False,
                          job['now_ms'], clock=lambda: job['now_ms'],
                          declarations=metadata.declarations(dict(os.environ), Path(job['checkout'])))
    if report['tasks']['failed'] or report['names']['status'] != 'ok' or 'skipped' in report.get('outcomes', {}):
        raise ValueError('live-source scratch update failed')
    return {'complete': True, 'report': report}

def main():
    job = json.loads(Path(sys.argv[1]).read_text())
    checkout = Path(job['checkout']).resolve(strict=True)
    sys.path.insert(0, str(checkout / 'src'))
    sys.dont_write_bytecode = True
    # All children, including git worktree list's inherited environment, use this freeze.
    os.environ.clear()
    os.environ.update(job['env'])
    observed = _bind(job['now_ms'], job['hostname'])
    if time.time_ns() != job['now_ms'] * 1_000_000 or socket.gethostname() != job['hostname']:
        raise ValueError('declared process clock/hostname not bound')
    def stopped(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stopped)
    import obs
    if Path(obs.__file__).resolve() != checkout / 'src/obs/__init__.py':
        raise ValueError('wrong selected obs package')
    if job['mode'] in ('pipeline', 'live-index'):
        try:
            if job['mode'] == 'live-index':
                result = _live_pipeline(job)
            else:
                result = _pipeline(job)
                # Seal the owned scratch output before its opaque database hash is receipted.
                with sqlite3.connect(Path(job['state']) / 'index.sqlite') as output:
                    if output.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] != 0:
                        raise ValueError('scratch output checkpoint is busy')
                    if output.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                        raise ValueError('scratch output journal did not close')
                output.close()
            status = 0
        except BaseException as error:
            receipt = Path(job['receipt'])
            previous = json.loads(receipt.read_text()) if receipt.exists() else {}
            receipt.write_text(json.dumps({**previous, 'status': 1, 'clock': observed,
                                           'failure': type(error).__name__}, sort_keys=True) + '\n')
            raise
    elif job['mode'] == 'cli':
        sys.argv = [str(checkout / 'bin/obs'), '--json', '--state-dir', job['state'],
                    'outcomes', 'report', '--since', job['since'], '--until', job['until'],
                    '--cohort', '--units']
        result = {'entrypoint': str(checkout / 'bin/obs')}
        try:
            runpy.run_path(str(checkout / 'bin/obs'), run_name='__main__')
            status = 0
        except SystemExit as error:
            status = error.code
    else:
        raise ValueError('unknown cutover worker mode')
    for name, module in tuple(sys.modules.items()):
        if name.startswith('obs.') and getattr(module, '__file__', None):
            if not Path(module.__file__).resolve().is_relative_to(checkout / 'src/obs'):
                raise ValueError('mixed source package in cutover worker')
    Path(job['receipt']).write_text(json.dumps({'status': status, 'clock': observed,
                                               'result': result, 'package': str(obs.__file__)},
                                              sort_keys=True) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
