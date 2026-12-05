"""Exact scratch SQLite comparison and predeclared resource bounds."""
import json
import hashlib
from pathlib import Path
import sqlite3

from obs.evidence import failures

FILES_OPERATIONAL = frozenset(('file_id','indexed_at_ms','extractors','parser_state'))


# Old schemas lack the failure columns, decoder 26's injection text parts, the files' store
# origin and indexing host, and the session labels. Each column is projected out only when a
# build lacks it; one both builds have is compared in full.
LABELS = {'tool_calls': failures.CALL_COLUMNS, 'tool_commands': failures.COMMAND_COLUMNS,
          'injections': ('text_parts',), 'files': ('store_origin', 'index_host'),
          'sessions': ('intent', 'outcome')}

# Tables an older schema lacks: the environment ledger's, and the relocation proofs a
# newer build writes when it relinks a proved archive move. A table one side lacks is
# left out; two builds that both have it compare it in full.
NEW_TABLES = ('env_records', 'env_entries', 'env_reflog', 'env_cursor', 'file_relocations')

# A newer build stamps a higher derivation version into these columns. The column is
# projected out only for an exact bump: one distinct value per side, read from the rows
# themselves, and new > old. Any other difference in it still counts.
VERSIONS = {'task_records': 'evidence_version'}


def _project(pair, columns):
    for table in pair:
        kept = [i for i, column in enumerate(table['columns']) if column not in columns]
        table['columns'] = [table['columns'][i] for i in kept]
        table['rows'] = sorted(([row[i] for i in kept] for row in table['rows']),
                               key=lambda row: json.dumps(row, sort_keys=True))


def _version_bump(pair, column):
    """The (old, new) versions when each side holds exactly one and new is greater."""
    found = []
    for table in pair:
        if column not in table['columns']:
            return None
        i = table['columns'].index(column)
        found.append({row[i] for row in table['rows']})
    if any(len(values) != 1 for values in found):
        return None
    (before,), (after,) = found
    if not (isinstance(before, int) and isinstance(after, int)):
        return None
    return (before, after) if after > before else None


def summarize(old, new):
    """Compare non-operational columns, leaving `NEW_TABLES` out and projecting `LABELS`
    columns out across older schemas, and `VERSIONS` columns out across an exact version bump,
    which is reported."""
    left, right = snapshot(old)[0], snapshot(new)[0]
    for name in NEW_TABLES:
        if (name in left) != (name in right):
            left.pop(name, None)
            right.pop(name, None)
    allowed = []
    for name, labels in LABELS.items():
        if name not in left or name not in right:
            continue
        pair = left[name], right[name]
        absent = [label for label in labels if not all(label in table['columns'] for table in pair)]
        if absent:
            _project(pair, absent)
    for name, column in VERSIONS.items():
        if name not in left or name not in right:
            continue
        pair = left[name], right[name]
        bump = _version_bump(pair, column)
        if bump is None:
            continue
        _project(pair, (column,))
        allowed.append({'table': name, 'column': column, 'old': bump[0], 'new': bump[1]})

    def identity(value):
        if value is None:
            return None
        raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        return {'count': len(value['rows']), 'sha256': hashlib.sha256(raw).hexdigest()}

    tables = {name: {'old': identity(left.get(name)), 'new': identity(right.get(name))}
              for name in sorted(left.keys() | right.keys())}
    different = [name for name, pair in tables.items() if pair['old'] != pair['new']]
    return {'equal': not different, 'different_tables': different, 'tables': tables,
            'allowed_differences': allowed}


def snapshot(path, *, harness=None):
    path=Path(path).resolve(strict=True)
    conn=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        files=dict(conn.execute('select file_id,path from files'))
        selected = {row[0] for row in conn.execute('select file_id from files where harness=?', (harness,))} if harness else None
        result={}
        stamps=conn.execute('select path,indexed_at_ms,extractors from files order by path').fetchall()
        for (table,) in conn.execute("select name from sqlite_master where type='table' order by name"):
            if table=='index_runs':
                continue
            quoted='"'+table.replace('"','""')+'"'
            columns=[row[1] for row in conn.execute('pragma table_info('+quoted+')')]
            physical_columns = list(columns)
            if table == 'files' and 'side_inputs' not in columns:
                columns.append('side_inputs')
            kept=[key for key in columns if table!='files' or key not in FILES_OPERATIONAL]
            rows=[]
            for raw in conn.execute('select * from '+quoted):
                row=dict(zip(physical_columns,raw))
                if table == 'files':
                    row.setdefault('side_inputs', None)
                    if row.get('harness') in ('claude-code', 'codex') and row['side_inputs'] is not None:
                        raise ValueError('Claude and Codex files.side_inputs must be NULL')
                if selected is not None:
                    if 'file_id' in row:
                        if row['file_id'] not in selected: continue
                    elif 'harness' in row:
                        if row['harness'] != harness: continue
                    else:
                        continue
                if 'file_id' in row:
                    # Resolve all file IDs, including files itself, before dropping its ID.
                    row['file_id']=files[row['file_id']]
                rows.append([row[key] for key in kept])
            result[table]={'columns':kept,'rows':sorted(rows,key=lambda row:json.dumps(row,sort_keys=True))}
        return result,stamps
    finally:
        conn.close()


def compare(old,new):
    left,left_stamps=snapshot(old);right,right_stamps=snapshot(new)
    differences=[]
    for table in sorted(left.keys()|right.keys()):
        if left.get(table)!=right.get(table):
            differences.append({'table':table,'old':left.get(table),'new':right.get(table)})
    return {'equal':not differences,'differences':differences,
            'operational':{'excluded_table':'index_runs','files_columns':sorted(FILES_OPERATIONAL),
                           'old_stamps':left_stamps,'new_stamps':right_stamps},
            'certifies_outcomes_or_trial':False}


def historical(old_full,old_replay,new_full,new_replay):
    """Report exact oracle vectors; never turn a failed stage3 replay gate into a pass."""
    old=compare(old_full,old_replay);new=compare(new_full,new_replay)
    vectors=[];allowed=True
    for difference in old['differences']:
        if difference['table']!='field_presence' or difference['old'] is None or difference['new'] is None:
            allowed=False;continue
        before,after=difference['old'],difference['new']
        if before['columns']!=after['columns']:
            allowed=False;continue
        keys=[key for key in before['columns'] if key not in ('seen','present')]
        def keyed(value):
            return {tuple(dict(zip(value['columns'],row))[key] for key in keys):dict(zip(value['columns'],row)) for row in value['rows']}
        a,b=keyed(before),keyed(after)
        for key in a.keys()|b.keys():
            row=a.get(key);other=b.get(key)
            if row==other:continue
            if other is None:allowed=False;continue
            if row is None:row={**other,'seen':0,'present':0}
            ds,dp=other['seen']-row['seen'],other['present']-row['present']
            if row.get('harness') != 'claude-code' or row['record_kind']!='applied:usage' or ds<=0 or dp<0 or dp>ds:
                allowed=False
            vectors.append({'key':dict(zip(keys,key)),'seen_delta':ds,'present_delta':dp})
    # Identical full and replay pairwise comparisons are required independently too.
    same_vector=old['differences']==new['differences']
    return {'allowed':allowed and same_vector,'old_full_vs_replay':old,'new_full_vs_replay':new,
            'old_oracle_vectors':vectors,'stage3_prerequisite':'FAILED' if not old['equal'] or not new['equal'] else 'equal_on_these_inputs',
            'owner':'obs-349e95','variance_rule':'exact old-oracle usage presence vector per identical schedule'}


def explain_flushes(full_trace,replay_trace):
    """Remove each identical final full flush; remaining repeated flushes explain the delta."""
    extras=[]
    for path in sorted(full_trace.keys()|replay_trace.keys()):
        full=full_trace.get(path,[]);replay=list(replay_trace.get(path,[]))
        for event in full:
            if event not in replay:raise ValueError('full response flush absent from replay trace')
            replay.remove(event)
        full_ids={(event['session_id'],event['response_id']) for event in full}
        for event in replay:
            if (event['session_id'],event['response_id']) not in full_ids:
                raise ValueError('extra flush is not a repeated response')
            extras.append(event)
    vectors={}
    for event in extras:
        for field,present in event['inputs'].items():
            key=(event['path'],'claude-code',event['session_id'],event['day'],'applied:usage','input:'+field)
            a,b=vectors.get(key,(0,0));vectors[key]=(a+1,b+int(present))
    return {'extra_flushes':extras,'vectors':[{'key':dict(zip(('file_id','harness','session_id','day','record_kind','field'),key)),
            'seen_delta':value[0],'present_delta':value[1]} for key,value in sorted(vectors.items())]}


def matches_explanation(diagnostic,explanation):
    key=lambda row:json.dumps(row['key'],sort_keys=True)
    expected={key(row):(row['seen_delta'],row['present_delta']) for row in explanation['vectors']}
    actual={key(row):(row['seen_delta'],row['present_delta']) for row in diagnostic['old_oracle_vectors']}
    return diagnostic['allowed'] and expected==actual


def harness_replay(harness, old_full, old_replay, new_full, new_replay):
    """Codex and agy have no historical replay exception, even when both routes share a delta."""
    if harness not in ('codex', 'agy'):
        raise ValueError('only Codex and agy replays require exact full equality')
    return {side + '_equal': snapshot(full, harness=harness)[0] == snapshot(replay, harness=harness)[0]
            for side, full, replay in (('old', old_full, old_replay), ('new', new_full, new_replay))}
