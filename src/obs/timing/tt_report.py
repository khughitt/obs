"""Infer a tt invocation's executor from a containing call, then reuse response ownership."""

from bisect import bisect_right
from collections import Counter, defaultdict
import json
import math

from obs.timing import tt_runs


RUNS = '''
SELECT r.call_id, r.start_ms, r.end_ms,
       r.start_ms = r.start_hi_ms AND r.end_lo_ms = r.end_ms, r.mode
FROM tool_runs r INDEXED BY tool_runs_by_session
WHERE r.harness = :harness AND r.session_id = :session
  AND r.start_ms < :hi AND r.end_ms >= :lo
  AND r.file_id = (SELECT u.file_id FROM tool_runs u
                   WHERE u.harness = r.harness AND u.run_id = r.run_id
                   ORDER BY u.end_ms IS NULL, u.file_id LIMIT 1)
'''
COMMANDS = '''
SELECT c.call_id, c.start_ms, c.end_ms, c.timing = 'exact', 'command'
FROM tool_commands c INDEXED BY tool_commands_by_session
WHERE c.harness = :harness AND c.session_id = :session
  AND c.call_id IS NOT NULL AND c.start_ms < :hi AND c.end_ms >= :lo
  AND c.file_id = (SELECT MIN(u.file_id) FROM tool_commands u
                   WHERE u.harness = c.harness AND u.command_id = c.command_id)
'''


def contains(at_ms, seconds, a, b):
    u = max(at_ms, a)
    return u < at_ms + 1000 and u + seconds * 1000 <= b


def _tree(root, children):
    seen, pending = {root}, [root]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in seen:
                seen.add(child)
                pending.append(child)
    return seen


def resolve(conn, rows, *, declarations):
    """Views must already be applied and turn_owners frozen by the caller.

    One result per input row, regardless of copied transcripts, ambiguous calls or
    shared task rows. Neither a missing key nor an ambiguous call borrows a model.
    """
    sessions, children = set(), defaultdict(set)
    for h, sid, parent in conn.execute('SELECT DISTINCT harness, session_id, parent_session FROM sessions'):
        sessions.add((h, sid))
        if parent:
            children[(h, parent)].add((h, sid))
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        key = row.get('session_key')
        if key and row.get('harness'):
            h, _, sid = key.partition(':')
            if h == row['harness'] and (h, sid) in sessions:
                groups[(h, sid)].append(i)

    trees, limits = {}, {}
    for root, members in groups.items():
        trees[root] = _tree(root, children)
        lo = min(rows[i]['at_ms'] for i in members)
        hi = max(rows[i]['at_ms'] for i in members) + 1000
        for session in trees[root]:
            previous = limits.get(session, (lo, hi))
            limits[session] = (min(lo, previous[0]), max(hi, previous[1]))

    calls, envelopes = {}, {}
    for (h, sid), (lo, hi) in limits.items():
        params = {'harness': h, 'session': sid, 'lo': lo, 'hi': hi}
        found = conn.execute(RUNS, params).fetchall()
        # Command-envelope timing belongs to the existing Codex measurement population.
        if h == 'codex':
            found += conn.execute(COMMANDS, params).fetchall()
        usable = []
        for cid, a, b, exact, mode in found:
            key = h, cid
            if key not in calls:
                calls[key] = conn.execute(
                    'SELECT session_id, response_id, tool FROM tool_calls '
                    'WHERE harness = ? AND call_id = ? ORDER BY file_id LIMIT 1', key).fetchone()
            call = calls[key]
            if not call or call[0] != sid:
                continue
            # Keep the existing command-envelope population, using native-origin facts.
            origin = (call[2] in declarations[h]['execution_origin_tools'] if h == 'codex'
                      else declarations[h]['tool_kinds'].get(call[2]) == 'shell')
            if origin:
                usable.append((cid, a, b, bool(exact), mode))
        envelopes[(h, sid)] = usable

    candidates = [dict() for _ in rows]
    for root, members in groups.items():
        ordered = sorted(members, key=lambda i: rows[i]['at_ms'])
        starts = [rows[i]['at_ms'] for i in ordered]
        for session in trees[root]:
            for cid, a, b, exact, mode in envelopes[session]:
                left, right = bisect_right(starts, a - 1000), bisect_right(starts, b)
                for i in ordered[left:right]:
                    row = rows[i]
                    if contains(row['at_ms'], row['seconds'], a, b):
                        match = candidates[i].setdefault((session[0], cid), {'exact': False, 'modes': set()})
                        match['exact'] |= exact
                        match['modes'].add(mode)

    # The frozen table has no identity index: project it once, rather than scanning
    # the whole table for every source invocation.
    wanted = {(key[0], calls[key][1]) for found in candidates for key in found
              if len(found) == 1 and calls[key][1] is not None}
    owners = defaultdict(list)
    for h, rid, tid, sharers in conn.execute('SELECT harness, response_id, task_id, sharers FROM turn_owners'):
        if (h, rid) in wanted:
            owners[(h, rid)].append((tid, sharers))
    turns = {}
    for key in wanted:
        turns[key] = conn.execute(
            'SELECT session_id, model FROM turns WHERE harness = ? AND response_id = ? '
            'ORDER BY file_id LIMIT 1', key).fetchone()

    result = []
    for row, found in zip(rows, candidates):
        modes = sorted({m for evidence in found.values() for m in evidence['modes']})
        enriched = {**row, 'call_match': 'ambiguous' if len(found) > 1 else 'unmatched',
                    'candidate_count': len(found), 'candidate_modes': modes,
                    'executing_session': None, 'response_id': None, 'response_known': False,
                    'basis': None, 'model': None, 'task_id': None, 'task_state': 'unresolved'}
        if len(found) == 1:
            key, evidence = next(iter(found.items()))
            sid, rid, _ = calls[key]
            enriched.update(call_match='unique', executing_session=sid, response_id=rid,
                            basis='exact' if evidence['exact'] else 'bounded')
            turn = turns.get((key[0], rid))
            if turn and turn[0] == sid:
                enriched.update(response_known=True, model=turn[1], task_state='unassigned')
                ownership = owners[(key[0], rid)]
                if ownership:
                    if all(sharers > 1 for _, sharers in ownership):
                        enriched['task_state'] = 'shared'
                    elif len(ownership) == 1 and ownership[0][1] == 1:
                        enriched.update(task_state='owned', task_id=ownership[0][0])
                    else:
                        raise ValueError('turn_owners returned inconsistent ownership')
        result.append(enriched)
    return result


def report(conn, project=None, harness=None, since_ms=None, task_id=None, *, declarations):
    """Caller owns the frozen view; coverage precedes exact-owner task filtering."""
    rows = resolve(conn, tt_runs.runs(conn, project, harness, since_ms), declarations=declarations)
    coverage = tt_runs.root_coverage(conn, project, harness, since_ms)
    for state in ('unique', 'ambiguous', 'unmatched'):
        coverage[f'{state}_call_runs'] = sum(r['call_match'] == state for r in rows)
    for basis in ('exact', 'bounded'):
        coverage[f'{basis}_match_runs'] = sum(r['basis'] == basis for r in rows)
    coverage['executing_child_runs'] = sum(
        r['call_match'] == 'unique' and r['executing_session'] != r['session_key'].partition(':')[2]
        for r in rows)
    coverage['response_known_runs'] = sum(r['response_known'] for r in rows)
    coverage['response_unknown_runs'] = len(rows) - coverage['response_known_runs']
    coverage['model_known_runs'] = sum(r['model'] is not None for r in rows)
    coverage['model_unknown_runs'] = len(rows) - coverage['model_known_runs']
    for state in ('owned', 'shared', 'unassigned', 'unresolved'):
        coverage[f'task_{state}_runs'] = sum(r['task_state'] == state for r in rows)
    projects = dict(conn.execute('SELECT task_id, project FROM task_records'))
    coverage['project_disagreement_runs'] = sum(
        r['task_state'] == 'owned' and r['project'] is not None
        and r['project'] != projects[r['task_id']] for r in rows)
    coverage['rates'] = {name: value / len(rows) if rows else None
                         for name, value in coverage.items() if name.endswith('_runs')}
    coverage['attribution'] = {'executing_session': 'inferred', 'model': 'inferred', 'task': 'inferred'}
    groups = defaultdict(list)
    for row in rows:
        if task_id is not None and (row['task_state'] != 'owned' or row['task_id'] != task_id):
            continue
        groups[tuple(row[k] for k in ('project', 'harness', 'model', 'target'))].append(row)
    result = []
    for key in sorted(groups, key=lambda fields: tuple((v is not None, v or '') for v in fields)):
        members = groups[key]
        executed = [r for r in members if r['execution'] == 'ran']
        skipped = [r for r in members if r['execution'] == 'skipped']
        seconds = math.fsum(r['seconds'] for r in executed)
        failed = sum(r['exit_code'] != 0 for r in executed)
        known = sum(r['tests'] is not None for r in executed)
        result.append({**dict(zip(('project', 'harness', 'model', 'target'), key)),
                       'runs': len(members), 'seconds': seconds, 'hours': seconds / 3600,
                       'executed_runs': len(executed), 'skipped_runs': len(skipped),
                       'decision_seconds': math.fsum(r['seconds'] for r in skipped),
                       'execution_reasons': dict(Counter(r['execution_reason'] for r in members)),
                       'failed_runs': failed, 'failure_rate': failed / len(executed) if executed else None,
                       'empty_runs': sum(r['tests'] == 0 and r['exit_code'] == 0 for r in executed),
                       'tests_known_runs': known, 'tests_unknown_runs': len(executed) - known})
    return {'rows': result, 'coverage': coverage, 'source': tt_runs.source_status(conn)}


def render(payload, render_table):
    """Compose the existing table formatter with evidence-labelled diagnostics."""
    table = render_table(payload['rows'])
    footer = ('invocation coverage (executing session/model/task inferred) '
              + json.dumps(payload['coverage'], sort_keys=True)
              + '\nsource (observed) ' + json.dumps(payload['source'], sort_keys=True))
    return f'{table}\n{footer}' if table else footer
