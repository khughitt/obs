"""Small indexed task-session trees for usage trend contracts."""
import datetime as dt
from zoneinfo import ZoneInfo
from support.dashboard_fixtures import add_file, add_session, add_turn, add_task, add_event

TZ=ZoneInfo('America/New_York')
def ms(text):
    return int(dt.datetime.fromisoformat(text).timestamp()*1000)
START=ms('2026-11-01T00:00:00-04:00')
NOW=ms('2026-11-14T12:00:00+00:00')
DAY=ms('2026-11-13T12:00:00+00:00')


def response(c, file_id, sid, *, harness='claude-code', rid=None, seq=1, at=DAY+1000,
             context=100, cached=0, write=0, output=10):
    rid=rid or f'r{file_id}-{seq}'
    add_turn(c,file_id,harness,sid,rid,seq,at,context=context,cached=cached,write=write,output=output)
    c.execute('UPDATE turns SET output_text_bytes=? WHERE file_id=? AND response_id=?',(output*4,file_id,rid))
    names=(('input_tokens','cache_creation_input_tokens','cache_read_input_tokens','output_tokens')
           if harness=='claude-code' else ('input_tokens','cached_input_tokens','cache_write_input_tokens','output_tokens'))
    day=dt.datetime.fromtimestamp(at/1000,dt.timezone.utc).date().isoformat()
    for name in names:
        c.execute("INSERT INTO field_presence VALUES (?,?,?,?, 'applied:usage',?,1,1) "
                  "ON CONFLICT(file_id,session_id,day,record_kind,field) DO UPDATE SET "
                  "seen=seen+1,present=present+1",(file_id,harness,sid,day,'input:'+name))
    return rid


def session(c, file_id, sid, *, harness='claude-code', project='a', start=DAY,
            size='s', complexity='low', parent=None, qualified=True, with_response=True, output=10):
    add_file(c,file_id,harness)
    c.execute("UPDATE files SET usage_source='record' WHERE file_id=?",(file_id,))
    add_session(c,file_id,harness,sid,project,start,NOW,parent=parent,subagent=int(parent is not None))
    c.execute("UPDATE sessions SET harness_version='fixture-v1' WHERE file_id=?",(file_id,))
    task=f'demo-{file_id:06x}'
    if qualified:
        add_task(c,task,project or 'a')
        c.execute('UPDATE task_records SET size=?,complexity=? WHERE task_id=?',(size,complexity,task))
        add_event(c,task,0,start,'start',f'{harness}:{sid}')
    if with_response:response(c,file_id,sid,harness=harness,at=start+1000,output=output)
    return task


def metric(payload, name, *, day='2026-11-13', harness='claude-code'):
    return next(r for r in payload['rows'] if r['metric']==name and r['day']==day and r['harness']==harness)


def overview_payload(buckets, harnesses=('claude-code',), *, bucket='day', partial=()):
    """Already-calculated rows: (raw total, observed count, adjusted mean, count)."""
    from obs.reports import usage_trend
    rows=[];changes=[];partial_set=set(partial)
    for harness in harnesses:
        by_bucket={};baselines={};complete_days=[]
        for i,(total,n,adjusted,n_adjusted) in enumerate(buckets):
            day=(dt.date(2026,11,1)+dt.timedelta(days=i)).isoformat()
            is_partial=day in partial_set
            if not is_partial:
                complete_days.append(day)
            by_bucket[day]=[]
            for j in range(n):
                sid=f'{harness}:b{i}-s{j}'
                metrics={}
                den={}
                for name in usage_trend.METRICS:
                    obs_ok=not (harness=='codex' and name=='weighted')
                    val=(total/n) if (obs_ok and total is not None) else None
                    metrics[name]=val
                    if obs_ok and j<n_adjusted and adjusted is not None:
                        den[name]=(val/adjusted) if (val and adjusted>0) else 1.0
                    else:
                        den[name]=None
                if j<n_adjusted and adjusted is not None:
                    baselines[sid]=('all',den)
                by_bucket[day].append({'session':sid,'tasks':[],'metrics':metrics})
            for name in usage_trend.METRICS:
                observed=0 if harness=='codex' and name=='weighted' else n
                nadj=n_adjusted if observed else 0
                value=total if observed else None
                rows.append({'harness':harness,'day':day,
                    'partial':is_partial,'metric':name,'unit':usage_trend.UNITS.get(name,'tokens'),'n_sessions':n,'n_rated':n,
                    'n_observed':observed,'mean':value/observed if observed else None,
                    'median':value/observed if observed else None,'n_adjusted':nadj,
                    'adjusted_mean':adjusted if nadj else None,'total_observed':value,
                    'unrated_observed':0 if observed else None,'unrated_share':0 if value else None,
                    'unrated_share_basis':'observed session values' if name in ('start_context','context_per_request')
                        else 'observed additive total','n_missing':n-observed,
                    'fallback_counts':{'all':nadj} if nadj else {}})
        changes.extend(usage_trend.summarize_changes(by_bucket,complete_days,baselines,harness,bucket))
    return {'view':'usage-trend','window':{'start_ms':START,'end_ms':NOW,'tz':str(TZ),'bucket':bucket,
        'project':None,'harness':harnesses[0] if len(harnesses)==1 else None,'unresolved_project':False},
        'rows':rows,'changes':changes,'composition':[],'skills':[],'skill_summary':[],'versions':[],'diagnostics':[]}
