"""Pure post-mortem eligibility and retrospective hourly simulation."""
from collections import defaultdict
from decimal import Decimal
import json

from obs.postmortem import metadata
from obs.work import activity


def prepare(snapshot, attributed, projects):
    """Task paths, memberships and per-task frames. Only tasks of `projects` (the
    projects being decided) are classified: `decide_prepared` reads no other task's frame, and
    classification walks every routed session's calls."""
    tasks = snapshot['tasks']
    paths, members, routed = {}, defaultdict(set), defaultdict(list)
    for key in tasks:
        paths[key] = activity.lineage(tasks, key, 'parent')[0]
        for parent in paths[key]:
            members[parent].add(key)
    # Route a shared fragment only to common ancestors of all its candidates.
    for fragment in attributed['fragments']:
        ids = fragment['candidate_ids']
        if ids and all(key in paths for key in ids):
            common = set(paths[ids[0]])
            for key in ids[1:]:
                common.intersection_update(paths[key])
            for key in common:
                routed[key].append(fragment)
    # Each task's frame marks the stretches off-task relative to that task's own scope.
    frames = defaultdict(list, {key: activity.scope_fragments(snapshot, fragments, key)[0]
                                for key, fragments in routed.items()
                                if tasks[key]['project'] in projects})
    return paths, members, frames


def _investigations(investigations, paths, members):
    sources, masks, blocked, diagnostics = defaultdict(list), [], set(), []
    for record in investigations:
        source = record.get('source')
        if not isinstance(source, str) or not source.startswith(metadata.SOURCE):
            continue
        key = source[len(metadata.SOURCE):]
        sources[key].append(record['id'])
        try:
            data = metadata.metadata(record.get('body'))
            if data['source_task_id'] != key:
                raise ValueError('source and source_task_id disagree')
            masks.append({**data, 'investigation_id': record['id']})
        except ValueError as exc:
            blocked.update(paths.get(key, []))
            blocked.update(members.get(key, []))
            diagnostics.append({'kind': 'investigation_metadata_unknown', 'task_id': key,
                                'investigation_id': record['id'], 'reason': str(exc),
                                'required_schema': 'obs-postmortem/1',
                                'repair': f'tasks edit {record["id"]} --body <restored-body>'})
    for key, ids in sources.items():
        if len(ids) > 1:
            blocked.update(paths.get(key, []))
            blocked.update(members.get(key, []))
            diagnostics.append({'kind': 'conflicting_investigations', 'task_id': key,
                                'investigation_ids': sorted(ids)})
    return sources, masks, blocked, diagnostics


def _reason(task, members, windows):
    if task['lane']:
        return 'lane'
    if task['status'] == 'dropped' and task.get('decayed'):
        return 'decayed'
    if task['status'] in ('dropped', 'moved'):
        return task['status']
    if (task['source'] or '').startswith(metadata.SOURCE):
        return 'generated_investigation'
    if task['every']:
        return 'recurring'
    if task['status'] == 'idea' and task['task_id'] not in windows:
        return 'idea_without_windows'
    if len(members) > 1 and task['process'] != 'planned':
        return 'non_planned_parent'
    return None


def _crossing(intervals, threshold):
    used = 0
    for start, end in intervals:
        if Decimal(used + end - start) > threshold:
            return start + int(threshold // 1) - used + 1
        used += end - start
    return None


def decide_prepared(snapshot, attributed, hours, cutoffs, investigations, observation_hour_ms,
                    prepared, bound):
    threshold = metadata.hours(hours)
    paths, members, frames = prepared
    sources, masks, blocked, diagnostics = _investigations(investigations, paths, members)
    mask_scopes = [(m,frozenset(m['covered_task_ids'])) for m in masks]
    blocked.update(attributed['coverage']['blocked_task_ids'])
    decisions, planned = [], []
    windows = {w['task_id'] for w in snapshot['windows'] if w['open_ms'] < bound}
    for key in sorted(paths, key=lambda k: (-len(paths[k]), k)):
        task = snapshot['tasks'][key]
        if task['project'] not in cutoffs:
            continue
        cutoff = metadata._ms(cutoffs[task['project']])
        fragments = [{**f, 'end_ms': min(f['end_ms'], bound)} for f in frames[key]
                     if f['start_ms'] < bound]
        scope = members[key]
        task_masks = [m for m,covered in mask_scopes if not scope.isdisjoint(covered)]
        initial = activity.eligible_intervals(fragments, scope, cutoff_ms=cutoff)
        remaining = initial
        deductions = []
        for n, mask in enumerate(task_masks):
            residual = activity.eligible_intervals(fragments, scope, cutoff_ms=cutoff,
                                                  coverages=task_masks[:n+1])
            removed = sum(b-a for a,b in remaining) - sum(b-a for a,b in residual)
            if removed:
                deductions.append({'investigation_id': mask['investigation_id'],
                                   'source_task_id': mask['source_task_id'],
                                   'activation_cutoff_ms': mask['activation_cutoff_ms'],
                                   'as_of_ms': mask['as_of_ms'],
                                   'deducted_activity_hours': removed / metadata.HOUR})
            remaining = residual
        # The off-task time the stretches took off this clock: the same cutoff and masks
        # with the stretches restored, less the residual (measure's off_task_hours is
        # before both, so a parent's figure repeats its masked descendants' time).
        removed = 0
        if any(f.get('off_task') for f in fragments):
            restored = activity.eligible_intervals([{**f, 'off_task': False} for f in fragments],
                                                   scope, cutoff_ms=cutoff, coverages=task_masks)
            removed = sum(b-a for a,b in restored) - sum(b-a for a,b in remaining)
        measured = activity.measure(fragments, scope, cutoff_ms=cutoff, coverages=task_masks)
        # These global counters belong to the full profile, not this routed subset.
        measured.pop('global_unassigned_hours')
        measured.pop('shared_outside_scope_hours')
        reason = _reason(task, scope, windows)
        crossing = _crossing(remaining, threshold)
        first_hour = ((crossing + metadata.HOUR - 1) // metadata.HOUR) * metadata.HOUR if crossing is not None else None
        row = {'task_id': key, 'project': task['project'], 'task_ids': sorted(scope),
               'as_of_ms': bound, 'activation_cutoff_ms': cutoff, 'threshold_hours': hours,
               'method_version': metadata.METHOD_VERSION, **measured,
               'initial_eligible_activity_hours': sum(b-a for a,b in initial) / metadata.HOUR,
               'eligible_off_task_hours': removed / metadata.HOUR,
               'coverage_deductions': deductions,
               'existing_investigation_ids': sorted(sources[key]),
               'threshold_crossed_ms': crossing, 'first_eligible_hour_ms': first_hour,
               'observation_hour_ms': observation_hour_ms,
               'catch_up_candidate': first_hour is not None and observation_hour_ms > first_hour,
               'ineligible_reason': reason}
        if key in blocked:
            row.update(state='unknown', eligible_activity_hours=None, eligible_off_task_hours=None,
                       threshold_crossed_ms=None, first_eligible_hour_ms=None,
                       catch_up_candidate=False)
        elif reason:
            row['state'] = 'ineligible'
        elif sources[key]:
            row['state'] = 'already_investigated'
        elif crossing is not None:
            row['state'] = 'would_file'
            anchors = sorted({(f['start_ms'],f['end_ms'],ref['file_id'],
                               ref['start_offset'],ref['end_offset'])
                              for f in activity.eligible_fragments(fragments,scope,
                                  cutoff_ms=cutoff,coverages=task_masks) for ref in f['source_refs']})
            row['eligible_source_anchors'] = {
                'rows':[dict(zip(('start_ms','end_ms','file_id','start_offset','end_offset'),a))
                        for a in anchors[:20]],
                'total':len(anchors),'shown':min(20,len(anchors)),'truncated':len(anchors)>20}
            mask = {'source_task_id': key, 'covered_task_ids': sorted(scope),
                    'activation_cutoff_ms': cutoff, 'as_of_ms': bound,
                    'threshold_hours': hours, 'method_version': metadata.METHOD_VERSION}
            planned.append(mask)
            mask_scopes.append(({**mask, 'investigation_id': 'planned:' + key},frozenset(scope)))
        elif initial and not remaining:
            row['state'] = 'covered'
        else:
            row['state'] = 'below_limit'
        decisions.append(row)
    return {'schema_version': 1, 'method_version': metadata.METHOD_VERSION, 'as_of_ms': bound,
            'index_run': snapshot['index_run'], 'threshold_hours': hours,
            'complete': not diagnostics and not any(r['state'] == 'unknown' for r in decisions),
            'decisions': decisions, 'planned_coverage': planned,
            'diagnostics': [*attributed['diagnostics'], *diagnostics]}


def decide(snapshot, attributed, *, hours, cutoffs, investigations, observation_hour_ms=None):
    """Evaluate a frozen snapshot; proposed filings immediately mask ancestor residuals."""
    metadata.hours(hours)
    for cutoff in cutoffs.values():
        metadata._ms(cutoff)
    observation = (snapshot['index_run']['started_ms'] // metadata.HOUR * metadata.HOUR
                   if observation_hour_ms is None else metadata._ms(observation_hour_ms))
    if observation % metadata.HOUR:
        raise ValueError('observation_hour_ms must be a UTC hour boundary')
    return decide_prepared(snapshot, attributed, hours, cutoffs, investigations, observation,
                   prepare(snapshot, attributed, set(cutoffs)),
                   min(snapshot['as_of_ms'], attributed['as_of_ms']))


def simulate(snapshot, attributed, hours, cutoff_ms, until_ms):
    """Hourly retrospective policy with frozen topology and empty initial coverage."""
    metadata.hours(hours)
    cutoff, until = metadata._ms(cutoff_ms), metadata._ms(until_ms)
    if cutoff > until or until > min(snapshot['as_of_ms'], attributed['as_of_ms']):
        raise ValueError('simulation bounds must be ordered within the frozen snapshot')
    cutoffs = {r['project']: cutoff for r in snapshot['tasks'].values()}
    prepared = prepare(snapshot, attributed, set(cutoffs))
    investigations, filings, series = [], [], []
    complete, diagnostics = True, []
    first_hour = (cutoff + metadata.HOUR - 1) // metadata.HOUR * metadata.HOUR
    for hour in range(first_hour, until + 1, metadata.HOUR):
        result = decide_prepared(snapshot, attributed, hours, cutoffs, investigations, hour, prepared, hour)
        current = [r for r in result['decisions'] if r['state'] == 'would_file']
        filings.extend(current)
        series.append({'observation_hour_ms': hour, 'count': len(current),
                       'per_project': dict((project, sum(r['project'] == project for r in current))
                                           for project in sorted(cutoffs))})
        for mask in result['planned_coverage']:
            investigations.append({'id': f'sim-{len(investigations):06x}',
                                   'source': metadata.SOURCE + mask['source_task_id'],
                                   'body': '```obs-postmortem/1\n' + json.dumps(mask) + '\n```'})
        complete = complete and result['complete']
        diagnostics = result['diagnostics']
    left_censored = sorted({w['task_id'] for w in snapshot['windows']
                            if w['open_ms'] < cutoff and (w['close_ms'] is None
                                                         or w['close_ms'] > cutoff)})
    return {'schema_version': 1, 'method_version': metadata.METHOD_VERSION, 'retrospective': True,
            'topology': 'frozen_snapshot', 'index_run': snapshot['index_run'],
            'activation_cutoff_ms': cutoff, 'until_ms': until, 'threshold_hours': hours,
            'complete': complete, 'diagnostics': diagnostics, 'would_file': filings,
            'volume_series': series, 'first_run_volume': series[0]['count'] if series else 0,
            'left_censored_task_ids': left_censored}
