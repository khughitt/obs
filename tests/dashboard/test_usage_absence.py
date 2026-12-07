"""The dashboard's usage tables null a token column the row's harness does not record."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.dashboard import snapshot
from support.dashboard_fixtures import (NOW, TZ, add_file, add_session, add_task, add_turn,
                                        empty_resolve, mixed, ms, open_fixture)
from support.harness_metadata import DECLARATIONS


class DashboardUsageAbsence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'obs'
        self.conn = open_fixture(self.state)
        self.addCleanup(self.conn.close)
        mixed(self.conn)
        add_file(self.conn, 6, 'agy')
        add_session(self.conn, 6, 'agy', 'a1', 'a', ms(2026, 9, 21, 9), ms(2026, 9, 21, 10), model='other')
        add_turn(self.conn, 6, 'agy', 'a1', 'a-r1', 1, ms(2026, 9, 21, 9, 5), model='other')
        self.snap = snapshot.snapshot(self.conn, self.state, NOW, 30, TZ,
                                      {'XDG_CONFIG_HOME': str(Path(tmp.name) / 'config')}, 'fixture',
                                      run_names=empty_resolve, declarations=DECLARATIONS)

    def test_usage_rows_keep_recorded_columns_and_null_the_unrecorded_one(self):
        table = self.snap['tables']['usage']
        rows = [dict(zip(table['columns'], row)) for row in table['rows']]
        by_harness = {harness: [row for row in rows if row['harness'] == harness]
                      for harness in ('claude-code', 'codex', 'agy')}
        self.assertTrue(all(by_harness.values()))
        self.assertTrue(all(row['cache_write_tokens'] is None and row['context_tokens'] == 1000
                            for row in by_harness['agy']))
        self.assertTrue(all(isinstance(row['cache_write_tokens'], int)
                            for harness in ('claude-code', 'codex') for row in by_harness[harness]))

    def test_the_measure_list_says_which_harness_records_cache_writes(self):
        found = {m['harness']: (m['available'], m['reason']) for m in self.snap['measures']
                 if m['measure'] == 'cache_write_tokens'}
        self.assertEqual(found, {'claude-code': (True, None), 'codex': (True, None),
                                 'agy': (False, 'Antigravity does not record cache-write tokens'),
                                 'pi': (False, 'Pi does not record cache-write tokens')})

    def test_apply_measures_computes_measure_catalog_once_per_table(self):
        import copy
        table = copy.deepcopy(self.snap['tables']['usage'])
        self.assertGreaterEqual(len(table['rows']), 3)
        with patch.object(snapshot, 'measures', wraps=snapshot.measures) as calls:
            snapshot.apply_measures('usage', table, declarations=DECLARATIONS)
        self.assertEqual(calls.call_count, 1)

    def test_cost_rows_and_thaw_accept_declarations_on_fresh_connection(self):
        from obs.views import apply
        fresh = open_fixture(self.state.parent / 'fresh')
        self.addCleanup(fresh.close)
        mixed(fresh)
        add_task(fresh, 'a-000001', 'a')
        apply.apply_views(fresh, now_ms=NOW)
        snapshot.freeze_turn_owners(fresh, declarations=DECLARATIONS)
        try:
            columns, rows = snapshot.cost_rows(fresh, NOW, declarations=DECLARATIONS)
            self.assertIn('cache_write_tokens', columns)
            self.assertTrue(rows)
        finally:
            snapshot.thaw_turn_owners(fresh, NOW, declarations=DECLARATIONS)
