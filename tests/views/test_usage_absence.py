"""A counter a harness declares unrecorded stays unmeasured in the cache, calibration
and cost views; a harness that records it keeps its numbers."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from obs.views import apply
from support.dashboard_fixtures import add_event, add_task, open_fixture
from support.harness_metadata import DECLARATIONS
from support.usage_trend_fixture import DAY, NOW, response, session


class UsageAbsence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.conn = open_fixture(Path(temp.name) / 'state')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.recorded = session(self.conn, 1, 'recorded', output=10)
        self.unrecorded = session(self.conn, 2, 'unrecorded', harness='agy', output=12)
        response(self.conn, 1, 'recorded', seq=2, at=DAY + 2000, write=5, output=10)
        response(self.conn, 2, 'unrecorded', harness='agy', seq=2, at=DAY + 2000, output=12)
        self.conn.execute("UPDATE turns SET model = 'other' WHERE harness = 'agy'")

    def test_cache_report_leaves_cache_write_columns_unmeasured(self):
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        rows = {row['harness']: row for row in self.conn.execute('SELECT * FROM cache')}
        self.assertEqual((rows['claude-code']['cache_write_after_first'], rows['claude-code']['bust_turns']),
                         (5, 1))
        self.assertEqual((rows['agy']['cache_write_after_first'], rows['agy']['bust_turns']),
                         (None, None))
        # Recorded columns of the same harness stay measured.
        self.assertEqual((rows['agy']['turns'], rows['agy']['context_tokens']), (2, 200))

    def test_calibration_takes_no_sample_whose_thinking_is_unrecorded(self):
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        rows = {row['model']: row for row in self.conn.execute('SELECT * FROM calibration')}
        self.assertEqual(set(rows), {'m1', '*'})
        self.assertEqual((rows['*']['sample_turns'], rows['*']['text_tokens']), (2, 20))

    def test_cost_leaves_cache_write_unmeasured_for_a_task_with_unrecorded_turns(self):
        apply.apply_views(self.conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            rows = {row['task_id']: row for row in self.conn.execute(
                "SELECT * FROM cost WHERE scope = 'own' AND stage = '*'")}
        self.assertEqual((rows[self.recorded]['turns'], rows[self.recorded]['cache_write_tokens']), (2, 5))
        self.assertEqual((rows[self.unrecorded]['turns'], rows[self.unrecorded]['cache_write_tokens']),
                         (2, None))
        self.assertEqual(rows[self.unrecorded]['output_tokens'], 24)

    def test_zero_turn_task_and_stage_keep_zero_cache_write_tokens(self):
        add_task(self.conn, 'demo-empty', 'a')
        add_event(self.conn, 'demo-empty', 0, DAY, 'gate', state='implementing')
        apply.apply_views(self.conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            rows = {row['stage']: row for row in self.conn.execute(
                "SELECT * FROM cost WHERE task_id = 'demo-empty' AND scope = 'own'")}
        for stage in ('*', 'implementing'):
            self.assertEqual(rows[stage]['turns'], 0)
            self.assertIsNotNone(rows[stage]['cache_write_tokens'])
            self.assertEqual(rows[stage]['cache_write_tokens'], 0)

    def test_views_that_read_declared_absence_refuse_to_run_without_it(self):
        apply.apply_views(self.conn, now_ms=NOW)
        with self.assertRaisesRegex(sqlite3.OperationalError, 'obs_usage_absent'):
            self.conn.execute('SELECT * FROM cache').fetchall()

    def test_unknown_harness_raises_instead_of_counting_as_recorded(self):
        session(self.conn, 3, 'mystery', harness='mystery', output=5)
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute('SELECT * FROM cache').fetchall()
