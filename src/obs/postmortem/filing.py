"""Validated tasks operations and durable original trigger evidence."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import uuid

from obs.work import activity
from obs.work import join
from obs.work import names
from obs.postmortem import metadata
from obs.views import apply
from obs.postmortem.task_profile import examples
from obs.state import private, state_directory

STATUSES = ('idea', 'todo', 'doing', 'blocked', 'shelved', 'done', 'dropped', 'moved')
STRUCTURE = ('parent', 'process', 'lane', 'every', 'source')
DECISION_FIELDS = ('task_id', 'project', 'task_ids', 'as_of_ms', 'activation_cutoff_ms',
                   'threshold_hours', 'method_version', 'index_run', 'state',
                   'activity_estimate_hours', 'agent_hours', 'ordinary_activity_hours',
                   'off_task_hours', 'continuation_only_hours', 'eligible_activity_hours', 'per_session',
                   'initial_eligible_activity_hours', 'coverage_deductions',
                   'existing_investigation_ids', 'threshold_crossed_ms',
                   'eligible_source_anchors',
                   'first_eligible_hour_ms', 'observation_hour_ms', 'catch_up_candidate',
                   'ineligible_reason')
PROFILE_FIELDS = ('schema', 'method_version', 'view', 'task', 'task_ids', 'as_of_ms',
                  'index_run', 'index_age_ms', 'method', 'measurement_availability',
                  'metrics', 'session_tree', 'coverage', 'diagnostics', 'windows',
                  'source_anchors', 'off_task_stretches', 'registry_fingerprint', 'responses',
                  'tests', 'rounds', 'tool_leads', 'optional_studies')
PROCEDURE = '''1. Read the original task, plan, lifecycle notes, linked investigations and the
embedded trigger report. Confirm what the effort was meant to achieve and separate
its user's words from agent proposals. Record missing evidence.
2. Rerun the profile and compare its method/as-of/coverage with the trigger. Inspect
the bounded transcript/call anchors behind the largest costs. Distinguish elapsed
activity, summed agent-hours, tests, review loops and unexplained gaps; do not add
overlapping clocks into a fake total.
3. Establish the bottleneck before changing anything. Prefer measured tt runs and
bounded profiling. Check that test optimizations preserve the relevant tests and
catch the failure. Benchmarks, live desktop work, host changes and upstream posts
keep their usual permissions.
4. State findings with evidence and uncertainty. A long effort alone does not prove
waste or justify fewer correctness/review checks. No actionable defect is valid.
5. Search existing tasks before filing focused remedies in the owning project.
File tooling feedback with its owner. Use concerns: only when source work was
already done and actually fell short; an open trigger is not itself a defect.
Link findings and remedies to this investigation. Do not automatically dispatch or implement them.'''


class Busy(RuntimeError):
    pass


class Invalid(ValueError):
    """Categorical public error; subprocess output stays outside reports and bodies."""


def _id(value):
    if not isinstance(value, str) or not metadata.TASK_ID.fullmatch(value):
        raise Invalid('invalid_task_identity')
    return value


def _call(args, env, run, *, allow_warnings=False):
    try:
        done = run(args, env=env, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Invalid('tasks_unreachable') from exc
    try:
        body = json.loads(done.stdout)
    except (ValueError, TypeError) as exc:
        raise Invalid('invalid_tasks_response') from exc
    if done.returncode or not isinstance(body, dict):
        raise Invalid('invalid_tasks_response')
    warnings = body.get('warnings')
    if not isinstance(warnings, list):
        raise Invalid('invalid_tasks_response')
    if (warnings or (done.stderr or '').strip()) and not allow_warnings:
        raise Invalid('tasks_warning')
    return body, bool(warnings or (done.stderr or '').strip())


def _resolve(inputs, env, run):
    try:
        answers, warnings = names.resolve(inputs, env, run=run)
    except names.NamesError as exc:
        raise Invalid('names_unavailable') from exc
    if warnings or any(a['status'] != 'resolved' for a in answers.values()):
        raise Invalid('names_unavailable')
    return answers


def _git_env(env):
    return {key: value for key, value in env.items() if not key.startswith('GIT_')}


def git(project, args, env, run):
    try:
        done = run(['git', '-C', str(project), *args], env=_git_env(env), text=True,
                   capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Invalid('git_unavailable') from exc
    if done.returncode or (done.stderr or '').strip():
        raise Invalid('git_unavailable')
    return done.stdout


def collect(env, project, *, run=subprocess.run):
    """Read current layouts and every task copy; canonical source identity is authoritative."""
    resolved = _resolve([project], env, run)[project]
    prefix = resolved['prefix']
    body, _ = _call(['tasks', 'projects', '--json'], env, run)
    projects = body.get('projects')
    if not isinstance(projects, list):
        raise Invalid('invalid_project_layout')
    matches = [r for r in projects if isinstance(r, dict) and r.get('prefix') == prefix]
    if len(matches) != 1:
        raise Invalid('invalid_project_layout')
    layout = matches[0]
    if (layout.get('reachable') is not True or layout.get('kind') not in ('in-tree', 'detached', 'linked')
            or layout.get('root') != resolved['root'] or not isinstance(layout.get('records'), str)):
        raise Invalid('invalid_project_layout')
    root = Path(layout['root'])
    checkouts = [root]
    if layout['kind'] == 'in-tree':
        output = git(root, ['worktree', 'list', '--porcelain'], env, run)
        checkouts = list(dict.fromkeys([root, *(Path(line[9:]) for line in output.splitlines()
                                               if line.startswith('worktree '))]))
    copies = defaultdict(list)
    for checkout in checkouts:
        where, _ = _call(['tasks', '-C', str(checkout), 'where', '--json'], env, run)
        place = where.get('project')
        if (not isinstance(place, dict) or place.get('prefix') != prefix
                or place.get('kind') != layout['kind']
                or not isinstance(place.get('records'), str)
                or (layout['kind'] != 'in-tree' and place['records'] != layout['records'])
                or (layout['kind'] == 'in-tree' and Path(place['records']).resolve() != checkout.resolve())):
            raise Invalid('invalid_project_layout')
        command = ['tasks', '-C', str(checkout), 'list', '--json']
        for status in STATUSES:
            command.extend(['--status', status])
        listed, _ = _call(command, env, run)
        rows = listed.get('tasks')
        if not isinstance(rows, list):
            raise Invalid('invalid_tasks_response')
        seen = set()
        for summary in rows:
            key = _id(summary.get('id')) if isinstance(summary, dict) else _id(None)
            if key in seen or key.rsplit('-', 1)[0] != prefix:
                raise Invalid('invalid_task_identity')
            seen.add(key)
            show, _ = _call(['tasks', '-C', str(checkout), 'show', key, '--json'], env, run)
            task = show.get('task')
            if not isinstance(task, dict) or task.get('id') != key:
                raise Invalid('invalid_task_identity')
            try:
                join.task_index_rows(show, 0, checkout)
            except (ValueError, KeyError, TypeError) as exc:
                raise Invalid('invalid_task_record') from exc
            copies[key].append((checkout, show))
    identity_inputs = set(copies)
    for group in copies.values():
        for _, show in group:
            task = show['task']
            if task.get('parent'):
                identity_inputs.add(task['parent'])
            if (task.get('source') or '').startswith(metadata.SOURCE):
                identity_inputs.add(task['source'][len(metadata.SOURCE):])
                try:
                    identity_inputs.update(metadata.metadata(task.get('body'))['covered_task_ids'])
                except ValueError:
                    pass
    answers = _resolve(identity_inputs, env, run)
    aliases = {}
    for key, answer in answers.items():
        if answer['kind'] != 'id':
            raise Invalid('invalid_task_identity')
        aliases[key] = _id(answer['id'])
    tasks, shows, divergent = {}, {}, []
    for old, group in copies.items():
        key = aliases[old]
        ordered = sorted(group, key=lambda pair: (-join.epoch_ms(pair[1]['task']['updated']),
                                                  pair[0] != root, str(pair[0])))
        checkout, chosen = ordered[0]
        task = {**chosen['task'], 'id': key}
        if task.get('parent'):
            task['parent'] = aliases[task['parent']]
        for _, other in ordered[1:]:
            record = other['task']
            theirs = {json.dumps(n, sort_keys=True) for n in record.get('notes', [])}
            mine = {json.dumps(n, sort_keys=True) for n in chosen['task'].get('notes', [])}
            if (any(record.get(f, False if f == 'lane' else None)
                    != chosen['task'].get(f, False if f == 'lane' else None) for f in STRUCTURE)
                    or not theirs <= mine or record.get('body') != chosen['task'].get('body')):
                divergent.append(key)
        if key in tasks:
            raise Invalid('conflicting_canonical_records')
        tasks[key] = task
        shows[key] = {**chosen, 'task': task, '_checkout': str(checkout)}
    investigations = []
    for task in tasks.values():
        source = task.get('source') or ''
        if not source.startswith(metadata.SOURCE):
            continue
        original = source[len(metadata.SOURCE):]
        row = {**task, 'canonical_source_task_id': aliases[original]}
        try:
            data = metadata.metadata(task.get('body'))
            if aliases.get(data['source_task_id']) != aliases[original]:
                raise Invalid('source_metadata_mismatch')
            canonical = {**data, 'source_task_id': aliases[original],
                         'covered_task_ids': [aliases[k] for k in data['covered_task_ids']]}
            # Revalidate uniqueness after alias resolution; original bytes remain untouched.
            metadata.metadata('```obs-postmortem/1\n'+json.dumps(canonical)+'\n```')
            row['canonical_metadata'] = canonical
        except ValueError:
            row['metadata_error'] = 'investigation_metadata_unknown'
        investigations.append(row)
    return {'project': layout, 'tasks': tasks, 'shows': shows, 'aliases': aliases,
            'divergent_task_ids': sorted(set(divergent)), 'investigations': investigations}


@contextmanager
def filing_lock(state_dir):
    directory = state_directory(Path(state_dir))
    try:
        fd = os.open('postmortem.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
    finally:
        os.close(directory)
    try:
        private(os.fstat(fd), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy('postmortem filer busy') from exc
        yield
    finally:
        os.close(fd)


def _result_path(state_dir, source):
    return Path(state_dir)/'postmortem-results'/f'{_id(source)}.json'


def _read_result(path):
    if not path.parent.exists():
        return None
    directory = state_directory(path.parent)
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            return None
    finally:
        os.close(directory)
    with os.fdopen(fd) as handle:
        private(os.fstat(handle.fileno()), 0o600)
        data = json.load(handle)
    if (not isinstance(data, dict) or data.get('schema') != 1
            or not isinstance(data.get('initial_body'), str)
            or hashlib.sha256(data['initial_body'].encode()).hexdigest() != data.get('initial_body_sha256')
            or data.get('source') != metadata.SOURCE + path.stem
            or metadata.metadata(data['initial_body']) != data.get('metadata')
            or data['metadata']['source_task_id'] != path.stem):
        raise Invalid('invalid_original_result')
    landed, run = data.get('add_result'), data.get('index_run')
    if (data.get('title') != 'Investigate excessive activity for '+path.stem
            or data.get('outcome') not in ('prepared', 'created', 'reused', 'unknown', 'error')
            or not isinstance(run, dict) or set(run) != {'started_ms', 'finished_ms'}
            or any(type(run[k]) is not int for k in run)
            or run['started_ms'] > run['finished_ms']
            or run['finished_ms'] != data['metadata']['as_of_ms']
            or (landed is not None and (not isinstance(landed, dict)
                or not isinstance(landed.get('id'), str)
                or not metadata.TASK_ID.fullmatch(landed['id'])
                or landed.get('source') != data['source']))):
        raise Invalid('invalid_original_result')
    return data


def _write_result(path, data):
    directory = state_directory(path.parent)
    temp = '.'+path.name+'.'+uuid.uuid4().hex+'.tmp'
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'w') as handle:
                json.dump(data, handle, sort_keys=True, allow_nan=False)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(directory)


def _window_projection(events, task_ids, bound):
    columns = ('task_id','note_index','at_ms','kind','session_key','detail')
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE task_events ('+','.join(columns)+')')
        conn.executemany('INSERT INTO task_events VALUES (?,?,?,?,?,?)',
                         [tuple(e[k] for k in columns) for e in events])
        conn.executescript((apply.VIEWS/'task_windows.sql').read_text())
        projected = []
        for w in activity.rows(conn,'SELECT * FROM task_windows'):
            end = min(bound,w['close_ms']) if w['close_ms'] is not None else bound
            if w['task_id'] in task_ids and w['open_ms'] < end:
                projected.append((w['task_id'],w['session_key'],w['open_ms'],end,w['open_note'],w['basis']))
        return sorted(projected)


def _fresh(candidate, observed):
    snapshot = candidate['_snapshot']
    frozen, live = snapshot['tasks'], observed['tasks']
    key = candidate['task_id']
    scope = set(candidate['task_ids'])
    paths = activity.lineage(frozen, key, 'parent')[0]
    relevant = scope | set(paths)
    if relevant.intersection(observed['divergent_task_ids']):
        raise Invalid('task_copies_divergent')
    if not relevant <= live.keys():
        raise Invalid('task_missing')
    if activity.descendants(live, key) != scope:
        raise Invalid('task_graph_changed')
    live_events = {key:join.task_index_rows(show,0,'')[1]
                   for key,show in observed['shows'].items()}
    updated = {}
    for task_id in relevant:
        before, after = frozen[task_id], live[task_id]
        if (any(before.get(f, False if f == 'lane' else None)
                != after.get(f, False if f == 'lane' else None) for f in STRUCTURE)
                or after['status'] in ('dropped', 'moved')):
            raise Invalid('task_structure_changed')
        old_children = {k for k,r in frozen.items() if r.get('parent') == task_id}
        new_children = {k for k,r in live.items() if r.get('parent') == task_id}
        if old_children != new_children:
            raise Invalid('task_graph_changed')
        def lifecycle(rows):
            return [(r['at_ms'], r['note_index'], r['kind'], r['session_key'],
                     r['state'], r.get('detail') == 'ambiguous') for r in rows
                    if r['task_id'] == task_id and r['at_ms'] < candidate['as_of_ms']
                    and r['kind'] in ('start', 'resume', 'park', 'close', 'gate', 'note', 'run')]
        if lifecycle(live_events[task_id]) != lifecycle(snapshot['events']):
            raise Invalid('task_lifecycle_changed')
        updated[task_id] = after.get('updated')
    project_ids = live.keys() | {k for k,r in frozen.items() if r.get('project') == candidate['project']}
    events = [e for e in snapshot['events'] if e['task_id'] not in project_ids]
    events.extend(e for rows in live_events.values() for e in rows)
    # A later endpoint can extend a continuation back into the frozen clock.
    if (_window_projection(events,relevant,candidate['as_of_ms'])
            != _window_projection(snapshot['events'],relevant,candidate['as_of_ms'])):
        raise Invalid('task_lifecycle_changed')
    return updated


def _original(candidate, profile):
    block = {'source_task_id': candidate['task_id'], 'covered_task_ids': candidate['task_ids'],
             **{k: candidate[k] for k in ('activation_cutoff_ms', 'as_of_ms', 'threshold_hours', 'method_version')}}
    fence = '```obs-postmortem/1\n'+json.dumps(block, sort_keys=True)+'\n```'
    metadata.metadata(fence)
    trigger = {k: candidate[k] for k in DECISION_FIELDS if k in candidate}
    safe_profile = {k: profile[k] for k in PROFILE_FIELDS if k in profile}
    if 'coverage' in safe_profile:
        coverage = dict(safe_profile['coverage'])
        for key in ('unavailable_sessions', 'blocked_task_ids'):
            coverage[key] = examples(coverage[key])
        coverage['blocked_task_ids_in_scope'] = sorted(
            set(profile['coverage']['blocked_task_ids']).intersection(candidate['task_ids']))
        safe_profile['coverage'] = coverage
    if 'diagnostics' in safe_profile:
        diagnostics = examples(profile['diagnostics'])
        diagnostics['rows'] = [{k:examples(v) if isinstance(v,list) else v for k,v in d.items()}
                               for d in diagnostics['rows']]
        safe_profile['diagnostics'] = {'counts':dict(Counter(d['kind'] for d in profile['diagnostics'])),
                                       'examples':diagnostics}
    body = (f"Investigate excessive recorded activity for {candidate['task_id']}.\n"
            'The clock is inferred recorded activity, not verified productive work.\n'
            f"Rerun: bin/obs report profile --task {candidate['task_id']} --json\n\n"
            + fence + '\n\nTrigger decision\n```json\n'
            + json.dumps(trigger, sort_keys=True, allow_nan=False) + '\n```\n\nTrigger profile\n```json\n'
            + json.dumps(safe_profile, sort_keys=True, allow_nan=False) + '\n```\n\nProcedure\n' + PROCEDURE)
    return {'schema': 1, 'source': metadata.SOURCE + candidate['task_id'],
            'title': 'Investigate excessive activity for '+candidate['task_id'], 'metadata': block,
            'initial_body': body, 'initial_body_sha256': hashlib.sha256(body.encode()).hexdigest(),
            'index_run': profile['index_run'], 'add_result': None, 'outcome': 'prepared'}


def file_one(candidate, profile, settings, state_dir, env, *, run=subprocess.run):
    """Reconcile source first, preserve original evidence, then attempt one native add."""
    landed_id = None
    try:
        key = _id(candidate['task_id'])
        project = candidate['project']
        config = settings['projects'].get(project, {})
        if (not settings['enabled'] or candidate['state'] != 'would_file'
                or candidate['threshold_hours'] != settings['hours']
                or config.get('activation_cutoff_ms') != candidate['activation_cutoff_ms']):
            raise Invalid('candidate_settings_mismatch')
        observed = collect(env, project, run=run)
        existing = [r for r in observed['investigations'] if r['canonical_source_task_id'] == key]
        if len(existing) > 1:
            raise Invalid('conflicting_investigations')
        if existing:
            record = existing[0]
            if record['id'] in observed['divergent_task_ids'] or 'canonical_metadata' not in record:
                raise Invalid('investigation_metadata_unknown')
            return {'outcome': 'reused', 'investigation_id': record['id'],
                    'metadata': record['canonical_metadata']}
        fresh_updated = _fresh(candidate, observed)
        path = _result_path(state_dir, key)
        original = _read_result(path)
        if original is None:
            original = _original(candidate, profile)
            _write_result(path, original)
        if any(original['metadata'][field] != candidate[field]
               for field in ('activation_cutoff_ms', 'threshold_hours')):
            raise Invalid('pending_trigger_settings_changed')
        # The saved body and its membership/time bounds survive a retry's newer profile.
        if len(original['initial_body'].encode()) >= 128*1024:
            raise Invalid('trigger_body_exceeds_tasks_argument_limit')
        tracker = ['tasks', '-C', observed['project']['root']]
        command = [*tracker, 'add', f'Investigate activity for {key}',
                   '--long-title', original['title'], '--tldr', 'Review excessive recorded activity',
                   '--source', original['source'], '--body', original['initial_body'],
                   '--priority', '1', '--size', 'm', '--complexity', 'mid',
                   '--process', 'direct', '--origin', 'agent', '--json']
        try:
            added, warning = _call(command, env, run, allow_warnings=True)
            if (not isinstance(added.get('id'), str) or not metadata.TASK_ID.fullmatch(added['id'])
                    or added.get('action') not in ('created', 'reused')):
                raise Invalid('invalid_add_response')
            landed_id = added['id']
            shown, _ = _call([*tracker, 'show', landed_id, '--json'], env, run)
            task = shown.get('task')
            if (not isinstance(task, dict) or task.get('id') != landed_id
                    or task.get('source') != original['source']):
                raise Invalid('invalid_add_response')
            original['add_result'] = {'id': landed_id, 'source': task['source']}
            try:
                if metadata.metadata(task.get('body')) != original['metadata']:
                    raise ValueError('add metadata mismatch')
            except ValueError as exc:
                raise Invalid('add_metadata_unknown') from exc
            original.update(add_result=original['add_result'],
                            outcome='error' if warning else 'created',
                            error='tasks_commit_warning' if warning else None)
            _write_result(path, original)
            return {'outcome': original['outcome'], 'investigation_id': task['id'],
                    'metadata': original['metadata'], 'fresh_updated': fresh_updated,
                    **({'error': original['error']} if warning else {})}
        except Invalid as exc:
            original.update(outcome='unknown', error=str(exc))
            _write_result(path, original)
            return {'outcome': 'unknown', 'error': str(exc), 'investigation_id': landed_id}
    except (Invalid, KeyError, TypeError, OSError, ValueError) as exc:
        return {'outcome': 'error', 'error': str(exc) if isinstance(exc, Invalid) else 'invalid_filing_evidence',
                'investigation_id': landed_id}


def _git_original(investigation, project, env, run):
    records = Path(project['records'])
    root = Path(git(records, ['rev-parse', '--show-toplevel'], env, run).strip())
    path = (records/'tasks'/f'{_id(investigation["id"])}.md').relative_to(root).as_posix()
    additions = git(root, ['log', '--follow', '--diff-filter=A', '--format=%H', '--', path],
                    env, run).splitlines()
    if len(additions) != 1 or not re.fullmatch('[0-9a-f]{40,64}', additions[0]):
        raise Invalid('creation_history_unavailable')
    history = git(root, ['log', '--follow', '--format=%H', '--name-status', '--', path], env, run)
    current = path
    sha = None
    creation = []
    for line in history.splitlines():
        if re.fullmatch('[0-9a-f]{40,64}', line):
            sha = line
        elif line.startswith('R'):
            fields = line.split('\t')
            if len(fields) != 3 or fields[2] != current:
                raise Invalid('ambiguous_creation_history')
            current = fields[1]
        elif line.startswith('A\t'):
            if line[2:] != current or sha is None:
                raise Invalid('ambiguous_creation_history')
            creation.append((sha, current))
    if len(creation) != 1:
        raise Invalid('creation_history_unavailable')
    sha, old_path = creation[0]
    if sha != additions[0]:
        raise Invalid('ambiguous_creation_history')
    text = git(root, ['show', f'{sha}:{old_path}'], env, run)
    # Identity fields only: tasks itself parses the current record/body, never this module.
    front = re.match(r'\A---\n(.*?)\n---\n', text, re.S)
    if not front:
        raise Invalid('creation_identity_mismatch')
    for field, expected in [('id', investigation['id']), ('source', investigation['source'])]:
        values = re.findall(r'^'+field+r':\s*(.*?)\s*$', front[1], re.M)
        if len(values) != 1 or values[0].strip('"\'') != expected:
            raise Invalid('creation_identity_mismatch')
    try:
        data = metadata.metadata(text[front.end():])
    except ValueError as exc:
        raise Invalid('creation_metadata_unknown') from exc
    if metadata.SOURCE + data['source_task_id'] != investigation['source']:
        raise Invalid('creation_identity_mismatch')
    return {'original_metadata': data, 'creation_sha': sha,
            'record_path_at_creation': old_path, 'record_path': path}


def recovery(investigation, project, state_dir, env, *, run=subprocess.run):
    """Return verifiable original metadata and repair guidance; never edit a task."""
    try:
        key = _id(investigation['id'])
        source = investigation['source']
        if not isinstance(source, str) or not source.startswith(metadata.SOURCE):
            raise Invalid('invalid_source')
        source_id = _id(source[len(metadata.SOURCE):])
        evidence, missing = [], []
        try:
            evidence.append(_git_original(investigation, project, env, run))
        except Invalid as exc:
            if str(exc) in ('creation_identity_mismatch', 'ambiguous_creation_history',
                            'creation_metadata_unknown'):
                return {'state': 'conflict', 'diagnostics': [str(exc)]}
            missing.append('creation_history_unavailable')
        except (OSError, ValueError):
            missing.append('creation_history_unavailable')
        try:
            original = _read_result(_result_path(state_dir, source_id))
            if original:
                landed = original.get('add_result')
                if landed is not None and landed.get('id') != key:
                    raise Invalid('original_result_identity_mismatch')
                evidence.append({'original_metadata': original['metadata'],
                                 'initial_body_sha256': original['initial_body_sha256']})
            else:
                missing.append('original_result_unavailable')
        except (OSError, ValueError, TypeError):
            if not evidence:
                return {'state': 'conflict', 'diagnostics': ['invalid_original_result'],
                        'instruction': 'Preserve the unusable private result and recover verified creation history before repairing.'}
            missing.append('invalid_original_result')
        if not evidence:
            return {'state': 'unrecoverable', 'diagnostics': missing,
                    'repair': f'tasks edit {key} --body <restored-body>'}
        if any(e['original_metadata'] != evidence[0]['original_metadata'] for e in evidence[1:]):
            return {'state': 'conflict', **evidence[0],
                    'fallback_metadata':evidence[1]['original_metadata'],
                    'diagnostics': ['original_evidence_disagrees'],
                    'instruction': 'Preserve both originals. Resolve their disagreement against the creation SHA/path before restoring the body or correcting the private result; coverage remains blocked.'}
        return {'state': 'recoverable', **evidence[0], 'diagnostics': missing,
                'repair': f'tasks edit {key} --body <restored-body>',
                'instruction': 'Restore this exact original block, preserving the rest of the current body and source.'}
    except (KeyError, Invalid, TypeError):
        return {'state': 'unrecoverable', 'diagnostics': ['invalid_investigation_identity']}
