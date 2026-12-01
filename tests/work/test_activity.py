from support.harness_metadata import DECLARATIONS
import json
import tempfile
import unittest
from pathlib import Path

from obs.evidence import call_targets
from obs.index import db
from obs.views import apply
from obs import intervals
from obs.work import activity
from support.dashboard_fixtures import _insert, add_call, add_event, add_session, add_turn
from support.postmortem_fixtures import (A, B, P, HOUR, FOREIGN, OWN, candidate, completed, resolver_env,
                                 session, task, window)


class Activity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name)/'state')
        self.addCleanup(self.conn.close)
        self.env = resolver_env(Path(tmp.name))
        completed(self.conn)

    def attributed(self, as_of=None):
        apply.apply_views(self.conn)
        snapshot = activity.load(self.conn)
        return snapshot, activity.attribute(snapshot, as_of_ms=as_of)

    def scoped(self, task_id=A):
        snapshot, attributed = self.attributed()
        activity.resolve_calls(snapshot, self.conn, self.env)
        fragments, stretches = activity.scope_fragments(snapshot, attributed['fragments'], task_id)
        return snapshot, fragments, stretches

    def test_off_task_fragments_leave_eligible_and_ordinary(self):
        task(self.conn)
        session(self.conn, spans=((0, 2*HOUR),))
        window(self.conn)
        candidate(self.conn, 10, HOUR//2, paths=[FOREIGN])
        candidate(self.conn, 20, HOUR, paths=[OWN])
        _, fragments, stretches = self.scoped()
        m = activity.measure(fragments, {A})
        self.assertEqual((m['activity_estimate_hours'], m['ordinary_activity_hours'],
                          m['eligible_activity_hours'], m['off_task_hours'],
                          m['continuation_only_hours']), (2, 1.5, 1.5, .5, 0))
        self.assertEqual(stretches['codex:s']['parts'], [(HOUR//2, HOUR)])

    def test_backward_stretch_keeps_own_activity_in_the_later_run(self):
        # The backward gap ends the first run at 90 s and starts a second at 30 s.
        task(self.conn)
        session(self.conn, spans=((0, 90_000), (30_000, 120_000)))
        window(self.conn)
        candidate(self.conn, 10, 60_000, paths=[FOREIGN])
        candidate(self.conn, 40, 90_000)
        candidate(self.conn, 100, 30_000, paths=[OWN])
        _, fragments, _ = self.scoped()
        self.assertEqual([(f['start_offset'], f['start_ms'], f['end_ms']) for f in fragments if f.get('off_task')],
                         [(0, 60_000, 90_000)])
        later = [(f['start_ms'], f['end_ms']) for f in activity.eligible_fragments(fragments, {A})
                 if f['start_offset'] == 100]
        self.assertEqual(intervals.union(later), [(30_000, 120_000)])
        m = activity.measure(fragments, {A})
        self.assertEqual((m['off_task_hours'], m['eligible_activity_hours']), (30/3600, 120/3600))

    def test_non_primary_copy_rows_are_ignored(self):
        task(self.conn)
        session(self.conn)
        session(self.conn, 2, 's')
        window(self.conn)
        candidate(self.conn, 10, HOUR//2, file_id=2, paths=[FOREIGN])
        snapshot, fragments, _ = self.scoped()
        self.assertEqual(snapshot['calls'], {'codex:s': []})
        self.assertEqual({r['file_id'] for r in snapshot['runs']['codex:s']}, {1})
        m = activity.measure(fragments, {A})
        self.assertEqual((m['eligible_activity_hours'], m['off_task_hours']), (1, 0))

    def test_frozen_answers_replace_the_resolver(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        candidate(self.conn, 10, HOUR//2, paths=[FOREIGN])
        snapshot, attributed = self.attributed()
        # No `tasks` on PATH: a resolver run would fail.
        env = {**self.env, 'PATH': '/nonexistent'}
        answer = {'input': FOREIGN, 'kind': 'path', 'status': 'resolved', 'prefix': 'ops', 'root': '/w/ops',
                  'via': 'root', 'location': '/w/ops', 'relpath': 'bin/capture'}
        activity.resolve_calls(snapshot, self.conn, env, frozen={FOREIGN: answer}, fingerprint='f'*64)
        self.assertEqual(snapshot['resolutions'], {FOREIGN: answer})
        # The snapshot carries the frozen map's fingerprint, not the live registry's.
        self.assertEqual(snapshot['registry_fingerprint'], 'f'*64)
        fragments, _ = activity.scope_fragments(snapshot, attributed['fragments'], A)
        self.assertEqual(activity.measure(fragments, {A})['off_task_hours'], .5)
        with self.assertRaisesRegex(ValueError, 'unresolvable'):
            activity.resolve_calls(snapshot, self.conn, env)

    def test_frozen_answers_and_their_fingerprint_go_together(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        snapshot, _ = self.attributed()
        for kwargs in ({'frozen': {}}, {'fingerprint': 'f'*64}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'together'):
                activity.resolve_calls(snapshot, self.conn, self.env, **kwargs)
        self.assertNotIn('resolutions', snapshot)

    def test_stale_extractor_makes_session_unavailable(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        stale = ','.join(v for v in db.extractor_stamp('codex').split(',') if v != call_targets.VERSION)
        self.conn.execute('UPDATE files SET extractors = ?', (stale,))
        _, attr = self.attributed()
        self.assertIn(A, attr['coverage']['blocked_task_ids'])
        self.assertIn('call_targets_unavailable', attr['coverage']['unavailable_sessions'][0]['reasons'])
        self.assertEqual(attr['fragments'], [])

    def test_parallel_native_sessions_union_once_and_sum_agent_hours(self):
        task(self.conn)
        session(self.conn)
        session(self.conn, 2, 'child', parent='s')
        window(self.conn)
        snap, attributed = self.attributed()
        m = activity.measure(attributed['fragments'], {A})
        self.assertEqual((m['activity_estimate_hours'], m['agent_hours']), (1, 2))
        self.assertEqual(m['eligible_activity_hours'], 1)
        self.assertEqual(len(m['per_session']), 2)
        self.assertEqual(snap['as_of_ms'], 4*HOUR)

    def test_cutoff_and_coverage_split_source_fragments_before_union(self):
        task(self.conn, P, process='planned')
        task(self.conn, A, parent=P)
        task(self.conn, B, parent=P)
        session(self.conn, 1, 'a', ((0, 3*HOUR),))
        session(self.conn, 2, 'b', ((HOUR, 3*HOUR),))
        window(self.conn, A, 'codex:a')
        window(self.conn, B, 'codex:b')
        _, attr = self.attributed()
        coverage = {'covered_task_ids': [A], 'activation_cutoff_ms': 0, 'as_of_ms': 2*HOUR}
        # B still contributes its simultaneous hour while A is covered.
        self.assertEqual(activity.eligible_intervals(attr['fragments'], {P,A,B},
                         cutoff_ms=HOUR, coverages=[coverage]), [(HOUR, 3*HOUR)])
        self.assertEqual(activity.eligible_intervals(attr['fragments'], {A},
                         cutoff_ms=HOUR, coverages=[coverage]), [(2*HOUR, 3*HOUR)])

    def test_shared_siblings_belong_once_to_parent_and_not_either_leaf(self):
        task(self.conn, P, process='planned')
        task(self.conn, A, parent=P)
        task(self.conn, B, parent=P)
        session(self.conn)
        window(self.conn, A)
        window(self.conn, B)
        _, attr = self.attributed()
        self.assertEqual(attr['fragments'][0]['candidate_ids'], [A, B])
        self.assertEqual(activity.measure(attr['fragments'], {A})['ordinary_activity_hours'], 0)
        self.assertEqual(activity.measure(attr['fragments'], {P,A,B})['ordinary_activity_hours'], 1)
        # A mask naming only one sharer cannot cover shared work.
        mask = {'covered_task_ids': [A], 'activation_cutoff_ms': 0, 'as_of_ms': HOUR}
        self.assertEqual(activity.eligible_intervals(attr['fragments'], {P,A,B},
                         coverages=[mask]), [(0,HOUR)])

    def test_an_outside_sharer_does_not_become_exclusive_work(self):
        task(self.conn, A)
        task(self.conn, B)
        session(self.conn)
        window(self.conn, A)
        window(self.conn, B)
        _, attr = self.attributed()
        m = activity.measure(attr['fragments'], {A})
        self.assertEqual(m['activity_estimate_hours'], 0)
        self.assertEqual(m['shared_outside_scope_hours'], 1)

    def test_latest_open_chain_and_close_boundaries(self):
        task(self.conn, P, process='planned')
        task(self.conn, A, parent=P)
        session(self.conn, spans=((0, 4*HOUR),))
        window(self.conn, P, start=0)
        window(self.conn, A, start=HOUR, end=3*HOUR)
        window(self.conn, P, start=2*HOUR, kind='resume')
        _, attr = self.attributed()
        self.assertEqual([(f['start_ms'],f['end_ms'],f['candidate_ids'])
                          for f in attr['fragments']],
                         [(0,HOUR,[P]), (HOUR,2*HOUR,[A]),
                          (2*HOUR,3*HOUR,[P]), (3*HOUR,4*HOUR,[P])])

    def test_chain_tie_uses_task_id_then_note_index(self):
        task(self.conn, P, process='planned')
        task(self.conn, A, parent=P)
        session(self.conn)
        window(self.conn, A)
        window(self.conn, P)
        _, attr = self.attributed()
        self.assertEqual(attr['fragments'][0]['candidate_ids'], [P])

    def test_nearest_intermediate_window_beats_later_root_resume_on_grandchild(self):
        task(self.conn, P, process='planned')
        task(self.conn, A, parent=P)
        session(self.conn, 1, 'root', ())
        session(self.conn, 2, 'child', (), parent='root')
        session(self.conn, 3, 'grand', ((0,3*HOUR),), parent='child')
        window(self.conn, P, 'codex:root')
        window(self.conn, A, 'codex:child', HOUR)
        window(self.conn, P, 'codex:root', 2*HOUR, kind='resume')
        _, attr = self.attributed()
        grand = [f for f in attr['fragments'] if f['session_id']=='grand']
        self.assertEqual([(f['start_ms'], f['end_ms'], f['candidate_ids']) for f in grand],
                         [(0,HOUR,[P]), (HOUR,2*HOUR,[A]), (2*HOUR,3*HOUR,[A])])

    def test_continuation_is_visible_but_never_increases_eligible_clock(self):
        task(self.conn)
        session(self.conn, spans=((0,3*HOUR),))
        window(self.conn)
        add_event(self.conn, A, 1, HOUR, 'park', 'codex:s')
        add_event(self.conn, A, 2, 2*HOUR, 'note')
        _, attr = self.attributed()
        m = activity.measure(attr['fragments'], {A})
        self.assertEqual((m['activity_estimate_hours'],m['ordinary_activity_hours'],
                          m['continuation_only_hours'],m['eligible_activity_hours']), (2,1,1,1))

    def test_repeated_parks_do_not_enumerate_all_later_transitions(self):
        task(self.conn)
        for i in range(300):
            add_event(self.conn, A, i * 3, i * 3, 'resume', 'codex:s')
            add_event(self.conn, A, i * 3 + 1, i * 3 + 1, 'park', 'codex:s')
            add_event(self.conn, A, i * 3 + 2, i * 3 + 2, 'note')
        apply.apply_views(self.conn)
        thousands = 0

        def count_steps():
            nonlocal thousands
            thousands += 1
            return 0

        self.conn.set_progress_handler(count_steps, 1000)
        try:
            rows = self.conn.execute("SELECT open_ms, close_ms FROM task_windows "
                                     "WHERE basis = 'continuation' ORDER BY open_ms").fetchall()
        finally:
            self.conn.set_progress_handler(None, 0)
        self.assertEqual(rows, [(i * 3 + 1, i * 3 + 2) for i in range(300)])
        self.assertLess(thousands, 500)

    def test_ordinary_precedes_continuation_at_the_same_distance(self):
        task(self.conn, A)
        task(self.conn, B)
        session(self.conn, spans=((0,4*HOUR),))
        window(self.conn, A)
        add_event(self.conn, A, 1, HOUR, 'park', 'codex:s')
        add_event(self.conn, A, 2, 3*HOUR, 'note')
        window(self.conn, B, start=HOUR//2)
        _, attr = self.attributed()
        self.assertEqual(activity.measure(attr['fragments'], {B})['ordinary_activity_hours'], 3)

    def test_snapshot_as_of_never_extends_to_live_clock(self):
        task(self.conn)
        session(self.conn, spans=((0,8*HOUR),))
        window(self.conn)
        snap, attr = self.attributed(2*HOUR)
        self.assertEqual(activity.measure(attr['fragments'], {A})['activity_estimate_hours'], 2)
        self.assertEqual(activity.measure(activity.attribute(snap,9*HOUR)['fragments'],
                                          {A})['activity_estimate_hours'], 4)

    def test_backward_run_overlap_is_unioned_within_a_native_session(self):
        task(self.conn)
        session(self.conn, spans=((0,HOUR),(HOUR//2,2*HOUR)))
        window(self.conn)
        _, attr = self.attributed()
        m = activity.measure(attr['fragments'], {A})
        self.assertEqual((m['activity_estimate_hours'],m['agent_hours']), (2,2))

    def test_agreeing_native_copies_choose_one_whole_source(self):
        task(self.conn)
        session(self.conn)
        session(self.conn, 2, 's')
        window(self.conn)
        snap, attr = self.attributed()
        self.assertEqual(len(snap['sessions']), 1)
        self.assertEqual({f['file_id'] for f in attr['fragments']}, {1})
        self.assertEqual(activity.measure(attr['fragments'],{A})['agent_hours'], 1)

    def inherited_source(self):
        session(self.conn)
        add_session(self.conn,1,'codex','child','demo',0,0,parent='s',subagent=1,
                    active_seconds=0)
        self.conn.execute('UPDATE files SET parser_state = ?',
                          (json.dumps({'identity':{'thread_id':'child','ancestors':['s'],
                                                   'conflicts':[]}}),))

    def test_ancestry_copy_alone_does_not_claim_a_complete_parent_history(self):
        task(self.conn)
        self.inherited_source()
        window(self.conn)
        _, attr = self.attributed()
        self.assertIn(A, attr['coverage']['blocked_task_ids'])
        self.assertIn('native_primary_source_missing', {d['kind'] for d in attr['diagnostics']})

    def test_agreeing_ancestry_copy_uses_the_complete_native_primary_source(self):
        task(self.conn)
        self.inherited_source()
        session(self.conn,2,'s')
        window(self.conn)
        snap, attr = self.attributed()
        self.assertEqual(snap['sessions']['codex:s']['file_id'],2)
        self.assertEqual({f['file_id'] for f in attr['fragments']},{2})
        self.assertEqual(attr['coverage']['blocked_task_ids'],[])

    def test_conflicting_native_copies_and_parents_block_the_component(self):
        for change in ('intervals','parent'):
            with self.subTest(change=change):
                self.conn.execute('DELETE FROM activity_intervals')
                self.conn.execute('DELETE FROM sessions')
                self.conn.execute('DELETE FROM files')
                self.conn.execute('DELETE FROM task_events')
                self.conn.execute('DELETE FROM task_records')
                task(self.conn)
                session(self.conn)
                session(self.conn, 2, 's', ((0,2*HOUR),) if change=='intervals' else ((0,HOUR),),
                        parent='other' if change=='parent' else None)
                window(self.conn)
                _, attr = self.attributed()
                self.assertIn(A, attr['coverage']['blocked_task_ids'])
                self.assertEqual(attr['fragments'], [])

    def test_superseded_native_history_is_excluded_from_copy_checks(self):
        task(self.conn)
        session(self.conn)
        session(self.conn, 2, 'copy', superseded_by='s')
        add_turn(self.conn,1,'codex','s','r',1,1)
        add_turn(self.conn,2,'codex','copy','r',1,1)
        window(self.conn)
        _, attr = self.attributed()
        self.assertNotIn(A, attr['coverage']['blocked_task_ids'])
        self.assertEqual(activity.measure(attr['fragments'],{A})['agent_hours'], 1)

    def test_moved_missing_copy_superseded_leaves_live_copy_available(self):
        task(self.conn)
        session(self.conn, 1, 's', harness='claude-code')
        session(self.conn, 2, 's', harness='claude-code')
        self.conn.execute('UPDATE files SET missing_since_ms = 50 WHERE file_id = 1')
        add_turn(self.conn, 1, 'claude-code', 's', 'r1', 1, 1)
        add_turn(self.conn, 2, 'claude-code', 's', 'r1', 1, 1)
        window(self.conn, A, 'claude-code:s')
        db.supersede_sessions(self.conn)
        snap, attr = self.attributed()
        self.assertEqual(attr['coverage']['blocked_task_ids'], [])
        self.assertEqual(attr['coverage']['unavailable_sessions'], [])
        self.assertEqual(snap['sessions']['claude-code:s']['file_id'], 2)
        self.assertEqual(activity.measure(attr['fragments'], {A})['agent_hours'], 1)

    def test_cross_session_response_and_call_copies_block_connected_components(self):
        task(self.conn)
        session(self.conn)
        session(self.conn,2,'other')
        window(self.conn)
        add_turn(self.conn,1,'codex','s','same',1,1)
        add_turn(self.conn,2,'codex','other','same',1,1)
        add_call(self.conn,1,'codex','s','same','call',1)
        add_call(self.conn,2,'codex','other','same','call',1)
        _, attr = self.attributed()
        self.assertIn(A, attr['coverage']['blocked_task_ids'])
        kinds = {d['kind'] for d in attr['diagnostics']}
        self.assertIn('copied_response_id', kinds)
        self.assertIn('copied_call_id', kinds)

    def test_old_missing_and_unstable_sources_are_unavailable_not_ready_zeroes(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        for column,value in [('indexed_schema',15),('missing_since_ms',1),('span_stable',0),
                             ('extractors','old'),('extractors','activity-runs-v1'),('partial_tail',1),
                             ('parser_state',json.dumps({'identity':{'thread_id':'elsewhere',
                                                                  'ancestors':[], 'conflicts':[]}}))]:
            with self.subTest(column=column):
                self.conn.execute('SAVEPOINT condition')
                self.conn.execute(f'UPDATE files SET {column} = ?', (value,))
                _, attr = self.attributed()
                self.assertIn(A, attr['coverage']['blocked_task_ids'])
                self.assertEqual(attr['coverage']['available_sessions'], 0)
                self.assertTrue(attr['coverage']['unavailable_sessions'])
                self.conn.execute('ROLLBACK TO condition')
                self.conn.execute('RELEASE condition')

    def test_zero_activity_with_current_extraction_is_available(self):
        task(self.conn)
        session(self.conn,spans=())
        window(self.conn)
        _, attr = self.attributed()
        self.assertEqual(attr['coverage']['available_sessions'], 1)
        self.assertEqual(attr['coverage']['blocked_task_ids'], [])
        self.assertEqual(activity.measure(attr['fragments'],{A})['activity_estimate_hours'], 0)

    def test_session_and_task_cycles_and_missing_roots_are_explicit(self):
        task(self.conn, A, parent=B)
        task(self.conn, B, parent=A)
        session(self.conn,1,'s',parent='t')
        session(self.conn,2,'t',parent='s')
        window(self.conn)
        _, attr = self.attributed()
        self.assertEqual(set(attr['coverage']['blocked_task_ids']), {A,B})
        self.assertIn('session_parent_cycle', {d['kind'] for d in attr['diagnostics']})
        self.assertIn('task_parent_cycle', {d['kind'] for d in attr['diagnostics']})
        self.assertEqual(activity.descendants(activity.load(self.conn)['tasks'],A),{A,B})

    def test_unrecorded_window_root_blocks_its_task(self):
        task(self.conn)
        window(self.conn)
        _, attr = self.attributed()
        self.assertIn(A, attr['coverage']['blocked_task_ids'])
        self.assertIn('window_session_missing', {d['kind'] for d in attr['diagnostics']})

    def test_cross_harness_unclaimed_child_is_globally_unassigned(self):
        task(self.conn, P, process='planned')
        task(self.conn,A,parent=P)
        session(self.conn,1,'root',harness='claude-code')
        session(self.conn,2,'child',harness='codex')
        window(self.conn,P,'claude-code:root')
        snap, attr = self.attributed()
        self.assertEqual(activity.measure(attr['fragments'],{P,A})['agent_hours'],1)
        child=[f for f in attr['fragments'] if f['harness']=='codex']
        self.assertEqual(child[0]['candidate_ids'],[])
        window(self.conn,A,'codex:child')
        _, attr = self.attributed()
        self.assertEqual(activity.measure(attr['fragments'],{P,A})['agent_hours'],2)

    def test_latest_incomplete_run_cannot_borrow_an_older_success(self):
        self.conn.execute('INSERT INTO index_runs VALUES (?, NULL, 0)',(5*HOUR,))
        apply.apply_views(self.conn)
        with self.assertRaisesRegex(ValueError,'complete'):
            activity.load(self.conn)
        self.conn.execute('DELETE FROM index_runs')
        with self.assertRaisesRegex(ValueError,'complete'):
            activity.load(self.conn)

    def test_interval_attribution_leaves_response_cost_and_outcome_evidence_unchanged(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        add_turn(self.conn,1,'codex','s','r',1,1)
        apply.apply_views(self.conn)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            before=self.conn.execute('SELECT * FROM turn_owners').fetchall()
            outcomes=self.conn.execute('SELECT * FROM outcome_rounds').fetchall()
            attr=activity.attribute(activity.load(self.conn))
            self.assertTrue(attr['fragments'])
            self.assertEqual(self.conn.execute('SELECT * FROM turn_owners').fetchall(),before)
            self.assertEqual(self.conn.execute('SELECT * FROM outcome_rounds').fetchall(),outcomes)
