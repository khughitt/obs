"""Shared color policy, entity styles and painted table alignment."""
import re
import tomllib
import unittest
from types import SimpleNamespace

import ops_terminal as terminal

from obs.reports import _curation_need
from obs.views import style, table

SGR = re.compile(r'\x1b\[[0-9;]*m')


def plain(text):
    return SGR.sub('',text)


class Policy(unittest.TestCase):
    tty=SimpleNamespace(isatty=lambda:True)
    pipe=SimpleNamespace(isatty=lambda:False)

    def test_color_depth_follows_flag_setting_default_and_stream(self):
        # (flag, environment): colored on a pipe, colored on a terminal.
        cases=[(None,{},False,False),(None,{'OBS_COLOR':'auto'},False,True),
               (None,{'OBS_COLOR':'always'},True,True),
               (None,{'OBS_COLOR':'always','NO_COLOR':'1'},False,False),
               ('always',{'OBS_COLOR':'never','NO_COLOR':'1'},True,True),
               (None,{'OBS_COLOR':'auto','NO_COLOR':''},False,True),
               ('auto',{'OBS_COLOR':'always','NO_COLOR':'0'},False,False),
               ('auto',{'OBS_COLOR':'never','NO_COLOR':''},False,True),
               ('auto',{},False,True),('never',{'OBS_COLOR':'always'},False,False)]
        for flag,env,*wants in cases:
            for stream,want in zip((self.pipe,self.tty),wants):
                with self.subTest(flag=flag,env=env,tty=stream.isatty()):
                    self.assertEqual(style.color_depth(flag,env,stream),'256' if want else None)
                    env24={**env,'COLORTERM':'24bit'}
                    self.assertEqual(style.color_depth(flag,env24,stream),'truecolor' if want else None)
        self.assertEqual(style.color_depth(None,{},self.tty,default='auto'),'256')

    def test_an_outranked_setting_is_still_validated(self):
        for bad in ('','typo'):
            with self.assertRaisesRegex(ValueError,'OBS_COLOR'):
                style.color_depth('always',{'OBS_COLOR':bad,'NO_COLOR':'1'},self.pipe)
            with self.assertRaisesRegex(ValueError,'OBS_TEXT_SIZING'):
                style.text_sizing({'OBS_TEXT_SIZING':bad},self.tty,None)

    def test_text_sizing_needs_color_and_auto_needs_a_kitty_terminal(self):
        kitty={'TERM':'xterm-kitty'}
        cases=[(kitty,self.tty,'256',True),(kitty,self.tty,None,False),(kitty,self.pipe,'256',False),
               ({'TERM':'xterm-256color'},self.tty,'256',False),({**kitty,'TMUX':'x'},self.tty,'256',False),
               ({**kitty,'OBS_TEXT_SIZING':'never'},self.tty,'256',False),
               ({'OBS_TEXT_SIZING':'always'},self.pipe,'256',True),({'OBS_TEXT_SIZING':'always'},self.tty,None,False)]
        for env,stream,depth,want in cases:
            with self.subTest(env=env,depth=depth):
                self.assertIs(style.text_sizing(env,stream,depth),want)


def contrast(index, background):
    def luminance(rgb):
        linear=(c/12.92 if c<=.04045 else ((c+.055)/1.055)**2.4 for c in (v/255 for v in rgb))
        return sum(w*c for w,c in zip((.2126,.7152,.0722),linear))
    levels=(0,95,135,175,215,255)
    rgb=((8+10*(index-232),)*3 if index>=232 else
         (levels[(index-16)//36],levels[(index-16)//6%6],levels[(index-16)%6]))
    low,high=sorted((luminance(rgb),luminance(background)))
    return (high+.05)/(low+.05)


class Entities(unittest.TestCase):
    def test_heat_runs_from_gray_through_the_palette_roles(self):
        true=style.Painter('truecolor')
        def channels(sgr):
            return [int(part) for part in sgr.split(';')[2:]]
        self.assertEqual(len(set(channels(true.heat(0)))),1)
        for fraction,role in ((0.75,'caution'),(1,'alert'),(7,'alert')):
            want=style.PALETTE.roles[role].colour.rgb
            for got,channel in zip(channels(true.heat(fraction)),want):
                self.assertAlmostEqual(got,channel,delta=1)
        self.assertEqual(len({true.heat(step/20) for step in range(21)}),21)
        self.assertEqual(style.Painter('256').heat(0),'38;5;244')

    def test_every_indexed_backlog_color_reads_on_dark_and_white(self):
        indexed=style.Painter('256')
        slots={count:int(indexed.heat(_curation_need.backlog(count)).removeprefix('38;5;')) for count in range(201)}
        # Plain RGB distance gave 72-84 slot 172, which is 2.86:1 on white.
        self.assertEqual({slots[count] for count in range(72,85)},{136,166})
        self.assertEqual(slots[80],166)
        for count,slot in slots.items():
            with self.subTest(count=count,slot=slot):
                self.assertGreaterEqual(contrast(slot,(255,255,255)),3)
                self.assertGreaterEqual(contrast(slot,(30,30,30)),3)

    def test_supplied_indices_win_over_the_computed_slot(self):
        painter=style.Painter('256',projects={'obs':('#9e83eb',141),'zero':('#9e83eb',0)})
        self.assertNotIn(terminal.xterm_index((0x9e,0x83,0xeb)),(0,141))
        self.assertEqual(painter.project('obs'),'38;5;141')
        self.assertEqual(painter.project('zero'),'38;5;0')
        for name,colour in style.PALETTE.harnesses.items():
            self.assertEqual(painter.harness(name),f'38;5;{colour.xterm}')

    def test_dashboard_colors_name_every_harness_and_alias(self):
        with style.PALETTE_PATH.open('rb') as stream:
            entries=tomllib.load(stream)['harness']
        want={name:entry['rgb'] for key,entry in entries.items() for name in (key,*entry['aliases'])}
        self.assertGreater(len(want),len(entries))
        self.assertEqual(style.harness_rgbs(),want)

    def test_harness_and_project_identity_in_both_depths(self):
        projects={'obs':('#9e83eb',141)}
        true=style.Painter('truecolor',projects=projects)
        indexed=style.Painter('256',projects=projects)
        self.assertEqual(true.harness('codex'),'38;2;75;153;215')
        self.assertEqual(indexed.harness('claude-code'),'38;5;166')
        self.assertEqual(true.project('obs'),'38;2;158;131;235')
        self.assertEqual(indexed.project('obs'),'38;5;141')
        for painter in (true,indexed):
            self.assertIsNone(painter.harness('opencode'))
            self.assertIsNone(painter.project('unassigned'))

    def test_hq_harness_alias_and_additional_identity(self):
        painter = style.Painter('256')
        self.assertEqual(painter.harness("claude"), "38;5;166")
        self.assertEqual(painter.harness("pi"), "38;5;99")
        self.assertIsNone(painter.harness("pi-durable"))

    def test_hq_classifier_corpus(self):
        self.assertTrue(style.PALETTE.cases)
        for raw, expect, how in style.PALETTE.cases:
            with self.subTest(raw=raw):
                match = style.PALETTE.model(raw)
                self.assertEqual((match.key or "", match.how), (expect, how))
        painter = style.Painter('256')
        self.assertEqual(painter.model("gpt-6.1-sol"), "38;5;68")
        self.assertIsNone(painter.model("codex-auto-review"))

    def test_disabled_painter_returns_text_unchanged(self):
        self.assertEqual(style.PLAIN.paint('x',style.HEADING),'x')
        self.assertEqual(style.Painter('256').paint('x',style.HEADING),'\x1b[1mx\x1b[0m')
        self.assertEqual(style.Painter('256').paint('',style.HEADING),'')


class PaintedTable(unittest.TestCase):
    rows=[{'harness':'claude-code','n':3,'note':None},{'harness':'codex','n':12,'note':'x'}]

    def cell(self,key,row):
        return style.Painter('256').harness(row[key]) if key=='harness' else None

    def test_painting_preserves_plain_bytes_and_alignment(self):
        painter=style.Painter('256')
        painted=table.table(self.rows,painter=painter,cell_style=self.cell)
        self.assertEqual(plain(painted),table.table(self.rows))
        lines=painted.splitlines()
        self.assertTrue(lines[0].startswith('\x1b[2mharness\x1b[0m'))
        self.assertIn('\x1b[38;5;32mcodex\x1b[0m',lines[2])
        self.assertIn('\x1b[2m-\x1b[0m',lines[1])
        self.assertFalse(any(line.endswith(' ') for line in lines))

    def test_wide_glyphs_align_readings_in_display_cells(self):
        rows = [{"harness": "漢字", "n": 0}, {"harness": "abc", "n": 12}]
        header, first, second = table.table(rows).splitlines()
        self.assertEqual(first.index("0") + 2, second.index("12") + 1)
        self.assertEqual(header.rindex("n"), second.index("12"))

    def test_symbols_and_flags_align_with_plain_rows(self):
        rows = [{"name": name, "n": 7} for name in ("abcd", "\u26a0\ufe0f", "\U0001f1fa\U0001f1f8", "\U0001f469\u200d\U0001f4bb")]
        starts = {terminal.display_width(line[:line.rindex("7")]) for line in table.table(rows).splitlines()[1:]}
        self.assertEqual(starts, {6})

    def test_disabled_painter_keeps_plain_table(self):
        self.assertEqual(table.table(self.rows,painter=style.PLAIN,cell_style=self.cell),
                         table.table(self.rows))


class Wrap(unittest.TestCase):
    def test_unbroken_labels_split_between_groups(self):
        flag, coder, warn = "\U0001f1fa\U0001f1f8", "\U0001f469\u200d\U0001f4bb", "\u26a0\ufe0f"
        for text, width, want in (("漢字漢字", 5, ["漢字", "漢字"]), (flag * 3, 5, [flag * 2, flag]),
                                  (f"a{coder}{coder}", 4, [f"a{coder}", coder]), (f"abc{warn}", 4, ["abc", warn]),
                                  ("e\u0301" * 3, 2, ["e\u0301" * 2, "e\u0301"])):
            with self.subTest(text=ascii(text), width=width):
                self.assertEqual(list(table.wrap_display(text, width)), want)

    def test_a_group_wider_than_the_budget_still_makes_progress(self):
        flag, coder = "\U0001f1fa\U0001f1f8", "\U0001f469\u200d\U0001f4bb"
        for width in (0, 1):
            self.assertEqual(list(table.wrap_display(f"{coder}{flag}漢", width)), [coder, flag, "漢"])
            self.assertEqual(list(table.wrap_display(f"{coder} {flag}", width)), [coder, flag])
