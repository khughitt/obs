"""Explicit current-evidence fixtures; legacy dashboard fixtures keep their old coverage."""
import json
from pathlib import Path
import shlex
import sys

from obs.index import db
from obs.work import join
from support.hq_homes import hq_path
from support.dashboard_fixtures import _insert, add_event, add_file, add_session

HOUR = 3600000
A, B, P = 'demo-00000a', 'demo-00000b', 'demo-000000'
FAKE_RESOLVE = Path(__file__).resolve().parent / 'fake_tasks_resolve.py'
# Synthetic project roots the fake resolver places paths under; never host paths.
REGISTRY = {'demo': '/w/demo', 'ops': '/w/ops'}
OWN, FOREIGN = '/w/demo/plans/p.md', '/w/ops/bin/capture'


def task(conn, task_id=A, parent=None, process='direct', **fields):
    _insert(conn, 'task_records', task_id=task_id, project=task_id.rsplit('-', 1)[0],
            title=task_id, status=fields.pop('status', 'doing'), parent=parent,
            process=process, child_count=0, indexed_at_ms=0,
            evidence_version=join.EVIDENCE_VERSION, **fields)
    conn.execute('UPDATE task_records SET child_count = '
                 '(SELECT COUNT(*) FROM task_records c WHERE c.parent = task_records.task_id)')


def session(conn, file_id=1, sid='s', spans=((0, HOUR),), *, harness='codex',
            parent=None, superseded_by=None):
    add_file(conn, file_id, harness)
    conn.execute('UPDATE files SET size = 1000, byte_offset = 1000, indexed_schema = ?, '
                 'extractors = ?, span_stable = 1, span_sha256 = ?, parser_state = ? '
                 'WHERE file_id = ?',
                 (db.FILE_SCHEMA, db.extractor_stamp(harness), '0' * 64,
                  json.dumps({'identity': {'thread_id': sid, 'ancestors': [], 'conflicts': []}}), file_id))
    add_session(conn, file_id, harness, sid, 'demo', 0, max((b for a, b in spans), default=0),
                parent=parent, subagent=int(parent is not None), superseded_by=superseded_by,
                active_seconds=sum(b-a for a, b in spans) / 1000)
    for n, (start, end) in enumerate(spans):
        _insert(conn, 'activity_intervals', file_id=file_id, harness=harness, session_id=sid,
                start_offset=n*100, end_offset=n*100+50, start_ms=start, end_ms=end)


def candidate(conn, offset, at_ms, *, file_id=1, sid='s', harness='codex', parsed=True,
              tasks=(), paths=(), prefixes=(), seq=0):
    """One content-free `call_candidates` row at a record offset."""
    _insert(conn, 'call_candidates', file_id=file_id, harness=harness, session_id=sid,
            call_id=f'c{offset}.{seq}', record_offset=offset, seq=seq, at_ms=at_ms,
            parsed=int(parsed), tasks=json.dumps(list(tasks)), paths=json.dumps(list(paths)),
            prefixes=json.dumps(list(prefixes)))


def register(root, registry):
    """The fake resolver's `[projects]` registry under `root`'s config home."""
    path = Path(root)/'cfg'/'tasks'/'projects.toml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[projects]\n' + ''.join(f'{k} = "{v}"\n' for k, v in registry.items()))


def resolver_env(root, registry=REGISTRY):
    """An environment built key by key whose `tasks` is the test-only fake resolver over
    `registry`; HOME is an owned empty directory."""
    root = Path(root)
    (root/'bin').mkdir(exist_ok=True)
    (root/'h').mkdir(exist_ok=True)
    shim = root/'bin'/'tasks'
    shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_RESOLVE))} "$@"\n')
    shim.chmod(0o755)
    register(root, registry)
    return {'PATH': hq_path(f"{root/'bin'}:/usr/bin:/bin"), 'HOME': str(root/'h'),
            'XDG_CONFIG_HOME': str(root/'cfg')}


def window(conn, task_id=A, key='codex:s', start=0, end=None, kind='start'):
    n = conn.execute('SELECT COALESCE(MAX(note_index), -1)+1 FROM task_events '
                     'WHERE task_id = ?', (task_id,)).fetchone()[0]
    add_event(conn, task_id, n, start, kind, key)
    if end is not None:
        add_event(conn, task_id, n+1, end, 'close', key, state='done')


def completed(conn, as_of=4*HOUR):
    conn.execute('INSERT INTO index_runs VALUES (?, ?, 1)', (as_of-1000, as_of))


def client_environment(root):
    """Subprocesses see only owned homes and explicitly named fixture values."""
    home, config = root/'home', root/'config'
    home.mkdir(exist_ok=True)
    config.mkdir(exist_ok=True)
    return {'PATH':hq_path(),'HOME':str(home),'XDG_CONFIG_HOME':str(config),
            'USER':'fixture','GIT_CONFIG_GLOBAL':str(root/'gitconfig'),
            'GIT_CONFIG_NOSYSTEM':'1','GIT_AUTHOR_NAME':'Fixture',
            'GIT_AUTHOR_EMAIL':'fixture@example.invalid','GIT_COMMITTER_NAME':'Fixture',
            'GIT_COMMITTER_EMAIL':'fixture@example.invalid'}


def live_task(key=A, parent=None, **fields):
    return {'id':key,'title':'private title credential sentinel','status':'doing',
            'parent':parent,'process':'direct','lane':False,'notes':[],
            'created':'1970-01-01T00:00:00Z','updated':'1970-01-01T00:00:00Z',**fields}


class FakeTasks:
    """Isolated tasks protocol, including ambiguous writes and worktree copies."""
    def __init__(self, root, prefix='demo'):
        self.prefix=prefix
        self.root=root/'project'
        self.root.mkdir()
        self.records=root/'records'
        self.records.mkdir()
        self.kind='detached'
        key=prefix+'-00000a'
        self.tasks={key:live_task(key)}
        self.copies={}
        self.aliases={}
        self.calls=[]
        self.adds=0
        self.timeout_after_add=False
        self.add_warning=False
        self.warning=False
        self.nonobject=False

    def __call__(self, args, **kwargs):
        import copy
        import subprocess
        self.calls.append(args)
        if args[0]=='git':
            if 'worktree' in args:
                return subprocess.CompletedProcess(args,0,'\n'.join(
                    'worktree '+str(p)+'\n' for p in [self.root,*self.copies]),'')
            return subprocess.CompletedProcess(args,1,'','history unavailable')
        if args[:3]==['tasks','resolve','--stdin']:
            results=[]
            for value in kwargs['input'].splitlines():
                canonical=self.aliases.get(value,value)
                is_id='-' in canonical
                prefix=canonical.rsplit('-',1)[0] if is_id else canonical
                results.append({'input':value,'kind':'id' if is_id else 'prefix',
                    'status':'resolved','prefix':prefix,'root':str(self.root),
                    'records':str(self.records),**({'id':canonical} if is_id else {})})
            body={'results':results,'warnings':[]}
        elif args[1]=='projects':
            body={'projects':[{'prefix':self.prefix,'root':str(self.root),
                  'records':str(self.records),'kind':self.kind,'reachable':True}], 'warnings':[]}
        else:
            position=args.index('-C') if '-C' in args else None
            checkout=args[position+1] if position is not None else str(self.root)
            command=args[position+2] if position is not None else args[1]
            rows=self.copies.get(__import__('pathlib').Path(checkout),self.tasks)
            if command=='where':
                body={'project':{'prefix':self.prefix,'root':str(self.root),'checkout':checkout,
                    'records':str(self.records) if self.kind!='in-tree' else checkout,
                    'kind':self.kind},'warnings':[]}
            elif command=='list':
                selected=list(rows.values())
                if '--source' in args:
                    selected=[r for r in selected if r.get('source')==args[args.index('--source')+1]]
                body={'tasks':copy.deepcopy(selected),'warnings':[]}
            elif command=='show':
                key=args[args.index('show')+1]
                if key not in rows:
                    return subprocess.CompletedProcess(args,1,'','missing')
                body={'task':copy.deepcopy(rows[key]),'children':[
                    {'id':r['id']} for r in rows.values() if r.get('parent')==key], 'warnings':[]}
            elif command=='add':
                self.adds+=1
                key=f'{self.prefix}-{0xabcdef+self.adds:06x}'
                created=live_task(key,status='todo',title=args[args.index('add')+1],
                    source=args[args.index('--source')+1],body=args[args.index('--body')+1])
                self.tasks[key]=created
                if self.timeout_after_add:
                    self.timeout_after_add=False
                    raise subprocess.TimeoutExpired(args,30)
                body={'task':copy.deepcopy(created),'warnings':['commit_deferred'] if self.add_warning else []}
            else:
                raise AssertionError(args)
        if self.warning:
            body['warnings']=['credential sentinel']
        return subprocess.CompletedProcess(args,0,json.dumps([] if self.nonobject else body),'')
