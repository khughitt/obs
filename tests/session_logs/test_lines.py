import hashlib
import tempfile
import unittest
from pathlib import Path

from obs.session_logs import _lines as sl
from support.session_logs_harness import FIXTURES, PATHS, CAPTURES


class LinesTest(unittest.TestCase):


    def test_unescape_lenient_undoes_json_escapes(self):
        out = sl.unescape_lenient('{"c":"\\u006eeedle\\/x\\"')
        self.assertIn('needle/x"', out)
        self.assertEqual(sl.unescape_lenient("a\\nb\\\\c\\tz"), "a\nb\\c\tz")
        self.assertEqual(sl.unescape_lenient("bad \\u00zz \\q end\\"), "bad \\u00zz \\q end\\")

    def test_unescape_lenient_combines_surrogate_pairs(self):
        out = sl.unescape_lenient("x\\ud83d\\ude00y")
        self.assertEqual(out, "x\U0001F600y")
        out.encode("utf-8")
        lone = sl.unescape_lenient("a\\ud83d b \\ude00 c")
        self.assertEqual(lone, "a\\ud83d b \\ude00 c")
        lone.encode("utf-8")


    def test_block_ref_needs_a_line(self):
        place = sl.Place("claude-code", "h", None, "live", "a.jsonl", Path("/x"))
        with self.assertRaises(ValueError):
            sl.ref(place, None, 0)

    def test_ref_shapes(self):
        p = Path("/x")
        place = sl.Place("claude-code", "claude-work", "work", "live",
                         "projects/-w-beta/x.jsonl", p)
        self.assertEqual(sl.ref(place, 3, 0), "claude-work:projects/-w-beta/x.jsonl#L3#0")
        self.assertEqual(sl.ref(place, 3), "claude-work:projects/-w-beta/x.jsonl#L3")
        self.assertEqual(sl.ref(place), "claude-work:projects/-w-beta/x.jsonl")
        explicit = sl.Place("claude-code", "file", None, "explicit", "cap.jsonl", p)
        self.assertEqual(sl.ref(explicit, 4), "file:cap.jsonl#L4")


if __name__ == "__main__":
    unittest.main()
