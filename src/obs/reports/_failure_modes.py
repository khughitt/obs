"""Failed-call modes ranked by the distinct tasks they recur in.

A failed call is attributed through response ownership (`turn_owners`, as cost and tests
read it): owned when one task owns its response, shared when several do, unattributed when
none does. Only owned calls name a task, so shared and unattributed calls are counted
beside the tasks, never spread across them.
"""

from collections import defaultdict
from datetime import datetime, timezone

from obs.views import table

# Task ids listed per mode: enough to open a few examples, not an inventory. The text shows
# fewer so a harness's table fits a 100-column terminal.
EXAMPLES = 3
TEXT_EXAMPLES = 2
# The mode the labels give a failure no rule recognised: labelled, but not explained.
UNCLASSIFIED = 'unclassified'

FAILED = '''
SELECT c.harness, c.session_id, c.response_id, c.at_ms, c.failure_mode, c.failure_kind,
       s.project
FROM tool_calls_unique c
JOIN sessions s ON s.file_id = c.file_id AND s.harness = c.harness AND s.session_id = c.session_id
WHERE c.is_error = 1
  AND (:since_ms IS NULL OR c.at_ms >= :since_ms)
  AND (:harness IS NULL OR c.harness = :harness)
'''


def _owners(conn, wanted):
    """(harness, response) -> [(task, sharers)] for the wanted responses. The frozen table has
    no identity index, so it is read once rather than probed per call."""
    owners = defaultdict(list)
    for harness, response, task, sharers in conn.execute(
            'SELECT harness, response_id, task_id, sharers FROM turn_owners'):
        if (harness, response) in wanted:
            owners[(harness, response)].append((task, sharers))
    return owners


def _ownership(found):
    if not found:
        return 'unattributed', None
    if len(found) == 1 and found[0][1] == 1:
        return 'owned', found[0][0]
    if all(sharers > 1 for _, sharers in found):
        return 'shared', None
    raise ValueError('turn_owners returned inconsistent ownership')


def report(conn, project=None, harness=None, since_ms=None):
    """Views must already be applied and turn_owners frozen by the caller.

    `project` selects the owning task's project for an owned call and the session's project
    otherwise; `since_ms` and `harness` select the call."""
    calls = conn.execute(FAILED, {'since_ms': since_ms, 'harness': harness}).fetchall()
    owners = _owners(conn, {(h, rid) for h, _, rid, *_ in calls if rid is not None})
    task_projects = dict(conn.execute('SELECT task_id, project FROM task_records'))

    groups, coverage = {}, {}
    for h, session, response, at_ms, mode, kind, session_project in calls:
        state, task = _ownership(owners.get((h, response)) if response is not None else None)
        if project is not None and (task_projects.get(task) if task else session_project) != project:
            continue
        group = groups.setdefault((h, mode, kind), {
            'harness': h, 'mode': mode, 'kind': kind, 'calls': 0, 'owned_calls': 0,
            'shared_calls': 0, 'unattributed_calls': 0, 'sessions': set(),
            'first_ms': at_ms, 'last_ms': at_ms, 'by_task': defaultdict(lambda: [0, 0])})
        group['calls'] += 1
        group[f'{state}_calls'] += 1
        group['sessions'].add(session)
        group['first_ms'], group['last_ms'] = min(group['first_ms'], at_ms), max(group['last_ms'], at_ms)
        totals = coverage.setdefault(h, {'harness': h, 'failed_calls': 0, 'labelled_calls': 0,
                                         'classified_calls': 0, 'owned_calls': 0, 'shared_calls': 0,
                                         'unattributed_calls': 0, 'tasks': set()})
        totals['failed_calls'] += 1
        totals['labelled_calls'] += mode is not None
        totals['classified_calls'] += mode not in (None, UNCLASSIFIED)
        totals[f'{state}_calls'] += 1
        if task is not None:
            seen = group['by_task'][task]
            seen[0] += 1
            seen[1] = max(seen[1], at_ms)
            totals['tasks'].add(task)

    rows = []
    for group in groups.values():
        by_task = group.pop('by_task')
        ranked = sorted(by_task, key=lambda t: (-by_task[t][0], -by_task[t][1], t))
        rows.append({**group, 'tasks': len(by_task), 'sessions': len(group['sessions']),
                     'examples': ranked[:EXAMPLES]})
    rows.sort(key=lambda r: (-r['tasks'], -r['calls'], r['harness'], r['mode'] is None,
                             r['mode'] or '', r['kind'] or ''))
    indexed = conn.execute('SELECT MAX(indexed_at_ms) FROM files').fetchone()[0]
    return {'view': 'failures',
            'window': {'since_ms': since_ms, 'project': project, 'harness': harness,
                       'indexed_at_ms': indexed},
            'coverage': [{**c, 'tasks': len(c['tasks'])} for _, c in sorted(coverage.items())],
            'rows': rows}


def _day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime('%Y-%m-%d')


def _minute(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime('%Y-%m-%d %H:%M')


def render(payload, *, width=100):
    """A window line, then per harness its coverage line and its modes, ranked as in JSON."""
    window = payload['window']
    since = f"since {_day(window['since_ms'])}" if window['since_ms'] is not None else 'all time'
    indexed = (f"index read {_minute(window['indexed_at_ms'])}" if window['indexed_at_ms'] is not None
               else 'index empty')
    lines = [*table.wrap_display(
        f"Failure modes by affected task, {since} (UTC); "
        f"{window['project'] or 'all projects'}, {window['harness'] or 'all harnesses'}; {indexed}", width)]
    if not payload['rows']:
        return '\n'.join([*lines, 'no failed calls'])
    for c in payload['coverage']:
        share = round(100 * c['classified_calls'] / c['failed_calls'])
        rows = [{'mode': r['mode'] or 'unlabelled', 'kind': r['kind'], 'tasks': r['tasks'],
                 'calls': r['calls'], 'shared': r['shared_calls'], 'unattr': r['unattributed_calls'],
                 'examples': ' '.join(r['examples'][:TEXT_EXAMPLES]) or None}
                for r in payload['rows'] if r['harness'] == c['harness']]
        lines += ['', *table.wrap_display(
            f"{c['harness']}: {c['failed_calls']} failed calls, {c['labelled_calls']} labelled, "
            f"{c['classified_calls']} classified ({share}%); owned {c['owned_calls']}, "
            f"shared {c['shared_calls']}, unattributed {c['unattributed_calls']}; {c['tasks']} tasks", width),
            table.table(rows, width=width)]
    return '\n'.join(lines)
