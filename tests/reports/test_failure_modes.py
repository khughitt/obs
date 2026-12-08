"""Failure modes ranked by the tasks they recur in, attributed through response ownership."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from obs import cli

from obs.index import db
from obs.reports import _failure_modes, runner
from obs.views import apply
from support.harness_metadata import DECLARATIONS
from support.dashboard_fixtures import add_file, add_session, add_turn, add_call, add_task, add_event


SHARED = 50_000


class FailureModes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / 'state')
        self.addCleanup(self.conn.close)
        self.seq = 0
        # One Codex session per task, a shared Codex session, an unclaimed one, and a
        # Claude session; the hub session sits in another project than its task.
        for fid, harness, sid, project in ((1, 'codex', 'a', 'demo'), (2, 'codex', 'b', 'demo'),
                                           (3, 'codex', 'both', 'demo'), (4, 'codex', 'loose', 'demo'),
                                           (5, 'claude-code', 'c', 'demo'), (6, 'codex', 'hub', 'ops')):
            add_file(self.conn, fid, harness)
            add_session(self.conn, fid, harness, sid, project, 0, 100_000)
        for task, project in (('demo-00000a', 'demo'), ('demo-00000b', 'demo'),
                              ('demo-00000c', 'demo'), ('other-00000d', 'other')):
            add_task(self.conn, task, project)
        add_event(self.conn, 'demo-00000a', 0, 0, 'start', key='codex:a')
        add_event(self.conn, 'demo-00000b', 0, 0, 'start', key='codex:b')
        # A task's next transition ends its earlier window, so the shared session opens after
        # every other call here.
        add_event(self.conn, 'demo-00000a', 1, SHARED, 'start', key='codex:both')
        add_event(self.conn, 'demo-00000b', 1, SHARED, 'start', key='codex:both')
        add_event(self.conn, 'demo-00000c', 0, 0, 'start', key='claude-code:c')
        add_event(self.conn, 'other-00000d', 0, 0, 'start', key='codex:hub')

    def failed(self, fid, harness, sid, mode='zsh_unmatched_glob', kind='agent', *, at=1000,
             error=1, call=None, response=None):
        self.seq += 1
        response = response or f'r{self.seq}'
        call = call or f'c{self.seq}'
        add_turn(self.conn, fid, harness, sid, response, self.seq, at)
        add_call(self.conn, fid, harness, sid, response, call, at, error=error)
        self.conn.execute('UPDATE tool_calls SET failure_mode = ?, failure_kind = ? '
                          'WHERE file_id = ? AND call_id = ?', (mode, kind, fid, call))
        return call, response

    def report(self, **scope):
        return runner.run_view(self.conn, 'failures', scope.get('project'), scope.get('harness'),
                               since_ms=scope.get('since_ms'), now_ms=200_000,
                               declarations=DECLARATIONS)

    def row(self, payload, harness, mode):
        [found] = [r for r in payload['rows'] if (r['harness'], r['mode']) == (harness, mode)]
        return found

    def test_mode_counts_distinct_owned_tasks_and_ranks_by_them(self):
        self.failed(1, 'codex', 'a', at=1000)
        self.failed(1, 'codex', 'a', at=2000)
        self.failed(2, 'codex', 'b', at=3000)
        for at in (1000, 2000, 3000, 4000):
            self.failed(1, 'codex', 'a', 'path_not_found', 'unassigned', at=at)
        payload = self.report()
        glob = self.row(payload, 'codex', 'zsh_unmatched_glob')
        self.assertEqual((glob['calls'], glob['tasks'], glob['owned_calls'], glob['sessions']), (3, 2, 3, 2))
        # The task with more failures leads; ties fall to the most recent failure.
        self.assertEqual(glob['examples'], ['demo-00000a', 'demo-00000b'])
        self.assertEqual((glob['first_ms'], glob['last_ms'], glob['kind']), (1000, 3000, 'agent'))
        # Two tasks outrank four calls in one task.
        self.assertEqual([r['mode'] for r in payload['rows']], ['zsh_unmatched_glob', 'path_not_found'])
        self.assertEqual(payload['view'], 'failures')

    def test_examples_are_capped(self):
        for fid, harness, sid in ((1, 'codex', 'a'), (2, 'codex', 'b'), (6, 'codex', 'hub')):
            self.failed(fid, harness, sid)
        add_task(self.conn, 'demo-00000e', 'demo')
        add_event(self.conn, 'demo-00000e', 0, 0, 'start', key='codex:loose')
        self.failed(4, 'codex', 'loose')
        row = self.row(self.report(), 'codex', 'zsh_unmatched_glob')
        self.assertEqual((row['tasks'], len(row['examples'])), (4, _failure_modes.EXAMPLES))

    def test_shared_and_unattributed_calls_count_but_name_no_task(self):
        self.failed(3, 'codex', 'both', at=SHARED + 1000)
        self.failed(4, 'codex', 'loose')
        payload = self.report()
        row = self.row(payload, 'codex', 'zsh_unmatched_glob')
        self.assertEqual((row['calls'], row['tasks'], row['owned_calls'], row['shared_calls'],
                          row['unattributed_calls'], row['examples']), (2, 0, 0, 1, 1, []))
        [codex] = [c for c in payload['coverage'] if c['harness'] == 'codex']
        self.assertEqual((codex['shared_calls'], codex['unattributed_calls'], codex['tasks']), (1, 1, 0))

    def test_unlabelled_calls_form_their_own_row_and_lower_coverage(self):
        self.failed(1, 'codex', 'a')
        self.failed(1, 'codex', 'a', None, None)
        self.failed(1, 'codex', 'a', None, None)
        self.failed(5, 'claude-code', 'c', 'old_string_not_found', 'agent')
        payload = self.report()
        unlabelled = self.row(payload, 'codex', None)
        self.assertEqual((unlabelled['calls'], unlabelled['kind'], unlabelled['tasks']), (2, None, 1))
        coverage = {c['harness']: c for c in payload['coverage']}
        self.assertEqual((coverage['codex']['failed_calls'], coverage['codex']['labelled_calls']), (3, 1))
        self.assertEqual((coverage['claude-code']['failed_calls'], coverage['claude-code']['labelled_calls']), (1, 1))

    def test_unclassified_is_labelled_but_not_classified(self):
        self.failed(1, 'codex', 'a', 'unclassified', None)
        self.failed(1, 'codex', 'a', 'path_not_found', None)
        self.failed(1, 'codex', 'a', None, None)
        [codex] = self.report()['coverage']
        self.assertEqual((codex['failed_calls'], codex['labelled_calls'], codex['classified_calls']), (3, 2, 1))

    def test_successful_calls_and_transcript_copies_are_not_failures(self):
        call, response = self.failed(1, 'codex', 'a')
        self.failed(1, 'codex', 'a', None, None, error=0)
        # A copy of the same call in a second file is one call.
        add_file(self.conn, 7, 'codex')
        add_session(self.conn, 7, 'codex', 'a', 'demo', 0, 100_000)
        add_turn(self.conn, 7, 'codex', 'a', response, 1, 1000)
        add_call(self.conn, 7, 'codex', 'a', response, call, 1000, error=1)
        payload = self.report()
        self.assertEqual([(r['mode'], r['calls']) for r in payload['rows']], [('zsh_unmatched_glob', 1)])

    def test_project_selects_the_owning_task_project_else_the_session_project(self):
        self.failed(6, 'codex', 'hub')     # session in ops, owned by a task in other
        self.failed(4, 'codex', 'loose')   # unattributed, session in demo
        self.failed(1, 'codex', 'a')       # owned by a demo task
        other = self.row(self.report(project='other'), 'codex', 'zsh_unmatched_glob')
        self.assertEqual((other['calls'], other['examples']), (1, ['other-00000d']))
        self.assertEqual(self.report(project='ops')['rows'], [])
        demo = self.row(self.report(project='demo'), 'codex', 'zsh_unmatched_glob')
        self.assertEqual((demo['calls'], demo['owned_calls'], demo['unattributed_calls']), (2, 1, 1))

    def test_since_and_harness_select_the_call(self):
        self.failed(1, 'codex', 'a', at=1000)
        self.failed(1, 'codex', 'a', at=5000)
        self.failed(5, 'claude-code', 'c', at=5000)
        payload = self.report(since_ms=5000, harness='codex')
        self.assertEqual([(r['harness'], r['calls']) for r in payload['rows']], [('codex', 1)])
        self.assertEqual([c['harness'] for c in payload['coverage']], ['codex'])
        self.assertEqual(payload['window'], {'since_ms': 5000, 'project': None, 'harness': 'codex',
                                             'indexed_at_ms': 0})

    def test_turn_owners_is_thawed_after_the_report(self):
        self.failed(1, 'codex', 'a')
        self.report()
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        apply.thaw_turn_owners(self.conn)

    def test_render_names_unlabelled_rows_coverage_and_window(self):
        self.failed(1, 'codex', 'a')
        self.failed(4, 'codex', 'loose', None, None)
        text = _failure_modes.render(self.report(since_ms=0), width=160)
        self.assertIn('since 1970-01-01', text)
        self.assertIn('unlabelled', text)
        self.assertIn('codex: 2 failed calls, 1 labelled, 1 classified (50%)', text)
        self.assertIn('demo-00000a', text)

    def test_render_groups_by_harness_and_fits_a_default_terminal(self):
        long_mode = 'mcp_upstream_5xx_or_timeout'
        for task, sid, fid in (('demo-00000a', 'a', 1), ('demo-00000b', 'b', 2)):
            self.failed(fid, 'codex', sid, long_mode, 'environment')
        add_task(self.conn, 'demo-00000e', 'demo')
        add_event(self.conn, 'demo-00000e', 0, 0, 'start', key='codex:loose')
        self.failed(4, 'codex', 'loose', long_mode, 'environment')
        self.failed(5, 'claude-code', 'c', 'old_string_not_found', 'agent')
        lines = _failure_modes.render(self.report(), width=100).splitlines()
        self.assertTrue(all(len(line) <= 100 for line in lines), lines)
        harnesses = [line.split(':')[0] for line in lines if 'failed calls' in line]
        self.assertEqual(harnesses, ['claude-code', 'codex'])
        [row] = [line for line in lines if line.startswith(long_mode)]
        self.assertEqual(len(row.split()[-_failure_modes.TEXT_EXAMPLES:]), _failure_modes.TEXT_EXAMPLES)
        self.assertFalse(any(line.startswith('harness') for line in lines), lines)

    def test_render_of_an_empty_window_says_so(self):
        self.assertIn('no failed calls', _failure_modes.render(self.report(), width=100))


class FailuresCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = self.root / 'home'
        home.mkdir()
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(home), 'USER': 'fixture',
                    'XDG_CONFIG_HOME': str(self.root / 'config'), 'COLUMNS': '100'}
        declarations = patch('obs.commands.report.metadata.declarations', return_value=DECLARATIONS)
        declarations.start()
        self.addCleanup(declarations.stop)

    def invoke(self, state, *args):
        out, err = io.StringIO(), io.StringIO()
        argv = ['obs', '--state-dir', str(state), 'report', 'failures', *args]
        with patch.dict(os.environ, self.env, clear=True), patch.object(sys, 'argv', argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main()
            except SystemExit as exit_:
                rc = exit_.code
        return rc, out.getvalue(), err.getvalue()

    def test_reads_the_index_without_a_writable_open(self):
        state = self.root / 'state'
        conn = db.open_index(state)
        add_file(conn, 1, 'codex')
        add_session(conn, 1, 'codex', 'a', 'demo', 0, 100_000)
        add_turn(conn, 1, 'codex', 'a', 'r1', 1, 1000)
        add_call(conn, 1, 'codex', 'a', 'r1', 'c1', 1000, error=1)
        conn.commit()
        before = list(conn.iterdump())
        with patch('obs.commands.report.db.open_index', side_effect=AssertionError('writable open')):
            rc, out, err = self.invoke(state, '--since', '1970-01-01', '--json')
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual([(r['mode'], r['calls'], r['unattributed_calls']) for r in payload['rows']],
                         [(None, 1, 1)])
        self.assertEqual(before, list(conn.iterdump()))
        conn.close()

    def test_pretty_output_is_the_failure_mode_text(self):
        state = self.root / 'state'
        conn = db.open_index(state)
        add_file(conn, 1, 'codex')
        add_session(conn, 1, 'codex', 'a', 'demo', 0, 100_000)
        add_turn(conn, 1, 'codex', 'a', 'r1', 1, 1000)
        add_call(conn, 1, 'codex', 'a', 'r1', 'c1', 1000, error=1)
        conn.commit()
        conn.close()
        rc, out, err = self.invoke(state)
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith('Failure modes by affected task, all time (UTC)'), out)
        self.assertIn('codex: 1 failed calls, 0 labelled, 0 classified (0%)', out)

    def test_missing_index_fails_without_creating_it(self):
        missing = self.root / 'absent'
        rc, out, err = self.invoke(missing, '--json')
        self.assertEqual((rc, out), (1, ''))
        self.assertEqual(json.loads(err)['error']['kind'], 'report_failed')
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
