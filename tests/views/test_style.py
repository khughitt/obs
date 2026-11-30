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


class Entities(unittest.TestCase):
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

    def test_disabled_painter_keeps_plain_table(self):
        self.assertEqual(table.table(self.rows,painter=style.PLAIN,cell_style=self.cell),
                         table.table(self.rows))
