"""Complete scratch-pipeline comparison with an outcome-blind trial gate."""
import os
import fcntl
import hashlib
import json
from contextlib import closing, contextmanager
from pathlib import Path
import re
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
from unittest.mock import patch

from obs.evidence import followups
from obs.index import db
from obs.pilots import _index_inputs
from obs.pilots import _index_compare
from obs.work import join, names, task_records

WORKER = Path(__file__).resolve().parents[1] / 'commands/_index_cutover_worker.py'
PROVIDER = Path(__file__).resolve().parents[3] / 'tests/support/frozen_tasks.py'


def _checked_file(descriptor):
    path = Path(descriptor['path']).resolve(strict=True)
    expected = descriptor['sha256']
    if not isinstance(expected, str) or re.fullmatch('[0-9a-f]{64}', expected) is None:
        raise ValueError('invalid frozen file digest')
    if _index_inputs.digest(path) != expected:
        raise ValueError('frozen source/dependency changed: ' + str(path))
    return path


def _reap(process):
    """Terminate the whole owned group, including descendants of a failed parent."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


@contextmanager
def _termination():
    """Unwind owned children before releasing the run lock, even on repeated stops."""
    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    def stopped(number, frame):
        for caught in previous:
            signal.signal(caught, signal.SIG_IGN)
        raise SystemExit(128 + number)
    try:
        for number in previous:
            signal.signal(number, stopped)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextmanager
def _cleanup():
    # A first stop during timeout/error cleanup must wait for every owned group too.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _launch(owned, *args, **kwargs):
    """Defer unwind until the child is registered; never mask signals in the child."""
    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    pending = []
    def stopped(number, frame):
        if not pending:
            pending.append(number)
    try:
        for number in previous:
            signal.signal(number, stopped)
        process = subprocess.Popen(*args, **kwargs)
        owned.append(process)
        return process
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if pending:
            signal.raise_signal(pending[0])


def _blind(command, *, env, cwd, timeout=600):
    """Only sha256sum reads producer stdout. No producer bytes enter this interpreter."""
    processes = []
    started = time.monotonic()
    try:
        producer = _launch(processes, command, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        try:
            hasher = _launch(processes, ['/usr/bin/sha256sum'], env=env, cwd=cwd,
                                      stdin=producer.stdout, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
        finally:
            producer.stdout.close()
        hashed, _ = hasher.communicate(timeout=timeout)
        producer.wait(timeout=max(0.01, timeout - (time.monotonic() - started)))
        match = re.fullmatch(rb'([0-9a-f]{64})  -\n', hashed)
        return {'digest': match[1].decode('ascii') if match else None,
                'producer_status': producer.returncode, 'hash_status': hasher.returncode,
                'provider_status': 64 if env.get('FROZEN_REFUSALS')
                    and Path(env['FROZEN_REFUSALS']).exists() else 0}
    finally:
        with _cleanup():
            for process in reversed(processes):
                _reap(process)
            for process in processes:
                if process.stdout is not None:
                    process.stdout.close()


def _trial_equal(old, new):
    return (all(type(row.get(key)) is int and row[key] == 0
                for row in (old, new) for key in ('producer_status', 'hash_status', 'provider_status'))
            and isinstance(old.get('digest'), str)
            and re.fullmatch('[0-9a-f]{64}', old['digest']) is not None
            and old['digest'] == new.get('digest'))



def _trial_verdict(trial):
    failed = any(type(row.get(key)) is not int or row[key] != 0
                 for pair in trial.values() for row in pair.values()
                 for key in ('producer_status', 'hash_status', 'provider_status'))
    failed = failed or any(not isinstance(row.get('digest'), str)
                           or re.fullmatch('[0-9a-f]{64}', row['digest']) is None
                           for pair in trial.values() for row in pair.values())
    equal = all(_trial_equal(pair['old'], pair['new']) for pair in trial.values())
    return {'status': 'execution_failure' if failed else 'equal' if equal else 'unequal',
            'equal': equal}


def _build_route(manifest, side):
    route = manifest['builds'][side].get('route', 'old' if side == 'old' else 'decoder')
    if route not in ('old', 'decoder'):
        raise ValueError('unknown build route')
    return route


def _build_decoder(manifest, side):
    build = manifest['builds'][side]
    return build['decoder'] if 'decoder' in build else manifest['decoder']


def _build_identity(checkout, spec):
    return _source(checkout, spec, ['src', 'scripts', 'vendor', 'bin/obs', 'metrics.toml',
                                    'harness-evidence.toml', 'tests/support/frozen_tasks.py',
                                    'tests/support/git_fixture.py', 'tests/support/agy_store.py',
                                    'tests/pilots/test_index_window.py'])


def _build_state(checkout, manifest, side):
    identity = _build_identity(checkout, manifest['builds'][side])
    if _build_route(manifest, side) == 'decoder':
        spec = _build_decoder(manifest, side)
        if tomllib.loads((Path(checkout) / 'harness-evidence.toml').read_text())['commit'] != spec['revision']:
            raise ValueError(side + ' pin differs from selected decoder')
        identity['decoder_sha256'] = _decoder_source(checkout, spec)
    return identity


def _source(checkout, spec, prefixes):
    """Bind all selected runtime bytes to Git blobs, including SQL/config/entry points."""
    checkout = Path(checkout).resolve(strict=True)
    revision = spec['revision']
    if re.fullmatch('[0-9a-f]{40}', revision) is None:
        raise ValueError('full source revision required')
    env = _index_inputs.environment('/nonexistent')
    def git(*args):
        return subprocess.run(['/usr/bin/git', '-C', spec['repository'], *args], env=env,
                              check=True, capture_output=True, timeout=30).stdout
    if git('rev-parse', revision + '^{commit}').decode().strip() != revision:
        raise ValueError('source commit differs')
    listing = git('ls-tree', '-rz', revision, '--', *prefixes)
    hashes = {}
    for line in listing.split(b'\0'):
        if not line:
            continue
        meta, name = line.split(b'\t', 1)
        mode, kind, blob = meta.decode().split()
        name = name.decode()
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ValueError('unsupported frozen source entry')
        path = checkout / name
        if path.is_symlink():
            raise ValueError('symlink in frozen source')
        raw = path.read_bytes()
        actual = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        if actual != blob:
            raise ValueError('frozen build source changed: ' + name)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    if not hashes:
        raise ValueError('empty frozen build')
    observed = set()
    for prefix in prefixes:
        path = checkout / prefix
        if path.is_dir():
            observed.update(str(item.relative_to(checkout)) for item in path.rglob('*')
                            if item.is_file() and '__pycache__' not in item.parts)
        elif path.is_file():
            observed.add(prefix)
    if observed != hashes.keys():
        raise ValueError('frozen source inventory differs')
    return {'revision': revision, 'tree': git('rev-parse', revision + '^{tree}').decode().strip(),
            'sha256': hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def _decoder_source(checkout, spec):
    """The hydrated package must be the exact declared Git package, with no resolver fallback."""
    revision = spec['revision']
    cached = Path(checkout) / '.cache/harness-evidence' / revision
    # _source checks paths relative to the Git tree; supply a checked temporary-free view
    # through individual blobs, since the cache deliberately strips tools/.
    env = _index_inputs.environment('/nonexistent')
    listing = subprocess.run(['/usr/bin/git', '-C', spec['repository'], 'ls-tree', '-rz', revision,
                              '--', 'tools/harness_evidence'], env=env, capture_output=True,
                             check=True, timeout=30).stdout
    expected = set()
    hashes = {}
    for row in listing.split(b'\0'):
        if not row:
            continue
        meta, name = row.split(b'\t', 1)
        mode, kind, blob = meta.decode().split()
        relative = Path(name.decode()).relative_to('tools')
        target = cached / relative
        if kind != 'blob' or mode not in ('100644', '100755') or target.is_symlink():
            raise ValueError('invalid decoder source')
        raw = target.read_bytes()
        if hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != blob:
            raise ValueError('hydrated decoder source changed')
        expected.add(str(relative))
        hashes[str(relative)] = hashlib.sha256(raw).hexdigest()
    observed = {str(path.relative_to(cached)) for path in cached.rglob('*')
                if path.is_file() and '__pycache__' not in path.parts}
    if not expected or observed != expected | {'harness_evidence/REVISION'}:
        raise ValueError('hydrated decoder source inventory differs')
    if (cached / 'harness_evidence/REVISION').read_text() != revision + '\n':
        raise ValueError('hydrated decoder revision differs')
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def _trial_source(spec):
    identity = _source(Path(spec['checkout']), spec, ['bin/trial-arm', 'evals/trials'])
    config = _checked_file(spec['config'])
    expected = Path(spec['checkout']).resolve() / 'evals/trials/flow-trial-1.md'
    if config != expected:
        raise ValueError('trial config is outside selected source')
    code = runpy.run_path(str(Path(spec['checkout']) / 'bin/trial-arm'))
    trial = code['find_trial'](code['load_trials'](expected.parent), 'flow-trial-1')
    bounds = {'since': trial.enroll[0].isoformat(), 'until': trial.close_by.isoformat(),
              'read_on': trial.read_on.isoformat()}
    if any(spec[key] != value for key, value in bounds.items()):
        raise ValueError('trial source bounds changed: ' + json.dumps(bounds, sort_keys=True))
    return {**identity, **bounds, 'config_sha256': spec['config']['sha256']}


def _descriptors(data):
    yield data['registry']
    yield data['answers']
    yield data['tt']
    yield data['judgments']
    for kind in ('records', 'configs'):
        yield from (entry for entry in data[kind].values() if entry is not None)


def _source_blob(descriptor):
    source = descriptor['source']
    if re.fullmatch('[0-9a-f]{40}', source['revision']) is None:
        raise ValueError('full input source revision required')
    raw = subprocess.run(['/usr/bin/git', '-C', source['repository'], 'show',
                          source['revision'] + ':' + source['path']],
                         env=_index_inputs.environment('/nonexistent'), capture_output=True,
                         check=True, timeout=30).stdout
    if hashlib.sha256(raw).hexdigest() != descriptor['sha256']:
        raise ValueError('input differs from its pinned source blob')


def _canonicalize_expected(conn, roots, answers):
    """Apply the actual namespace policy using only checked captured resolver facts."""
    facts = {}
    namespace_fields = ('input', 'kind', 'status', 'prefix', 'root')
    for answer in answers:
        if answer['program'] != 'tasks' or answer['argv'][:1] != ['resolve']:
            continue
        argv = answer['argv']
        if argv == ['resolve', '--stdin']:
            inputs = answer['stdin'].splitlines()
        elif argv[:2] == ['resolve', '--json'] and len(argv) > 2 and not answer['stdin']:
            inputs = argv[2:]
        else:
            raise ValueError('unsupported frozen namespace request')
        stdin = '\n'.join(sorted(set(inputs))) + '\n'
        if not inputs or (argv == ['resolve', '--stdin'] and stdin != answer['stdin']):
            raise ValueError('frozen namespace request differs from captured batch')

        def captured(argv, **kwargs):
            if argv != ['tasks', 'resolve', '--stdin'] or kwargs['input'] != stdin:
                raise ValueError('frozen namespace request differs from captured batch')
            # Validate the original envelope against this capture's exact input set.
            # The two supported argv forms share the resolver's result contract.
            return subprocess.CompletedProcess(['tasks', *answer['argv']], answer['status'],
                                               answer['stdout'], answer['stderr'])

        found, _ = names.resolve(inputs, {}, run=captured)
        for key, result in found.items():
            # Physical records/config locations describe the private read mapping;
            # namespace agreement concerns only these validated logical fields.
            signature = {field: result.get(field) for field in namespace_fields}
            if key in facts and facts[key] != signature:
                raise ValueError('conflicting frozen namespace facts')
            facts[key] = signature

    def lookup(expected, inputs, env, stats, run):
        if expected is not conn or set(inputs) - facts.keys():
            raise ValueError('missing frozen namespace facts for expected task evidence')
        return {key: facts[key] for key in inputs}

    # This is the finite dependency seam, not a substitute alias policy. In particular,
    # canonicalize itself selects stale prefixes, handles collisions and rewrites details.
    with patch.object(names, 'lookup', lookup):
        names.canonicalize(conn, set(roots), {}, names.Stats())


def _task_snapshot(dependencies, answers, index):
    """Check list/show/raw-copy correspondence, including any warm task-index rows."""
    copies, shows, homes = {}, {}, {}
    roots = dependencies['registry_roots']
    for answer in answers:
        if answer['program'] != 'tasks' or answer['status'] != 0:
            continue
        argv = answer['argv']
        checkout = argv[1] if argv[:1] == ['-C'] else None
        args = argv[2:] if checkout is not None else argv
        payload = json.loads(answer['stdout'])
        if args[0] == 'projects':
            for row in payload['projects']:
                homes[row['root']] = row['records']
        elif args[0] == 'show':
            task = payload['task']
            location = checkout or roots.get(task['id'].rpartition('-')[0])
            key = location, task['id']
            if key in shows and any(shows[key].get(field) != payload.get(field)
                                    for field in ('task', 'children', 'periodic')):
                raise ValueError('conflicting frozen task shows')
            shows[key] = payload
        elif args[0] == 'list':
            for summary in payload['tasks']:
                location = checkout or roots[summary['id'].rpartition('-')[0]]
                key = location, summary['id']
                if key in copies and copies[key] != summary:
                    raise ValueError('conflicting frozen task listings')
                copies[key] = summary
    grouped, record_homes = {}, {}
    for (checkout, task_id), summary in sorted(copies.items()):
        if ((checkout, task_id) not in shows
                or shows[(checkout, task_id)]['task']['updated'] != summary['updated']):
            raise ValueError('frozen list/show snapshots disagree or are incomplete')
        logical = str(Path(homes.get(checkout, checkout)) / 'tasks' / (task_id + '.md'))
        if logical not in dependencies['records']:
            raise ValueError('frozen raw record population is incomplete')
        grouped.setdefault(task_id, []).append((Path(checkout), join.epoch_ms(summary['updated']), summary))
        record_homes[Path(checkout)] = Path(homes.get(checkout, checkout))

    def record_bytes(home, task_id):
        key = str(home / 'tasks' / (task_id + '.md'))
        if key not in dependencies['records']:
            raise ValueError('undeclared frozen raw record')
        descriptor = dependencies['records'][key]
        return _checked_file(descriptor).read_bytes() if descriptor is not None else None

    def show(env, checkout, task_id):
        return shows[str(checkout), task_id]

    with closing(sqlite3.connect(Path(index).as_uri() + '?mode=ro&immutable=1', uri=True)) as conn, \
         closing(sqlite3.connect(':memory:', isolation_level=None)) as expected:
        conn.row_factory = expected.row_factory = sqlite3.Row
        expected.execute('PRAGMA temp_store=MEMORY')
        expected.executescript(db.SCHEMA)
        rows = conn.execute('SELECT * FROM task_records').fetchall()
        for table in ('task_events', 'task_mentions'):
            if conn.execute(f'SELECT 1 FROM {table} evidence LEFT JOIN task_records record '
                            'USING(task_id) WHERE record.task_id IS NULL LIMIT 1').fetchone():
                raise ValueError('orphan warm task evidence')
        # Reuse the actual normalization, choice, copy and mention algorithms. Only their
        # raw dependency reads are supplied here; the starting database stays read-only.
        with patch.object(task_records, 'record_bytes', record_bytes), \
             patch.object(task_records, 'show', show):
            for saved in rows:
                task_id = saved['task_id']
                if task_id not in grouped:
                    raise ValueError('warm task has no frozen listed/show evidence')
                copies_for_task = grouped[task_id]
                root = Path(roots[task_id.rpartition('-')[0]])
                checkout, _, _ = task_records.choose(copies_for_task, root)
                captured = show({}, checkout, task_id)
                record, events, _ = join.task_index_rows(captured, saved['indexed_at_ms'], checkout)
                record['copies'] = task_records.copies_digest(task_id, copies_for_task, record_homes)
                record['root_status'] = (record['status'] if checkout == root else
                    next((summary['status'] for path, _, summary in copies_for_task if path == root), None))
                divergent = task_records.divergent({}, captured, copies_for_task, checkout, record_homes)
                if divergent:
                    record['divergent'] = json.dumps(divergent)
                db.replace_task(expected, record, events, followups.mentions(captured['task']))
        _canonicalize_expected(expected, roots, answers)
        for table, order, label in (
                ('task_records', 'task_id', 'record'),
                ('task_events', 'task_id,note_index', 'events'),
                ('task_mentions', 'task_id,mentioned,field', 'mentions')):
            sql = f'SELECT * FROM {table} ORDER BY {order}'
            observed = [dict(row) for row in conn.execute(sql)]
            normalized = [dict(row) for row in expected.execute(sql)]
            if observed != normalized:
                raise ValueError(f'warm task {label} differs from frozen completed-pipeline evidence')
    return {'listed_copies': len(copies), 'shown_copies': len(shows), 'warm_records': len(rows)}


POPULATIONS = ('claude-code', 'codex', 'agy')


def _populations(manifest, captures):
    """Require real captured coverage for every decoded harness, separately from controls."""
    if manifest.get('changed_harness') not in POPULATIONS:
        raise ValueError('declare the changed harness')
    populations = manifest.get('populations', {})
    if set(populations) != set(POPULATIONS):
        raise ValueError('unexpected captured harness population')
    for harness in POPULATIONS:
        paths = set()
        nonempty = False
        for capture in captures:
            roots = [Path(row['path']) for row in capture['roots'] if row['harness'] == harness]
            for entry in capture['files']:
                if any(Path(entry['path']).is_relative_to(root) for root in roots):
                    if entry.get('provenance', 'real-capture') != 'real-capture':
                        raise ValueError('real captured population contains synthetic controls')
                    paths.add(entry['path'])
                    nonempty |= entry['status'] == 'captured' and entry['size'] > 0
        declared = populations[harness]
        if (not nonempty or declared.get('provenance') != 'real-capture'
                or declared.get('paths') != sorted(paths)):
            raise ValueError('real captured population required for ' + harness)
    # agy's population includes the side inputs its decoder fingerprints (agy spec 7.2).
    side_inputs = sorted({entry['path'] for capture in captures for entry in capture.get('side_inputs', [])})
    if not side_inputs or populations['agy'].get('side_inputs') != side_inputs:
        raise ValueError('real captured agy side inputs required')
    return populations


def _validate(inputs, output, old_checkout, new_checkout, revision, now_ms, hostname, *, resume=False):
    manifest = json.loads(Path(inputs).read_text())
    if manifest['schema'] != 'obs-index-cutover/1':
        raise ValueError('unknown cutover inputs schema')
    if (manifest['fixed']['now_ms'] != now_ms or manifest['fixed']['hostname'] != hostname
            or type(now_ms) is not int or not isinstance(hostname, str) or not hostname):
        raise ValueError('declared clock/host differs')
    if revision != manifest['decoder']['revision'] or re.fullmatch('[0-9a-f]{40}', revision) is None:
        raise ValueError('declared decoder revision differs')
    sources = [Path(inputs), Path(old_checkout), Path(new_checkout),
               Path(manifest['trial']['checkout'])]
    identities = {}
    for side, checkout in (('old', old_checkout), ('new', new_checkout)):
        if _build_route(manifest, side) != 'decoder':
            raise ValueError(side + ' build must declare the decoder route; the old-side presence trace observes decoder builds')
        identities[side] = _build_state(checkout, manifest, side)
    if 'verifier' in manifest:
        identities['verifier'] = _build_identity(WORKER.parents[3], manifest['verifier'])
    identities['verification_helpers'] = {str(_checked_file(entry)): entry['sha256']
                                          for entry in manifest.get('verification_helpers', [])}
    identities['trial'] = _trial_source(manifest['trial'])
    captures = []
    for descriptor in manifest['captures']:
        path = _checked_file(descriptor)
        sources.append(path)
        capture = _index_inputs.load(path)
        captures.append(capture)
        sources.extend(Path(entry['blob']) for entry in capture['files'])
        for entry in capture.get('side_inputs', []):
            sources.append(_checked_file({'path': entry['blob'], 'sha256': entry['sha256']}))
        sources.extend(Path(root['path']) for root in capture['roots'])
    side_populations = [{entry['path'] for entry in capture.get('side_inputs', [])} for capture in captures]
    if any(population != side_populations[0] for population in side_populations):
        raise ValueError('capture side-input population changed; use recorded byte variants')
    if not captures or any(capture['roots'] != captures[0]['roots'] for capture in captures):
        raise ValueError('capture root population changed')
    roots = manifest['roots']
    if len({row['path'] for row in roots}) != len(roots):
        raise ValueError('duplicate configured run root')
    captured_roots = {(row['harness'], row['path']) for row in captures[0]['roots']}
    configured = {(row['harness'], row['path']) for row in roots}
    if not captured_roots <= configured:
        raise ValueError('configured roots omit immutable capture roots')
    identities['populations'] = _populations(manifest, captures)
    controls = manifest['controls']
    for entry in controls:
        if entry['harness'] not in POPULATIONS or entry['provenance'] != 'synthetic-control':
            raise ValueError('controls must remain explicitly synthetic harness inputs')
        sources.append(_checked_file({'path': entry['blob'], 'sha256': entry['sha256']}))
        _source_blob(entry)
        if Path(entry['blob']).stat().st_size != entry['size'] or entry['status'] != 'captured':
            raise ValueError('invalid frozen control span')
    all_entries = [entry for capture in captures for entry in capture['files']] + controls
    for root in roots:
        members = [entry for entry in all_entries if Path(entry['path']).is_relative_to(root['path'])]
        if root['population'] == 'absent':
            if members or (root['harness'], root['path']) in captured_roots:
                raise ValueError('absent run root contains declared source inputs')
        elif root['population'] == 'capture':
            if (root['harness'], root['path']) not in captured_roots:
                raise ValueError('run root lacks capture provenance')
        elif root['population'] == 'control':
            if not members or any(entry not in controls for entry in members):
                raise ValueError('control root population differs')
        else:
            raise ValueError('unknown run root population')
    if len({entry['path'] for entry in controls}) != len(controls) or any(
            entry['path'] in {row['path'] for capture in captures for row in capture['files']}
            for entry in controls):
        raise ValueError('duplicate control/source path')
    # Preserve original manifest bytes and hashes; this is only the declared run view.
    run_roots = [{key: row[key] for key in ('harness', 'path')} for row in roots]
    captures = [{**capture, 'roots': run_roots, 'files': capture['files'] + controls} for capture in captures]
    sources.extend(Path(root['path']) for root in roots)
    dependencies_path = _checked_file(manifest['dependencies'])
    sources.append(dependencies_path)
    dependencies = json.loads(dependencies_path.read_text())
    for descriptor in _descriptors(dependencies):
        sources.append(_checked_file(descriptor))
        if 'source' in descriptor:
            _source_blob(descriptor)
    registry_values = tomllib.loads(_checked_file(dependencies['registry']).read_text())['projects']
    resolved = {}
    for prefix, value in registry_values.items():
        if value == '~' or value.startswith('~/'):
            value = manifest['fixed']['source_home'] + value[1:]
        if value not in dependencies['resolved_paths']:
            raise ValueError('undeclared registry path resolution')
        resolved[prefix] = dependencies['resolved_paths'][value]
    if resolved != dependencies['registry_roots']:
        raise ValueError('captured registry roots disagree with frozen registry bytes')
    for value in resolved.values():
        config = str(Path(value) / 'tasks/.config.toml')
        if config not in dependencies['configs'] or value not in dependencies['links']:
            raise ValueError('incomplete frozen registry/config/link observations')
    source_receipts = dependencies['source_receipts']
    if not source_receipts:
        raise ValueError('frozen task read source revisions required')
    for receipt in source_receipts:
        if (receipt['before'] != receipt['revision'] or receipt['after'] != receipt['revision']
                or re.fullmatch('[0-9a-f]{40}', receipt['revision']) is None):
            raise ValueError('task read source changed while freezing dependencies')
        found = subprocess.run(['/usr/bin/git', '-C', receipt['repository'], 'rev-parse',
                                receipt['revision'] + '^{commit}'],
                               env=_index_inputs.environment('/nonexistent'), capture_output=True,
                               check=True, timeout=30).stdout.decode().strip()
        if found != receipt['revision']:
            raise ValueError('frozen task read source revision differs')
    # Every answer is an exact captured argv/stdin result, never an inferred fallback.
    answers = json.loads(_checked_file(dependencies['answers']).read_text())['answers']
    read_request = runpy.run_path(str(PROVIDER))['read_request']
    keys = set()
    for row in answers:
        key = (row['program'], tuple(row['argv']), row['stdin'])
        if key in keys or row['program'] not in ('tasks', 'git'):
            raise ValueError('duplicate or unknown frozen provider request')
        keys.add(key)
        if not read_request(row['program'], row['argv']):
            raise ValueError('non-read frozen provider request')
        if type(row['status']) is not int or row['status'] != 0 and row['program'] != 'git':
            raise ValueError('failed task dependency snapshot')
    census_roots = [row for row in answers if row['program'] == 'git'
                   and row['argv'] == ['rev-parse', '--show-toplevel'] and row['stdin'] == '']
    if len(census_roots) != 1 or census_roots[0]['status'] != 128 or census_roots[0]['stdout'] != '':
        raise ValueError('census requires the exact frozen no-project Git observation')
    index = _checked_file(manifest['starting_index'])
    sources.append(index)
    if manifest['starting_index']['dependencies_sha256'] != manifest['dependencies']['sha256']:
        raise ValueError('starting task index provenance differs from frozen dependencies')
    if any(Path(str(index) + suffix).exists() for suffix in ('-wal', '-journal')):
        raise ValueError('starting index must be a checkpointed immutable copy')
    task_snapshot = _task_snapshot(dependencies, answers, index)
    schedules = manifest['schedules']
    names = [item['name'] for item in schedules]
    if len(names) != len(set(names)) or 'full' not in names or len(names) < 2:
        raise ValueError('one full build and at least one replay schedule required')
    for schedule in schedules:
        if re.fullmatch('[a-z][a-z0-9-]*', schedule['name']) is None or not schedule['steps']:
            raise ValueError('invalid frozen schedule')
        for step in schedule['steps']:
            capture = captures[step['capture']]
            files = {entry['path']: entry for entry in capture['files'] if entry['status'] == 'captured'}
            for path, size in step.get('cuts', {}).items():
                if path not in files or type(size) is not int or not 0 <= size <= files[path]['size']:
                    raise ValueError('invalid frozen source cut')
        final = schedule['steps'][-1]
        if final['capture'] != len(captures) - 1 or final.get('cuts'):
            raise ValueError('every schedule must finish at the same complete capture')
        if schedule['name'] == 'full' and len(schedule['steps']) != 1:
            raise ValueError('full schedule must be one complete rebuild')
    output = _index_inputs.output_path(output, manifest['storage_root'], sources)
    if output.exists() and not resume:
        raise ValueError('cutover output must be fresh; use --resume for exact completed jobs')
    identities['inputs_sha256'] = _index_inputs.digest(inputs)
    identities['dependencies_sha256'] = manifest['dependencies']['sha256']
    identities['dependency_source_receipts'] = source_receipts
    identities['task_snapshot'] = task_snapshot
    identities['capture_sha256'] = [entry['sha256'] for entry in manifest['captures']]
    identities['controls'] = [{'sha256': entry['sha256'], 'source': entry['source'],
                               'provenance': entry['provenance']} for entry in controls]
    identities['starting_index_sha256'] = manifest['starting_index']['sha256']
    identities['verifier_sha256'] = {str(path.relative_to(WORKER.parents[3])): _index_inputs.digest(path)
                                    for path in (WORKER, PROVIDER, Path(__file__).resolve(), Path(_index_inputs.__file__).resolve(),
                                                 Path(_index_compare.__file__).resolve())}
    return manifest, captures, dependencies, identities, output


def _layout(captures, output, source_home, archives):
    """Relocate by declared HOME/root containment only; no native path convention here."""
    home = output / 'shared/home'
    source_home = Path(source_home)
    root_map = {}
    roots = []
    for root in captures[0]['roots']:
        original = Path(root['path'])
        if not original.is_relative_to(source_home):
            raise ValueError('declared source root is outside source_home')
        target = home / original.relative_to(source_home)
        root_map[str(original)] = str(target)
        roots.append({**root, 'path': str(target)})
    archive_map = {}
    for number, root in enumerate(archives):
        if root not in root_map or root in archive_map:
            raise ValueError('invalid archive root mapping')
        archive_map[root] = str(output / 'shared/archives' / str(number))
    paths, physical, slots = {}, {}, {}
    side_paths = {}
    for capture in captures:
        for entry in capture.get('side_inputs', []):
            original = Path(entry['path'])
            if not original.is_relative_to(source_home) or original in map(Path, root_map):
                raise ValueError('side input outside declared home or overlapping root')
            target = home / original.relative_to(source_home)
            if any(target == Path(path) or target.is_relative_to(Path(path)) for path in root_map.values()):
                raise ValueError('side input overlaps transcript root')
            side_paths[str(original)] = str(target)
        for entry in capture['files']:
            original = Path(entry['path'])
            matching = [Path(root) for root in root_map if original.is_relative_to(root)]
            if len(matching) != 1:
                raise ValueError('source must belong to exactly one declared root')
            root = matching[0]
            paths[str(original)] = str(Path(root_map[str(root)]) / original.relative_to(root))
            physical[str(original)] = (str(Path(archive_map[str(root)]) / original.relative_to(root))
                                      if entry.get('archive_control') else paths[str(original)])
            key = json.dumps([entry['path'], entry['identity']], sort_keys=True)
            slots[key] = str(output / 'shared/pool' / hashlib.sha256(key.encode()).hexdigest())
    for path in [home, *(Path(row['path']) for row in roots),
                 *(Path(path).parent for path in [*physical.values(), *slots.values()])]:
        path.mkdir(parents=True, exist_ok=True)
    for path in slots.values():
        Path(path).touch()
    return {'home': str(home), 'roots': roots, 'root_map': root_map, 'paths': paths,
            'read_paths': physical, 'slots': slots, 'original_to_scratch': paths,
            'scratch_to_original': {value: key for key, value in paths.items()},
            'side_paths': side_paths,
            'archives': [{'root': root_map[root], 'archive': path,
                          'harness': next(row['harness'] for row in captures[0]['roots'] if row['path'] == root)}
                         for root, path in archive_map.items()]}


def _materialize(capture, step, layout, output, step_number):
    # Slices use owned copies. Original capture manifests and blobs remain untouched.
    selected = []
    declared = {entry['path']: entry for entry in capture.get('side_inputs', [])}
    for original, target in layout['side_paths'].items():
        path = Path(target)
        if original not in declared:
            path.unlink(missing_ok=True)
            continue
        entry = declared[original]
        source = _checked_file({'path': entry['blob'], 'sha256': entry['sha256']})
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
    for number, entry in enumerate(capture['files']):
        if entry['path'] not in step.get('cuts', {}):
            selected.append(entry)
            continue
        size = step['cuts'][entry['path']]
        target = output / 'slice' / str(step_number) / str(number)
        target.parent.mkdir(parents=True, exist_ok=True)
        with Path(entry['blob']).open('rb') as source, target.open('wb') as handle:
            remaining = size
            while remaining:
                chunk = source.read(min(1 << 20, remaining))
                if not chunk:
                    raise ValueError('short frozen capture')
                handle.write(chunk)
                remaining -= len(chunk)
        selected.append({**entry, 'blob': str(target), 'size': size,
                         'sha256': _index_inputs.digest(target)})
    materialized = _index_inputs.materialize({**capture, 'files': selected}, layout,
                                           database_output=output, storage_root=output.parent)
    for entry in materialized['files']:
        matching = [root for root in materialized['roots'] if Path(entry['path']).is_relative_to(root['path'])]
        entry['harness'] = matching[0]['harness']
    return materialized['files']


def _expected_files(capture, step, layout, state, step_number):
    """Derive saved worker inputs from frozen captures without changing shared slots."""
    files = []
    for number, entry in enumerate(capture['files']):
        if entry['status'] == 'deleted':
            continue
        original = entry['path']
        if original in step.get('cuts', {}):
            remaining = size = step['cuts'][original]
            digest = hashlib.sha256()
            with Path(entry['blob']).open('rb') as source:
                while remaining:
                    chunk = source.read(min(1 << 20, remaining))
                    if not chunk:
                        raise ValueError('short frozen capture')
                    digest.update(chunk)
                    remaining -= len(chunk)
            entry = {**entry, 'blob': str(state / 'slice' / str(step_number) / str(number)),
                     'size': size, 'sha256': digest.hexdigest()}
            _checked_file({'path': entry['blob'], 'sha256': entry['sha256']})
        key = json.dumps([original, entry['identity']], sort_keys=True)
        identity = Path(layout['slots'][key]).stat()
        logical, physical = layout['paths'][original], layout['read_paths'][original]
        harness = next(row['harness'] for row in layout['roots'] if Path(logical).is_relative_to(row['path']))
        files.append({**entry, 'original_path': original, 'captured_identity': entry['identity'],
                      'path': logical, 'read_path': physical if physical != logical else None,
                      'identity': {'device': identity.st_dev, 'inode': identity.st_ino}, 'harness': harness})
    return files


def _environment(output, layout, dependencies):
    env = _index_inputs.environment(layout['home'])
    config = output / 'dependencies/config/tasks'
    config.mkdir(parents=True)
    registry = config / 'projects.toml'
    shutil.copyfile(_checked_file(dependencies['registry']), registry)
    dependencies = {**dependencies, 'registry': {**dependencies['registry'], 'path': str(registry)}}
    bin_dir = output / 'dependencies/bin'
    bin_dir.mkdir()
    for program in ('tasks', 'git'):
        launcher = bin_dir / program
        # Program names and interpreter/provider paths are data, never shell text.
        launcher.write_text('#!' + sys.executable + '\nimport os\nos.execv(' + repr(sys.executable) +
                            ', [' + repr(sys.executable) + ', ' + repr(str(PROVIDER)) + ', ' +
                            repr(program) + '] + __import__("sys").argv[1:])\n')
        launcher.chmod(0o700)
    env.update(PATH=str(bin_dir) + os.pathsep + os.defpath,
               XDG_CONFIG_HOME=str(config.parent), XDG_STATE_HOME=str(output / 'private-state'),
               TT_LOG=str(_checked_file(dependencies['tt'])),
               FROZEN_TASKS=str(_checked_file(dependencies['answers'])),
               FROZEN_TASKS_SHA256=dependencies['answers']['sha256'],
               FROZEN_REFUSALS=str(output / 'provider-refusals.status'),
               TRIAL_ARM_TASKS=str(bin_dir / 'tasks'))
    env.update(runpy.run_path(str(PROVIDER))['prepare'](
        Path(env['FROZEN_TASKS']), env['FROZEN_TASKS_SHA256'], output / 'dependencies/provider'))
    decoded_overrides = {'claude-code': 'OBS_CLAUDE_PROJECTS', 'agy': 'OBS_AGY_BRAIN'}
    homes = {}
    for harness, key in decoded_overrides.items():
        paths = [row['path'] for row in layout['roots'] if row['harness'] == harness]
        if len(paths) == 1:
            env[key] = paths[0]
        else:
            for number, path in enumerate(paths):
                homes[f'{harness}-{number}'] = {'harness': harness, 'profile': 'personal',
                    'path': str(Path(path).parent), 'stores': {'live': path}}
    if homes:
        # The captured layout is the worker's only store registry.
        launcher = bin_dir / 'hq'
        registry_json = json.dumps({'schema': 1, 'homes': homes})
        launcher.write_text(f'#!{sys.executable}\nimport sys\n'
                            'if sys.argv[1:] != ["homes", "--json"]:\n'
                            '    raise SystemExit("expected hq homes --json")\n'
                            f'print({registry_json!r})\n')
        launcher.chmod(0o700)
    codex = [row['path'] for row in layout['roots'] if row['harness'] == 'codex']
    env['OBS_CODEX_SESSIONS'] = os.pathsep.join(codex)
    return env, dependencies


def capture(selection, output, storage_root):
    """Freeze a declared discovery selection and its side inputs; return the manifest binding."""
    declared = json.loads(Path(selection).read_text())
    sources = [Path(selection), *(Path(row['path']) for row in declared['roots'])]
    sources += [Path(row['path']) for row in declared.get('side_inputs', [])]
    output = _index_inputs.output_path(output, storage_root, sources)
    output.mkdir(mode=0o700)
    files = []
    for number, row in enumerate(declared['files']):
        if row['state'] != 'listed':
            raise ValueError('capture requires listed sources')
        frozen = _index_inputs.capture_file(row['path'], output / f'source-{number}')
        if frozen['identity'] != {key: row[key] for key in ('device', 'inode')} or frozen['size'] != row['size']:
            raise ValueError('source differs from selected discovery span')
        files.append({**frozen, 'harness': row['harness'], 'copy': row.get('copy'),
                      'path_facts': row.get('path_facts')})
    side_inputs = []
    for number, row in enumerate(declared.get('side_inputs', [])):
        freeze = {'sqlite': _index_inputs.capture_sqlite, 'bytes': _index_inputs.capture_file}[row['format']]
        side_inputs.append(freeze(row['path'], output / f'side-{number}'))
    manifest = output / 'capture.json'
    manifest.write_text(json.dumps({'schema': 'obs-index-pilot/1', 'complete': True,
        'roots': declared['roots'], 'files': files, 'side_inputs': side_inputs}, indent=2) + '\n')
    return {'path': str(manifest), 'sha256': _index_inputs.digest(manifest)}


def _job(job, path, *, blind=False, timeout=18000):
    if not blind and job['mode'] == 'pipeline':
        job = {**job, 'env': {**job['env'],
                             'FROZEN_REFUSAL_DIAGNOSTIC': str(path.with_suffix('.provider-refusal.json'))}}
    path.write_text(json.dumps(job, sort_keys=True) + '\n')
    command = [sys.executable, '-B', '-S', str(WORKER), str(path)]
    if blind:
        return _blind(command, env=job['env'], cwd=path.parent, timeout=timeout)
    with path.with_suffix('.stderr.log').open('wb') as stderr:
        processes = []
        try:
            process = _launch(processes, command, env=job['env'], cwd=path.parent,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=stderr, start_new_session=True)
            status = process.wait(timeout=timeout)
        finally:
            with _cleanup():
                for process in processes:
                    _reap(process)
    receipt_path = Path(job['receipt'])
    refused = job['mode'] != 'live-index' and Path(job['env']['FROZEN_REFUSALS']).exists()
    if status != 0 or refused:
        message = f'pipeline worker failed with status {status}: {path}'
        if refused:
            message += ' (provider_status=64)'
        if job['mode'] == 'pipeline' and receipt_path.is_file():
            try:
                failures = json.loads(receipt_path.read_text()).get('completion_failures', {})
            except (OSError, ValueError) as error:
                raise ValueError(message + ' (failure receipt unreadable)') from error
            if failures:
                message += ' (' + '; '.join(f'{phase}={",".join(checks)}'
                                           for phase, checks in failures.items()) + ')'
        raise ValueError(message)
    receipt = json.loads(receipt_path.read_text())
    if type(receipt['status']) is not int or receipt['status'] != 0 or receipt['result']['complete'] is not True:
        raise ValueError('incomplete pipeline receipt')
    return receipt


def _publish(path, value):
    """Publish once after all bytes are durable; interrupted writes remain unqualified."""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.pending-', delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(value, handle, sort_keys=True)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(0o400)
    os.link(temporary, path)  # Never replace a successful receipt.
    temporary.unlink()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _descriptor(path):
    return {'path': str(path), 'sha256': _index_inputs.digest(path)}


def _completed(path, declaration, captures, layout):
    """Read only receipt metadata and opaque hashes, never database content."""
    if not path.exists():
        return None
    receipt = json.loads(path.read_text())
    if (receipt.get('schema') != 'obs-index-cutover-job/1'
            or receipt.get('declaration') != declaration
            or type(receipt.get('exit_status')) is not int or receipt['exit_status'] != 0):
        raise ValueError('completed job receipt differs from exact declaration')
    database = _checked_file(receipt['database'])
    state = database.parent
    expected_parent = path.parent.parent.parent / 'attempts' / declaration['side'] / declaration['schedule']['name']
    if (state.parent != expected_parent.resolve() or re.fullmatch('[1-9][0-9]*', state.name) is None
            or database.name != 'index.sqlite'):
        raise ValueError('completed worker declaration has wrong schedule attempt')
    if any(Path(str(database) + suffix).exists() for suffix in ('-wal', '-journal')):
        raise ValueError('completed output has uncheckpointed writes')
    _checked_file(receipt['trace'])
    if len(receipt['steps']) != len(declaration['schedule']['steps']):
        raise ValueError('completed job receipt has incomplete steps')
    observed = []
    for number, step in enumerate(receipt['steps']):
        job = json.loads(_checked_file(step['job']).read_text())
        input_step = declaration['schedule']['steps'][number]
        # _job adds the nonblind pipeline step's private refusal diagnostic path.
        expected = {**declaration['common'],
                    'env': {**declaration['common']['env'], 'FROZEN_REFUSALS': str(state / 'provider-refusals.status'),
                            'FROZEN_REFUSAL_DIAGNOSTIC': str((state / ('step-' + str(number) + '.job.json'))
                                                         .with_suffix('.provider-refusal.json'))},
                    'checkout': declaration['binding']['checkouts'][declaration['side']],
                    'side': declaration['side'], 'route': declaration['route'],
                    'mode': 'pipeline', 'state': str(state),
                    'job_id': declaration['side'] + '/' + declaration['schedule']['name'],
                    'step_number': number, 'input_step': input_step,
                    'files': _expected_files(captures[input_step['capture']], input_step, layout, state, number),
                    'full': number == 0, 'trace': str(state / 'flushes.json'),
                    'receipt': str(state / ('step-' + str(number) + '.receipt.json'))}
        if (job != expected
                or step['job']['path'] != str(state / ('step-' + str(number) + '.job.json'))
                or step['receipt']['path'] != expected['receipt']
                or receipt['trace']['path'] != expected['trace']):
            raise ValueError('completed receipt differs from worker declaration')
        result = json.loads(_checked_file(step['receipt']).read_text())
        if (type(result.get('status')) is not int or result['status'] != 0
                or result.get('result', {}).get('complete') is not True):
            raise ValueError('completed job contains failed worker receipt')
        observed.append(result)
    if receipt['results'] != observed:
        raise ValueError('completed receipt summary differs from worker evidence')
    return receipt


def _attempt(output, side, schedule, checkout, common, captures, layout, manifest, timeout):
    parent = output / 'attempts' / side / schedule['name']
    parent.mkdir(parents=True, exist_ok=True)
    # A failed or interrupted attempt stays discoverable, with all partial outputs.
    number = 1
    while (parent / str(number)).exists():
        number += 1
    state = parent / str(number)
    state.mkdir(mode=0o700)
    shutil.copyfile(_checked_file(manifest['starting_index']), state / 'index.sqlite')
    (state / 'index.sqlite').chmod(0o600)
    shutil.copyfile(_checked_file(common['dependencies']['judgments']), state / 'followup-judgments.jsonl')
    steps, results = [], []
    deadline = time.monotonic() + timeout
    for number, step in enumerate(schedule['steps']):
        files = _materialize(captures[step['capture']], step, layout, state, number)
        job = {**common, 'env': {**common['env'], 'FROZEN_REFUSALS': str(state / 'provider-refusals.status')},
               'checkout': str(Path(checkout).resolve()), 'side': side,
               'route': _build_route(manifest, side),
               'mode': 'pipeline', 'state': str(state), 'full': number == 0,
               'job_id': side + '/' + schedule['name'], 'step_number': number, 'input_step': step,
               'files': files, 'trace': str(state / 'flushes.json'),
               'receipt': str(state / ('step-' + str(number) + '.receipt.json'))}
        path = state / ('step-' + str(number) + '.job.json')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('cutover job exceeded worker timeout')
        results.append(_job(job, path, timeout=remaining))
        steps.append({'job': _descriptor(path), 'receipt': _descriptor(Path(job['receipt']))})
    # Candidate runs have no native flush trace; their receipt still binds an explicit empty trace.
    trace = state / 'flushes.json'
    if side == 'new':
        _publish(trace, {})
    database = state / 'index.sqlite'
    if any(Path(str(database) + suffix).exists() for suffix in ('-wal', '-journal')):
        raise ValueError('completed output has uncheckpointed writes')
    return {'steps': steps, 'results': results, 'database': _descriptor(database),
            'trace': _descriptor(trace), 'exit_status': 0}


def run(inputs: Path, output: Path, *, old_checkout: Path, new_checkout: Path,
        decoder_revision: str, now_ms: int, hostname: str, resume: bool = False,
        worker_timeout: int = 18000, jobs: list[str] | None = None) -> dict:
    if type(worker_timeout) is not int or not 0 < worker_timeout <= 18000:
        raise ValueError('worker_timeout must be between 1 and 18000 seconds')
    # A blind attempt is terminal: another invocation must not reopen comparison databases.
    if (Path(output) / 'trial-started.json').exists():
        raise ValueError('trial verification already started; retain its verdict without database inspection')
    manifest, captures, dependencies, identities, output = _validate(
        inputs, output, old_checkout, new_checkout, decoder_revision, now_ms, hostname, resume=resume)
    schedules = sorted(manifest['schedules'], key=lambda row: row['name'] != 'full')
    declared = [side + '/' + schedule['name'] for side in ('old', 'new') for schedule in schedules]
    selected = declared + ['verify'] if jobs is None else jobs
    if (not selected or len(selected) != len(set(selected))
            or any(job not in declared + ['verify'] for job in selected)):
        raise ValueError('unknown, empty or duplicate job selection')
    if output.exists() and not resume:
        raise ValueError('cutover output must be fresh; use --resume')
    output.mkdir(mode=0o700, exist_ok=resume)
    with _termination(), (output / 'run.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (output / 'trial-started.json').exists():
            raise ValueError('trial verification already started')
        binding = {'identities': identities, 'fixed': manifest['fixed'],
                   'decoder_revision': decoder_revision,
                   'checkouts': {'old': str(Path(old_checkout).resolve()), 'new': str(Path(new_checkout).resolve())},
                   'schedules': schedules, 'jobs': declared}
        binding_path = output / 'binding.json'
        if binding_path.exists():
            saved = json.loads(binding_path.read_text())
            if saved['binding'] != binding:
                raise ValueError('resume binding differs from exact inputs')
            context = json.loads(_checked_file(saved['context']).read_text())
            layout, common = context['layout'], context['common']
            for slot, identity in context['slots'].items():
                info = Path(slot).stat()
                if [info.st_dev, info.st_ino] != identity:
                    raise ValueError('resume source slot identity changed')
            for descriptor in context['prepared']:
                _checked_file(descriptor)
        else:
            if any(path.name != 'run.lock' for path in output.iterdir()):
                raise ValueError('unbound partial preparation; preserve and use a fresh output')
            layout = _layout(captures, output, manifest['fixed']['source_home'], manifest.get('archive_roots', []))
            env, copied_dependencies = _environment(output, layout, dependencies)
            common = {'env': env, 'dependencies': copied_dependencies, 'roots': layout['roots'],
                      'archives': layout['archives'], 'now_ms': now_ms, 'hostname': hostname,
                      'decoder_revision': decoder_revision}
            context = {'layout': layout, 'common': common,
                       'slots': {slot: [Path(slot).stat().st_dev, Path(slot).stat().st_ino]
                                 for slot in layout['slots'].values()},
                       'prepared': [_descriptor(path) for path in sorted((output / 'dependencies').rglob('*'))
                                    if path.is_file()]}
            _publish(output / 'context.json', context)
            _publish(binding_path, {'binding': binding, 'context': _descriptor(output / 'context.json')})
        (output / 'receipts').mkdir(exist_ok=True)
        completed = {}
        declarations = {side + '/' + schedule['name']: {
            'binding': binding, 'common': common, 'side': side, 'route': _build_route(manifest, side),
            'schedule': schedule, 'worker_timeout': worker_timeout}
            for side in ('old', 'new') for schedule in schedules}
        for job_id in declared:
            receipt = _completed(output / 'receipts' / (job_id + '.json'), declarations[job_id], captures, layout)
            if receipt is not None:
                completed[job_id] = receipt
        for side, checkout in (('old', old_checkout), ('new', new_checkout)):
            if side == 'new' and any(name.startswith('new/') for name in selected):
                if any('old/' + schedule['name'] not in completed for schedule in schedules):
                    raise ValueError('all old required job receipts must precede candidate jobs')
                full_trace = json.loads(_checked_file(completed['old/full']['trace']).read_text())
                explanations = {schedule['name']: _index_compare.explain_flushes(full_trace,
                    json.loads(_checked_file(completed['old/' + schedule['name']]['trace']).read_text()))
                    for schedule in schedules}
                frozen_explanations = output / 'claude-explanations.json'
                if frozen_explanations.exists():
                    if json.loads(frozen_explanations.read_text()) != explanations:
                        raise ValueError('frozen Claude explanation changed')
                else:
                    _publish(frozen_explanations, explanations)
            for schedule in schedules:
                job_id = side + '/' + schedule['name']
                if job_id not in selected or job_id in completed:
                    continue
                receipt = _attempt(output, side, schedule, checkout, common, captures, layout, manifest, worker_timeout)
                # Long workers must not make the frozen-source checks stale.
                current = _validate(inputs, output, old_checkout, new_checkout, decoder_revision,
                                    now_ms, hostname, resume=True)[3]
                if current != identities:
                    raise ValueError('frozen inputs changed during worker')
                receipt = {'schema': 'obs-index-cutover-job/1', 'declaration': declarations[job_id], **receipt}
                path = output / 'receipts' / (job_id + '.json')
                _publish(path, receipt)
                completed[job_id] = _completed(path, declarations[job_id], captures, layout)
        missing = [job for job in declared if job not in completed]
        if 'verify' not in selected:
            return {'schema': 'obs-index-cutover-result/1', 'status': 'incomplete', 'ok': False,
                    'certifies_outcomes_or_trial': False, 'completed_jobs': list(completed),
                    'required_jobs': declared, 'remaining_jobs': missing + ['verify'], 'identities': identities}
        if missing:
            raise ValueError('verify requires all required job receipts: ' + ', '.join(missing))
        states = {side: {schedule['name']: Path(completed[side + '/' + schedule['name']]['database']['path'])
                         for schedule in schedules} for side in ('old', 'new')}
        runs = {side: {schedule['name']: completed[side + '/' + schedule['name']]['results']
                       for schedule in schedules} for side in ('old', 'new')}
        full_trace = json.loads(_checked_file(completed['old/full']['trace']).read_text())
        explanations = {schedule['name']: _index_compare.explain_flushes(full_trace,
            json.loads(_checked_file(completed['old/' + schedule['name']]['trace']).read_text()))
            for schedule in schedules}
        if json.loads((output / 'claude-explanations.json').read_text()) != explanations:
            raise ValueError('frozen Claude explanation changed')
        return _verify(inputs, output, old_checkout, new_checkout, manifest, identities, dependencies,
                       common, schedules, states, runs, explanations)


def _certifies(comparisons, replays, trial_equal):
    """Whole-index equality, the Claude traced EOF vector, exact Codex and agy replays and
    equal trial digests; there is no whole-index `preserved` fallback."""
    return (bool(comparisons) and all(row['equal'] for row in comparisons.values())
            and all(row['historical_explanation_matches'] is True
                    and all(row[harness] == {'old_equal': True, 'new_equal': True} for harness in ('codex', 'agy'))
                    for row in replays.values())
            and bool(trial_equal) and all(trial_equal.values()))


def _verify(inputs, output, old_checkout, new_checkout, manifest, identities, dependencies,
            common, schedules, states, runs, explanations):
    now_ms, hostname, env = common['now_ms'], common['hostname'], common['env']
    comparisons, replays = {}, {}
    for schedule in schedules:
        name = schedule['name']
        comparisons[name] = _index_compare.summarize(states['old'][name], states['new'][name])
        exact = {harness: _index_compare.harness_replay(harness, states['old']['full'], states['old'][name],
                                                         states['new']['full'], states['new'][name])
                 for harness in ('codex', 'agy')}
        diagnostic = _index_compare.historical(states['old']['full'], states['old'][name],
                                                states['new']['full'], states['new'][name])
        replays[name] = {**exact, 'old_full_equal': diagnostic['old_full_vs_replay']['equal'],
                         'new_full_equal': diagnostic['new_full_vs_replay']['equal'],
                         'historical_explanation_matches': _index_compare.matches_explanation(
                             diagnostic, explanations[name]),
                         'expected_flushes': len(explanations[name]['extra_flushes']),
                         'expected_vector_sha256': hashlib.sha256(json.dumps(
                             explanations[name], sort_keys=True).encode()).hexdigest()}
    # No DB inspection occurs below this line, even after a failed or unequal digest.
    # Long replays must not turn the preparation checks into stale source evidence.
    if _index_inputs.digest(inputs) != identities['inputs_sha256']:
        raise ValueError('cutover manifest changed during replay')
    for side, checkout in (('old', old_checkout), ('new', new_checkout)):
        current = _build_state(checkout, manifest, side)
        if current != identities[side]:
            raise ValueError('selected build changed during replay')
    if 'verifier' in manifest and _build_identity(WORKER.parents[3], manifest['verifier']) != identities['verifier']:
        raise ValueError('verification source changed during replay')
    for entry in manifest.get('verification_helpers', []):
        _checked_file(entry)
    for descriptor in manifest['captures']:
        _index_inputs.load(_checked_file(descriptor))
    if _trial_source(manifest['trial']) != identities['trial']:
        raise ValueError('decoder/trial source changed during replay')
    for descriptor in (manifest['dependencies'], manifest['starting_index'], *_descriptors(dependencies)):
        _checked_file(descriptor)
    _publish(output / 'trial-started.json', {'identities': identities})
    trial = {'census': {}, 'outcomes': {}}
    for side, checkout in (('old', old_checkout), ('new', new_checkout)):
        trial['census'][side] = _blind([sys.executable, '-B', '-S',
                                        str(Path(manifest['trial']['checkout']) / 'bin/trial-arm'),
                                        'census', 'flow-trial-1'], env=env, cwd=output)
    for side, checkout in (('old', old_checkout), ('new', new_checkout)):
        job = {**common, 'checkout': str(Path(checkout).resolve()), 'route': _build_route(manifest, side), 'mode': 'cli',
               'state': str(states[side]['full'].parent),
               'since': identities['trial']['since'], 'until': identities['trial']['until'],
               'receipt': str(output / (side + '-cli.receipt.json'))}
        trial['outcomes'][side] = _job(job, output / (side + '-cli.job.json'), blind=True)
    trial_equal = {name: _trial_equal(pair['old'], pair['new']) for name, pair in trial.items()}
    trial_verdict = _trial_verdict(trial)
    result = {'schema': 'obs-index-cutover-result/1', 'identities': identities,
              'clock': {'now_ms': now_ms, 'hostname': hostname}, 'runs': runs,
              'comparisons': comparisons, 'replays': replays, 'trial': trial,
              'trial_equal': trial_equal, 'trial_status': trial_verdict['status'],
              'wait_for_readout': trial_verdict['status'] == 'unequal',
              'certifies_outcomes_or_trial': _certifies(comparisons, replays, trial_equal)}
    result['ok'] = result['certifies_outcomes_or_trial']
    result['status'] = 'qualified' if result['ok'] else 'failed'
    (output / 'result.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    return result
