"""Load normalized session-tree facts before project filtering and adjustment."""
import collections
import datetime as dt
from pathlib import Path

from obs.harness import usage
from obs.views import apply, context, holders

SQL = Path(__file__).parent / 'sql' / 'usage_cohort.sql'
COLUMNS = ('context_tokens','cached_tokens','cache_write_tokens','uncached_tokens','output_tokens')
SIZES = ('xs','s','m','l','xl')
COMPLEXITIES = ('low','mid','high')
EVENT_SOURCES = ('turns','tool_calls','skill_calls')
# One member's events in a source. The harness term stays off the index (unary plus): offered
# it, SQLite reaches skill_calls through an index that binds the harness alone, and every member
# then walks all of its harness's calls.
MEMBER_EVENTS = ('FROM {source} t JOIN {members} m ON t.file_id=m.file_id AND +t.harness=m.harness '
                 'AND t.session_id=m.session_id')


def rows(conn, sql, params=()):
    cursor=conn.execute(sql,params)
    names=[c[0] for c in cursor.description]
    return (dict(zip(names,row)) for row in cursor)


def day(at):
    return dt.datetime.fromtimestamp(at/1000,dt.timezone.utc).date().isoformat()


def load(conn, start_ms, now_ms, *, declarations, shared_owners=False):
    """The trend cohort's facts. With `shared_owners` the owner tables are read from the caller's
    resolution when it holds the cohort's window (`holders.prepare`)."""
    physical=list(rows(conn,SQL.read_text()))
    sessions={(r['harness'],r['session_id']):r for r in physical if r['holder_rank']==1}
    unknown={key for key,s in sessions.items() if s['subagent'] == 1 and s['start_ms'] is None}
    observed={}
    if unknown:
        conn.execute('DROP TABLE IF EXISTS temp.usage_unknown')
        conn.execute('CREATE TEMP TABLE usage_unknown(file_id,harness,session_id, '
                     'PRIMARY KEY(file_id,harness,session_id))')
        conn.executemany('INSERT INTO usage_unknown VALUES (?,?,?)',
            [(s['file_id'],s['harness'],s['session_id']) for s in physical
             if (s['harness'],s['session_id']) in unknown])
        for source in EVENT_SOURCES:
            for h,sid,at in conn.execute('SELECT t.harness,t.session_id,MIN(t.at_ms) '
                    +MEMBER_EVENTS.format(source=source,members='usage_unknown')
                    +' WHERE t.at_ms<=? GROUP BY t.harness,t.session_id',(now_ms,)):
                observed[(h,sid)]=min(at,observed.get((h,sid),at))

    def visible(key):
        s=sessions[key]
        # Unknown roles qualify as neither roots nor children.
        return s['subagent'] == 0 or (s['subagent'] == 1 and
            (s['start_ms']<=now_ms if s['start_ms'] is not None else key in observed))
    events=collections.defaultdict(list)
    for key,task in conn.execute(
            "SELECT session_key,task_id FROM task_events WHERE kind IN ('start','resume') AND at_ms<=? "
            "GROUP BY session_key,task_id ORDER BY MIN(at_ms),task_id",(now_ms,)):
        events[key].append(task)
    tasks={r['task_id']:r for r in rows(conn,'SELECT task_id,size,complexity,missing_since_ms FROM task_records')}
    roots={key:r for key,r in sessions.items() if r['subagent'] == 0 and r['start_ms'] is not None
           and start_ms<=r['start_ms']<=now_ms and events[f'{key[0]}:{key[1]}']}
    diagnostics=[]
    members={key:[] for key in roots}
    for key,s in sessions.items():
        if not visible(key):continue
        current=key;seen=set();reason=None
        while current in sessions and sessions[current]['subagent'] == 1:
            if not visible(current):
                reason='outside_clock';break
            if current in seen:
                reason='cycle_child';break
            seen.add(current)
            current=(current[0],sessions[current]['parent_session'])
        if current not in sessions:reason='orphan_child'
        if reason=='outside_clock':continue
        if reason:
            if s['start_ms'] is not None and start_ms<=s['start_ms']<=now_ms:
                diagnostics.append({'reason':reason,'session':f'{key[0]}:{key[1]}',
                    'at_ms':s['start_ms'],'harness':key[0],
                    'scope':'unresolved child; root project unknown'})
        elif current in roots:members[current].append(key)
    if not roots:return {'sessions':[],'diagnostics':diagnostics,'calibration':context.calibration_index([])}
    conn.execute('DROP TABLE IF EXISTS temp.usage_members')
    conn.execute('CREATE TEMP TABLE usage_members(file_id,harness,session_id,root, '
                 'PRIMARY KEY(file_id,harness,session_id))')
    root_for={key:root for root,keys in members.items() for key in keys}
    member_holders=[s for s in physical if (s['harness'],s['session_id']) in root_for]
    conn.executemany('INSERT INTO usage_members VALUES (?,?,?,?)',
        [(s['file_id'],s['harness'],s['session_id'],
          ':'.join(root_for[(s['harness'],s['session_id'])])) for s in member_holders])
    # The window limits needed identities, never the competing holders of those identities.
    earliest=conn.execute('SELECT MIN(at_ms) FROM ('+' UNION ALL '.join(
        'SELECT t.at_ms '+MEMBER_EVENTS.format(source=source,members='usage_members')
        for source in EVENT_SOURCES)+')').fetchone()[0]
    holders.prepare(conn,{'start_ms':min(start_ms,earliest if earliest is not None else start_ms),'end_ms':now_ms},
                    shared=shared_owners)
    owned=collections.defaultdict(list)
    for r in rows(conn,'SELECT u.harness,u.response_id,u.at_ms,u.context_tokens,u.cached_tokens,'
            'u.cache_write_tokens,u.uncached_tokens,u.output_tokens,'
            'o.file_id AS holder_file_id,o.session_id AS holder_session,m.root '
            'FROM response_owner o JOIN turns_unique u USING(harness,response_id) '
            'JOIN usage_members m ON m.file_id=o.file_id AND m.harness=o.harness AND m.session_id=o.session_id '
            'WHERE o.in_window=1 AND u.at_ms<=?',(now_ms,)):
        owned[r['root']].append(r)
    sources={(s['file_id'],s['harness'],s['session_id']):s['usage_source'] for s in member_holders}
    raw_count=collections.Counter();first={}
    for r in rows(conn,'SELECT t.file_id,t.harness,t.session_id,t.response_id,t.seq,t.at_ms,t.model,t.context_tokens '
            'FROM turns t JOIN usage_members m USING(file_id,harness,session_id) ORDER BY t.seq,t.response_id'):
        key=(r['file_id'],r['harness'],r['session_id'])
        first.setdefault(key,r)
        if r['at_ms']<=now_ms:raw_count[key]+=1
    presence=collections.defaultdict(dict)
    for r in rows(conn,"SELECT p.* FROM field_presence p JOIN usage_members m USING(file_id,harness,session_id) WHERE record_kind='applied:usage'"):
        presence[(r['file_id'],r['harness'],r['session_id'],r['day'])][r['field']]=(r['seen'],r['present'])
    skill_calls=collections.defaultdict(collections.Counter);skill_kinds=collections.defaultdict(set)
    for root,skill,kind in conn.execute('SELECT m.root,k.skill,k.kind FROM skill_owner o '
            'JOIN skill_calls_unique k USING(harness,call_id,skill) '
            'JOIN usage_members m ON m.file_id=o.file_id AND m.harness=o.harness AND m.session_id=o.session_id '
            'WHERE k.at_ms<=?',(now_ms,)):
        skill_calls[root][skill]+=1;skill_kinds[(root,skill)].add(kind)
    apply.apply_views(conn,since_ms=start_ms,now_ms=now_ms,declarations=declarations)
    pieces=collections.defaultdict(list)
    for p in context.sessions(conn,[(r['file_id'],*key) for key,r in roots.items()]):
        pieces[(p['harness'],p['session_id'])].append(p)
    samples={}
    for r in rows(conn,(SQL.parent/'usage_calibration.sql').read_text(),(start_ms,now_ms)):
        sample=samples.setdefault((r['harness'],r['response_id']),
            {'harness':r['harness'],'model':r['model'],'bytes':r['output_text_bytes'],
             'tokens':r['text_tokens'],'holders':set()})
        sample['holders'].add((r['project'],r['end_ms']))
    out=[]
    for key,r in roots.items():
        root=f'{key[0]}:{key[1]}';harness=key[0]
        response_rows=owned[root]
        usable={identity[1:] for identity,source in sources.items() if source!='none' and raw_count[identity]>0}
        missing={':'.join(k) for k in members[key] if k not in usable}
        for t in response_rows:
            identity=(t['holder_file_id'],harness,t['holder_session'])
            if sources[identity]=='none' or raw_count[identity]==0:
                missing.add(':'.join(identity[1:]))
        eligible=not missing
        if not eligible:diagnostics.append({'reason':'request_evidence_missing','session':root,
            'harness':harness,'missing_members':sorted(missing),'known_owned_rows':len(response_rows)})
        absent={column for column,state in usage.presence(harness,{},declarations=declarations).items()
                if state == 'absent'}
        totals={column:0 for column in COLUMNS};complete={column:eligible for column in COLUMNS}
        for t in response_rows:
            pk=(t['holder_file_id'],harness,t['holder_session'],day(t['at_ms']))
            states=usage.presence(harness,presence[pk], declarations=declarations)
            for column in COLUMNS:
                totals[column]+=t[column]
                complete[column] &= states[column] is True
        for column in (*COLUMNS, *sorted(absent - set(COLUMNS))):
            if column in absent:
                diagnostics.append({'reason':'token_input_not_recorded','session':root,'harness':harness,'column':column})
            elif not complete[column]:
                diagnostics.append({'reason':'token_input_incomplete','session':root,'harness':harness,'column':column})
        values={name:totals[col] if complete[col] else None for name,col in
                [('output','output_tokens'),('cache_read','cached_tokens'),('cache_write','cache_write_tokens')]}
        requests=len(response_rows) if eligible else None
        f=first.get((r['file_id'],*key))
        first_known=(f is not None and f['at_ms']<=now_ms and r['usage_source']!='none' and
                     usage.presence(harness,presence[(r['file_id'],*key,day(f['at_ms']))], declarations=declarations)['context_tokens'] is True)
        # OBS keeps its historical Claude-only illustrative weighting as measurement policy.
        values.update(start_context=f['context_tokens'] if first_known else None,
            context_per_request=totals['context_tokens']/requests if requests and complete['context_tokens'] else None,
            requests=requests,active_min=r['active_seconds']/60,subagents=len(members[key])-1,
            weighted=(totals['uncached_tokens']+0.25*totals['cache_write_tokens']+
                      0.1*totals['cached_tokens']+5*totals['output_tokens'])
                     if harness=='claude-code' and all(complete[c] for c in COLUMNS) else None)
        ratings=[tasks.get(task) for task in events[root]]
        rated=all(t and t['missing_since_ms'] is None and t['size'] in SIZES and t['complexity'] in COMPLEXITIES for t in ratings)
        size=max((t['size'] for t in ratings),key=SIZES.index) if rated else None
        complexity=max((t['complexity'] for t in ratings),key=COMPLEXITIES.index) if rated else None
        if not rated:diagnostics.append({'reason':'unrated_session','session':root,'harness':harness})
        out.append({'session':root,'harness':harness,'project':r['project'],'start_ms':r['start_ms'],
                    'tasks':list(events[root]),
                    'size':size,'complexity':complexity,'metrics':values,
                    'composition':pieces[key] if first_known else [],
                    'context_model':f['model'] if f else None,
                    'skills':dict(skill_calls[root]),
                    'skill_evidence':{skill:sorted(skill_kinds[(root,skill)]) for skill in skill_calls[root]},
                    'version':r['harness_version']})
    return {'sessions':out,'diagnostics':diagnostics,'calibration':context.calibration_index(samples.values())}
