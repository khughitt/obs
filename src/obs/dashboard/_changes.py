"""Local change context and integrated tooling volume; collection failures are diagnostics."""

import datetime as dt
from pathlib import Path
import re
import subprocess
import tomllib

from obs.drift import context_events
from obs.work import names

DEFAULTS = {'marker_projects': ['dots','lore','hq'],
            'commit_projects': ['band','flows','hq','lore','ops','tasks']}
SUBJECT = re.compile(r'^(feat|fix)(\([^)]*\))?!?:')


def dashboard_config(env):
    if env.get('XDG_CONFIG_HOME'):
        home = Path(env['XDG_CONFIG_HOME'])
    elif env.get('HOME'):
        home = Path(env['HOME']) / '.config'
    else:
        return {k:list(v) for k,v in DEFAULTS.items()}
    path = home / 'ops' / 'obs.toml'
    config = tomllib.loads(path.read_text()).get('dashboard',{}) if path.is_file() else {}
    if not isinstance(config,dict):
        raise ValueError('dashboard must be a table')
    out = {}
    for key, default in DEFAULTS.items():
        value = config.get(key,default)
        if not isinstance(value,list) or not all(isinstance(p,str) for p in value):
            raise ValueError(f'dashboard.{key} must be a list of strings')
        out[key] = list(value)
    return out


def health_markers(conn, env, tz, first, last, run, run_names):
    projects = tuple(dashboard_config(env)['marker_projects'])
    roots, diagnostics = context_events.instruction_roots(env,run=run_names,projects=projects)
    events, collected = context_events.collect(conn,roots,first,last,env,run=run,
                                               run_names=run_names,projects=projects,tz=tz)
    columns = ['day','kind','harness','text']
    return {'columns':columns,'rows':[[event[k] for k in columns] for event in events],
            'diagnostics':diagnostics+collected}


def _diagnostic(project, error):
    return {'kind':'context_unavailable','source':'tooling_commits','project':project,
            'error':str(error)[:200]}


def _git(root, env, run, *args, check=True):
    result = run(['git','-C',str(root),*args],env=env,text=True,capture_output=True,timeout=30)
    if check and result.returncode:
        raise ValueError((result.stderr or result.stdout or 'git failed').strip())
    return result


def _project_commits(root, env, tz, first, now_ms, run):
    head = _git(root,env,run,'symbolic-ref','--quiet','--short','refs/remotes/origin/HEAD',check=False)
    branch = head.stdout.strip().removeprefix('origin/') if head.returncode==0 else 'main'
    _git(root,env,run,'rev-parse','--verify','--quiet',branch)
    since = context_events.day_bounds(first,first,tz)[0]
    until = dt.datetime.fromtimestamp(now_ms/1000,tz).isoformat()
    history = _git(root,env,run,'log','--first-parent','--format=%H%x09%P%x09%ct',
                   f'--since={since}',f'--until={until}',branch).stdout
    commits = {}
    for line in history.splitlines():
        commit, parents, timestamp = line.split('\t')
        day = dt.datetime.fromtimestamp(int(timestamp),tz).date().isoformat()
        parents = parents.split()
        if len(parents)>1:
            introduced = _git(root,env,run,'log','--format=%h%x09%s',f'{parents[0]}..{commit}').stdout
        else:
            introduced = _git(root,env,run,'show','-s','--format=%h%x09%s',commit).stdout
        for entry in introduced.splitlines():
            short, subject = entry.split('\t',1)
            if len(parents)>1 and commit.startswith(short):
                continue
            if SUBJECT.match(subject):
                commits.setdefault(short,(day,short,subject))
    return list(commits.values())


def _code_checkout(root):
    root = Path(root)
    config = root/'tasks'/'.config.toml'
    if not config.exists() and not config.is_symlink():
        return root
    data = tomllib.loads(config.read_text())
    if 'checkout' not in data:
        return root
    checkout = data['checkout']
    if not isinstance(checkout,dict) or not isinstance(checkout.get('path'),str) \
            or not checkout['path'].strip():
        raise ValueError('checkout.path must be a nonempty string')
    return (root/Path(checkout['path']).expanduser()).resolve()


def health_commits(env, tz, first, now_ms, run, run_names):
    projects = dashboard_config(env)['commit_projects']
    table = {'columns':['day','project','hash','subject'],'rows':[],'diagnostics':[]}
    try:
        found, _ = names.resolve(projects,env,run_names)
    except names.NamesError as error:
        table['diagnostics'] = [_diagnostic(p,error) for p in projects]
        return table
    for project in dict.fromkeys(projects):
        answer = found[project]
        if answer['status']!='resolved':
            table['diagnostics'].append(_diagnostic(project,answer['status']))
            continue
        try:
            commits = _project_commits(_code_checkout(answer['root']),env,tz,first,now_ms,run)
        except (OSError,subprocess.SubprocessError,ValueError) as error:
            table['diagnostics'].append(_diagnostic(project,error))
            continue
        table['rows'].extend([day,project,short,subject] for day,short,subject in commits)
    table['rows'].sort()
    return table
