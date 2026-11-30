from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path

from obs.views import calendar, holders
from obs.dashboard import _health, snapshot
from obs.index import db
from support.dashboard_fixtures import empty_resolve
from support.dashboard_fixtures import (NOW, TZ, add_file, add_session, add_turn, add_call,
                                       ms, open_fixture)


class HealthFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'obs'
        self.conn = open_fixture(self.state)
        self.addCleanup(self.conn.close)
        self.env = {'XDG_CONFIG_HOME': str(self.root / 'config')}
        calendar.register_day(self.conn, TZ)
        self.first = calendar.window(NOW, 62, TZ)['start_ms']

    def session(self, number, *, parent=None, subagent=0, interactive=None, start=None, end=NOW,
                **measures):
        sid = str(number)
        add_file(self.conn, number, 'claude-code')
        add_session(self.conn, number, 'claude-code', sid, 'demo', start or ms(2026,9,26,9), end,
                    parent=parent, subagent=subagent, interactive=interactive, **measures)
        add_turn(self.conn, number, 'claude-code', sid, 'r'+sid, 1, ms(2026,9,26,10),
                 context=1000, output=100)

    def rows(self, name='sessions', **kwargs):
        holders.prepare(self.conn, {'start_ms': self.first, 'end_ms': NOW})
        if name == 'sessions':
            table = _health.health_sessions(self.conn, self.first, NOW,
                                             frozenset({'claude-code'}), **kwargs)
        else:
            raise AssertionError(name)
        return [dict(zip(table['columns'], row)) for row in table['rows']]


class HealthSessions(HealthFixture):
    def test_a_root_folds_nested_subagents(self):
        self.session(1)
        add_turn(self.conn, 1, 'claude-code', '1', 'extra', 2, ms(2026,9,26,11))
        self.session(2, parent='1', subagent=1)
        self.session(3, parent='2', subagent=1, compactions=1)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['session'], rows[0]['turns'], rows[0]['tokens'],
                          rows[0]['compacted']), ('claude-code:1', 4, 4400, 1))

    def test_tree_compaction_incidence_keeps_evidence_classes_and_deduplicates(self):
        self.session(1, compactions=2)
        self.session(2, parent='1', subagent=1, compactions=2)
        self.session(3, compactions=1)
        self.conn.executemany(
            'INSERT INTO compaction_events (file_id,harness,session_id,record_offset,event_id,at_ms,class) '
            "VALUES (?,'claude-code',?,?,?,?,?)",
            [(1,'1',1,'idle',NOW-50,'idle_observed'), (1,'1',2,'unlabeled',NOW-30,'unknown'),
             (2,'2',1,'hint',NOW-30,'idle_inferred'), (2,'2',2,'idle',NOW-20,'unknown')])
        root, old = self.rows()
        keys = ['idle_observed', 'idle_inferred', 'pressure_inferred', 'unknown']
        self.assertEqual([root['compact_'+key] for key in keys], [1,1,0,1])
        self.assertEqual([old['compact_'+key] for key in keys], [0,0,0,1])

    def test_compaction_copies_combine_evidence_before_assigning_the_class(self):
        self.session(1, compactions=3)
        self.session(2, parent='1', subagent=1, compactions=3)
        self.conn.execute('UPDATE files SET indexed_schema = ?', (db.COMPACTION_SCHEMA,))
        keys = ['idle_observed', 'idle_inferred', 'pressure_inferred', 'unknown']
        for first, second, expected in (
            ('unknown', 'idle_inferred', [0,1,0,0]),
            ('idle_inferred', 'pressure_inferred', [0,0,0,1]),
            ('pressure_inferred', 'idle_observed', [1,0,0,0]),
        ):
            with self.subTest(first=first, second=second):
                self.conn.execute('DELETE FROM compaction_events')
                self.conn.executemany(
                    'INSERT INTO compaction_events (file_id,harness,session_id,record_offset,event_id,at_ms,class) '
                    "VALUES (?,'claude-code',?,?,?,?,?)",
                    [(1,'1',1,'shared',NOW-50,first), (2,'2',1,'shared',NOW-50,second)])
                root, = self.rows()
                self.assertEqual([root['compact_'+key] for key in keys], expected)

    def test_active_time_is_the_roots_own(self):
        self.session(1, active_seconds=600)
        self.session(2, parent='1', subagent=1, active_seconds=500)
        self.assertEqual(self.rows()[0]['active_seconds'], 600)

    def test_errors_are_pooled_counts(self):
        self.session(1)
        self.session(2, parent='1', subagent=1)
        for n, errors in ((1, [1,0,0]), (2, [1,0])):
            for i, error in enumerate(errors):
                add_call(self.conn,n,'claude-code',str(n),'r'+str(n),f'k{n}-{i}',
                         ms(2026,9,26,10),error=error)
        row = self.rows()[0]
        self.assertEqual((row['calls'], row['errors']), (5,2))
        holders.prepare(self.conn, {'start_ms': self.first, 'end_ms': NOW})
        table = _health.health_sessions(self.conn,self.first,NOW,frozenset())
        self.assertIsNone(dict(zip(table['columns'], table['rows'][0]))['errors'])

    def test_non_interactive_and_orphaned_roots_form_no_row(self):
        self.session(1, interactive=0)
        self.session(2, parent='absent', subagent=1)
        self.assertEqual(self.rows(), [])

    def test_roots_before_the_health_window_form_no_row(self):
        self.session(1,start=self.first-86400000)
        self.assertEqual(self.rows(), [])

    def test_settled_only_drops_a_tree_still_running_at_the_cutoff(self):
        self.session(1,end=NOW-1000)
        self.session(2,parent='1',subagent=1,end=NOW+1000,compactions=1)
        self.assertEqual(self.rows()[0]['compacted'],1)
        self.assertEqual(self.rows(settled_only=True),[])
        self.conn.execute('UPDATE sessions SET end_ms=NULL WHERE session_id="2"')
        self.assertEqual(self.rows(settled_only=True),[])

    def test_a_parent_cycle_fails_only_the_health_section(self):
        self.session(1,parent='2')
        self.session(2,parent='1')
        snap = snapshot.snapshot(self.conn,self.state,NOW,30,TZ,self.env,'fixture',run_names=empty_resolve, declarations=DECLARATIONS)
        self.assertEqual(snap['sections']['health']['status'],'error')
        self.assertIn('usage',snap['tables'])

    def test_a_root_without_own_events_still_folds_its_child(self):
        self.session(1)
        self.session(2,parent='1',subagent=1)
        self.conn.execute('DELETE FROM turns WHERE file_id=1')
        rows=self.rows()
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]['session'],rows[0]['turns'],rows[0]['tokens']),
                         ('claude-code:1',1,1100))

    def test_an_interactive_root_with_no_events_still_forms_a_row(self):
        self.session(1)
        self.conn.execute('DELETE FROM turns')
        rows=self.rows()
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]['turns'],rows[0]['tokens'],rows[0]['calls']),(0,0,0))

    def test_settled_only_sees_children_without_events_before_the_cutoff(self):
        self.session(1,end=NOW-1000)
        self.session(2,parent='1',subagent=1,end=NOW+1000)
        self.conn.execute('DELETE FROM turns WHERE file_id=2')
        self.assertEqual(self.rows(settled_only=True),[])
        table=_health.health_sessions(self.conn,self.first,NOW,frozenset({'claude-code'}),
                                      settled_only=True)
        self.assertEqual(table['unsettled_starts'],[ms(2026,9,26,9)])

    def test_unknown_role_session_and_descendants_stay_out_of_health_trees(self):
        self.session(1)
        self.session(2, parent='1', subagent=1)
        self.session(3, parent='1', subagent=0)
        self.conn.execute('UPDATE sessions SET subagent=NULL, interactive=NULL WHERE file_id=3')
        self.session(4, parent='3', subagent=1)
        self.session(5, subagent=0)
        self.conn.execute('UPDATE sessions SET subagent=NULL, interactive=NULL WHERE file_id=5')
        self.session(6, parent='5', subagent=1)
        rows = self.rows()
        self.assertEqual([row['session'] for row in rows], ['claude-code:1'])
        self.assertEqual(rows[0]['turns'], 2)


class HealthHooks(HealthFixture):
    def hook(self, sid, end_id, at, blocked=0, durations=(40,), run_block=0):
        self.conn.execute('INSERT INTO turn_ends VALUES (?, ?, ?, ?, ?, 1, ?, 0)',
            (sid, 'claude-code', str(sid), end_id, at, blocked))
        for seq, duration in enumerate(durations):
            self.conn.execute('INSERT INTO hook_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)',
                (sid, 'claude-code', str(sid), end_id, seq, at, 'check', duration, run_block))

    def hooks(self, start=None):
        t = _health.health_hooks(self.conn, start or self.first, NOW)
        return [dict(zip(t['columns'], r)) for r in t['rows']]

    def test_a_hook_run_block_counts_when_the_turn_end_says_unblocked(self):
        self.session(1)
        self.hook(1, 'e1', NOW-1000, run_block=1)
        self.assertEqual(self.hooks()[0]['blocked'], 1)

    def test_hook_ms_sums_known_durations_and_keeps_unknown_as_none(self):
        self.session(1)
        self.hook(1,'e1',NOW-1000,durations=(40,None))
        self.hook(1,'e2',NOW-500,durations=(None,))
        self.assertEqual([r['hook_ms'] for r in self.hooks()], [40,None])

    def test_subagent_turn_ends_are_left_out(self):
        self.session(1,subagent=1)
        self.hook(1,'e1',NOW-1000)
        self.assertEqual(self.hooks(),[])

    def test_hook_bounds_use_the_event_time(self):
        self.session(1,start=ms(2026,9,24))
        for i, at in enumerate((NOW-86400001,NOW-86400000,NOW,NOW+1)):
            self.hook(1,f'e{i}',at)
        self.assertEqual([r['at_ms'] for r in self.hooks(NOW-86400000)],
                         [NOW-86400000,NOW])


class HealthDaily(HealthFixture):
    def daily(self, recorded=frozenset({'claude-code'})):
        holders.prepare(self.conn,{'start_ms':self.first,'end_ms':NOW})
        t = _health.health_daily(self.conn,'2026-08-28',recorded)
        return [dict(zip(t['columns'],r)) for r in t['rows']]

    def test_a_session_spanning_midnight_adds_to_both_days(self):
        self.session(1,start=ms(2026,9,25,23))
        self.conn.execute('UPDATE turns SET at_ms=?',(ms(2026,9,25,23,30),))
        add_turn(self.conn,1,'claude-code','1','next',2,ms(2026,9,26,0,30),output=200)
        self.assertEqual([(r['day'],r['tokens']) for r in self.daily()],
                         [('2026-09-25',1100),('2026-09-26',1200)])

    def test_headless_and_subagent_events_count(self):
        self.session(1,interactive=0)
        self.session(2,parent='1',subagent=1)
        self.session(3,parent='absent',subagent=1)
        add_call(self.conn,2,'claude-code','2','r2','k1',NOW-1000,error=1)
        row = self.daily()[0]
        self.assertEqual((row['tokens'],row['calls'],row['errors']),(3300,1,1))
        self.assertIsNone(self.daily(frozenset())[0]['errors'])


class HealthProducer(HealthFixture):
    def test_the_producer_runs_on_a_fresh_readonly_connection(self):
        self.session(1)
        self.session(2,parent='1',subagent=1)
        self.conn.commit()
        full=snapshot.snapshot(self.conn,self.state,NOW,30,TZ,self.env,'fixture',
                               settled_only=True,run_names=empty_resolve, declarations=DECLARATIONS)
        conn=db.open_index_readonly(self.state)
        try:
            tables,failed=snapshot.health_tables(conn,NOW,TZ,self.env,
                                                 settled_only=True,run_names=empty_resolve, declarations=DECLARATIONS)
        finally:
            conn.close()
        self.assertEqual(failed,{})
        self.assertEqual(tables,{name:full['tables'][name] for name in snapshot.HEALTH_TABLES})
        row=dict(zip(tables['health_sessions']['columns'],tables['health_sessions']['rows'][0]))
        self.assertEqual((row['turns'],row['tokens']),(2,2200))
