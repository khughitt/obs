"""Snapshot selections must preserve shared report arithmetic and existing facts."""
from support.harness_metadata import DECLARATIONS
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from obs.dashboard import snapshot
from obs.reports import usage_trend, runner
from obs.views import calendar, holders
from support.dashboard_fixtures import open_fixture, empty_resolve
from support.usage_trend_fixture import DAY, TZ, session, response

NOW=DAY+3600000

FIELDS={'rows':'usage_trends','composition':'usage_trend_composition',
        'skills':'usage_trend_skills','skill_summary':'usage_trend_skill_summary',
        'versions':'usage_trend_versions',
        'diagnostics':'usage_trend_diagnostics'}

class UsageTrend(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.state=Path(tmp.name)/'obs';self.conn=open_fixture(self.state)
        self.addCleanup(self.conn.close);self.win=calendar.window(NOW,30,TZ)
        self.env={'XDG_CONFIG_HOME':str(Path(tmp.name)/'config')}

    def build(self):
        return snapshot.snapshot(self.conn,self.state,NOW,30,TZ,self.env,'fixture',run_names=empty_resolve, declarations=DECLARATIONS)

    def resolutions(self):
        with patch.object(holders,'resolve',wraps=holders.resolve) as resolve, \
                patch.object(holders,'prepare',wraps=holders.prepare) as prepare:
            snap=self.build()
        self.assertEqual([name for name in snapshot.USAGE_TREND_TABLES+snapshot.HEALTH_TABLES
                          if name not in snap['tables']],[])
        return [call.args[1] for call in resolve.call_args_list],prepare.call_count

    def test_one_owner_resolution_serves_the_dashboard_health_and_trend_windows(self):
        session(self.conn,1,'a')
        health_start=calendar.window(NOW,snapshot.HEALTH_DAYS,TZ)['start_ms']
        self.assertEqual(self.resolutions(),([{'start_ms':health_start,'end_ms':NOW}],3))

    def test_a_trend_cohort_reaching_past_the_resolution_is_resolved_on_its_own(self):
        session(self.conn,1,'a')
        health_start=calendar.window(NOW,snapshot.HEALTH_DAYS,TZ)['start_ms']
        old=health_start-86400000
        response(self.conn,1,'a',seq=0,at=old)  # a member's event older than the health window
        self.assertEqual(self.resolutions(),([{'start_ms':health_start,'end_ms':NOW},
                                              {'start_ms':old,'end_ms':NOW}],3))

    def test_every_selection_matches_shared_report_without_recollecting(self):
        c=self.conn
        session(c,1,'a',output=10);session(c,2,'b',project='b',output=30)
        session(c,3,'old',start=DAY-8*86400000,output=100)
        session(c,4,'unknown',project=None,harness='codex',output=40)
        session(c,5,'no-task',project='unqualified',qualified=False)
        facts=usage_trend.collect(c,start_ms=self.win['start_ms'],now_ms=NOW, declarations=DECLARATIONS)
        with patch.object(usage_trend,'collect',wraps=usage_trend.collect) as collect:
            tables=snapshot.usage_trend_tables(c,self.win,NOW,TZ, DECLARATIONS)
        self.assertEqual(collect.call_count,1)  # widest read once is an explicit performance contract
        for days in (1,7,30):
            start=calendar.window(NOW,days,TZ)['start_ms']
            for scope,project in [('all',None),('project','a'),('project','b'),('unknown',None)]:
                want=usage_trend.summarize(facts,start_ms=start,now_ms=NOW,tz=TZ,
                                         project=project,unresolved_project=scope=='unknown')
                for field,name in FIELDS.items():
                    got=[{k:v for k,v in r.items() if not k.startswith('selection_')} for r in snapshot._rows(tables[name])
                         if (r['selection_days'],r['selection_scope'],r['selection_project'])==(days,scope,project)
                         and (field!='composition' or r['selection_harness'] is None)]
                    # Columnar union materializes optional record keys as null.
                    self.assertEqual(len(got),len(want[field]),(days,scope,field))
                    normalized=[{k:r.get(k) for k in got[0]} for r in want[field]] if got else []
                    self.assertEqual(got,normalized,(days,scope,field))
        rows=snapshot._rows(tables['usage_trends'])
        self.assertNotIn('unqualified',{r['selection_project'] for r in rows})
        output=[r for r in rows if r['metric']=='output' and r['day']=='2026-11-13'
                and r['harness']=='claude-code' and r['selection_scope']=='all']
        expected={1:1,7:1,30:3/7}
        self.assertEqual({r['selection_days'] for r in output},set(expected))
        for r in output:self.assertAlmostEqual(r['adjusted_mean'],expected[r['selection_days']])

    def test_clipped_spans_and_no_empty_unknown_project_replication(self):
        session(self.conn,1,'only')
        win=calendar.window(NOW,3,TZ)
        tables=snapshot.usage_trend_tables(self.conn,win,NOW,TZ, DECLARATIONS)
        rows=snapshot._rows(tables['usage_trends'])
        self.assertEqual({r['selection_days'] for r in rows},{1,3})
        self.assertEqual({r['selection_scope'] for r in rows},{'all','project'})
        self.assertTrue(any(r['metric']=='weighted' and r['harness']=='codex' and r['mean'] is None for r in rows))

    def test_snapshot_addition_preserves_old_tables_and_isolates_error(self):
        session(self.conn,1,'root')
        self.conn.execute("UPDATE turns SET native=?", ('private-prompt-sentinel',))
        with patch.object(snapshot,'usage_trend_tables',return_value={}):baseline=self.build()
        with patch.object(snapshot,'usage_trend_tables',side_effect=sqlite3.OperationalError('boom')):
            broken=self.build()
        self.assertEqual(broken['tables'],baseline['tables'])
        self.assertEqual(broken['sections']['usage_trend']['status'],'error')
        self.assertEqual(broken['sections']['spend']['status'],'ok')
        snap=self.build()
        self.assertEqual({k:v for k,v in snap['tables'].items() if k not in FIELDS.values()},baseline['tables'])
        self.assertEqual(snap['sections']['usage_trend']['status'],'ok')
        self.assertNotIn('private-prompt-sentinel',json.dumps({k:snap['tables'][k] for k in FIELDS.values()}).lower())

    def test_existing_owned_usage_first_seq_and_context_piece_parity(self):
        c=self.conn
        session(c,2,'early',start=DAY-1000);session(c,1,'late')
        c.execute("UPDATE turns SET response_id='shared',seq=1,context_tokens=111 WHERE file_id=2")
        c.execute("UPDATE turns SET response_id='shared',seq=1,context_tokens=111 WHERE file_id=1")
        response(c,2,'early',seq=2,at=DAY-500,context=999)
        c.execute("INSERT INTO injections VALUES (2,'claude-code','early',0,0,'shared',?,'instructions','/i',40,NULL)",(DAY-1000,))
        snap=self.build();usage=snapshot._rows(snap['tables']['usage'])
        trend=[r for r in snapshot._rows(snap['tables']['usage_trends']) if r['selection_days']==30
               and r['selection_scope']=='all' and r['harness']=='claude-code' and r['day']=='2026-11-13']
        self.assertEqual(next(r['total_observed'] for r in trend if r['metric']=='requests'),sum(r['turns'] for r in usage))
        self.assertEqual(sum(r['turns'] for r in usage),2)
        self.assertEqual(next(r['mean'] for r in trend if r['metric']=='start_context'),111)
        # Identical eligible main holders and bounds: public context report remains the oracle.
        context=runner.run_view(c,'context',since_ms=self.win['start_ms'], declarations=DECLARATIONS)
        pieces=[r for r in snapshot._rows(snap['tables']['usage_trend_composition']) if r['selection_days']==30
                and r['selection_scope']=='all' and r['harness']=='claude-code' and r['piece']=='/i'
                and r['selection_harness'] is None]
        old=next(r for r in context if r.get('piece')=='/i')
        self.assertEqual(pieces[0]['mean'],old['median_est_tokens'])


    def test_filtered_composition_matches_cli_for_fallback_and_model_collisions(self):
        c=self.conn
        session(c,1,'claude',output=0)
        session(c,2,'codex',harness='codex',output=10)
        c.execute("INSERT INTO injections VALUES (1,'claude-code','claude',0,0,'r1-1',?,'instructions','/i',40,NULL)",(DAY,))
        c.execute('UPDATE turns SET output_text_bytes=800 WHERE file_id=2')
        for model in ('other','m1'):
            c.execute('UPDATE turns SET model=? WHERE file_id=2',(model,))
            facts=usage_trend.collect(c,start_ms=self.win['start_ms'],now_ms=NOW, declarations=DECLARATIONS)
            tables=snapshot.usage_trend_tables(c,self.win,NOW,TZ, DECLARATIONS)
            comp=snapshot._rows(tables['usage_trend_composition'])
            for h in (None,'claude-code','codex'):
                want=usage_trend.summarize(facts,start_ms=self.win['start_ms'],now_ms=NOW,tz=TZ,harness=h)['composition']
                got=[r for r in comp if r['selection_days']==30 and r['selection_scope']=='all' and r.get('selection_harness')==h]
                self.assertEqual(len(got),len(want),(model,h))
                for actual,expected in zip(got,want):
                    self.assertEqual({k:actual[k] for k in expected},expected,(model,h))
            filtered=[r for r in comp if r['selection_days']==30 and r['selection_scope']=='all'
                      and r.get('selection_harness')=='claude-code' and r['piece']=='/i']
            self.assertEqual(filtered[0]['mean'],10)
            self.assertEqual(filtered[0]['ratio_sources'],['default'])
