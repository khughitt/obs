import unittest
import re

import ops_terminal as terminal

from obs.dashboard import _terminal


class Panel(unittest.TestCase):
    def test_title_body_divider_and_footer_geometry(self):
        self.assertEqual(_terminal.panel('t', ['ab', _terminal.Rule(), 'c', _terminal.Rule('k')], 12, footer='f'),
                         ['╭─ t ──────╮', '│ ab       │', '├──────────┤',
                          '│ c        │', '├─ k ──────┤', '╰─ f ──────╯'])

    def test_overlong_title_and_footer_leave_plain_borders(self):
        self.assertEqual(_terminal.panel('abcdefg', [], 10, footer='x'*12),
                         ['╭────────╮', '│ abcdef │', '│ g      │',
                          '╰────────╯', 'xxxxxxxxxx', 'xx'])

    def test_title_of_exactly_w_minus_six_fits(self):
        self.assertEqual(_terminal.panel('abcdef', [], 12)[0], '╭─ abcdef ─╮')

    def test_overflowing_line_drops_right_border(self):
        self.assertEqual(_terminal.panel(None, ['1234567'], 8)[1], '│ 1234567')

    def test_sgr_body_lines_pad_by_visible_cells(self):
        body = '\x1b[33mab\x1b[0m'
        self.assertEqual(terminal.display_width(body), 2)
        self.assertEqual(_terminal.panel(None, [body], 8)[1], '│ '+body+'   │')

    def test_wide_glyphs_and_ansi_share_panel_geometry(self):
        body = "\x1b[33m漢字é\x1b[0m"
        self.assertEqual(terminal.display_width(body), 5)
        self.assertEqual(_terminal.panel("test", [body], 12)[1], "│ " + body + "    │")

    def test_chrome_paints_only_border_characters(self):
        lines = _terminal.panel('title', ['body', _terminal.Rule('key')], 16,
                                footer='footer', chrome=lambda s: '<'+s+'>')
        for line in lines:
            for painted in re.findall(r'<([^>]*)>', line):
                self.assertFalse(set(painted) & set('titlebodykeyfooter'))
        self.assertIn('title', lines[0])
        self.assertIn('footer', lines[-1])

    def test_none_title_draws_plain_top_border(self):
        self.assertEqual(_terminal.panel(None, [], 8), ['╭──────╮', '╰──────╯'])

    def test_overlong_divider_label_wraps_after_plain_rule(self):
        self.assertEqual(_terminal.panel(None, [_terminal.Rule('abcdefg')], 10),
                         ['╭────────╮', '├────────┤', '│ abcdef │', '│ g      │', '╰────────╯'])


class Wrap(unittest.TestCase):
    def test_labels_wrap_at_spaces_then_characters_without_losing_identity(self):
        self.assertEqual(_terminal.wrap('alpha beta',7),['alpha','beta'])
        self.assertEqual(_terminal.wrap('abcdef',2),['ab','cd','ef'])
        self.assertEqual(_terminal.wrap('',3),[''])


class Spark(unittest.TestCase):
    def test_zero_none_and_half_scale_have_distinct_literal_cells(self):
        self.assertEqual(_terminal.spark([None,0,10,20,None],1),['×·▄█×'])
        self.assertEqual(_terminal.spark([None,0,10,20,None],2),['   █ ','×·██×'])
        self.assertEqual(_terminal.spark([0,None,3],3),['  █','  █','·×█'])

    def test_zero_baseline_constant_and_tiny_positive_values(self):
        self.assertEqual(_terminal.spark([7,7,None],2),['██ ','██×'])
        self.assertEqual(_terminal.spark([0,0],2),['  ','··'])
        self.assertEqual(_terminal.spark([None,None],2),['  ','××'])
        self.assertEqual(_terminal.spark([.00001,100],1),['▁█'])
