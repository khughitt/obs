from support.harness_metadata import DECLARATIONS
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.commands import report
from obs.evidence import authorship
from obs.index import db
from obs.outcomes import derive
from obs.views import apply
from obs.work import activity
from obs.postmortem import task_profile as profile
from obs.timing import tt_report
from support.dashboard_fixtures import _insert, add_call, add_event, add_turn
from support.postmortem_fixtures import (A, B, P, HOUR, FOREIGN, OWN, REGISTRY, candidate, completed, register,
                                 resolver_env, session, task, window)

MINUTE = 60000
ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('postmortem_calibrate', ROOT/'scripts/postmortem_calibrate.py')
calibration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(calibration)


def fragment(start, end, sid='s', offset=0):
    return {'harness':'codex','session_id':sid,'file_id':1,'start_ms':start,'end_ms':end,
            'start_offset':offset,'end_offset':offset+50,'candidate_ids':[A],'basis':'window',
            'window_refs':[(A,'codex:s',0,0,'window')],
            'source_refs':[{'file_id':1,'start_offset':offset,'end_offset':offset+50}]}


class WindowAudit(unittest.TestCase):
    def window(self,end):
        return {'task_id':A,'session_key':'codex:s','open_ms':0,'close_ms':end,
                'open_note':0,'close_note':2,'basis':'window'}

    def event(self,at,n,kind='note',key='codex:s'):
        return {'task_id':A,'at_ms':at,'note_index':n,'kind':kind,'session_key':key}

    def test_late_note_cannot_hide_the_longest_gap_in_a_closed_window(self):
        d = profile.window_diagnostics([self.window(10*HOUR)],
            [self.event(0,0,'start'),self.event(10*HOUR-MINUTE,1),
             self.event(10*HOUR,2,'close')],[fragment(0,10*HOUR)],12*HOUR,{})[0]
        self.assertEqual(d['hours_since_last_task_event'],1/60)
        self.assertEqual(d['longest_gap']['duration_ms'],10*HOUR-MINUTE)
        self.assertEqual(d['longest_gap']['attributed_hours'],(10*HOUR-MINUTE)/HOUR)
        self.assertEqual(d['last_task_event']['note_index'],1)
        self.assertEqual(d['attributed_hours'],10)

    def test_gap_boundaries_deduplicate_events_and_union_parallel_fragments(self):
        events=[self.event(4*HOUR,3,'close'),self.event(2*HOUR,2),
                self.event(0,0,'start'),self.event(2*HOUR,1)]
        d=profile.window_diagnostics([self.window(4*HOUR)],events,
             [fragment(0,3*HOUR),fragment(HOUR,4*HOUR,'child')],4*HOUR,{})[0]
        self.assertEqual((d['longest_gap']['start_ms'],d['longest_gap']['end_ms']), (0,2*HOUR))
        self.assertEqual(d['longest_gap']['attributed_hours'],2)
        self.assertEqual(d['attributed_hours'],4)
        self.assertEqual(d['last_task_event']['note_index'],2)

    def test_missing_events_and_stamps_stay_explicit(self):
        w=self.window(HOUR)
        d=profile.window_diagnostics([w],[],[fragment(0,HOUR)],HOUR,{})[0]
        self.assertIsNone(d['last_task_event'])
        self.assertIsNone(d['hours_since_last_task_event'])
        self.assertTrue(d['missing_event_evidence'])
        d=profile.window_diagnostics([w],[self.event(0,0,'start',None)],[],HOUR,{})[0]
        self.assertIsNone(d['last_task_event']['session_key'])
        self.assertEqual(d['longest_gap']['attributed_hours'],0)


class Profile(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.conn=db.open_index(self.root/'state')
        self.addCleanup(self.conn.close)
        self.env=resolver_env(self.root)
        completed(self.conn)
        task(self.conn)
        session(self.conn)
        window(self.conn)

    def assemble(self,task_id=A):
        apply.apply_views(self.conn,now_ms=4*HOUR,any_status=True)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            snapshot=activity.load(self.conn)
            activity.resolve_calls(snapshot,self.conn,self.env)
            return profile.assemble(self.conn,task_id,snapshot=snapshot, declarations=DECLARATIONS)

    def tt(self,offset=0,tests=None,exit_code=0):
        if not self.conn.execute('SELECT 1 FROM tt_source').fetchone():
            _insert(self.conn,'tt_source',source_id=1,path='/private-source/credential',
                    parser_version=1,indexed_at_ms=4*HOUR)
        _insert(self.conn,'tt_runs',source_id=1,record_offset=offset,at_ms=1000,
                project='demo',target='test-fast',seconds=2.0,exit_code=exit_code,tests=tests,
                harness='codex',session_key='codex:s')

    def call(self):
        add_turn(self.conn,1,'codex','s','r',1,1200)
        add_call(self.conn,1,'codex','s','r','call',1200,'exec_command')
        _insert(self.conn,'tool_runs',file_id=1,harness='codex',session_id='s',run_id='run',
                call_id='call',start_ms=1200,start_hi_ms=1200,end_lo_ms=8000,end_ms=8000,
                mode='foreground',end_basis='result',role='run',status='completed')

    def test_profile_has_frozen_clock_exhaustive_ids_and_missing_section_availability(self):
        p=self.assemble()
        self.assertEqual((p['schema'],p['method_version'],p['as_of_ms']), (1,2,4*HOUR))
        self.assertEqual(p['task_ids'],[A])
        self.assertEqual(p['metrics']['activity_estimate_hours'],1)
        self.assertEqual(p['responses']['availability'],'unavailable')
        self.assertEqual(p['rounds']['availability'],'unavailable')
        self.assertEqual(p['tests']['availability'],'unavailable')
        self.assertTrue(all(v['availability']=='unavailable' for v in p['optional_studies'].values()))
        self.assertTrue(all(v['owner_tasks'] == [] for v in p['optional_studies'].values()))
        self.assertIn('repeat_by_round: unavailable\n', profile.render(p))
        self.assertIn('index_age_ms',p)

    def test_missing_interval_evidence_is_unavailable_rather_than_a_zero_clock(self):
        self.conn.execute('UPDATE files SET missing_since_ms = 1')
        p=self.assemble()
        self.assertEqual(p['measurement_availability'],'unavailable')
        self.assertIsNone(p['metrics']['activity_estimate_hours'])

    def test_model_tokens_use_existing_response_ownership_and_snapshot_bound(self):
        add_turn(self.conn,1,'codex','s','r1',1,1000,model='m1',context=10,cached=2,output=3)
        add_turn(self.conn,1,'codex','s','r2',2,2000,model='m2',context=20,cached=5,output=7)
        add_turn(self.conn,1,'codex','s','future',3,5*HOUR,output=999)
        self.conn.execute("UPDATE files SET usage_source='record'")
        p=self.assemble()
        r=p['responses']
        self.assertEqual((r['count'],r['context_tokens'],r['cached_tokens'],
                          r['uncached_tokens'],r['output_tokens']), (2,30,7,23,10))
        self.assertEqual({r['model'] for r in r['by_model_stage']},{'m1','m2'})

    def test_token_totals_stay_unmeasured_for_a_counter_the_harness_does_not_record(self):
        from obs.harness import usage
        def owner(harness, response, model, **tokens):
            return {'harness': harness, 'response_id': response, 'task_id': A, 'stage': 'implementing',
                    'model': model, **dict.fromkeys(profile.TOKEN_FIELDS, 0), **tokens}
        evidence = {'turns': [], 'owners': [
            owner('claude-code', 'r1', 'm1', output_tokens=3, thinking_tokens=2, cache_write_tokens=4),
            owner('agy', 'r2', 'other', output_tokens=7)]}
        r = profile._responses(evidence, {A}, set(), usage.absent(DECLARATIONS))
        self.assertEqual((r['count'], r['output_tokens']), (2, 10))
        self.assertEqual((r['thinking_tokens'], r['cache_write_tokens']), (None, None))
        groups = {g['model']: g for g in r['by_model_stage']}
        self.assertEqual((groups['m1']['thinking_tokens'], groups['m1']['cache_write_tokens']), (2, 4))
        self.assertEqual((groups['other']['thinking_tokens'], groups['other']['cache_write_tokens'],
                          groups['other']['output_tokens']), (None, None, 7))

    def test_shared_invocation_is_once_for_parent_and_excluded_from_either_leaf(self):
        task(self.conn,P,process='planned')
        task(self.conn,B,parent=P)
        self.conn.execute('UPDATE task_records SET parent=? WHERE task_id=?',(P,A))
        window(self.conn,B)
        self.call()
        self.tt()
        p=self.assemble(P)
        self.assertEqual(p['tests']['rows'][0]['runs'],1)
        self.assertEqual(p['tests']['coverage']['shared_inside_scope'],1)
        leaf=self.assemble(A)
        self.assertEqual(leaf['tests']['rows'],[])
        self.assertEqual(leaf['tests']['coverage']['shared_outside_scope'],1)

    def test_distinct_tt_log_invocations_in_one_call_are_not_deduplicated_by_call_id(self):
        self.call()
        self.tt(0,tests=None,exit_code=1)
        self.tt(100,tests=0)
        p=self.assemble()
        row=p['tests']['rows'][0]
        self.assertEqual((row['runs'],row['seconds'],row['failures'],
                          row['unknown_test_counts'],row['zero_test_successes']), (2,4,1,1,1))

    def test_partial_tt_source_is_reported_as_partial(self):
        self.call()
        self.tt()
        self.conn.execute('UPDATE tt_source SET partial_tail=1')
        self.assertEqual(self.assemble()['tests']['availability'],'partial')

    def test_exact_tt_owner_outside_the_requested_subtree_stays_outside(self):
        self.conn.execute('DELETE FROM task_events')
        task(self.conn,B)
        window(self.conn,B)
        self.call()
        self.tt()
        p=self.assemble(A)
        self.assertEqual(p['tests']['rows'],[])
        self.assertEqual(p['tests']['coverage']['outside_scope'],1)

    def test_one_snapshot_reuses_the_existing_tt_resolution_across_task_profiles(self):
        task(self.conn,P,process='planned')
        self.conn.execute('UPDATE task_records SET parent=? WHERE task_id=?',(P,A))
        self.call()
        self.tt()
        apply.apply_views(self.conn,now_ms=4*HOUR,any_status=True)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            snapshot=activity.load(self.conn)
            activity.resolve_calls(snapshot,self.conn,self.env)
            with patch.object(tt_report,'resolve',wraps=tt_report.resolve) as resolved:
                first=profile.assemble(self.conn,A,snapshot=snapshot, declarations=DECLARATIONS)
                second=profile.assemble(self.conn,P,snapshot=snapshot, declarations=DECLARATIONS)
                self.assertEqual(resolved.call_count,1)
        self.assertEqual(first['tests']['rows'][0]['runs'],1)
        self.assertEqual(second['tests']['rows'][0]['runs'],1)

    def test_rounds_and_unplaced_review_counts_remain_visible(self):
        _insert(self.conn,'outcome_derivations',derived_at_ms=4*HOUR,
                versions=json.dumps({'tasks':derive.TASKS_VERSION,'authorship':authorship.VERSION,
                                     'claims':authorship.CLAIMS_VERSION}),counts='{}')
        _insert(self.conn,'outcome_rounds',task_id=A,artifact='impl',seq=1,n=1,at_ms=1000,
                verdict='revise',rubric='P',findings='{"P1":1}',evidence='claimed',
                locator=f'task:{A}:note:1',authorship='{}')
        _insert(self.conn,'outcome_unplaced',locator='/private-source/credential',at_ms=1000,reason='missing')
        p=self.assemble()
        self.assertEqual(p['rounds']['availability'],'available')
        self.assertEqual(p['rounds']['rows'][0]['n'],1)
        self.assertEqual(p['rounds']['unplaced_global']['total'],1)
        self.assertNotIn('/private-source',json.dumps(p))

    def test_public_profile_omits_raw_fields_and_bounds_only_examples(self):
        self.call()
        self.tt()
        secret='PRIVATE_PROMPT_COMMAND_CREDENTIAL'
        self.conn.execute('UPDATE turns SET native=?',(json.dumps({'prompt':secret,'command':secret}),))
        self.conn.execute('UPDATE sessions SET cwd=?, worktree=?',(f'/private/{secret}',secret))
        self.conn.execute('UPDATE task_records SET checkout=?, source=?',(f'/private/{secret}',secret))
        p=self.assemble()
        text=json.dumps(p)
        self.assertNotIn(secret,text)
        self.assertNotIn('/private-source',text)
        self.assertNotIn('/t/1.jsonl',text)
        for section in (p['source_anchors'],p['tests']['examples'],p['tool_leads']['examples']):
            self.assertEqual(section['shown'],len(section['rows']))
            self.assertGreaterEqual(section['total'],section['shown'])
            self.assertEqual(section['truncated'],section['shown']<section['total'])

    def test_pretty_profile_exposes_session_tree_and_tool_source_leads(self):
        self.call()
        self.tt()
        self.conn.execute('UPDATE tool_runs SET end_lo_ms=120000, end_ms=120000')
        text=profile.render(self.assemble())
        self.assertIn('codex:s',text)
        self.assertIn('run_id',text)
        self.assertIn('file_id',text)
        self.assertIn('start_offset',text)

    def test_source_examples_are_bounded_while_counts_are_exhaustive(self):
        self.conn.execute('DELETE FROM activity_intervals')
        self.conn.execute('UPDATE sessions SET active_seconds=1500, end_ms=?',(24*HOUR+MINUTE,))
        self.conn.execute('UPDATE files SET size=10000, byte_offset=10000')
        self.conn.execute('DELETE FROM index_runs')
        completed(self.conn,26*HOUR)
        for n in range(25):
            _insert(self.conn,'activity_intervals',file_id=1,harness='codex',session_id='s',
                    start_offset=n*100,end_offset=n*100+50,start_ms=n*HOUR,end_ms=n*HOUR+MINUTE)
        p=self.assemble()
        self.assertEqual((p['source_anchors']['total'],p['source_anchors']['shown']), (25,20))
        self.assertTrue(p['source_anchors']['truncated'])
        self.assertAlmostEqual(p['metrics']['activity_estimate_hours'],25/60)

    def test_profile_requires_task_and_environment(self):
        # Other scope filters are refused by the CLI (test_cli_surface's
        # test_profile_requires_task_and_rejects_other_scope_filters); profile cannot take them.
        self.assertEqual(report.profile(self.conn,A,self.env, declarations=DECLARATIONS)['task']['id'],A)
        with self.assertRaisesRegex(ValueError,'profile requires --task and rejects other scope filters'):
            report.profile(self.conn,None,self.env, declarations=DECLARATIONS)
        with self.assertRaisesRegex(ValueError,'profile requires an env to resolve call targets'):
            report.profile(self.conn,A,None, declarations=DECLARATIONS)

    def test_longest_without_own_call_and_unknown_share(self):
        # setUp's one run: activity from 0 to 60 min at offsets 0..50.
        candidate(self.conn,10,0,tasks=[A])
        candidate(self.conn,20,20*MINUTE)
        candidate(self.conn,30,30*MINUTE,parsed=False)
        candidate(self.conn,40,40*MINUTE,paths=[OWN])
        p=self.assemble()
        w=p['windows'][0]
        self.assertEqual(w['longest_without_own_call_hours'],40/60)
        self.assertEqual(w['unknown_target_share'],.25)
        self.assertEqual(w['off_task_hours'],0)
        self.assertEqual(p['off_task_stretches']['examples']['total'],0)

    def test_registry_change_reresolves_without_reparse(self):
        register(self.root,{'demo':REGISTRY['demo']})
        candidate(self.conn,10,HOUR//2,paths=[FOREIGN])
        stored=self.conn.execute('SELECT * FROM call_candidates').fetchall()
        before=self.assemble()
        self.assertEqual(before['metrics']['off_task_hours'],0)
        register(self.root,REGISTRY)
        after=self.assemble()
        self.assertEqual((after['metrics']['off_task_hours'],after['metrics']['eligible_activity_hours']),(.5,.5))
        self.assertEqual(after['windows'][0]['off_task_hours'],.5)
        self.assertNotEqual(before['registry_fingerprint'],after['registry_fingerprint'])
        stretch=after['off_task_stretches']['examples']['rows'][0]
        self.assertEqual(stretch['open'],{'file_id':1,'record_offset':10,'seq':0,'at_ms':HOUR//2})
        self.assertIsNone(stretch['close'])
        self.assertEqual(stretch['excluded_hours'],.5)
        self.assertEqual(self.conn.execute('SELECT * FROM call_candidates').fetchall(),stored)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM names').fetchone()[0],0)

    def test_stretch_examples_are_bounded_longest_first(self):
        for n in range(7):
            candidate(self.conn,2*n+1,8*n*MINUTE,paths=[FOREIGN])
            candidate(self.conn,2*n+2,(8*n+n+1)*MINUTE,paths=[OWN])
        stretches=self.assemble()['off_task_stretches']
        self.assertEqual((stretches['count'],stretches['examples']['shown'],stretches['examples']['total'],
                          stretches['examples']['truncated']),(7,5,7,True))
        self.assertEqual([r['excluded_hours'] for r in stretches['examples']['rows']],[n/60 for n in (7,6,5,4,3)])
        self.assertEqual(set(stretches['examples']['rows'][0]['open']),{'file_id','record_offset','seq','at_ms'})

    def test_stretches_list_only_time_removed_from_the_task(self):
        # One session runs B's window first, then A's: B's own calls are foreign to A.
        self.conn.execute('DELETE FROM task_events')
        self.conn.execute('DELETE FROM activity_intervals')
        self.conn.execute('UPDATE sessions SET active_seconds=7200, end_ms=?',(2*HOUR,))
        _insert(self.conn,'activity_intervals',file_id=1,harness='codex',session_id='s',
                start_offset=0,end_offset=50,start_ms=0,end_ms=2*HOUR)
        task(self.conn,B)
        window(self.conn,B,start=0,end=HOUR)
        window(self.conn,A,start=HOUR)
        candidate(self.conn,10,10*MINUTE,tasks=[B])
        candidate(self.conn,30,60*MINUTE,tasks=[A])
        # A real stretch inside A's window.
        candidate(self.conn,35,70*MINUTE,paths=[FOREIGN])
        candidate(self.conn,40,80*MINUTE,paths=[OWN])
        p=self.assemble()
        stretches=p['off_task_stretches']
        self.assertEqual((stretches['count'],stretches['examples']['total']),(1,1))
        row=stretches['examples']['rows'][0]
        self.assertEqual((row['open']['record_offset'],row['close']['record_offset']),(35,40))
        self.assertEqual(row['excluded_hours'],10/60)
        self.assertEqual(p['metrics']['off_task_hours'],10/60)

    def test_empty_window_is_marked_and_visible(self):
        # The task's next window, in a session with no recorded activity.
        session(self.conn,2,'quiet',spans=())
        window(self.conn,A,'codex:quiet',start=2*HOUR)
        p=self.assemble()
        windows={w['session_key']:w for w in p['windows']}
        quiet,active=windows['codex:quiet'],windows['codex:s']
        self.assertEqual((quiet['empty'],quiet['attributed_hours'],quiet['source_anchors']['total']),(True,0,0))
        self.assertIsNone(quiet['unknown_target_share'])
        self.assertIn('longest_gap',quiet)
        self.assertIsNotNone(quiet['last_task_event'])
        self.assertFalse(active['empty'])
        self.assertTrue(calibration.diagnostic_visible(p))

    def test_stale_task_evidence_is_not_labelled_fully_available(self):
        self.conn.execute('UPDATE task_records SET evidence_version=5')
        p=self.assemble()
        self.assertEqual(p['measurement_availability'],'partial')
        self.assertIn(A,p['coverage']['blocked_task_ids'])

    def test_missing_and_noncanonical_task_ids_fail(self):
        for task_id in ['demo-ffffff',"demo-00000a' OR 1=1 --"]:
            with self.assertRaises(ValueError):
                self.assemble(task_id)
