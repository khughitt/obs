"""Task-associated session usage trends with size/complexity adjustment."""
import collections
import datetime as dt
import json
import math
import shutil
import statistics
from zoneinfo import ZoneInfo

from obs.harness.stores import HARNESSES
from obs.reports import _usage_cohort
from obs.views import calendar, context, style, table

UNITS={'context_per_request':'tokens/request','requests':'requests','active_min':'minutes',
       'subagents':'subagents','weighted':'illustrative input-equivalent tokens'}

METRICS=('start_context','context_per_request','requests','active_min','subagents',
         'output','cache_write','cache_read','weighted')

SKILL_COVERAGE='recorded occurrences; true absence unknown'
# The illustrative weighting is Claude Code's alone (_usage_cohort); every other harness
# reports that it has no established basis.
UNWEIGHTED=tuple(h for h in HARNESSES if h!='claude-code')


def collect(conn, *, start_ms, now_ms, declarations, shared_owners=False):
    return _usage_cohort.load(conn,start_ms,now_ms, declarations=declarations, shared_owners=shared_owners)


def _mean(values):
    return statistics.mean(values) if values else None


def _pct_change(before, after):
    if before is None or before<=0 or after is None:
        return None
    if math.isclose(before,after,rel_tol=1e-12,abs_tol=1e-12):
        return 0.0
    return 100*(after/before-1)


def _span(days, bucket):
    end=dt.date.fromisoformat(days[-1])+dt.timedelta(days=6 if bucket=='week' else 0)
    return f'{days[0]}..{end}'


def summarize_changes(by_bucket, complete_days, baselines, harness, bucket):
    if len(complete_days)<2:
        return [{'harness':harness,'metric':m,'unit':UNITS.get(m,'tokens'),
                 'earlier_span':None,'later_span':None,
                 'n_earlier_sessions':None,'n_later_sessions':None,
                 'n_earlier':None,'n_later':None,
                 'earlier_mean':None,'later_mean':None,'mean_change_pct':None,
                 'earlier_median':None,'later_median':None,'median_change_pct':None,
                 'n_earlier_adjusted':None,'n_later_adjusted':None,
                 'adjusted_mean_change_pct':None,'adjusted_median_change_pct':None,
                 'top_session':None,'top_tasks':[],'top_half':None,'top_value':None,
                 'mean_change_ex_top_pct':None,'top_change_share':None}
                for m in METRICS]
    middle=len(complete_days)//2
    early_days,late_days=complete_days[:middle],complete_days[middle:]
    early_span,late_span=_span(early_days,bucket),_span(late_days,bucket)
    early=[s for d in early_days for s in by_bucket[d]]
    late=[s for d in late_days for s in by_bucket[d]]
    out=[]
    for m in METRICS:
        e_obs=[(s['session'],s['tasks'],s['metrics'][m]) for s in early if s['metrics'][m] is not None]
        l_obs=[(s['session'],s['tasks'],s['metrics'][m]) for s in late if s['metrics'][m] is not None]
        e_vals,l_vals=[v for _,_,v in e_obs],[v for _,_,v in l_obs]
        e_mean,l_mean=_mean(e_vals),_mean(l_vals)
        e_med=statistics.median(e_vals) if e_vals else None
        l_med=statistics.median(l_vals) if l_vals else None

        def adj_values(sessions):
            vals=[]
            for s in sessions:
                if s['session'] in baselines:
                    _,den=baselines[s['session']];v=s['metrics'][m]
                    if v is not None and den[m] is not None and den[m]>0:
                        vals.append(v/den[m])
            return vals

        e_adj,l_adj=adj_values(early),adj_values(late)
        e_adj_med=statistics.median(e_adj) if e_adj else None
        l_adj_med=statistics.median(l_adj) if l_adj else None
        top_session=top_half=top_value=ex_pct=top_share=None
        top_tasks=[]
        if e_mean is not None and l_mean is not None:
            delta_all=0.0 if math.isclose(l_mean,e_mean,rel_tol=1e-12,abs_tol=1e-12) else l_mean-e_mean
        else:
            delta_all=None
        max_val=max((*e_vals,*l_vals),default=0)
        if max_val>0:
            candidates=[]
            for i,(sid,tasks,val) in enumerate(e_obs):
                if val!=max_val:
                    continue
                e_ex=_mean(e_vals[:i]+e_vals[i+1:]) if len(e_vals)>=2 else None
                if e_ex is not None and l_mean is not None:
                    delta_ex=0.0 if math.isclose(l_mean,e_ex,rel_tol=1e-12,abs_tol=1e-12) else l_mean-e_ex
                else:
                    delta_ex=None
                if delta_all is not None and delta_ex is not None:
                    diff=0.0 if math.isclose(delta_all,delta_ex,rel_tol=1e-12,abs_tol=1e-12) else delta_all-delta_ex
                    effect=abs(diff)
                else:
                    diff=None;effect=-1.0
                candidates.append((val,effect,sid,tasks,'earlier',e_ex,l_mean,diff))
            for i,(sid,tasks,val) in enumerate(l_obs):
                if val!=max_val:
                    continue
                l_ex=_mean(l_vals[:i]+l_vals[i+1:]) if len(l_vals)>=2 else None
                if l_ex is not None and e_mean is not None:
                    delta_ex=0.0 if math.isclose(l_ex,e_mean,rel_tol=1e-12,abs_tol=1e-12) else l_ex-e_mean
                else:
                    delta_ex=None
                if delta_all is not None and delta_ex is not None:
                    diff=0.0 if math.isclose(delta_all,delta_ex,rel_tol=1e-12,abs_tol=1e-12) else delta_all-delta_ex
                    effect=abs(diff)
                else:
                    diff=None;effect=-1.0
                candidates.append((val,effect,sid,tasks,'later',e_mean,l_ex,diff))
            top_value,_,top_session,top_tasks,top_half,e_ex,l_ex,diff=max(
                candidates,key=lambda c:(c[0],c[1],c[2]))
            ex_pct=_pct_change(e_ex,l_ex)
            if delta_all and diff is not None:
                top_share=0.0 if diff==0.0 else diff/delta_all
        out.append({'harness':harness,'metric':m,'unit':UNITS.get(m,'tokens'),
            'earlier_span':early_span,'later_span':late_span,
            'n_earlier_sessions':len(early),'n_later_sessions':len(late),
            'n_earlier':len(e_vals),'n_later':len(l_vals),
            'earlier_mean':e_mean,'later_mean':l_mean,'mean_change_pct':_pct_change(e_mean,l_mean),
            'earlier_median':e_med,'later_median':l_med,'median_change_pct':_pct_change(e_med,l_med),
            'n_earlier_adjusted':len(e_adj),'n_later_adjusted':len(l_adj),
            'adjusted_mean_change_pct':_pct_change(_mean(e_adj),_mean(l_adj)),
            'adjusted_median_change_pct':_pct_change(e_adj_med,l_adj_med),
            'top_session':top_session,'top_tasks':top_tasks,'top_half':top_half,'top_value':top_value,
            'mean_change_ex_top_pct':ex_pct,'top_change_share':top_share})
    return out


def summarize(facts, *, start_ms, now_ms, tz, project=None,harness=None,bucket='day',unresolved_project=False):
    selected=[s for s in facts['sessions'] if start_ms<=s['start_ms']<=now_ms and
              (s['project'] is None if unresolved_project else project is None or s['project']==project)
              and (harness is None or s['harness']==harness)]
    ratios=context.calibration(facts['calibration'],since_ms=start_ms,project=project,
                               harness=harness,unresolved_project=unresolved_project)
    selected=[{**s,'composition':context.recalibrate(s['composition'],s['context_model'],ratios)} for s in selected]
    rows=[];changes=[];composition=[];skills=[];skill_summary=[];versions=[]
    bucket_rows=calendar.buckets(start_ms,now_ms,tz,bucket)
    complete_days=[b['day'] for b in bucket_rows if not b['partial']]
    for h in [harness] if harness else HARNESSES:
        cohort=[s for s in selected if s['harness']==h]
        rated=[s for s in cohort if s['size'] is not None and s['complexity'] is not None]
        cells=collections.defaultdict(list);sizes=collections.defaultdict(list)
        for s in rated:cells[(s['size'],s['complexity'])].append(s);sizes[s['size']].append(s)
        baselines={};denominators={}
        for s in rated:
            population=cells[(s['size'],s['complexity'])];kind='cell'
            if len(population)<8:population=sizes[s['size']];kind='size'
            if len(population)<8:population=rated;kind='all'
            group=(kind,s['size'] if kind!='all' else None,s['complexity'] if kind=='cell' else None)
            if group not in denominators:
                denominators[group]={m:_mean([x['metrics'][m] for x in population
                                             if x['metrics'][m] is not None]) for m in METRICS}
            baselines[s['session']]=(kind,denominators[group])
        by_bucket=collections.defaultdict(list)
        for session in cohort:
            date=dt.datetime.fromtimestamp(session['start_ms']/1000,tz).date()
            if bucket=='week':date-=dt.timedelta(days=date.weekday())
            by_bucket[date.isoformat()].append(session)
        changes.extend(summarize_changes(by_bucket,complete_days,baselines,h,bucket))
        for b in bucket_rows:
            rs=by_bucket[b['day']]
            ar=[s for s in rs if s['session'] in baselines]
            for m in METRICS:
                values=[s['metrics'][m] for s in rs if s['metrics'][m] is not None]
                unrated=[s['metrics'][m] for s in rs if s['session'] not in baselines and s['metrics'][m] is not None]
                adjusted=[];fallback=collections.Counter()
                for s in ar:
                    kind,den=baselines[s['session']];value=s['metrics'][m]
                    if value is not None and den[m] is not None and den[m]>0:
                        adjusted.append(value/den[m]);fallback[kind]+=1
                total=sum(values) if values else None;unrated_total=sum(unrated) if values else None
                rows.append({'harness':h,'day':b['day'],'partial':b['partial'],'metric':m,
                    'unit':UNITS.get(m,'tokens'),'n_sessions':len(rs),'n_rated':len(ar),'n_observed':len(values),
                    'mean':_mean(values),'median':statistics.median(values) if values else None,
                    'n_adjusted':len(adjusted),'adjusted_mean':_mean(adjusted),
                    'total_observed':total,'unrated_observed':unrated_total,
                    'unrated_share':unrated_total/total if total else None,
                    'unrated_share_basis':'observed session values' if m in ('start_context','context_per_request') else 'observed additive total',
                    'n_missing':len(rs)-len(values),'fallback_counts':dict(fallback)})
            version_counts=collections.Counter(s['version'] for s in rs)
            versions.extend({'harness':h,'day':b['day'],'version':v,'sessions':n} for v,n in
                            sorted(version_counts.items(),key=lambda p:p[0] or ''))
            # Cohort-level skill summary, emitted for every bucket so a cohort with no recorded
            # skill name still shows its distinct-skill mean (0) apart from an empty cohort (null).
            skill_summary.append({'harness':h,'day':b['day'],'partial':b['partial'],'n_sessions':len(rs),
                'sessions_with_recorded_skill':sum(bool(s['skills']) for s in rs),
                'distinct_skills_mean':_mean([len(s['skills']) for s in rs]),
                'recorded_calls':sum(sum(s['skills'].values()) for s in rs) if rs else None,
                'coverage':SKILL_COVERAGE})
            names=sorted({skill for s in rs for skill in s['skills']})
            for name in names:
                evidence=sorted({e for s in rs for e in s['skill_evidence'].get(name,[])})
                occurrences=sum(name in s['skills'] for s in rs)
                skills.append({'harness':h,'day':b['day'],'skill':name,'n_sessions':len(rs),
                    'sessions_with_occurrence':occurrences,'share':occurrences/len(rs),
                    'calls':sum(s['skills'].get(name,0) for s in rs),
                    'evidence':evidence,'coverage':SKILL_COVERAGE})
            pieces=sorted({p['piece'] for s in rs for p in s['composition']})
            for piece in pieces:
                entries=[p for s in rs for p in s['composition'] if p['piece']==piece]
                if piece=='*':
                    for name in ('context_tokens','attributed_tokens','unattributed_tokens'):
                        vals=[p[name] for p in entries]
                        composition.append({'harness':h,'day':b['day'],'piece':name,'n_observed':len(vals),
                            'mean':_mean(vals),'median':statistics.median(vals) if vals else None,
                            'unit':'estimated tokens' if name!='context_tokens' else 'tokens',
                            'ratio_sources':sorted({p['ratio_source'] for p in entries})})
                    continue
                has_estimate=any(p['estimated_tokens'] is not None for p in entries)
                vals=[next((p['estimated_tokens'] for p in s['composition'] if p['piece']==piece),
                           0 if has_estimate else None) for s in rs if s['composition']]
                observed=[v for v in vals if v is not None]
                composition.append({'harness':h,'day':b['day'],'piece':piece,'n_observed':len(observed),
                    'mean':_mean(observed),'median':statistics.median(observed) if observed else None,
                    'unit':'estimated tokens','scopes':sorted({p['scope'] for p in entries if p['scope'] is not None}),
                    'flags':sorted({p['flag'] for p in entries if p['flag'] is not None}),
                    'ratio_sources':sorted({p['ratio_source'] for p in entries}),
                    'bytes':sum(p['bytes'] for p in entries if p['bytes'] is not None)
                            if any(p['bytes'] is not None for p in entries) else None})
    keys={s['session'] for s in selected}
    diagnostics=[d for d in facts['diagnostics'] if
                 (harness is None or d.get('harness',harness)==harness) and
                 start_ms<=d.get('at_ms',start_ms)<=now_ms and
                 ('session' not in d or d['session'] in keys or d['reason'] in ('orphan_child','cycle_child'))]
    diagnostics.extend({'reason':'weighting_basis_unestablished','harness':h,'metric':'weighted'}
                       for h in UNWEIGHTED if harness in (None,h))
    if harness in (None,'claude-code'):
        diagnostics.append({'reason':'illustrative_weighting','harness':'claude-code',
            'coefficients':{'input':1,'cache_write':1.25,'cache_read':0.1,'output':5},
            'limit':'Historical illustrative proxy, not money or a provider usage meter.'})
    return {'view':'usage-trend','window':{'start_ms':start_ms,'end_ms':now_ms,'tz':str(tz),'bucket':bucket,
            'project':project,'harness':harness,'unresolved_project':unresolved_project},
            'rows':rows,'changes':changes,'composition':composition,'skills':skills,
            'skill_summary':skill_summary,'versions':versions,'diagnostics':diagnostics}


def report(conn, *, start_ms, now_ms,tz,project=None,harness=None,bucket='day',declarations):
    return summarize(collect(conn,start_ms=start_ms,now_ms=now_ms, declarations=declarations),start_ms=start_ms,
                     now_ms=now_ms,tz=tz,project=project,harness=harness,bucket=bucket)


def _header(window, painter):
    tz=ZoneInfo(window['tz'])
    start,end=(dt.datetime.fromtimestamp(window[k]/1000,tz) for k in ('start_ms','end_ms'))
    project,harness=window['project'],window['harness']
    heading = f"Usage trend | {start:%Y-%m-%d %H:%M} -> {end:%Y-%m-%d %H:%M} | {window['tz']} | bucket {window['bucket']}"
    scope, spans = 'Window:', []
    for label, value, shade in (('project', project, painter.project), ('harness', harness, painter.harness)):
        scope += f' {label} ' if label == 'project' else f' | {label} '
        if value is None:
            scope += 'all'
        else:
            spans.append((len(scope), len(scope) + len(value), shade(value)))
            scope += value
    scope += f" | unresolved_project {str(window['unresolved_project']).lower()}"
    return [(heading, [(0, len('Usage trend'), style.HEADING)]),
            ('Task-associated sessions (implementation, design, review and scoping included)', []),
            (scope, spans)]


def render(payload, *, compact=False, width=None, painter=style.PLAIN):
    from obs.reports import _usage_overview

    width = width if width is not None else shutil.get_terminal_size(fallback=(100, 0))[0]
    if compact:
        return _usage_overview.render(payload, width=width, painter=painter)
    def cell_style(key,row):
        if key=='harness':
            return painter.harness(row[key])
        return painter.role('caution') if key=='reason' else None
    def fmt_cell(key,val):
        if key=='top_tasks':
            if not val:
                return None
            return ', '.join(val[:3])+(f' (+{len(val)-3})' if len(val)>3 else '')
        return json.dumps(val,sort_keys=True) if isinstance(val,(list,dict)) else val
    def show(records,lead=()):
        if not records:
            return painter.paint('none',style.CHROME)
        keys=list(dict.fromkeys([*lead,*(k for r in records for k in r)]))
        return table.table([{k:fmt_cell(k,r.get(k)) for k in keys} for r in records],
                           painter=painter,cell_style=cell_style,width=width,
                           format_cell=lambda key, value: _usage_overview._fmt_pct(value)
                           if key.endswith('_change_pct') else None)
    sections=[_usage_overview._wrap(_header(payload['window'],painter), width, painter)]
    for title,key in [('Changes','changes'),('Usage','rows'),('Composition','composition'),
                      ('Skill summary','skill_summary'),('Skills','skills'),
                      ('Versions','versions'),('Diagnostics','diagnostics')]:
        lead=('harness','reason','session') if key=='diagnostics' else ()
        sections += ['', painter.paint(title,style.HEADING), show(payload[key],lead)]
    return '\n'.join(sections)
