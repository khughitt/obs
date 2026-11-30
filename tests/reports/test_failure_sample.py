"""The failure-label sample: what is drawn, what the labeller sees, and how answers score."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from obs.index import db

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import failure_sample  # noqa: E402

DAY = 86_400_000
NOW = 1_800_000_000_000


class Draw(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.conn = db.open_index(self.dir / "state")
        self.addCleanup(self.conn.close)
        self.files = 0

    def session(self, name, calls, *, age=1, harness="codex", path=None, parent=None, mode="timeout"):
        self.files += 1
        path = path or f"/home/u/.codex/sessions/{name}.jsonl"
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                          "VALUES (?, ?, ?, 1, 1, 1, 1)", (self.files, harness, path))
        self.conn.execute(
            "INSERT INTO sessions (file_id, harness, session_id, parent_session, human_turns, assistant_msgs, "
            "tool_calls, compactions, interruptions, active_seconds, questions, questions_with_rec, rec_accepted, "
            "rec_free_text, tasks_cmds, commits, test_runs, waits) "
            "VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '{}', 0, 0, '[]')", (self.files, harness, name, parent))
        for number in range(calls):
            self.conn.execute(
                "INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, input_bytes, is_error, "
                "interrupted, failure_mode, failure_kind) VALUES (?, ?, ?, ?, ?, 'exec', 1, 1, 0, ?, 'environment')",
                (self.files, harness, name, f"{name}-{number}", NOW - age * DAY, mode))

    def draw(self, *, excluded=(), size=100, seed=1):
        return failure_sample.draw(self.conn, "codex", seed=seed, now_ms=NOW, excluded=set(excluded), size=size)

    def test_at_most_two_per_session_and_the_same_seed_repeats(self):
        for name in "abcdefgh":
            self.session(name, 5)
        drawn = self.draw(size=10)
        self.assertEqual(len(drawn["cases"]), 10)
        self.assertLessEqual(max(sum(c["session"] == n for c in drawn["cases"]) for n in "abcdefgh"), 2)
        self.assertEqual(drawn, self.draw(size=10))
        self.assertNotEqual(drawn["cases"], self.draw(size=10, seed=2)["cases"])

    def test_the_window_widens_once_then_reports_a_short_sample(self):
        self.session("recent", 1)
        self.session("older", 1, age=20)
        self.session("ancient", 1, age=40)
        drawn = self.draw(size=2)
        self.assertEqual((drawn["days"], len(drawn["cases"])), (28, 2))
        short = self.draw(size=5)
        self.assertEqual((short["days"], len(short["cases"]), short["requested"]), (28, 2, 5))
        self.assertEqual(self.draw(size=1)["days"], 14)

    def test_unlabelled_calls_are_counted_and_never_drawn(self):
        self.session("a", 1)
        self.session("b", 3, mode=None)
        drawn = self.draw(size=1)
        self.assertEqual(([c["session"] for c in drawn["cases"]], drawn["unlabelled"]), (["a"], 3))

    def test_excluded_sessions_and_their_descendants_are_absent(self):
        self.session("a", 1)
        self.session("child", 1, parent="a")
        self.session("grandchild", 1, parent="child")
        self.session("b", 1)
        drawn = self.draw(excluded={"codex:a"}, size=4)
        self.assertEqual([c["session"] for c in drawn["cases"]], ["b"])
        self.assertEqual(drawn["excluded_calls"], 3)

    def test_an_exclusion_that_names_nothing_is_refused(self):
        self.session("a", 1)
        for excluded in ({"a"}, {"codex:missing"}):
            with self.subTest(excluded=excluded), self.assertRaises(ValueError):
                self.draw(excluded=excluded)
        self.assertEqual(len(self.draw(excluded={"claude-code:elsewhere"})["cases"]), 1)

    def test_any_copy_naming_an_excluded_parent_excludes_the_session(self):
        self.session("a", 1)
        self.session("child", 1, parent="a")
        self.session("child", 0, path="/copy.jsonl")
        self.assertEqual(self.draw(excluded={"codex:a"})["cases"], [])

    def test_only_the_named_harness_and_failed_calls_are_drawn(self):
        self.session("a", 1)
        self.session("c", 1, harness="claude-code", path="/home/u/.claude-work/projects/p/c.jsonl")
        self.conn.execute("UPDATE tool_calls SET is_error = 0 WHERE session_id = 'a'")
        self.assertEqual(self.draw()["cases"], [])
        claude = failure_sample.draw(self.conn, "claude-code", seed=1, now_ms=NOW, excluded=set(), size=5)
        self.assertEqual([c["store"] for c in claude["cases"]], ["work"])

    def test_a_copied_call_is_drawn_once(self):
        self.session("a", 1)
        self.session("b", 0)
        self.conn.execute("INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, input_bytes, "
                          "is_error, interrupted, failure_mode) VALUES (2, 'codex', 'b', 'a-0', ?, 'exec', 1, 1, 0, "
                          "'timeout')", (NOW - DAY,))
        self.assertEqual(len(self.draw()["cases"]), 1)

    def test_cli_writes_private_cases_without_labels_and_never_overwrites(self):
        self.session("a", 1)
        self.conn.commit()
        self.conn.close()
        out = self.dir / "private"
        argv = [sys.executable, str(ROOT / "scripts/failure_sample.py"), "draw", "--state-dir",
                str(self.dir / "state"), "--harness", "codex", "--seed", "1", "--now-ms", str(NOW),
                "--private-dir", str(out)]
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "PYTHONPATH": str(ROOT / "src")}
        done = subprocess.run(argv, env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        cases = (out / "codex-cases.jsonl").read_text()
        self.assertNotIn("timeout", cases)
        self.assertNotIn("environment", cases)
        self.assertIn('"failure_mode": "timeout"', (out / "codex-predictions.jsonl").read_text())
        for path in out.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotEqual(subprocess.run(argv, env=env, capture_output=True).returncode, 0)


class Score(unittest.TestCase):
    PAIRS = (("search_no_match", "search_no_match"), ("search_no_match", "diff_found"),
             ("search_no_match", "none of these"), ("search_no_match", "cannot tell"),
             ("unclassified", "timeout"), ("unclassified", "cannot tell"), ("multiple", "timeout"))

    def score(self, pairs, kinds=()):
        kinds = kinds or [(None, "cannot tell")] * len(pairs)
        cases = [{"case": str(i), "store": "personal"} for i in range(len(pairs))]
        predictions = [{"case": str(i), "failure_mode": p, "failure_kind": k[0]}
                       for i, ((p, _), k) in enumerate(zip(pairs, kinds))]
        answers = [{"case": str(i), "mode": a, "kind": k[1]} for i, ((_, a), k) in enumerate(zip(pairs, kinds))]
        return failure_sample.score(cases, predictions, answers)

    def test_modes(self):
        result = self.score(self.PAIRS)["mode"]
        self.assertEqual({k: result[k] for k in ("right", "wrong", "asserted_cannot_tell", "missed", "multiple",
                                                 "unclassified")},
                         {"right": 1, "wrong": 2, "asserted_cannot_tell": 1, "missed": 2, "multiple": 1,
                          "unclassified": 2})
        self.assertAlmostEqual(result["wrong_share"], 2 / 3)
        self.assertAlmostEqual(result["strict_wrong_share"], 3 / 4)
        # A labelled cause is one the labeller named: right, wrong by name, or missed.
        self.assertEqual((result["caught"], result["named"]), (1, 4))
        self.assertIs(result["stop"], True)

    def test_kinds_score_on_their_own_answer(self):
        pairs = [("timeout", "timeout")] * 4
        result = self.score(pairs, [("agent", "agent"), ("agent", "guard"), ("agent", "cannot tell"), (None, "agent")])
        kind = result["kind"]
        self.assertEqual((kind["right"], kind["wrong"], kind["asserted_cannot_tell"], kind["missed"]), (1, 1, 1, 1))
        self.assertIs(result["mode"]["stop"], False)

    def test_exactly_ten_percent_is_not_a_stop(self):
        pairs = [("timeout", "timeout")] * 9 + [("timeout", "cd_failed")]
        self.assertIs(self.score(pairs)["mode"]["stop"], False)
        self.assertIs(self.score(pairs + [("timeout", "cd_failed")])["mode"]["stop"], True)

    def test_an_empty_denominator_has_no_share_or_interval(self):
        result = self.score([("unclassified", "cannot tell")])["mode"]
        self.assertEqual((result["wrong_share"], result["wrong_interval"], result["stop"]), (None, None, False))
        self.assertIsNone(failure_sample.wilson(0, 0))

    def test_wilson_interval(self):
        low, high = failure_sample.wilson(2, 17)
        self.assertAlmostEqual(low, 0.0329, places=3)
        self.assertAlmostEqual(high, 0.3434, places=3)

    def test_answers_must_cover_the_cases_with_listed_values(self):
        cases = [{"case": "0", "store": "personal"}]
        predictions = [{"case": "0", "failure_mode": "timeout", "failure_kind": "environment"}]
        for answers in ([], [{"case": "0", "mode": "nonsense", "kind": "agent"}],
                        [{"case": "0", "mode": "timeout", "kind": "nobody"}],
                        [{"case": "0", "mode": "unclassified", "kind": "agent"}],
                        [{"case": "0", "mode": "timeout", "kind": "agent"}] * 2,
                        [{"case": "1", "mode": "timeout", "kind": "agent"}]):
            with self.subTest(answers=answers), self.assertRaises(ValueError):
                failure_sample.score(cases, predictions, answers)

    def test_an_answer_cannot_change_a_prediction_or_store(self):
        cases = [{"case": "0", "store": "personal"}]
        predictions = [{"case": "0", "failure_mode": "timeout", "failure_kind": "environment"}]
        answer = {"case": "0", "mode": "cd_failed", "kind": "agent"}
        plain = failure_sample.score(cases, predictions, [answer])
        forged = failure_sample.score(cases, predictions, [{**answer, "failure_mode": "cd_failed", "store": "work"}])
        self.assertEqual(plain, forged)

    def test_confusions_are_counted(self):
        self.assertEqual(self.score(self.PAIRS)["mode"]["table"],
                         [{"predicted": "multiple", "answered": "timeout", "count": 1},
                          {"predicted": "search_no_match", "answered": "diff_found", "count": 1},
                          {"predicted": "search_no_match", "answered": "none of these", "count": 1},
                          {"predicted": "unclassified", "answered": "timeout", "count": 1}])


if __name__ == "__main__":
    unittest.main()
