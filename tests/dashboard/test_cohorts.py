import re
import unittest
from copy import deepcopy

from obs.dashboard import _cohorts
from obs.views import style
from support.health_render import payload


class Cohorts(unittest.TestCase):
    def rows(self):
        rows = payload()['health']['rows']
        rows[0].update(harness='codex', model='gpt-6.1-sol', sessions=22)
        rows[1].update(harness='claude-code', model='claude-opus-5-5')
        for row in rows:
            for cell in row['cells'].values():
                cell.update(n=row['sessions'], normal=cell['value'])
        rows[0]['cells']['tokens'].update(value=233000, normal=192000, state='high')
        return rows

    def table(self, rows, width, color=False):
        names = ['turns','tokens','active','tool_err','interr','compact_unknown']
        return _cohorts.table(rows, names, ['turns','tokens','active','tool err','interr','compact_unknown'],
                              width, color, style.Painter())

    def test_turns_delta_rounding(self):
        for value, normal, want in [(30.5,25,'+5.5'), (25.5,58.25,'−32.8'),
                                    (39.25,33,'+6.2'), (10,9.96,'+<0.1'),
                                    (9.96,10,'−<0.1'), (10,10,'0'), (16,10,'+6')]:
            with self.subTest(value=value, normal=normal):
                self.assertEqual(_cohorts.delta(dict(value=value,normal=normal,n=10),'turns'), want)

    def test_ineligible_comparisons_are_blank(self):
        for value, normal, n in [(10,5,4),(10,None,10),(None,5,10)]:
            self.assertEqual(_cohorts.delta(dict(value=value,normal=normal,n=n),'turns'), '')

    def test_one_line_layout_when_it_fits(self):
        lines = self.table(self.rows(), 156)
        self.assertTrue(lines[0].startswith('harness'))
        self.assertIn('  n  turns', lines[0])
        self.assertTrue(lines[1].startswith('codex'))
        self.assertIn('233k↑ (+41k)', lines[1])
        self.assertEqual(len(lines), 3)

    def test_two_line_layout_when_it_does_not_fit(self):
        lines = self.table(self.rows(), 96)
        self.assertTrue(lines[0].startswith('    turns'))
        self.assertEqual(lines[1], 'codex · gpt-6.1-sol · 22 sessions')
        self.assertTrue(lines[2].startswith('    '))
        self.assertIn('233k↑ (+41k)', lines[2])
        self.assertEqual(len(lines), 5)

    def test_digits_arrows_and_parentheses_align(self):
        rows = self.rows()
        rows.append(deepcopy(rows[1]))
        for row, state in zip(rows, ['high','far_low','neutral']):
            for name, cell in row['cells'].items():
                if cell['value'] is not None:
                    cell['state'] = state
        for width in [96,180]:
            with self.subTest(width=width):
                lines = self.table(rows, width)
                metrics = [line for line in lines if '(' in line]
                ends = [list(re.finditer(r'[0-9.%a-z]+(?=[↑↓ ]* \()', line)) for line in metrics]
                self.assertEqual(len(ends[0]), 6)
                self.assertEqual([[m.end() for m in row] for row in ends],
                                 [[m.end() for m in ends[0]]]*3)
                starts = [[m.start() for m in re.finditer(r'\(', line)] for line in metrics]
                self.assertEqual(starts, [starts[0]]*3)

    def test_all_unavailable_cohort_keeps_alignment(self):
        rows = self.rows()
        for cell in rows[1]['cells'].values():
            cell.update(value=None, normal=None, state='unavailable')
        for width in [96,180]:
            lines = self.table(rows, width)
            known = next(line for line in lines if '233k' in line)
            missing = next(line for line in lines if '–' in line)
            for match in re.finditer('–', missing):
                self.assertNotEqual(known[match.start()], ' ')
                self.assertIn(known[match.start()+1], ' ↑')
            self.assertEqual(missing.count('–'), 6)
            self.assertNotIn('(', missing)

    def test_hook_rows_use_samples_and_zero_sample_notes(self):
        for recorded, count, note in [(False,'–','not recorded'),(True,'0','no samples'),
                                      (None,'0','coverage unknown')]:
            rows = payload()['health']['hooks']
            rows[1]['recorded'] = recorded
            for width in [96,40]:
                with self.subTest(recorded=recorded, width=width):
                    lines = _cohorts.table(rows, ['blocked_share','hook_ms'],
                                          ['blocked','ms/turn end'],width,False,style.Painter(),hooks=True)
                    line = next(line for line in lines if line.startswith('codex'))
                    if width == 40:
                        self.assertEqual(line, f'codex · {count} samples · {note}')
                    else:
                        self.assertEqual(line.split()[1], count)
                        self.assertTrue(line.endswith(note))

    def test_low_n_parenthetical_is_dim_with_colour(self):
        rows = self.rows()
        rows[0]['sessions'] = 7
        for cell in rows[0]['cells'].values():cell['n']=7
        for width in [96,180]:
            colored = '\n'.join(self.table(rows, width, True))
            self.assertIn('\x1b[2m(', colored)
            self.assertEqual(re.sub(r'\x1b\[[0-9;]*m','',colored), '\n'.join(self.table(rows,width)))

    def test_narrow_measurements_keep_labels_and_values_as_visible_cells(self):
        rows = self.rows()
        rows[0]["model"] = "漢字" * 4
        plain = self.table(rows, 35)
        painted = self.table(rows, 35, True)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(painted)), "\n".join(plain))
        self.assertTrue(all(len(line) + sum(ch in "漢字" for ch in line) <= 35 for line in plain))
        self.assertTrue(any("tokens: 233k↑ (+41k)" in line for line in plain))

    def test_named_models_use_hq_identity_in_both_layouts(self):
        for width in (96, 180):
            text = "\n".join(self.table(self.rows(), width, True))
            self.assertIn("38;5;68mgpt-6.1-sol", text)

    def test_delta_precision_distinguishes_tiny_changes_and_exact_equality(self):
        cases=[('tokens',210000,180000,'+30k'),('active',120,180,'−1m'),
               ('tool_err',.031,.02,'+1.1pp'),('tool_err',.0201,.02,'+<0.1pp'),
               ('interr',.0001,0,'+<1pp'),('compact_unknown',0,.0001,'−<1pp'),
               ('hook_ms',210.1,210,'+<1 ms'),('tokens',0,0,'0'),
               ('blocked_share',.01,.01,'0.0pp')]
        for name,value,normal,want in cases:
            with self.subTest(name=name,value=value,normal=normal):
                self.assertEqual(_cohorts.delta({'value':value,'normal':normal,'n':10},name),want)

    def test_durations_under_a_minute_are_whole_seconds(self):
        for value,want in ((8.90975,'9s'),(5.876,'6s'),(0,'0s'),(59.4,'59s'),(59.6,'1m'),(90,'2m')):
            self.assertEqual(_cohorts.format_value(value,'active'),want)
        cases=((5.876,.369,'+6s'),(120,111.1,'+9s'),(10.3,10,'+<1s'),(10,10,'0s'))
        for value,normal,want in cases:
            self.assertEqual(_cohorts.delta({'value':value,'normal':normal,'n':10},'active'),want)
