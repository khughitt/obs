"""Compact health facts from prepared, deduplicated owners; no raw window widening."""

from pathlib import Path

from obs.dashboard.health_view import COMPACTION_COLUMNS
from obs.index import db

SQL = Path(__file__).parent / 'sql'


def _query(conn, name, params=()):
    cursor = conn.execute((SQL / (name + '.sql')).read_text(), params)
    return {'columns': [c[0] for c in cursor.description], 'rows': [list(r) for r in cursor]}


def health_sessions(conn, start_ms, end_ms, errors_recorded, *, settled_only=False):
    table = _query(conn, 'health_sessions', (db.COMPACTION_SCHEMA,))
    sessions = {r['session']: r for row in table['rows']
                for r in [dict(zip(table['columns'], row))]}
    roots = {}
    for key in sessions:
        path, seen, current = [], set(), key
        while current in sessions and current not in roots:
            # Unknown-role ancestry cannot establish a top-level cohort.
            if sessions[current]['subagent'] is None:
                roots[current] = None
                break
            if current in seen:
                raise ValueError('cycle in health session parents')
            seen.add(current)
            path.append(current)
            parent = sessions[current]['parent']
            if parent is None:
                roots[current] = current
                break
            current = parent
        root = roots.get(current)
        for member in path:
            roots[member] = root
    trees = {}
    for key, root in roots.items():
        if root is not None:
            trees.setdefault(root, []).append(sessions[key])
    columns = ['session', 'harness', 'model', 'start_ms', 'turns', 'tokens', 'active_seconds',
               'calls', 'errors', 'interrupted', 'compacted', *COMPACTION_COLUMNS]
    rows, unsettled_starts = [], []
    for key, tree in sorted(trees.items()):
        root = sessions[key]
        if root['subagent'] != 0 or root['interactive'] != 1 or root['start_ms'] is None \
                or not start_ms <= root['start_ms'] <= end_ms:
            continue
        if settled_only and any(s['end_ms'] is None or s['end_ms'] > end_ms for s in tree):
            unsettled_starts.append(root['start_ms'])
            continue
        total = {name: sum(s[name] for s in tree) for name in ('turns','tokens','calls','errors')}
        rows.append([key, root['harness'], root['model_first'], root['start_ms'],
                     total['turns'], total['tokens'], root['active_seconds'], total['calls'],
                     total['errors'] if root['harness'] in errors_recorded else None,
                     int(root['interruptions'] > 0), int(any(s['compactions'] > 0 for s in tree)),
                     *(int(any(s[name] for s in tree)) for name in COMPACTION_COLUMNS)])
    result = {'columns': columns, 'rows': rows}
    if settled_only:
        result['unsettled_starts'] = sorted(unsettled_starts)
    return result


def health_hooks(conn, start_ms, end_ms):
    return _query(conn, 'health_hooks', (start_ms, end_ms))


def health_daily(conn, first_day, errors_recorded):
    table = _query(conn, 'health_daily', (first_day,))
    for row in table['rows']:
        if row[1] not in errors_recorded:
            row[4] = None
    return table
