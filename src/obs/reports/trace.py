"""`obs report trace`: one task's report occurrences walked back to their reporting sessions,
filing-call candidates, request positions, owners, stage visits and exposure, each edge
labelled observed, claimed, inferred, ambiguous or unavailable (docs/reports.md)."""

import json
import re
import time

from obs.outcomes.derive import canonical_sessions
from obs.reports import _trace_owners as owners
from obs.reports import _trace_sources as sources
from obs.reports._trace_edges import edge
from obs.views import apply

# The canonical id `report profile` accepts (postmortem.metadata, a later layer).
TASK_ID = re.compile(r'[a-z][a-z0-9]{1,7}-[0-9a-f]{6}\Z')
MIN_EVIDENCE = 7


def _task(conn, task_id):
    if not isinstance(task_id, str) or not TASK_ID.match(task_id):
        raise ValueError('trace requires a canonical indexed task id')
    row = conn.execute("SELECT indexed_at_ms, missing_since_ms, divergent, evidence_version "
                       "FROM task_records WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f'unknown indexed task {task_id}')
    if row[3] < MIN_EVIDENCE:
        raise ValueError(f'task {task_id} has evidence version {row[3]}; run `obs index` to refresh it')
    return row


def _divergent(text):
    """How many other checkouts hold notes the indexed copy lacks. The stored list names
    those checkouts by host path, which the trace never prints."""
    return None if text is None else {'checkouts': len(json.loads(text))}


def _index_run(conn, diagnostics):
    row = conn.execute("SELECT started_ms, finished_ms, complete FROM index_runs "
                       "ORDER BY started_ms DESC LIMIT 1").fetchone()
    if row is None:
        diagnostics.append({'reason': 'no_index_run'})
        return None
    if row[1] is None:
        diagnostics.append({'reason': 'index_run_unfinished'})
    return {'started_ms': row[0], 'finished_ms': row[1], 'complete': row[2]}


def report(conn, task_id, *, declarations):
    """The trace payload for one task, read inside the caller's read snapshot. Raises
    ValueError for a non-canonical or unknown id, for evidence older than the occurrence
    projection, and for ownership rows that break the turn_owners contract."""
    _task(conn, task_id)
    apply.apply_views(conn, task_id=task_id, now_ms=time.time_ns() // 1_000_000, declarations=declarations)
    with apply.frozen_turn_owners(conn, declarations=declarations):
        return _assemble(conn, task_id)


def _own(conn, item, parents, keyed):
    """Add the filing response's ownership, owners and common ancestor to one candidate."""
    known = item['response_id'] is not None and conn.execute(
        "SELECT 1 FROM turns_unique WHERE harness = ? AND response_id = ?",
        (item['harness'], item['response_id'])).fetchone() is not None
    rows = owners.rows_for(conn, item['harness'], item['response_id']) if known else []
    item['ownership'], rows = owners.ownership(rows, known)
    item['owners'] = [owners.owner(conn, row) for row in rows]
    for row, found in zip(rows, item['owners']):
        if found['visit'] is not None:
            keyed[found['visit']] = (row['task_id'], row['stage'], row['stage_open_ms'],
                                     row['stage_open_note'], row['stage_implicit'])
    item['common_ancestor'] = (owners.common_ancestor(parents, [r['task_id'] for r in rows])
                               if item['ownership'].get('value') == 'shared' else None)


def _assemble(conn, task_id):
    indexed_at, missing_since, divergent, _ = _task(conn, task_id)
    parents = dict(conn.execute("SELECT task_id, parent FROM task_records"))
    keyed = {}
    diagnostics = []
    index_run = _index_run(conn, diagnostics)
    canon = canonical_sessions(conn)
    spans = sources.files_per_group(conn, canon)
    occurrences, groups = [], set()
    for note_index, at_ms, state, session_key, detail in conn.execute(
            "SELECT note_index, at_ms, state, session_key, detail FROM task_events "
            "WHERE task_id = ? AND kind = 'occurrence' ORDER BY at_ms, note_index", (task_id,)):
        ref = {'task_id': task_id, 'note_index': note_index}
        if session_key is None:
            reporting = edge('unavailable', {'source': 'note stamp'}, refs=[ref], reason='unstamped')
            group = edge('unavailable', {'rule': 'canonical_sessions'}, reason='unstamped')
        else:
            reporting = edge('observed', {'source': 'note stamp'}, refs=[ref], value=session_key)
            group = sources.group_edge(session_key, canon)
        claimed = sources.claims(json.loads(detail) if detail else {}, canon)
        for name in ('origin_session', 'root_session'):
            lookup = claimed[name] and claimed[name]['basis']['lookup']
            if lookup and lookup['status'] == 'observed':
                groups.add(lookup['group'])
        if group['status'] == 'inferred':
            groups.add(group['value'])
        found = sources.candidates(conn, at_ms, group.get('value'), canon, spans)
        for item in found['items']:
            groups.add(canon.get(item['session_key'], item['session_key']))
            _own(conn, item, parents, keyed)
        occurrences.append({'note': ref, 'at_ms': at_ms, 'state': state, 'reporting': reporting,
                            'group': group, 'claims': claimed, 'candidates': found})
    created = next((o['note'] for o in occurrences if o['state'] == 'created'), None)
    creation = (edge('observed', {'source': 'task_events occurrence'}, value=created) if created
                else edge('unavailable', {'source': 'task_events occurrence'}, reason='no_creation_occurrence'))
    return {'schema': 1, 'view': 'trace', 'task_id': task_id, 'indexed_at_ms': indexed_at,
            'missing_since_ms': missing_since, 'divergent': _divergent(divergent),
            'index_run': index_run, 'creation': creation, 'occurrences': occurrences,
            'sessions': sources.sessions(conn, groups, canon), 'visits': owners.visits(conn, keyed), 'diagnostics': diagnostics}


def _when(ms):
    from datetime import datetime, timezone
    return '-' if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _edge(found, show=lambda value: json.dumps(value, sort_keys=True)):
    if found is None:
        return '-'
    if 'reason' in found:
        return f"{found['status']} ({found['reason']})"
    return f"{found['status']} {show(found['value'])}"


def _note(ref):
    return f"note {ref['note_index']}"


def _claim(found):
    if found is None:
        return '-'
    lookup = found['basis']['lookup']
    where = lookup.get('group') or lookup.get('reason')
    return f"{found['status']} {found['value']['claimed']} (lookup {lookup['status']} {where})"


def render(payload):
    """One block per occurrence with the same statuses, candidate limits and gaps as the JSON;
    shared owners stay one line each."""
    run = payload['index_run']
    lines = [f"trace {payload['task_id']} (indexed {_when(payload['indexed_at_ms'])})",
             'index run: none' if run is None else
             f"index run: started {_when(run['started_ms'])}, finished {_when(run['finished_ms'])}, complete {run['complete']}",
             f"creation: {_edge(payload['creation'], _note)}"]
    if payload['missing_since_ms'] is not None:
        lines.append(f"record missing since {_when(payload['missing_since_ms'])}")
    if payload['divergent'] is not None:
        lines.append(f"record divergent in {payload['divergent']['checkouts']} other checkouts")
    for diagnostic in payload['diagnostics']:
        lines.append(f"diagnostic: {diagnostic['reason']}")
    for occurrence in payload['occurrences']:
        found = occurrence['candidates']
        claims = occurrence['claims']
        lines += ['', f"occurrence note {occurrence['note']['note_index']} at {_when(occurrence['at_ms'])} ({occurrence['state']})",
                  f"  reporting: {_edge(occurrence['reporting'], str)}",
                  f"  group: {_edge(occurrence['group'], str)}",
                  f"  origin: {_edge(claims['origin'], str)}; origin_session: {_claim(claims['origin_session'])}; "
                  f"root_session: {_claim(claims['root_session'])}",
                  f"  candidates: {_edge(found['edge'], lambda v: v['harness'] + ' ' + v['call_id'])}, "
                  f"{found['count']} candidates, {found['omitted']} omitted"]
        for item in found['items']:
            lines.append(f"    call {item['harness']} {item['call_id']} in {item['session_key']} at offset "
                         f"{item['offset_ms']} ms{' (distant)' if item['distant'] else ''}: filing {item['filing']['status']}")
            request = item['request']
            lines.append('      request: ' + (_edge(request) if 'reason' in request else
                         f"{request['status']} response {request['value']['response_id']}, gap {request['value']['gap_ms']} ms"))
            for name, pointer in item['reader'].items():
                lines.append(f"      reader {name}: {_edge(pointer, ' '.join)}")
            ownership = item['ownership']
            shown = (_edge(ownership) if 'reason' in ownership else
                     f"{ownership['status']} {ownership['value']}" +
                     (f" ({len(item['owners'])} sharers)" if ownership['value'] == 'shared' else ''))
            lines.append(f"      ownership: {shown}")
            if item['common_ancestor'] is not None:
                lines.append(f"      common ancestor: {_edge(item['common_ancestor'], str)}")
            for owner in item['owners']:
                anchor = owner['stage_anchor']
                lines.append(f"      owner {owner['task_id']}: {owner['rule']} by {owner['basis']}, stage {owner['stage']}"
                             f"{'' if anchor is None else ', anchor ' + _edge(anchor)}"
                             f"{'' if owner['visit'] is None else ', visit ' + owner['visit']}")
    if payload['sessions']:
        lines += ['', 'sessions']
        for name, found in payload['sessions'].items():
            files = ', '.join(f"{f['file_id']} {f['availability']}{' replayed' if f['replayed'] else ''}" for f in found['files'])
            lines.append(f"  {name}: keys {', '.join(found['keys'])}; files {files}; exposure {_edge(found['exposure'])}")
    if payload['visits']:
        lines += ['', 'visits']
        for name, visit in payload['visits'].items():
            owned, total = visit['owned'], visit['owned_plus_shared']
            lines.append(f"  {name}: {visit['owned_responses']} owned + {visit['shared_responses']} shared responses; "
                         f"billing {owned['billing']} to {total['billing']} tokens; "
                         f"unrecorded usage {visit['usage_unrecorded_responses']}")
    return '\n'.join(lines)
