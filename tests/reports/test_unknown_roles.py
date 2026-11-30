"""Unknown session roles never become known roots or dilute subagent shares."""
from pathlib import Path
import tempfile
import unittest

from obs.reports import runner, usage_trend
from support.dashboard_fixtures import add_event, open_fixture
from support.harness_metadata import DECLARATIONS
from support.usage_trend_fixture import DAY, START, NOW, session


class UnknownRolesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.conn = open_fixture(Path(temp.name) / 'state')
        self.addCleanup(self.conn.close)
        session(self.conn, 1, 'root', output=10)
        session(self.conn, 2, 'child', parent='root', qualified=False, output=30)
        session(self.conn, 3, 'unknown', start=DAY+2000, output=100)
        self.conn.execute('UPDATE sessions SET subagent=NULL,interactive=NULL WHERE file_id=3')
        # One task owns all three responses; the unknown is not shared with a second task.
        self.conn.execute("DELETE FROM task_events WHERE task_id='demo-000003'")
        add_event(self.conn, 'demo-000001', 1, DAY+2000, 'start', 'claude-code:unknown')

    def test_unknown_role_is_not_a_usage_cohort_root(self):
        result = usage_trend.collect(self.conn, start_ms=START, now_ms=NOW, declarations=DECLARATIONS)
        self.assertEqual([row['session'] for row in result['sessions']], ['claude-code:root'])
        self.assertEqual(result['sessions'][0]['metrics']['output'], 40)
        self.assertEqual(result['sessions'][0]['metrics']['subagents'], 1)

    def test_cost_share_excludes_unknown_and_counts_its_turns(self):
        rows = runner.run_view(self.conn, 'cost', task_id='demo-000001', now_ms=NOW,
                               declarations=DECLARATIONS)['rows']
        row = next(r for r in rows if r['stage'] == '*' and r['scope'] == 'own')
        self.assertEqual(row['role_unknown_turns'], 1)
        self.assertAlmostEqual(row['subagent_share'], .75)

    def test_unknown_role_ancestor_breaks_lineage_without_incomplete_diagnostic(self):
        # Known root <- unknown parent <- known grandchild, plus known root <- child.
        self.conn.execute("UPDATE sessions SET parent_session='root' WHERE file_id=3")
        session(self.conn, 4, 'grand', parent='unknown', qualified=False, output=50)
        session(self.conn, 5, 'unknown-root', start=DAY+3000, output=70)
        self.conn.execute('UPDATE sessions SET subagent=NULL,interactive=NULL WHERE file_id=5')
        session(self.conn, 6, 'under-unknown-root', parent='unknown-root', qualified=False, output=25)
        result = usage_trend.collect(self.conn, start_ms=START, now_ms=NOW, declarations=DECLARATIONS)
        self.assertEqual([row['session'] for row in result['sessions']], ['claude-code:root'])
        self.assertEqual(result['sessions'][0]['metrics']['output'], 40)
        self.assertEqual(result['sessions'][0]['metrics']['subagents'], 1)
        self.assertFalse(any(d['reason'] in ('orphan_child', 'cycle_child') for d in result['diagnostics']))
