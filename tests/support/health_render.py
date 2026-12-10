"""Small hand-built payloads for the terminal health views."""
import datetime as dt


def cell(value, state='neutral', n=55):
    return {'value':value,'normal':None,'band':None,'n':n,'state':state}


def payload():
    rows=[]
    for harness, model, n, turns, tokens, active, error, interr, observed_idle, inferred_pressure in (
        ('claude-code','claude-opus-5-5',55,41,229000,1440,.014,.09,.04,0),
        ('codex','gpt-6.1-sol',13,38,228000,600,.03,0,0,.08)):
        values=dict(turns=turns,tokens=tokens,active=active,tool_err=error,interr=interr,
                    compact_idle_observed=observed_idle,compact_idle_inferred=0,
                    compact_pressure_inferred=inferred_pressure,compact_unknown=0)
        cells={key:cell(value,n=n) for key,value in values.items()}
        cells['words']=cell(None,'unavailable',n)
        rows.append({'harness':harness,'model':model,'sessions':n,'cells':cells})
    first=dt.date(2026,8,28)
    markers=[{'day':'2026-09-23','kind':'instruction_commit','harness':None,
              'text':'lore abc1234 adjust replies'},
             {'day':'2026-09-25','kind':'harness_version','harness':'codex',
              'text':'codex 0.1 → 0.2'}]
    return {'snapshot':{'status':'ok','host':'fixture','age_ms':720000,'index_age_ms':780000,
                       'built_at_ms':1790460000000,'stale':False},
            'health':{'window':'24h','end_ms':1790460000000,'rows':rows,
                      'hooks':[{'harness':'claude-code','recorded':True,
                                'blocked_share':cell(.008),'hook_ms':cell(210)},
                               {'harness':'codex','recorded':False,'blocked_share':cell(None,'unavailable',0),
                                'hook_ms':cell(None,'unavailable',0)}],
                      'daily':[{'day':(first+dt.timedelta(days=i)).isoformat(),
                                'tokens':1000,'error_rate':.01,'commits':2} for i in range(30)],
                      'trend_markers':markers,'markers':markers,
                      'commits':[],'missing':[],'diagnostics':[]},
            'elsewhere':{'recurrences':7,'revisits':2,'doc_findings':3,'doc_finding_count':14,'long_doing':64,
                         'drift_open':84,'live':{'status':'missing','open':None,'stale':True}}}


def unboxed(text: str) -> list[str]:
    return [line.removeprefix('│ ').removesuffix(' │').rstrip() for line in text.splitlines()]
