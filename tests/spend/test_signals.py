import json
import os
import stat
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from obs.spend import signals
from obs.state import write_private

NOW = 10_000_000


def entry(measured_at=NOW, threshold=400):
    return signals.tree_entry(root="codex:abc", harness="codex", root_session="abc", root_resolved=True,
                              episode="codex:abc@5", value=900, threshold=threshold, value_info=100,
                              first_crossed_at=5, measured_at=measured_at, observed_at=measured_at,
                              complete=True, children=2, last_context_tokens=7,
                              responses_last_hour=3, window_hours=72, info_window_hours=24,
                              codex_home=".codex", credits_drawn_24h=1.5)


def make_view(trees, generated_at=NOW):
    return signals.view(generated_at=generated_at, status="ok", baseline={"id": "b", "computed_at": 1,
                        "harnesses": {}}, credits={}, coverage={"files_seen": 0, "files_unfinished": 0,
                        "files_starved": [], "trees_unfinished": []}, trees=trees)


class SignalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def test_constants(self):
        self.assertEqual((signals.SCHEMA, signals.SIGNALS, signals.BASELINE, signals.STATE, signals.LOCK),
                         (1, "spend-signals.json", "spend-baseline.json", "spend-state.json", "spend.lock"))

    def test_entry_fields(self):
        e = entry()
        self.assertEqual(sorted(e), sorted(["root", "harness", "root_session", "root_resolved", "episode",
            "metric", "window_hours", "info_window_hours", "value", "threshold", "ratio", "value_info", "first_crossed_at",
            "measured_at", "observed_at", "complete", "children", "last_context_tokens",
            "responses_last_hour", "codex_home", "credits_drawn_24h"]))
        self.assertEqual((e["metric"], e["window_hours"], e["ratio"]), ("tokens", 72, 2.25))

    def test_entry_fields_constant(self):
        self.assertEqual(sorted(entry()), sorted(signals.TREE_FIELDS))

    def test_entry_refuses_a_threshold_that_is_not_positive(self):
        for threshold in (0, -1.0, float("nan")):
            with self.subTest(threshold=threshold):
                with self.assertRaisesRegex(ValueError, "threshold"):
                    entry(threshold=threshold)

    def test_failed_replacement_keeps_the_published_file(self):
        write_private(self.dir, signals.SIGNALS, {"run": 1})
        for step in ("fsync", "rename"):
            with self.subTest(step=step), \
                 patch(f"obs.state.os.{step}", side_effect=OSError("simulated crash")), \
                 self.assertRaisesRegex(OSError, "simulated crash"):
                write_private(self.dir, signals.SIGNALS, {"run": 2})
            self.assertEqual(json.loads((self.dir / signals.SIGNALS).read_text()), {"run": 1})
            self.assertEqual([p.name for p in self.dir.iterdir()], [signals.SIGNALS])

    def test_view_round_trip(self):
        view = make_view([entry()])
        self.assertEqual(view["schema"], 1)
        self.assertEqual(view["stale_after_ms"], 600_000)
        write_private(self.dir, signals.SIGNALS, view)
        path = self.dir / signals.SIGNALS
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        back = signals.read_view(self.dir, NOW, 600_000)
        self.assertFalse(back["stale"])
        self.assertEqual([{k: v for k, v in t.items() if k != "stale"} for t in back["trees"]], view["trees"])
        self.assertFalse(back["trees"][0]["stale"])
        self.assertEqual(json.loads(path.read_bytes())["trees"], view["trees"])

    def test_stale_file_and_entry(self):
        view = make_view([entry(NOW - 600_001), entry(NOW - 600_000)], generated_at=NOW - 600_001)
        write_private(self.dir, signals.SIGNALS, view)
        back = signals.read_view(self.dir, NOW, 600_000)
        self.assertTrue(back["stale"])
        self.assertEqual([t["stale"] for t in back["trees"]], [True, False])
        write_private(self.dir, signals.SIGNALS, make_view([entry(NOW - 600_001), entry()]))
        back = signals.read_view(self.dir, NOW, 600_000)
        self.assertFalse(back["stale"])
        self.assertEqual([t["stale"] for t in back["trees"]], [True, False])

    def test_missing_and_unreadable(self):
        back = signals.read_view(self.dir, NOW, 600_000)
        self.assertEqual(back["diagnostics"], [{"kind": "no_view"}])
        self.assertTrue(back["stale"])
        self.assertEqual(back["trees"], [])
        (self.dir / signals.SIGNALS).write_text("{nope")
        self.assertEqual(signals.read_view(self.dir, NOW, 600_000)["diagnostics"], [{"kind": "unreadable_view"}])
        (self.dir / signals.SIGNALS).write_text(json.dumps({"schema": 99, "generated_at": NOW}))
        back = signals.read_view(self.dir, NOW, 600_000)
        self.assertEqual(back["diagnostics"], [{"kind": "unreadable_view"}])
        self.assertTrue(back["stale"])
        (self.dir / signals.SIGNALS).write_text(json.dumps({"schema": 1, "generated_at": "x", "trees": []}))
        self.assertEqual(signals.read_view(self.dir, NOW, 600_000)["diagnostics"], [{"kind": "unreadable_view"}])


if __name__ == "__main__":
    unittest.main()
