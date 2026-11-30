"""The pinned meter stream returns complete, independently counted Codex files."""
import os
from pathlib import Path
import tempfile
import unittest

from obs import decoder
from spend.test_readers import count


class MeterTests(unittest.TestCase):
    def test_multi_file_vanished_and_unreadable(self):
        from obs.decoder import meters
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            roots = [{"harness": "codex", "path": home}]
            first, gone, last = (root / n for n in ("a.jsonl", "gone.jsonl", "b.jsonl"))
            first.write_text(count(100, "51", 2, 1) + 'bad rate_limits\n')
            last.write_text(count(200, "9", 3, 2))
            env = {"HOME": home, "PATH": os.defpath}
            files = [{"path": str(p), "size": p.stat().st_size if p.exists() else 1}
                     for p in (first, gone, last)]
            out = meters.scan(env, Path(__file__).resolve().parents[2], files, roots=roots)
            self.assertEqual([(f["path"], f["status"], f["malformed_lines"],
                               f["samples"][0]["balance"]) for f in out],
                             [(str(first), "ok", 1, 51.), (str(last), "ok", 0, 9.)])
            with self.assertRaisesRegex(decoder.DecoderError, "unreadable"):
                meters.scan(env, Path(__file__).resolve().parents[2],
                            [{"path": home, "size": 1}], roots=roots)
