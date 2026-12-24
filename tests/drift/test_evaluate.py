from support.harness_metadata import DECLARATIONS
import datetime
import fcntl
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


from obs.drift import _catalog
from obs.drift import evaluate
from obs.index import db
from obs.drift import _series
from support.tasks_stubs import tasks_stub

SESSION_SQL = ("INSERT INTO sessions (file_id, harness, session_id, subagent, interactive, start_ms, "
               "end_ms, human_turns, assistant_msgs, tool_calls, compactions, interruptions, "
               "active_seconds, questions, questions_with_rec, rec_accepted, rec_free_text, "
               "tasks_cmds, commits, test_runs, waits) "
               "VALUES (1, 'codex', ?, 0, 1, ?, ?, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, '{}', 0, 0, '[]')")
TURN_SQL = ("INSERT INTO turns (file_id, harness, session_id, response_id, seq, at_ms, "
            "context_tokens, cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, "
            "thinking_tokens, after_compaction, output_text_bytes, prompt_bytes, native) "
            "VALUES (1, 'codex', 'a', ?, 1, ?, 1, 0, 0, 1, 1, 0, 0, 0, 0, '{}')")


class Interleaved:
    """A connection whose statement containing `marker` first runs `action` (once)."""

    def __init__(self, conn, marker, action):
        self.conn, self.marker, self.action, self.fired = conn, marker, action, False

    def execute(self, sql, *args):
        if self.marker in sql and not self.fired:
            self.fired = True
            self.action()
        return self.conn.execute(sql, *args)


class DriftCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.state.mkdir(mode=0o700)
        self.env = tasks_stub(Path(tmp.name))

    def test_refuses_a_missing_or_old_index(self):
        with self.assertRaisesRegex(ValueError, "obs index"):
            evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)

    def test_no_eligible_day_is_a_successful_incomplete_run(self):
        db.open_index(self.state).close()
        view = evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)
        self.assertEqual((view["complete"], view["episodes"], view["resolved"]), (False, [], []))
        self.assertEqual(view["window"]["to"], None)
        self.assertEqual(json.loads((self.state / "drift.json").read_text())["evaluated_at"], 1000)
        self.assertFalse((self.state / "drift_state.json").exists())
        self.assertEqual(evaluate.replay(self.state, self.env, None, declarations=DECLARATIONS)["episodes"], [])

    def test_no_eligible_day_still_carries_instruction_diagnostics(self):
        """Ruling: evaluate() must not drop context_diagnostics on its empty-window
        early return; unavailable instruction roots are reported even with no eligible day."""
        db.open_index(self.state).close()
        tasks = Path(self.env["XDG_CONFIG_HOME"]) / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "projects.toml").write_text("[projects\n")
        view = evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)
        self.assertFalse(view["complete"])
        kinds = [d["kind"] for d in view["diagnostics"]]
        self.assertIn("context_unavailable", kinds)
        self.assertIn("no_eligible_day", kinds)

    def test_instruction_path_collection_uses_the_run_environment(self):
        conn = db.open_index(self.state)
        at = 1788609600000  # 2026-09-05 noon UTC
        conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                     "VALUES (1, 'codex', '/f', 1, 1, 1, 1)")
        conn.execute(SESSION_SQL, ("a", at, at))
        conn.execute("INSERT INTO index_runs VALUES (?, ?, 1)", (at, at + 2 * 86400000))
        conn.execute("INSERT INTO context_files VALUES ('codex', 'tack', 'project', '/former/AGENTS.md', 1, 1, '')")
        conn.close()
        def authority(inputs, env, run=None):
            self.assertEqual(env, self.env)
            answers = {name: {"kind": "prefix", "status": "resolved", "prefix": name, "root": "/live"}
                       for name in ("dots", "lore", "tack")}
            answers["/former/AGENTS.md"] = {"kind": "path", "status": "resolved", "prefix": "tack",
                "root": "/live", "relpath": "AGENTS.md", "via": "former-root", "location": "/former"}
            return {value: {"input": value, **answers[value]} for value in inputs}, []
        def git(argv, **kwargs):
            self.assertEqual(argv[-2:], ["--", "AGENTS.md"])
            return subprocess.CompletedProcess(argv, 0, "abc\t2026-09-05\tproof\n", "")
        with patch("obs.drift.context_events.names.resolve", side_effect=authority):
            view = evaluate.run(self.state, self.env, at + 3 * 86400000, run_git=git, declarations=DECLARATIONS)
        self.assertTrue(view["complete"])
        self.assertEqual(view["diagnostics"], [])

    def test_a_concurrent_run_is_busy(self):
        db.open_index(self.state).close()
        lock = os.open(self.state / "drift.lock", os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(evaluate.Busy):
            evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)

    def test_non_blocking_flock_error_closes_lock_fd(self):
        opened = []
        real_open = os.open
        def track_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if path == "drift.lock":
                opened.append(fd)
            return fd
        with patch("os.open", side_effect=track_open), \
                patch("fcntl.flock", side_effect=OSError("flock failed")):
            with self.assertRaisesRegex(OSError, "flock failed"):
                evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)
        self.assertEqual(len(opened), 1)
        try:
            with self.assertRaises(OSError):
                os.fstat(opened[0])
        except AssertionError:
            os.close(opened[0])
            raise

    def test_existing_wrong_mode_lock_file_is_refused(self):
        db.open_index(self.state).close()
        lock_path = self.state / "drift.lock"
        lock_path.touch(mode=0o600)
        lock_path.chmod(0o644)
        with self.assertRaises(PermissionError):
            evaluate.run(self.state, self.env, 1000, declarations=DECLARATIONS)

    def test_one_evaluation_reads_one_snapshot(self):
        writer = db.open_index(self.state)
        self.addCleanup(writer.close)
        day = datetime.date(2026, 9, 1)
        at = int(datetime.datetime(2026, 9, 1, 12, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        writer.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                       "VALUES (1, 'codex', '/f', 1, 1, 1, 1)")
        writer.execute(SESSION_SQL, ("a", at, at))
        writer.execute(TURN_SQL, ("r1", at))
        reader = db.open_index_readonly(self.state)
        self.addCleanup(reader.close)
        loaded = _catalog.load(reader, overrides={"min_denominator": {u: 1 for u in _catalog.UNITS}}, declarations=DECLARATIONS)
        key = ("turns.output_tokens/turns", "codex", None, None)
        racing = Interleaved(reader, "CREATE TEMP TABLE drift_turns",
                             lambda: writer.execute(TURN_SQL, ("r2", at)))
        with db.read_snapshot(racing):
            cells = _series.compute(racing, loaded, day, day)
        self.assertTrue(racing.fired)
        self.assertEqual(cells[key][day].denominator, 1.0)
        self.assertEqual(_series.compute(reader, loaded, day, day)[key][day].denominator, 2.0)

    def test_replay_selects_episodes_overlapping_the_interval(self):
        items = [{"first_day": "2026-09-01", "resolved_day": None},
                 {"first_day": "2026-09-01", "resolved_day": "2026-09-03"},
                 {"first_day": "2026-09-02", "resolved_day": "2026-09-12"},
                 {"first_day": "2026-09-15", "resolved_day": None}]
        self.assertEqual(evaluate.overlapping(items, datetime.date(2026, 9, 10)),
                         [items[0], items[2], items[3]])
        self.assertEqual(evaluate.overlapping(items, None), items)

    def test_catalog_rows(self):
        db.open_index(self.state).close()
        rows = evaluate.catalog_rows(self.state, declarations=DECLARATIONS)
        self.assertIn("sessions.questions/human_turns", {row["name"] for row in rows})
        self.assertIn("rule", rows[0])


if __name__ == "__main__":
    unittest.main()
