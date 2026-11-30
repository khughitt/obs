"""Literal precomputed summaries for browser selection and rendering checks."""

def tables():
    rows=[]
    for days,scopes in [(1,[('all',None,300,1.25)]),(7,[('all',None,300,1.25),('project','a',10,1.8),('project','b',700,0.9),('unknown',None,40,2)]),(30,[('all',None,55,0.5)])]:
        for scope,project,value,adjusted in scopes:
            key={'selection_days':days,'selection_scope':scope,'selection_project':project}
            for metric,unit,mean in [('start_context','tokens',value),('requests','requests',2)]:
                rows.append({**key,'harness':'claude-code','day':'2026-09-25','partial':True,
                    'metric':metric,'unit':unit,'mean':mean,'median':mean,'adjusted_mean':adjusted,
                    'n_sessions':3,'n_rated':2,'n_observed':3,'n_adjusted':2,'n_missing':0,
                    'unrated_share':0.4,'total_observed':900,'unrated_observed':360,
                    'unrated_share_basis':'observed session values' if metric=='start_context' else 'observed additive total',
                    'fallback_counts':{'all':2}})
    key={'selection_days':7,'selection_scope':'all','selection_project':None}
    for day,value,adjusted in [('2026-09-23',100,0.75),('2026-09-24',None,None)]:
        rows.append({**rows[0],**key,'day':day,'mean':value,'median':value,'adjusted_mean':adjusted,'partial':False,
                     'n_observed':0 if value is None else 3,'n_missing':3 if value is None else 0,'n_adjusted':0 if value is None else 2})
    rows.extend([{**rows[0],**key,'harness':'codex','metric':'start_context','mean':0,'median':0,'adjusted_mean':None},
                 {**rows[0],**key,'harness':'codex','metric':'weighted','unit':'illustrative input-equivalent tokens',
                  'mean':None,'median':None,'adjusted_mean':None,'n_observed':0,'n_missing':3}])
    details={
      'usage_trends':rows,
      'usage_trend_composition':[{**key,'harness':'claude-code','day':'2026-09-25','piece':'/instructions',
          'selection_harness':None,'mean':25,'median':20,'n_observed':3,'unit':'estimated tokens','bytes':300,'scopes':['global'],
          'flags':[],'ratio_sources':['model']}],
      'usage_trend_skills':[{**key,'harness':'claude-code','day':'2026-09-25','skill':'tasks',
          'sessions_with_occurrence':2,'n_sessions':3,'share':2/3,'calls':5,
          'evidence':['native'],'coverage':'recorded occurrences; true absence unknown'}],
      # 2026-09-23 has a qualifying cohort but no recorded skill name, hence no skills row.
      'usage_trend_skill_summary':[{**key,'harness':h,'day':day,'partial':partial,'n_sessions':n,
          'sessions_with_recorded_skill':with_skill,'distinct_skills_mean':mean,'recorded_calls':calls,
          'coverage':'recorded occurrences; true absence unknown'}
          for h,day,partial,n,with_skill,mean,calls in [('claude-code','2026-09-23',False,2,0,0,0),
              ('claude-code','2026-09-24',False,0,0,None,None),('claude-code','2026-09-25',True,3,2,1,5)]],
      'usage_trend_versions':[{**key,'harness':'claude-code','day':'2026-09-25','version':None,'sessions':1}],
      'usage_trend_diagnostics':[{**key,'harness':'codex','reason':'weighting_basis_unestablished','metric':'weighted'},
          {**key,'harness':'claude-code','reason':'request_evidence_missing','session':'claude-code:root',
           'missing_members':['claude-code:missing']}]}
    details['usage_trend_composition'].append({**details['usage_trend_composition'][0],
        'selection_harness':'claude-code','mean':10,'median':10})
    out={}
    for name,records in details.items():
        columns=list(dict.fromkeys(k for r in records for k in r))
        out[name]={'columns':columns,'rows':[[r.get(c) for c in columns] for r in records]}
    return out
