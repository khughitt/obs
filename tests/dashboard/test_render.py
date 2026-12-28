from types import SimpleNamespace
from copy import deepcopy
import os
import re
import unittest
from unittest.mock import patch

from obs.dashboard import health_view, render
from dashboard.test_health_view import fixture as health_fixture
from support.health_render import payload, unboxed


class Render(unittest.TestCase):
    def test_four_panels_in_order_without_blank_lines(self):
        text=render.render_health(payload(),False)
        self.assertIn('2 elapsed deferrals', text)
        tops=[line for line in text.splitlines() if line.startswith('╭')]
        self.assertEqual(len(tops),4)
        for line,title in zip(tops,['obs · last 24h · typical session','hooks · turn-end samples',
                                    '30 days · trend and change markers','elsewhere']):
            self.assertTrue(line.startswith('╭─ '+title+' ─'))
        self.assertNotIn('',text.splitlines())
        self.assertTrue(text.splitlines()[-1].startswith('╰─ obs · fixture · built 12 min ago'))

    def test_footer_moves_below_its_border_when_it_does_not_fit(self):
        lines=render.render_health(payload(),False,width=40).splitlines()
        last=max(i for i,line in enumerate(lines) if line.startswith('╰'))
        self.assertEqual(lines[last],'╰'+'─'*38+'╯')
        self.assertEqual(' '.join(lines[last+1:]),'obs · fixture · built 12 min ago · index 13 min old')
        self.assertTrue(all(len(line)<=40 for line in lines[last+1:]))

    def test_keys_sit_below_a_divider(self):
        p=self.small_cohorts([4,3,3])
        lines=render.render_health(p,False).splitlines()
        key=next(i for i,line in enumerate(lines) if 'medians:' in line)
        self.assertTrue(lines[key-1].startswith('├'))
        self.assertTrue(any('other:' in line for line in lines[:key-1]))
        trend=next(i for i,line in enumerate(lines) if '· recorded zero' in line)
        self.assertTrue(lines[trend-1].startswith('├'))
        self.assertTrue(any(line.startswith('├─ recent changes · versions/instructions/configuration ─') for line in lines))

    def test_freshness_warnings_lead_at_every_width(self):
        p=payload();p['snapshot'].update(stale=True,index_age_ms=None)
        for width in [100,45,24,20]:
            with self.subTest(width=width):
                lines=render.render_health(p,False,width=width).splitlines()
                if width==100:
                    self.assertIn('STALE',lines[0]);self.assertIn('index age unknown',lines[0])
                elif width==45:
                    self.assertTrue(lines[0].startswith('╭─ obs · STALE · index age unknown ─'))
                    self.assertTrue(lines[1].startswith('│ last 24h · typical session'))
                elif width==24:self.assertEqual(lines[0],'STALE; index age unknown')
                else:self.assertEqual(lines[:2],['STALE;','index age unknown'])
        p['snapshot']['index_age_ms']=0
        self.assertTrue(render.render_health(p,False,width=30).startswith('╭─ obs · STALE ─'))
        self.assertEqual(render.render_health(p,False,width=14).splitlines()[0],'STALE')

    def test_each_panel_names_its_own_missing_table(self):
        p=payload();p['health'].update(rows=None,hooks=None,daily=None,markers=None,trend_markers=None,
            commits=None,missing=['health_sessions','health_hooks','health_daily','health_markers','health_commits'])
        text=render.render_health(p,False)
        panels=text.split('╭')[1:]
        self.assertEqual(len(panels),4)
        for table,index in [('health_sessions',0),('health_hooks',1),('health_daily',2),
                            ('health_markers',2),('health_commits',2)]:
            self.assertIn(table+': not built; run obs dashboard build',panels[index])
        self.assertNotIn('medians:',text)

    def test_words_column_hides_until_a_reading_exists(self):
        p=payload();before=deepcopy(p)
        text=render.render_health(p,False,width=180)
        self.assertNotIn('words',text)
        self.assertEqual(p,before)
        p['health']['rows'][0]['cells']['words']['value']=42
        text=render.render_health(p,False,width=180)
        self.assertIn('words',text)
        self.assertIn('42',next(l for l in unboxed(text) if l.startswith('claude-code')))

    def test_colour_strips_to_plain_in_both_layouts(self):
        p=self.live_like()
        for row in p['health']['rows']:
            for cell in row['cells'].values():cell['normal']=cell['value']
        for width in [100,180]:
            with self.subTest(width=width):
                colored=render.render_health(p,True,width=width)
                self.assertEqual(re.sub(r'\x1b\[[0-9;]*m','',colored),render.render_health(p,False,width=width))
                self.assertIn('\x1b[2m╭',colored)

    def test_narrow_two_line_colour_strips_to_plain_with_blank_final_comparison(self):
        p = payload()
        rows = p['health']['rows']
        rows[0].update(harness='codex', model='gpt-6.1-sol', sessions=22)
        rows[1].update(harness='claude-code', model='claude-opus-5-5', sessions=7)
        rows.append(deepcopy(rows[1]))
        rows[2].update(harness='claude-code', model='claude-fable-5-2', sessions=4)
        for row in rows:
            for cell in row['cells'].values():
                cell.update(n=row['sessions'], normal=cell['value'])
        rows[0]['cells']['tokens'].update(value=233000, normal=192000, state='high')
        rows[0]['cells']['interr'].update(value=0.12, normal=0.05, state='far_high')
        rows[0]['cells']['compact_unknown'].update(value=0.15, normal=0.05, state='far_high')
        rows[1]['cells']['interr']['normal'] = None
        rows[1]['cells']['compact_unknown']['normal'] = None

        hooks = p['health']['hooks']
        hooks[0]['blocked_share'].update(n=22, normal=0.005, state='high')
        hooks[0]['hook_ms'].update(value=240, n=22, normal=200, state='far_high')
        hooks[1].update(
            harness='claude-code',
            recorded=True,
            blocked_share={'value': 0.01, 'normal': 0.01, 'band': None, 'n': 7, 'state': 'dim'},
            hook_ms={'value': 180, 'normal': None, 'band': None, 'n': 7, 'state': 'dim'},
        )
        hooks.append({
            'harness': 'codex',
            'recorded': True,
            'blocked_share': {'value': 0.02, 'normal': 0.01, 'band': None, 'n': 4, 'state': 'dim'},
            'hook_ms': {'value': 150, 'normal': 140, 'band': None, 'n': 4, 'state': 'dim'},
        })

        seen_two_line = {'session': False, 'compaction': False, 'hooks': False}
        for width in (50, 60, 66, 70, 71):
            with self.subTest(width=width):
                plain = render.render_health(p, False, width=width)
                colored = render.render_health(p, True, width=width)
                self.assertIn('opus-5-5', plain)
                self.assertIn('fable-5-2', plain)
                if '│     turns  ' in plain:
                    seen_two_line['session'] = True
                if '│     idle observed  ' in plain:
                    seen_two_line['compaction'] = True
                if '│     blocked  ' in plain:
                    seen_two_line['hooks'] = True
                stripped = re.sub(r'\x1b\[[0-9;]*m', '', colored)
                self.assertEqual(stripped, plain)
                content = [line for line in stripped.splitlines() if line.startswith('│ ')]
                self.assertTrue(content)
                self.assertTrue(all(line.endswith('│') and len(line) == width for line in content))
                colored_lines = colored.splitlines()
                comp_start = next(i for i, line in enumerate(colored_lines)
                                  if 'compaction incidence by session tree' in line)
                hooks_start = next(i for i, line in enumerate(colored_lines)
                                   if 'hooks · turn-end samples' in line)
                trend_start = next(i for i, line in enumerate(colored_lines)
                                   if '30 days · trend and change markers' in line)
                self.assertIn('\x1b[2m0%\x1b[0m', '\n'.join(colored_lines[:comp_start]))
                self.assertIn('\x1b[2m0%\x1b[0m', '\n'.join(colored_lines[comp_start:hooks_start]))
                self.assertIn('\x1b[2m180 ms\x1b[0m', '\n'.join(colored_lines[hooks_start:trend_start]))
                cohort_panels = '\n'.join(colored_lines[:trend_start])
                trailing_painted_spaces = [
                    m.group(0)
                    for m in re.finditer(r'\x1b\[[0-9;]*m[^\x1b]* \x1b\[0m', cohort_panels)
                    if not re.sub(r'\x1b\[[0-9;]*m', '', m.group(0)).endswith(('│ ', '─ '))
                ]
                self.assertEqual(trailing_painted_spaces, [])
        self.assertEqual(seen_two_line, {'session': True, 'compaction': True, 'hooks': True})

    def test_narrow_panel_keeps_its_right_border_and_all_graph_days(self):
        text=render.render_health(payload(),False,width=45)
        self.assertIn('229k',text)
        content=[line for line in text.splitlines() if line.startswith('│ ')]
        self.assertTrue(content)
        self.assertTrue(all(line.endswith('│') and len(line)==45 for line in content))
        graph = render._graphs(payload()['health'], 2, 36, False)
        self.assertTrue(any(len(line)==30 for line in graph))

    def test_wide_marker_cells_and_graph_lines_count_toward_the_fold(self):
        from obs.views.table import display_width

        p = self.small_cohorts([3,3,3])
        p['health']['markers'] = [{'day':'2026-09-25','text':'漢'*42}]
        width = 40
        full = render.render_health(p,False,width=width)
        height = len(full.splitlines())
        self.assertNotIn('other:', render.render_health(p,False,width=width,terminal_rows=height+1))
        narrow = render.render_health(p,False,width=width,terminal_rows=height)
        self.assertIn('other:', narrow)
        self.assertIn('recorded zero', narrow)
        self.assertIn('漢', narrow)
        self.assertTrue(all(display_width(line)<=width for line in narrow.splitlines()))
        self.assertTrue(all(line.endswith('│') for line in narrow.splitlines() if line.startswith('│')))

    def test_viewport_folding_counts_borders_and_two_line_cohorts(self):
        p=self.small_cohorts([3,3,3])
        for row in p['health']['rows']:row['model']='long-model-name-for-two-line-layout'
        full=render.render_health(p,False,width=100)
        self.assertIn('│     turns',full)
        height=len(full.splitlines())
        text=render.render_health(p,False,width=100,terminal_rows=height)
        self.assertIn('other: 2 cohorts · 6 sessions',text)
        self.assertIn('h0',text)
        self.assertLessEqual(len(text.splitlines()),height-1)
        self.assertNotIn('other:',render.render_health(p,False,width=100,terminal_rows=height+1))

    def test_old_markers_reach_the_trend_without_widening_recent_details(self):
        snap=health_fixture()
        snap['tables']['health_markers']['rows']=[
            ['2026-08-27','model','codex','outside marker'],
            ['2026-09-01','model','codex','old marker'],
            ['2026-09-25','harness_version','codex','recent marker']]
        p=payload();p['health']=health_view.health(snap,'24h')
        text=render.render_health(p,False)
        line=next(line for line in unboxed(text) if line.lstrip().startswith('changes'))
        strip=line[line.index('changes')+9:].ljust(30)
        self.assertEqual((len(strip),strip[4],strip[28]),(30,'m','v'))
        self.assertNotIn('old marker',text)
        self.assertNotIn('outside marker',text)
        self.assertIn('recent marker',text)
        for window,expected in (('7d',['recent marker']),('30d',['old marker','recent marker'])):
            with self.subTest(window=window):
                h=health_view.health(snap,window)
                self.assertEqual([m['text'] for m in h['markers']],expected)
                self.assertEqual(render.render_changes(h).count('marker'),len(expected))

    def test_health_has_separate_aligned_identity_and_metric_columns(self):
        text=render.render_health(payload(),False,width=160)
        lines=unboxed(text)
        header=next(line for line in lines if line.startswith('harness') and 'model' in line)
        row=next(line for line in lines if line.startswith('claude-code'))
        self.assertNotIn('harness / model',text)
        self.assertEqual(header.index('model'),row.index('opus-5-5'))
        self.assertIn('229k',row)
        self.assertTrue(row.endswith('no normal'))
        self.assertIn('typical session',text)

    def test_compaction_incidence_table_follows_a_labelled_divider(self):
        text=render.render_health(payload(),False,width=160)
        start=next(i for i,line in enumerate(text.splitlines())
                   if line.startswith('├─ compaction incidence by session tree ─'))
        table=unboxed(text)[start+1:start+4]
        for label in ('idle observed','idle inferred','pressure inferred','unknown'):
            self.assertIn(label,table[0])
        self.assertRegex(table[1],r'claude-code\s+opus-5-5\s+55\s+4%\s+0%\s+0%\s+0%')
        self.assertRegex(table[2],r'codex\s+gpt-6.1-sol\s+13\s+0%\s+0%\s+8%\s+0%')

    def test_out_of_band_cells_get_arrows_without_colour(self):
        p=payload(); cells=p['health']['rows'][0]['cells']
        cells['tokens']['state']='far_high';cells['turns']['state']='low'
        text=render.render_health(p,False)
        self.assertIn('229k↑↑',text);self.assertIn('41↓',text)
        self.assertNotIn('\x1b',text)

    def test_colour_keeps_arrows_and_identical_plain_layout(self):
        p=payload();p['health']['rows'][0]['cells']['tokens']['state']='far_high'
        p['health']['rows'][0]['cells']['turns']['state']='high'
        p['health']['rows'][1]['cells']['active']['state']='dim'
        text=render.render_health(p,True)
        self.assertIn('\x1b[1;38;5;160m',text)
        self.assertIn('\x1b[38;5;138m',text)
        self.assertIn('↑↑',text)
        self.assertEqual(re.sub(r'\x1b\[[0-9;]*m','',text),render.render_health(p,False))
        self.assertIn('\x1b[2m',text.splitlines()[0])

    def test_default_width_keeps_regular_labels_and_cells_within_one_hundred_columns(self):
        text=render.render_health(payload(),False)
        self.assertTrue(all(len(line)<=100 for line in text.splitlines()))

    def test_a_missing_component_names_the_rebuild_and_the_rest_renders(self):
        p=payload();p['health']['hooks']=None;p['health']['missing']=['health_hooks']
        text=render.render_health(p,False)
        self.assertIn('health_hooks: not built; run obs dashboard build',text)
        self.assertIn('opus-5-5',text);self.assertIn('tokens/day',text)

    def test_comparisons_are_available_at_five_and_outlier_marks_start_at_ten(self):
        for n in (1,4,5,9,10):
            with self.subTest(n=n):
                p=payload();p['health']['rows']=p['health']['rows'][:1]
                row=p['health']['rows'][0];row['sessions']=n
                for cell in row['cells'].values():cell['n']=n
                row['cells']['tokens'].update(normal=199000,state='far_high')
                text=render.render_health(p,False,width=180)
                self.assertEqual(text.count('(+30k)'),int(n>=5))
                self.assertEqual('229k↑↑' in text,n>=10)
                self.assertEqual('low n' in next(l for l in unboxed(text) if l.startswith('claude-code')),n<10)
                if n>=5:self.assertIn('+30k',text)
                if 5<=n<10:self.assertIn('\x1b[2m',render.render_health(p,True,width=180))

    def test_partial_normals_are_annotated_once_without_empty_parentheticals(self):
        p=payload();p['health']['rows']=p['health']['rows'][:1]
        row=p['health']['rows'][0];row['cells']['tokens']['normal']=199000
        text=render.render_health(p,False,width=180)
        absolute=next(l for l in unboxed(text) if l.startswith('claude-code'))
        self.assertTrue(absolute.endswith('partial'))
        self.assertIn('(+30k)',absolute)
        self.assertEqual(absolute.count('('),1)
        self.assertNotIn('(–)',absolute)
        row['cells']['tokens']['normal']=None
        absolute=next(l for l in unboxed(render.render_health(p,False,width=180)) if l.startswith('claude-code'))
        self.assertNotIn('(',absolute)

    def test_wrapped_identities_notes_and_colour_reset_on_each_line(self):
        p=payload();p['health']['rows']=p['health']['rows'][:1]
        p['health']['rows'][0]['model']='claude-'+('long-model-'*6)
        plain=render.render_health(p,False,width=85)
        colored=render.render_health(p,True,width=85)
        self.assertEqual(re.sub(r'\x1b\[[0-9;]*m','',colored),plain)
        self.assertNotIn('…',plain[:plain.index('hooks')])
        self.assertGreater(len(plain.splitlines()),len(unboxed(render.render_health(payload(),False))))
        for line in colored.splitlines():
            if '\x1b[' in line:self.assertTrue(line.rsplit('\x1b[',1)[1].startswith('0m'))

    def test_hooks_use_inline_deltas_and_shared_turn_end_samples(self):
        p=payload();hook=p['health']['hooks'][0]
        for name in ('blocked_share','hook_ms'):hook[name]['n']=5
        hook['hook_ms']['normal']=200
        text=render.render_health(p,False,width=180)
        hook_text=text[text.index('hooks'):]
        header=next(l for l in unboxed(hook_text) if 'blocked' in l)
        absolute=next(l for l in unboxed(hook_text) if l.startswith('claude-code'))
        self.assertIn('5',absolute)
        self.assertIn('210 ms (+10 ms)',absolute)
        self.assertIn('turn-end samples',hook_text)
        self.assertIn('low n; partial',absolute)
        self.assertIn('ms/turn end',header)

    def test_unknown_identities_are_neutral_and_known_hues_select_colour_depth(self):
        p=payload();p['health']['rows']=p['health']['rows'][:1];p['health']['hooks']=[]
        p['health']['rows'][0].update(harness='unknown', model='unidentified')
        self.assertNotIn('\x1b[38;',render.render_health(p,True,width=160))
        p['health']['rows'][0]['harness']='claude-code'
        self.assertIn('\x1b[38;5;166m',render.render_health(p,True,width=160))
        self.assertIn('\x1b[38;2;217;126;56m',render.render_health(p,True,width=160,truecolor=True))

    def live_like(self):
        p=payload();rows=p['health']['rows']
        rows[0].update(harness='codex',model='gpt-6.1-sol',sessions=24)
        rows[1].update(harness='claude-code',model='claude-fable-5-2',sessions=10)
        for row in rows:
            for cell in row['cells'].values():cell['n']=row['sessions']
            row['cells']['tokens']['normal']=199000
        rows[0]['cells']['tokens']['state']='high'
        return p

    def test_identity_columns_take_natural_widths_when_they_fit(self):
        lines=unboxed(render.render_health(self.live_like(),False,width=200))
        header=next(l for l in lines if l.startswith('harness') and 'model' in l)
        row=next(l for l in lines if l.startswith('claude-code'))
        self.assertEqual(header.index('model'),row.index('fable-5-2'))
        self.assertTrue(any(l.startswith('codex') and '(+30k)' in l for l in lines))
        self.assertTrue(all(len(l)<=200 for l in lines))

    def test_identity_lines_wrap_whole_labels_when_table_does_not_fit(self):
        lines=unboxed(render.render_health(self.live_like(),False,width=86))
        self.assertIn('codex · gpt-6.1-sol · 24 sessions · partial',lines)
        self.assertIn('claude-code · fable-5-2 · 10 sessions · partial',lines)
        self.assertTrue(any(l.startswith('    turns') for l in lines))
        self.assertFalse(any(l.strip() in ('code','normal','s') for l in lines))

    def test_hook_harness_column_is_natural_width_at_regular_widths(self):
        for width in (100,200):
            with self.subTest(width=width):
                text=render.render_health(payload(),False,width=width)
                hooks=unboxed(text[text.index('hooks ·'):])
                header=next(l for l in hooks if l.startswith('harness'))
                row=next(l for l in hooks if l.startswith('claude-code'))
                self.assertEqual(row.index('55')+1,header.index('n',len('harness')))

    def test_arrow_slots_align_digits_and_parentheses_in_summary(self):
        p=self.live_like();p['health']['rows'][1]['cells']['tokens']['state']='far_low'
        lines=unboxed(render.render_health(p,False,width=180))
        first=next(l for l in lines if l.startswith('codex'))
        second=next(l for l in lines if l.startswith('claude-code'))
        end=first.index('229k')+4
        self.assertEqual(first[end:end+2],'↑ ')
        self.assertEqual(second.index('228k')+4,end)
        self.assertEqual(second[end:end+2],'↓↓')
        self.assertEqual(first.index('(+30k)'),second.index('(+29k)'))

    def test_legend_explains_comparison_arrows_and_names_no_invisible_styling(self):
        text=render.render_health(payload(),False)
        self.assertIn('Δ in ( ): difference from normal, the median of the preceding 30 full local days (n ≥5)',text)
        self.assertIn('sign is not good/bad',text)
        self.assertIn('↑ ↓: outside the p10–p90 normal band; ↑↑ ↓↓: more than one band-width outside '
                      '(n ≥10)',text)
        self.assertNotIn('dim',text)

    def test_zero_sample_hook_rows_say_why_instead_of_low_n(self):
        for recorded,count,note in ((False,'–','not recorded'),(True,'0','no samples'),
                                    (None,'0','coverage unknown')):
            with self.subTest(recorded=recorded):
                p=payload();p['health']['hooks'][1]['recorded']=recorded
                text=render.render_health(p,False)
                row=next(l for l in unboxed(text[text.index('hooks ·'):]) if l.startswith('codex'))
                self.assertEqual(row.split()[1],count)
                self.assertTrue(row.endswith(note))
                self.assertNotIn('low n',row)


    def test_extremely_narrow_table_keeps_numbers_instead_of_clipping_them(self):
        text=render.render_health(payload(),False,width=24)
        self.assertIn('229k',text)
        self.assertIn('1.4%',text)

    def test_a_missing_snapshot_names_the_build(self):
        self.assertEqual(render.render_health({'snapshot':{'status':'missing'}},False),
                         'snapshot: missing; run obs dashboard build')

    def test_a_pre_change_snapshot_names_each_missing_part(self):
        p=payload();p['health'].update(rows=None,hooks=None,daily=None,markers=None,trend_markers=None,
            commits=None,missing=['health_sessions','health_hooks','health_daily','health_markers','health_commits'])
        text=render.render_health(p,False)
        self.assertEqual(text.count('run obs dashboard build'),5)

    def test_graph_height_maxima_and_honest_none_recorded_key(self):
        p=payload();p['health']['daily'][0]['tokens']=None
        for height in (1,2,3):
            text=render.render_health(p,False,graph_height=height)
            self.assertIn('max 1k',text)
            self.assertIn('· recorded zero; × none recorded',text)
            self.assertNotIn('× missing',text)
            rows=[line for line in unboxed(text) if any(c in line for c in '▁▂▃▄▅▆▇█×')]
            # Three series at the requested height; the one-line key is not a series.
            self.assertEqual(len(rows),3*height+1)

    def test_freshness_is_last_but_stale_and_unknown_index_tags_are_first(self):
        p=payload();p['snapshot'].update(stale=True,index_age_ms=None)
        text=render.render_health(p,False)
        self.assertIn('STALE',unboxed(text)[0])
        self.assertIn('index age unknown',unboxed(text)[0])
        self.assertNotIn('built',unboxed(text)[0])
        self.assertIn('built 12 min ago',unboxed(text)[-1])
        self.assertLess(text.index('elsewhere'),text.index('built'))
        self.assertIn('├─ recent changes',text)

    def small_cohorts(self,counts):
        p=payload();base=p['health']['rows'][0]
        rows=[]
        for i,n in enumerate(counts):
            row=deepcopy(base);row.update(harness=f'h{i}',model=f'm{i}',sessions=n)
            for cell in row['cells'].values():cell.update(n=n,state='dim')
            rows.append(row)
        p['health']['rows']=rows
        return p

    def test_population_folding_saves_space_but_never_hides_a_lone_cohort(self):
        p=self.small_cohorts([1]);text=render.render_health(p,False,terminal_rows=1)
        self.assertIn('h0',text);self.assertNotIn('other:',text)
        p=self.small_cohorts([4,3,3]);before=deepcopy(p)
        text=render.render_health(p,False)
        self.assertIn('other: 3 cohorts · 10 sessions',text)
        self.assertEqual(p,before)
        self.assertNotIn('other:',render.render_health(self.small_cohorts([3,3,3]),False))

    def test_viewport_folding_uses_minimum_suffix_and_reserves_the_prompt(self):
        p=self.small_cohorts([3,3,3])
        full=render.render_health(p,False,width=160)
        height=len(full.splitlines())
        text=render.render_health(p,False,width=160,terminal_rows=height)
        self.assertIn('other: 2 cohorts · 6 sessions',text)
        self.assertIn('h0',text)
        self.assertLessEqual(len(unboxed(text)),height-1)
        self.assertNotIn('other:',render.render_health(p,False,width=160,terminal_rows=height+1))
        self.assertIn('other: 3 cohorts · 9 sessions',render.render_health(p,False,terminal_rows=1))

    def test_viewport_counts_hooks_deltas_wrapping_and_selected_graph_height(self):
        p=self.small_cohorts([3,3,3]);p['health']['hooks'][0]['hook_ms']['normal']=200
        p['health']['rows'][0]['model']='a-long-model-name-that-wraps'
        small=render.render_health(p,False,width=100,graph_height=1)
        limit=len(small.splitlines())+1
        self.assertNotIn('other:',render.render_health(p,False,width=100,graph_height=1,terminal_rows=limit))
        text=render.render_health(p,True,width=100,graph_height=3,terminal_rows=limit)
        self.assertIn('other:',text)
        self.assertEqual(re.sub(r'\x1b\[[0-9;]*m','',text),
                         render.render_health(p,False,width=100,graph_height=3,terminal_rows=limit))

    def test_marker_priority_and_limit(self):
        p=payload()
        p['health']['markers']=[{'day':'2026-09-25','kind':kind,'text':f'marker {i}', 'harness':None}
                               for i,kind in enumerate(['model','instruction_commit','harness_version']*3)]
        p['health']['trend_markers']=p['health']['markers']
        text=render.render_health(p,False)
        self.assertEqual(sum('marker ' in line for line in unboxed(text)),5)
        changes=next(line for line in unboxed(text) if line.lstrip().startswith('changes'))
        self.assertEqual(changes[changes.index('changes')+9:].ljust(30)[-2],'V')
        p['health']['window']='30d'
        self.assertEqual(render.render_health(p,False).count('marker '),9)

    def test_marker_strip_shows_the_most_significant_kind_uppercased_when_several(self):
        daily=[{'day':f'2026-09-{d:02}'} for d in range(1,8)]
        def marks(day,*kinds):
            return [{'day':f'2026-09-{day:02}','kind':k} for k in kinds]
        markers=(marks(1,'instruction_commit')+marks(2,'model')+marks(3,'harness_version')
                 +marks(4,'instruction_commit','instruction_commit')
                 +marks(5,'instruction_commit','model')
                 +marks(6,'model','harness_version','instruction_commit')
                 +marks(7,'new-kind','instruction_commit'))
        self.assertEqual(render._markers(daily,markers),'lmvLMVL')
        # A strip where every date has several markers still names their kinds.
        every=[m for d in range(1,8) for m in marks(d,'instruction_commit','model')]
        self.assertEqual(render._markers(daily,every),'M'*7)
        self.assertEqual(render._markers(daily[:2],marks(1,'x','y')),'? ')
        key=next(line for line in unboxed(render.render_health(payload(),False,width=180))
                 if line.startswith('changes:'))
        self.assertTrue(key.endswith('V M L: several that day, most significant'))
        self.assertNotIn('+ multiple',key)

    def test_single_unknown_marker_does_not_reuse_the_recorded_zero_glyph(self):
        p=payload();p['health']['trend_markers']=[{'day':'2026-09-25','kind':'new-kind'}]
        changes=next(line for line in unboxed(render.render_health(p,False))
                     if line.lstrip().startswith('changes'))
        self.assertEqual(changes[changes.index('changes')+9:].ljust(30)[-2],'?')

    def test_terminal_dimensions_use_actual_fd_without_environment_fallback(self):
        stream=SimpleNamespace(fileno=lambda:9)
        with patch('os.get_terminal_size',return_value=os.terminal_size((120,40))):
            self.assertEqual(render.terminal_size(stream),(120,40))
        with patch('os.get_terminal_size',side_effect=OSError('not a tty')), \
                patch.dict(os.environ,{'COLUMNS':'500','LINES':'200'},clear=True):
            self.assertEqual(render.terminal_size(stream),(100,None))

    def test_drift_rows_differing_only_by_category_group_into_one_line(self):
        entries=[{'harness':'codex','series':'tokens','cause':'input_loss','category':c,
                  'model':None,'first_day':day} for c,day in (
                      ('environment','2026-09-23'),('instructions','2026-09-20'),
                      ('session_context','2026-09-25'))]
        blocks={'drift':{'status':'ok','complete':True,'entries':entries,'stale':False,'diagnostics':{}}}
        text=render.render_attention(blocks)
        self.assertEqual(text.count('  drift '),1)
        self.assertIn('since=2026-09-20 (3 categories/models)',text)
        detail=render.render_attention(blocks,group=False)
        self.assertEqual(detail.count('  drift '),3)
        self.assertIn('category=instructions model=-',detail)

    def test_attention_names_an_incomplete_drift_view(self):
        drift={'status':'ok','complete':False,'stale':False,'diagnostics':{'no_eligible_day':1},'entries':[]}
        text=render.render_attention({'drift':drift})
        self.assertIn('drift: ok, incomplete (no_eligible_day x1), 0 open, fresh',text)

    def test_tasks_preserve_rows_thresholds_and_stale_record_warnings(self):
        p={'recurrences':{'stale_records':1,'rows':[
            {'task_id':'ops-000001','every':'14d','due':'2026-09-23','days_overdue':3.0,'title':'Sweep'},
            {'task_id':'ops-000002','every':'7d','due':None,'days_overdue':None,'title':'Audit'}]},
           'doc_findings':{'stale_records':2,'min_days':14,'rows':[
            {'owner':'ops-000001','review_task':'ops-aaaaaa','state':'open','owner_status':'todo',
             'days_unresolved':15.0,'findings':1,'finding':'README.md: x'},
            {'owner':None,'review_task':'ops-aaaaaa','state':'unfiled','owner_status':None,
             'days_unresolved':14.0,'findings':2,'finding':'counted by the review note'}]},
           'revisits':{'stale_records':1,'rows':[
            {'task_id':'ops-000003','title':'Reassess','defer':'2026-09-20','days_elapsed':4,
             'open_dependents':2,'parent':'ops-000010','claimed_waiting_on':'agent','claimed_reason':'dependency'}]},
           'long_doing':{'rows':[
            {'task_id':'ops-000004','title':'Ready to merge','inferred_shape':'done-on-branch',
             'claimed_waiting_on':None,'claimed_reason':None,'done_on_branch':True,'no_start':False},
            {'task_id':'ops-000005','title':'Missing start','inferred_shape':'no-start',
             'claimed_waiting_on':None,'claimed_reason':None,'done_on_branch':False,'no_start':True},
            {'task_id':'ops-000006','title':'Waiting for review','inferred_shape':'user-wait',
             'claimed_waiting_on':'user','claimed_reason':'review','done_on_branch':False,'no_start':False}]}}
        text=render.render_tasks(p,width=160)
        self.assertIn('recurrences: 2 missed, as of the snapshot\'s index; may be incomplete: 1 task record '
                      'indexed before this evidence',text)
        self.assertIn('ops-000001     every=14d due=2026-09-23 overdue=3.0d Sweep',text)
        self.assertIn('ops-000002     every=7d due=never completed overdue=- Audit',text)
        self.assertIn('doc findings: 2 rows, 3 findings unresolved 14 days or more',text)
        self.assertIn('may be incomplete: 2 task records indexed before this evidence',text)
        self.assertIn('ops-000001     review=ops-aaaaaa todo open=15.0d findings=1 README.md: x',text)
        self.assertIn('-              review=ops-aaaaaa unfiled open=14.0d findings=2 counted by the review note',text)
        self.assertIn('long doing: 3 tasks (1 done-on-branch, 1 no-start)',text)
        self.assertIn('revisits: 1 elapsed deferral',text)
        self.assertIn('ops-000003     defer=2026-09-20 elapsed=4d open dependents=2 parent=ops-000010 '
                      'waiting on=agent reason=dependency Reassess',text)
        self.assertIn('ops-000006     shape=user-wait waiting on=user reason=review Waiting for review',text)
        p['doc_findings']['min_days']=30
        self.assertIn('findings unresolved 30 days or more',render.render_tasks(p))

    def test_tasks_name_missing_parts(self):
        text=render.render_tasks(dict.fromkeys(('recurrences','revisits','doc_findings','long_doing')))
        for label in ('recurrences','revisits','doc findings','long doing'):
            self.assertIn(label+': not built',text)
        self.assertIn('obs dashboard build',text)

    def test_changes_are_sorted_and_missing_components_name_the_build(self):
        p={'markers':[{'day':'2026-09-25','kind':'model','text':'codex new'}],
           'commits':[{'day':'2026-09-23','project':'lore','hash':'abc1234','subject':'fix: text'}],
           'missing':[]}
        self.assertEqual(render.render_changes(p),
            'changes:\n2026-09-23 lore abc1234 fix: text\n2026-09-25 model - codex new')
        p['commits']=None;p['missing']=['health_commits']
        self.assertIn('health_commits: not built; run obs dashboard build',render.render_changes(p))
