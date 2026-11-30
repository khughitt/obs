import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from obs.spend import baseline, signals
from obs.spend.config import DEFAULTS
from support.spend_index import index_conn

H = 3_600_000
DAY = 24 * H
NOW = 40 * DAY
# The fixtures predate Amendment 1: one K of 2 and a 24 h trip window keep their numbers.
CFG = {**DEFAULTS, "k_claude_code": 2.0, "k_codex": 2.0, "window_hours": 24, "info_window_hours": 6}


class PeakTests(unittest.TestCase):
    def test_peak_exact_window(self):
        self.assertEqual(baseline.peak([(0, 5), (H, 7), (30 * H, 100)], 24 * H), 100)
        self.assertEqual(baseline.peak([(0, 5), (H, 7), (30 * H, 100)], 2 * H), 100)
        self.assertEqual(baseline.peak([(0, 5), (H, 7), (30 * H, 1)], 2 * H), 12)
        self.assertEqual(baseline.peak([(0, 5), (24 * H, 7)], 24 * H), 7)
        self.assertEqual(baseline.peak([(1, 5), (24 * H, 7)], 24 * H), 12)
        self.assertEqual(baseline.peak([], 24 * H), 0)

    def test_p99_nearest_rank(self):
        self.assertEqual(baseline.p99(list(range(1, 201))), 198)
        self.assertEqual(baseline.p99([4]), 4)


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.session, self.turn = index_conn(self)

    def trees(self, harness, count, start=1):
        """`count` single-session trees with 24 h peak equal to their number."""
        for n in range(start, start + count):
            self.session(harness, f"s{n}")
            self.turn(harness, f"s{n}", f"r{n}", NOW - H, n, 0)

    def test_tree_series_dedups_turns_unique(self):
        self.session("c", "root")
        self.session("c", "kid", "root")
        self.turn("c", "root", "r1", 100, 10, 1)
        self.turn("c", "root", "r1", 100, 10, 1, file_id=2)  # the same response in a second file
        self.turn("c", "kid", "r2", 50, 3, 2)
        self.turn("c", "kid", "r3", 5000, 9, 9)  # outside the range
        self.assertEqual(baseline.tree_series(self.conn, 0, 1000), {("c", "root"): [(50, 5), (100, 11)]})

    def test_added_index_harness_does_not_enter_spend_baselines(self):
        self.trees("codex", 200)
        self.session("agy", "huge")
        self.turn("agy", "huge", "agy-r1", NOW - H, 1_000_000, 500_000)
        result = baseline.compute(self.conn, NOW, CFG, [])
        self.assertEqual(set(result['harnesses']), set(baseline.SPEND_HARNESSES))
        self.assertEqual(result["harnesses"]["codex"]["trees"], 200)
        self.assertEqual(result["harnesses"]["codex"]["threshold"], 396)

    def test_compute_threshold_k_times_p99(self):
        self.trees("codex", 200)
        with mock.patch.object(baseline, "_revision", return_value=("f" * 40, None)):
            result = baseline.compute(self.conn, NOW, CFG, [])
        self.assertEqual(result["harnesses"]["codex"],
                         {"state": "ok", "threshold": 396, "p99": 198, "k": 2.0, "trees": 200,
                          "p99_info": 198})
        self.assertEqual(result["k"], {"claude-code": 2.0, "codex": 2.0})
        self.assertEqual((result["window_hours"], result["info_window_hours"]), (24, 6))
        self.assertEqual(result["excluded_source"], "state")
        self.assertEqual(result["history"], {"since": NOW - 30 * DAY, "until": NOW})
        self.assertTrue(result["id"].startswith(f"{NOW}-"))
        self.assertEqual(result["obs_revision"], "f" * 40)
        self.assertNotIn("diagnostics", result)

    def test_threshold_is_harness_k_times_trip_window_p99(self):
        for harness in baseline.SPEND_HARNESSES:
            for n in (1, 2, 3):
                file_id = 1 if harness == "codex" else 2
                self.session(harness, f"s{n}", file_id=file_id)
                # Two responses 60 h apart: the 72 h peak is 20 n, the 24 h peak 10 n.
                self.turn(harness, f"s{n}", f"{harness}-a{n}", NOW - 70 * H, 10 * n, 0, file_id=file_id)
                self.turn(harness, f"s{n}", f"{harness}-b{n}", NOW - 10 * H, 10 * n, 0, file_id=file_id)
        cfg = {**DEFAULTS, "min_trees": 3}
        harnesses = baseline.compute(self.conn, NOW, cfg, [])["harnesses"]
        self.assertEqual(harnesses["claude-code"], {"state": "ok", "threshold": 5.0 * 60, "p99": 60,
                                                    "k": 5.0, "trees": 3, "p99_info": 30})
        self.assertEqual(harnesses["codex"], {"state": "ok", "threshold": 3.5 * 60, "p99": 60,
                                              "k": 3.5, "trees": 3, "p99_info": 30})

    def test_insufficient_below_min_trees(self):
        self.trees("codex", 199)
        entry = baseline.compute(self.conn, NOW, CFG, [])["harnesses"]["codex"]
        self.assertEqual(entry, {"state": "insufficient", "threshold": None, "p99": None, "k": 2.0,
                                 "trees": 199, "p99_info": None})

    def test_compute_leaves_out_excluded(self):
        self.trees("codex", 201)
        history = [{"root": "codex:s201", "opened_at": NOW - H, "closed_at": None}]
        result = baseline.compute(self.conn, NOW, CFG, history, "state")
        self.assertEqual(result["excluded"], ["codex:s201"])
        self.assertEqual(result["harnesses"]["codex"]["trees"], 200)
        self.assertEqual(result["harnesses"]["codex"]["p99"], 198)

    def test_harness_without_turns_listed_insufficient(self):
        self.trees("codex", 200)
        harnesses = baseline.compute(self.conn, NOW, CFG, [])["harnesses"]
        self.assertEqual(harnesses["claude-code"], {"state": "insufficient", "threshold": None,
                                                    "p99": None, "k": 2.0, "trees": 0,
                                                    "p99_info": None})
        self.assertEqual(harnesses["codex"]["state"], "ok")

    def test_harness_all_trees_excluded_listed_insufficient(self):
        self.trees("codex", 2)
        history = [{"root": f"codex:s{n}", "opened_at": NOW - H, "closed_at": None} for n in (1, 2)]
        result = baseline.compute(self.conn, NOW, CFG, history)
        self.assertEqual(result["harnesses"]["codex"], {"state": "insufficient", "threshold": None,
                                                        "p99": None, "k": 2.0, "trees": 0,
                                                        "p99_info": None})
        self.assertEqual(result["excluded"], ["codex:s1", "codex:s2"])

    def test_unknown_excluded_source_refused(self):
        with self.assertRaisesRegex(ValueError, "excluded_source 'replay'"):
            baseline.compute(self.conn, NOW, CFG, [], "replay")

    def test_obs_revision_is_sha_or_none_with_diagnostic(self):
        result = baseline.compute(self.conn, NOW, CFG, [])
        if result["obs_revision"] is None:
            self.assertEqual(result["diagnostics"][0]["kind"], "obs_revision_unavailable")
        else:
            self.assertEqual(len(result["obs_revision"]), 40)


class ExcludedTests(unittest.TestCase):
    def test_excluded_open_and_aged_out(self):
        since, until = NOW - 30 * DAY, NOW
        history = [{"root": "a:1", "opened_at": 0, "closed_at": None},
                   {"root": "a:2", "opened_at": 0, "closed_at": since - 1},
                   {"root": "a:3", "opened_at": 0, "closed_at": since},
                   {"root": "a:4", "opened_at": 0, "closed_at": since + 1},
                   {"root": "a:5", "opened_at": until, "closed_at": None}]
        self.assertEqual(baseline.excluded(history, since, until), {"a:1", "a:4"})


class StateFileTests(unittest.TestCase):
    def test_load_history_and_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertEqual(baseline.load_history(state), ([], "none"))
            item = {"root": "a:1", "episode": "a:1@1", "opened_at": 1, "closed_at": None}
            (state / signals.STATE).write_text(json.dumps({"history": [item]}))
            self.assertEqual(baseline.load_history(state), ([item], "state"))
            # A history record without the fields the exclusion reads is unreadable, not a KeyError.
            (state / signals.STATE).write_text(json.dumps({"history": [{"root": "a:1"}]}))
            with self.assertRaisesRegex(ValueError,
                                        r"spend-state\.json: history\[0\] lacks episode, opened_at, closed_at"):
                baseline.load_history(state)
            (state / signals.STATE).write_text("{nope")
            with self.assertRaises(ValueError):
                baseline.load_history(state)
            baseline.publish(state, {"id": "x"})
            self.assertEqual(json.loads((state / signals.BASELINE).read_text()), {"id": "x"})


if __name__ == "__main__":
    unittest.main()
