"""Recorded activity attributed by task windows, independently of response ownership."""
from bisect import bisect_right
from collections import defaultdict
import json

from obs.intervals import union
from obs.evidence import call_targets
from obs.index import db
from obs.work import join
from obs.work import names
from obs.work import off_task

HOUR_MS = 3600000


def rows(conn, sql, params=()):
    cursor = conn.execute(sql, params)
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def descendants(tasks, task_id):
    if task_id not in tasks:
        raise ValueError(f'unknown indexed task {task_id}')
    children = defaultdict(list)
    for key, task in tasks.items():
        children[task['parent']].append(key)
    found, pending = set(), [task_id]
    while pending:
        key = pending.pop()
        if key not in found:
            found.add(key)
            pending.extend(children[key])
    return found


def lineage(nodes, key, field):
    path, positions = [], {}
    while key is not None:
        if key in positions:
            return path, ('cycle', path[positions[key]:])
        if key not in nodes:
            return path, ('missing', [key])
        positions[key] = len(path)
        path.append(key)
        key = nodes[key][field]
    return path, None


def load(conn, *, session_keys=None):
    """Read activity under the caller's snapshot and report views, including task_windows.

    With `session_keys`, return run intervals and calls only for those sessions. Coverage,
    native lineage, and task windows still use the whole index.
    """
    run = rows(conn, 'SELECT started_ms, finished_ms, complete FROM index_runs '
                     'ORDER BY started_ms DESC LIMIT 1')
    if (not run or run[0]['complete'] != 1 or run[0]['finished_ms'] is None
            or run[0]['finished_ms'] < run[0]['started_ms']):
        raise ValueError('latest index run must be complete and finished')
    files = {r['file_id']: r for r in rows(
        conn, "SELECT file_id, harness, indexed_schema, extractors, missing_since_ms, span_stable, "
        "span_sha256, partial_tail, byte_offset, size, CASE WHEN harness = 'codex' "
        "THEN json_quote(json_extract(parser_state, '$.identity')) END AS identity FROM files")}
    tasks = {r['task_id']: r for r in rows(conn, 'SELECT * FROM task_records')}
    windows = rows(conn, 'SELECT * FROM task_windows')
    intervals = defaultdict(list)
    for row in rows(conn, 'SELECT * FROM activity_intervals ORDER BY file_id, session_id, start_offset'):
        intervals[(row['file_id'], row['session_id'])].append(row)
    copies, source_pairs = defaultdict(list), set()
    diagnostics, reasons, adjacency = [], defaultdict(set), defaultdict(set)
    for row in rows(conn, 'SELECT * FROM sessions ORDER BY file_id, session_id'):
        if row['superseded_by'] is not None:
            continue
        key = f"{row['harness']}:{row['session_id']}"
        row['session_key'] = key
        row['parent_key'] = (f"{row['harness']}:{row['parent_session']}"
                             if row['parent_session'] is not None else None)
        copies[key].append(row)
        source_pairs.add((row['file_id'], key))
        if row['parent_key'] is not None:
            adjacency[key].add(row['parent_key'])
            adjacency[row['parent_key']].add(key)
    sessions, kept, chosen = {}, [], {}
    for key, group in copies.items():
        sessions[key] = group[0]
        signatures, primary = [], []
        for session in group:
            f = files[session['file_id']]
            source = intervals[(session['file_id'], session['session_id'])]
            failures = []
            if f['indexed_schema'] < db.ACTIVITY_SCHEMA:
                failures.append('activity_schema_stale')
            if f['extractors'] != db.extractor_stamp(f['harness']):
                failures.append('activity_extractor_stale')
            if call_targets.VERSION not in f['extractors'].split(','):
                failures.append('call_targets_unavailable')
            if f['missing_since_ms'] is not None:
                failures.append('source_missing')
            if not f['span_stable'] or not f['span_sha256']:
                failures.append('span_unproven')
            if f['partial_tail'] or f['byte_offset'] != f['size']:
                failures.append('source_partial')
            if any(r['end_ms'] <= r['start_ms'] or r['end_offset'] <= r['start_offset']
                   or r['harness'] != session['harness'] for r in source):
                failures.append('invalid_interval')
            total = sum(r['end_ms'] - r['start_ms'] for r in source)
            if abs(total - session['active_seconds'] * 1000) > .001:
                failures.append('activity_parity_mismatch')
            # Declared metadata remains separate from opaque decoder resume state.
            identity = json.loads(f['identity']) if f['identity'] is not None else None
            if session['harness'] == 'codex':
                if (not isinstance(identity, dict)
                        or not isinstance(identity.get('thread_id'), str)
                        or not isinstance(identity.get('ancestors'), list)
                        or not all(isinstance(s, str) for s in identity['ancestors'])
                        or not isinstance(identity.get('conflicts'), list)
                        or identity['conflicts']
                        or session['session_id'] not in [identity['thread_id'], *identity['ancestors']]):
                    failures.append('native_identity_unknown')
            if failures:
                reasons[key].update(failures)
                diagnostics.append({'kind': 'activity_source_unavailable', 'session_key': key,
                                    'file_id': f['file_id'], 'reasons': failures})
            if session['harness'] != 'codex' or (isinstance(identity, dict)
                    and identity.get('thread_id') == session['session_id']):
                primary.append(session)
            signatures.append([(r['start_ms'], r['end_ms']) for r in source])
        if len({r['parent_key'] for r in group}) > 1:
            reasons[key].add('conflicting_parents')
            diagnostics.append({'kind': 'conflicting_session_parents', 'session_key': key})
        if any(signature != signatures[0] for signature in signatures[1:]):
            reasons[key].add('conflicting_interval_copies')
            diagnostics.append({'kind': 'conflicting_interval_copies', 'session_key': key})
        if not primary:
            reasons[key].add('native_primary_source_missing')
            diagnostics.append({'kind': 'native_primary_source_missing', 'session_key': key})
        if not reasons[key]:
            sessions[key] = primary[0]
            if session_keys is None or key in session_keys:
                chosen[key] = (primary[0]['file_id'], primary[0]['session_id'])
                kept.extend(intervals[chosen[key]])
    # Shared native ids across files are copies; shared evidence across *different* ids
    # leaves their whole native component suspect, without guessing a fork resolution.
    for table, column, kind in [('turns','response_id','copied_response_id'),
                                ('tool_calls','call_id','copied_call_id')]:
        evidence = defaultdict(set)
        # An id occurring once cannot couple two sessions. Group by the indexed
        # native id in SQLite, and only bring possible copies into Python.
        for row in rows(conn, f'SELECT file_id, harness, session_id, {column} FROM {table} '
                        f'WHERE (harness, {column}) IN (SELECT harness, {column} FROM {table} '
                        f'GROUP BY harness, {column} HAVING COUNT(*) > 1)'):
            key = f"{row['harness']}:{row['session_id']}"
            if (row['file_id'], key) in source_pairs:
                evidence[(row['harness'], row[column])].add(key)
        for (harness, evidence_id), keys in evidence.items():
            if len(keys) > 1:
                diagnostics.append({'kind': kind, 'harness': harness,
                                    'source_id': evidence_id, 'session_keys': sorted(keys)})
                for key in keys:
                    reasons[key].add(kind)
                    adjacency[key].update(keys - {key})
    seen_problems = set()
    for key in sessions:
        path, problem = lineage(sessions, key, 'parent_key')
        if problem:
            kind = 'session_parent_' + problem[0]
            identity = (kind, tuple(sorted(problem[1])))
            reasons[key].add(kind)
            if identity not in seen_problems:
                seen_problems.add(identity)
                diagnostics.append({'kind': kind, 'session_keys': sorted(problem[1])})
    bad, pending = {k for k, v in reasons.items() if v}, [k for k,v in reasons.items() if v]
    while pending:
        for neighbor in adjacency[pending.pop()]:
            if neighbor not in bad:
                bad.add(neighbor)
                pending.append(neighbor)
    blocked = set()
    task_paths = {}
    direct_bad = set()
    for key, row in tasks.items():
        path, problem = lineage(tasks, key, 'parent')
        task_paths[key] = path
        if (row['evidence_version'] < join.EVIDENCE_VERSION or row['missing_since_ms'] is not None
                or row['divergent'] is not None):
            direct_bad.add(key)
            diagnostics.append({'kind': 'task_evidence_unavailable', 'task_id': key})
        if problem:
            blocked.add(key)
            identity = ('task_parent_'+problem[0], tuple(sorted(problem[1])))
            if identity not in seen_problems:
                seen_problems.add(identity)
                diagnostics.append({'kind': identity[0], 'task_ids': sorted(problem[1])})
    for key, path in task_paths.items():
        if direct_bad.intersection(path):
            blocked.add(key)
    for w in windows:
        if w['session_key'] not in sessions:
            blocked.add(w['task_id'])
            diagnostics.append({'kind': 'window_session_missing', 'task_id': w['task_id'],
                                'session_key': w['session_key'], 'open_note': w['open_note']})
        elif w['session_key'] in bad:
            blocked.add(w['task_id'])
    for key in list(blocked):
        blocked.update(task_paths.get(key, []))
    unavailable = [{'session_key': key, 'reasons': sorted(reasons[key] or {'native_component_unknown'})}
                   for key in sorted(sessions) if key in bad]
    # Only the chosen primary file's call rows are read; a copy file's never are.
    calls = {key: [] for key in chosen if key not in bad}
    wanted = {pair: key for key, pair in chosen.items() if key in calls}
    order = ' ORDER BY file_id, session_id, record_offset, seq'
    if session_keys is None:
        call_rows = rows(conn, 'SELECT * FROM call_candidates' + order)
    else:
        sources = [(file_id, sessions[key]['harness'], sid) for (file_id, sid), key in wanted.items()]
        call_rows = rows(conn, 'SELECT c.* FROM json_each(?) source CROSS JOIN call_candidates c '
                         'WHERE c.file_id = json_extract(source.value, \'$[0]\') '
                         'AND c.harness = json_extract(source.value, \'$[1]\') '
                         'AND c.session_id = json_extract(source.value, \'$[2]\')' + order,
                         (json.dumps(sources),))
    for row in call_rows:
        key = wanted.get((row['file_id'], row['session_id']))
        if key is not None:
            calls[key].append({**row, **{field: json.loads(row[field]) for field in ('tasks', 'paths', 'prefixes')}})
    coverage = {'available_sessions': sum(k not in bad for k in sessions),
                'unavailable_sessions': unavailable, 'blocked_task_ids': sorted(blocked),
                'complete': not unavailable and not blocked}
    return {'index_run': {k: run[0][k] for k in ('started_ms','finished_ms')},
            'as_of_ms': run[0]['finished_ms'], 'tasks': tasks, 'sessions': sessions,
            'windows': windows, 'intervals': [r for r in kept
                if f"{r['harness']}:{r['session_id']}" not in bad],
            'calls': calls, 'runs': {key: intervals[chosen[key]] for key in calls},
            'coverage': coverage, 'diagnostics': diagnostics}


def resolve_calls(snapshot, conn, env, *, frozen=None, fingerprint=None):
    """Resolve every call candidate the snapshot holds at report time, through the names
    cache without storing: a later registration reaches old rows
    without a reparse. `frozen` supplies the answers instead of the resolver, with
    `fingerprint`, the registry fingerprint they were answered under."""
    if (frozen is None) != (fingerprint is None):
        raise ValueError('frozen answers and their registry fingerprint go together')
    if 'HOME' not in env:
        raise ValueError('call targets need HOME to expand home-anchored candidates')
    home = env['HOME']
    if frozen is None:
        wanted = off_task.inputs([call for calls in snapshot['calls'].values() for call in calls], home)
        try:
            frozen = off_task.resolve(conn, wanted, env, names.Stats())
        except names.NamesError as exc:
            raise ValueError(f'call targets unresolvable: {exc}') from exc
        fingerprint = names.fingerprint(env)
    snapshot['resolutions'] = frozen
    snapshot['home'] = home
    snapshot['registry_fingerprint'] = fingerprint


def scope(snapshot, task_id):
    """Classification scope: the task, its descendants and its ancestors in its own project."""
    ids = descendants(snapshot['tasks'], task_id) | set(lineage(snapshot['tasks'], task_id, 'parent')[0])
    return frozenset(ids), snapshot['tasks'][task_id]['project']


def _split(fragment, parts):
    pieces, cursor = [], fragment['start_ms']
    for a, b in parts:
        a, b = max(a, fragment['start_ms']), min(b, fragment['end_ms'])
        if a >= b:
            continue
        if cursor < a:
            pieces.append({**fragment, 'start_ms': cursor, 'end_ms': a})
        pieces.append({**fragment, 'start_ms': a, 'end_ms': b, 'off_task': True})
        cursor = b
    if cursor < fragment['end_ms']:
        pieces.append({**fragment, 'start_ms': cursor, 'end_ms': fragment['end_ms']})
    return pieces


def scope_fragments(snapshot, fragments, task_id):
    """Fragments relative to `task_id`: each split only at the excluded parts of its own
    source run, the pieces inside marked off_task; plus each session's stretch evidence
    (off_task.excluded's result). A session's stretches never reach another session."""
    if 'resolutions' not in snapshot:
        raise ValueError('call targets unresolved: call obs.work.activity.resolve_calls first')
    scope_ids, project = scope(snapshot, task_id)
    stretches, result = {}, []
    for fragment in fragments:
        key = f"{fragment['harness']}:{fragment['session_id']}"
        if key not in stretches:
            stretches[key] = off_task.excluded(snapshot['calls'][key], snapshot['runs'][key], scope_ids,
                                               project, snapshot['resolutions'], snapshot['home'])
        if len(fragment['source_refs']) != 1:
            raise ValueError('a fragment must come from exactly one activity run')
        ref = fragment['source_refs'][0]
        parts = stretches[key]['by_run'].get((ref['file_id'], ref['start_offset']))
        result.extend(_split(fragment, parts) if parts else [fragment])
    return result, stretches


def _choice(active, task_paths):
    if not active:
        return [], None, []
    best = min((distance, w['basis'] != 'window') for distance,w in active)
    chosen = [w for distance,w in active if (distance,w['basis'] != 'window') == best]
    ids = {w['task_id'] for w in chosen}
    if all(a in task_paths[b] or b in task_paths[a] for a in ids for b in ids):
        chosen = [min(chosen, key=lambda w: (-w['open_ms'],w['task_id'],w['open_note']))]
        ids = {chosen[0]['task_id']}
    refs = sorted({(w['task_id'],w['session_key'],w['open_ms'],w['open_note'],w['basis'])
                   for w in chosen})
    return sorted(ids), chosen[0]['basis'], refs


def attribute(snapshot, as_of_ms=None):
    bound = snapshot['as_of_ms'] if as_of_ms is None else min(as_of_ms,snapshot['as_of_ms'])
    by_session, by_window = defaultdict(list), defaultdict(list)
    for row in snapshot['intervals']:
        if row['start_ms'] < min(row['end_ms'],bound):
            by_session[f"{row['harness']}:{row['session_id']}"].append(row)
    windows = []
    for w in snapshot['windows']:
        end = min(bound,w['close_ms']) if w['close_ms'] is not None else bound
        if w['open_ms'] < end:
            windows.append({**w,'evaluation_bound_ms': end})
            by_window[w['session_key']].append(w)
    paths = {key:set(lineage(snapshot['tasks'],key,'parent')[0]) for key in snapshot['tasks']}
    fragments = []
    for key, runs in by_session.items():
        lo = min(r['start_ms'] for r in runs)
        hi = min(bound,max(r['end_ms'] for r in runs))
        ancestors, _ = lineage(snapshot['sessions'],key,'parent_key')
        events, applicable = defaultdict(list), []
        for distance, ancestor in enumerate(ancestors):
            for w in by_window[ancestor]:
                a,b = max(lo,w['open_ms']), min(hi,w['close_ms'] if w['close_ms'] is not None else bound)
                if a < b:
                    n = len(applicable)
                    applicable.append((distance,w))
                    events[a].append((True,n))
                    events[b].append((False,n))
        points = sorted({lo,hi,*events})
        active, segments = set(), []
        for a,b in zip(points,points[1:]):
            for opening,n in events[a]:
                if opening:
                    active.add(n)
                else:
                    active.remove(n)
            ids,basis,refs = _choice([applicable[n] for n in active],paths)
            segments.append({'start_ms': a,'end_ms': b,'candidate_ids': ids,
                             'basis': basis,'window_refs': refs})
        starts = [s['start_ms'] for s in segments]
        for run in runs:
            pos = max(0,bisect_right(starts,run['start_ms'])-1)
            end = min(bound,run['end_ms'])
            while pos < len(segments) and segments[pos]['start_ms'] < end:
                segment = segments[pos]
                a,b = max(run['start_ms'],segment['start_ms']), min(end,segment['end_ms'])
                if a < b:
                    fragments.append({**run,**segment,'start_ms': a,'end_ms': b,
                                      'source_refs': [{'file_id':run['file_id'],
                                          'start_offset':run['start_offset'],'end_offset':run['end_offset']}]})
                pos += 1
    return {'as_of_ms': bound,'fragments': fragments,'windows': windows,
            'coverage': snapshot['coverage'],'diagnostics': snapshot['diagnostics']}


def eligible_fragments(fragments, task_ids, *, cutoff_ms=None, coverages=None):
    masks = defaultdict(list)
    for c in coverages or []:
        ids = frozenset(c['covered_task_ids'])
        for task_id in ids:
            masks[task_id].append((ids,c['activation_cutoff_ms'],c['as_of_ms']))
    for f in fragments:
        ids = frozenset(f['candidate_ids'])
        if not ids or not ids <= task_ids or f['basis'] != 'window' or f.get('off_task'):
            continue
        a = f['start_ms'] if cutoff_ms is None else max(f['start_ms'],cutoff_ms)
        parts = [(a,f['end_ms'])] if a < f['end_ms'] else []
        for covered,start,end in masks[f['candidate_ids'][0]]:
            if ids <= covered:
                remaining = []
                for a,b in parts:
                    if end <= a or start >= b:
                        remaining.append((a,b))
                    else:
                        if a < start: remaining.append((a,start))
                        if end < b: remaining.append((end,b))
                parts = remaining
        for a,b in parts:
            yield {**f, 'start_ms':a, 'end_ms':b}


def eligible_intervals(fragments, task_ids, *, cutoff_ms=None, coverages=None):
    return union((f['start_ms'],f['end_ms']) for f in eligible_fragments(
        fragments, task_ids, cutoff_ms=cutoff_ms, coverages=coverages))


def _hours(intervals):
    return sum(b-a for a,b in union(intervals)) / HOUR_MS


def measure(fragments, task_ids, *, cutoff_ms=None, coverages=None):
    included = [f for f in fragments if f['candidate_ids'] and set(f['candidate_ids']) <= task_ids]
    by_session = defaultdict(list)
    for f in included:
        by_session[f"{f['harness']}:{f['session_id']}"].append(f)
    total = _hours([(f['start_ms'],f['end_ms']) for f in included])
    ordinary_intervals = eligible_intervals(included,task_ids)
    ordinary = _hours(ordinary_intervals)
    # Ordinary-window time a stretch removed from the clock: unresolved, not proven unrelated.
    off_intervals = union((f['start_ms'],f['end_ms']) for f in included
                          if f['basis'] == 'window' and f.get('off_task'))
    per_session = [{'session_key':key,
                    'activity_estimate_hours':_hours([(f['start_ms'],f['end_ms']) for f in fs]),
                    'eligible_activity_hours':_hours(eligible_intervals(fs,task_ids,
                                              cutoff_ms=cutoff_ms,coverages=coverages))}
                   for key,fs in sorted(by_session.items())]
    return {'activity_estimate_hours':total,
            'agent_hours':sum(r['activity_estimate_hours'] for r in per_session),
            'ordinary_activity_hours':ordinary,'off_task_hours':_hours(off_intervals),
            'continuation_only_hours':max(0,total-_hours([*ordinary_intervals,*off_intervals])),
            'eligible_activity_hours':_hours(eligible_intervals(included,task_ids,
                                              cutoff_ms=cutoff_ms,coverages=coverages)),
            'per_session':per_session,
            'shared_outside_scope_hours':_hours([(f['start_ms'],f['end_ms']) for f in fragments
                if set(f['candidate_ids']) & task_ids and not set(f['candidate_ids']) <= task_ids]),
            'global_unassigned_hours':_hours([(f['start_ms'],f['end_ms']) for f in fragments
                                             if not f['candidate_ids']])}
