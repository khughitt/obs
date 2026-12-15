"""Blind pipe, process-group reaping, source binding, and worker dispatch for index_window."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import time
import tomllib

from obs.pilots import _index_inputs

WORKER = Path(__file__).resolve().parents[1] / 'commands/_index_cutover_worker.py'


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
                'provider_status': 0}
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
                                    'harness-evidence.toml',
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


def _job(job, path, *, blind=False, timeout=18000):
    if job['mode'] not in ('live-index', 'cli'):
        raise ValueError('unknown trial-window worker mode')
    if blind != (job['mode'] == 'cli'):
        raise ValueError('blind execution applies only to cli worker jobs')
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
    if status != 0:
        raise ValueError(f'worker failed with status {status}: {path}')
    receipt = json.loads(Path(job['receipt']).read_text())
    if type(receipt['status']) is not int or receipt['status'] != 0 or receipt['result']['complete'] is not True:
        raise ValueError('incomplete worker receipt')
    return receipt
