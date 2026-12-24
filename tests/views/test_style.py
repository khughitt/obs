"""Shared color policy, entity styles and painted table alignment."""
import re
import unittest
from types import SimpleNamespace

from obs.views import style, table

SGR = re.compile(r'\x1b\[[0-9;]*m')


def plain(text):
    return SGR.sub('',text)


class Policy(unittest.TestCase):
    def test_resolved_color_controls_tty_decoration(self):
        tty=SimpleNamespace(isatty=lambda:True); pipe=SimpleNamespace(isatty=lambda:False)
        self.assertTrue(style.color_enabled(tty,'auto'))
        self.assertFalse(style.color_enabled(pipe,'auto'))
        self.assertTrue(style.color_enabled(pipe,'always'))
        self.assertFalse(style.color_enabled(tty,'never'))

    def test_color_policy_validates_config_before_applying_precedence(self):
        cases=[(None,{},'never'),(None,{'OBS_COLOR':'auto'},'auto'),
               (None,{'OBS_COLOR':'always','NO_COLOR':'1'},'never'),
               ('always',{'OBS_COLOR':'never','NO_COLOR':'1'},'always'),
               (None,{'OBS_COLOR':'auto','NO_COLOR':''},'auto'),
               ('auto',{'OBS_COLOR':'always','NO_COLOR':'0'},'never'),
               ('auto',{'NO_COLOR':'1'},'never'),
               ('auto',{'OBS_COLOR':'never','NO_COLOR':''},'auto'),
               ('auto',{},'auto'),
               ('never',{'OBS_COLOR':'always'},'never')]
        for choice,env,want in cases:
            self.assertEqual(style.resolve_color(choice,env),want)
        for bad in ('','typo'):
            with self.assertRaisesRegex(ValueError,'OBS_COLOR'):
                style.resolve_color('always',{'OBS_COLOR':bad,'NO_COLOR':'1'})

    def test_truecolor_follows_colorterm(self):
        self.assertTrue(style.truecolor({'COLORTERM':'24bit'}))
        self.assertFalse(style.truecolor({'COLORTERM':'xterm'}))


    def test_text_sizing_needs_color_and_auto_needs_a_kitty_terminal(self):
        tty=SimpleNamespace(isatty=lambda:True); pipe=SimpleNamespace(isatty=lambda:False)
        kitty={'TERM':'xterm-kitty'}
        cases=[(kitty,tty,True,True),(kitty,tty,False,False),(kitty,pipe,True,False),
               ({'TERM':'xterm-256color'},tty,True,False),({**kitty,'TMUX':'x'},tty,True,False),
               ({**kitty,'OBS_TEXT_SIZING':'never'},tty,True,False),
               ({'OBS_TEXT_SIZING':'always'},pipe,True,True),({'OBS_TEXT_SIZING':'always'},tty,False,False)]
        for env,stream,enabled,want in cases:
            with self.subTest(env=env,enabled=enabled):
                self.assertIs(style.text_sizing(env,stream,enabled=enabled),want)
        with self.assertRaisesRegex(ValueError,'OBS_TEXT_SIZING'):
            style.text_sizing({'OBS_TEXT_SIZING':'big'},tty,enabled=False)


class Entities(unittest.TestCase):
    def test_heat_runs_from_gray_through_the_palette_roles(self):
        true=style.Painter(enabled=True,truecolor=True)
        indexed=style.Painter(enabled=True)
        def channels(sgr):
            return [int(part) for part in sgr.split(';')[2:]]
        self.assertEqual(len(set(channels(true.heat(0)))),1)
        for fraction,role in ((0.75,'caution'),(1,'alert'),(7,'alert')):
            want=style._rgb(style._PALETTE['role'][role]['rgb'])
            for got,channel in zip(channels(true.heat(fraction)),want):
                self.assertAlmostEqual(got,channel,delta=1)
        self.assertEqual(len({true.heat(step/20) for step in range(21)}),21)
        self.assertEqual(indexed.heat(0),'38;5;244')
        self.assertRegex(indexed.heat(1),r'^38;5;\d+$')

    def test_scaled_project_names_match_tasks(self):
        # Expected runs come from tasks src/style.rs tests.
        painter=style.Painter()
        self.assertEqual(painter.sized_project('material',1671,1671),('\x1b]66;s=2;material\x07',16))
        self.assertEqual(painter.sized_project('yabridge',28,1671),
                         ('\x1b]66;s=2:n=3:d=4:w=6:v=1;yabridge\x07',12))
        self.assertEqual(painter.sized_project('abcdefghijkl',28,1671),
                         ('\x1b]66;s=2:n=3:d=4:w=7:v=1;abcdefghi\x07\x1b]66;s=2:n=3:d=4:w=3:v=1;jkl\x07',20))
        self.assertEqual(painter.sized_project('photos',0,1671),('\x1b]66;s=2:n=3:d=5:w=4:v=1;photos\x07',8))
        self.assertEqual(painter.sized_project('a',0,0),('\x1b]66;s=2;a\x07',2))

    def test_harness_and_project_identity_in_both_depths(self):
        projects={'obs':('#9e83eb',141)}
        true=style.Painter(enabled=True,truecolor=True,projects=projects)
        indexed=style.Painter(enabled=True,projects=projects)
        self.assertEqual(true.harness('codex'),'38;2;75;153;215')
        self.assertEqual(indexed.harness('claude-code'),'38;5;166')
        self.assertEqual(true.project('obs'),'38;2;158;131;235')
        self.assertEqual(indexed.project('obs'),'38;5;141')
        for painter in (true,indexed):
            self.assertIsNone(painter.harness('opencode'))
            self.assertIsNone(painter.project('unassigned'))

    def test_hq_harness_alias_and_additional_identity(self):
        painter = style.Painter(enabled=True)
        self.assertEqual(painter.harness("claude"), "38;5;166")
        self.assertEqual(painter.harness("pi"), "38;5;99")
        self.assertIsNone(painter.harness("pi-durable"))

    def test_hq_classifier_corpus(self):
        for case in style._PALETTE["case"]:
            with self.subTest(raw=case["raw"]):
                self.assertEqual(style._model_identity(case["raw"]), (case["expect"], case["match"]))
        painter = style.Painter(enabled=True)
        self.assertEqual(painter.model("gpt-6.1-sol"), "38;5;68")
        self.assertIsNone(painter.model("codex-auto-review"))

    def test_disabled_painter_returns_text_unchanged(self):
        self.assertEqual(style.PLAIN.paint('x',style.HEADING),'x')
        self.assertEqual(style.Painter(enabled=True).paint('x',style.HEADING),'\x1b[1mx\x1b[0m')
        self.assertEqual(style.Painter(enabled=True).paint('',style.HEADING),'')


class PaintedTable(unittest.TestCase):
    rows=[{'harness':'claude-code','n':3,'note':None},{'harness':'codex','n':12,'note':'x'}]

    def cell(self,key,row):
        return style.Painter(enabled=True).harness(row[key]) if key=='harness' else None

    def test_painting_preserves_plain_bytes_and_alignment(self):
        painter=style.Painter(enabled=True)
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

    def test_disabled_painter_keeps_plain_table(self):
        self.assertEqual(table.table(self.rows,painter=style.PLAIN,cell_style=self.cell),
                         table.table(self.rows))
