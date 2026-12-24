"""The pre-flow proxy: counts over prepared episodes, never a parse of a transcript."""
import json
import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from obs.harness import stores  # noqa: E402
from obs.index import db  # noqa: E402
from obs.outcomes import baseline  # noqa: E402
from obs.outcomes.baseline import (baseline_run, proxy_report, read_episodes, indexed_population,  # noqa: E402
                      render)
from support.subprocess_env import subprocess_env  # noqa: E402

MINUTE = 60_000
WINDOW = 10 * MINUTE
SCRIPT = Path(__file__).resolve().parents[2] / "bin/obs"


def episode(**overrides):
    base = {"id": "3f2a9c1d0e7b", "task_id": "demo-000001", "session_key": "codex:s",
            "started_at": 0, "ended_at": 1000, "parked_at": None, "closed_at": None,
            "next_human_at": 700_000, "status_question": True, "label_source": "heuristic",
            "anchor_source": "result", "closure_source": None, "window_complete": True,
            "join_class": "inferred", "source_refs": ["codex:s:/store/rollout.jsonl#L42"]}
    base.update(overrides)
    return base


class Proxy(unittest.TestCase):
    def test_harnesses_is_the_shared_constant(self):
        self.assertIs(baseline.HARNESSES, stores.HARNESSES)

    def test_proxy_requires_no_park_within_window(self):
        row = {"task_id": "demo-000001", "session_key": "codex:s",
               "started_at": 0, "ended_at": 1000, "parked_at": None,
               "closed_at": None, "next_human_at": 700000,
               "status_question": True, "window_complete": True,
               "join_class": "inferred", "source_refs": ["session:s:offset:42"]}
        self.assertEqual(proxy_report([row], 600000)["incidents"], 1)
        row["parked_at"] = 2000
        self.assertEqual(proxy_report([row], 600000)["incidents"], 0)

    def test_handled_within_window_stays_in_the_denominator(self):
        for field in ("parked_at", "closed_at"):
            with self.subTest(field=field):
                report = proxy_report([episode(**{field: 1000 + WINDOW})], WINDOW)
                self.assertEqual((report["eligible"], report["incidents"], report["handled"]), (1, 0, 1))
        late = proxy_report([episode(closed_at=1000 + WINDOW + 1)], WINDOW)
        self.assertEqual((late["eligible"], late["incidents"], late["handled"]), (1, 1, 0))

    def test_park_before_the_turn_ended_is_handled(self):
        report = proxy_report([episode(started_at=0, ended_at=5000, parked_at=2000)], WINDOW)
        self.assertEqual((report["incidents"], report["handled"]), (0, 1))

    def test_question_label_decides_the_incident_not_the_denominator(self):
        report = proxy_report([episode(status_question=False), episode(id="b", status_question=True)], WINDOW)
        self.assertEqual((report["eligible"], report["incidents"], report["rate"]), (2, 1, 0.5))

    def test_exclusions(self):
        rows = [episode(id="a", session_key=None, join_class="unknown"),
                episode(id="b", window_complete=False),
                episode(id="c", next_human_at=None, status_question=None),
                episode(id="d", status_question=None),
                episode(id="e")]
        report = proxy_report(rows, WINDOW)
        self.assertEqual(report["supplied"], 5)
        self.assertEqual(report["eligible"], 1)
        self.assertEqual(report["exclusions"],
                         {"join_unknown": 1, "window_incomplete": 1, "no_next_human_turn": 1, "label_missing": 1})
        self.assertEqual(report["excluded"], [
            {"id": "a", "reason": "join_unknown"}, {"id": "b", "reason": "window_incomplete"},
            {"id": "c", "reason": "no_next_human_turn"}, {"id": "d", "reason": "label_missing"}])

    def test_exclusion_precedence_names_one_reason(self):
        report = proxy_report([episode(session_key=None, join_class="unknown", window_complete=False,
                                       next_human_at=None, status_question=None)], WINDOW)
        self.assertEqual(report["excluded"], [{"id": "3f2a9c1d0e7b", "reason": "join_unknown"}])

    def test_next_human_turn_inside_the_window_still_counts(self):
        # The window is about park/close evidence, not about how soon the human asked.
        report = proxy_report([episode(next_human_at=1000 + MINUTE)], WINDOW)
        self.assertEqual(report["incidents"], 1)

    def test_by_harness_and_coverage(self):
        rows = [episode(id="a", session_key="codex:s", join_class="stamped", anchor_source="note"),
                episode(id="b", session_key="claude-code:c", status_question=False, label_source="reviewed"),
                episode(id="c", session_key="claude-code:d", window_complete=False)]
        report = proxy_report(rows, WINDOW)
        self.assertEqual(report["by_harness"]["codex"],
                         {"supplied": 1, "eligible": 1, "incidents": 1, "handled": 0, "rate": 1.0,
                          "exclusions": {}, "anchor_source": {"note": 1}, "join_class": {"stamped": 1},
                          "label_source": {"heuristic": 1}})
        claude = report["by_harness"]["claude-code"]
        self.assertEqual((claude["supplied"], claude["eligible"], claude["incidents"], claude["rate"]), (2, 1, 0, 0.0))
        self.assertEqual(claude["exclusions"], {"window_incomplete": 1})
        self.assertEqual(claude["label_source"], {"reviewed": 1, "heuristic": 1})

    def test_rate_is_null_without_a_denominator(self):
        report = proxy_report([episode(window_complete=False)], WINDOW)
        self.assertEqual((report["eligible"], report["rate"]), (0, None))
        self.assertEqual(proxy_report([], WINDOW)["by_harness"], {})

    def test_incident_refs_locate_evidence_without_text(self):
        report = proxy_report([episode(), episode(id="b", status_question=False)], WINDOW)
        self.assertEqual(report["incident_refs"], [
            {"id": "3f2a9c1d0e7b", "task_id": "demo-000001", "session_key": "codex:s",
             "ended_at": 1000, "next_human_at": 700_000, "label_source": "heuristic",
             "source_refs": ["codex:s:/store/rollout.jsonl#L42"]}])
        self.assertEqual(report["handled_refs"], [])
        self.assertEqual(json.dumps(report).count("rollout.jsonl"), 1)

    def test_rejects_invalid_shapes(self):
        bad = [episode(ended_at=None), episode(started_at=5000, ended_at=1000),
               episode(next_human_at=500), episode(status_question="yes"),
               episode(window_complete=None), episode(session_key=7), episode(source_refs=[]),
               {k: v for k, v in episode().items() if k != "task_id"},
               episode(join_class="stamped", session_key=None), episode(parked_at=-1),
               episode(status_question=1), episode(status_question=0), episode(anchor_source={"a": 1}),
               episode(label_source=3), episode(closure_source=[]),
               {k: v for k, v in episode(parked_at=-1).items() if k != "id"},
               {k: v for k, v in episode(status_question="yes").items() if k != "id"}]
        for row in bad:
            with self.subTest(row=row), self.assertRaises(ValueError):
                proxy_report([row], WINDOW)

    def test_duplicate_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            proxy_report([episode(), episode()], WINDOW)
        with self.assertRaises(ValueError):
            proxy_report([episode(id=12)], WINDOW)
        # The plan's fixture carries no id (it predates session-episodes): tolerated, never duplicated.
        unnamed = {k: v for k, v in episode().items() if k != "id"}
        report = proxy_report([unnamed, dict(unnamed)], WINDOW)
        self.assertEqual(report["incidents"], 2)
        self.assertEqual(report["incident_refs"][0]["id"], None)

    def test_window_must_be_positive(self):
        for window in (0, -1, None):
            with self.subTest(window=window), self.assertRaises(ValueError):
                proxy_report([episode()], window)


class Input(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, rows):
        path = self.dir / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    def test_read_episodes_keeps_order_and_rejects_bad_lines(self):
        path = self.write("episodes.jsonl", [episode(id="a"), episode(id="b")])
        self.assertEqual([r["id"] for r in read_episodes(path)], ["a", "b"])
        path.write_text('{"id": "a"}\nnot json\n')
        with self.assertRaises(ValueError):
            read_episodes(path)
        path.write_text("[1, 2]\n")
        with self.assertRaises(ValueError):
            read_episodes(path)

    def test_read_episodes_tolerates_a_final_blank_line_only(self):
        path = self.dir / "episodes.jsonl"
        path.write_text(json.dumps(episode()) + "\n\n")
        self.assertEqual(len(read_episodes(path)), 1)
        path.write_text(json.dumps(episode()) + "\n\n" + json.dumps(episode(id="b")) + "\n")
        with self.assertRaises(ValueError):
            read_episodes(path)

    def test_run_writes_baseline_json_with_provenance(self):
        path = self.write("episodes.jsonl", [episode(), episode(id="b", status_question=False)])
        (self.dir / "summary.json").write_text(json.dumps({"anchors_seen": 9, "episodes": 2}))
        state = self.dir / "obs"
        report = baseline_run(state, path, window_ms=WINDOW, now=5_000_000, population=None)
        saved = json.loads((state / "baseline.json").read_text())
        self.assertEqual(saved, report)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["generated_at"], 5_000_000)
        self.assertEqual(report["window_ms"], WINDOW)
        self.assertEqual(report["input"]["path"], str(path.resolve()))
        self.assertEqual(report["input"]["summary"], {"anchors_seen": 9, "episodes": 2})
        self.assertEqual(len(report["input"]["sha256"]), 64)
        self.assertEqual(report["population"], None)
        self.assertEqual((report["supplied"], report["eligible"], report["incidents"]), (2, 2, 1))
        self.assertEqual((state / "baseline.json").stat().st_mode & 0o777, 0o600)

    def test_run_without_a_summary_beside_the_input(self):
        path = self.write("episodes.jsonl", [episode()])
        report = baseline_run(self.dir / "obs", path, window_ms=WINDOW, now=1, population=None)
        self.assertIsNone(report["input"]["summary"])

    def test_run_with_an_explicit_summary(self):
        path = self.write("episodes.jsonl", [episode()])
        summary = self.dir / "run.json"
        summary.write_text(json.dumps({"episodes": 1}))
        report = baseline_run(self.dir / "obs", path, window_ms=WINDOW, now=1, population=None, summary=summary)
        self.assertEqual(report["input"]["summary"], {"episodes": 1})
        summary.write_text("[]")
        with self.assertRaises(ValueError):
            baseline_run(self.dir / "obs", path, window_ms=WINDOW, now=1, population=None, summary=summary)

    def test_run_never_edits_the_input(self):
        path = self.write("episodes.jsonl", [episode()])
        before = path.read_bytes()
        baseline_run(self.dir / "obs", path, window_ms=WINDOW, now=1, population=None)
        self.assertEqual(path.read_bytes(), before)

    def test_invalid_input_leaves_no_baseline(self):
        path = self.write("episodes.jsonl", [episode(ended_at=None)])
        state = self.dir / "obs"
        with self.assertRaises(ValueError):
            baseline_run(state, path, window_ms=WINDOW, now=1, population=None)
        self.assertFalse((state / "baseline.json").exists())

    def test_indexed_population_counts_interactive_main_line_sessions(self):
        state = self.dir / "obs"
        conn = db.open_index(state)
        try:
            conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                         "VALUES (1, 'codex', '/p/a', 1, 1, 1, 1)")
            rows = [("codex", "s1", 0, 1, None), ("codex", "s2", 1, 0, None), ("codex", "s3", 0, 0, None),
                    ("claude-code", "c1", 0, 1, None), ("claude-code", "c2", 0, 1, "c3")]
            for harness, sid, subagent, interactive, superseded in rows:
                conn.execute("INSERT INTO sessions (file_id, harness, session_id, subagent, interactive, superseded_by, "
                             "human_turns, assistant_msgs, tool_calls, compactions, interruptions, active_seconds, "
                             "questions, questions_with_rec, rec_accepted, rec_free_text, tasks_cmds, commits, "
                             "test_runs, waits) VALUES (1, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '', 0, 0, '')",
                             (harness, sid, subagent, interactive, superseded))
            conn.commit()
            self.assertEqual(indexed_population(conn), {
                "codex": {"sessions": 3, "interactive": 1},
                "claude-code": {"sessions": 2, "interactive": 1}})
            conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, missing_since_ms) "
                         "VALUES (2, 'claude-code', '/p/old-c1', 2, 1, 1, 1, 10)")
            conn.execute("INSERT INTO sessions (file_id, harness, session_id, subagent, interactive, superseded_by, "
                         "human_turns, assistant_msgs, tool_calls, compactions, interruptions, active_seconds, "
                         "questions, questions_with_rec, rec_accepted, rec_free_text, tasks_cmds, commits, "
                         "test_runs, waits) VALUES "
                         "(2, 'claude-code', 'c1', 0, 1, 'c1', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '', 0, 0, ''), "
                         "(2, 'codex', 's1', 0, 1, NULL, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '', 0, 0, '')")
            conn.commit()
            self.assertEqual(indexed_population(conn), {
                "codex": {"sessions": 3, "interactive": 1},
                "claude-code": {"sessions": 2, "interactive": 1}})
        finally:
            conn.close()
        with closing(sqlite3.connect(":memory:")) as empty:
            self.assertEqual(indexed_population(empty), None)

    def test_render_is_one_screen(self):
        path = self.write("episodes.jsonl", [episode(), episode(id="b", session_key="claude-code:c", status_question=False)])
        report = baseline_run(self.dir / "obs", path, window_ms=WINDOW, now=1,
                              population={"codex": {"sessions": 3, "interactive": 1}})
        text = render(report)
        self.assertIn("eligible=2 incidents=1 handled=0 rate=0.500", text)
        self.assertIn("indexed sessions: none", render({**report, "population": {}}))
        self.assertIn("indexed sessions: unavailable", render({**report, "population": None}))
        self.assertIn("codex", text)
        self.assertIn("3f2a9c1d0e7b", text)
        self.assertNotIn("rollout.jsonl", text)


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "obs"
        self.input = self.dir / "episodes.jsonl"
        self.input.write_text(json.dumps(episode()) + "\n")

    def run_obs(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), "--state-dir", str(self.state), *args],
                              capture_output=True, text=True, env=subprocess_env(self.dir))

    def test_baseline_json_writes_and_prints_the_report(self):
        out = self.run_obs("--json", "baseline", "--input", str(self.input), "--window-minutes", "10")
        self.assertEqual((out.returncode, out.stderr), (0, ""))
        report = json.loads(out.stdout)
        self.assertEqual((report["incidents"], report["window_ms"]), (1, WINDOW))
        self.assertEqual(json.loads((self.state / "baseline.json").read_text()), report)
        self.assertIn("population", report)

    def test_baseline_pretty_by_default(self):
        out = self.run_obs("baseline", "--input", str(self.input))
        self.assertEqual(out.returncode, 0)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(out.stdout)
        self.assertIn("window=10m", out.stdout)

    def test_baseline_failure_is_the_error_object(self):
        unnamed = {k: v for k, v in episode(parked_at=-1).items() if k != "id"}
        self.input.write_text(json.dumps(unnamed) + "\n")
        out = self.run_obs("--json", "baseline", "--input", str(self.input))
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "baseline_failed")
        self.input.write_text("nope\n")
        out = self.run_obs("--json", "baseline", "--input", str(self.input))
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "baseline_failed")
        out = self.run_obs("--json", "baseline", "--input", str(self.dir / "missing.jsonl"))
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "baseline_failed")

    def test_window_minutes_must_be_positive(self):
        out = self.run_obs("baseline", "--input", str(self.input), "--window-minutes", "0")
        self.assertEqual(out.returncode, 2)
        self.assertIn("--window-minutes", out.stderr)


if __name__ == "__main__":
    unittest.main()
