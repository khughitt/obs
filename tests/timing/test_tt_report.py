from support.harness_metadata import DECLARATIONS
from pathlib import Path
import copy
import json
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs.reports import runner
from obs.timing import tt_report
from obs.timing import tt_runs
from obs.views import apply
from timing.test_tt_runs import skipped, wrapper
from support.dashboard_fixtures import (_insert, add_file, add_session, add_turn, add_call,
                                add_task, add_event)



def run(at=1000, seconds=2.0, root='controller', harness='claude-code', offset=0):
    return {'source_id': 1, 'record_offset': offset, 'at_ms': at, 'seconds': seconds,
            'harness': harness, 'session_key': f'{harness}:{root}', 'project': 'demo',
            'target': 'test-fast', 'exit_code': 0, 'tests': None}


class ResolveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / 'state')
        self.addCleanup(self.conn.close)
        for fid, sid, parent in ((1, 'controller', None), (2, 'agent-child', 'controller'),
                                 (3, 'grandchild', 'agent-child'), (4, 'unrelated', None)):
            add_file(self.conn, fid, 'claude-code')
            add_session(self.conn, fid, 'claude-code', sid, 'demo', 0, 10000,
                        parent=parent, subagent=bool(parent), model=sid)
        add_file(self.conn, 5, 'codex')
        add_session(self.conn, 5, 'codex', 'code', 'demo', 0, 10000)
        add_task(self.conn, 'demo-000001', 'demo')
        add_event(self.conn, 'demo-000001', 0, 0, 'start', key='claude-code:controller')

    def call(self, sid='agent-child', cid='call', rid='response', model='child-model',
             a=1200, b=8000, mode='foreground', tool='Bash', fid=2, h='claude-code',
             exact=True, commands=False, make_turn=True):
        if make_turn and rid:
            add_turn(self.conn, fid, h, sid, rid, 1, a, model=model)
        add_call(self.conn, fid, h, sid, rid, cid, a, tool)
        if commands:
            _insert(self.conn, 'tool_commands', file_id=fid, harness=h, session_id=sid,
                    command_id=cid + '#command', call_id=cid, start_ms=a, end_ms=b,
                    timing='exact' if exact else 'bounds', source='item', attribution='call_id')
        else:
            _insert(self.conn, 'tool_runs', file_id=fid, harness=h, session_id=sid,
                    run_id=cid, call_id=cid, start_ms=a, start_hi_ms=a if exact else a+100,
                    end_lo_ms=b if exact else a+500, end_ms=b, mode=mode,
                    end_basis='result', role='run', status='completed')

    def resolve(self, *rows):
        apply.apply_views(self.conn)
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        try:
            return tt_report.resolve(self.conn, list(rows) or [run()], declarations=DECLARATIONS)
        finally:
            apply.thaw_turn_owners(self.conn)

    def test_shell_filter_uses_declared_tool_kinds(self):
        self.call(tool='ExampleShell')
        data = copy.deepcopy(DECLARATIONS)
        data['claude-code']['tool_kinds']['ExampleShell'] = 'shell'
        apply.apply_views(self.conn)
        with apply.frozen_turn_owners(self.conn, declarations=data):
            self.assertEqual(tt_report.resolve(self.conn, [run()], declarations=data)[0]['call_match'], 'unique')
            data['claude-code']['tool_kinds']['ExampleShell'] = 'file_read'
            self.assertEqual(tt_report.resolve(self.conn, [run()], declarations=data)[0]['call_match'], 'unmatched')

    def test_whole_interval_has_no_end_slack(self):
        self.assertTrue(tt_report.contains(1000, 2, 1200, 3200))
        self.assertFalse(tt_report.contains(1000, 2, 1900, 3100))
        self.assertFalse(tt_report.contains(1000, 0, 2000, 4000))
        self.assertTrue(tt_report.contains(1000, 0, 1000, 1000))

    def test_controller_key_gets_child_response_model_and_owner(self):
        self.call()
        [row] = self.resolve()
        self.assertEqual((row['call_match'], row['executing_session'], row['model'],
                          row['task_id'], row['task_state'], row['basis']),
                         ('unique', 'agent-child', 'child-model', 'demo-000001', 'owned', 'exact'))

    def test_grandchild_model_has_only_existing_one_level_task_inheritance(self):
        self.call(sid='grandchild', fid=3)
        [row] = self.resolve()
        self.assertEqual((row['model'], row['task_state']), ('child-model', 'unassigned'))
        add_event(self.conn, 'demo-000001', 1, 0, 'resume', key='claude-code:agent-child')
        self.assertEqual(self.resolve()[0]['task_state'], 'owned')

    def test_distinct_calls_remain_ambiguous_even_if_the_models_match(self):
        self.call(mode='background')
        self.call(sid='controller', fid=1, cid='second', rid='second-response')
        [row] = self.resolve()
        self.assertEqual((row['call_match'], row['candidate_count'], row['model'], row['task_state']),
                         ('ambiguous', 2, None, 'unresolved'))
        self.assertEqual(row['candidate_modes'], ['background', 'foreground'])

    def test_missing_root_and_outside_tree_cannot_borrow_a_call(self):
        self.call(sid='unrelated', fid=4)
        self.assertEqual(self.resolve()[0]['call_match'], 'unmatched')
        self.call()
        self.assertEqual(self.resolve(run(root='missing'))[0]['call_match'], 'unmatched')
        self.assertEqual(self.resolve(run(root='grandchild'))[0]['call_match'], 'unmatched')

    def test_duplicate_copies_and_envelopes_are_one_call(self):
        self.call()
        add_file(self.conn, 6, 'claude-code')
        add_call(self.conn, 6, 'claude-code', 'agent-child', 'response', 'call', 1200)
        _insert(self.conn, 'tool_runs', file_id=6, harness='claude-code', session_id='agent-child',
                run_id='call', call_id='call', start_ms=1200, start_hi_ms=1200,
                end_lo_ms=8000, end_ms=8000, mode='foreground', end_basis='result',
                role='run', status='completed')
        self.assertEqual(self.resolve()[0]['candidate_count'], 1)

    def test_missing_or_conflicting_response_does_not_guess_model(self):
        self.call(make_turn=False)
        [row] = self.resolve()
        self.assertFalse(row['response_known'])
        self.assertEqual((row['model'], row['task_state']), (None, 'unresolved'))
        add_turn(self.conn, 1, 'claude-code', 'controller', 'response', 1, 1200,
                 model='controller-model')
        self.assertEqual(self.resolve()[0]['task_state'], 'unresolved')

    def test_null_model_can_still_have_an_owner(self):
        self.call(model=None)
        [row] = self.resolve()
        self.assertTrue(row['response_known'])
        self.assertEqual((row['model'], row['task_state']), (None, 'owned'))

    def test_background_completion_and_open_envelopes(self):
        self.call(b=None, mode='background')
        self.assertEqual(self.resolve()[0]['call_match'], 'unmatched')
        self.conn.execute('UPDATE tool_runs SET end_lo_ms=9000,end_ms=9000')
        self.assertEqual(self.resolve()[0]['call_match'], 'unique')

    def test_response_owner_survives_a_later_lifecycle_boundary(self):
        self.call()
        add_event(self.conn, 'demo-000001', 1, 1500, 'park', key='claude-code:controller')
        add_task(self.conn, 'demo-000002', 'demo')
        add_event(self.conn, 'demo-000002', 0, 1500, 'start', key='claude-code:controller')
        self.assertEqual(self.resolve(run(at=2000))[0]['task_id'], 'demo-000001')

    def test_shared_response_is_not_charged_to_each_task(self):
        self.call(sid='controller', fid=1)
        add_task(self.conn, 'demo-000002', 'demo')
        add_event(self.conn, 'demo-000002', 0, 0, 'start', key='claude-code:controller')
        [row] = self.resolve()
        self.assertEqual((row['task_state'], row['task_id']), ('shared', None))

    def test_codex_origin_and_command_rows_never_choose_poll_response(self):
        self.call(sid='code', fid=5, h='codex', tool='exec', mode='exec_session', exact=False)
        self.call(sid='code', fid=5, h='codex', tool='wait', cid='poll', rid='poll-response')
        add_task(self.conn, 'demo-000003', 'demo')
        add_event(self.conn, 'demo-000003', 0, 0, 'start', key='codex:code')
        [row] = self.resolve(run(harness='codex', root='code'))
        self.assertEqual((row['candidate_count'], row['response_id'], row['basis'], row['task_id']),
                         (1, 'response', 'bounded', 'demo-000003'))
        self.conn.execute('DELETE FROM tool_runs')
        _insert(self.conn, 'tool_commands', file_id=5, harness='codex', session_id='code',
                command_id='command', call_id='call', start_ms=1200, end_ms=8000,
                timing='exact', source='item', attribution='call_id')
        self.assertEqual(self.resolve(run(harness='codex', root='code'))[0]['basis'], 'exact')

    def test_monitor_is_not_an_execution_candidate(self):
        self.call(tool='Monitor')
        self.assertEqual(self.resolve()[0]['call_match'], 'unmatched')

    def test_direct_window_beats_later_continuation(self):
        self.call(sid='controller', fid=1, a=1500)
        add_event(self.conn, 'demo-000001', 1, 1000, 'park', key='claude-code:controller')
        add_event(self.conn, 'demo-000001', 2, 2000, 'note')
        add_task(self.conn, 'demo-000002', 'demo')
        add_event(self.conn, 'demo-000002', 0, 500, 'start', key='claude-code:controller')
        self.assertEqual(self.resolve()[0]['task_id'], 'demo-000002')

    def test_chain_and_cycle_keep_latest_opened_view_owner(self):
        self.call(sid='controller', fid=1)
        add_task(self.conn, 'demo-000002', 'demo')
        self.conn.execute("UPDATE task_records SET parent='demo-000001' WHERE task_id='demo-000002'")
        add_event(self.conn, 'demo-000002', 0, 100, 'start', key='claude-code:controller')
        add_event(self.conn, 'demo-000001', 1, 500, 'resume', key='claude-code:controller')
        self.assertEqual(self.resolve()[0]['task_id'], 'demo-000001')
        self.conn.execute("UPDATE task_records SET parent='demo-000002' WHERE task_id='demo-000001'")
        self.assertEqual(self.resolve()[0]['task_id'], 'demo-000001')

    def test_dispatch_prompt_narrowing_is_inherited_from_the_view(self):
        self.call()
        add_task(self.conn, 'demo-000002', 'demo')
        add_event(self.conn, 'demo-000002', 0, 0, 'start', key='claude-code:controller')
        _insert(self.conn, 'dispatch_prompts', file_id=1, harness='claude-code',
                session_id='controller', call_id='dispatch', child_session='agent-child',
                at_ms=500, task_ids='["demo-000002"]')
        self.assertEqual(self.resolve()[0]['task_id'], 'demo-000002')

    def test_codex_declared_shell_does_not_broaden_historical_timing_population(self):
        self.assertEqual(DECLARATIONS['codex']['tool_kinds']['shell'],'shell')
        self.assertEqual(DECLARATIONS['codex']['tool_kinds']['exec'],'script')
        self.call(sid='code',fid=5,h='codex',tool='shell')
        self.assertEqual(self.resolve(run(harness='codex',root='code'))[0]['call_match'],'unmatched')

    def test_codex_direct_shell_tools_are_supported(self):
        for tool in ('exec_command', 'shell_command'):
            with self.subTest(tool=tool):
                self.conn.execute("DELETE FROM tool_runs WHERE harness='codex'")
                self.conn.execute("DELETE FROM tool_calls WHERE harness='codex'")
                self.conn.execute("DELETE FROM turns WHERE harness='codex'")
                self.call(sid='code', fid=5, h='codex', tool=tool)
                self.assertEqual(self.resolve(run(harness='codex', root='code'))[0]['call_match'], 'unique')

    def test_missing_response_id_stays_unresolved(self):
        self.call(rid=None)
        [row] = self.resolve()
        self.assertEqual((row['call_match'], row['response_known'], row['task_state']),
                         ('unique', False, 'unresolved'))


class AssemblyTests(unittest.TestCase):
    def test_skips_are_invocations_but_not_outcomes_or_test_coverage(self):
        self.ingest(wrapper(seconds=10, tests=5), wrapper(seconds=20, exit=1), skipped(), skipped(target='test'))
        found = self.view()
        groups = {r['target']: r for r in found['rows']}
        row = groups['test-fast']
        for key, expected in dict(runs=3, executed_runs=2, skipped_runs=1, seconds=30,
                                  decision_seconds=0.01, failure_rate=0.5,
                                  tests_known_runs=1, tests_unknown_runs=1).items():
            self.assertEqual(row[key], expected, key)
        self.assertEqual(row['execution_reasons'], {'default': 2, 'policy-disabled': 1})
        self.assertEqual(groups['test']['executed_runs'], 0)
        self.assertIsNone(groups['test']['failure_rate'])
        self.assertEqual(groups['test']['empty_runs'], 0)
        self.assertEqual(found['coverage']['runs'], 4)
        text = runner.render(found)
        self.assertIn('invocation coverage', text)
        self.assertIn('skipped_runs', text)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'runs.jsonl'
        self.conn = db.open_index(self.root / 'state'); self.addCleanup(self.conn.close)

    def ingest(self, *rows):
        self.log.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        tt_runs.ingest(self.conn, {'TT_LOG': str(self.log)}, 1)

    def view(self, **filters):
        self.assertIn('tests', runner.PUBLIC_VIEWS, 'tests report is not exposed')
        return runner.run_view(self.conn, 'tests', **filters, declarations=DECLARATIONS)

    def test_duration_failure_and_empty_counts(self):
        self.ingest(wrapper(seconds=2, tests=0), wrapper(seconds=3, exit=1),
                    wrapper(target='check', seconds=10))
        found = self.view()
        groups = {r['target']: r for r in found['rows']}
        row = groups['test-fast']
        self.assertEqual((row['runs'], row['seconds'], row['failed_runs'], row['failure_rate'],
                          row['empty_runs'], row['tests_known_runs'], row['tests_unknown_runs']),
                         (2, 5, 1, 0.5, 1, 1, 1))
        self.assertEqual(row['hours'], 5/3600)
        self.assertEqual(groups['check']['seconds'], 10)
        self.assertIsNone(row['model'])
        self.assertEqual(found['coverage']['unmatched_call_runs'], 3)
        text = runner.render(found)
        self.assertIn('test-fast', text)
        self.assertIn('inferred', text)
        self.assertIn('observed', text)
        self.assertNotIn('total hours', text)

    def test_empty_and_filtered_cohort_rates(self):
        found = self.view(task_id='demo-000001')
        self.assertEqual(found['rows'], [])
        self.assertEqual(found['coverage']['runs'], 0)
        self.assertTrue(all(v is None for v in found['coverage']['rates'].values()))
        self.ingest(wrapper(), wrapper(project='other', agent='codex', session=None,
                                      at='2026-10-07T12:00:00Z'))
        found = self.view(project='demo', harness='claude-code', task_id='missing')
        self.assertEqual((found['rows'], found['coverage']['runs']), ([], 1))
        with self.assertRaises(ValueError):
            runner.run_view(self.conn, 'tests', until_ms=1, declarations=DECLARATIONS)

    def test_task_filter_excludes_shared_and_unresolved_without_hiding_coverage(self):
        at = 1791288000000
        add_file(self.conn, 1, 'claude-code')
        add_session(self.conn, 1, 'claude-code', 'controller', 'demo', at, at+20000)
        add_task(self.conn, 'demo-000001', 'different')
        add_event(self.conn, 'demo-000001', 0, at, 'start', key='claude-code:controller')
        add_turn(self.conn, 1, 'claude-code', 'controller', 'owned', 1, at+1200, model='actual')
        add_call(self.conn, 1, 'claude-code', 'controller', 'owned', 'owned-call', at+1200)
        _insert(self.conn, 'tool_runs', file_id=1, harness='claude-code', session_id='controller',
                run_id='owned-call', call_id='owned-call', start_ms=at+1200,
                start_hi_ms=at+1200, end_lo_ms=at+4000, end_ms=at+4000,
                mode='foreground', role='run')
        add_task(self.conn, 'demo-000002', 'demo')
        add_event(self.conn, 'demo-000002', 0, at+4500, 'start', key='claude-code:controller')
        add_turn(self.conn, 1, 'claude-code', 'controller', 'shared', 2, at+5100, model='actual')
        add_call(self.conn, 1, 'claude-code', 'controller', 'shared', 'shared-call', at+5100)
        _insert(self.conn, 'tool_runs', file_id=1, harness='claude-code', session_id='controller',
                run_id='shared-call', call_id='shared-call', start_ms=at+5100,
                start_hi_ms=at+5100, end_lo_ms=at+9000, end_ms=at+9000,
                mode='foreground', role='run')
        self.ingest(wrapper(at='2026-10-06T12:00:01Z'),
                    wrapper(at='2026-10-06T12:00:05Z'), wrapper(session=None))
        found = self.view(task_id='demo-000001')
        self.assertEqual(sum(r['runs'] for r in found['rows']), 1)
        self.assertEqual(found['rows'][0]['model'], 'actual')
        self.assertEqual((found['coverage']['runs'], found['coverage']['task_owned_runs'],
                          found['coverage']['task_shared_runs'], found['coverage']['task_unresolved_runs'],
                          found['coverage']['project_disagreement_runs']), (3, 1, 1, 1, 1))

    def test_assembly_failure_thaws_and_retains_original_error(self):
        self.assertIn('tests', runner.PUBLIC_VIEWS)
        with patch.object(tt_report, 'report', side_effect=ValueError('assembly failed')):
            with self.assertRaisesRegex(ValueError, 'assembly failed'):
                runner.run_view(self.conn, 'tests', declarations=DECLARATIONS)
        self.assertIsNone(self.conn.execute('SELECT 1 FROM temp.sqlite_master WHERE name=?',
                                           (apply.FROZEN,)).fetchone())
        self.assertEqual(self.view()['rows'], [])

    def test_ownership_resolution_is_compiled_once(self):
        self.ingest(wrapper(), wrapper(target='check'))
        names = set(re.findall(r'(owner_\w+)(?:\([^)]*\))?\s+AS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(',
                               apply.OWNER_STAGES.read_text()))
        self.assertTrue(names)
        def measure(action):
            reads = []
            def authorize(op, table, column, database, source):
                if op == sqlite3.SQLITE_READ and source in names:
                    reads.append(source)
                return sqlite3.SQLITE_OK
            self.conn.set_authorizer(authorize)
            try:
                action()
            finally:
                self.conn.set_authorizer(None)
            return len(reads)
        apply.apply_views(self.conn)
        baseline = measure(lambda: apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS))
        self.assertGreater(baseline, 0)
        apply.thaw_turn_owners(self.conn)
        self.assertEqual(measure(lambda: self.view()), baseline)
