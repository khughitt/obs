"""Session-tree qualification, evidence coverage and independent adjustment examples."""
from support.harness_metadata import DECLARATIONS
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from obs.reports import usage_trend
from obs.index import db
from obs.views import style
from support.dashboard_fixtures import add_event, add_task, add_skill, open_fixture
from support.usage_trend_fixture import TZ,START,NOW,DAY,ms,session,response,metric

SGR=re.compile(r'\x1b\[[0-9;]*m')


class UsageTrend(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.state=Path(tmp.name)/'obs';self.conn=open_fixture(self.state);self.addCleanup(self.conn.close)

    def report(self, **kwargs):
        return usage_trend.report(self.conn,start_ms=START,now_ms=NOW,tz=TZ,**kwargs, declarations=DECLARATIONS)

    def test_window_selection_metadata(self):
        session(self.conn,1,'known',project='a')
        session(self.conn,2,'unknown',project=None,harness='codex')
        facts=usage_trend.collect(self.conn,start_ms=START,now_ms=NOW, declarations=DECLARATIONS)
        for project,harness,unresolved,count in (
                (None,None,False,2),('a','claude-code',False,1),
                (None,'codex',True,1),('absent','codex',False,0)):
            with self.subTest(project=project,harness=harness,unresolved=unresolved):
                payload=usage_trend.summarize(facts,start_ms=START,now_ms=NOW,tz=TZ,
                    project=project,harness=harness,unresolved_project=unresolved)
                self.assertEqual({k:payload['window'].get(k,'missing') for k in
                                  ('project','harness','unresolved_project')},
                                 {'project':project,'harness':harness,'unresolved_project':unresolved})
                rows=[r for r in payload['rows'] if r['metric']=='requests']
                self.assertEqual(sum(r['n_sessions'] for r in rows),count)
                self.assertEqual(sum(r['total_observed'] or 0 for r in rows),count)

    def test_child_only_task_event_does_not_qualify_main(self):
        session(self.conn,1,'root',qualified=False)
        session(self.conn,2,'child',parent='root')
        self.assertEqual(metric(self.report(),'requests')['n_sessions'],0)

    def test_recursive_tree_rollup_and_repeated_skill_reads(self):
        c=self.conn
        session(c,1,'root');session(c,2,'child',parent='root',qualified=False)
        session(c,3,'grand',parent='child',qualified=False)
        response(c,1,'root',seq=2,at=DAY+2000)
        for file_id,sid,rid,call in [(1,'root','r1-1','read1'),(2,'child','r2-1','read2'),(3,'grand','r3-1','read3')]:
            add_skill(c,file_id,'claude-code',sid,rid,call,DAY+1000,'tasks','inferred')
        p=self.report()
        self.assertEqual(metric(p,'requests')['total_observed'],4)
        self.assertEqual(metric(p,'subagents')['mean'],2)
        skill=next(r for r in p['skills'] if r['skill']=='tasks' and r['day']=='2026-11-13')
        self.assertEqual((skill['sessions_with_occurrence'],skill['calls']), (1,3))
        self.assertNotIn('distinct_skills_mean',skill)
        summary=next(r for r in p['skill_summary'] if r['day']=='2026-11-13' and r['harness']=='claude-code')
        self.assertEqual((summary['distinct_skills_mean'],summary['sessions_with_recorded_skill'],
                          summary['recorded_calls']),(1,1,3))

    def test_cohort_without_recorded_skills_keeps_numeric_skill_summary(self):
        session(self.conn,1,'root')
        p=self.report()
        self.assertEqual(p['skills'],[])
        summary={(r['harness'],r['day']):r for r in p['skill_summary']}
        cohort=summary[('claude-code','2026-11-13')]
        self.assertEqual({k:cohort[k] for k in ('n_sessions','sessions_with_recorded_skill',
                                                 'distinct_skills_mean','recorded_calls')},
                         {'n_sessions':1,'sessions_with_recorded_skill':0,'distinct_skills_mean':0,'recorded_calls':0})
        self.assertEqual(cohort['coverage'],'recorded occurrences; true absence unknown')
        empty=summary[('claude-code','2026-11-12')]
        self.assertEqual((empty['n_sessions'],empty['distinct_skills_mean'],empty['recorded_calls']),(0,None,None))
        self.assertEqual({r['harness'] for r in p['skill_summary']},set(usage_trend.HARNESSES))
        self.assertEqual(len(p['skill_summary']),len([r for r in p['rows'] if r['metric']=='requests']))
        self.assertIn('Skill summary',usage_trend.render(p))

    def test_max_ratings_keep_mixed_session_and_missing_rating_is_unrated(self):
        c=self.conn
        session(c,1,'mixed',size='s',complexity='high')
        add_task(c,'demo-999999','a')
        c.execute("UPDATE task_records SET size='xl',complexity='low' WHERE task_id='demo-999999'")
        add_event(c,'demo-999999',0,DAY+2000,'resume','claude-code:mixed')
        p=self.report()
        self.assertEqual(metric(p,'requests')['n_rated'],1)
        facts=usage_trend.collect(c,start_ms=START,now_ms=NOW, declarations=DECLARATIONS)
        r=next(r for r in facts['sessions'] if r['session']=='claude-code:mixed')
        self.assertEqual((r['size'],r['complexity']),('xl','high'))
        c.execute("UPDATE task_records SET complexity=NULL WHERE task_id='demo-999999'")
        self.assertEqual(metric(self.report(),'requests')['unrated_share'],1)

    def test_duplicate_holders_and_missing_source_preserve_ownership(self):
        c=self.conn
        session(c,2,'early',start=DAY-1000)
        session(c,1,'late',start=DAY)
        c.execute("UPDATE turns SET response_id='shared' WHERE file_id IN (1,2)")
        c.execute('UPDATE files SET missing_since_ms=1 WHERE file_id=2')
        self.assertEqual(metric(self.report(),'requests')['total_observed'],1)
        self.assertEqual(metric(self.report(project='a'),'requests')['n_sessions'],2)
        c.execute("UPDATE sessions SET project='b' WHERE file_id=1")
        self.assertEqual(metric(self.report(project='b'),'requests')['total_observed'],0)
        c.execute("UPDATE sessions SET superseded_by='early' WHERE file_id=1")
        self.assertEqual(metric(self.report(),'requests')['n_sessions'],1)

    def test_first_response_is_by_seq_instead_of_timestamp(self):
        c=self.conn
        session(c,1,'root')
        c.execute('UPDATE turns SET at_ms=?,context_tokens=111 WHERE file_id=1',(DAY+5000,))
        response(c,1,'root',seq=2,at=DAY+100,context=999)
        self.assertEqual(metric(self.report(),'start_context')['mean'],111)

    def test_two_utc_days_with_one_incomplete_tree_member(self):
        c=self.conn
        session(c,1,'root',start=ms('2026-11-13T23:00:00+00:00'))
        session(c,2,'child',parent='root',qualified=False,start=ms('2026-11-14T01:00:00+00:00'))
        c.execute("UPDATE field_presence SET present=0 WHERE file_id=2 AND field='input:cache_creation_input_tokens'")
        p=self.report()
        self.assertEqual(metric(p,'requests')['mean'],2)
        self.assertEqual(metric(p,'output')['mean'],20)
        self.assertEqual(metric(p,'start_context')['mean'],100)
        self.assertIsNone(metric(p,'context_per_request')['mean'])
        self.assertIsNone(metric(p,'cache_write')['mean'])

    def test_optional_thinking_does_not_hide_requests_or_context(self):
        session(self.conn,1,'root')
        p=self.report()
        self.assertEqual(metric(p,'requests')['mean'],1)
        self.assertEqual(metric(p,'context_per_request')['mean'],100)
        self.assertEqual(metric(p,'weighted')['mean'],150)

    def test_no_usage_tree_member_makes_requests_unknown(self):
        c=self.conn
        session(c,1,'root');session(c,2,'child',parent='root',qualified=False,with_response=False)
        c.execute("UPDATE files SET usage_source='none' WHERE file_id=2")
        p=self.report()
        self.assertIsNone(metric(p,'requests')['mean'])
        self.assertEqual(metric(p,'requests')['n_missing'],1)
        self.assertTrue(any(r['reason']=='request_evidence_missing' for r in p['diagnostics']))

    def test_present_zero_codex_cache_write_and_absent_weighting(self):
        session(self.conn,1,'root',harness='codex')
        p=self.report(harness='codex')
        self.assertEqual(metric(p,'cache_write',harness='codex')['mean'],0)
        self.assertEqual(metric(p,'cache_write',harness='codex')['n_observed'],1)
        self.assertIsNone(metric(p,'weighted',harness='codex')['mean'])

    def test_agy_emits_weighting_basis_unestablished_diagnostic(self):
        session(self.conn,1,'root',harness='agy')
        single=self.report(harness='agy')
        self.assertIn({'reason':'weighting_basis_unestablished','harness':'agy','metric':'weighted'},
                      single['diagnostics'])
        combined=self.report()
        self.assertIn({'reason':'weighting_basis_unestablished','harness':'agy','metric':'weighted'},
                      combined['diagnostics'])

    def test_every_harness_without_a_weighting_basis_is_named_in_a_combined_report(self):
        unestablished = {d['harness'] for d in self.report()['diagnostics']
                         if d['reason'] == 'weighting_basis_unestablished'}
        self.assertEqual(unestablished, {'codex', 'agy', 'pi'})

    def test_cohort_measures_recorded_columns_and_explains_absent_columns(self):
        session(self.conn,1,'root',harness='agy',output=12)
        self.conn.execute('DELETE FROM field_presence')
        for field in ('input_tokens','cache_read_tokens','output_tokens'):
            self.conn.execute("INSERT INTO field_presence VALUES(1,'agy','root','2026-11-13','applied:usage',?,1,1)",
                              ('input:'+field,))
        facts=usage_trend.collect(self.conn,start_ms=START,now_ms=NOW,declarations=DECLARATIONS)
        metrics=facts['sessions'][0]['metrics']
        self.assertEqual(metrics['output'],12)
        self.assertEqual(metrics['cache_read'],0)
        self.assertEqual(metrics['start_context'],100)
        self.assertIsNone(metrics['cache_write'])
        reasons={(row['column'],row['reason']) for row in facts['diagnostics'] if 'column' in row}
        self.assertEqual(reasons,{('cache_write_tokens','token_input_not_recorded'),
                                  ('thinking_tokens','token_input_not_recorded')})

    def test_usage_calibration_excludes_unrecorded_thinking_harness(self):
        session(self.conn,1,'recorded',harness='claude-code',output=10)
        session(self.conn,2,'unrecorded',harness='agy',output=20)
        session(self.conn,3,'pi-unrecorded',harness='pi',output=30)
        self.conn.execute('UPDATE turns SET output_text_bytes=80 WHERE file_id IN (1,2,3)')
        facts=usage_trend.collect(self.conn,start_ms=START,now_ms=NOW,declarations=DECLARATIONS)
        self.assertEqual([row[0] for row in facts['calibration']['all']],['claude-code'])

    def test_adjustment_and_unrated_share_use_independent_totals(self):
        c=self.conn
        session(c,1,'a',output=10);session(c,2,'b',output=20)
        session(c,3,'unrated',size=None,output=30)
        r=metric(self.report(),'output')
        self.assertEqual((r['n_sessions'],r['n_rated'],r['mean'],r['median']),(3,2,20,20))
        self.assertAlmostEqual(r['adjusted_mean'],1)
        self.assertEqual((r['total_observed'],r['unrated_observed'],r['unrated_share']),(60,30,0.5))

    def test_eight_session_boundary_uses_true_size_population(self):
        c=self.conn
        for i in range(1,8):session(c,i,f's{i}',output=10)
        session(c,8,'high',complexity='high',start=ms('2026-11-14T06:00:00+00:00'),output=80)
        self.assertAlmostEqual(metric(self.report(),'output',day='2026-11-14')['adjusted_mean'],80/18.75)
        session(c,9,'eighth',output=100)
        r=metric(self.report(),'output',day='2026-11-14')
        self.assertAlmostEqual(r['adjusted_mean'],80/(250/9))
        self.assertEqual(r['fallback_counts']['size'],1)

    def test_zero_baseline_and_empty_buckets_remain_null(self):
        session(self.conn,1,'zero',output=0)
        p=self.report()
        self.assertIsNone(metric(p,'output')['adjusted_mean'])
        self.assertIsNone(metric(p,'output')['unrated_share'])
        empty=metric(p,'output',day='2026-11-02')
        self.assertEqual(empty['n_sessions'],0)
        self.assertIsNone(empty['mean'])

    def test_orphan_and_cycle_are_diagnostics_not_invented_rollups(self):
        c=self.conn
        session(c,1,'root');session(c,2,'orphan',parent='missing',qualified=False)
        session(c,3,'cycle-a',parent='cycle-b',qualified=False)
        session(c,4,'cycle-b',parent='cycle-a',qualified=False)
        p=self.report()
        self.assertEqual(metric(p,'requests')['mean'],1)
        self.assertTrue({'orphan_child','cycle_child'} <= {r['reason'] for r in p['diagnostics']})

    def test_readonly_report_preserves_main_tables_and_read_transaction(self):
        session(self.conn,1,'root')
        before=list(self.conn.iterdump())
        conn=db.open_index_readonly(self.state);self.addCleanup(conn.close)
        with db.read_snapshot(conn):
            p=usage_trend.report(conn,start_ms=START,now_ms=NOW,tz=TZ, declarations=DECLARATIONS)
            self.assertTrue(conn.in_transaction)
        self.assertEqual(metric(p,'requests')['mean'],1)
        self.assertEqual(before,list(self.conn.iterdump()))

    def test_exact_local_midnight_belongs_to_only_the_new_day(self):
        at=ms('2026-11-14T00:00:00-05:00')
        session(self.conn,1,'midnight',start=at)
        p=usage_trend.report(self.conn,start_ms=START,now_ms=at,tz=TZ, declarations=DECLARATIONS)
        self.assertEqual(metric(p,'requests',day='2026-11-13')['n_sessions'],0)
        self.assertEqual(metric(p,'requests',day='2026-11-14')['n_sessions'],1)

    def test_future_events_do_not_qualify_or_contribute_usage(self):
        c=self.conn
        session(c,1,'root')
        response(c,1,'root',seq=2,at=NOW+1000,output=500)
        session(c,2,'future-task')
        c.execute('UPDATE task_events SET at_ms=? WHERE task_id=?',(NOW+1000,'demo-000002'))
        p=self.report()
        self.assertEqual(metric(p,'requests')['n_sessions'],1)
        self.assertEqual(metric(p,'requests')['mean'],1)
        self.assertEqual(metric(p,'output')['mean'],10)

    def test_resume_unknown_versions_and_utc_clipped_buckets(self):
        c=self.conn
        session(c,1,'root')
        c.execute("UPDATE task_events SET kind='resume'")
        c.execute('UPDATE sessions SET harness_version=NULL')
        p=usage_trend.report(c,start_ms=ms('2026-11-02T00:00:00+00:00'),now_ms=NOW,tz=TZ, declarations=DECLARATIONS)
        self.assertTrue(metric(p,'requests',day='2026-11-01')['partial'])
        self.assertEqual(metric(p,'requests')['n_sessions'],1)
        self.assertIn({'harness':'claude-code','day':'2026-11-13','version':None,'sessions':1},p['versions'])

    def test_units_weight_basis_and_rendered_composition_are_explicit(self):
        c=self.conn
        session(c,1,'root');session(c,2,'codex',harness='codex')
        c.execute("INSERT INTO injections VALUES (1,'claude-code','root',0,0,'r1-1',?, 'instructions','/i',20,NULL)",(DAY,))
        p=self.report()
        self.assertEqual(metric(p,'context_per_request')['unit'],'tokens/request')
        self.assertTrue(any(r['reason']=='weighting_basis_unestablished' and r['harness']=='codex' for r in p['diagnostics']))
        self.assertTrue(any(r.get('coefficients',{}).get('cache_write')==1.25 for r in p['diagnostics']))
        text=usage_trend.render(p)
        self.assertIn('Composition',text)
        self.assertIn('/i',text)
        self.assertIn('not_in_sweep',text)
        self.assertIn('Versions',text)

    def test_unobserved_intended_piece_is_not_a_zero_token_estimate(self):
        c=self.conn
        session(c,1,'one',project='a');session(c,2,'two',project='b')
        c.execute("INSERT INTO context_files VALUES ('claude-code','a','project','/never',100,1,'')")
        p=self.report()
        entry=next(r for r in p['composition'] if r['piece']=='/never' and r['day']=='2026-11-13')
        self.assertIsNone(entry['mean'])
        self.assertIsNone(entry['bytes'])
        self.assertIn('not_seen_loading',entry['flags'])

    def test_no_rated_sessions_keep_raw_values_and_unknown_adjustment(self):
        session(self.conn,1,'unrated',size=None)
        r=metric(self.report(),'output')
        self.assertEqual((r['n_observed'],r['n_rated'],r['n_adjusted']),(1,0,0))
        self.assertEqual(r['mean'],10)
        self.assertIsNone(r['adjusted_mean'])

    def test_week_buckets_clip_both_edges_and_include_empty_interior(self):
        session(self.conn,1,'root')
        p=self.report(bucket='week')
        self.assertTrue(metric(p,'requests',day='2026-10-26')['partial'])
        self.assertTrue(metric(p,'requests',day='2026-11-09')['partial'])
        empty=metric(p,'requests',day='2026-11-02')
        self.assertFalse(empty['partial'])
        self.assertEqual(empty['n_sessions'],0)

    def test_composition_recalibrates_for_project_and_window_selection(self):
        c=self.conn
        session(c,1,'one',project='a')
        older=ms('2026-11-12T12:00:00+00:00')
        session(c,2,'two',project='b',start=older)
        c.execute('UPDATE turns SET output_text_bytes=80 WHERE file_id=2')
        c.execute('UPDATE sessions SET end_ms=? WHERE file_id=2',(older+2000,))
        c.execute("INSERT INTO injections VALUES (1,'claude-code','one',0,0,'r1-1',?,'instructions','/i',40,NULL)",(DAY,))
        projected=self.report(project='a')
        get=lambda p:next(r['mean'] for r in p['composition'] if r['piece']=='/i' and r['day']=='2026-11-13')
        self.assertEqual(get(projected),10)
        facts=usage_trend.collect(c,start_ms=START,now_ms=NOW, declarations=DECLARATIONS)
        cut=ms('2026-11-13T00:00:00-05:00')
        narrow=usage_trend.summarize(facts,start_ms=cut,now_ms=NOW,tz=TZ)
        direct=usage_trend.report(c,start_ms=cut,now_ms=NOW,tz=TZ, declarations=DECLARATIONS)
        self.assertEqual(get(narrow),10)
        self.assertEqual(get(narrow),get(direct))

    def test_collected_diagnostics_respect_narrow_time_and_harness_selection(self):
        c=self.conn
        session(c,1,'root')
        session(c,2,'old-orphan',parent='missing',qualified=False,
                start=ms('2026-11-12T12:00:00+00:00'))
        session(c,3,'other-harness-orphan',harness='codex',parent='missing',qualified=False)
        facts=usage_trend.collect(c,start_ms=START,now_ms=NOW, declarations=DECLARATIONS)
        p=usage_trend.summarize(facts,start_ms=ms('2026-11-13T00:00:00-05:00'),
            now_ms=NOW,tz=TZ,harness='claude-code')
        self.assertFalse(any(d['reason']=='orphan_child' for d in p['diagnostics']))

    def test_weighted_proxy_includes_cache_coefficients_without_double_counting(self):
        c=self.conn
        session(c,1,'root',with_response=False)
        response(c,1,'root',context=100,cached=20,write=30,output=10)
        self.assertEqual(metric(self.report(),'weighted')['mean'],139.5)

    def test_command_renderer_includes_usage_composition(self):
        from obs.commands import report
        session(self.conn,1,'root')
        text=report.render(self.report())
        self.assertTrue('Composition' in text,'command renderer loses composition')

    def test_disjoint_live_files_share_root_without_losing_owned_evidence(self):
        c=self.conn
        session(c,1,'root');session(c,2,'root',project='b',start=DAY+1,qualified=False)
        response(c,2,'root',seq=2,rid='r1-1',at=DAY+1000)
        add_skill(c,2,'claude-code','root','r2-1','skill-on-second-file',DAY+1001,'tasks','inferred')
        p=self.report(project='a')
        self.assertEqual(metric(p,'requests')['mean'],2)
        self.assertEqual(metric(p,'output')['mean'],20)
        self.assertEqual(metric(p,'subagents')['mean'],0)
        self.assertEqual(metric(p,'start_context')['mean'],100)
        self.assertEqual(next(s for s in p['skills'] if s['skill']=='tasks')['calls'],1)
        self.assertEqual(metric(self.report(project='b'),'requests')['n_sessions'],0)
        c.execute("UPDATE field_presence SET present=0 WHERE file_id=2 AND field='input:output_tokens'")
        p=self.report()
        self.assertIsNone(metric(p,'output')['mean'])
        self.assertEqual(metric(p,'requests')['mean'],2)

    def test_future_child_is_excluded_before_counts_and_usage_eligibility(self):
        c=self.conn
        session(c,1,'root');session(c,2,'future',start=NOW+1000,parent='root',qualified=False)
        p=self.report()
        self.assertEqual(metric(p,'subagents')['mean'],0)
        self.assertEqual(metric(p,'requests')['mean'],1)
        self.assertEqual(metric(p,'output')['mean'],10)
        self.assertFalse(any(d['reason']=='request_evidence_missing' for d in p['diagnostics']))

    def test_unknown_start_child_needs_in_bound_evidence(self):
        c=self.conn
        session(c,1,'root');session(c,2,'observed',parent='root',qualified=False)
        session(c,3,'unobserved',parent='root',qualified=False,with_response=False)
        c.execute('UPDATE sessions SET start_ms=NULL WHERE file_id IN (2,3)')
        p=self.report()
        self.assertEqual(metric(p,'requests')['mean'],2)
        self.assertEqual(metric(p,'subagents')['mean'],1)

    def test_member_event_reads_never_search_a_source_by_harness_alone(self):
        """Each read of the cohort members' turns, tool calls and skill calls searches the source by
        file or session: bound by harness alone, every member walks all of its harness's rows. The
        reads for sessions of unknown start walk each source once and probe the few sessions, with
        or without the harness term, so they are held only to never searching by harness alone."""
        c=self.conn
        session(c,1,'root');session(c,2,'observed',parent='root',qualified=False)
        add_skill(c,2,'claude-code','observed','r2-1','read',DAY+500,'tasks','inferred')
        c.execute('UPDATE sessions SET start_ms=NULL WHERE file_id=2')
        seen=[]
        c.set_trace_callback(seen.append);self.addCleanup(c.set_trace_callback,None)
        usage_trend.collect(c,start_ms=START,now_ms=NOW, declarations=DECLARATIONS)
        c.set_trace_callback(None)
        reads=[s for s in seen if re.search(r'FROM (turns|tool_calls|skill_calls) t JOIN usage_(members|unknown)',s)]
        joined={pair for s in reads for pair in re.findall(r'FROM (\w+) t JOIN usage_(members|unknown)',s)}
        self.assertEqual(joined,{(source,table) for source in ('turns','tool_calls','skill_calls')
                                 for table in ('members','unknown')})
        for statement in reads:
            plan=[row[3] for row in c.execute('EXPLAIN QUERY PLAN '+statement)]
            searches=[line for line in plan if line.startswith('SEARCH t ')]
            self.assertEqual([line for line in searches if 'file_id=?' not in line and 'session_id=?' not in line],
                             [],statement)
            if 'usage_members' in statement:
                # One search per source the statement reads: a source walked whole is no search.
                self.assertEqual(len(searches),len(re.findall(r'FROM \w+ t JOIN usage_members',statement)),plan)

    def test_missing_member_diagnostics_retain_harness_and_child_identity(self):
        for h,offset in [('claude-code',0),('codex',2)]:
            session(self.conn,offset+1,'root',harness=h,size=None)
            session(self.conn,offset+2,'missing',harness=h,parent='root',qualified=False,with_response=False)
        p=self.report()
        for h in ('claude-code','codex'):
            root=[d for d in p['diagnostics'] if d.get('session')==f'{h}:root']
            self.assertTrue(root)
            self.assertTrue(all(d.get('harness')==h for d in root))
            missing=next(d for d in root if d['reason']=='request_evidence_missing')
            self.assertEqual(missing['missing_members'],[f'{h}:missing'])

    def test_single_outlier_tree_separates_mean_from_median_and_names_top_share(self):
        c=self.conn
        start=ms('2026-11-10T00:00:00-05:00')
        early_day=ms('2026-11-10T12:00:00+00:00')
        late_day=ms('2026-11-12T12:00:00+00:00')
        for i in range(1,4):
            session(c,i,f'early-{i}',start=early_day+i*1000,size='xl',complexity='high',output=10)
        for i in (4,5):
            session(c,i,f'late-{i}',start=late_day+i*1000,size='xl',complexity='high',output=10)
        outlier_sid='01b50000-1111-2222-3333-444444444444'
        outlier_task=session(c,6,outlier_sid,start=late_day+9000,size='xl',complexity='high',output=70)
        for extra in range(1,6):
            tid=f'aaa-{extra:06x}'
            add_task(c,tid,'a')
            c.execute("UPDATE task_records SET size='s',complexity='low' WHERE task_id=?",(tid,))
            add_event(c,tid,0,late_day+9000+extra*100,'resume',f'claude-code:{outlier_sid}')
        # Partial-day spike must stay in window mean only, never in half changes or top_session.
        session(c,7,'partial-spike',start=ms('2026-11-14T11:00:00+00:00'),size='xl',complexity='high',output=9999)
        p=usage_trend.report(c,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
        chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='output')
        self.assertEqual((chg['earlier_span'],chg['later_span']),('2026-11-10..2026-11-11','2026-11-12..2026-11-13'))
        self.assertEqual((chg['n_earlier'],chg['n_later']),(3,3))
        self.assertEqual((chg['earlier_mean'],chg['later_mean']),(10.0,30.0))
        self.assertAlmostEqual(chg['mean_change_pct'],200.0)
        self.assertEqual((chg['earlier_median'],chg['later_median']),(10.0,10.0))
        self.assertAlmostEqual(chg['median_change_pct'],0.0)
        self.assertAlmostEqual(chg['adjusted_mean_change_pct'],200.0)
        self.assertAlmostEqual(chg['adjusted_median_change_pct'],0.0)
        self.assertEqual(chg['top_session'],f'claude-code:{outlier_sid}')
        self.assertEqual(chg['top_tasks'],[outlier_task,*(f'aaa-{i:06x}' for i in range(1,6))])
        self.assertEqual((chg['top_half'],chg['top_value']),('later',70))
        self.assertAlmostEqual(chg['mean_change_ex_top_pct'],0.0)
        self.assertAlmostEqual(chg['top_change_share'],1.0)
        zero_chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='cache_write')
        self.assertEqual((zero_chg['top_session'],zero_chg['top_tasks'],zero_chg['top_half'],zero_chg['top_value']),
                         (None,[],None,None))
        full=usage_trend.render(p)
        self.assertIn('Changes',full)
        self.assertIn(f'claude-code:{outlier_sid}',full)
        self.assertIn(f'{outlier_task}, aaa-000001, aaa-000002 (+3)',full)
        self.assertNotIn('aaa-000005',full)
        compact=usage_trend.render(p,compact=True,width=80)
        self.assertLessEqual(len(compact.splitlines()),24)
        self.assertIn(f'top out: 01b50000 ({outlier_task} +5):',compact)
        out_line=next(line for line in compact.splitlines() if line.startswith('Output '))
        self.assertIn('+200.0%[3]',out_line)
        self.assertIn('+0.0%',out_line)
        self.assertIn('+100.0%',out_line)

    def test_multi_bucket_half_median_is_pooled_not_bucket_averaged(self):
        c=self.conn
        start=ms('2026-11-10T00:00:00-05:00')
        d1=ms('2026-11-10T12:00:00+00:00')
        d2=ms('2026-11-11T12:00:00+00:00')
        d3=ms('2026-11-12T12:00:00+00:00')
        session(c,1,'d1-heavy',start=d1,output=100)
        for i in range(2,5):
            session(c,i,f'd2-{i}',start=d2+i*1000,output=10)
        for i in range(5,9):
            session(c,i,f'd3-{i}',start=d3+i*1000,output=20)
        p=usage_trend.report(c,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
        chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='output')
        # Bucket medians are 100 and 10; pooled 4-session earlier median is 10.0, so 10 -> 20 is +100%.
        self.assertEqual((chg['earlier_median'],chg['later_median']),(10.0,20.0))
        self.assertAlmostEqual(chg['median_change_pct'],100.0)

    def test_earlier_half_outlier_and_zero_median_denominator(self):
        c=self.conn
        start=ms('2026-11-10T00:00:00-05:00')
        early_day=ms('2026-11-10T12:00:00+00:00')
        late_day=ms('2026-11-12T12:00:00+00:00')
        session(c,1,'e1',start=early_day+1000,output=10)
        session(c,2,'e2',start=early_day+2000,output=10)
        session(c,3,'e-outlier',start=early_day+3000,output=100)
        for i in (4,5,6):
            session(c,i,f'l-{i}',start=late_day+i*1000,output=20)
            session(c,10+i,f'child-{i}',parent=f'l-{i}',qualified=False,start=late_day+i*1000+100,output=0)
        p=usage_trend.report(c,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
        out_chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='output')
        self.assertAlmostEqual(out_chg['mean_change_pct'],-50.0)
        self.assertAlmostEqual(out_chg['median_change_pct'],100.0)
        self.assertEqual(out_chg['top_half'],'earlier')
        self.assertEqual(out_chg['top_session'],'claude-code:e-outlier')
        self.assertAlmostEqual(out_chg['mean_change_ex_top_pct'],100.0)
        # All trees: 40 -> 20 (delta -20); without e-outlier: 10 -> 20 (delta +10); share = (-20 - 10)/-20 = 1.5.
        self.assertAlmostEqual(out_chg['top_change_share'],1.5)
        sub_chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='subagents')
        self.assertEqual((sub_chg['earlier_median'],sub_chg['later_median']),(0,1))
        self.assertIsNone(sub_chg['median_change_pct'])
        self.assertIsNone(sub_chg['mean_change_pct'])

    def test_non_dyadic_float_means_avoid_ulp_share_and_uniform_drift(self):
        c=self.conn
        start=ms('2026-11-10T00:00:00-05:00')
        early_day=ms('2026-11-10T12:00:00+00:00')
        late_day=ms('2026-11-12T12:00:00+00:00')
        # Equal rational mean 7/6 min ([60s, 80s] vs [70s, 70s, 70s]) differs by 1 ULP in float64.
        for i,sec in ((1,60),(2,80)):
            session(c,i,f'e-{i}',start=early_day+i*1000)
            c.execute('UPDATE sessions SET active_seconds=? WHERE file_id=?',(sec,i))
        for i in (3,4,5):
            session(c,i,f'l-{i}',start=late_day+i*1000)
            c.execute('UPDATE sessions SET active_seconds=70 WHERE file_id=?',(i,))
        p=usage_trend.report(c,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
        chg=next(r for r in p['changes'] if r['harness']=='claude-code' and r['metric']=='active_min')
        self.assertEqual(chg['mean_change_pct'],0.0)
        self.assertIsNone(chg['top_change_share'])
        active_line=next(l for l in usage_trend.render(p,compact=True,width=80).splitlines() if l.startswith('Active time '))
        self.assertNotIn('999%',active_line)
        # Uniform shift [70s]*3 -> [110s]*3 on codex: leave-one-out must match mean without ULP drift.
        for i in (6,7,8):
            session(c,i,f'ce-{i}',harness='codex',start=early_day+i*1000)
            c.execute('UPDATE sessions SET active_seconds=70 WHERE file_id=?',(i,))
        for i in (9,10,11):
            session(c,i,f'cl-{i}',harness='codex',start=late_day+i*1000)
            c.execute('UPDATE sessions SET active_seconds=110 WHERE file_id=?',(i,))
        p2=usage_trend.report(c,start_ms=start,now_ms=NOW,tz=TZ,harness='codex',declarations=DECLARATIONS)
        chg2=next(r for r in p2['changes'] if r['harness']=='codex' and r['metric']=='active_min')
        self.assertEqual(chg2['top_change_share'],0.0)
        self.assertNotIn('top active:',usage_trend.render(p2,compact=True,width=80))


class FullPresentation(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.conn=open_fixture(Path(tmp.name)/'obs');self.addCleanup(self.conn.close)
        session(self.conn,1,'root',project='a');session(self.conn,2,'codex',harness='codex',project='a')
        self.payload=usage_trend.report(self.conn,start_ms=START,now_ms=NOW,tz=TZ,project='a', declarations=DECLARATIONS)

    def test_header_and_diagnostics_are_readable_rows_not_json(self):
        text=usage_trend.render(self.payload,width=240)
        self.assertNotIn('Window {',text)
        self.assertNotIn('diagnostics [',text)
        lines=text.splitlines()
        self.assertTrue(lines[0].startswith('Usage trend | '))
        self.assertIn('project a | harness all | unresolved_project false',text)
        heading=lines.index('Diagnostics')
        self.assertTrue(lines[heading+1].startswith('harness'))
        self.assertIn('reason',lines[heading+1])
        self.assertIn('weighting_basis_unestablished',text)

    def test_narrow_diagnostics_keep_the_reason_with_its_harness(self):
        text = usage_trend.render(self.payload, width=60)
        diagnostics = text.split("\nDiagnostics\n", 1)[1]
        self.assertIn("codex\n  reason: weighting_basis_unestablished", diagnostics)
        self.assertTrue(all(len(line) <= 60 for line in diagnostics.splitlines()))

    def test_expanded_narrow_header_and_small_deltas(self):
        import copy
        from obs.views.table import display_width

        observed = (0.001, -0.001, 0.0)
        change = self.payload['changes'][0]
        keys = ('mean_change_pct', 'median_change_pct', 'adjusted_mean_change_pct')
        change.update(zip(keys, observed))
        before = copy.deepcopy(self.payload)
        painter = style.Painter(enabled=True, projects={'a': ('#112233', 23)})
        plain = usage_trend.render(self.payload, width=28)
        painted = usage_trend.render(self.payload, width=28, painter=painter)
        for indication in ('+<0.1%', '−<0.1%', '+0.0%'):
            self.assertIn(indication, plain)
        self.assertTrue(all(display_width(line) <= 28 for line in plain.splitlines()))
        self.assertEqual(SGR.sub('', painted), plain)
        self.assertEqual(self.payload, before)

    def test_color_is_decoration_over_identical_plain_layout(self):
        painter=style.Painter(enabled=True,projects={'a':('#112233',23)})
        plain=usage_trend.render(self.payload)
        painted=usage_trend.render(self.payload,painter=painter)
        self.assertEqual(SGR.sub('',painted),plain)
        self.assertEqual(usage_trend.render(self.payload,painter=style.PLAIN),plain)
        for expected in ('\x1b[1mUsage trend\x1b[0m','\x1b[1mComposition\x1b[0m',
                         '\x1b[38;5;23ma\x1b[0m','\x1b[38;5;166mclaude-code\x1b[0m',
                         '\x1b[38;5;32mcodex\x1b[0m','\x1b[2mharness\x1b[0m',
                         '\x1b[38;5;138mweighting_basis_unestablished\x1b[0m'):
            self.assertIn(expected,painted)
