"""Content and effective side-input guards for a real-index trial window."""
import hashlib
import json
import math
import os
from pathlib import Path
import tomllib

from obs.evidence import followups
from obs.harness import stores
from obs.pilots import _index_inputs, _window_support
from obs.work import registry, task_records
from obs.timing import tt_runs

# The harness population the index-window pilot was recorded over;
# Pi joined obs's public harnesses later (obs-5cff80) and stays outside it.
WINDOW_HARNESSES = ('claude-code', 'codex', 'agy')


def _bound(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    return {**value, 'sha256': hashlib.sha256(encoded).hexdigest()}


def observe_stores(env, checkout):
    """S: every source path's stat plus producer-resolved effective side fingerprints."""
    discovered = stores.discover(env, checkout, harnesses=WINDOW_HARNESSES)
    stores.discovered_files(discovered)  # Fail on incomplete discovery, including mirrors.
    roots = sorted({row['path'] for row in discovered if row['object'] == 'root'})
    transcripts = {}
    for given in roots:
        root = Path(given)
        for path in sorted(root.rglob('*')):
            if path.is_dir() and not path.is_symlink():
                continue
            info = path.lstat()
            transcripts[str(path)] = {'size': info.st_size, 'mtime_ns': info.st_mtime_ns,
                'inode': info.st_ino, 'device': info.st_dev,
                'link': os.readlink(path) if path.is_symlink() else None}
    side_inputs = {row['path']: row.get('side_inputs') for row in discovered if row['object'] == 'file'}
    return _bound({'roots': roots, 'transcripts': transcripts, 'side_inputs': side_inputs,
                   'newest_mtime_ns': max((row['mtime_ns'] for row in transcripts.values()), default=0)})


def _link(directory):
    """A checkout's worktree link as its own text and where it resolves now."""
    link = Path(directory) / '.worktrees'
    return f'{os.readlink(link)}\0{os.path.realpath(link)}' if link.is_symlink() else '-'


def observe_inputs(env, state):
    """R: exact bytes/absence of records/configs/registry/tt/judgments and link observations."""
    roots = registry.registry(env)
    layouts = task_records.layouts(env)
    if set(roots) - layouts.keys():
        raise ValueError('missing task layout in window inputs')
    worktrees = stores.worktrees(roots)
    if any(paths is None for paths in worktrees.values()):
        raise ValueError('incomplete worktree observations')
    files = {}
    def observe(path):
        if path is None:
            return
        path = Path(path)
        files[str(path)] = _index_inputs.digest(path) if path.is_file() else None
    observe(registry.registry_path(env))
    links, removed = {}, {}
    for prefix, root in sorted(roots.items()):
        home, kind = layouts[prefix]
        checkouts = {root, *(worktrees[prefix] if kind == 'in-tree' else [])}
        for checkout in sorted(checkouts):
            removed[str(checkout)] = task_records.removed(checkout)
            links[str(checkout)] = _link(checkout)
        for base in {root, home, *checkouts}:
            config = base / 'tasks/.config.toml'
            observe(config)
            if config.is_file():
                checkout = tomllib.loads(config.read_text()).get('checkout', {}).get('path')
                if isinstance(checkout, str):
                    linked = base / checkout
                    links[str(linked)] = _link(linked)
            record_dir = base / 'tasks'
            # Include archives and record-side inputs; attachment changes conservatively void R.
            for path in sorted(record_dir.rglob('*')):
                if path.is_file():
                    observe(path)
    observe(tt_runs.source_path(env))
    observe(Path(state) / followups.FILE)
    return _bound({'files': files, 'links': links, 'removed': removed})


def window_equal(store_before, inputs_before, store_after, inputs_after):
    return (store_before['sha256'] == store_after['sha256']
            and inputs_before['sha256'] == inputs_after['sha256'])


def _last_run(state):
    """When the latest complete index run started, or None without one."""
    import sqlite3
    from contextlib import closing
    path = Path(state) / 'index.sqlite'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute('SELECT started_ms FROM index_runs WHERE complete=1 '
                           'ORDER BY finished_ms DESC, started_ms DESC LIMIT 1').fetchone()
    return row[0] if row else None



def regular_index_ready(state, newest_mtime_ns, env):
    """The regular unit has finished and its latest complete run started after the stores'
    newest write: a run that had already passed a file when it changed does not cover it."""
    import subprocess
    observed = subprocess.run(['/usr/bin/systemctl', '--user', 'show', 'obs-index.service',
        '--property=ActiveState,Result,ExecMainStatus'], env=env, capture_output=True,
        text=True, check=True, timeout=10)
    fields = dict(line.split('=', 1) for line in observed.stdout.splitlines())
    if fields['ActiveState'] in ('active', 'activating', 'deactivating', 'reloading'):
        return False
    if (fields['ActiveState'] != 'inactive' or fields['Result'] != 'success'
            or fields['ExecMainStatus'] != '0'):
        raise ValueError('regular main index service failed: ' + repr(fields))
    started = _last_run(state)
    return started is not None and started * 1_000_000 > newest_mtime_ns

def _index_schema(path):
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as conn:
        return conn.execute('PRAGMA user_version').fetchone()[0]


def _build_schema(checkout, env):
    """The index schema a build reads and writes, asked of that build's own source."""
    import subprocess
    import sys
    found = subprocess.run([sys.executable, '-B', '-S', '-c',
        'import sys; sys.path.insert(0, sys.argv[1]); from obs.index import db; print(db.CURRENT_SCHEMA)',
        str(Path(checkout) / 'src')], env=env, capture_output=True, text=True, check=True, timeout=30)
    return int(found.stdout)


def run(manifest_path, output, live_state, env, *, wait_minutes, null_only=False, keep_copies=False):
    """One foreground window: regular baseline, backup, null control and optional candidate."""
    import shutil
    import sqlite3
    import sys
    import time
    from contextlib import closing
    if not math.isfinite(wait_minutes) or wait_minutes < 0:
        raise ValueError('wait_minutes must be finite and nonnegative')
    manifest = json.loads(Path(manifest_path).read_text())
    binding = _index_inputs.digest(manifest_path)
    checkouts = {side: Path(manifest['builds'][side]['checkout']) for side in ('old', 'new')}
    identities = {side: _window_support._build_state(path, manifest, side) for side, path in checkouts.items()}
    trial_source = _window_support._trial_source(manifest['trial'])
    output = _index_inputs.output_path(output, manifest['storage_root'],
        [live_state, manifest_path, *checkouts.values(), Path(manifest['trial']['checkout'])])
    # The old build must be the code that maintains this index. A newer index can
    # never be read by it, so refuse before S and the wait for the regular service.
    old_schema = _build_schema(checkouts['old'], env)
    live_schema = _index_schema(Path(live_state) / 'index.sqlite')
    if live_schema > old_schema:
        raise ValueError(f'live index is at schema {live_schema}; the old build reads schema {old_schema}: '
                         'bind the old side to the code the regular service runs')
    output.mkdir(mode=0o700)
    started = time.monotonic()
    result = {'schema': 'obs-index-window/1', 'builds': identities, 'trial_source': trial_source,
              'manifest_sha256': binding, 'status': 'running'}
    def save():
        result['elapsed_seconds'] = time.monotonic() - started
        (output / 'result.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    try:
        stores_before = observe_stores(env, checkouts['new'])
        inputs_before = observe_inputs(env, live_state)
        result.update(S=stores_before, R=inputs_before); save()
        deadline = time.monotonic() + wait_minutes * 60
        # Observe the regular timer only. This function never starts a service or timer.
        while True:
            if regular_index_ready(Path(live_state), stores_before['newest_mtime_ns'], env):
                break
            if time.monotonic() >= deadline:
                raise ValueError('regular main index has not yet covered S; no service was triggered')
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        snapshot = _index_inputs.capture_sqlite(Path(live_state) / 'index.sqlite', output / 'B.sqlite')
        (output / 'B.sqlite').chmod(0o600)
        result['B'] = snapshot
        if _index_schema(output / 'B.sqlite') != old_schema:
            raise ValueError(f'baseline copy is at schema {_index_schema(output / "B.sqlite")}; '
                             f'the old build reads schema {old_schema}')
        with closing(sqlite3.connect((output / 'B.sqlite').as_uri() + '?mode=ro', uri=True)) as conn:
            now_ms = conn.execute('SELECT MAX(derived_at_ms) FROM outcome_derivations').fetchone()[0]
        if type(now_ms) is not int:
            raise ValueError('baseline has no derivation clock')
        result['clock'] = {'now_ms': now_ms, 'hostname': manifest['hostname']}
        states = {}
        for side in ('baseline', 'null', 'new'):
            state = output / side; state.mkdir(mode=0o700)
            shutil.copyfile(output / 'B.sqlite', state / 'index.sqlite')
            (state / 'index.sqlite').chmod(0o600)
            judgments = Path(live_state) / followups.FILE
            if judgments.is_file():
                shutil.copyfile(judgments, state / followups.FILE)
                (state / followups.FILE).chmod(0o600)
            states[side] = state
        for suffix in ('', '-wal', '-shm'):
            (output / f'B.sqlite{suffix}').unlink(missing_ok=True)
        baseline_hash = _index_inputs.digest(states['baseline'] / 'index.sqlite')
        def commands(build_side, state, label):
            command_env = {**env, 'XDG_STATE_HOME': str(state.parent / 'xdg')}
            job = {'checkout': str(checkouts[build_side]), 'env': command_env,
                   'mode': 'cli', 'route': 'decoder', 'state': str(state),
                   **result['clock'], 'since': trial_source['since'], 'until': trial_source['until'],
                   'receipt': str(output / (label + '-cli.receipt.json'))}
            census = _window_support._blind([sys.executable, '-B', '-S',
                str(Path(manifest['trial']['checkout']) / 'bin/trial-arm'), 'census', 'flow-trial-1'],
                env=command_env, cwd=output)
            outcomes = _window_support._job(job, output / (label + '-cli.job.json'), blind=True)
            return {'census': census, 'outcomes': outcomes}
        baseline = commands('old', states['baseline'], 'baseline')
        result['baseline'] = baseline; save()
        def update(build_side, state, label):
            command_env = {**env, 'XDG_STATE_HOME': str(output / 'scratch-xdg-state')}
            job = {'checkout': str(checkouts[build_side]), 'env': command_env, 'mode': 'live-index',
                   'route': 'decoder', 'state': str(state), **result['clock'],
                   'receipt': str(output / (label + '-update.receipt.json'))}
            return _window_support._job(job, output / (label + '-update.job.json'))
        result['null_update'] = update('old', states['null'], 'null')
        null = commands('old', states['null'], 'null')
        null_verdict = _window_support._trial_verdict({key: {'old': baseline[key], 'new': null[key]} for key in baseline})
        result['null'] = {'outputs': null, **null_verdict}; save()
        if null_verdict['status'] != 'equal':
            result['status'] = 'null_' + null_verdict['status']
        elif null_only:
            result['status'] = 'null_equal'
        else:
            result['new_update'] = update('new', states['new'], 'new')
            candidate = commands('new', states['new'], 'new')
            verdict = _window_support._trial_verdict({key: {'old': baseline[key], 'new': candidate[key]} for key in baseline})
            result['candidate'] = {'outputs': candidate, **verdict}
            result['status'] = verdict['status']
        if _index_inputs.digest(states['baseline'] / 'index.sqlite') != baseline_hash:
            raise ValueError('untouched baseline changed')
        stores_after = observe_stores(env, checkouts['new'])
        inputs_after = observe_inputs(env, live_state)
        result['after'] = {'S': stores_after, 'R': inputs_after}
        if not window_equal(stores_before, inputs_before, stores_after, inputs_after):
            # A changed window voids the run: its digests are not evidence and are not kept.
            for key in ('baseline', 'null', 'candidate'):
                result.pop(key, None)
            result['status'] = 'void_inputs_changed'
        if _index_inputs.digest(manifest_path) != binding:
            raise ValueError('window manifest changed')
        for side, path in checkouts.items():
            if _window_support._build_state(path, manifest, side) != identities[side]:
                raise ValueError('selected source changed during window')
        if _window_support._trial_source(manifest['trial']) != trial_source:
            raise ValueError('trial source changed during window')
        if not keep_copies and result['status'] in ('equal', 'null_equal', 'void_inputs_changed'):
            for directory in (*states.values(), output / 'xdg', output / 'scratch-xdg-state'):
                if directory.exists():
                    shutil.rmtree(directory)
        save()
        return result
    except BaseException as error:
        result.update(status='execution_failure', failure=type(error).__name__, detail=str(error))
        save()
        raise
