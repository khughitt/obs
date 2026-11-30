"""Disposable Git and tasks sources; no host environment, registry or Git config."""
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
DATE = '2026-10-03T00:00:00+00:00'
START = '2026-10-02T00:00:00Z'


def note(text, at=START, **fields):
    return dict(at=at, by='fixture', text=text, **fields)


def show(task_id='demo-000001', owner='feature', status='done', notes=None, **fields):
    return {'task': dict(id=task_id, owner=owner, status=status,
                         updated='2026-10-04T00:00:00Z', completed='2026-10-04T00:00:00Z',
                         notes=notes if notes is not None else [note('started')], **fields),
            'warnings': [], 'files': [], 'inventory': []}


def fixture(root: Path) -> dict:
    env = {'PATH': str(root / 'bin') + ':/usr/bin:/bin', 'HOME': str(root / 'home'),
           'XDG_CONFIG_HOME': str(root / 'config'), 'XDG_STATE_HOME': str(root / 'state'),
           'XDG_DATA_HOME': str(root / 'data'), 'USER': 'fixture', 'WORK_ROOT': str(root / 'work'),
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
           'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid',
           'GIT_AUTHOR_DATE': DATE, 'GIT_COMMITTER_DATE': DATE,
           'FAKE_CLEANUP_INPUT': str(root / 'sources.json'), 'FAKE_CLEANUP_LOG': str(root / 'calls.jsonl')}
    for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'WORK_ROOT'):
        Path(env[key]).mkdir(parents=True)
    (root / 'bin').mkdir()
    code = root / 'repo'; code.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(code)], env=env, check=True)
    top = subprocess.check_output(['git', '-C', str(code), 'rev-parse', '--show-toplevel'], env=env, text=True).strip()
    gd = subprocess.check_output(['git', '-C', str(code), 'rev-parse', '--absolute-git-dir'], env=env, text=True).strip()
    assert Path(top) == code and Path(gd).is_relative_to(code)
    (code / '.gitignore').write_text('.cache/\n.worktrees/\n')
    (code / 'app.py').write_text('base = True\n')
    f = dict(env=env, code_root=code, records_root=code, state_root=root / 'state', calls=[], before=[])
    git(f, 'add', '.')
    git(f, 'commit', '-qm', 'chore: base', date='2026-10-01T00:00:00+00:00')
    (Path(env['XDG_CONFIG_HOME']) / 'tasks').mkdir()
    registry = Path(env['XDG_CONFIG_HOME']) / 'tasks/projects.toml'
    registry.write_text('[projects]\ndemo = ' + json.dumps(str(code)) + '\n')
    f['data'] = {'shows': {str(code): {}}, 'claims': [], 'responses': {}}
    def save():
        Path(env['FAKE_CLEANUP_INPUT']).write_text(json.dumps(f['data']))
    def write_tasks(shows):
        f['data']['shows'][str(f['records_root'])] = shows
        for checkout, copies in f['data']['shows'].items():
            d = Path(checkout) / 'tasks'; d.mkdir(exist_ok=True)
            for task_id, value in copies.items():
                (d / (task_id + '.md')).write_text(json.dumps(value))
        save()
    f.update(save=save, write_tasks=write_tasks)
    save()
    dispatcher = root / 'bin/tasks'
    dispatcher.write_text('#!/usr/bin/python3\nimport sys\nsys.path.insert(0, ' + repr(str(ROOT / 'tests')) + ')\nfrom support.cleanup_fixtures import dispatch\ndispatch()\n')
    dispatcher.chmod(0o755)
    def run(argv, **kwargs):
        f['calls'].append((list(argv), kwargs.get('timeout')))
        for callback in f['before']:
            callback(argv)
        # The collector drops inherited Git context; only these isolated values return.
        clean = {k: v for k, v in kwargs['env'].items() if not k.startswith('GIT_')}
        for key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL',
                    'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL', 'GIT_AUTHOR_DATE', 'GIT_COMMITTER_DATE'):
            clean[key] = env[key]
        kwargs['env'] = clean
        return subprocess.run(argv, **kwargs)
    f['run'] = run
    return f


def git(f, *args, cwd=None, date=DATE):
    env = {key: f['env'][key] for key in (
        'PATH', 'HOME', 'XDG_CONFIG_HOME', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM',
        'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL')}
    env['GIT_AUTHOR_DATE'] = date
    env['GIT_COMMITTER_DATE'] = date
    return subprocess.check_output(['git', '-C', str(cwd or f['code_root']), *args], env=env,
                                   text=True, stderr=subprocess.PIPE).strip()


def feature(f, *, merge=True, name='feature', date=DATE):
    code = f['code_root']; work = code / '.worktrees' / name
    git(f, 'worktree', 'add', '-qb', name, str(work))
    (work / 'app.py').write_text('feature = True\n')
    git(f, 'add', 'app.py', cwd=work)
    git(f, 'commit', '-qm', 'feat: feature', cwd=work, date=date)
    witness = git(f, 'rev-parse', 'HEAD', cwd=work)
    if merge:
        git(f, 'merge', '--no-ff', name, '-qm', 'feat: integrate')
    carrier = git(f, 'rev-parse', 'HEAD')
    (work / '.cache').mkdir(); (work / '.cache/keep.txt').write_text('needed ignored evidence\n')
    return work, witness, carrier


def retained(path, **fields):
    r = dict(host=socket.gethostname(), kind='worktree', path=str(path), state='kept',
             verification='verified', purpose='Review result', next_owner='task:demo-000002',
             cleanup_trigger='After review')
    r.update(fields)
    return 'retained: ' + json.dumps(r)


def fingerprint(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file() and p.name != 'calls.jsonl'}


def dispatch():
    import os
    import runpy
    args = sys.argv[1:]
    if args in (['projects'], ['resolve', '--stdin']):
        name = 'fake_tasks_projects.py' if args == ['projects'] else 'fake_tasks_resolve.py'
        runpy.run_path(str(ROOT / 'tests' / 'support' / name), run_name='__main__')
        return
    data = json.loads(Path(os.environ['FAKE_CLEANUP_INPUT']).read_text())
    with open(os.environ['FAKE_CLEANUP_LOG'], 'a') as log:
        log.write(json.dumps(args) + '\n')
    checkout = None
    if args[:1] == ['-C']:
        checkout, args = args[1], args[2:]
    action = args[0]
    key = f'{checkout}:{action}' if checkout else action
    if key in data['responses']:
        value = data['responses'][key]
        print(json.dumps(value))
        return
    if action == 'claims':
        print(json.dumps({'claims': data['claims']}))
    elif action == 'list':
        if checkout not in data['shows']:
            print(json.dumps({'error': {'kind': 'no_project'}})); sys.exit(1)
        print(json.dumps({'tasks': [{k: v for k, v in s['task'].items() if k != 'notes'}
                                    for s in data['shows'][checkout].values()],
                          'warnings': data.get('list_warnings', {}).get(checkout, [])}))
    elif action == 'show':
        print(json.dumps(data['shows'][checkout][args[1]]))
    else:
        raise AssertionError(args)
