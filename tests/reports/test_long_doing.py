"""The long-doing report ranks stale tasks without treating a wait as forgotten."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs.reports import runner
from obs.work import join
from support.dashboard_fixtures import _insert, add_event, add_file, add_session


DAY = 86_400_000
NOW = 100 * DAY


class LongDoingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name))
        self.addCleanup(self.conn.close)

    def task(self, task_id, age=10, **fields):
        row = dict(task_id=task_id, project=task_id.split('-')[0], title=task_id,
                   status='doing', root_status='doing', size='m',
                   created_ms=NOW - 20 * DAY, started_ms=NOW - int(age * DAY),
                   child_count=0, indexed_at_ms=NOW)
        row.update(fields)
        _insert(self.conn, 'task_records', **row)
        self.conn.execute('UPDATE task_records SET child_count = '
                          '(SELECT COUNT(*) FROM task_records c WHERE c.parent = task_records.task_id)')

    def rows(self, **filters):
        return runner.run_view(self.conn, 'long_doing', now_ms=NOW, **filters)

    def park(self, task_id, **fields):
        add_event(self.conn, task_id, 0, NOW - 8 * DAY, 'park',
                  detail=json.dumps(dict(waiting_on='agent', reason='dependency', **fields)))

    def test_size_floors_rank_and_structural_anomalies(self):
        self.task('demo-small', age=6, size='s')
        self.task('demo-xs', age=3, size='xs')
        self.task('demo-medium', age=7)
        self.task('demo-large', age=14, size='xl')
        self.task('demo-l', age=14, size='l')
        self.task('demo-unset', age=7, size=None)
        self.task('demo-below', age=6)
        self.task('demo-umbrella', age=10, size='s')
        self.task('demo-child', status='done', root_status='done', parent='demo-umbrella')
        self.task('demo-no-start', age=1, started_ms=None, created_ms=NOW - DAY)
        self.task('demo-branch-doing', age=1, status='done', checkout='/w/topic')
        self.task('demo-branch-todo', age=1, status='done', root_status='todo', checkout='/w/topic')
        self.task('demo-merged', age=30, status='done', root_status='done')
        self.task('demo-unknown-main', age=30, status='done', root_status=None)
        self.task('demo-missing', age=30, missing_since_ms=1)
        rows = self.rows()
        by_id = {r['task_id']: r for r in rows}
        self.assertEqual(set(by_id), {'demo-small', 'demo-medium', 'demo-large', 'demo-unset',
                                      'demo-no-start', 'demo-branch-doing', 'demo-branch-todo', 'demo-xs', 'demo-l'})
        self.assertEqual(rows[0]['task_id'], 'demo-small')
        self.assertEqual((by_id['demo-small']['tier_floor_days'], by_id['demo-small']['age_over_floor']), (3, 2))
        self.assertEqual(by_id['demo-large']['tier_floor_days'], 14)
        self.assertEqual(by_id['demo-unset']['tier_floor_days'], 7)
        self.assertEqual((by_id['demo-no-start']['observed_age_days'],
                          by_id['demo-no-start']['inferred_shape']), (1, 'no-start'))
        for task_id in ('demo-branch-doing', 'demo-branch-todo'):
            self.assertEqual(by_id[task_id]['inferred_shape'], 'done-on-branch')

    def test_descendant_sessions_suppress_active_umbrellas_but_housekeeping_does_not(self):
        self.task('demo-active', age=30)
        self.task('demo-child', parent='demo-active')
        self.task('demo-grandchild', parent='demo-child')
        self.task('demo-stagnant', age=30)
        self.task('demo-boundary', age=10)
        self.task('demo-active-anomaly', age=1, started_ms=None)
        for file_id, sid, end, subagent in ((1, 'old', NOW - 10 * DAY, 0),
                                           (2, 'new', NOW - DAY // 5, 1),
                                           (3, 'boundary', NOW - 3 * DAY, 0)):
            add_file(self.conn, file_id, 'codex')
            add_session(self.conn, file_id, 'codex', sid, 'demo', 0, end, subagent=subagent)
        add_event(self.conn, 'demo-active', 0, NOW - 10 * DAY, 'start', 'codex:old')
        add_event(self.conn, 'demo-stagnant', 0, NOW - 10 * DAY, 'start', 'codex:old')
        add_event(self.conn, 'demo-stagnant', 1, NOW, 'note')
        add_event(self.conn, 'demo-boundary', 0, NOW - 3 * DAY, 'start', 'codex:boundary')
        add_event(self.conn, 'demo-active-anomaly', 0, NOW - DAY, 'note', 'codex:new')
        _insert(self.conn, 'task_commands', file_id=2, harness='codex', session_id='new',
                call_id='work', seq=0, at_ms=NOW - DAY, verb='note',
                task_id='demo-grandchild', status='ok')
        rows = {r['task_id']: r for r in self.rows()}
        self.assertEqual(set(rows), {'demo-stagnant', 'demo-boundary'})
        self.assertEqual(rows['demo-stagnant']['observed_days_since_tree_session'], 10)
        self.assertEqual(rows['demo-boundary']['observed_days_since_tree_session'], 3)

    def test_wake_checks_distinguish_closed_open_missing_and_future_constraints(self):
        self.task('demo-closed', status='done', root_status='done')
        self.task('demo-open', status='todo')
        self.task('demo-dropped', status='dropped', root_status='dropped')
        self.task('demo-gone', status='done', root_status='done', missing_since_ms=1)
        for name, depends in (('ready', ['demo-closed']), ('held', ['demo-open']),
                              ('unknown', ['demo-absent']), ('gone-dep', ['demo-gone']),
                              ('dropped-dep', ['demo-dropped']), ('future', ['demo-closed'])):
            self.task('demo-' + name, depends=json.dumps(depends))
            self.park('demo-' + name, **({'not_before_ms': NOW + DAY} if name == 'future' else {}))
        self.task('demo-past')
        self.park('demo-past', not_before_ms=NOW)
        self.task('demo-empty-parent', age=20)
        self.task('demo-complete-child', parent='demo-empty-parent', status='done', root_status='done')
        self.task('demo-busy-parent', age=20)
        self.task('demo-open-child', parent='demo-busy-parent', status='todo')
        self.task('demo-unknown-parent', age=20)
        self.task('demo-missing-child', parent='demo-unknown-parent', missing_since_ms=1)
        rows = {r['task_id']: r for r in self.rows()}
        self.assertEqual((rows['demo-ready']['depends_closed'], rows['demo-ready']['inferred_shape']), (1, 'wake-met'))
        self.assertEqual((rows['demo-held']['depends_closed'], rows['demo-held']['inferred_shape']), (0, 'agent-wait'))
        self.assertIsNone(rows['demo-unknown']['depends_closed'])
        self.assertEqual(rows['demo-unknown']['inferred_shape'], 'agent-wait')
        self.assertIsNone(rows['demo-gone-dep']['depends_closed'])
        self.assertEqual(rows['demo-gone-dep']['inferred_shape'], 'agent-wait')
        self.assertEqual(rows['demo-dropped-dep']['inferred_shape'], 'wake-met')
        self.assertEqual((rows['demo-future']['not_before_passed'], rows['demo-future']['inferred_shape']), (0, 'agent-wait'))
        self.assertEqual((rows['demo-past']['not_before_passed'], rows['demo-past']['inferred_shape']), (1, 'wake-met'))
        self.assertEqual((rows['demo-empty-parent']['open_children'], rows['demo-empty-parent']['inferred_shape']), (0, 'wake-met'))
        self.assertEqual((rows['demo-busy-parent']['open_children'], rows['demo-busy-parent']['inferred_shape']), (1, 'silent'))
        self.assertIsNone(rows['demo-past']['depends_closed'])
        self.assertIsNone(rows['demo-unknown-parent']['open_children'])
        self.assertEqual(rows['demo-unknown-parent']['inferred_shape'], 'silent')

    def test_latest_lifecycle_clears_old_parks_but_a_note_does_not(self):
        for suffix in ('resume', 'note'):
            self.task('demo-' + suffix)
            add_event(self.conn, 'demo-' + suffix, 0, NOW - 9 * DAY, 'park',
                      detail='{"waiting_on":"user","reason":"review"}')
            add_event(self.conn, 'demo-' + suffix, 1, NOW - 8 * DAY, suffix)
        rows = {r['task_id']: r for r in self.rows()}
        self.assertEqual((rows['demo-resume']['claimed_waiting_on'], rows['demo-resume']['inferred_shape']), (None, 'silent'))
        self.assertEqual((rows['demo-note']['claimed_waiting_on'], rows['demo-note']['inferred_shape']), ('user', 'user-wait'))

    def test_project_filter_is_db_only_and_unsupported_filters_refuse(self):
        self.task('demo-stale')
        self.task('other-stale')
        with patch('subprocess.run', side_effect=AssertionError('report must be DB-only')):
            rows = self.rows(project='other')
        self.assertEqual([r['task_id'] for r in rows], ['other-stale'])
        self.assertIn('inferred_shape', runner.render(rows))
        for filters in ({'harness': 'codex'}, {'since_ms': 1}, {'task_id': 'demo-stale'}, {'until_ms': 1}):
            with self.subTest(filters=filters), self.assertRaises(ValueError):
                self.rows(**filters)

    def test_parent_cycles_terminate(self):
        self.task('demo-a', age=30, parent='demo-b')
        self.task('demo-b', age=30, parent='demo-a')
        self.assertEqual({r['task_id'] for r in self.rows()}, {'demo-a', 'demo-b'})

    def test_decayed_prerequisite_and_child_read_as_not_closed(self):
        receipt = 'decayed: was todo; class default; lifetime 30d; last attention 2026-08-01'
        decayed_show = {
            'task': {'id': 'demo-decayed', 'title': 'Decayed prereq', 'status': 'dropped',
                     'tags': ['decayed'], 'created': '1970-01-01T00:00:00Z',
                     'updated': '1970-03-01T00:00:00Z',
                     'notes': [{'at': '1970-01-01T00:00:00Z', 'by': 'add', 'text': 'created'},
                               {'at': '1970-03-01T00:00:00Z', 'by': 'decay', 'text': receipt}]},
        }
        deliberate_show = {
            'task': {'id': 'demo-deliberate', 'title': 'Deliberate drop', 'status': 'dropped',
                     'created': '1970-01-01T00:00:00Z', 'updated': '1970-03-01T00:00:00Z',
                     'notes': [{'at': '1970-01-01T00:00:00Z', 'by': 'add', 'text': 'created'},
                               {'at': '1970-03-01T00:00:00Z', 'by': 'drop', 'text': 'dropped'}]},
        }
        confirmed_show = {
            'task': {'id': 'demo-confirmed', 'title': 'Confirmed drop', 'status': 'dropped',
                     'created': '1970-01-01T00:00:00Z', 'updated': '1970-03-02T00:00:00Z',
                     'notes': [{'at': '1970-01-01T00:00:00Z', 'by': 'add', 'text': 'created'},
                               {'at': '1970-03-01T00:00:00Z', 'by': 'decay', 'text': receipt},
                               {'at': '1970-03-02T00:00:00Z', 'by': 'edit', 'text': 'decay confirmed'}]},
        }
        for payload in (decayed_show, deliberate_show, confirmed_show):
            rec, evs, _ = join.task_index_rows(payload, NOW, '/c')
            db.replace_task(self.conn, rec, evs, [])

        for name, dep in (('waits-decayed', 'demo-decayed'),
                          ('cleared-deliberate', 'demo-deliberate'),
                          ('cleared-confirmed', 'demo-confirmed')):
            self.task('demo-' + name, depends=json.dumps([dep]))
            self.park('demo-' + name)

        self.task('demo-parent-decayed-child', age=20)
        self.task('demo-decayed-child', parent='demo-parent-decayed-child',
                  status='dropped', root_status='dropped', decayed=1)

        rows = {r['task_id']: r for r in self.rows()}
        self.assertEqual((rows['demo-waits-decayed']['depends_closed'],
                          rows['demo-waits-decayed']['inferred_shape']), (0, 'agent-wait'))
        self.assertEqual((rows['demo-cleared-deliberate']['depends_closed'],
                          rows['demo-cleared-deliberate']['inferred_shape']), (1, 'wake-met'))
        self.assertEqual((rows['demo-cleared-confirmed']['depends_closed'],
                          rows['demo-cleared-confirmed']['inferred_shape']), (1, 'wake-met'))
        self.assertEqual((rows['demo-parent-decayed-child']['open_children'],
                          rows['demo-parent-decayed-child']['inferred_shape']), (1, 'silent'))
