"""Disposable producer histories; never use the invoking user's configuration."""
import json
import socket
import subprocess
from pathlib import Path


def isolated_env(root, producer):
    env = dict(PATH=str(root / 'bin') + ':/usr/bin:/bin', HOME=str(root / 'home'), USER='fixture',
               XDG_CONFIG_HOME=str(root / 'config'), XDG_STATE_HOME=str(root / 'state'),
               XDG_DATA_HOME=str(root / 'data'), WORK_ROOT=str(root / 'work'),
               GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
               GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
               GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid',
               TASKS_SESSION='retained-producer-fixture')
    for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'WORK_ROOT'):
        Path(env[key]).mkdir()
    (root / 'bin').mkdir()
    (root / 'bin/tasks').symlink_to(producer.resolve(strict=True))
    return env


def _prepare(root, producer, *, cross_prefix=False, shared_records=False):
    env = isolated_env(root, producer)
    producer = producer.resolve(strict=True)

    def invoke(argv, *, cwd=root, check=True):
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
        if check and result.returncode:
            raise AssertionError((argv, result.returncode, result.stdout, result.stderr))
        return result

    def git(repo, *args):
        return invoke(['git', '-C', str(repo), *args]).stdout.strip()

    def tasks(repo, *args):
        return json.loads(invoke([str(producer), '-C', str(repo), *args]).stdout)

    checkouts, records, ids = [], [], []
    for prefix in (('demo', 'other') if cross_prefix else ('demo',)):
        repo = root / prefix
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        assert Path(git(repo, 'rev-parse', '--show-toplevel')) == repo
        assert Path(git(repo, 'rev-parse', '--absolute-git-dir')).is_relative_to(repo)
        args = ['init', '--prefix', prefix]
        if shared_records and checkouts:
            args += ['--records', str(checkouts[0])]
        tasks(repo, *args)
        record = checkouts[0] / prefix if shared_records and checkouts else repo
        config = record / 'tasks/.config.toml'
        if '[git]' not in config.read_text():
            config.write_text(config.read_text() + '\n[git]\ncommit = true\n')
        git(record, 'add', '.')
        git(record, 'commit', '-qm', 'test: configure disposable producer project')
        checkouts.append(repo)
        records.append(record)
        for role in (('Sender', 'Receiver') if not cross_prefix else (prefix,)):
            task = tasks(repo, 'add', role)['id']
            tasks(repo, 'start', task)
            ids.append(task)
    if not cross_prefix:
        checkouts.append(checkouts[0])
        records.append(records[0])
    sender, receiver = ids
    payload = root / 'payload'
    payload.write_text('synthetic payload')
    host = socket.gethostname()

    def state(repo, task):
        return tasks(repo, 'retained', 'state', task)

    request = dict(version=1, operation_id='1' * 32, host=host,
                   inputs=[dict(task=sender, basis=state(checkouts[0], sender)['basis'])],
                   declarations=[dict(kind='evidence', path=str(payload), purpose='Fixture evidence',
                                      cleanup_trigger='Disposable test completes')])
    checkpoint = root / 'checkpoint.json'
    checkpoint.write_text(json.dumps(request))
    result = tasks(checkouts[0], 'retained', 'checkpoint', sender, '--request', str(checkpoint))
    assert result['outcome'] == 'verified', result
    request = dict(version=1, operation_id='a' * 32, host=host,
                   inputs=[dict(task=t, basis=state(repo, t)['basis'])
                           for repo, t in zip(checkouts, ids)],
                   items=[state(checkouts[0], sender)['items'][0]['identity']],
                   purpose='Continue fixture review', cleanup_trigger='Disposable test completes')
    transfer = root / 'transfer.json'
    transfer.write_text(json.dumps(request))

    def run(argv, **kwargs):
        return subprocess.run(argv, cwd=checkouts[0], **kwargs)

    return dict(env=env, checkout=checkouts[0], records=records, sender=sender,
                receiver=receiver, tasks=tasks, git=git, run=run, invoke=invoke,
                checkouts=checkouts, payload=payload, transfer=transfer)


def transfer_fixture(root, producer, *, cross_prefix=False, shared_records=False):
    f = _prepare(root, producer, cross_prefix=cross_prefix, shared_records=shared_records)
    result = f['tasks'](f['checkout'], 'retained', 'transfer', f['sender'], f['receiver'],
                        '--request', str(f['transfer']))
    assert result['outcome'] == 'transferred', result
    return f


def reconciled_fixture(root, producer):
    f = _prepare(root, producer)
    f['env']['TASKS_RETAINED_STOP_AFTER'] = 'receiver_published'
    try:
        stopped = f['invoke']([str(producer.resolve()), '-C', str(f['checkout']),
                              'retained', 'transfer', f['sender'], f['receiver'],
                              '--request', str(f['transfer'])], check=False)
    finally:
        del f['env']['TASKS_RETAINED_STOP_AFTER']
    assert stopped.returncode == 86, (stopped.returncode, stopped.stdout, stopped.stderr)
    receiver = f['tasks'](f['checkout'], 'retained', 'state', f['receiver'])
    assert any(o['note']['phase'] == 'receiver_published' for o in receiver['operations'])
    f['payload'].unlink()
    request = dict(version=1, operation=dict(coordinator=f['sender'], operation_id='a' * 32),
                   reconciliation_id='b' * 32,
                   inputs=[dict(task=t, basis=f['tasks'](repo, 'retained', 'state', t)['basis'])
                           for repo, t in zip(f['checkouts'], (f['sender'], f['receiver']))],
                   reason='Fixture payload disappeared after interrupted receiver publication')
    directive = root / 'reconcile.json'
    directive.write_text(json.dumps(request))
    result = f['tasks'](f['checkout'], 'retained', 'reconcile', f['sender'],
                        '--request', str(directive))
    assert result['outcome'] == 'reconciled', result
    return f
