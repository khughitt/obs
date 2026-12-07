"""Compact report arithmetic, missingness and bounded terminal presentation."""
import copy
import re
import unittest
from unittest.mock import patch

from obs.reports import usage_trend
from obs.views import style
from support.usage_trend_fixture import overview_payload

SGR=re.compile(r'\x1b\[[0-9;]*m')
LONG='p'*90
PAINT=style.Painter(enabled=True,truecolor=True,
                    projects={'obs':('#9e83eb',141),LONG:('#112233',23)})


class UsageOverview(unittest.TestCase):
    def render(self,payload,width=80):
        return usage_trend.render(payload,compact=True,width=width)

    def requests(self,payload):
        return next(line for line in self.render(payload).splitlines() if line.startswith('Requests '))

    def test_unequal_bucket_populations(self):
        row=self.requests(overview_payload([(10,1,0.5,1),(90,3,1.5,3)]))
        self.assertIn('25 req',row)
        self.assertEqual(row.count('+200.0%[1]'),2)
        self.assertIn('4/4',row)
        self.assertNotIn('Adj mean',self.render(overview_payload([(10,1,0.5,1)])))

    def test_count_weighting_inside_each_half(self):
        # Equal weighting would produce raw +166.7%, adjusted +100%, both wrong.
        row=self.requests(overview_payload([(10,1,0.5,1),(60,3,1.5,3),
                                             (30,1,1.5,1),(150,3,2.5,3)]))
        self.assertIn('31.25 req',row)
        self.assertIn('+157.1%[4]',row)
        self.assertIn('+80.0%[4]',row)

    def test_wide_columns_align_even_with_longer_weighted_units(self):
        text=self.render(overview_payload([(10,1,.5,1),(60,3,1.5,3),
                                           (30,1,1.5,1),(150,3,2.5,3)]))
        rows=[line for line in text.splitlines() if '+157.1%[4]' in line]
        self.assertEqual(len(rows),6)
        self.assertEqual(len({row.index('+157.1%[4]') for row in rows}),1)

    def test_wide_columns_align_at_six_digit_token_means(self):
        text=self.render(overview_payload([(999990,1,.5,1),(999990,1,1.5,1)]))
        rows=[line for line in text.splitlines() if '+0.0%[1]' in line]
        self.assertEqual(len(rows),6)
        self.assertEqual(len({row.index('+0.0%[1]') for row in rows}),1)

    def test_raw_and_adjusted_sample_counts_differ(self):
        row=self.requests(overview_payload([(10,2,0.5,1),(60,3,1.5,2)]))
        self.assertIn('+300.0%[2]',row)
        self.assertIn('+200.0%[1]',row)
        self.assertIn('5/3',row)

    def test_partial_buckets_only_change_window_mean(self):
        p=overview_payload([(10,1,0.5,1),(90,3,1.5,3),(10000,1,100,1)],partial={'2026-11-03'})
        row=self.requests(p)
        self.assertIn('2.02k req',row)
        self.assertEqual(row.count('+200.0%[1]'),2)
        self.assertIn('2026-11-01',self.render(p))
        self.assertIn('2026-11-02',self.render(p))

    def test_odd_split_keeps_empty_intervening_bucket(self):
        row=self.requests(overview_payload([(10,1,0.5,1),(None,0,None,0),(30,1,1.5,1)]))
        self.assertEqual(row.count('+200.0%[1]'),2)
        self.assertIn('20 req',row)

    def test_weekly_short_window_explains_no_comparison(self):
        p=overview_payload([(10,1,1,1),(20,1,1,1),(30,1,1,1)],bucket='week',partial={'2026-11-01','2026-11-03'})
        text=self.render(p)
        self.assertIn('No comparison: fewer than two complete week buckets',text)
        self.assertIn('n/a',self.requests(p))
        self.assertNotIn('n/a[',self.requests(p))

    def test_empty_half_and_empty_harness_keep_unknown_values(self):
        p=overview_payload([(None,0,None,0),(10,1,1,1)])
        text=self.render(p)
        self.assertIn('earlier half has no sessions',text)
        self.assertIn('n/a[0]',self.requests(p))
        text=self.render(overview_payload([(None,0,None,0)],('claude-code','codex')))
        self.assertIn('Claude Code | sessions 0 | rated 0',text)
        self.assertIn('Codex | sessions 0 | rated 0',text)
        self.assertIn('n/a',text)

    def test_empty_window_keeps_selected_harness(self):
        p=overview_payload([],('codex',))
        p['window']['project']='empty-project'
        text=self.render(p)
        self.assertIn('empty-project',text)
        self.assertIn('Codex | sessions 0 | rated 0',text)
        self.assertNotIn('Claude Code |',text)

    def test_every_public_harness_has_a_heading(self):
        for harness, name in (('agy', 'Antigravity'), ('pi', 'Pi')):
            self.assertIn(f'{name} | sessions 0 | rated 0', self.render(overview_payload([], (harness,))))

    def test_zero_is_observed_but_zero_baseline_change_is_unknown(self):
        row=self.requests(overview_payload([(0,1,None,0),(10,1,1,1)]))
        self.assertIn('5 req',row)
        self.assertIn('n/a[1]',row)
        self.assertIn('n/a[0]',row)
        row=self.requests(overview_payload([(10,1,1,1),(0,1,0,1)]))
        self.assertEqual(row.count('-100.0%[1]'),2)

    def test_unrated_value_share_is_not_session_share(self):
        p=overview_payload([(100,20,1,18)])
        for row in p['rows']:
            row['n_rated']=18
            row['unrated_observed']=12
        text=self.render(p)
        self.assertIn('20/18',self.requests(p))
        self.assertIn('12.0%',self.requests(p))
        self.assertIn('Unrated % of observed total (values, not sessions)',text)

    def test_diagnostics_count_sessions_per_harness_and_omit_redundancy(self):
        p=overview_payload([(10,1,1,1),(20,1,2,1)],('claude-code','codex'))
        p['diagnostics']=[{'harness':'claude-code','session':'claude-code:a',
            'reason':'token_input_incomplete','column':c} for c in ('input','output')]
        p['diagnostics'] += [{'harness':'claude-code','session':f'claude-code:{i}',
                             'reason':reason} for i,reason in enumerate(('alpha','beta','gamma'))]
        p['diagnostics'] += [{'harness':'codex','session':'codex:a','reason':'request_evidence_missing'},
                            {'harness':'claude-code','reason':'no_identity'}]
        for reason in ('unrated_session','illustrative_weighting','weighting_basis_unestablished'):
            p['diagnostics'].append({'harness':'claude-code','session':'claude-code:a','reason':reason})
        text=self.render(p)
        claude,codex=text.split('Codex |',1)
        self.assertIn('alpha: 1 session',claude)
        self.assertIn('2 reasons omitted',claude)
        self.assertNotIn('request_evidence_missing',claude)
        self.assertIn('request_evidence_missing: 1 session',codex)
        self.assertNotIn('unrated_session',text)
        self.assertNotIn('illustrative_weighting',text)
        p['diagnostics']=p['diagnostics'][:2]
        self.assertIn('token_input_incomplete: 1 session',self.render(p))
        p['diagnostics']=[{'harness':'claude-code','reason':'no_identity'}]
        self.assertIn('no_identity: session count unknown',self.render(p))

    def test_complete_outputs_fit_width_and_line_budgets_once(self):
        for harnesses in (('claude-code',),('claude-code','codex')):
            p=overview_payload([(10,1,1,1)]*90,harnesses)
            for h in harnesses:
                for reason in ('token_input_incomplete','request_evidence_missing','orphan_child','cycle_child'):
                    row={'harness':h,'session':h+':a','reason':reason}
                    if reason in ('orphan_child','cycle_child'):
                        row['scope']='unresolved child; root project unknown'
                    p['diagnostics'].append(row)
            for width,cap in ((60,36 if len(harnesses)==1 else 60),
                              (80,26 if len(harnesses)==1 else 42),
                              (120,26 if len(harnesses)==1 else 42)):
                with self.subTest(harnesses=harnesses,width=width):
                    text=self.render(p,width)
                    lines=text.splitlines()
                    self.assertLessEqual(len(lines),cap)
                    self.assertTrue(all(len(line)<=width for line in lines))
                    self.assertEqual(lines[lines.index('Key')-1], '')
                    self.assertEqual(text.count('[n]:'),1)
                    for value in ('America/New_York','all projects','implementation',
                                  'scoping','Partial buckets','later tree activity','Missing usage'):
                        self.assertIn(value,text)
                    self.assertEqual(text.count('Weighted'),len(harnesses))

    def test_long_selection_wraps_without_losing_identity(self):
        p=overview_payload([(10,1,1,1)])
        p['window']['project']='a very long project selection with many separate words to wrap losslessly'
        text=self.render(p,60)
        self.assertIn(p['window']['project'],' '.join(text.split()))

    def test_detected_width_uses_standard_lookup_but_detail_path_is_unchanged(self):
        p=overview_payload([(10,1,1,1)])
        before=copy.deepcopy(p)
        with patch('shutil.get_terminal_size',return_value=(60,24)):
            self.assertEqual(usage_trend.render(p,compact=True),self.render(p,60))
        self.assertEqual(p,before)
        self.assertIn('Composition',usage_trend.render(p))
        self.assertIn('Skill summary',usage_trend.render(p))

    def test_outlier_vs_uniform_shift_in_compact_wide_and_narrow(self):
        import contextlib, tempfile
        from pathlib import Path
        from support.dashboard_fixtures import open_fixture
        from support.harness_metadata import DECLARATIONS
        from support.usage_trend_fixture import TZ, NOW, ms, session, response
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(open_fixture(Path(tmp)/'obs')) as conn:
            start=ms('2026-11-10T00:00:00-05:00')
            early=ms('2026-11-10T12:00:00+00:00')
            late=ms('2026-11-12T12:00:00+00:00')
            # Claude Code: uniform 3x shift ([10, 10] -> [30, 30, 30]) => Med chg +200.0%, Top chg +0.0%
            for i in (1,2):
                session(conn,i,f'cc-e{i}',harness='claude-code',start=early+i*1000,output=10)
            for i in (3,4,5):
                session(conn,i,f'cc-l{i}',harness='claude-code',start=late+i*1000,output=30)
            # Codex: single outlier tree ([10, 10] -> [10, 10, 70], plus 6 extras on requests) => Med chg +0.0%, Top chg +100.0%
            for i in (6,7):
                session(conn,i,f'cx-e{i}',harness='codex',start=early+i*1000,output=10)
            for i in (8,9):
                session(conn,i,f'cx-l{i}',harness='codex',start=late+i*1000,output=10)
            outlier_task=session(conn,10,'01b50000-aaaa-bbbb-cccc-dddddddddddd',
                                 harness='codex',start=late+10000,output=70)
            for seq in range(2,8):
                response(conn,10,'01b50000-aaaa-bbbb-cccc-dddddddddddd',
                         harness='codex',seq=seq,at=late+10000+seq,output=0)
            payload=usage_trend.report(conn,start_ms=start,now_ms=NOW,tz=TZ,declarations=DECLARATIONS)
            wide=self.render(payload,80)
            claude_wide,codex_wide=wide.split('Codex |',1)
            cc_out=next(l for l in claude_wide.splitlines() if l.startswith('Output '))
            self.assertIn('+200.0%[2]',cc_out)
            self.assertIn('+200.0%',cc_out)
            self.assertIn('+0.0%',cc_out)
            self.assertIn(f'top req: 01b50000 ({outlier_task}):',codex_wide)
            cx_out=next(l for l in codex_wide.splitlines() if l.startswith('Output '))
            self.assertIn('+200.0%[2]',cx_out)
            self.assertIn('+0.0%',cx_out)
            self.assertIn('+100.0%',cx_out)
            narrow=self.render(payload,60)
            self.assertTrue(all(len(l)<=60 for l in narrow.splitlines()))
            _,codex_narrow=narrow.split('Codex |',1)
            self.assertIn('med +0.0%',codex_narrow)
            self.assertIn('top +100.0%',codex_narrow)

    def test_single_session_half_and_tiny_change_cap_top_share(self):
        import contextlib, tempfile
        from pathlib import Path
        from support.dashboard_fixtures import open_fixture
        from support.harness_metadata import DECLARATIONS
        from support.usage_trend_fixture import TZ, NOW, ms, session
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(open_fixture(Path(tmp)/'obs')) as conn:
            start=ms('2026-11-10T00:00:00-05:00')
            early=ms('2026-11-10T12:00:00+00:00')
            late=ms('2026-11-12T12:00:00+00:00')
            # Earlier mean = (100 + 100) / 2 = 100; Later mean = (1 + 200) / 2 = 100.5 (delta +0.5, ex-top delta -99 => share +19900%)
            session(conn,1,'e1',start=early+1000,output=100)
            session(conn,2,'e2',start=early+2000,output=100)
            session(conn,3,'l1',start=late+1000,output=1)
            session(conn,4,'l2',start=late+2000,output=200)
            payload=usage_trend.report(conn,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
            chg=next(r for r in payload['changes'] if r['metric']=='output')
            self.assertAlmostEqual(chg['top_change_share'],199.0)
            wide=self.render(payload,80)
            self.assertTrue(all(len(l)<=80 for l in wide.splitlines()))
            out_line=next(l for l in wide.splitlines() if l.startswith('Output '))
            self.assertIn('>+999%',out_line)
            # Single-session half: leave-one-out leaves an empty half, so top share is n/a.
            single=overview_payload([(10,1,1,1),(30,1,3,1)])
            self.assertIsNone(next(r for r in single['changes'] if r['metric']=='requests')['top_change_share'])
            self.assertIn('n/a',self.requests(single))
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(open_fixture(Path(tmp)/'obs')) as conn:
            # Earlier [1, 200] (mean 100.5) -> Later [101, 101] (mean 101.0): delta +0.5, ex-top delta +100 => share -19900%
            session(conn,1,'e1',start=early+1000,output=1)
            session(conn,2,'e2',start=early+2000,output=200)
            session(conn,3,'l1',start=late+1000,output=101)
            session(conn,4,'l2',start=late+2000,output=101)
            neg=usage_trend.report(conn,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
            self.assertAlmostEqual(next(r for r in neg['changes'] if r['metric']=='output')['top_change_share'],-199.0)
            neg_wide=self.render(neg,80)
            self.assertTrue(all(len(l)<=80 for l in neg_wide.splitlines()))
            self.assertIn('<-999%',next(l for l in neg_wide.splitlines() if l.startswith('Output ')))

    def test_top_tree_header_names_masked_drop_and_ranks_zero_baseline_spike(self):
        import contextlib, tempfile
        from pathlib import Path
        from support.dashboard_fixtures import open_fixture
        from support.harness_metadata import DECLARATIONS
        from support.usage_trend_fixture import TZ, NOW, ms, session
        start=ms('2026-11-10T00:00:00-05:00')
        early=ms('2026-11-10T12:00:00+00:00')
        late=ms('2026-11-12T12:00:00+00:00')
        # Masked drop: [30, 30, 30] -> [10, 10, 70] has delta_all == 0 (top_change_share None),
        # yet ex-top mean change is -66.7%; header must still name the masking outlier.
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(open_fixture(Path(tmp)/'obs')) as conn:
            for i in (1,2,3):
                session(conn,i,f'e{i}',start=early+i*1000,output=30)
            for i in (4,5):
                session(conn,i,f'l{i}',start=late+i*1000,output=10)
            mask_task=session(conn,6,'01b50000-9999-8888-7777-666666666666',start=late+6000,output=70)
            p=usage_trend.report(conn,start_ms=start,now_ms=NOW,tz=TZ,harness='claude-code',declarations=DECLARATIONS)
            chg=next(r for r in p['changes'] if r['metric']=='output')
            self.assertEqual(chg['mean_change_pct'],0.0)
            self.assertIsNone(chg['top_change_share'])
            self.assertAlmostEqual(chg['mean_change_ex_top_pct'],-200/3)
            self.assertIn(f'top out: 01b50000 ({mask_task}):',self.render(p,80))
        # Zero-percentage-shift drop [10, 100] -> [0, 0] on output must not outrank a [0, 0] -> [0, 5000] cache_read spike.
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(open_fixture(Path(tmp)/'obs')) as conn:
            session(conn,1,'e1',harness='codex',start=early+1000,output=10)
            session(conn,2,'e2',harness='codex',start=early+2000,output=100)
            session(conn,3,'l1',harness='codex',start=late+1000,output=0)
            spike_task=session(conn,4,'deadbeef-1111-2222-3333-444444444444',harness='codex',start=late+2000,output=0)
            conn.execute('UPDATE turns SET cached_tokens=5000 WHERE file_id=4')
            p2=usage_trend.report(conn,start_ms=start,now_ms=NOW,tz=TZ,harness='codex',declarations=DECLARATIONS)
            self.assertIn(f'top cache: deadbeef ({spike_task}):',self.render(p2,80))


class ColoredOverview(unittest.TestCase):
    def payload(self,project='obs'):
        p=overview_payload([(10,1,1,1)]*4,('claude-code','codex'))
        p['window']['project']=project
        p['diagnostics'].append({'harness':'codex','session':'codex:a','reason':'token_input_incomplete'})
        return p

    def test_color_is_decoration_over_identical_plain_layout(self):
        p=self.payload()
        for width in (60,80,120):
            with self.subTest(width=width):
                plain=usage_trend.render(p,compact=True,width=width)
                painted=usage_trend.render(p,compact=True,width=width,painter=PAINT)
                self.assertNotEqual(painted,plain)
                self.assertEqual(SGR.sub('',painted),plain)
                self.assertEqual(usage_trend.render(p,compact=True,width=width,painter=style.PLAIN),plain)
                for expected in ('\x1b[1mUsage overview\x1b[0m',
                                 '\x1b[1;38;2;217;126;56mClaude Code\x1b[0m',
                                 '\x1b[1;38;2;75;153;215mCodex\x1b[0m',
                                 '\x1b[38;2;158;131;235mobs\x1b[0m',
                                 '\x1b[38;2;182;139;22mtoken_input_incomplete\x1b[0m',
                                 '\x1b[2mn/a\x1b[0m',
                                 "\x1b[2m[n]: smaller half's"):
                    self.assertIn(expected,painted)

    def test_raw_change_uses_a_parenthesis_and_small_nonzero_deltas_keep_their_sign(self):
        payload = overview_payload([(10, 1, 1, 1), (10.001, 1, 0.9999, 1)])
        lines = usage_trend.render(payload, compact=True, width=120).splitlines()
        row = next(line for line in lines if line.startswith("Requests "))
        self.assertIn("10 req (+<0.1%[1])", row)
        self.assertIn("−<0.1%[1]", row)
        self.assertEqual(lines[lines.index("Key") - 1], "")

    def test_narrow_overview_keeps_value_and_unit_together(self):
        payload = overview_payload([(25, 1, 1, 1), (25.001, 1, 1, 1)])
        plain = usage_trend.render(payload, compact=True, width=18)
        self.assertIn("25 tok", plain)
        self.assertNotIn("25\ntok", plain)
        self.assertEqual(SGR.sub('', usage_trend.render(payload, compact=True, width=18, painter=PAINT)),
                         plain)

    def test_unknown_width_and_wide_glyphs_preserve_the_selected_project(self):
        project = "漢" * 48
        payload = self.payload(project)
        with patch("shutil.get_terminal_size", side_effect=lambda fallback: fallback):
            actual = usage_trend.render(payload, compact=True)
        self.assertEqual(actual, usage_trend.render(payload, compact=True, width=100))
        self.assertEqual(actual, SGR.sub("", usage_trend.render(payload, compact=True, painter=PAINT,
                                                              width=100)))
        self.assertEqual(actual.count("漢"), 48)
        self.assertTrue(all(len(line) + line.count("漢") <= 100 for line in actual.splitlines()))

    def test_unknown_project_and_unselected_scope_stay_unstyled(self):
        for project in (None,'unassigned'):
            painted=usage_trend.render(self.payload(project),compact=True,width=80,painter=PAINT)
            self.assertNotIn('38;2;158;131;235',painted)
            self.assertNotIn('38;2;17;34;51',painted)

    def test_unbroken_identifier_hard_wraps_losslessly(self):
        p=self.payload(LONG)
        for width in (60,80):
            for painter in (style.PLAIN,PAINT):
                with self.subTest(width=width,painted=painter.enabled):
                    text=usage_trend.render(p,compact=True,width=width,painter=painter)
                    lines=SGR.sub('',text).splitlines()
                    self.assertTrue(all(len(line)<=width for line in lines),lines[:3])
                    self.assertIn(LONG,''.join(lines))
                    if painter.enabled:
                        self.assertGreaterEqual(text.count('\x1b[38;2;17;34;51m'),2)

    def test_control_whitespace_in_a_selection_keeps_offsets(self):
        p=self.payload('a\tb\nc')
        for painter in (style.PLAIN,PAINT):
            text=usage_trend.render(p,compact=True,width=60,painter=painter)
            self.assertIn('project a b c',' '.join(SGR.sub('',text).split()))
