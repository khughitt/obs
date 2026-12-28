"""The shared renderer copied from ops: its pinned bytes, and ops's cases run against the copy."""
from hashlib import sha256
import json
from pathlib import Path
import unittest

import ops_terminal as terminal

VENDOR = Path(__file__).resolve().parents[2] / "vendor" / "ops"
# Both files come from this ops main commit: src/ops/terminal.py and
# tests/fixtures/terminal-cases.json. A refresh replaces both and all three pins.
OPS_REVISION = "2e08225e8ff4bfd9abaed27bc848afe472e7cabd"
SHA256 = {
    "ops_terminal.py": "14b47c244d2ce4fb3cd35b856d4ab7205aab468e503ca1543d3ce18e763b014a",
    "terminal-cases.json": "d2b8f45ad456158f5ff20eadf4420acd3484d2a6bb7de4daf5174cbb0a15711c",
}
# Each array holds a function's inputs, then what it returns.
CHECKS = {
    "width": terminal.display_width,
    "clip": terminal.clip,
    "color_depth": lambda flag, setting, default, tty, env: terminal.color_depth(
        flag, setting, default, isatty=tty, env=env),
    "xterm_index": lambda rgb: terminal.xterm_index(tuple(rgb)),
    "foreground": lambda depth, rgb, index: terminal.foreground(depth, tuple(rgb), index),
    "text_sizing": lambda mode, depth, tty, env: terminal.text_sizing(mode, depth, isatty=tty, env=env),
    "scaled_name": terminal.scaled_name,
    "beside_scaled": lambda text, right: terminal.beside_scaled(text, right=right),
    "beside_groups": lambda text, right: terminal.beside_scaled(text, right=right),
}


class PinnedCopy(unittest.TestCase):
    def test_the_copy_is_the_pinned_ops_file(self):
        self.assertEqual(Path(terminal.__file__).resolve(), VENDOR / "ops_terminal.py")
        for name, digest in SHA256.items():
            with self.subTest(name=name, revision=OPS_REVISION):
                self.assertEqual(sha256((VENDOR / name).read_bytes()).hexdigest(), digest)

    def test_every_shared_case_holds(self):
        cases = json.loads((VENDOR / "terminal-cases.json").read_bytes())
        self.assertEqual(cases.pop("version"), 1)
        self.assertEqual(cases.keys(), CHECKS.keys())
        for name, rows in cases.items():
            self.assertTrue(rows, name)
            outputs = 2 if name in ("scaled_name", "beside_scaled", "beside_groups") else 1
            for row in rows:
                with self.subTest(name=name, row=ascii(row)):
                    want = tuple(row[-2:]) if outputs == 2 else row[-1]
                    self.assertEqual(CHECKS[name](*row[:-outputs]), want)


if __name__ == "__main__":
    unittest.main()
