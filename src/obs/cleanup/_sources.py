"""Bounded, non-writing Git/tasks observations for the cleanup inventory."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import time

from obs.evidence import authorship
from obs.cleanup import _assertions
from obs.cleanup import _retained
from obs.work import join
from obs.work import names
from obs.work import task_records


class InvalidProject(ValueError):
    """An explicit project selector does not resolve to a registered project."""


def _diagnostic(code, detail, *, project=None, resource=None, task_id=None, source=None, kind='coverage'):
    return dict(kind=kind, code=code, project=project, resource=resource, task_id=task_id,
                source=source, detail=str(detail))


def _path(host, project, raw, root, local_host, env):
    result = dict(host=host, project=project, path=raw, anchor=None, resolved=None,
                  presence='unknown', stable=True, error=None)
    if host != local_host:
        result['error'] = 'foreign_host_uninspected'
        return result
    if raw == '$WORK_ROOT' or raw.startswith('$WORK_ROOT/'):
        if not env.get('WORK_ROOT') or not Path(env['WORK_ROOT']).is_absolute():
            result['error'] = 'work_root_unavailable'
            return result
        raw = env['WORK_ROOT'] + raw[len('$WORK_ROOT'):]
    path = Path(raw)
    if not path.is_absolute():
        path = Path(root) / path
    pending = list(path.parts[1:]); current = Path('/'); anchors = []
    links = 0
    try:
        while pending:
            part = pending.pop(0)
            if part in ('', '.'):
                continue
            if part == '..':
                current = current.parent
                continue
            candidate = current / part
            try:
                st = candidate.lstat()
            except FileNotFoundError:
                if pending:
                    raise ValueError('missing_path_anchor')
                result.update(resolved=str(candidate), presence='absent', anchor=anchors)
                return result
            target = os.readlink(candidate) if stat.S_ISLNK(st.st_mode) else None
            anchors.append(dict(path=str(candidate), dev=st.st_dev, ino=st.st_ino,
                                mode=st.st_mode, target=target,
                                file_state=[st.st_size, st.st_mtime_ns] if stat.S_ISREG(st.st_mode) else None))
            if target is not None:
                links += 1
                if links > 40:
                    raise ValueError('symlink_loop')
                linked = Path(target)
                if linked.is_absolute():
                    current = Path('/')
                pending = list(linked.parts[1:] if linked.is_absolute() else linked.parts) + pending
                # A dangling link's target is an anchor failure even at the final leaf.
                candidate.resolve(strict=True)
            else:
                current = candidate
        result.update(resolved=str(current), presence='present', anchor=anchors)
    except (OSError, ValueError, RuntimeError) as error:
        result.update(anchor=anchors, error=str(error))
    return result


def _stable(path):
    try:
        for a in path['anchor'] or []:
            st = Path(a['path']).lstat()
            target = os.readlink(a['path']) if stat.S_ISLNK(st.st_mode) else None
            if ((st.st_dev, st.st_ino, st.st_mode, target) != (a['dev'], a['ino'], a['mode'], a['target'])
                    or (a['file_state'] is not None and [st.st_size, st.st_mtime_ns] != a['file_state'])):
                return False
        if path['resolved'] and path['presence'] == 'absent' and os.path.lexists(path['resolved']):
            return False
    except OSError:
        return False
    return True


def _worktrees(text):
    rows = []; row = None
    for field in text.split('\0'):
        if not field:
            if row is not None:
                rows.append(row); row = None
            continue
        key, _, value = field.partition(' ')
        if key == 'worktree':
            if row is not None:
                raise ValueError('unterminated worktree record')
            row = {'path': value}
        elif row is None:
            raise ValueError('worktree field without a path')
        elif key in ('HEAD', 'branch', 'locked', 'prunable'):
            row[key] = value
        elif key in ('bare', 'detached'):
            row[key] = True
        else:
            raise ValueError('unrecognized worktree field ' + key)
    if row is not None:
        rows.append(row)
    return rows


def _status(text):
    fields = iter(text.split('\0')); out = dict(state='known', tracked=[], untracked=[], ignored=[])
    for field in fields:
        if not field:
            continue
        if len(field) < 4 or field[2] != ' ':
            raise ValueError('malformed Git status')
        code, path = field[:2], field[3:]
        key = 'untracked' if code == '??' else 'ignored' if code == '!!' else 'tracked'
        out[key].append(path)
        if 'R' in code or 'C' in code:
            out[key].append(next(fields))
    for key in ('tracked', 'untracked', 'ignored'):
        out[key] = sorted(set(out[key]))
    return out


def _empty_status(state='unknown'):
    return dict(state=state, tracked=None, untracked=None, ignored=None)


def _note_identity(note):
    if note['text'].startswith('retention checkpoint:'):
        return (note.get('at'), note['text'], note.get('harness_session'),
                note.get('harness_session_source'))
    return (note.get('at'), note['text'])


def _retirement_notice(prefix, retired):
    """The advisory the tasks CLI adds to every read in a retired project, rebuilt from the
    catalog's own retirement record (`<prefix> is retired (<date>)[; successor <prefix>]`).
    An empty successor builds no successor clause, where tasks would print an empty one: the
    mismatch fails the read closed, never open."""
    if (not isinstance(retired, dict) or not isinstance(retired.get('date'), str)
            or not isinstance(retired.get('successor', ''), str)):
        raise ValueError(f'invalid retirement record: {retired!r}')
    successor = retired.get('successor')
    return f"{prefix} is retired ({retired['date']})" + (f'; successor {successor}' if successor else '')


def _start(task):
    first = next((i for i, n in enumerate(task.get('notes') or []) if n.get('text') == 'started'), None)
    if first is None:
        return None, None
    source = f"task:{task['id']}:note:{first}"
    try:
        entry = next(x for x in join.lifecycle_associations(task) if x['source'] == source)
        return (entry['at'] if not entry['ambiguous'] and entry['action'] == 'start' else None), source
    except (ValueError, TypeError, StopIteration):
        return None, source


def _last_lifecycle(task, start_ms):
    try:
        times = [x['at'] for x in join.lifecycle_associations(task)
                 if not x['ambiguous'] and x['action'] in ('start', 'resume', 'park') and x.get('at') is not None]
        return max(times) if times else start_ms
    except (ValueError, TypeError):
        return start_ms


def collect(env: dict, project: str | None, *, run=subprocess.run, clock=time.time_ns) -> dict:
    """Capture each finite source once; failures remain scoped diagnostics, never negative facts."""
    host = socket.gethostname()
    snapshot = dict(host=host, started_at_ms=clock() // 1_000_000, finished_at_ms=None,
                    projects=[], resources=[], tasks={}, claims=None, paths=[], proofs=[], diagnostics=[])
    diagnostics = snapshot['diagnostics']
    source_env = {k: v for k, v in env.items() if not k.startswith('GIT_')}
    source_env['TASKS_FORMAT'] = 'json'

    def execute(argv, timeout, *, allowed=(0,), **kwargs):
        done = run(argv, env=source_env, timeout=timeout, text=True, capture_output=True, **kwargs)
        if done.returncode not in allowed:
            raise ValueError(f'{argv[0]} {argv[-1]} failed ({done.returncode}): {(done.stderr or done.stdout).strip()}')
        return done

    def body(done, notice=None):
        """The envelope, refusing any warning except, in a retired project, exactly the one
        retirement advisory the tasks CLI adds to each of its reads (`notice`)."""
        value = json.loads(done.stdout)
        if not isinstance(value, dict):
            raise ValueError('source envelope is not an object')
        warnings = value.get('warnings', [])
        expected = warnings == [notice] if notice is not None else False
        if (not isinstance(warnings, list) or (warnings and not expected) or done.stderr.strip()
                or 'error' in value):
            raise ValueError('source warning/error: ' + str(warnings or value.get('error') or done.stderr))
        return value

    def tasks(argv, *, no_project=False, notice=None):
        done = execute(['tasks', *argv], 30, allowed=(0, 1) if no_project else (0,))
        if done.returncode:
            try:
                error = json.loads(done.stdout or done.stderr).get('error', {})
            except (ValueError, AttributeError):
                error = {}
            if no_project and error.get('kind') == 'no_project':
                return None
            raise ValueError('tasks listing failed: ' + (done.stderr or done.stdout).strip())
        return body(done, notice)

    def git(root, *args, timeout=10, allowed=(0,)):
        return execute(['git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
                        '-C', str(root), *args], timeout, allowed=allowed)

    failures = (OSError, ValueError, subprocess.SubprocessError)
    try:
        catalog = tasks(['projects'])['projects']
        if not isinstance(catalog, list):
            raise ValueError('projects is not a list')
        for p in catalog:
            if (not isinstance(p, dict) or not isinstance(p.get('prefix'), str)
                    or not re.fullmatch(r'[a-z][a-z0-9]{1,7}', p['prefix'])
                    or not all(isinstance(p.get(k), str) and Path(p[k]).is_absolute() for k in ('root', 'records'))
                    or ('checkout' in p and (not isinstance(p['checkout'], str) or not Path(p['checkout']).is_absolute()))):
                raise ValueError('invalid project layout')
        if len({p['prefix'] for p in catalog}) != len(catalog):
            raise ValueError('duplicate project prefix')
    except (*failures, KeyError) as error:
        diagnostics.append(_diagnostic('projects_unavailable', error, source='tasks projects'))
        snapshot['finished_at_ms'] = clock() // 1_000_000
        return snapshot
    registered = {p['prefix']: p for p in catalog}
    retained_cache = {}

    def retirement(layout):
        """The retirement advisory a project's reads may carry, or None; an unreadable
        retirement record admits no warning at all (the project's own gap reports it)."""
        try:
            return _retirement_notice(layout['prefix'], layout['retired']) if 'retired' in layout else None
        except ValueError:
            return None

    def read_retained(task_id, basis=None, host_filter=None, follow_ref=False):
        layout = registered[task_id.rsplit('-', 1)[0]]
        checkout = snapshot['tasks'].get(task_id, {}).get('checkout', layout['records'])
        if basis is not None:
            if not _retained._matches(basis, {'$ref': '#/$defs/Basis'}):
                raise ValueError('invalid exact basis')
            branch = git(layout['records'], 'show-ref', '--verify', '--quiet',
                         basis['retained_ref'], allowed=(0, 1))
            if branch.returncode:
                raise ValueError('retained ref is not an existing named branch')
        if follow_ref:
            if not _retained._matches(basis, {'$ref': '#/$defs/Basis'}):
                raise ValueError('invalid coordinator ref basis')
            resolved = git(layout['records'], 'rev-parse', '--verify', '--end-of-options',
                           basis['retained_ref'] + '^{commit}').stdout.strip()
            basis = dict(basis, commit=resolved)
        key = (checkout, task_id, json.dumps(basis, sort_keys=True), host_filter)
        if key in retained_cache:
            return retained_cache[key]
        args = ['tasks', '-C', str(checkout), 'retained', 'state', task_id]
        if basis is not None:
            if not _retained._matches(basis, {'$ref': '#/$defs/Basis'}):
                raise ValueError('invalid exact basis')
            args += ['--at', basis['commit']]
            reachable = git(layout['records'], 'merge-base', '--is-ancestor', basis['commit'],
                            basis['retained_ref'], allowed=(0, 1))
            if reachable.returncode:
                raise ValueError('named retained ref does not reach basis')
        if host_filter is not None:
            args += ['--host', host_filter]
        done = execute(args, 30)
        if done.stderr.strip():
            raise ValueError('retained reader emitted diagnostics: ' + done.stderr.strip())
        state = _retained.decode(done.stdout, 'State')
        if state['warnings'] and state['warnings'] != [retirement(layout)]:
            raise ValueError('retained reader warned: ' + str(state['warnings']))
        if state['task'] != task_id or state['host_filter'] != host_filter:
            raise ValueError('retained reader returned another task or scope')
        if basis is not None and any(state['basis'][k] != v for k, v in basis.items() if k != 'retained_ref'):
            raise ValueError('retained reader returned another immutable basis')
        retained_cache[key] = state
        return state

    if project is not None:
        try:
            def resolve_run(argv, **kwargs):
                kwargs['timeout'] = min(kwargs.get('timeout', 30), 30)
                return run(argv, **kwargs)
            answers, warnings = names.resolve([project], source_env, run=resolve_run)
            if warnings:
                raise names.NamesError(str(warnings))
        except names.NamesError as error:
            diagnostics.append(_diagnostic('resolution_unavailable', error, source='tasks resolve'))
            snapshot['finished_at_ms'] = clock() // 1_000_000
            return snapshot
        answer = answers[project]
        if answer['status'] != 'resolved' or answer['kind'] != 'prefix':
            raise InvalidProject(f'{project!r} is not a registered project')
        catalog = [p for p in catalog if p['prefix'] == answer['prefix']]
        if not catalog:
            raise InvalidProject(f'{project!r} is absent from the project catalog')
    try:
        claims = tasks(['claims'])['claims']
        if not isinstance(claims, list) or any(
                not isinstance(c, dict) or not isinstance(c.get('id'), str)
                or not re.fullmatch(r'[a-z][a-z0-9]{1,7}-[0-9a-f]{6}', c['id'])
                or type(c.get('live')) is not bool or any(
                    key in c and (not isinstance(c[key], str) or not c[key])
                    for key in ('prefix', 'host', 'owner', 'session', 'worktree', 'unverified')) for c in claims):
            raise ValueError('invalid claims list')
        selected = {p['prefix'] for p in catalog}
        snapshot['claims'] = [c for c in claims if c.get('prefix', c['id'].rsplit('-', 1)[0]) in selected]
    except (*failures, KeyError) as error:
        diagnostics.append(_diagnostic('claims_unavailable', error, source='tasks claims'))

    paths = {}
    for layout in sorted(catalog, key=lambda p: p['prefix']):
        began = time.monotonic_ns()
        prefix = layout['prefix']; code = layout.get('checkout', layout['root']); records = layout['records']
        p = dict(prefix=prefix, code_root=code, records_root=records, comparison_ref=None, comparison_head=None,
                 first_parent_heads=[],
                 coverage=dict(git=True, tasks=True, claims=snapshot['claims'] is not None),
                 collection=dict(task_ids=0, task_copies=0, full_reads=0, failed_full_reads=0, full_read_ms=0, elapsed_ms=0))
        snapshot['projects'].append(p)
        metrics = p['collection']; resources = []; copies = defaultdict(list); cache = {}; raw = {}

        def gap(code_name, error, *, resource=None, task_id=None, source=None):
            diagnostics.append(_diagnostic(code_name, error, project=prefix, resource=resource,
                                           task_id=task_id, source=source))
            if resource is None:
                p['coverage']['tasks' if code_name.startswith('task') else 'git'] = False

        notice = None
        if 'retired' in layout:
            try:
                notice = _retirement_notice(prefix, layout['retired'])
                diagnostics.append(_diagnostic('project_retired', notice, project=prefix,
                                               source='tasks projects', kind='info'))
            except ValueError as error:
                gap('tasks_retirement_unreadable', error, source='tasks projects')

        def path_fact(raw_path, owner_host=host):
            key = (owner_host, prefix, raw_path)
            if key not in paths:
                paths[key] = _path(owner_host, prefix, raw_path, code, host, env)
                snapshot['paths'].append(paths[key])
                if paths[key]['error'] and paths[key]['error'] != 'foreign_host_uninspected':
                    gap('path_unavailable', paths[key]['error'], resource=raw_path, source=raw_path)
            return paths[key]

        def refs():
            text = git(code, 'for-each-ref', '--format=%(refname)%00%(objectname)%00', 'refs/heads/').stdout
            result = {}
            for line in text.splitlines():
                fields = line.split('\0')
                if len(fields) != 3 or not fields[0].startswith('refs/heads/') or not re.fullmatch('[0-9a-f]{40,64}', fields[1]):
                    raise ValueError('malformed local refs')
                result[fields[0]] = fields[1]
            return result

        def identities():
            head = git(code, 'rev-parse', '--verify', 'HEAD').stdout.strip()
            ref = git(code, 'symbolic-ref', '-q', 'HEAD', allowed=(0, 1))
            comp_ref = ref.stdout.strip() if ref.returncode == 0 else None
            if comp_ref and comp_ref.startswith('refs/heads/'):
                remote_ref = 'refs/remotes/origin/' + comp_ref[len('refs/heads/'):]
                remote = git(code, 'rev-parse', '--verify', '--quiet', remote_ref + '^{commit}', allowed=(0, 1))
                if remote.returncode == 0:
                    remote_head = remote.stdout.strip()
                    if remote_head != head and git(
                            code, 'merge-base', '--is-ancestor', head, remote_head, allowed=(0, 1)).returncode == 0:
                        head = remote_head
            return head, comp_ref, refs()

        initial_refs = {}; trees = []; initial_identity = None
        try:
            initial_identity = identities()
            p['comparison_head'], p['comparison_ref'], initial_refs = initial_identity
            p['first_parent_heads'] = git(code, 'rev-list', '--first-parent', p['comparison_head']).stdout.splitlines()
            trees = _worktrees(git(code, 'worktree', 'list', '--porcelain', '-z').stdout)
        except failures as error:
            gap('git_unavailable', error, source=code)
        comparison_path = path_fact(code)
        checked = set()
        for tree in trees:
            observed = path_fact(tree['path'])
            comparison = observed['resolved'] is not None and observed['resolved'] == comparison_path['resolved']
            ref = tree.get('branch'); checked.add(ref)
            r = dict(project=prefix, kind='worktree', identity=tree['path'], path=tree['path'], ref=ref,
                     head=tree.get('HEAD'), presence=observed['presence'], reachable=None,
                     flags=dict(comparison=comparison, bare=tree.get('bare', False), detached=tree.get('detached', False),
                                prunable=tree.get('prunable'), lock_reason=tree.get('locked')),
                     status=_empty_status(), errors=[])
            resources.append(r)
            if observed['error']:
                r['errors'].append('path_unavailable'); gap('path_unavailable', observed['error'], resource=r['identity'])
            if not r['flags']['bare'] and r['presence'] == 'present':
                try:
                    r['status'] = _status(git(tree['path'], '-c', 'core.untrackedCache=false',
                        '-c', 'status.submoduleSummary=false', 'status', '--porcelain=v1', '-z',
                        '--untracked-files=normal', '--ignored=matching', '--ignore-submodules=all', timeout=5).stdout)
                    entries = git(tree['path'], 'ls-files', '--stage', '-z').stdout.split('\0')
                    if any(e.startswith('160000 ') for e in entries):
                        r['status'] = _empty_status()
                        r['errors'].append('submodule_status_uninspected')
                        gap('submodule_status_uninspected', 'submodule contents are outside non-executing status inspection', resource=r['identity'])
                    # The Git marker and directory identity belong to this observed lifetime.
                    path_fact(str(Path(tree['path']) / '.git'))
                except failures as error:
                    r['status'] = _empty_status()
                    r['errors'].append('status_unavailable'); gap('status_unavailable', error, resource=r['identity'])
            elif r['flags']['bare']:
                r['status'] = _empty_status('not_applicable')
        for ref, head in sorted(initial_refs.items()):
            if ref not in checked:
                resources.append(dict(project=prefix, kind='branch', identity=ref, path=None, ref=ref, head=head,
                    presence='present', reachable=None, flags=dict(comparison=ref == p['comparison_ref'],
                    bare=False, detached=False, prunable=None, lock_reason=None), status=_empty_status('not_applicable'), errors=[]))
        snapshot['resources'].extend(resources)
        record_checkouts = [records] if layout.get('kind') in task_records.ONE_COPY else list(dict.fromkeys(
            [layout['root']] + [r['path'] for r in resources if r['kind'] == 'worktree' and r['presence'] == 'present' and not r['flags']['bare']]))
        for checkout in record_checkouts:
            try:
                listing = tasks(['-C', checkout, 'list', *[x for status in task_records.STATUSES for x in ('--status', status)]],
                                no_project=checkout != records, notice=notice)
                if listing is None:
                    continue
                summaries = listing['tasks']
                if not isinstance(summaries, list):
                    raise ValueError('tasks is not a list')
                seen = set()
                for summary in summaries:
                    if (not isinstance(summary, dict) or not re.fullmatch(re.escape(prefix) + r'-[0-9a-f]{6}', summary.get('id', ''))
                            or summary.get('status') not in task_records.STATUSES or summary['id'] in seen):
                        raise ValueError('invalid/duplicate task summary')
                    seen.add(summary['id'])
                    updated = join.epoch_ms(summary.get('updated'))
                    copies[summary['id']].append((Path(checkout), updated, summary))
            except (*failures, KeyError, TypeError) as error:
                gap('tasks_unavailable', error, source=checkout)
        metrics['task_ids'] = len(copies); metrics['task_copies'] = sum(map(len, copies.values()))

        def read_show(checkout, task_id):
            key = (str(checkout), task_id)
            if key in cache:
                return cache[key]
            start = time.monotonic_ns(); metrics['full_reads'] += 1
            try:
                value = tasks(['-C', str(checkout), 'show', task_id], notice=notice)
                t = value['task']
                if (not isinstance(t, dict) or t.get('id') != task_id or t.get('status') not in task_records.STATUSES
                        or not isinstance(t.get('notes', []), list) or any(
                            not isinstance(n, dict) or not isinstance(n.get('text'), str) for n in t.get('notes', []))):
                    raise ValueError('invalid task show')
                if any(t.get(field) is not None and not isinstance(t[field], str) for field in ('owner', 'spec', 'plan')):
                    raise ValueError('invalid task owner/document fields')
                park = value.get('park')
                if park is not None and (not isinstance(park, dict) or any(
                        park.get(field) is not None and not isinstance(park[field], str)
                        for field in ('host', 'owner', 'session', 'worktree', 'next_step', 'waiting_on', 'reason'))):
                    raise ValueError('invalid task park fields')
                cache[key] = value
            except (*failures, KeyError, TypeError) as error:
                metrics['failed_full_reads'] += 1
                gap('task_show_unavailable', error, task_id=task_id, source=str(checkout))
                cache[key] = None
            finally:
                metrics['full_read_ms'] += (time.monotonic_ns() - start) // 1_000_000
            return cache[key]

        for task_id, options in sorted(copies.items()):
            chosen, _, summary = task_records.choose(options, Path(records))
            for checkout, _, _ in options:
                raw[str(checkout), task_id] = task_records.record_bytes(checkout, task_id)
            value = read_show(chosen, task_id)
            start_ms, start_source = _start(value['task']) if value else (None, None)
            last_lifecycle_ms = _last_lifecycle(value['task'], start_ms) if value else None
            entry = dict(show=value, checkout=str(chosen), copies=[str(c[0]) for c in options], divergent=[],
                         evidence=_assertions.parse_notes(value['task']) if value else dict(retained=[], cleanup=[], commits=[], notes=[], checkpoints=[]),
                         start_ms=start_ms, start_source=start_source, last_lifecycle_ms=last_lifecycle_ms,
                         commit_associations={}, unstable=False)
            snapshot['tasks'][task_id] = entry
            if value is None:
                continue
            for group, kind in [('operations', 'OperationNote'), ('checkpoints', 'CheckpointNote')]:
                for parsed in entry['evidence'].get(group, []):
                    if parsed.get('format') == 'retained-lifecycle-1':
                        ordinal = int(parsed['source'].rsplit(':', 1)[1]) + 1
                        try:
                            _retained.validate_source(parsed, kind, task_id, ordinal, read_retained)
                        except failures as error:
                            parsed['errors'].append('lifecycle_source_unvalidated')
                            parsed['validation_detail'] = str(error)
            t = value['task']; have = [_note_identity(n) for n in t.get('notes', [])]
            entry['unstable'] = any(t.get(k) != summary[k] for k in ('updated', 'status', 'owner') if k in summary)
            for checkout, _, _ in options:
                if checkout == chosen:
                    continue
                data = raw[str(checkout), task_id]
                if data is not None and data == raw[str(chosen), task_id]:
                    continue
                other = read_show(checkout, task_id)
                if other is None or any(_note_identity(n) not in have for n in other['task'].get('notes', [])):
                    entry['divergent'].append(str(checkout))
            park = value.get('park') or {}
            for owner_host, location in [(park.get('host', host), park.get('worktree'))] + [
                    (r['record'].get('host'), r['record'].get('path')) for r in entry['evidence']['retained']
                    if isinstance(r['record'], dict) and r['record'].get('kind') == 'worktree']:
                if isinstance(location, str) and isinstance(owner_host, str):
                    path_fact(location, owner_host)
            for held in entry['evidence']['retained']:
                record = held['record']
                if (isinstance(record, dict) and record.get('kind') == 'worktree'
                        and isinstance(record.get('host'), str) and held['release_kind'] == 'move'):
                    path_fact(held['target'], record['host'])
        for claim in snapshot['claims'] or []:
            if claim.get('prefix', claim['id'].rsplit('-', 1)[0]) == prefix and isinstance(claim.get('worktree'), str):
                path_fact(claim['worktree'], claim.get('host', host))

        git_cache = {}
        def observed(*args, allowed=(0,)):
            key = tuple(args)
            if key not in git_cache:
                git_cache[key] = git(code, *args, allowed=allowed)
            return git_cache[key]

        def ancestor(a, b):
            if not a or not b:
                return None
            result = observed('merge-base', '--is-ancestor', a, b, allowed=(0, 1))
            return result.returncode == 0

        def resolve(token):
            if token is None:
                return None
            result = observed('rev-parse', '--verify', '--quiet', token + '^{commit}', allowed=(0, 1))
            return result.stdout.strip() if result.returncode == 0 else None

        def changed(commit):
            parents = observed('rev-list', '--parents', '-n', '1', commit).stdout.split()[1:]
            args = ('diff-tree', '--no-commit-id', '--name-only', '-r', '-z', '--no-renames')
            data = observed(*args, parents[0], commit).stdout if parents else observed(*args, '--root', commit).stdout
            return [path for path in data.split('\0') if path]

        first_parent_set = set(p['first_parent_heads'])

        def integration_ms(commit):
            if not ancestor(commit, p['comparison_head']):
                return None
            target = commit
            if commit not in first_parent_set:
                path = observed('rev-list', '--ancestry-path', commit + '..' + p['comparison_head']).stdout.split()
                fp_anc = [c for c in path if c in first_parent_set]
                if fp_anc:
                    target = fp_anc[-1]
            return int(observed('show', '-s', '--format=%ct', target).stdout.strip()) * 1000

        for r in resources:
            try:
                r['reachable'] = ancestor(r['head'], p['comparison_head'])
            except failures as error:
                r['errors'].append('ancestry_unavailable'); gap('ancestry_unavailable', error, resource=r['identity'])
        matched_by_task = {}; own_by_task = {}; structured_identities = set()
        for task_id, entry in list(snapshot['tasks'].items()):
            if not task_id.startswith(prefix + '-') or entry['show'] is None:
                continue
            t = entry['show']['task']; park = entry['show'].get('park') or {}
            claims = [c for c in snapshot['claims'] or [] if c['id'] == task_id]
            refs_owned = {x for x in [t.get('owner'), park.get('owner'), *[c.get('owner') for c in claims]] if isinstance(x, str)}
            refs_owned = {x if x.startswith('refs/heads/') else 'refs/heads/' + x for x in refs_owned}
            refs_owned -= {'refs/heads/main', p['comparison_ref']}
            associated_paths = [path_fact(x['worktree'], x.get('host', host)) for x in [park, *claims] if isinstance(x.get('worktree'), str)]
            associated_paths += [path_fact(x['record']['path'], x['record']['host']) for x in entry['evidence']['retained']
                if isinstance(x['record'], dict) and x['record'].get('kind') == 'worktree'
                and isinstance(x['record'].get('path'), str) and isinstance(x['record'].get('host'), str)]
            matched = [r for r in resources if not r['flags']['comparison'] and (
                r['ref'] in refs_owned or (r['path'] is not None and any(
                    x['resolved'] is not None and x['resolved'] == path_fact(r['path'])['resolved'] for x in associated_paths)))]
            structured_identities.update(r['identity'] for r in matched)
            own = set(); placement_known = True
            for field in ('spec', 'plan'):
                doc = t.get(field)
                if not isinstance(doc, str) or re.match(r'[a-zA-Z][\w+.-]*:', doc):
                    continue
                file = Path(doc)
                if not file.is_absolute():
                    record_doc = Path(records) / file
                    code_doc = Path(entry['checkout'] if layout.get('kind') not in task_records.ONE_COPY else code) / file
                    file = record_doc if record_doc.exists() else code_doc
                try:
                    placed = file.resolve(strict=True)
                    for root in (Path(code), Path(entry['checkout']) if layout.get('kind') not in task_records.ONE_COPY else Path(code)):
                        if placed.is_relative_to(root.resolve(strict=True)):
                            own.add(placed.relative_to(root.resolve(strict=True)).as_posix())
                except (OSError, RuntimeError):
                    placement_known = False
            matched_by_task[task_id] = matched
            own_by_task[task_id] = (own, placement_known)
        for r in resources:
            if (r['flags']['comparison'] or r['presence'] != 'present' or r['flags']['bare']
                    or r['identity'] in structured_identities or not r['head'] or r['head'] in first_parent_set):
                continue
            candidates = []; failed = False
            for task_id, matched in matched_by_task.items():
                entry = snapshot['tasks'][task_id]; t = entry['show']['task']
                if t['status'] not in join.OPEN_STATUSES or (entry['show'].get('children') or t.get('children')) or t.get('lane'):
                    continue
                own, placement_known = own_by_task[task_id]
                start_ms = entry['start_ms']
                if not placement_known or start_ms is None:
                    continue
                for candidate in entry['evidence']['commits']:
                    try:
                        commit = resolve(candidate['sha'])
                        if (not commit or commit in first_parent_set or not ancestor(commit, r['head'])
                                or (set(observed('rev-list', '--ancestry-path', commit + '..' + r['head']).stdout.split()) & first_parent_set)):
                            continue
                        when = int(observed('show', '-s', '--format=%ct', commit).stdout.strip()) * 1000
                        files = [path for path in changed(commit) if authorship.implementation({'rel': path}, own)]
                        if when >= start_ms and files:
                            candidates.append((task_id, candidate['source'], commit))
                            break
                    except failures as error:
                        r['errors'].append('commit_proof_unavailable')
                        gap('commit_proof_unavailable', error, resource=r['identity'], task_id=task_id, source=candidate['source'])
                        failed = True
                        break
                if failed:
                    break
            if not failed and len({c[0] for c in candidates}) == 1:
                winner_id, winner_source, winner_sha = candidates[0]
                matched_by_task[winner_id].append(r)
                snapshot['tasks'][winner_id]['commit_associations'][r['identity']] = dict(
                    kind='commit_ancestry', source=winner_source, value=winner_sha)
        for task_id, matched in matched_by_task.items():
            entry = snapshot['tasks'][task_id]; t = entry['show']['task']
            own, placement_known = own_by_task[task_id]
            start_ms, start_source = entry['start_ms'], entry['start_source']
            is_open_leaf_doing = (t['status'] == 'doing' and not (entry['show'].get('children') or t.get('children'))
                                  and not t.get('lane'))
            has_present = any(r['presence'] == 'present' for r in matched)
            targets = list(matched) + ([None] if is_open_leaf_doing and not has_present else [])
            for r in targets:
                resource_id = r['identity'] if r is not None else None
                for candidate in entry['evidence']['commits']:
                    proof = dict(task_id=task_id, source=candidate['source'], sha=candidate['sha'], resource=resource_id,
                        kind=candidate['kind'], target_ref=candidate['target_ref'], resolved_sha=None, carrier_sha=None,
                        witnesses=[], implementation_files=[], in_resource=None, in_comparison=None, integration_matches=False,
                        witness_start_ms=start_ms, witness_start_source=start_source, witness_commit_ms={}, witness_time_valid={},
                        witness_integration_ms={})
                    snapshot['proofs'].append(proof)
                    try:
                        commit = resolve(candidate['sha']); proof['resolved_sha'] = commit
                        target = candidate['target_ref']
                        target_matches = target is not None and ('refs/heads/' + target if not target.startswith('refs/') else target) == p['comparison_ref']
                        if not commit:
                            proof['integration_matches'] = candidate['kind'] == 'integration' and candidate['sha'] is None and target_matches
                            continue
                        in_comparison = ancestor(commit, p['comparison_head'])
                        proposed = [commit]
                        if candidate['kind'] == 'integration':
                            proof['integration_matches'] = bool(in_comparison)
                            proof['carrier_sha'] = commit
                            parents = observed('rev-list', '--parents', '-n', '1', commit).stdout.split()[1:]
                            if len(parents) > 1:
                                proposed = []
                                if in_comparison and (r is None or ancestor(r['head'], commit)) and any(authorship.implementation({'rel': path}, own) for path in changed(commit)):
                                    proposed = observed('rev-list', commit, '^' + parents[0]).stdout.split()
                            elif candidate['range_start']:
                                start = resolve(candidate['range_start'])
                                proposed = []
                                if start and ancestor(start, commit):
                                    proposed = [start] + observed('rev-list', '--ancestry-path', start + '..' + commit).stdout.split()
                        resource_facts = []; comparison_facts = []
                        for witness in dict.fromkeys(proposed):
                            in_h = ancestor(witness, r['head']) if r is not None else True
                            in_c = ancestor(witness, p['comparison_head'])
                            if r is not None:
                                resource_facts.append(in_h)
                            comparison_facts.append(in_c)
                            when = int(observed('show', '-s', '--format=%ct', witness).stdout.strip()) * 1000
                            proof['witness_commit_ms'][witness] = when
                            proof['witness_time_valid'][witness] = when >= start_ms if start_ms is not None else None
                            files = [path for path in changed(witness) if authorship.implementation({'rel': path}, own)] if placement_known else []
                            if in_h and in_c and proof['witness_time_valid'][witness] and files:
                                proof['witnesses'].append(witness); proof['implementation_files'].extend(files)
                                proof['witness_integration_ms'][witness] = integration_ms(witness)
                        proof['in_resource'] = any(resource_facts) if resource_facts else None
                        proof['in_comparison'] = any(comparison_facts) if comparison_facts else in_comparison
                        proof['witnesses'].sort(); proof['implementation_files'] = sorted(set(proof['implementation_files']))
                    except failures as error:
                        if r is not None:
                            r['errors'].append('commit_proof_unavailable')
                        gap('commit_proof_unavailable', error, resource=resource_id, task_id=task_id, source=candidate['source'])
        try:
            if identities() != initial_identity:
                gap('git_changed', 'comparison HEAD/ref catalog changed during collection', source=code)
                for r in resources:
                    r['errors'].append('git_changed')
            for r in resources:
                if r['kind'] == 'worktree' and r['presence'] == 'present' and not r['flags']['bare']:
                    head = git(r['path'], 'rev-parse', '--verify', 'HEAD').stdout.strip()
                    ref = git(r['path'], 'symbolic-ref', '-q', 'HEAD', allowed=(0, 1))
                    ref = ref.stdout.strip() if ref.returncode == 0 else None
                    if (head, ref) != (r['head'], r['ref']):
                        r['errors'].append('git_changed'); gap('git_changed', 'worktree HEAD/branch identity changed', resource=r['identity'])
        except failures as error:
            gap('git_identity_unavailable', error, source=code)
        for task_id, entry in snapshot['tasks'].items():
            if not task_id.startswith(prefix + '-'):
                continue
            for checkout in entry['copies']:
                if task_records.record_bytes(checkout, task_id) != raw[checkout, task_id]:
                    entry['unstable'] = True
        metrics['elapsed_ms'] = (time.monotonic_ns() - began) // 1_000_000
    for path in snapshot['paths']:
        path['stable'] = _stable(path)
        if not path['stable']:
            diagnostics.append(_diagnostic('anchor_changed', 'path identity changed during collection',
                                           project=path['project'], resource=path['path'], source=path['path']))
            project = next(p for p in snapshot['projects'] if p['prefix'] == path['project'])
            if path['path'] == project['code_root']:
                project['coverage']['git'] = False
            for resource in snapshot['resources']:
                if (resource['project'] == path['project'] and resource['kind'] == 'worktree'
                        and path['path'] in (resource['path'], str(Path(resource['path']) / '.git'))):
                    resource['errors'].append('anchor_changed')
                    if resource['flags']['comparison']:
                        next(p for p in snapshot['projects'] if p['prefix'] == resource['project'])['coverage']['git'] = False
    snapshot['finished_at_ms'] = clock() // 1_000_000
    return snapshot
