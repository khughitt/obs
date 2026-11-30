import datetime as dt
from pathlib import Path
import unittest
from unittest.mock import patch

from obs.dashboard import health_view as view, snapshot
from support.dashboard_fixtures import NOW, TZ, ms

SESSION_COLUMNS = ['session','harness','model','start_ms','turns','tokens','active_seconds',
                   'calls','errors','interrupted','compacted']


def table(columns, rows=()):
    return {'columns':columns, 'rows':list(rows)}


def fixture(value=250000, n=10, history=10):
    values = [200000,200000,210000,220000,230000,240000,250000,260000,260000,260000]
    rows = []
    for day, tokens in enumerate(values[:history],15):
        rows.extend([[f'old-{day}-{i}','claude-code','opus',ms(2026,9,day),40,tokens,600,100,1,0,0]
                     for i in range(3)])
    rows.extend([[f'new-{i}','claude-code','opus',ms(2026,9,26,9),41,value,900,10,1,1,0]
                 for i in range(n)])
    return {'host':'fixture','built_at_ms':NOW,'tz':str(TZ),
            'index':{'last_complete_run_ms':NOW-60000},
            'measures':[{'harness':'claude-code','measure':'turns','available':True},
                        {'harness':'claude-code','measure':'hook_runs','available':True},
                        {'harness':'codex','measure':'hook_runs','available':False}],
            'tables':{
                'health_sessions':table(SESSION_COLUMNS,rows),
                'health_hooks':table(['harness','at_ms','blocked','hook_ms']),
                'health_daily':table(['day','harness','tokens','calls','errors'],
                                    [['2026-09-26','claude-code',1000,5,1]]),
                'health_markers':table(['day','kind','harness','text']),
                'health_commits':table(['day','project','hash','subject'])}}


class HealthView(unittest.TestCase):
    def cell(self, value=250000, n=10, history=10):
        return view.health(fixture(value,n,history),'24h')['rows'][0]['cells']['tokens']

    def test_a_cell_inside_the_band_is_neutral(self):
        cell=self.cell()
        self.assertEqual((cell['value'],cell['normal'],cell['band'],cell['n'],cell['state']),
                         (250000,235000,[200000,260000],10,'neutral'))

    def test_a_cell_above_is_high(self):
        self.assertEqual(self.cell(270000)['state'],'high')

    def test_a_cell_beyond_one_band_width_is_far_high(self):
        self.assertEqual(self.cell(330000)['state'],'far_high')

    def test_a_cell_beyond_one_band_width_is_far_low(self):
        self.assertEqual(self.cell(130000)['state'],'far_low')

    def test_band_edges_and_far_threshold_are_inclusive(self):
        for value, state in ((200000,'neutral'),(260000,'neutral'),(190000,'low'),
                             (320000,'high'),(140000,'low')):
            with self.subTest(value=value):
                self.assertEqual(self.cell(value)['state'],state)

    def test_a_row_under_ten_sessions_is_dim(self):
        self.assertEqual(self.cell(330000,n=9)['state'],'dim')

    def test_small_current_cohorts_are_unfolded_without_other(self):
        h=view.health(fixture(n=4),'24h')
        self.assertEqual([(r['model'],r['sessions']) for r in h['rows']],[('opus',4)])
        self.assertNotIn('other',h)
        self.assertEqual(h['rows'][0]['cells']['tokens']['state'],'dim')

    def test_historical_only_cohort_is_absent(self):
        snap=fixture(n=1)
        snap['tables']['health_sessions']['rows'][-1][2]='current'
        h=view.health(snap,'24h')
        self.assertEqual([(r['model'],r['sessions']) for r in h['rows']],[('current',1)])

    def test_fewer_than_seven_qualifying_days_is_no_normal(self):
        self.assertEqual(self.cell(history=6)['state'],'no_normal')

    def test_a_new_model_without_history_is_no_normal_and_a_vanished_one_has_no_row(self):
        snap=fixture()
        for row in snap['tables']['health_sessions']['rows'][-10:]:
            row[2]='new-model'
        rows=view.health(snap,'24h')['rows']
        self.assertEqual([r['model'] for r in rows],['new-model'])
        self.assertEqual(rows[0]['cells']['tokens']['state'],'no_normal')

    def test_the_window_ends_at_the_build_not_the_viewing_time(self):
        snap=fixture()
        with patch.object(snapshot,'read_snapshot',return_value=snap):
            a=snapshot.summary(Path('/missing'),Path('/unused'),NOW)
            b=snapshot.summary(Path('/missing'),Path('/unused'),NOW+7200000)
        self.assertEqual(a['health']['rows'],b['health']['rows'])
        self.assertEqual(b['snapshot']['age_ms'],7200000)

    def test_session_count_carries_no_state(self):
        self.assertEqual(view.health(fixture(),'24h')['rows'][0]['sessions'],10)

    def test_words_is_unavailable_without_private_provenance(self):
        cell=view.health(fixture(),'24h')['rows'][0]['cells']['words']
        self.assertEqual((cell['value'],cell['state'],cell['waiting_on']),
                         (None,'unavailable',''))

    def test_codex_hooks_are_unavailable(self):
        hooks={h['harness']:h for h in view.health(fixture(),'24h')['hooks']}
        self.assertEqual(hooks['codex']['hook_ms']['state'],'unavailable')
        self.assertEqual(hooks['codex']['blocked_share']['state'],'unavailable')

    def test_hook_rows_say_whether_their_harness_records_hook_runs(self):
        snap=fixture()
        snap['measures'].append({'harness':'agy','measure':'turns','available':True})
        hooks={h['harness']:h['recorded'] for h in view.health(snap,'24h')['hooks']}
        # agy has no hook_runs entry: a snapshot that cannot say is unknown, not unrecorded.
        self.assertEqual(hooks,{'agy':None,'claude-code':True,'codex':False})

    def test_one_failed_table_leaves_the_other_components(self):
        snap=fixture()
        del snap['tables']['health_hooks']
        h=view.health(snap,'24h')
        self.assertIsNone(h['hooks'])
        self.assertEqual(h['missing'],['health_hooks'])
        for name in ('rows','daily','trend_markers','markers','commits'):
            self.assertIsNotNone(h[name],name)

    def test_a_pre_change_snapshot_lists_missing_tables(self):
        snap=fixture(); snap['tables']={}
        h=view.health(snap,'24h')
        self.assertEqual(set(h['missing']),set(snapshot.HEALTH_TABLES))
        for name in ('rows','hooks','daily','trend_markers','markers','commits'):
            self.assertIsNone(h[name],name)

    def test_7d_and_30d_use_the_thirty_days_before_their_start(self):
        for window, first, last in (('7d','2026-08-20','2026-09-18'),
                                    ('30d','2026-07-28','2026-08-26')):
            with self.subTest(window=window):
                start=NOW-view.WINDOWS[window]*86400000
                days=view._normal_days(start,TZ)
                self.assertEqual((len(days),days[0],days[-1]),(30,first,last))

    def test_the_normal_uses_whole_calendar_days_before_the_window_start_day(self):
        days=view._normal_days(NOW-86400000,TZ)
        expected=['2026-08-26','2026-08-27','2026-08-28','2026-08-29','2026-08-30','2026-08-31',
                  '2026-09-01','2026-09-02','2026-09-03','2026-09-04','2026-09-05','2026-09-06',
                  '2026-09-07','2026-09-08','2026-09-09','2026-09-10','2026-09-11','2026-09-12',
                  '2026-09-13','2026-09-14','2026-09-15','2026-09-16','2026-09-17','2026-09-18',
                  '2026-09-19','2026-09-20','2026-09-21','2026-09-22','2026-09-23','2026-09-24']
        self.assertEqual(days,expected)
        self.assertEqual(len(days),30)
        snap=fixture()
        snap['tables']['health_sessions']['rows'] += [
            [f'gap-{i}','claude-code','opus',ms(2026,9,25,10),100,999999,600,1,0,0,0]
            for i in range(10)]
        self.assertEqual(view.health(snap,'24h')['rows'][0]['cells']['tokens'],self.cell())

    def test_rates_pool_counts_instead_of_averaging_session_rates(self):
        snap=fixture()
        for i,row in enumerate(snap['tables']['health_sessions']['rows'][-10:]):
            row[7:9]=[100,1] if i else [1,1]
        cell=view.health(snap,'24h')['rows'][0]['cells']['tool_err']
        self.assertAlmostEqual(cell['value'],10/901)

    def test_hook_window_is_rolling_by_turn_end_time(self):
        snap=fixture()
        snap['tables']['health_hooks']['rows']=[
            ['claude-code',NOW-86400001,1,999],['claude-code',NOW-86400000,0,40],
            ['claude-code',NOW,1,60],['claude-code',NOW+1,1,999]]
        hook=view.health(snap,'24h')['hooks'][0]
        self.assertEqual((hook['blocked_share']['value'],hook['hook_ms']['value'],
                          hook['hook_ms']['n']),(.5,50,2))

    def test_daily_errors_leave_out_unrecorded_harnesses(self):
        snap=fixture()
        snap['tables']['health_daily']['rows'] += [['2026-09-26','other',2000,100,None]]
        del snap['tables']['health_commits']
        daily=view.health(snap,'24h')['daily']
        self.assertEqual(len(daily),30)
        self.assertEqual(daily[-1],{'day':'2026-09-26','tokens':3000,'error_rate':.2,'commits':None})

    def test_window_changes_marker_span_and_diagnostics_survive(self):
        snap=fixture()
        snap['tables']['health_markers']['rows']=[['2026-09-01','model','codex','old'],
                                                ['2026-09-26','model','codex','new']]
        snap['tables']['health_markers']['diagnostics']=[{'kind':'context_unavailable'}]
        self.assertEqual([m['text'] for m in view.health(snap,'24h')['markers']],['new'])
        self.assertEqual([m['text'] for m in view.health(snap,'24h')['trend_markers']],['old','new'])
        self.assertEqual([m['text'] for m in view.health(snap,'30d')['markers']],['old','new'])
        self.assertEqual(len(view.health(snap,'24h')['diagnostics']),1)
