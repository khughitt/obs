"""Read-only turn-pause history reporting; hook, task and transcript facts stay separate."""

import copy
from collections import defaultdict
import datetime
import json
import math
import os
from pathlib import Path
import subprocess
import time

FORBIDDEN_KEYS = frozenset({'prompt_guards', 'cwd', 'schedules', 'raw_schedule'})
METRICS = ('active', 'calls', 'spawns', 'compactions')
KINDS = {'turn_start', 'warning', 'enforced_pause', 'notification', 'turn_reset',
         'turn_resume', 'session_end'}
HARNESS = ('claude-code', 'codex')


def unavailable_handoff(reason, detail=''):
    return dict(version=1, observed_at=time.time(), host=None,
                coverage=dict(status='unavailable', scope='local_store',
                              observation='per_root_atomic', store_exists=None, roots_observed=0),
                events=[], truncated=False, retention={}, cleanup_debt=0,
                diagnostics=[dict(reason=reason, detail=detail)])


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _private(value):
    if isinstance(value, dict):
        if FORBIDDEN_KEYS.intersection(value):
            raise ValueError('private fields in pause handoff')
        for child in value.values():
            _private(child)
    elif isinstance(value, list):
        for child in value:
            _private(child)


def _event(event):
    if not isinstance(event, dict) or type(event.get('version')) is not int or event['version'] != 1:
        raise ValueError('invalid pause event version')
    if (event.get('harness') not in HARNESS or event.get('kind') not in KINDS
            or any(not isinstance(event.get(k), str) or not event[k]
                   for k in ('root', 'generation', 'host'))
            or any(type(event.get(k)) is not int or event[k] < 1 for k in ('turn', 'sequence'))
            or not _number(event.get('at')) or event.get('source') != 'hook'):
        raise ValueError('invalid pause event')
    snap = event.get('snapshot')
    if snap is not None:
        if not isinstance(snap, dict) or not isinstance(snap.get('counted'), dict):
            raise ValueError('invalid pause snapshot')
        for name in METRICS:
            pair = snap.get(name)
            if (not isinstance(pair, dict) or not _number(pair.get('limit'))
                    or type(snap['counted'].get(name)) is not bool
                    or not (_number(pair.get('used')) or
                            (pair.get('used') is None and not snap['counted'][name]))):
                raise ValueError('invalid pause metric')


def _evidence(source):
    for name in ('task_evidence', 'session_evidence'):
        items = source.get(name, [])
        if not isinstance(items, list):
            raise ValueError('invalid pause evidence list')
        for item in items:
            if (not isinstance(item, dict) or not _number(item.get('at'))
                    or not isinstance(item.get('source_locator'), str) or not item['source_locator']
                    or not isinstance(item.get('evidence_type'), str)
                    or type(item.get('range_stop')) not in (bool, type(None))
                    or (item.get('qualified_session') is not None
                        and not isinstance(item['qualified_session'], str))):
                raise ValueError('invalid pause source evidence')
            enclosing = item.get('enclosing_turn')
            if enclosing is not None and (not isinstance(enclosing, dict)
                    or not isinstance(enclosing.get('generation'), str)
                    or type(enclosing.get('turn')) is not int or enclosing['turn'] < 1):
                raise ValueError('invalid enclosing turn evidence')


def validate_handoff(payload):
    _private(payload)
    if not isinstance(payload, dict) or type(payload.get('version')) is not int or payload['version'] != 1:
        raise ValueError('unsupported pause handoff version')
    if 'cases' in payload:
        if not isinstance(payload['cases'], list):
            raise ValueError('invalid pause cases')
        for case in payload['cases']:
            if not isinstance(case, dict) or not isinstance(case.get('hook_events'), list):
                raise ValueError('invalid pause case')
            for event in case['hook_events']:
                _event(event)
            _evidence(case)
    else:
        field = 'summaries' if 'summaries' in payload else 'events'
        if not isinstance(payload.get(field), list):
            raise ValueError('invalid pause handoff rows')
        if not isinstance(payload.get('coverage'), dict) or payload['coverage'].get('status') not in (
                'available', 'partial', 'unavailable'):
            raise ValueError('invalid pause coverage')
        for row in payload[field]:
            if field == 'events':
                _event(row)
            elif not isinstance(row, dict) or not isinstance(row.get('root'), str):
                raise ValueError('invalid pause summary')
        _evidence(payload)
    return payload


def _event_key(event):
    return tuple(event[k] for k in ('harness', 'root', 'generation', 'turn', 'sequence'))


def collect_handoff(env=os.environ, *, harness=None, session=None, since_ms=None,
                    until_ms=None, limit=1000, run=subprocess.run):
    """Fetch retained context before applying date filters; never query private pause files."""
    fixture = env.get('OBS_HQ_PAUSE_FILE')
    if fixture:
        path = Path(fixture)
        if not path.is_absolute():
            raise ValueError('OBS_HQ_PAUSE_FILE must be absolute')
        return validate_handoff(json.loads(path.read_text()))
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('pause history limit must be 1..1000')
    child_env = {k: v for k, v in env.items() if not k.startswith('GIT_')}

    def query(command, selected=None, n=1000):
        argv = ['hq', 'pause', command, '--json', '-n', str(n)]
        if harness is not None:
            argv += ['--harness', harness]
        if selected is not None:
            argv += ['--session', selected]
        try:
            result = run(argv, env=child_env, timeout=10, capture_output=True, text=True,
                         stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return unavailable_handoff('hq_unavailable')
        if result.returncode:
            return unavailable_handoff('hq_unavailable', f'exit {result.returncode}')
        try:
            payload = json.loads(result.stdout)
        except (ValueError, TypeError):
            return unavailable_handoff('invalid_handoff')
        return validate_handoff(payload)

    found = query('history', session, limit)
    if not found.get('truncated') or session is not None:
        return found
    summaries = query('list')
    partial = (summaries['coverage']['status'] != 'available' or summaries.get('truncated', False)
               or summaries['coverage'].get('unobserved_roots', 0) > 0)
    roots = set()
    for summary in summaries.get('summaries', []):
        closed = summary.get('ended_at')
        if closed is None:
            closed = summary.get('root_ended_at')
        start = summary.get('started_at')
        if ((since_ms is None or closed is None or closed * 1000 >= since_ms)
                and (until_ms is None or start is None or start * 1000 <= until_ms)):
            roots.add(summary['root'])
    events = {_event_key(e): e for e in found['events']}
    diagnostics = list(found.get('diagnostics', [])) + summaries.get('diagnostics', [])
    for root in sorted(roots):
        recovered = query('history', root)
        partial |= recovered['coverage']['status'] != 'available' or recovered.get('truncated', False)
        diagnostics.extend(recovered.get('diagnostics', []))
        events.update((_event_key(e), e) for e in recovered.get('events', []))
    found = copy.deepcopy(found)
    found['events'] = sorted(events.values(), key=lambda e: (e['at'], _event_key(e)))
    found['truncated'] = bool(partial)
    found['diagnostics'] = diagnostics
    if partial:
        found['coverage']['status'] = 'partial'
        found['diagnostics'].append(dict(reason='history_truncated'))
    return found


def _matches(item, episode, turns, *, allow_unstamped=False):
    key = item.get('qualified_session')
    if key is None and not allow_unstamped:
        return False
    if key is not None and key != episode['qualified_session']:
        return False
    enclosing = item.get('enclosing_turn')
    if isinstance(enclosing, dict):
        return enclosing.get('generation') == episode['generation'] and enclosing.get('turn') in turns
    at = item.get('at')
    return (episode['boundary_complete'] and _number(at) and at >= episode['started_at']
            and (episode['ended_at'] is None or at < episode['ended_at']))


def segment_episodes(handoff):
    validate_handoff(handoff)
    sources = handoff.get('cases', [handoff])
    grouped, evidence, labels = defaultdict(dict), [], {}
    for source in sources:
        events = source.get('hook_events', source.get('events', []))
        for event in events:
            identity = tuple(event[k] for k in ('harness', 'root', 'generation', 'turn'))
            grouped[identity][event['sequence']] = event
            if event['kind'] == 'turn_start' and source.get('id'):
                labels[identity] = source['id']
        evidence.append(source)
    episodes = []
    for identity, indexed in sorted(grouped.items()):
        events = sorted(indexed.values(), key=lambda e: (e['at'], e['sequence']))
        start = next((e['at'] for e in events if e['kind'] == 'turn_start'), None)
        end = next((e['at'] for e in reversed(events)
                    if e['kind'] in ('turn_reset', 'turn_resume', 'session_end')), None)
        h, root, generation, turn = identity
        episodes.append(dict(case_id=labels.get(identity), harness=h, root=root, generation=generation,
                             qualified_session=f'{h}:{root}', turn=turn, started_at=start, ended_at=end,
                             boundary_complete=start is not None, hook_events=events))
    for pos, episode in enumerate(episodes):
        if episode['ended_at'] is None and pos + 1 < len(episodes):
            following = episodes[pos + 1]
            if all(episode[k] == following[k] for k in ('harness', 'root', 'generation')):
                episode['ended_at'] = following['started_at']
        for name in ('task_evidence', 'session_evidence'):
            episode[name] = [copy.deepcopy(item) for source in evidence
                             if source.get('root', episode['root']) == episode['root']
                             for item in source.get(name, [])
                             if _matches(item, episode, {episode['turn']}, allow_unstamped=name == 'task_evidence')]
        episode['evidence_supplied'] = {
            name: any(name in s and s.get('root', episode['root']) == episode['root'] for s in evidence)
            for name in ('task_evidence', 'session_evidence')}
    folded = []
    for episode in episodes:
        previous = folded[-1] if folded else None
        if previous and all(previous[k] == episode[k] for k in ('harness', 'root', 'generation')):
            resume = next((e for e in previous['hook_events'] if e['kind'] == 'turn_resume'
                           and e.get('reason') == 'genuine_user'
                           and e.get('snapshot') and e['snapshot'].get('paused') is not None), None)
            if (resume and any(e['kind'] == 'enforced_pause' for e in previous['hook_events'])
                    and resume['at'] == episode['started_at']
                    and not any(e['kind'] in ('warning', 'enforced_pause') for e in episode['hook_events'])
                    and not any(e.get('range_stop') is True for e in episode['task_evidence'])):
                previous.update(resumed_turn=episode['turn'], resumed_started_at=episode['started_at'],
                                ended_at=episode['ended_at'])
                previous['hook_events'] += episode['hook_events']
                for name in ('task_evidence', 'session_evidence'):
                    previous[name] += episode[name]
                continue
        folded.append(episode)
    return folded


def _rows(conn, query, params=()):
    cursor = conn.execute(query, params)
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def correlate_sqlite(conn, episode):
    """The index proves activity and lifecycle facts, never a park's prose purpose."""
    task = copy.deepcopy(episode['task_evidence'])
    session = copy.deepcopy(episode['session_evidence'])
    found = dict(task_evidence=task, session_evidence=session, reconstructed_activity=None,
                 transcript_status='supplied' if session else 'missing', project=None,
                 task_id=None, conflicting_join=False)
    if conn is not None and episode['boundary_complete']:
        params = dict(harness=episode['harness'], root=episode['root'], key=episode['qualified_session'],
                      start=episode['started_at'] * 1000,
                      end=episode['ended_at'] * 1000 if episode['ended_at'] is not None else 1 << 62)
        sessions = _rows(conn, '''SELECT s.project, f.missing_since_ms FROM sessions s JOIN files f
            USING (file_id) WHERE s.harness=:harness AND s.session_id=:root''', params)
        current = [s for s in sessions if s['missing_since_ms'] is None]
        projects = {s['project'] for s in current if s['project'] is not None}
        if len(projects) == 1:
            found['project'] = next(iter(projects))
        if not episode['evidence_supplied']['task_evidence']:
            events = _rows(conn, '''SELECT e.*, t.project, t.missing_since_ms FROM task_events e
                JOIN task_records t USING (task_id)
                WHERE e.at_ms >= :start AND e.at_ms < :end AND e.kind IN ('park','close')
                  AND (e.session_key=:key OR (e.kind='park' AND e.task_id IN
                    (SELECT task_id FROM task_commands WHERE harness=:harness AND session_id=:root)))
                ORDER BY e.at_ms, e.task_id, e.note_index''', params)
            for event in events:
                if event['kind'] == 'close' and event['state'] != 'done':
                    continue
                detail = json.loads(event['detail'] or '{}') if event['kind'] == 'park' else {}
                matched = event['session_key'] == params['key']
                item = dict(qualified_session=event['session_key'] if matched else None,
                            task_id=event['task_id'], project=event['project'], at=event['at_ms'] / 1000,
                            evidence_type=('task_done' if event['kind'] == 'close' else
                                           'task_park' if matched else 'unstamped_task_park'),
                            waiting_on=detail.get('waiting_on'), park_reason=detail.get('reason'),
                            range_stop=False if event['kind'] == 'close' else None, range_reason=None,
                            source_locator=f"tasks:{event['task_id']}#note-{event['note_index']}")
                task.append(item)
                found['conflicting_join'] |= event['missing_since_ms'] is not None
        available = bool(current)
        if available:
            found['transcript_status'] = 'available'
            calls = _rows(conn, '''SELECT c.call_id, MIN(c.at_ms) AS at_ms FROM tool_calls c
                JOIN files f USING (file_id)
                JOIN sessions s ON s.file_id=c.file_id AND s.harness=c.harness AND s.session_id=c.session_id
                WHERE c.harness=:harness AND c.session_id=:root AND c.at_ms>=:start AND c.at_ms<:end
                  AND f.missing_since_ms IS NULL GROUP BY c.call_id''', params)
            child = conn.execute('''SELECT COUNT(DISTINCT c.call_id) FROM tool_calls c
                JOIN files f USING (file_id)
                JOIN sessions s ON s.file_id=c.file_id AND s.harness=c.harness AND s.session_id=c.session_id
                WHERE c.harness=:harness AND c.at_ms>=:start AND c.at_ms<:end
                  AND s.parent_session=:root AND f.missing_since_ms IS NULL''', params).fetchone()[0]
            dispatch = conn.execute('''SELECT COUNT(DISTINCT d.call_id) FROM dispatch_prompts d
                JOIN files f USING (file_id)
                JOIN sessions s ON s.file_id=d.file_id AND s.harness=d.harness AND s.session_id=d.session_id
                WHERE d.harness=:harness AND d.session_id=:root AND d.at_ms>=:start AND d.at_ms<:end
                  AND f.missing_since_ms IS NULL''', params).fetchone()[0]
            snapshots = [e for e in episode['hook_events'] if e.get('snapshot') is not None]
            last_at = snapshots[-1]['at'] * 1000 if snapshots else params['start']
            found['reconstructed_activity'] = dict(indexed_root_calls=len(calls), indexed_child_calls=child,
                indexed_dispatches=dispatch, indexed_root_calls_after_last_snapshot=sum(c['at_ms'] > last_at for c in calls),
                source='index.sqlite', evidence_class='inferred')
            if not episode['evidence_supplied']['session_evidence']:
                turns = _rows(conn, '''SELECT t.response_id, MIN(t.at_ms) AS at_ms FROM turns t
                    JOIN files f USING (file_id)
                    JOIN sessions s ON s.file_id=t.file_id AND s.harness=t.harness AND s.session_id=t.session_id
                    WHERE t.harness=:harness AND t.session_id=:root AND t.at_ms>=:start AND t.at_ms<:end
                      AND f.missing_since_ms IS NULL GROUP BY t.response_id''', params)
                parks = [e for e in task if e['evidence_type'] in ('task_park', 'unstamped_task_park')]
                warnings = [e for e in episode['hook_events'] if e['kind'] == 'warning']
                pauses = [e for e in episode['hook_events'] if e['kind'] == 'enforced_pause']
                evidence_type, activity, closure = None, [], None
                if warnings and not pauses and not parks:
                    warning_at = warnings[-1]['at']
                    activity = [c for c in calls + turns if c['at_ms'] > warning_at * 1000]
                    closure = next((e for e in task if e['evidence_type'] == 'task_done'
                                    and e['at'] > warning_at), None)
                    if activity and closure:
                        evidence_type = 'continued_execution_and_completion'
                if episode.get('resumed_turn'):
                    resumed = episode['resumed_started_at']
                    activity = [c for c in calls + turns if c['at_ms'] >= resumed * 1000]
                    if activity and not any(e['at'] >= resumed for e in parks):
                        evidence_type = 'genuine_user_prompt'
                if evidence_type:
                    record = min(activity, key=lambda c: c['at_ms'])
                    session.append(dict(qualified_session=params['key'], at=record['at_ms'] / 1000,
                        evidence_type=evidence_type, range_stop=False, range_reason=None,
                        source_locator=f"session:{params['key']}#" + record.get('call_id', record.get('response_id')),
                        task_id=closure['task_id'] if closure else None))
    ids = {e['task_id'] for e in task + session if e.get('task_id')}
    if len(ids) == 1:
        found['task_id'] = next(iter(ids))
        found['project'] = next((e['project'] for e in task if e.get('project')),
                                found['task_id'].rsplit('-', 1)[0])
    elif len(ids) > 1:
        found['conflicting_join'] = True
    return found


CATEGORIES = ('enforced_pause', 'pre_enforcement_self_stop', 'continued_after_warning',
              'ordinary_human_gate', 'genuine_user_resume', 'unknown')
STOP_REASONS = {
    'unit_interpretation_error': ('unit_interpretation_error', 'active'),
    'warning_treated_as_gate': ('warning_stop', 'calls'),
    'warning_stop': ('warning_stop', 'calls'),
    'worker_calls_added_to_root': ('counter_scope_error', 'calls'),
    'counter_scope_error': ('counter_scope_error', 'calls'),
    'proactive_spawn_cap_at_30_of_30': ('proactive_threshold_stop', 'spawns'),
    'proactive_threshold_stop': ('proactive_threshold_stop', 'spawns'),
}


def _snapshot(event):
    if event is None or event.get('snapshot') is None:
        return None
    snap = event['snapshot']
    return dict(at=event['at'], sequence=event['sequence'], kind=event['kind'],
                limits_sha=snap.get('limits_sha'), paused=snap.get('paused'),
                counted=snap.get('counted'), scopes=snap.get('scopes'),
                counters={name: snap[name]['used'] for name in METRICS},
                limits={name: snap[name]['limit'] for name in METRICS},
                source='hook', evidence_class='observed')


def classify_episode(episode, correlated):
    events = episode['hook_events']
    task, session = correlated['task_evidence'], correlated['session_evidence']
    warnings = [e for e in events if e['kind'] == 'warning']
    pauses = [e for e in events if e['kind'] == 'enforced_pause']
    pause = pauses[-1] if pauses else None
    parks = [e for e in task if e['evidence_type'] in ('task_park', 'unstamped_task_park')]
    proof = [e for e in session if e.get('source_locator')
             and e.get('qualified_session') == episode['qualified_session']]
    corroborated = bool(proof)
    if pause:
        corroborated = any(e['evidence_type'] == 'hook_refusal_observed' and e.get('range_stop') is True
                           and e.get('range_reason') == pause['reason'] for e in proof)
    resumed = (episode.get('resumed_turn') is not None
               and any(e['evidence_type'] == 'genuine_user_prompt' and e.get('range_stop') is False for e in proof)
               and not any(e['at'] >= episode['resumed_started_at'] for e in parks))
    uncertain = (correlated['conflicting_join'] or not proof
                 or any(e.get('qualified_session') is None or e.get('range_stop') is None for e in task))
    # Explicit enclosing-turn evidence remains usable when the opening hook event was evicted.
    if not episode['boundary_complete']:
        uncertain |= not (task and proof and all(e.get('enclosing_turn') for e in task + proof))
    purpose = {e.get('range_stop') for e in parks + proof}
    reasons = {e.get('range_reason') for e in parks + proof if e.get('range_stop') is True}
    uncertain |= len(purpose) > 1 or len(reasons) > 1
    category, subcategory, interruption, continuation = 'unknown', 'missing_or_ambiguous_evidence', None, 'unknown'
    reason = warnings[-1]['reason'] if warnings else None
    if resumed:
        category, subcategory, interruption, continuation, reason = (
            'genuine_user_resume', 'resumed_after_enforced_pause', True, 'resumed_by_user', pause['reason'])
        corroborated = True
    elif pause:
        category, subcategory, interruption, continuation, reason = (
            'enforced_pause', f"{pause['reason']}_limit", True, 'stopped', pause['reason'])
    elif not uncertain:
        if warnings and not parks and any(e['evidence_type'] == 'continued_execution_and_completion'
                                         and e.get('range_stop') is False for e in proof):
            category, subcategory, interruption, continuation = (
                'continued_after_warning', 'completed_within_budget', False, 'continued')
        elif parks and purpose == {True} and len(reasons) == 1 and next(iter(reasons)) in STOP_REASONS:
            category, interruption, continuation = 'pre_enforcement_self_stop', True, 'stopped'
            subcategory, reason = STOP_REASONS[next(iter(reasons))]
            if subcategory != 'unit_interpretation_error' and warnings:
                reason = warnings[-1].get('reason') or reason
        elif parks and purpose == {False} and all(e.get('waiting_on') == 'user' for e in parks):
            category, subcategory, interruption, continuation, reason = (
                'ordinary_human_gate', 'spec_or_plan_approval', False, 'awaiting_user_gate', None)
    if not pause:
        corroborated = bool(proof) and category != 'unknown'
    snapshots = [e for e in events if e.get('snapshot') is not None]
    terminal = pause if category == 'enforced_pause' else next(
        (e for e in reversed(events) if e['kind'] == 'session_end' and e.get('snapshot') is not None), None)
    observed = [e['at'] for e in events + task + session]
    at = max((e['at'] for e in parks), default=pause['at'] if pause else max(observed))
    return dict(case_id=episode['case_id'], harness=episode['harness'], root=episode['root'],
        qualified_session=episode['qualified_session'], generation=episode['generation'], turn=episode['turn'],
        task_id=correlated['task_id'], project=correlated['project'], started_at=episode['started_at'],
        ended_at=episode['ended_at'], stopped_at=at if interruption else None,
        date=datetime.datetime.fromtimestamp(at, datetime.timezone.utc).date().isoformat(),
        category=category, subcategory=subcategory, interruption=interruption, continuation=continuation, reason=reason,
        last_snapshot=_snapshot(snapshots[-1] if snapshots else None), terminal_counters=_snapshot(terminal),
        reconstructed_activity=correlated['reconstructed_activity'], event_kinds=[e['kind'] for e in events],
        provenance=dict(hook_evidence_class='observed',
            task_evidence_class='unknown' if any(e.get('qualified_session') is None for e in task) else 'observed' if task else 'none',
            park_fields_evidence_class='claimed' if parks else 'none',
            session_evidence_class=('inferred' if any(e['evidence_type'] == 'assistant_pause_report' for e in proof)
                                    else 'observed') if proof else 'unknown',
            session_corroborated=corroborated, boundary_complete=episode['boundary_complete'],
            stamped_session=episode['qualified_session'] if task and not uncertain else None,
            task_locator=next((e.get('source_locator') for e in task), None),
            session_locator=next((e.get('source_locator') for e in proof), None)))


def report(conn=None, *, project=None, harness=None, session=None, since_ms=None, until_ms=None, handoff=None):
    if handoff is None:
        handoff = collect_handoff() if os.environ.get('OBS_HQ_PAUSE_FILE') else unavailable_handoff('handoff_not_supplied')
    validate_handoff(handoff)
    episodes = segment_episodes(handoff)
    rows, diagnostics = [], list(handoff.get('diagnostics', []))
    for episode in episodes:
        if harness is not None and episode['harness'] != harness or session is not None and episode['root'] != session:
            continue
        correlated = correlate_sqlite(conn, episode)
        row = classify_episode(episode, correlated)
        times = [e['at'] * 1000 for e in episode['hook_events'] + correlated['task_evidence'] + correlated['session_evidence']]
        if not any((since_ms is None or at >= since_ms) and (until_ms is None or at < until_ms) for at in times):
            continue
        if project is not None and row['project'] != project:
            continue
        if not episode['boundary_complete']:
            diagnostics.append(dict(reason='boundary_incomplete', qualified_session=episode['qualified_session'], turn=episode['turn']))
        rows.append(row)
    coverage = copy.deepcopy(handoff.get('coverage', dict(status='available', scope='fixture',
        observation='per_root_atomic', store_exists=None, roots_observed=len({e['root'] for e in episodes}))))
    coverage.update(retention=handoff.get('retention', {}), cleanup_debt=handoff.get('cleanup_debt', 0),
                    truncated=handoff.get('truncated', False), zero_events_proves_none=False)
    # Retained local hook history does not establish coverage of all possible agent self-stops.
    finished = conn.execute('SELECT MAX(finished_ms) FROM index_runs WHERE complete=1').fetchone()[0] if conn else None
    observed_at = handoff.get('observed_at', max((e['at'] for ep in episodes for e in ep['hook_events']), default=0))
    counts = {name: sum(r['category'] == name for r in rows) for name in CATEGORIES}
    subcounts = {}
    for row in rows:
        subcounts[row['subcategory']] = subcounts.get(row['subcategory'], 0) + 1
    return dict(view='interruptions', schema_version=1,
        window=dict(project=project, harness=harness, session=session, since_ms=since_ms, until_ms=until_ms),
        freshness=dict(observed_at=observed_at, host=handoff.get('host', next((e['host'] for ep in episodes for e in ep['hook_events']), None)),
            index_available=conn is not None, index_last_finished_ms=finished,
            freshness_lag_ms=max(0, observed_at * 1000 - finished) if finished is not None else None),
        coverage=coverage, counts=dict(episodes=len(rows), interruptions=sum(r['interruption'] is True for r in rows),
                                       by_category=counts, by_subcategory=subcounts), rows=rows, diagnostics=diagnostics)


def render(found):
    coverage, freshness = found['coverage'], found['freshness']
    lines = [f"turn-pause host={freshness['host']} coverage={coverage['status']} roots={coverage.get('roots_observed', 0)} "
             f"retained={coverage.get('retained_event_min_at')}..{coverage.get('retained_event_max_at')} "
             f"dropped_events={coverage.get('dropped_events', 0)} cleanup_debt={coverage['cleanup_debt']} "
             f"index_last_finished_ms={freshness['index_last_finished_ms']}; zero rows do not prove zero interruptions",
             f"interruptions={found['counts']['interruptions']} " + ' '.join(
                 f'{name}={n}' for name, n in found['counts']['by_category'].items())]
    for row in found['rows']:
        snap = row['last_snapshot']
        snapshot = f"{snap['counters']} / {snap['limits']} @{snap['at']}/{snap['kind']}" if snap else 'unknown'
        terminal = row['terminal_counters']
        terminal_text = f"observed {terminal['counters']} / {terminal['limits']}" if terminal else 'unknown'
        lines.append(f"{row['date']} {row['qualified_session']} turn={row['turn']} task={row['task_id']} "
                     f"{row['category']}/{row['subcategory']} reason={row['reason']} "
                     f"last_snapshot={snapshot} terminal_counters={terminal_text} "
                     f"reconstructed_activity(inferred)={row['reconstructed_activity']} "
                     f"continuation={row['continuation']} evidence={row['provenance']}")
    return '\n'.join(lines)
