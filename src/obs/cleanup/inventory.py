"""Pure cleanup inventory/classification, with a separate collection entry point."""
import copy
import json

from obs.cleanup import _sources
from obs.cleanup import _assertions
from obs.work import join


_SCOPE_UNKNOWNS = ['host_pointers_uninspected', 'process_use_uninspected']


def _ref(owner):
    return owner if owner.startswith('refs/heads/') else 'refs/heads/' + owner


def _resource(project, kind, identity, *, path=None, ref=None, presence='unknown'):
    return dict(project=project, kind=kind, identity=identity, path=path, ref=ref, head=None,
                presence=presence, reachable=None, flags=dict(comparison=False, bare=False,
                detached=False, prunable=None, lock_reason=None), status=dict(
                state='not_applicable' if kind != 'worktree' else 'unknown', tracked=None, untracked=None, ignored=None), errors=[])


def build(snapshot: dict) -> dict:
    """Join only supplied observations; no filesystem, clock, session probe or subprocess."""
    resources = copy.deepcopy(snapshot['resources'])
    projects = {p['prefix']: p for p in snapshot['projects']}
    tasks = snapshot['tasks']; claims = snapshot['claims'] or []
    diagnostics = copy.deepcopy(snapshot['diagnostics'])
    paths = {(p['host'], p['project'], p['path']): p for p in snapshot['paths']}
    host = snapshot['host']; records = []; checkpoints = []; operations = []

    def location(raw, project, owner_host=host):
        if not isinstance(raw, str) or not raw or not isinstance(owner_host, str) or not owner_host:
            return None
        return paths.get((owner_host, project, raw))

    def same_path(a, b):
        return a is not None and b is not None and a['resolved'] is not None and a['resolved'] == b['resolved']

    def project_of(task_id):
        return task_id.rsplit('-', 1)[0]

    def owner_fields(task_id, entry):
        show = entry['show']; t = show['task']; park = show.get('park') or {}
        return [('task.owner', t.get('owner')), ('park.owner', park.get('owner'))] + [
            ('claim.owner', c.get('owner')) for c in claims if c['id'] == task_id]

    def eligible(owner, project):
        return isinstance(owner, str) and bool(owner) and _ref(owner) not in (
            'refs/heads/main', projects[project]['comparison_ref'])

    for task_id, entry in sorted(tasks.items()):
        if entry['show'] is None:
            continue
        project = project_of(task_id)
        if project not in projects:
            continue
        for checkpoint in entry['evidence']['checkpoints']:
            checkpoints.append(dict(copy.deepcopy(checkpoint), task_id=task_id, project=project,
                **{'class': 'claimed', 'basis_status': checkpoint.get('basis_status', 'unvalidated')
                   if not entry.get('divergent') and not entry.get('unstable') else 'unvalidated', 'unknowns': sorted(
                    code for field, code in [('divergent', 'task_copy_divergence'), ('unstable', 'task_changed')]
                    if entry.get(field))}))
        for operation in entry['evidence'].get('operations', []):
            operations.append(dict(copy.deepcopy(operation), task_id=task_id, project=project))
        latest = {}
        for i, parsed in enumerate(entry['evidence']['retained']):
            item = copy.deepcopy(parsed); r = item['record']
            item.update(task_id=task_id, project=project, order=i, current=True, successor=None)
            if isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ('host', 'kind', 'path')):
                identity = (r['host'], r['kind'], r['path'])
                if identity in latest:
                    latest[identity]['current'] = False
                latest[identity] = item
            records.append(item)
            if not item['valid']:
                diagnostics.append(_sources._diagnostic('invalid_retention', ', '.join(item['errors']),
                    project=project, task_id=task_id, source=item['source'], kind='evidence'))
        if entry['evidence']['cleanup']:
            for _, owner in owner_fields(task_id, entry):
                if eligible(owner, project) and not any(r['project'] == project and r['ref'] == _ref(owner) for r in resources):
                    resources.append(_resource(project, 'branch', _ref(owner), ref=_ref(owner),
                        presence='absent' if projects[project]['coverage']['git'] else 'unknown'))
    for item in records:
        r = item['record']; project = item['project']
        if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and bool(r[k]) for k in ('host', 'kind', 'path')):
            continue
        if r['kind'] not in ('worktree', 'scratch', 'evidence'):
            continue
        identity = [r['host'], r['kind'], r['path']]
        fact = location(r['path'], project, r['host']) if r['kind'] == 'worktree' else None
        match = next((x for x in resources if x['kind'] == 'worktree' and r['kind'] == 'worktree'
                      and r['host'] == host and same_path(fact, location(x['path'], x['project']))), None)
        if match is None and not any(x['identity'] == identity and x['project'] == project for x in resources):
            resources.append(_resource(project, r['kind'], identity, path=r['path'],
                                       presence=fact['presence'] if fact is not None else 'unknown'))

    def matches_record(item, resource):
        r = item['record']
        if not isinstance(r, dict) or not all(
                isinstance(r.get(k), str) and bool(r[k]) for k in ('host', 'kind', 'path')):
            return False
        if resource['identity'] == [r.get('host'), r.get('kind'), r.get('path')]:
            return item['project'] == resource['project']
        return (r.get('kind') == 'worktree' and resource['kind'] == 'worktree' and r.get('host') == host
                and same_path(location(r.get('path'), item['project'], r.get('host')), location(resource['path'], resource['project'])))

    def claim_session(claim):
        try:
            exact = join.normalize_session(claim.get('session'), None)
            if exact:
                return exact
            entry = tasks.get(claim['id'])
            if not entry or entry['show'] is None:
                return None
            keys = {t['session_key'] for t in join.lifecycle_associations(entry['show']['task'])
                    if t['session_key'] and not t['ambiguous'] and join.normalize_session(
                        claim.get('session'), t['session_key'].partition(':')[0]) == t['session_key']}
            return next(iter(keys)) if len(keys) == 1 else None
        except (ValueError, TypeError):
            return None

    def session_matches(claim, key):
        return claim.get('live') and not claim.get('unverified') and claim_session(claim) == key

    def owner_supported(item, row_claims):
        if not item['valid']:
            return False
        r = item['record']; owner = r['next_owner']
        if owner.startswith('task:'):
            target = tasks.get(owner[5:])
            return bool(target and target['show'] and not target.get('divergent') and not target.get('unstable')
                        and target['show']['task']['status'] in join.OPEN_STATUSES)
        if owner.startswith('session:'):
            return any(session_matches(c, owner[8:]) for c in row_claims)
        return owner == 'user' and bool(r.get('handoff'))

    def prior_keeper(current, released, kind, history):
        # Refresh changes the checkpoint, not the identity; an intervening break does.
        identity = tuple(current['record'][k] for k in ('host', 'kind', 'path'))
        for old in reversed(history):
            if old['task_id'] != current['task_id']:
                continue
            r = old['record']
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r[k]
                    for k in ('host', 'kind', 'path')):
                break
            if tuple(r[k] for k in ('host', 'kind', 'path')) != identity:
                continue
            if not old['valid'] or r.get('state') != 'kept' or r.get('verification') != 'verified':
                break
            if ((kind == 'alias' and old['order'] < released['order'])
                    or (kind == 'transfer' and old['at_ms'] is not None and released['at_ms'] is not None
                        and old['at_ms'] < released['at_ms'])):
                return old
        return None

    rows = []
    for resource in resources:
        project = resource['project']; p = projects[project]
        row_retention = [r for r in records if matches_record(r, resource)]
        associations = {}; row_claims = []; parks = []; conflicts = []; row_unknowns = list(_SCOPE_UNKNOWNS)
        if row_retention:
            row_unknowns.append('retention_freshness_unknown')
        resource_path = location(resource['path'], project) if resource['path'] is not None else None
        for task_id, entry in sorted(tasks.items()):
            if entry['show'] is None:
                continue
            task_project = project_of(task_id); same_project = task_project == project
            if task_project not in projects:
                continue
            found = []
            owners = owner_fields(task_id, entry)
            for source, owner in owners:
                if same_project and eligible(owner, project) and resource['ref'] == _ref(owner):
                    found.append(dict(kind='branch', source=source, value=owner))
            park = entry['show'].get('park') or {}
            if same_project and isinstance(park.get('worktree'), str) and same_path(
                    location(park['worktree'], project, park.get('host', host)), resource_path):
                found.append(dict(kind='path', source='park.worktree', value=park['worktree']))
            for item in row_retention:
                if item['task_id'] == task_id:
                    found.append(dict(kind='retained', source=item['source'], value=item['record']))
            for c in claims:
                if c['id'] == task_id and same_project and isinstance(c.get('worktree'), str) and same_path(
                        location(c['worktree'], project, c.get('host', host)), resource_path):
                    found.append(dict(kind='path', source='claim.worktree', value=c['worktree']))
            if not found and same_project and isinstance(resource['identity'], str) and resource['identity'] in (entry.get('commit_associations') or {}):
                found.append(copy.deepcopy(entry['commit_associations'][resource['identity']]))
            if found:
                associations[task_id] = found
                if any(c.get('basis_status') != 'validated' for c in entry['evidence']['checkpoints']):
                    row_unknowns.append('checkpoint_basis_unvalidated')
                latest_ops = {}
                for op in entry['evidence'].get('operations', []):
                    if not op['valid'] or op['basis_status'] != 'validated':
                        conflicts.append('retention_operation_unvalidated')
                    else:
                        key = op['note']['key']
                        latest_ops[key['coordinator'], key['operation_id']] = op.get('reservation_status', op['note']['phase'])
                if any(p not in ('completed', 'reconciled') for p in latest_ops.values()):
                    conflicts.append('retention_operation_pending')
                candidates = {_ref(o) for _, o in owners if eligible(o, task_project)}
                if len(candidates) > 1:
                    conflicts.append('conflicting_owner_fields')
                if entry.get('divergent'):
                    conflicts.append('task_copy_divergence')
                if entry.get('unstable'):
                    conflicts.append('task_changed')
                if park:
                    parks.append(dict(task_id=task_id, **park))
        for claim in claims:
            if claim.get('prefix', project_of(claim['id'])) != project:
                continue
            located = ((eligible(claim.get('owner'), project) and resource['ref'] == _ref(claim['owner']))
                       or (isinstance(claim.get('worktree'), str) and same_path(
                           location(claim['worktree'], project, claim.get('host', host)), resource_path)))
            if located or claim['id'] in associations:
                row_claims.append(copy.deepcopy(claim))
                if claim.get('live') and not located:
                    conflicts.append('claim_resource_unknown')
        row_claims.sort(key=lambda c: (c['id'], c.get('session', '')))
        parks.sort(key=lambda park: park['task_id'])
        currents = [r for r in row_retention if r['current']]
        for item in currents:
            r = item['record']
            if not item['valid']:
                conflicts.append('invalid_retention')
            elif r['state'] == 'kept' and (r['verification'] != 'verified' or not owner_supported(item, row_claims)):
                conflicts.append('retention_owner_or_verification_unknown')
            elif r['state'] == 'released':
                kind = item['release_kind']
                if kind in ('alias', 'transfer'):
                    successors = []
                    custody_only = kind == 'transfer' and r['kind'] in ('scratch', 'evidence')
                    history = records if custody_only else row_retention
                    candidates = [other for other in history if other['current']]
                    for other in candidates:
                        if (other is item or not owner_supported(other, row_claims)
                                or other['record']['verification'] != 'verified' or other['record']['state'] != 'kept'
                                or other['record']['host'] != r['host'] or other['record']['kind'] != r['kind']
                                or (custody_only and other['record']['path'] != r['path'])
                                or other['task_id'] != (item['task_id'] if kind == 'alias' else item['target'])):
                            continue
                        prior = prior_keeper(other, item, kind, history)
                        if prior is not None:
                            successors.append((other, prior))
                    if len(successors) == 1 and (custody_only or (
                            resource['presence'] == 'present' and resource_path is not None and resource_path['stable'])):
                        current, prior = successors[0]
                        item['successor'] = dict(task_id=current['task_id'], source=prior['source'], current_source=current['source'])
                    else:
                        conflicts.append('identity_release_unestablished')
                elif kind == 'unknown':
                    conflicts.append('release_disposition_unknown')
                elif resource['presence'] == 'present':
                    conflicts.append('released_resource_present')
            if r.get('state') == 'kept' and resource['presence'] == 'absent':
                conflicts.append('kept_resource_absent')
        for task_id in associations:
            if any(not r['valid'] and (not isinstance(r['record'], dict) or not all(
                    isinstance(r['record'].get(k), str) and bool(r['record'][k]) for k in ('host', 'kind', 'path'))
                    or r['record'].get('kind') not in ('worktree', 'scratch', 'evidence'))
                    for r in records if r['task_id'] == task_id):
                conflicts.append('unplaced_invalid_retention')
        cleanups = [dict(c, task_id=task_id) for task_id in associations for c in tasks[task_id]['evidence']['cleanup']]
        blocked = False; completed = False; resolved = False; prose_retained = False
        # A sequence is local to a task: another task's completion cannot clear its blocker.
        for task_id in associations:
            sequence = [c['kind'] for c in cleanups if c['task_id'] == task_id]
            pending = False; history = False; finished = False
            for kind in sequence:
                if kind == 'blocked': pending = True; history = True; finished = False
                if kind == 'completed': finished = True; pending = False
                if kind == 'blocker_resolved': history = True; pending = False
                if kind in ('retained', 'deferred'): prose_retained = True
            blocked |= pending; completed |= finished; resolved |= history and finished and not pending
        if resource['presence'] == 'present' and resolved:
            conflicts.append('resolution_resource_present')
        if resource['errors']:
            conflicts.extend(resource['errors'])
        if resource_path is not None and (resource_path['error'] or not resource_path['stable']):
            conflicts.append('path_unavailable_or_changed')
        for item in currents:
            r = item['record']
            if r.get('kind') == 'worktree':
                fact = location(r['path'], item['project'], r['host'])
                if fact is None or fact['error'] or not fact['stable']:
                    conflicts.append('retention_path_unknown')
        if snapshot['claims'] is None or not all(p['coverage'].values()):
            conflicts.append('source_coverage_missing')
        if any(c.get('live') and c.get('unverified') for c in row_claims):
            conflicts.append('claim_unverifiable')
        if resource['kind'] == 'worktree' and resource['presence'] == 'present' and resource['status']['state'] != 'known':
            conflicts.append('status_unknown')
        if resource['presence'] == 'unknown':
            conflicts.append('resource_presence_unknown')
        associated_tasks = [tasks[t]['show']['task'] for t in sorted(associations)]
        open_tasks = [t for t in associated_tasks if t['status'] in join.OPEN_STATUSES]
        done_tasks = [t for t in associated_tasks if t['status'] == 'done']
        first_parent_heads = set(p.get('first_parent_heads') or [])

        def open_leaf_integrated(task_obj):
            entry = tasks[task_obj['id']]
            show_env = entry['show']
            if (task_obj['status'] != 'doing' or (show_env.get('children') or task_obj.get('children'))
                    or task_obj.get('lane')):
                return False
            last_ms = entry.get('last_lifecycle_ms')
            if last_ms is None:
                return False
            proofs = [q for q in snapshot['proofs']
                      if q['task_id'] == task_obj['id'] and q['resource'] == resource['identity']]
            return any((resource['head'] not in first_parent_heads or resource['head'] == w)
                       and ((q.get('witness_integration_ms') or {}).get(w) or 0) > last_ms
                       for q in proofs for w in q['witnesses'])

        kept = [r for r in currents if owner_supported(r, row_claims) and r['record']['state'] == 'kept'
                and r['record']['verification'] == 'verified']
        # Incompatible keepers must not be resolved by whichever note was visited last.
        if len({(r['record']['next_owner'], r['record']['cleanup_trigger']) for r in kept}) > 1:
            conflicts.append('conflicting_retention')
        for conflict in sorted(set(conflicts) & {'released_resource_present', 'kept_resource_absent',
                'resolution_resource_present', 'conflicting_owner_fields', 'identity_release_unestablished', 'conflicting_retention'}):
            diagnostics.append(_sources._diagnostic(conflict, 'Contradictory or unestablished disposition evidence',
                project=project, resource=resource['identity'], kind='evidence'))
        assessment = 'unknown'; confidence = 'unknown'; reasons = []; owner = 'maintainer:' + project
        action = 'Establish ownership and the missing resource evidence.'
        clean_resource = (resource['kind'] != 'worktree' or (
            resource['status']['state'] == 'known' and not resource['status']['tracked'] and not resource['status']['untracked']))
        if resource['kind'] in ('scratch', 'evidence'):
            row_unknowns.append('record_only_uninspected')
            reasons = ['record_only']
            reasons.extend(sorted(set(conflicts)))
            invalid_scope = {'invalid_retention', 'unplaced_invalid_retention', 'conflicting_retention',
                             'retention_owner_or_verification_unknown'}
            if kept and not invalid_scope.intersection(conflicts):
                owner = kept[0]['record']['next_owner']
            action = 'Verify the recorded item and its checkpoint at the recorded trigger.'
        elif resource['flags']['comparison']:
            reasons = ['comparison_checkout']; owner = 'none'; action = 'No cleanup action for the comparison checkout.'
        elif conflicts:
            assessment = 'ambiguous'; reasons = sorted(set(conflicts))
            action = 'Resolve the named uncertainty or contradiction and record disposition.'
        elif (open_tasks and not done_tasks and not any(c.get('live') and not c.get('unverified') for c in row_claims)
                and not kept and not prose_retained and not blocked
                and resource['presence'] == 'present' and resource['reachable'] is True and clean_resource
                and all(open_leaf_integrated(t) for t in open_tasks)):
            assessment = 'review'; confidence = 'medium'; reasons = ['merged_work_task_open']
            owner = 'task:' + open_tasks[0]['id']
            action = 'Verify that post-start work is integrated on comparison, close the open task, and remove the leftover resource.'
        elif open_tasks or any(c.get('live') and not c.get('unverified') for c in row_claims):
            assessment = 'active'; confidence = 'observed'; reasons = ['associated_open_work']
            if open_tasks:
                owner = 'task:' + open_tasks[0]['id']
            else:
                key = claim_session(next(c for c in row_claims if c.get('live') and not c.get('unverified')))
                owner = 'session:' + key if key else 'maintainer:' + project
            action = parks[0].get('next_step') if parks else 'Continue the associated work and preserve its retained evidence.'
            if parks and not action:
                row_unknowns.append('park_next_action_unknown')
                action = 'Establish the parked task action before continuing its work.'
        elif resource['presence'] == 'present' and done_tasks and blocked:
            assessment = 'blocked_cleanup'; confidence = 'claimed'; reasons = ['unresolved_cleanup_blocker']
            action = 'Establish the cleanup owner, recheck the recorded blocker and record disposition.'
        elif resource['presence'] == 'present' and (kept or prose_retained):
            assessment = 'retained'; confidence = 'claimed'; reasons = ['affirmative_retention']
            if kept:
                owner = kept[0]['record']['next_owner']; action = 'Recheck disposition ' + kept[0]['record']['cleanup_trigger']
            else:
                row_unknowns.extend(['retention_owner_unknown', 'retention_trigger_unknown'])
                action = 'Establish the recorded retention owner and observable trigger.'
        elif resource['presence'] == 'absent' and (resolved or (blocked and any(
                r['record']['state'] == 'released' and r['release_kind'] == 'disposal' for r in currents))):
            assessment = 'blocked_then_resolved'; confidence = 'claimed'; reasons = ['claimed_resolution_observed_absence']
            owner = 'none'; action = 'No current cleanup action; retain the claimed history and observed absence separately.'
        elif resource['presence'] == 'absent':
            assessment = 'no_current_resource'; confidence = 'observed'; reasons = ['observed_absence']
            owner = 'none'; action = 'No present leftover established.'
        elif done_tasks and resource['reachable'] is False:
            reasons = ['comparison_not_reachable']
            action = 'Check the intended integration target and history, then record disposition.'
        elif done_tasks and resource['reachable'] is True:
            status = resource['status']
            if status['state'] == 'known' and (status['tracked'] or status['untracked']):
                assessment = 'ambiguous'; reasons = ['tracked_or_untracked_contents']
                action = 'Inspect and preserve the uncommitted contents before deciding disposition.'
            else:
                supported = True
                for t in done_tasks:
                    proofs = [q for q in snapshot['proofs'] if q['task_id'] == t['id'] and q['resource'] == resource['identity']]
                    if not (any(q['witnesses'] for q in proofs) and any(q['kind'] == 'integration' and q['integration_matches'] for q in proofs)):
                        supported = False
                if supported:
                    assessment = 'suspected_omission'; confidence = 'low'; reasons = ['completed_integrated_resource_unexplained']
                    row_unknowns.append('retention_intent_unknown')
                    action = 'Establish the last actor; inspect why this resource remains and record a reason or use the existing cleanup checks.'
                else:
                    reasons = ['integration_evidence_missing']
                    action = 'Verify task-linked implementation/integration evidence and record disposition.'
        else:
            reasons = ['association_or_completion_unknown']
        finding = assessment in ('ambiguous', 'blocked_cleanup', 'suspected_omission', 'review') or (
            assessment == 'unknown' and bool(set(reasons) & {'integration_evidence_missing', 'comparison_not_reachable'}))
        row_tasks = []
        evidence = [{'class': 'observed', 'source': 'git/tasks snapshot', 'at_ms': snapshot['finished_at_ms'], 'value': copy.deepcopy(resource)}]
        for t in associated_tasks:
            entry = tasks[t['id']]
            row_tasks.append(dict(id=t['id'], status=t['status'], completed_ms=_assertions._time(t.get('completed')),
                                  owner=t.get('owner'), record_checkout=entry['checkout'], associations=associations[t['id']],
                                  notes=copy.deepcopy(entry['evidence']['notes'])))
            for n in entry['evidence']['notes']:
                evidence.append({'class': 'claimed', 'source': n['source'], 'at_ms': n['at_ms'], 'value': n['text']})
            evidence.append({'class': 'inferred', 'source': 'task:' + t['id'], 'at_ms': None, 'value': associations[t['id']]})
        for q in snapshot['proofs']:
            if q['resource'] == resource['identity'] and q['task_id'] in associations:
                evidence.append({'class': 'observed', 'source': q['source'], 'at_ms': snapshot['finished_at_ms'], 'value': copy.deepcopy(q)})
        if assessment == 'suspected_omission':
            evidence.append({'class': 'inferred', 'source': 'cleanup assessment', 'at_ms': None, 'value': 'suspected omission; unknown intent'})
        evidence.append({'class': 'expected', 'source': 'cleanup recommendation', 'at_ms': None, 'value': action})
        preconditions = [dict(kind='ignored_entry', path=path, disposition='unknown') for path in resource['status']['ignored'] or []]
        rows.append(dict(project=project, resource=resource, tasks=row_tasks, claims=row_claims, parks=parks,
                         retention=copy.deepcopy(row_retention), assessment=assessment, confidence=confidence, finding=finding,
                         reasons=reasons, unknowns=sorted(set(row_unknowns)), removal_preconditions=preconditions,
                         next_owner=owner, next_action=action, evidence=evidence))
    present_task_ids = {t['id'] for r in rows
                        if not r['resource']['flags']['comparison']
                        and r['resource']['kind'] in ('worktree', 'branch') and r['resource']['presence'] == 'present'
                        for t in r['tasks']}
    open_integrated_tasks = []
    for task_id, entry in sorted(tasks.items()):
        if entry['show'] is None or task_id in present_task_ids:
            continue
        project = project_of(task_id)
        if project not in projects or snapshot['claims'] is None or not all(projects[project]['coverage'].values()):
            continue
        if entry.get('divergent') or entry.get('unstable'):
            continue
        t = entry['show']['task']
        if t['status'] != 'doing' or (entry['show'].get('children') or t.get('children')) or t.get('lane'):
            continue
        if any(c['id'] == task_id and (c.get('live') or c.get('unverified')) for c in claims):
            continue
        last_ms = entry.get('last_lifecycle_ms')
        if last_ms is None:
            continue
        witnesses = sorted({w for q in snapshot['proofs']
                            if q['task_id'] == task_id and q['resource'] is None
                            for w in q['witnesses']
                            if ((q.get('witness_integration_ms') or {}).get(w) or 0) > last_ms})
        if witnesses:
            open_integrated_tasks.append(dict(
                project=project, task_id=task_id, status=t['status'],
                assessment='review', confidence='medium', finding=True,
                reasons=['merged_work_task_open'], witnesses=witnesses,
                last_lifecycle_ms=last_ms, next_owner='task:' + task_id,
                next_action='Verify that post-start work is integrated on comparison and close or update the open task.'))
    return dict(contract=1, host=host, started_at_ms=snapshot['started_at_ms'], finished_at_ms=snapshot['finished_at_ms'],
                complete=not any(d['kind'] == 'coverage' for d in diagnostics),
                projects=copy.deepcopy(sorted(snapshot['projects'], key=lambda p: p['prefix'])),
                retention_checkpoints=checkpoints,
                retention_operations=operations,
                open_integrated_tasks=open_integrated_tasks,
                rows=sorted(rows, key=lambda r: (r['project'], r['resource']['kind'], json.dumps(r['resource']['identity']))), diagnostics=diagnostics)


def render(payload: dict) -> str:
    lines = [f"Read-only cleanup report: host={payload['host']} complete={str(payload['complete']).lower()}"]
    for row in sorted(payload['rows'], key=lambda r: not r['finding']):
        resource = row['resource']; ids = ', '.join(t['id'] for t in row['tasks']) or 'unassociated'
        lines.append(f"{row['assessment']} [{row['confidence']}] {row['project']} {resource['kind']} {resource['identity']} ({ids})")
        lines.append(f"  observed: presence={resource['presence']} reachable={resource['reachable']} status={resource['status']}")
        claimed = [f"{t['id']} status={t['status']} completed_ms={t['completed_ms']}" for t in row['tasks']]
        claimed += list(dict.fromkeys(c['text'] for t in row['tasks']
                                         for c in _assertions.parse_notes(t)['cleanup']))
        lines.append('  claimed: ' + ('; '.join(claimed) or 'no recorded assertion'))
        for item in row['retention']:
            if not item['current'] or not isinstance(item['record'], dict):
                continue
            r = item['record']; at = item['at_ms'] if item['at_ms'] is not None else 'unknown'
            lines.append(f"  claimed observation recorded_at_ms={at} source={item['source']} "
                         f"format={item['format']} host={r.get('host')} state={r.get('state')} verification={r.get('verification')}: {r.get('purpose')}")
            if item.get('nested_fields'):
                lines.append(f"    decoded projection omits nested fields {item['nested_fields']}; exact raw JSON retained")
            if r.get('verification') == 'unknown':
                lines.append(f"    verification_action: {r.get('verification_action')}")
        if row['assessment'] == 'suspected_omission':
            lines.append('  inferred: suspected omission; retention intent remains unknown')
        lines.append('  why: ' + ', '.join(row['reasons']))
        lines.append('  unknowns: ' + ', '.join(row['unknowns']))
        lines.append(f"  next ({row['next_owner']}): {row['next_action']}")
        for park in row['parks']:
            lines.append(f"  wait ({park['task_id']}): {park.get('waiting_on')} {park.get('reason')} {park.get('next_step')}")
    for item in payload.get('open_integrated_tasks', []):
        lines.append(f"{item['assessment']} [{item['confidence']}] {item['project']} task {item['task_id']} "
                     f"(witnesses={','.join(item['witnesses'])})")
        lines.append('  why: ' + ', '.join(item['reasons']))
        lines.append(f"  next ({item['next_owner']}): {item['next_action']}")
    for checkpoint in payload['retention_checkpoints']:
        display = {k: 'unknown' if v is None else v for k, v in checkpoint.items()}
        lines.append(f"claimed checkpoint; basis {checkpoint['basis_status']}: {checkpoint['task_id']} source={checkpoint['source']} "
                     f"recorded_at_ms={display['at_ms']} harness_session={display['harness_session']} "
                     f"harness_session_source={display['harness_session_source']}")
        lines.append('  unknowns: ' + ', '.join(checkpoint['unknowns']))
        lines.append('  ' + checkpoint['text'])
    for operation in payload.get('retention_operations', []):
        phase = operation['note']['phase'] if operation['valid'] else 'unknown'
        lines.append(f"claimed lifecycle phase {phase}; basis {operation['basis_status']}: "
                     f"{operation['task_id']} source={operation['source']} bytes_inspected=false")
    for diagnostic in payload['diagnostics']:
        # An informational diagnostic (a retired project) is no gap: it leaves `complete` alone.
        label = 'info' if diagnostic['kind'] == 'info' else f"{diagnostic['kind']} gap"
        lines.append(f"{label}: {diagnostic['project']} {diagnostic['code']}: {diagnostic['detail']}")
    return '\n'.join(lines)


def run(env: dict, project: str | None) -> dict:
    return build(_sources.collect(env, project))
