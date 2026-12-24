from support.harness_metadata import DECLARATIONS
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from obs.index import db
from obs.reports import runner
from obs.collect import pipeline
from obs.views import apply
from support import park_notes
from support.subprocess_env import subprocess_env
from support.tasks_stubs import tasks_stub
from obs.work.join import task_index_rows

INSERT_TOOL_CALL = (
    "INSERT INTO tool_calls (file_id, harness, session_id, response_id, call_id, "
    "at_ms, tool, input_bytes, result_bytes, is_error, interrupted, duration_ms, "
    "truncation, original_tokens, original_bytes) VALUES "
)

def turn(conn, file_id, sid, resp, seq, ctx, cached, write, out, think, text_bytes, prompt, model="m", at=1000):
    conn.execute("INSERT INTO turns VALUES (?, 'claude-code', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, '{}', NULL)",
                 (file_id, sid, resp, seq, at + seq, model, ctx, cached, write, ctx - cached, out, think, text_bytes, prompt))

class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conn = db.open_index(self.root / "obs")
        self.addCleanup(self.conn.close)
        self.assertFalse((self.root / "transcripts").exists())
        c = self.conn
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (1, 'claude-code', '/a', 1, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES (1, 'claude-code', 's', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 3, 1, 0, 0, 10.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        turn(c, 1, "s", "r1", 1, 1000, 0, 1000, 100, 0, 400, 40)     # 4 bytes/token on output
        turn(c, 1, "s", "r2", 2, 1500, 1000, 500, 50, 10, 160, 20)
        c.execute("INSERT INTO injections VALUES (1, 'claude-code', 's', 0, 0, 'r1', 900, 'skill_listing', NULL, 2000, NULL)")
        c.execute("INSERT INTO injections VALUES (1, 'claude-code', 's', 1, 0, 'r1', 900, 'instructions', '/h/CLAUDE.md', 400, NULL)")
        c.execute(INSERT_TOOL_CALL + "(1, 'claude-code', 's', 'r1', 'call1', 1001, 'Bash', 10, 800, 0, 0, NULL, 'none', NULL, NULL)")
        c.execute("INSERT INTO context_files VALUES ('claude-code', 'demo', 'project', '/h/CLAUDE.md', 400, 1, '')")
        c.execute("INSERT INTO context_files VALUES ('claude-code', 'demo', 'project', '/h/AGENTS.md', 300, 1, '')")
        c.execute("INSERT INTO context_files VALUES ('claude-code', '', 'global', '/h/.claude/CLAUDE.md', 10, 1, '')")

    def add_task(self, task_id):
        self.conn.execute(
            "INSERT INTO task_records (project, task_id, status, title, child_count, "
            "indexed_at_ms) VALUES ('demo', ?, 'doing', ?, 0, 1)", (task_id, task_id))

    def add_task_event(self, task_id, note_index, at_ms, kind, key=None,
                       state=None, detail=None):
        self.conn.execute(
            "INSERT INTO task_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, note_index, at_ms, kind, key, state, detail,
             "observed" if kind in ("start", "resume", "park", "close") else "claimed"))

    def task_windows(self):
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        return list(self.conn.execute(
            "SELECT task_id, session_key, open_ms, close_ms, open_note, close_note, basis "
            "FROM task_windows ORDER BY task_id, open_ms, open_note"))

    def test_task_windows_open_close_supersede_and_ignore_ambiguous(self):
        self.add_task("demo-normal")
        for event in ((0, 100, "start", "codex:s", None),
                      (1, 200, "park", "codex:s", None),
                      (2, 300, "resume", "codex:s", None),
                      (3, 400, "close", "codex:s", None)):
            self.add_task_event("demo-normal", *event)
        self.add_task("demo-resume")
        self.add_task_event("demo-resume", 0, 100, "resume", "codex:r")
        self.add_task_event("demo-resume", 1, 150, "resume", "codex:r")
        self.add_task_event("demo-resume", 2, 200, "resume", "codex:r")
        self.add_task("demo-unstamped")
        self.add_task_event("demo-unstamped", 0, 100, "start")
        self.add_task("demo-ambiguous")
        self.add_task_event("demo-ambiguous", 0, 100, "start", "codex:a")
        self.add_task_event("demo-ambiguous", 1, 150, "close", "codex:a",
                            detail="ambiguous")
        self.add_task_event("demo-ambiguous", 2, 200, "park", "codex:a")
        self.add_task_event("demo-ambiguous", 3, 210, "close", "codex:a",
                            detail="ambiguous")

        rows = self.task_windows()
        normal = [tuple(row[2:]) for row in rows if row[0] == "demo-normal"]
        self.assertEqual(normal, [(100, 200, 0, 1, "window"),
                                  (300, 400, 2, 3, "window")])
        resumed = [tuple(row[2:]) for row in rows if row[0] == "demo-resume"]
        self.assertEqual(resumed, [(100, 150, 0, 1, "window"),
                                   (150, 200, 1, 2, "window"),
                                   (200, None, 2, None, "window")])
        self.assertFalse(any(row[0] == "demo-unstamped" for row in rows))
        ambiguous = [tuple(row[2:]) for row in rows if row[0] == "demo-ambiguous"]
        self.assertEqual(ambiguous, [(100, 200, 0, 2, "window")])

    def test_task_windows_continuations_follow_notes_and_transition_bounds(self):
        self.add_task("demo-91b207")
        events = [
            (0, 100, "park", "claude-code:s", None),
            (1, 150, "gate", None, "designed"),
            (2, 160, "note", None, None),
            (3, 160, "park", "claude-code:s", None),
            (4, 200, "gate", None, "planned"),
            (5, 210, "park", "claude-code:s", None),
            (6, 300, "resume", "codex:new", None),
            (7, 400, "note", None, None),
        ]
        for event in events:
            self.add_task_event("demo-91b207", *event)
        self.add_task("demo-other")
        self.add_task_event("demo-other", 0, 500, "start", "claude-code:s")
        self.add_task("demo-bound")
        self.add_task_event("demo-bound", 0, 450, "park", "claude-code:s")
        self.add_task_event("demo-bound", 1, 550, "note")

        rows = self.task_windows()
        continuations = [tuple(row[2:]) for row in rows
                         if row[0] == "demo-91b207" and row[6] == "continuation"]
        self.assertEqual(continuations, [(100, 160, 0, 2, "continuation"),
                                         (160, 200, 3, 4, "continuation")])
        self.assertFalse(any(row[0] == "demo-bound" and row[6] == "continuation"
                             for row in rows))

    def test_task_windows_are_half_open_at_park_and_continuation_note(self):
        self.add_task("demo-boundary")
        self.add_task_event("demo-boundary", 0, 1000, "start", "claude-code:s")
        self.add_task_event("demo-boundary", 1, 1100, "park", "claude-code:s")
        self.add_task_event("demo-boundary", 2, 1200, "note")
        self.conn.execute(
            "INSERT INTO turns VALUES (1, 'claude-code', 's', 'at-park', 10, 1100, 'm', "
            "1, 0, 0, 1, 1, 0, NULL, 0, 1, 1, '{}', NULL)")
        self.conn.execute(
            "INSERT INTO turns VALUES (1, 'claude-code', 's', 'at-note', 11, 1200, 'm', "
            "1, 0, 0, 1, 1, 0, NULL, 0, 1, 1, '{}', NULL)")
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        matches = list(self.conn.execute(
            "SELECT t.response_id, w.basis FROM turns t JOIN task_windows w "
            "ON w.session_key = t.harness || ':' || t.session_id "
            "AND t.at_ms >= w.open_ms AND (w.close_ms IS NULL OR t.at_ms < w.close_ms) "
            "WHERE w.task_id = 'demo-boundary' AND t.response_id IN ('at-park', 'at-note')"))
        self.assertEqual(matches, [("at-park", "continuation")])

    def test_a_frozen_turn_owners_survives_apply_views(self):
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            apply.apply_views(self.conn, declarations=DECLARATIONS)
            self.assertIn(apply.FROZEN, self.conn.execute(
                "SELECT sql FROM temp.sqlite_master WHERE name = 'turn_owners'").fetchone()[0])

    def broken_at(self, stage):
        """owner_stages with the statement of `stage` replaced by one that fails."""
        statements, tables = apply.owner_stages()
        statements = list(statements)
        statements[stage] = f"CREATE TEMP TABLE {tables[stage]} AS SELECT * FROM no_such_table"
        return statements, tables

    def test_a_failed_freeze_leaves_nothing_behind(self):
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        _, tables = apply.owner_stages()
        # Every stage, not only the last: an early failure leaves the stage tables before it
        for stage, table in enumerate(tables):
            with self.subTest(table=table):
                with patch.object(apply, "owner_stages", return_value=self.broken_at(stage)), \
                        self.assertRaisesRegex(sqlite3.OperationalError, "no_such_table"):
                    apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
                self.assertEqual(self.conn.execute(
                    "SELECT name FROM temp.sqlite_master WHERE name = 'turn_owners' OR name LIKE 'owner%' "
                    "OR name = ?", (apply.FROZEN,)).fetchall(), [])
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        apply.thaw_turn_owners(self.conn)

    def test_a_failed_freeze_cleanup_keeps_the_freeze_error(self):
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        conn = self.conn

        class FailingDrop:
            """The connection, except that dropping the first stage table fails."""
            def create_function(self, *args):
                return conn.create_function(*args)

            def execute(self, sql, *args):
                if sql.startswith("DROP TABLE IF EXISTS temp.owner_windows"):
                    raise sqlite3.OperationalError("drop refused")
                return conn.execute(sql, *args)

        with patch.object(apply, "owner_stages", return_value=self.broken_at(3)), \
                self.assertRaisesRegex(sqlite3.OperationalError, "no_such_table") as caught:
            apply.freeze_turn_owners(FailingDrop(), declarations=DECLARATIONS)
        self.assertEqual(len(caught.exception.__notes__), 1)
        self.assertIn("owner_windows", caught.exception.__notes__[0])
        self.assertIn("drop refused", caught.exception.__notes__[0])
        # The cleanup carried on past the failed drop
        self.assertEqual([name for (name,) in self.conn.execute(
            "SELECT name FROM temp.sqlite_master WHERE name = 'turn_owners' OR name LIKE 'owner%' "
            "OR name = ?", (apply.FROZEN,))], ["owner_windows"])

        class FailingThaw:
            def execute(self, sql, *args):
                if sql == "DROP VIEW IF EXISTS temp.turn_owners":
                    raise sqlite3.OperationalError("view drop refused")
                raise sqlite3.OperationalError("table drop refused")

        with self.assertRaisesRegex(sqlite3.OperationalError, "view drop refused") as thaw_caught:
            apply.thaw_turn_owners(FailingThaw())
        self.assertEqual(len(thaw_caught.exception.__notes__), 1)
        self.assertIn("table drop refused", thaw_caught.exception.__notes__[0])

    def test_task_windows_continuations_end_at_run_notes(self):
        self.add_task("demo-run")
        self.add_task_event("demo-run", 0, 100, "park", "claude-code:s")
        self.add_task_event("demo-run", 1, 150, "run", state="passed", detail="{}")
        rows = [tuple(row[2:]) for row in self.task_windows() if row[0] == "demo-run"]
        self.assertEqual(rows, [(100, 150, 0, 1, "continuation")])

    def test_occurrences_preserve_continuation_bounds_even_with_another_session(self):
        self.add_task("demo-occurrence")
        self.add_task_event("demo-occurrence", 0, 100, "park", "codex:owner")
        self.add_task_event("demo-occurrence", 1, 150, "occurrence", "codex:reporter",
                            state="recurrence", detail="{}")
        self.assertEqual(self.task_windows(), [
            ("demo-occurrence", "codex:owner", 100, 150, 0, 1, "continuation")])

    def test_calibration_from_output(self):
        rows = runner.run_view(self.conn, "calibration", declarations=DECLARATIONS)
        by = {r["model"]: r for r in rows}
        self.assertAlmostEqual(by["m"]["bytes_per_token"], 4.0); self.assertEqual(by["m"]["sample_turns"], 2)

    def test_context_attributes_and_reports_unattributed(self):
        rows = runner.run_view(self.conn, "context", project="demo", declarations=DECLARATIONS)
        total = next(r for r in rows if r["piece"] == "*")
        self.assertEqual(total["turn_one_tokens"], 1000)
        self.assertEqual(total["attributed_tokens"], 500 + 100 + 10)   # skill 2000B, CLAUDE.md 400B, prompt 40B at 4 B/token
        self.assertEqual(total["unattributed_tokens"], 390); self.assertAlmostEqual(total["unattributed_share"], 0.39)
        pieces = {r["piece"]: r for r in rows}
        self.assertEqual(pieces["/h/CLAUDE.md"]["median_est_tokens"], 100)
        self.assertEqual(pieces["/h/AGENTS.md"]["flag"], "not_seen_loading")

    def test_growth_and_cache(self):
        g = runner.run_view(self.conn, "growth", project="demo", declarations=DECLARATIONS)
        s = next(r for r in g if r.get("session_id") == "s")
        self.assertEqual((s["turn_one_tokens"], s["peak_tokens"], s["final_tokens"]), (1000, 1500, 1500))
        self.assertEqual(s["top_contributor"], "tool_result:Bash")
        c = runner.run_view(self.conn, "cache", project="demo", declarations=DECLARATIONS)[0]
        self.assertAlmostEqual(c["cached_share"], 1000 / 2500); self.assertEqual(c["cache_write_after_first"], 500)
        self.assertEqual(c["bust_turns"], 0)

    def test_filters_and_render(self):
        self.assertEqual(runner.run_view(self.conn, "cache", project="other", declarations=DECLARATIONS), [])
        text = runner.render(runner.run_view(self.conn, "cache", declarations=DECLARATIONS), width=240)
        self.assertIn("cached_share", text.splitlines()[0])

    def test_since_filters_contributing_sessions_before_aggregation(self):
        c = self.conn
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (2, 'claude-code', '/old', 2, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES (2, 'claude-code', 'old', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 10, 20, "
                  "1, 1, 0, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        turn(c, 2, "old", "o1", 1, 9000, 0, 9000, 10, 0, 40, 4, at=10)
        everything = runner.run_view(c, "cache", project="demo", declarations=DECLARATIONS)[0]
        recent = runner.run_view(c, "cache", project="demo", since_ms=1000, now_ms=86_400_000 + 1000, declarations=DECLARATIONS)[0]
        self.assertAlmostEqual(everything["cached_share"], 1000 / 11500)
        self.assertAlmostEqual(recent["cached_share"], 1000 / 2500)

    def test_resumed_session_keeps_its_history_and_totals_count_once(self):
        c = self.conn   # file 1 holds session s (r1, r2); file 3 is its resume s2 (r1, r2, r3)
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (3, 'claude-code', '/b', 3, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES (3, 'claude-code', 's2', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 3000, "
                  "3, 4, 1, 0, 0, 12.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        turn(c, 3, "s2", "r1", 1, 1000, 0, 1000, 100, 0, 400, 40)
        turn(c, 3, "s2", "r2", 2, 1500, 1000, 500, 50, 10, 160, 20)
        turn(c, 3, "s2", "r3", 3, 1800, 1500, 300, 40, 0, 160, 20)
        c.execute("INSERT INTO injections VALUES (3, 'claude-code', 's2', 0, 0, 'r1', 900, 'skill_listing', NULL, 2000, NULL)")
        c.execute("INSERT INTO injections VALUES (3, 'claude-code', 's2', 1, 0, 'r1', 900, 'instructions', '/h/CLAUDE.md', 400, NULL)")
        db.supersede_sessions(c)
        self.assertEqual(c.execute("SELECT superseded_by FROM sessions WHERE session_id = 's'").fetchone()[0], "s2")
        g = {r["session_id"]: r for r in runner.run_view(c, "growth", project="demo", declarations=DECLARATIONS) if r.get("session_id")}
        self.assertEqual(set(g), {"s2"})
        self.assertEqual((g["s2"]["turn_one_tokens"], g["s2"]["final_tokens"], g["s2"]["turns"]), (1000, 1800, 3))
        total = next(r for r in runner.run_view(c, "context", project="demo", declarations=DECLARATIONS) if r["piece"] == "*")
        self.assertEqual((total["turn_one_tokens"], total["attributed_tokens"], total["sessions"]), (1000, 610, 1))
        cache = runner.run_view(c, "cache", project="demo", declarations=DECLARATIONS)[0]
        self.assertAlmostEqual(cache["cached_share"], 2500 / 4300)   # r1, r2 once each plus r3

    def test_moved_missing_session_copy_is_superseded_and_counted_once(self):
        c = self.conn
        c.execute("UPDATE files SET missing_since_ms = 500 WHERE file_id = 1")
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES "
                  "(3, 'claude-code', '/moved/a', 3, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(4, 'claude-code', '/old/z', 4, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(5, 'claude-code', '/moved/z', 5, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES "
                  "(3, 'claude-code', 's', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 3, 1, 0, 0, 10.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(4, 'claude-code', 's-zero', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1200, 1300, "
                  "0, 0, 0, 0, 0, 0.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(5, 'claude-code', 's-zero', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1200, 1300, "
                  "0, 0, 0, 0, 0, 0.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        turn(c, 3, "s", "r1", 1, 1000, 0, 1000, 100, 0, 400, 40)
        turn(c, 3, "s", "r2", 2, 1500, 1000, 500, 50, 10, 160, 20)
        c.execute("INSERT INTO injections VALUES (3, 'claude-code', 's', 0, 0, 'r1', 900, 'skill_listing', NULL, 2000, NULL)")
        c.execute("INSERT INTO injections VALUES (3, 'claude-code', 's', 1, 0, 'r1', 900, 'instructions', '/h/CLAUDE.md', 400, NULL)")
        c.execute(INSERT_TOOL_CALL + "(3, 'claude-code', 's', 'r1', 'call1', 1001, 'Bash', 10, 800, 0, 0, NULL, 'none', NULL, NULL)")
        self.assertEqual(db.supersede_sessions(c), 2)
        rows = c.execute("SELECT file_id, session_id, superseded_by FROM sessions ORDER BY file_id").fetchall()
        self.assertEqual(rows, [(1, "s", "s"), (3, "s", None), (4, "s-zero", "s-zero"), (5, "s-zero", None)])
        self.assertEqual(pipeline.overlaps(c), 0)
        total = next(r for r in runner.run_view(c, "context", project="demo", declarations=DECLARATIONS) if r["piece"] == "*")
        self.assertEqual((total["turn_one_tokens"], total["attributed_tokens"], total["sessions"]), (1000, 610, 1))
        growth = runner.run_view(c, "growth", project="demo", declarations=DECLARATIONS)
        self.assertEqual([r["session_id"] for r in growth if r["session_id"] is not None], ["s", "s-zero"])
        proj = next(r for r in growth if r["session_id"] is None and r["top_contributor"] == "tool_result:Bash")
        self.assertEqual((proj["turn_one_tokens"], proj["peak_tokens"], proj["final_tokens"],
                          proj["turns"], proj["human_turns"], proj["estimated_tokens"]),
                         (1000, 1500, 1500, 2, 2, 200.0))
        self.assertEqual([(r["file_id"], r["session_id"]) for r in runner.run_view(c, "sessions_summary", project="demo")],
                         [(3, "s"), (5, "s-zero")])

    def test_supersession_guards_truncated_copies_equal_live_pairs_and_resume_precedence(self):
        c = self.conn
        # 1 (missing, 2 turns) -> moved to 3 (present, 3 turns) -> resumed in 6 ('s2', present, 4 turns, higher file_id).
        c.execute("UPDATE files SET missing_since_ms = 500 WHERE file_id = 1")
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES "
                  "(3, 'claude-code', '/moved/a', 3, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(6, 'claude-code', '/moved/s2', 6, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(7, 'claude-code', '/old/trunc', 7, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(8, 'claude-code', '/moved/trunc', 8, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(9, 'claude-code', '/live/p1', 9, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(10, 'claude-code', '/live/p2', 10, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(11, 'claude-code', '/gone/m1', 11, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(12, 'claude-code', '/gone/m2', 12, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(13, 'claude-code', '/old/ht', 13, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(14, 'claude-code', '/moved/ht', 14, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(15, 'claude-code', '/old/te', 15, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(16, 'claude-code', '/moved/te', 16, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(17, 'claude-code', '/old/cont', 17, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(18, 'claude-code', '/moved/cont', 18, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(19, 'claude-code', '/moved/cont-fork', 19, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, ''), "
                  "(20, 'claude-code', '/old/turn-loss', 20, 1, 1, 1, 1, 500, 'none', '{}', 0, 0, 1, ''), "
                  "(21, 'claude-code', '/moved/turn-loss', 21, 1, 1, 1, 2, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES "
                  "(3, 'claude-code', 's', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2500, "
                  "3, 4, 1, 0, 0, 11.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(6, 'claude-code', 's2', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 3000, "
                  "4, 5, 1, 0, 0, 12.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(7, 'claude-code', 'trunc', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 2, 1, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(8, 'claude-code', 'trunc', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 2, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(8, 'claude-code', 'other-in-8', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "0, 0, 1, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(9, 'claude-code', 'both-live', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(10, 'claude-code', 'both-live', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(11, 'claude-code', 'both-gone', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(12, 'claude-code', 'both-gone', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(13, 'claude-code', 'ht-loss', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "3, 0, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(14, 'claude-code', 'ht-loss', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 0, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(15, 'claude-code', 'te-loss', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 0, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(16, 'claude-code', 'te-loss', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 0, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(17, 'claude-code', 'cont', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 2, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(18, 'claude-code', 'cont', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 3000, "
                  "4, 4, 0, 0, 0, 10.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(19, 'claude-code', 'cont-fork', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2500, "
                  "3, 3, 0, 0, 0, 8.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(20, 'claude-code', 'turn-loss', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 2, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL), "
                  "(21, 'claude-code', 'turn-loss', 'demo', 'main', '/moved', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "2, 2, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        for fid, sid in ((3, "s"), (6, "s2")):
            turn(c, fid, sid, "r1", 1, 1000, 0, 1000, 100, 0, 400, 40)
            turn(c, fid, sid, "r2", 2, 1500, 1000, 500, 50, 10, 160, 20)
            turn(c, fid, sid, "r3", 3, 1800, 1500, 300, 40, 0, 160, 20)
            c.execute(INSERT_TOOL_CALL + "(?, 'claude-code', ?, 'r1', 'call1', 1001, 'Bash', 10, 800, 0, 0, NULL, 'none', NULL, NULL)",
                      (fid, sid))
        turn(c, 6, "s2", "r4", 4, 2000, 1700, 300, 40, 0, 160, 20)
        # 'trunc' present copy has 'rt1', while 'ct1' in file 8 belongs to another session_id, not 'trunc'.
        for fid in (7, 8):
            turn(c, fid, "trunc", "rt1", 1, 500, 0, 500, 20, 0, 80, 10)
        c.execute(INSERT_TOOL_CALL +
                  "(7, 'claude-code', 'trunc', 'rt1', 'ct1', 1001, 'Bash', 10, 100, 0, 0, NULL, 'none', NULL, NULL), "
                  "(8, 'claude-code', 'other-in-8', 'rt1', 'ct1', 1001, 'Bash', 10, 100, 0, 0, NULL, 'none', NULL, NULL)")
        c.execute("INSERT INTO turn_ends VALUES (15, 'claude-code', 'te-loss', 'te1', 1500, 1, 0, 0)")
        # 'cont' in file 17 is a strict subset of both its own live continuation (18, 'cont') and side-branch fork (19, 'cont-fork').
        for fid, sid in ((17, "cont"), (18, "cont"), (19, "cont-fork")):
            turn(c, fid, sid, "rc1", 1, 500, 0, 500, 20, 0, 80, 10)
            turn(c, fid, sid, "rc2", 2, 600, 500, 100, 20, 0, 80, 10)
        turn(c, 18, "cont", "rc3", 3, 700, 600, 100, 20, 0, 80, 10)
        turn(c, 18, "cont", "rc4", 4, 800, 700, 100, 20, 0, 80, 10)
        turn(c, 19, "cont-fork", "rcf1", 3, 700, 600, 100, 20, 0, 80, 10)
        # 'turn-loss' missing copy has an unshared second turn ('rtl2' vs 'rtl3').
        turn(c, 20, "turn-loss", "rtl1", 1, 500, 0, 500, 20, 0, 80, 10)
        turn(c, 20, "turn-loss", "rtl2", 2, 600, 500, 100, 20, 0, 80, 10)
        turn(c, 21, "turn-loss", "rtl1", 1, 500, 0, 500, 20, 0, 80, 10)
        turn(c, 21, "turn-loss", "rtl3", 2, 600, 500, 100, 20, 0, 80, 10)
        for fid in (9, 10):
            turn(c, fid, "both-live", "rl1", 1, 500, 0, 500, 20, 0, 80, 10)
        for fid in (11, 12):
            turn(c, fid, "both-gone", "rm1", 1, 500, 0, 500, 20, 0, 80, 10)
        db.supersede_sessions(c)
        sup = {(fid, sid): by for fid, sid, by in c.execute(
            "SELECT file_id, session_id, superseded_by FROM sessions ORDER BY file_id, session_id").fetchall()}
        self.assertEqual(sup, {
            (1, "s"): "s2", (3, "s"): "s2", (6, "s2"): None,
            (7, "trunc"): None, (8, "other-in-8"): None, (8, "trunc"): None,
            (9, "both-live"): None, (10, "both-live"): None,
            (11, "both-gone"): None, (12, "both-gone"): None,
            (13, "ht-loss"): None, (14, "ht-loss"): None,
            (15, "te-loss"): None, (16, "te-loss"): None,
            (17, "cont"): "cont", (18, "cont"): None, (19, "cont-fork"): None,
            (20, "turn-loss"): None, (21, "turn-loss"): None,
        })

    def add_session(self, file_id, sid, project='demo', subagent=0, superseded=None):
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                          "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                          "malformed_lines, indexed_schema, extractors) VALUES (?, 'claude-code', ?, ?, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 1, '')",
                          (file_id, f'/file{file_id}', file_id))
        self.conn.execute("INSERT INTO sessions VALUES (?, 'claude-code', ?, ?, 'main', '/c', 'cli', 'm', NULL, ?, ?, 1, 1000, 3000, "
                          "1, 2, 0, 0, 0, 3600, 1, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)",
                          (file_id, sid, project, superseded, subagent))

    def add_cost_session(self, file_id, harness, sid, parent=None, subagent=0):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
            "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
            "malformed_lines, indexed_schema, extractors) VALUES (?, ?, ?, ?, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 3, '')",
            (file_id, harness, f"/cost-{file_id}", file_id))
        self.conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, 'demo', 'main', '/c', 'cli', 'm', ?, NULL, ?, 1, "
            "9000, 18000, 1, 1, 0, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)",
            (file_id, harness, sid, parent, subagent))

    def add_cost_turn(self, file_id, harness, sid, response_id, at_ms, output=10, effort=None):
        self.conn.execute(
            "INSERT INTO turns VALUES (?, ?, ?, ?, 1, ?, 'm', 100, 20, 5, 80, ?, 0, NULL, "
            "0, 10, 5, '{}', ?)", (file_id, harness, sid, response_id, at_ms, output, effort))

    def test_cost_global_ownership_stages_tree_and_cross_harness_ids(self):
        c = self.conn
        self.add_cost_session(10, "claude-code", "parent")
        self.add_cost_session(11, "claude-code", "sub", parent="parent", subagent=1)
        self.add_cost_session(12, "codex", "cx", parent="parent", subagent=1)
        self.add_cost_session(13, "claude-code", "orphan")
        for task_id in ("demo-parent", "demo-child", "demo-codex", "demo-missing"):
            self.add_task(task_id)
        c.execute("UPDATE task_records SET process = 'planned', child_count = 1 "
                  "WHERE task_id = 'demo-parent'")
        c.execute("UPDATE task_records SET parent = 'demo-parent' WHERE task_id = 'demo-child'")
        for event in ((0, 9000, "start", "claude-code:parent", None),
                      (1, 10000, "gate", None, "planned"),
                      (4, 11000, "close", "claude-code:parent", None),
                      (2, 16000, "gate", None, "verified"),
                      (3, 17000, "close", "claude-code:parent", None)):
            self.add_task_event("demo-parent", *event)
        c.execute("UPDATE task_events SET detail = 'ambiguous' "
                  "WHERE task_id = 'demo-parent' AND note_index = 4")
        for event in ((0, 12000, "start", "claude-code:parent", None),
                      (1, 12000, "gate", None, "implementing"),
                      (2, 13000, "start", "claude-code:sub", None),
                      (3, 14500, "park", "claude-code:sub", None),
                      (4, 15000, "gate", None, "verified"),
                      (5, 15200, "gate", None, "implementing"),
                      (6, 15500, "close", "claude-code:parent", None)):
            self.add_task_event("demo-child", *event)
        self.add_task_event("demo-codex", 0, 10000, "start", "codex:cx")
        self.add_task_event("demo-codex", 1, 12000, "close", "codex:cx")
        self.add_task_event("demo-codex", 2, 13000, "resume")
        self.add_task_event("demo-missing", 0, 10000, "start", "claude-code:missing")
        self.add_task_event("demo-missing", 1, 12000, "close", "claude-code:missing")
        for file_id, harness, sid, response, at_ms in (
            (10, "claude-code", "parent", "p-pre", 9500),
            (10, "claude-code", "parent", "p-gate", 10000),
            (10, "claude-code", "parent", "p-ambiguous-close", 11500),
            (10, "claude-code", "parent", "p-child", 12500),
            (10, "claude-code", "parent", "p-after", 15600),
            (11, "claude-code", "sub", "same", 11000),
            (11, "claude-code", "sub", "sub-own", 13500),
            (12, "codex", "cx", "same", 11000),
            (10, "claude-code", "parent", "outside", 17500),
            (13, "claude-code", "orphan", "orphan", 11500),
        ):
            self.add_cost_turn(file_id, harness, sid, response, at_ms)
        c.execute(INSERT_TOOL_CALL +
                  "(11, 'claude-code', 'sub', 'same', 'call-same', 11001, 'Read', 1, 1, 0, 0, 1, 'none', NULL, NULL)")
        c.execute(INSERT_TOOL_CALL +
                  "(12, 'codex', 'cx', 'same', 'call-same', 11001, 'exec', 1, 1, 0, 0, 1, 'none', NULL, NULL)")

        result = runner.run_view(c, "cost", task_id="demo-parent", now_ms=18000, declarations=DECLARATIONS)
        rows, scoped = result["rows"], result["diagnostics"]
        # Without a task the owner diagnostics cover every session (tests/reports/test_cost.py
        # has the ones of a task).
        diagnostics = runner.run_view(c, "cost", now_ms=18000, declarations=DECLARATIONS)["diagnostics"]
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            owned = c.execute(
                "SELECT harness, response_id, COUNT(*) FROM task_turns GROUP BY 1, 2"
            ).fetchall()
            owners = {(harness, response): (task, stage) for harness, response, task, stage
                      in c.execute("SELECT harness, response_id, task_id, stage FROM task_turns")}
        self.assertTrue(all(count == 1 for _, _, count in owned))
        self.assertEqual(owners[("claude-code", "p-pre")], ("demo-parent", "unstaged"))
        self.assertEqual(owners[("claude-code", "p-gate")], ("demo-parent", "planned"))
        self.assertEqual(owners[("claude-code", "p-ambiguous-close")],
                         ("demo-parent", "planned"))
        self.assertEqual(owners[("claude-code", "p-child")], ("demo-child", "implementing"))
        self.assertEqual(owners[("claude-code", "sub-own")], ("demo-child", "implementing"))
        self.assertEqual(owners[("codex", "same")], ("demo-codex", "unstaged"))
        self.assertEqual(owners[("claude-code", "same")], ("demo-parent", "planned"))
        by_key = {(row["scope"], row["stage"]): row for row in rows}
        self.assertEqual(by_key[("own", "implementing")]["turns"], 1)
        self.assertEqual(by_key[("tree", "*")]["turns"], 7)
        self.assertEqual(by_key[("tree", "*")]["tool_calls"], 1)
        c.execute("UPDATE task_records SET child_count = 0 WHERE task_id = 'demo-parent'")
        c.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'demo-child'")
        retained = runner.run_view(c, "cost", task_id="demo-parent", now_ms=18000, declarations=DECLARATIONS)["rows"]
        self.assertTrue(any(row["scope"] == "tree" for row in retained))
        child = runner.run_view(c, "cost", task_id="demo-child", now_ms=18000, declarations=DECLARATIONS)["rows"]
        implementing = next(row for row in child
                            if row["scope"] == "own" and row["stage"] == "implementing")
        self.assertEqual((implementing["visits"], implementing["back_edges"]), (2, 1))
        codex = runner.run_view(c, "cost", task_id="demo-codex", now_ms=18000, declarations=DECLARATIONS)
        self.assertEqual(next(row for row in codex["rows"] if row["stage"] == "*")["tool_calls"], 1)
        self.assertEqual(diagnostics["unstamped_transitions"], 1)
        self.assertEqual(diagnostics["ambiguous_closes"], 1)
        self.assertEqual([row["session_key"] for row in diagnostics["keys_without_sessions"]],
                         ["claude-code:missing"])
        self.assertIn("claude-code:parent",
                      {row["session_key"] for row in diagnostics["unattributed_turns"]})
        self.assertIn("claude-code:orphan",
                      {row["session_key"] for row in diagnostics["unjoined_sessions"]})
        for name in ("unstamped_transitions", "ambiguous_closes", "keys_without_sessions"):
            self.assertEqual(scoped[name], diagnostics[name])
        filtered = runner.run_view(c, "cost", harness="codex",
                                   since_ms=10500, now_ms=18000, declarations=DECLARATIONS)["diagnostics"]
        self.assertFalse(filtered["unjoined_sessions"])

        shared = diagnostics["concurrency"]["shared"]
        self.assertEqual(shared["turns"], 0)
        columns = ("turns", "context_tokens", "cached_tokens", "uncached_tokens",
                   "output_tokens")
        population = c.execute(
            "SELECT COUNT(*), SUM(context_tokens), SUM(cached_tokens), "
            "SUM(uncached_tokens), SUM(output_tokens) FROM turns_unique t JOIN sessions s "
            "ON s.file_id=t.file_id AND s.harness=t.harness AND s.session_id=t.session_id "
            "WHERE s.project='demo'").fetchone()
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            owned_totals = c.execute(
                "SELECT COUNT(*), SUM(context_tokens), SUM(cached_tokens), "
                "SUM(uncached_tokens), SUM(output_tokens) FROM task_turns").fetchone()
        unowned = diagnostics["unattributed_turns"] + diagnostics["unjoined_sessions"]
        for index_, column in enumerate(columns):
            self.assertEqual(population[index_], (owned_totals[index_] or 0)
                             + sum(row[column] for row in unowned))
        for name in ("unattributed_turns", "unjoined_sessions"):
            with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
                plan = "\n".join(row[3] for row in c.execute(
                    "EXPLAIN QUERY PLAN " + runner.COST_DIAGNOSTICS[name]))
            self.assertIn("MATERIALIZE owned", plan)
            self.assertIn("MATERIALIZE named", plan)

    def test_cost_implicit_implementing_is_open_and_same_time_close_ends_verified(self):
        c = self.conn
        self.add_cost_session(20, "codex", "parent")
        for task_id in ("demo-parent", "demo-child"):
            self.add_task(task_id)
        c.execute("UPDATE task_records SET process = 'planned', child_count = 1 "
                  "WHERE task_id = 'demo-parent'")
        c.execute("UPDATE task_records SET parent = 'demo-parent' "
                  "WHERE task_id = 'demo-child'")
        self.add_task_event("demo-parent", 0, 100, "start", "codex:parent")
        self.add_task_event("demo-parent", 1, 110, "gate", state="planned")
        self.add_task_event("demo-child", 0, 200, "start", "codex:child")
        self.add_cost_turn(20, "codex", "parent", "during-child", 300)

        runner.run_view(c, "cost", task_id="demo-parent", now_ms=400, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            self.assertEqual(c.execute(
                "SELECT stage FROM task_turns WHERE response_id = 'during-child'"
            ).fetchone()[0], "implementing")

        self.add_task_event("demo-parent", 2, 400, "gate", state="planned")
        self.add_task_event("demo-parent", 3, 500, "gate", state="verified")
        self.add_task_event("demo-parent", 4, 500, "close", "codex:parent")
        rows = runner.run_view(c, "cost", task_id="demo-parent", now_ms=3600500, declarations=DECLARATIONS)["rows"]
        by_stage = {row["stage"]: row for row in rows if row["scope"] == "own"}
        self.assertEqual((by_stage["planned"]["visits"],
                          by_stage["planned"]["back_edges"]), (2, 1))
        self.assertEqual(by_stage["verified"]["wall_hours"], 0)

    def test_task_turns_carry_the_owned_turns_effort(self):
        c = self.conn
        self.add_cost_session(30, "codex", "s")
        self.add_task("demo-effort")
        self.add_task_event("demo-effort", 0, 100, "start", "codex:s")
        self.add_cost_turn(30, "codex", "s", "high", 200, effort="high")
        self.add_cost_turn(30, "codex", "s", "unknown", 300)

        runner.run_view(c, "cost", task_id="demo-effort", now_ms=400, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            self.assertEqual(dict(c.execute("SELECT response_id, effort FROM task_turns")),
                             {"high": "high", "unknown": None})

    def test_cost_terminates_on_a_parent_cycle(self):
        c = self.conn
        self.add_cost_session(40, "claude-code", "sa")
        self.add_cost_session(41, "claude-code", "sb")
        for task_id, parent in (("demo-cycle-a", "demo-cycle-b"),
                                 ("demo-cycle-b", "demo-cycle-a")):
            self.add_task(task_id)
            c.execute("UPDATE task_records SET status = 'done', completed_ms = 2000, parent = ? "
                      "WHERE task_id = ?", (parent, task_id))
        self.add_task_event("demo-cycle-a", 0, 1000, "start", "claude-code:sa")
        self.add_task_event("demo-cycle-a", 1, 1500, "close", "claude-code:sa")
        self.add_task_event("demo-cycle-b", 0, 1600, "start", "claude-code:sb")
        self.add_task_event("demo-cycle-b", 1, 2000, "close", "claude-code:sb")
        self.add_cost_turn(40, "claude-code", "sa", "turn-a", 1200, output=10)
        self.add_cost_turn(41, "claude-code", "sb", "turn-b", 1800, output=20)

        ticks = 0

        def limit_steps():
            nonlocal ticks
            ticks += 1
            return 1 if ticks > 100 else 0

        c.set_progress_handler(limit_steps, 1000)
        self.addCleanup(c.set_progress_handler, None, 0)
        rows = runner.run_view(c, "cost", project="demo", now_ms=3000, declarations=DECLARATIONS)["rows"]
        by_key = {(row["task_id"], row["scope"], row["stage"]): row for row in rows}
        self.assertEqual((by_key[("demo-cycle-a", "own", "*")]["turns"],
                          by_key[("demo-cycle-a", "own", "*")]["output_tokens"]), (1, 10))
        self.assertEqual((by_key[("demo-cycle-b", "own", "*")]["turns"],
                          by_key[("demo-cycle-b", "own", "*")]["output_tokens"]), (1, 20))
        self.assertEqual((by_key[("demo-cycle-a", "tree", "*")]["turns"],
                          by_key[("demo-cycle-a", "tree", "*")]["output_tokens"]), (2, 30))
        self.assertEqual((by_key[("demo-cycle-b", "tree", "*")]["turns"],
                          by_key[("demo-cycle-b", "tree", "*")]["output_tokens"]), (2, 30))

    def test_cost_gives_the_tree_scope_to_parents_only_from_one_read_of_the_children(self):
        c = self.conn
        for task_id in ("demo-parent", "demo-child", "demo-grandchild", "demo-solo"):
            self.add_task(task_id)
            c.execute("UPDATE task_records SET status = 'done', completed_ms = 2000 "
                      "WHERE task_id = ?", (task_id,))
        c.execute("UPDATE task_records SET parent = 'demo-parent' WHERE task_id = 'demo-child'")
        c.execute("UPDATE task_records SET parent = 'demo-child' WHERE task_id = 'demo-grandchild'")
        # The childless task has a turn before its first gate: an unstaged row of its own
        # scope, which a tree scope given to every root would repeat.
        self.add_cost_session(50, "codex", "solo")
        self.add_task_event("demo-solo", 0, 100, "start", "codex:solo")
        self.add_cost_turn(50, "codex", "solo", "before-the-gate", 150)
        self.add_task_event("demo-solo", 1, 200, "gate", state="scoped")
        self.add_task_event("demo-solo", 2, 400, "close", "codex:solo")
        rows = runner.run_view(c, "cost", project="demo", now_ms=3000, declarations=DECLARATIONS)["rows"]
        self.assertEqual(sorted((row["task_id"], row["scope"], row["stage"]) for row in rows), [
            ("demo-child", "own", "*"), ("demo-child", "tree", "*"),
            ("demo-grandchild", "own", "*"),
            ("demo-parent", "own", "*"), ("demo-parent", "tree", "*"),
            ("demo-solo", "own", "*"), ("demo-solo", "own", "scoped"), ("demo-solo", "own", "unstaged")])
        self.assertEqual({(row["scope"], row["stage"]): row["turns"] for row in rows
                          if row["task_id"] == "demo-solo"},
                         {("own", "*"): 1, ("own", "scoped"): 0, ("own", "unstaged"): 1})
        # Whether a task has children is one read of task_records for the statement, never
        # a scan of it for each member or selected task (obs-81d100: two thirds of the
        # view's work). No correlated subquery in the cost view scans a table.
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            plan = {row[0]: row for row in c.execute("EXPLAIN QUERY PLAN SELECT * FROM cost")}

        def ancestors(row):
            seen, parent = [], row[1]
            while parent in plan:
                seen.append(plan[parent][3])
                parent = plan[parent][1]
            return seen

        self.assertEqual([row[3] for row in plan.values()
                          if row[3].startswith("SCAN")
                          and any(a.startswith("CORRELATED") for a in ancestors(row))], [])
        self.assertEqual(sum(row[3] == "SCAN task_records" and row[1] in plan
                             and plan[row[1]][3].startswith("LIST SUBQUERY")
                             for row in plan.values()), 3)

    def test_cost_lists_keys_without_sessions_from_one_read_of_the_sessions(self):
        c = self.conn
        self.add_task("demo-keys")
        self.add_task("other-keys")
        c.execute("UPDATE task_records SET project = 'other' WHERE task_id = 'other-keys'")
        self.add_cost_session(20, "claude-code", "held")
        self.add_cost_session(21, "claude-code", "held")      # the same session in a second file
        self.add_cost_session(22, "codex", "held")
        for event in ((0, 100, "start", "claude-code:held"), (1, 200, "note", "claude-code:gone"),
                      (2, 300, "note", "claude-code:gone"), (3, 400, "note", "codex:gone"),
                      (4, 500, "note", None), (5, 600, "note", "codex:held"),
                      # setUp's session `s` exists under claude-code only.
                      (6, 700, "note", "codex:s")):
            self.add_task_event("demo-keys", *event)
        self.add_task_event("other-keys", 0, 250, "note", "claude-code:elsewhere")

        def keys(**scope):
            report = runner.run_view(c, "cost", now_ms=3000, declarations=DECLARATIONS, **scope)
            return [(row["session_key"], row["events"])
                    for row in report["diagnostics"]["keys_without_sessions"]]

        self.assertEqual(keys(), [("claude-code:elsewhere", 1), ("claude-code:gone", 2),
                                  ("codex:gone", 1), ("codex:s", 1)])
        self.assertEqual(keys(project="demo"),
                         [("claude-code:gone", 2), ("codex:gone", 1), ("codex:s", 1)])
        self.assertEqual(keys(harness="codex"), [("codex:gone", 1), ("codex:s", 1)])
        self.assertEqual(keys(since_ms=300), [("claude-code:gone", 1), ("codex:gone", 1), ("codex:s", 1)])
        # The session keys are read once for the statement. No index serves
        # harness || ':' || session_id, so a lookup per event scanned every session: 10.7 of
        # the report's 12 billion VM steps on the 2026-12-11 copy, under every scope
        # (obs-ce8d92).
        plan = list(c.execute("EXPLAIN QUERY PLAN " + runner.COST_DIAGNOSTICS["keys_without_sessions"]))
        by_id = {row[0]: row[3] for row in plan}
        under = [(row[3], by_id.get(row[1], "")) for row in plan]
        self.assertEqual([node for node, parent in under
                          if node.startswith("SCAN") and parent.startswith("CORRELATED")], [])
        self.assertTrue(any(node.startswith("SCAN s") and parent.startswith("LIST SUBQUERY")
                            for node, parent in under), under)
        # With no session at all every key is listed, and an event without a key still is not:
        # NOT IN over an empty list is true even for a null key.
        c.execute("DELETE FROM sessions")
        self.assertEqual(keys(), [("claude-code:elsewhere", 1), ("claude-code:gone", 2),
                                  ("claude-code:held", 1), ("codex:gone", 1), ("codex:held", 1),
                                  ("codex:s", 1)])

    def test_cost_since_and_ordering_time_dropped_tasks_by_their_last_close_event(self):
        c = self.conn
        self.add_task("demo-done-early")
        c.execute("UPDATE task_records SET status = 'done', completed_ms = 2000 "
                  "WHERE task_id = 'demo-done-early'")
        for task_id in ("demo-drop-in", "demo-drop-out", "demo-drop-legacy"):
            self.add_task(task_id)
            c.execute("UPDATE task_records SET status = 'dropped', completed_ms = NULL "
                      "WHERE task_id = ?", (task_id,))
        self.add_task_event("demo-drop-in", 0, 1500, "close", state="dropped")
        self.add_task_event("demo-drop-in", 1, 2500, "close", state="dropped")
        self.add_task_event("demo-drop-out", 0, 1500, "close", state="dropped")

        since_rows = runner.run_view(c, "cost", project="demo", since_ms=2000, now_ms=3000, declarations=DECLARATIONS)["rows"]
        self.assertEqual([r["task_id"] for r in since_rows if r["stage"] == "*"],
                         ["demo-drop-in", "demo-done-early"])

        all_rows = runner.run_view(c, "cost", project="demo", now_ms=3000, declarations=DECLARATIONS)["rows"]
        self.assertEqual([r["task_id"] for r in all_rows if r["stage"] == "*"],
                         ["demo-drop-in", "demo-done-early", "demo-drop-out", "demo-drop-legacy"])

    def test_windows_exclude_subagents_and_superseded_sessions(self):
        self.add_session(2, 'sub', subagent=1)
        self.add_session(3, 'dead', superseded='s')
        for fid, sid in [(2, 'sub'), (3, 'dead')]:
            turn(self.conn, fid, sid, sid, 1, 9000, 0, 9000, 10, 0, 90, 4)
        self.assertEqual(runner.run_view(self.conn, 'calibration', declarations=DECLARATIONS)[0]['sample_turns'], 2)
        self.assertEqual(runner.run_view(self.conn, 'cache', declarations=DECLARATIONS)[0]['context_tokens'], 2500)
        self.assertEqual([r['session_id'] for r in runner.run_view(self.conn, 'sessions_summary')], ['s'])
        total = next(r for r in runner.run_view(self.conn, 'context', declarations=DECLARATIONS) if r['piece'] == '*')
        self.assertEqual(total['sessions'], 1)

    def test_overlapping_live_sessions_and_run_report(self):
        self.add_session(4, 's3')
        turn(self.conn, 4, 's3', 'r2', 1, 1500, 1000, 500, 50, 10, 160, 20)
        turn(self.conn, 4, 's3', 'r9', 2, 1700, 1500, 200, 20, 0, 80, 20)
        db.supersede_sessions(self.conn)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM live_sessions').fetchone()[0], 2)
        self.assertEqual(pipeline.overlaps(self.conn), 1)
        self.assertEqual(runner.run_view(self.conn, 'cache', declarations=DECLARATIONS)[0]['context_tokens'], 4200)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            actual = pipeline.run(self.root / 'obs', tasks_stub(self.root), [], None, False, 4000, declarations=DECLARATIONS)
        self.assertEqual([line.split(':')[:2] for line in errors.getvalue().splitlines()],
                         [['obs index', ' environment not_configured']])
        self.assertEqual(actual['overlapping_live_sessions'], 1)

    def test_calibration_filters_before_dedup_and_attributes_live_project(self):
        self.add_session(3, 'resume', project='other')
        turn(self.conn, 3, 'resume', 'r1', 1, 1000, 0, 1000, 100, 0, 400, 40)
        turn(self.conn, 3, 'resume', 'r2', 2, 1500, 1000, 500, 50, 10, 160, 20)
        turn(self.conn, 3, 'resume', 'r3', 3, 2000, 1500, 500, 10, 0, 40, 20)
        db.supersede_sessions(self.conn)
        self.assertEqual(runner.run_view(self.conn, 'cache', project='demo', declarations=DECLARATIONS), [])
        self.assertEqual(runner.run_view(self.conn, 'cache', project='other', declarations=DECLARATIONS)[0]['context_tokens'], 4500)
        self.assertEqual(runner.run_view(self.conn, 'calibration', project='other', declarations=DECLARATIONS)[0]['sample_turns'], 3)
        self.assertEqual(runner.run_view(self.conn, 'calibration', harness='codex', declarations=DECLARATIONS), [])

    def test_context_medians_missing_pieces_and_ratio_fallbacks(self):
        self.add_session(2, 'second')
        turn(self.conn, 2, 'second', 'new', 1, 3000, 0, 3000, 0, 0, 0, 0, model='unknown')
        rows = runner.run_view(self.conn, 'context', declarations=DECLARATIONS)
        total = next(r for r in rows if r['piece'] == '*')
        self.assertEqual(total['turn_one_tokens'], 2000)
        self.assertEqual(total['attributed_tokens'], 305)
        self.assertEqual(total['ratio_source'], 'all')
        self.assertEqual(next(r for r in rows if r['piece'] == 'skill_listing')['median_est_tokens'], 250)
        self.conn.execute('UPDATE turns SET output_text_bytes = 0')
        total = next(r for r in runner.run_view(self.conn, 'context', declarations=DECLARATIONS) if r['piece'] == '*')
        self.assertEqual(total['ratio_source'], 'default')
        self.assertEqual(total['attributed_tokens'], 305)

    def test_instruction_flags_consider_all_window_turns_and_global_sweep(self):
        self.conn.execute("INSERT INTO injections VALUES (1, 'claude-code', 's', 2, 0, 'r2', 1500, 'instructions', '/h/AGENTS.md', 300, NULL)")
        self.conn.execute("INSERT INTO injections VALUES (1, 'claude-code', 's', 3, 0, 'r1', 900, 'instructions', '/not-swept', 80, NULL)")
        self.conn.execute("INSERT INTO injections VALUES (1, 'claude-code', 's', 4, 0, 'r2', 1500, 'instructions', '/later-not-swept', 80, NULL)")
        rows = {r['piece']: r for r in runner.run_view(self.conn, 'context', declarations=DECLARATIONS)}
        self.assertEqual(rows['/not-swept']['flag'], 'not_in_sweep')
        self.assertEqual(rows['/later-not-swept']['flag'], 'not_in_sweep')
        self.assertEqual(rows['/h/.claude/CLAUDE.md']['flag'], 'not_seen_loading')
        self.assertNotIn('/h/AGENTS.md', rows)

    def test_growth_contributor_shares_and_zero_human_turns(self):
        self.conn.execute('UPDATE sessions SET human_turns = 0')
        rows = runner.run_view(self.conn, 'growth', declarations=DECLARATIONS)
        session = next(r for r in rows if r['session_id'])
        self.assertIsNone(session['tokens_per_human_turn'])
        aggregate = {r['top_contributor']: r for r in rows if r['session_id'] is None}
        self.assertAlmostEqual(aggregate['tool_result:Bash']['contributor_share'], 800 / 1360)
        self.assertEqual(aggregate['output']['estimated_tokens'], 140)

    def test_growth_ratio_falls_back_to_all_models_then_to_the_default(self):
        self.add_session(2, 'second')
        turn(self.conn, 2, 'second', 'new', 1, 3000, 0, 3000, 0, 0, 0, 0, model='unknown')

        def sources():
            return {r['session_id']: r['ratio_source']
                    for r in runner.run_view(self.conn, 'growth', declarations=DECLARATIONS) if r['session_id']}
        found = sources()
        self.assertEqual(found['second'], 'all')
        self.assertEqual({source for session, source in found.items() if session != 'second'}, {'model'})
        self.conn.execute('UPDATE turns SET output_text_bytes = 0')
        self.assertEqual(set(sources().values()), {'default'})

    def test_summary_waits_are_milliseconds_and_quiet_hours_are_masked(self):
        self.conn.execute("UPDATE sessions SET start_ms=0, end_ms=86400000, active_seconds=7200, waits=?",
                          (json.dumps([[0, 1200000], [3600000, 4200000]]),))
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.root / 'cfg')}):
            row = runner.run_view(self.conn, 'sessions_summary')[0]
            self.assertEqual((row['stalls'], row['wait_median_s'], row['active_hours']), (1, 900, 2))
            self.assertEqual((row['calendar_days'], row['span_hours'], row['span_awake_hours']), (2, 24, 24))
            cfg = self.root / 'cfg' / 'ops'
            cfg.mkdir(parents=True)
            (cfg / 'obs.toml').write_text('tz = "UTC"\nquiet = ["00:00-00:15"]\n')
            row = runner.run_view(self.conn, 'sessions_summary')[0]
            self.assertEqual((row['stalls'], row['wait_median_s']), (0, 450))
            self.assertEqual(row['span_awake_hours'], 23.75)

    def test_temp_views_and_cli_database_only(self):
        runner.run_view(self.conn, 'cache', declarations=DECLARATIONS)
        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='view'")}
        self.assertNotIn('cache', names)
        command = [sys.executable, 'bin/obs', '--state-dir', str(self.root / 'obs'), 'report', 'cache', '--json']
        proc = subprocess.run(command, capture_output=True, text=True, check=True,
                              env=subprocess_env(self.root))
        self.assertEqual(json.loads(proc.stdout)[0]['context_tokens'], 2500)
        self.assertFalse((self.root / 'transcripts').exists())
        with self.assertRaises(ValueError):
            runner.run_view(self.conn, 'turns')
        self.assertEqual(runner.render([]), '')
        self.assertEqual(runner.render([{'a': 1.2, 'b': None}]).splitlines()[-1].split(), ['1.20', '-'])

    def test_run_view_refuses_profile(self):
        # The profile view stays public (the parser's choices read PUBLIC_VIEWS), but only
        # commands.report.profile assembles it.
        self.assertIn('profile', runner.PUBLIC_VIEWS)
        with self.assertRaisesRegex(ValueError, r'^profile is assembled by commands\.report\.profile$'):
            runner.run_view(self.conn, 'profile', task_id='demo-000001')

    def test_skills_view_joins_project_and_turn_model_with_labelled_fallbacks(self):
        c = self.conn
        # Claude: two native rows in the same session, one per turn; r2's turn model differs.
        c.execute("UPDATE turns SET model = 'm2' WHERE response_id = 'r2'")
        c.execute("INSERT INTO skill_calls VALUES (1, 'claude-code', 's', 'r1', 'k1', 1001, 'tasks', 'native', 'Skill')")
        c.execute("INSERT INTO skill_calls VALUES (1, 'claude-code', 's', 'r2', 'k2', 1002, 'tasks', 'native', 'Skill')")
        # Codex session: one row linked to a turn without a model, one with no turn at all,
        # and a session with no model_first either.
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (5, 'codex', '/x', 5, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 2, '')")
        c.execute("INSERT INTO sessions VALUES (5, 'codex', 'cx', 'demo', 'main', '/c', 'codex-tui', 'g1', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 2, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        c.execute("INSERT INTO turns VALUES (5, 'codex', 'cx', 'tc:cx:1', 1, 1001, NULL, 10, 0, 0, 10, 2, 0, NULL, 0, 8, 3, '{}', NULL)")
        c.execute("INSERT INTO skill_calls VALUES (5, 'codex', 'cx', 'tc:cx:1', 'ka', 1001, 'brainstorming', 'inferred', 'exec')")
        c.execute("INSERT INTO skill_calls VALUES (5, 'codex', 'cx', NULL, 'kb', 1002, 'brainstorming', 'inferred', 'exec')")
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (6, 'codex', '/y', 6, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 2, '')")
        c.execute("INSERT INTO sessions VALUES (6, 'codex', 'cy', 'demo', 'main', '/c', 'codex-tui', NULL, NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 1, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        c.execute("INSERT INTO skill_calls VALUES (6, 'codex', 'cy', NULL, 'kc', 1003, 'brainstorming', 'inferred', 'exec_command')")

        rows = runner.run_view(c, "skills")
        key = lambda r: (r["harness"], r["skill"], r["model"] or "", r["model_source"])
        self.assertEqual(sorted((key(r), r["invocations"], r["sessions"]) for r in rows), [
            (("claude-code", "tasks", "m", "turn"), 1, 1),
            (("claude-code", "tasks", "m2", "turn"), 1, 1),
            (("codex", "brainstorming", "", "none"), 1, 1),
            (("codex", "brainstorming", "g1", "session_first"), 2, 1),
        ])
        codex = next(r for r in rows if r["model_source"] == "session_first")
        self.assertEqual((codex["kind"], codex["project"], codex["first_ms"], codex["last_ms"]),
                         ("inferred", "demo", 1001, 1002))
        self.assertEqual(rows[0]["invocations"], max(r["invocations"] for r in rows))
        self.assertEqual(runner.run_view(c, "skills", harness="claude-code", project="other"), [])
        self.assertEqual(len(runner.run_view(c, "skills", harness="codex")), 2)
        self.assertIn("model_source", runner.render(rows, width=240).splitlines()[0])

    def test_outputs_view_counts_truncation_per_harness_project_and_tool(self):
        c = self.conn
        insert = ("INSERT INTO tool_calls (file_id, harness, session_id, response_id, call_id, "
                  "at_ms, tool, input_bytes, result_bytes, is_error, interrupted, truncation, "
                  "original_tokens, original_bytes) VALUES (?, ?, ?, NULL, ?, 1001, ?, 1, ?, 0, 0, ?, ?, ?)")
        c.execute(insert, (1, "claude-code", "s", "p1", "Bash", 2000, "persisted", None, 30749))
        c.execute(insert, (1, "claude-code", "s", "p2", "Bash", 2000, "persisted", None, None))
        c.execute(insert, (1, "claude-code", "s", "p3", "Bash", 50, None, None, None))
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (5, 'codex', '/x', 5, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 16, '')")
        c.execute("INSERT INTO sessions VALUES (5, 'codex', 'cx', 'other', 'main', '/c', 'codex-tui', 'g1', NULL, NULL, 0, 1, 1000, 2000, "
                  "1, 1, 3, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        c.execute(insert, (5, "codex", "cx", "x1", "exec", 9000, "dropped", 15808, None))
        c.execute(insert, (5, "codex", "cx", "x2", "exec", 9000, "dropped", 40000, None))
        c.execute(insert, (5, "codex", "cx", "x3", "exec", 100, "none", None, None))
        c.execute("INSERT INTO skill_calls VALUES (5, 'codex', 'cx', NULL, 'x2', 1001, 'tasks', 'inferred', 'exec')")

        rows = {(r["harness"], r["project"], r["tool"]): r for r in runner.run_view(c, "outputs")}
        codex = rows[("codex", "other", "exec")]
        self.assertEqual((codex["calls"], codex["unknown"], codex["dropped"], codex["persisted"],
                          codex["cut_skill_reads"], codex["original_tokens"],
                          codex["max_original_tokens"], codex["original_bytes"], codex["result_bytes"]),
                         (3, 0, 2, 0, 1, 55808, 40000, None, 18100))
        claude = rows[("claude-code", "demo", "Bash")]
        # call1 from setUp is 'none'; p3 saw no output; one persisted call lacks its size.
        self.assertEqual((claude["calls"], claude["unknown"], claude["dropped"], claude["persisted"],
                          claude["original_tokens"], claude["original_bytes"],
                          claude["persisted_without_size"]),
                         (4, 1, 0, 2, None, 30749, 1))
        # Most cut calls first; ties by harness, project and tool.
        self.assertEqual(list(rows), [("claude-code", "demo", "Bash"), ("codex", "other", "exec")])
        self.assertEqual([r["harness"] for r in runner.run_view(c, "outputs", project="demo")],
                         ["claude-code"])

    def test_outputs_view_counts_the_copy_that_saw_the_output(self):
        c = self.conn
        self.add_session(7, 'twin')
        insert = ("INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, "
                  "input_bytes, is_error, interrupted, truncation) VALUES (?, 'claude-code', ?, 'cc', 1001, 'Read', 1, 0, 0, ?)")
        c.execute(insert, (1, 's', None))
        c.execute(insert, (7, 'twin', 'persisted'))
        read = next(r for r in runner.run_view(c, "outputs") if r["tool"] == "Read")
        self.assertEqual((read["calls"], read["unknown"], read["persisted"]), (1, 0, 1))

    def test_skills_view_dedupes_the_same_call_across_two_live_files(self):
        c = self.conn
        self.add_session(7, 'twin')
        c.execute("INSERT INTO skill_calls VALUES (1, 'claude-code', 's', 'r1', 'kk', 1001, 'tasks', 'native', 'Skill')")
        c.execute("INSERT INTO skill_calls VALUES (7, 'claude-code', 'twin', 'r1', 'kk', 1001, 'tasks', 'native', 'Skill')")
        rows = runner.run_view(c, "skills")
        self.assertEqual([(r["invocations"], r["sessions"]) for r in rows], [(1, 1)])

    def test_skills_view_since_selects_sessions_before_aggregation(self):
        c = self.conn
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (2, 'claude-code', '/old', 2, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 1, '')")
        c.execute("INSERT INTO sessions VALUES (2, 'claude-code', 'old', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 10, 20, "
                  "1, 1, 0, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        c.execute("INSERT INTO skill_calls VALUES (2, 'claude-code', 'old', NULL, 'ko', 15, 'tasks', 'native', 'Skill')")
        c.execute("INSERT INTO skill_calls VALUES (1, 'claude-code', 's', 'r1', 'k1', 1001, 'tasks', 'native', 'Skill')")
        self.assertEqual(sum(r["invocations"] for r in runner.run_view(c, "skills")), 2)
        self.assertEqual(sum(r["invocations"] for r in runner.run_view(c, "skills", since_ms=1000, now_ms=86_400_000 + 1000)), 1)

    def test_index_run_report_carries_skill_coverage(self):
        c = self.conn
        c.execute("INSERT INTO skill_calls VALUES (1, 'claude-code', 's', 'r1', 'k1', 1001, 'tasks', 'native', 'Skill')")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            out = pipeline.run(self.root / "obs", tasks_stub(self.root), ["claude-code", "codex"],
                             None, False, 5, declarations=DECLARATIONS)
        self.assertEqual([line.split(":")[:2] for line in errors.getvalue().splitlines()],
                         [["obs index", " environment not_configured"]])
        self.assertEqual(out["skills"], {"coverage": {"claude-code": "native", "codex": "inferred"}})
        self.assertEqual(out["files"]["claude-code"]["skill_calls_total"], 1)
        self.assertEqual(out["files"]["codex"]["skill_calls_total"], 0)
        self.assertEqual(out["files"]["claude-code"]["history_without_skills"], 1)
        self.assertEqual(out["files"]["codex"]["history_without_skills"], 0)

    def test_since_ms_bounds_the_context_view(self):
        # The fixture's one session ends at 2000ms: since_ms up to and including that bound
        # still counts it on the "*" aggregate row; past it, the view (piece rows included) is empty.
        def total(since_ms):
            return next(r for r in runner.run_view(self.conn, "context", project="demo",
                                                    since_ms=since_ms, now_ms=3000, declarations=DECLARATIONS) if r["piece"] == "*")
        self.assertEqual(total(None)["sessions"], 1)
        self.assertEqual(total(1000)["sessions"], 1)
        self.assertEqual(runner.run_view(self.conn, "context", project="demo", since_ms=2001, now_ms=3000, declarations=DECLARATIONS), [])

    def test_when_to_since_ms(self):
        import datetime
        from obs.commands import dates
        self.assertEqual(dates.since_ms(datetime.date(1970, 1, 2)), 86_400_000)
        today = datetime.date.today()
        self.assertEqual(dates.since_ms(dates.when("7d")), dates.since_ms(today - datetime.timedelta(days=7)))
        self.assertEqual(dates.when("2026-09-13"), datetime.date(2026, 9, 13))
        self.assertEqual(dates.when("2w"), today - datetime.timedelta(days=14))
        with self.assertRaises(ValueError):
            dates.when("7")

    def add_run(self, file_id, session, run_id, start, end, start_hi=None, end_lo=None,
                role="run", mode="foreground"):
        self.conn.execute(
            "INSERT INTO tool_runs VALUES (?, 'claude-code', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (file_id, session, run_id, run_id, start, start if start_hi is None else start_hi,
             end if end_lo is None else end_lo, end, mode, None if end is None else "result",
             role, None if end is None else "completed"))

    def quiet_fixture(self):
        c = self.conn
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (2, 'claude-code', '/b', 2, 1, 1, 1, 1, NULL, 'none', "
                  "'{\"run_diagnostics\": {\"unmatched_poll\": 2}}', 0, 0, 5, '')")
        c.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                  "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                  "malformed_lines, indexed_schema, extractors) VALUES (3, 'claude-code', '/copy', 3, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 5, '')")
        c.execute("INSERT INTO sessions VALUES (2, 'claude-code', 'agent-1', 'demo', 'main', '/c', 'cli', 'm', 's', NULL, 1, 0, 1000, 2000, "
                  "0, 1, 1, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        c.execute("INSERT INTO sessions VALUES (3, 'claude-code', 's', 'demo', 'main', '/c', 'cli', 'm', NULL, NULL, 0, 1, 1000, 2000, "
                  "0, 1, 1, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        quiet = lambda minutes: json.dumps({"reason": "quiet", "waiting_on": "user",
                                            "needs": "idle", "minutes": minutes})
        self.add_task("demo-q")
        self.conn.execute("UPDATE task_records SET checkout = '/c' WHERE task_id = 'demo-q'")
        self.add_task_event("demo-q", 0, 1_000_000, "park", "claude-code:s", detail=quiet(40))
        self.add_task_event("demo-q", 1, 2_000_000, "resume", "claude-code:s")
        self.add_task_event("demo-q", 2, 9_000_000, "run", state="hung", detail=json.dumps(
            {"actual_min": 69, "est_min": 40, "est_needs": "idle",
             "phases": [["smoke", 64]], "cause": "trace export"}))
        self.add_task_event("demo-q", 3, 9_500_000, "park", "claude-code:s", detail=quiet(45))
        self.add_run(1, "s", "r1", 2_100_000, 2_400_000)
        self.add_run(2, "agent-1", "r2", 3_000_000, 7_140_000, mode="background")
        self.add_run(1, "s", "r3", 3_600_000, 3_700_000)
        self.add_run(3, "s", "r3", 3_600_000, 3_700_000)  # the same run in a resumed copy
        self.add_run(1, "s", "r4", 3_000_000, 9_000_000, role="wait")
        self.add_run(1, "s", "r5", 8_000_000, 8_400_000, start_hi=8_010_000, end_lo=8_100_000,
                     mode="exec_session")
        self.add_run(1, "s", "r6", 8_200_000, 8_230_000)
        self.add_run(1, "s", "r7", 8_500_000, None)
        self.add_run(1, "s", "r8", 1_500_000, 1_800_000)
        self.add_task("demo-goal")
        self.add_task_event("demo-goal", 0, 2_500_000, "start", "claude-code:s")
        self.add_task_event("demo-goal", 1, 2_600_000, "note", state="unrecognized_run")
        self.add_task("demo-repark")
        self.add_task_event("demo-repark", 0, 500_000, "park", "claude-code:x", detail=quiet(20))
        self.add_task_event("demo-repark", 1, 560_000, "park", "claude-code:x", detail=quiet(60))
        self.add_task_event("demo-repark", 2, 600_000, "resume")
        self.add_task_event("demo-repark", 3, 900_000, "run", state="passed", detail=json.dumps(
            {"actual_min": 2.4, "est_min": 60, "est_needs": "idle", "phases": [["clips", 2.4]],
             "cause": None}))

    NOW = 1_792_800_000_000  # 2026-10-24T00:00:00Z
    DAY = 86_400_000

    def add_recurrence(self, task_id, status, overdue_days, project="demo", every="14d"):
        due = None if overdue_days is None else self.NOW - int(overdue_days * self.DAY)
        self.conn.execute(
            "INSERT INTO task_records (project, task_id, status, title, child_count, "
            "indexed_at_ms, every, last_done_ms, due_ms) VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?)",
            (project, task_id, status, f"Sweep {task_id}", every,
             None if due is None else due - 14 * self.DAY, due))

    def test_recurrences_lists_occurrences_a_day_or_more_overdue(self):
        self.add_recurrence("demo-late", "done", 3)
        self.add_recurrence("demo-later", "done", 10.5)
        self.add_recurrence("demo-boundary", "done", 1)
        self.add_recurrence("demo-fresh", "done", 0.5)
        self.add_recurrence("demo-early", "done", -3)
        self.add_recurrence("demo-never", "todo", None)
        self.add_recurrence("demo-unanchored", "done", None)   # given --every once already done
        self.add_recurrence("demo-gone", "done", 5)
        self.add_recurrence("demo-ahead", "done", -2)    # due in the future: listed on neither rule
        self.conn.execute("UPDATE task_records SET last_done_ms = NULL WHERE task_id = 'demo-ahead'")
        self.conn.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'demo-gone'")
        self.add_task("demo-plain")
        self.add_recurrence("other-1", "done", 4, project="other", every="1w")
        rows = runner.run_view(self.conn, "recurrences", now_ms=self.NOW)["rows"]
        self.assertEqual([(row["task_id"], row["status"], row["days_overdue"]) for row in rows], [
            ("demo-unanchored", "done", None), ("demo-later", "done", 10.5), ("other-1", "done", 4.0),
            ("demo-late", "done", 3.0), ("demo-boundary", "done", 1.0)])
        self.assertEqual((rows[0]["last_done"], rows[0]["due"]), (None, None))
        unanchored, later = runner.render(rows[:2], width=240).splitlines()[1:]
        self.assertEqual(unanchored.rindex("-"), later.rindex("10.5") + 3)   # right-aligned
        rows = rows[1:]
        self.assertEqual({key: rows[0][key] for key in ("project", "title", "every", "last_done", "due")},
                         {"project": "demo", "title": "Sweep demo-later", "every": "14d",
                          "last_done": "2026-09-29T12:00Z", "due": "2026-10-13T12:00Z"})
        only = runner.run_view(self.conn, "recurrences", project="other", now_ms=self.NOW)
        self.assertEqual([row["task_id"] for row in only["rows"]], ["other-1"])
        text = runner.render(only)
        self.assertIn("days_overdue", text)
        self.assertIn("other-1", text)

    def test_day_counts_render_at_the_precision_their_view_rounds_to(self):
        self.add_recurrence("demo-late", "done", 8.3)
        self.add_recurrence("demo-whole", "done", 4)
        lines = runner.render(runner.run_view(self.conn, "recurrences", now_ms=self.NOW), width=240).splitlines()
        self.assertEqual([line.split()[-1] for line in lines[1:3]], ["8.3", "4.0"])
        self.assertEqual(runner.render([{"days_unresolved": 14.0, "share": 0.5}]).splitlines()[-1].split(),
                         ["14.0", "0.50"])

    def test_task_record_reports_count_records_indexed_before_their_evidence(self):
        # A held or failed re-read keeps a record at the evidence version it was last read
        # under; one older than the report's evidence cannot appear in it.
        for task_id, project, version, missing in (("demo-v3", "demo", 3, None), ("demo-v4", "demo", 4, None),
                                                   ("demo-v13", "demo", 13, None), ("demo-v14", "demo", 14, None),
                                                   ("demo-gone", "demo", 0, 1),
                                                   ("other-v0", "other", 0, None)):
            self.conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                              "indexed_at_ms, evidence_version, missing_since_ms) VALUES (?, ?, 'todo', 't', 0, 1, ?, ?)",
                              (project, task_id, version, missing))
        for name, everywhere, demo in (("recurrences", 2, 1), ("doc_findings", 4, 3)):
            with self.subTest(name=name):
                result = runner.run_view(self.conn, name, now_ms=self.NOW, declarations=DECLARATIONS)
                self.assertEqual(result["diagnostics"], {"stale_records": everywhere})
                self.assertEqual(runner.run_view(self.conn, name, project="demo", now_ms=self.NOW, declarations=DECLARATIONS)["diagnostics"],
                                 {"stale_records": demo})
                self.assertIn('diagnostics {"stale_records":%d}' % everywhere, runner.render(result))

    def test_recurrences_refuses_filters_it_cannot_apply(self):
        for option in ({"harness": "codex"}, {"since_ms": 1}, {"task_id": "demo-x"}):
            with self.assertRaises(ValueError, msg=option):
                runner.run_view(self.conn, "recurrences", now_ms=self.NOW, **option)

    def add_record(self, task_id, status, project="demo", title=None):
        self.conn.execute(
            "INSERT INTO task_records (project, task_id, status, title, child_count, indexed_at_ms) "
            "VALUES (?, ?, ?, ?, 0, 1)", (project, task_id, status, title or f"Fix {task_id}"))

    def add_doc_note(self, review, note_index, days_ago, form, findings, **extra):
        detail = {"findings": [{"text": text, "owner": owner} for text, owner in findings], **extra}
        self.add_task_event(review, note_index, self.NOW - int(days_ago * self.DAY), "doc_review",
                            state=form, detail=json.dumps(detail))

    def test_doc_findings_lists_owners_open_fourteen_days_or_more(self):
        self.add_record("demo-aaaaaa", "todo", title="Documentation review")
        self.add_doc_note("demo-aaaaaa", 0, 30, "review", [("README.md: old gate", "demo-000001"),
                                                          ("AGENTS.md: restated rules", "demo-000002")])
        self.add_doc_note("demo-aaaaaa", 1, 20, "resolution", [("README.md: gates", "demo-000001"),
                                                              ("README.md: setup", "demo-000001"),
                                                              ("docs/a.md: path", "demo-000003"),
                                                              ("docs/b.md: path", "demo-000004"),
                                                              ("docs/c.md: path", "demo-000005")])
        self.add_doc_note("demo-aaaaaa", 2, 3, "resolution", [("docs/d.md: path", "demo-000006")])
        self.add_task_event("demo-aaaaaa", 3, self.NOW - 5 * self.DAY, "doc_review", state="confirmation",
                            detail=json.dumps({"review": "demo-aaaaaa", "commit": "abc1234"}))
        self.add_record("demo-000001", "todo")
        self.add_record("demo-000002", "done")       # resolved
        self.add_record("demo-000003", "dropped")    # resolved
        self.add_record("demo-000004", "shelved")    # open, hidden
        self.add_record("demo-000006", "todo")       # under fourteen days
        # demo-000005 is not in the index: its resolution cannot be seen, so it stays listed.
        self.add_task_event("demo-aaaaaa", 4, self.NOW - 4 * self.DAY, "gate", state="implementing",
                            detail=".worktrees/x")   # a plain-text detail beside the doc_review events
        self.add_record("demo-dddddd", "todo", title="Documentation review")
        self.add_doc_note("demo-dddddd", 0, 16, "resolution", [("README.md: z", "else-000001"),
                                                              ("README.md: w", "demo-000007")])
        self.add_record("else-000001", "todo", project="else")   # an owner in another project
        self.add_record("demo-000007", "done")
        self.conn.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'demo-000007'")
        self.add_record("other-bbbbbb", "todo", project="other")
        self.add_doc_note("other-bbbbbb", 0, 14, "resolution", [("README.md: x", "other-000001")])
        self.add_record("other-000001", "doing", project="other")
        self.add_record("gone-cccccc", "todo", project="gone")
        self.add_doc_note("gone-cccccc", 0, 40, "resolution", [("README.md: y", "gone-000001")])
        self.conn.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'gone-cccccc'")
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["owner"], r["state"], r["owner_status"], r["days_unresolved"],
                           r["findings"]) for r in rows], [
            ("demo-aaaaaa", "demo-000001", "open", "todo", 30.0, 2),
            ("demo-aaaaaa", "demo-000004", "open", "shelved", 20.0, 1),
            ("demo-aaaaaa", "demo-000005", "not indexed", None, 20.0, 1),
            ("demo-dddddd", "demo-000007", "not indexed", None, 16.0, 1),   # gone from the store
            ("demo-dddddd", "else-000001", "open", "todo", 16.0, 1),
            ("other-bbbbbb", "other-000001", "open", "doing", 14.0, 1)])
        self.assertEqual({key: rows[0][key] for key in ("project", "owner_title", "first_recorded", "finding")},
                         {"project": "demo", "owner_title": "Fix demo-000001",
                          "first_recorded": "2026-09-24T00:00Z", "finding": "README.md: gates; README.md: setup"})
        only = runner.run_view(self.conn, "doc_findings", project="other", now_ms=self.NOW)
        self.assertEqual([row["owner"] for row in only["rows"]], ["other-000001"])
        self.assertIn("days_unresolved", runner.render(only))

    def test_doc_findings_lists_a_review_whose_findings_were_never_filed(self):
        review = {"rubric": "v2", "commit": "abc1234"}
        for task_id in ("demo-aaaaaa", "demo-bbbbbb", "demo-cccccc", "demo-dddddd", "demo-eeeeee", "demo-ffffff",
                        "demo-abcdef"):
            self.add_record(task_id, "todo", title="Documentation review")
        self.add_doc_note("demo-aaaaaa", 0, 40, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-aaaaaa", 1, 20, "review", [], **review, unresolved=3)    # latest, unfiled since 40
        self.add_doc_note("demo-bbbbbb", 0, 20, "review", [], **review, unresolved=1)
        self.add_doc_note("demo-bbbbbb", 1, 20, "resolution", [("README.md: x", "demo-000001")])
        self.add_record("demo-000001", "done")
        self.add_doc_note("demo-cccccc", 0, 20, "review", [], rubric="v1", commit="abc1234", unresolved=4)
        self.add_doc_note("demo-dddddd", 0, 20, "review", [], **review, unresolved=0)
        self.add_doc_note("demo-eeeeee", 0, 30, "review", [], **review, unresolved=2)      # superseded
        self.add_doc_note("demo-eeeeee", 1, 20, "review", [], **review, unresolved=1)
        self.add_doc_note("demo-eeeeee", 2, 20, "resolution", [("README.md: y", "demo-000001")])
        self.add_doc_note("demo-ffffff", 0, 5, "review", [], **review, unresolved=1)       # too recent
        self.add_doc_note("demo-abcdef", 0, 40, "review", [], **review, unresolved=1)
        self.add_doc_note("demo-abcdef", 1, 40, "resolution", [("README.md: z", "demo-000001")])
        self.add_doc_note("demo-abcdef", 2, 20, "review", [], **review, unresolved=2)      # a new pass, unfiled
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["owner"], r["state"], r["days_unresolved"], r["findings"])
                          for r in rows], [("demo-aaaaaa", None, "unfiled", 40.0, 3),
                                           ("demo-abcdef", None, "unfiled", 20.0, 2)])

    def test_doc_findings_counts_findings_a_resolution_left_without_owners(self):
        # The skill's resolution note has one item per stale, proposed and mechanical finding,
        # the findings the review note's `unresolved` counts: any shortfall is unfiled.
        review = {"rubric": "v2", "commit": "abc1234"}
        for task_id in ("demo-aaaaaa", "demo-bbbbbb", "demo-cccccc"):
            self.add_record(task_id, "todo", title="Documentation review")
        self.add_record("demo-000001", "done")
        self.add_doc_note("demo-aaaaaa", 0, 20, "review", [], **review, unresolved=3)
        self.add_doc_note("demo-aaaaaa", 1, 20, "resolution", [], decisions=1)          # decisions only
        self.add_doc_note("demo-bbbbbb", 0, 20, "review", [], **review, unresolved=3)
        self.add_doc_note("demo-bbbbbb", 1, 20, "resolution", [("README.md: x", "demo-000001")])
        self.add_doc_note("demo-cccccc", 0, 20, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-cccccc", 1, 20, "resolution", [("README.md: x", "demo-000001"),
                                                              ("README.md: y", "demo-000001")])
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["state"], r["findings"]) for r in rows],
                         [("demo-aaaaaa", "unfiled", 3), ("demo-bbbbbb", "unfiled", 2)])

    def test_doc_findings_ages_a_decision_from_the_ruling_that_gave_it_an_owner(self):
        review = {"rubric": "v2", "commit": "abc1234"}
        for task_id in ("demo-aaaaaa", "demo-bbbbbb"):
            self.add_record(task_id, "todo", title="Documentation review")
        self.add_record("demo-000001", "done")
        self.add_record("demo-000002", "todo")
        self.add_record("demo-000003", "done")
        self.add_record("demo-000004", "todo")
        ruling = {"commit": "abc1234", "declined": 1, "answered": 0}
        self.add_doc_note("demo-aaaaaa", 0, 40, "review", [], **review, unresolved=1)
        self.add_doc_note("demo-aaaaaa", 1, 40, "resolution", [("README.md: x", "demo-000001")], decisions=4)
        self.add_doc_note("demo-aaaaaa", 2, 20, "ruling", [("AGENTS.md: split it", "demo-000002"),
                                                          ("docs/a.md: move it", "demo-000003")], **ruling, tasked=2)
        self.add_doc_note("demo-aaaaaa", 3, 5, "ruling", [("docs/b.md: drop it", "demo-000004")], **ruling, tasked=1)
        # A ruling answers a decision, which `unresolved` leaves out: it files none of the shortfall.
        self.add_doc_note("demo-bbbbbb", 0, 30, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-bbbbbb", 1, 30, "resolution", [("README.md: x", "demo-000001")], decisions=1)
        self.add_doc_note("demo-bbbbbb", 2, 25, "ruling", [("README.md: y", "demo-000003")], **ruling, tasked=1)
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["owner"], r["state"], r["days_unresolved"], r["findings"], r["finding"])
                          for r in rows],
                         [("demo-bbbbbb", None, "unfiled", 30.0, 1,
                           "counted by the review note; no resolution note names their owners"),
                          ("demo-aaaaaa", "demo-000002", "open", 20.0, 1, "AGENTS.md: split it")])

    def test_a_ruling_adds_to_its_owners_findings_until_the_next_resolution(self):
        for task_id in ("demo-aaaaaa", "demo-bbbbbb"):
            self.add_record(task_id, "todo", title="Documentation review")
        self.add_record("demo-000001", "todo")
        ruling = {"commit": "abc1234", "tasked": 1, "declined": 0, "answered": 0}
        for task_id in ("demo-aaaaaa", "demo-bbbbbb"):
            self.add_doc_note(task_id, 0, 40, "ruling", [("a.md: z", "demo-000001")], **ruling)
            self.add_doc_note(task_id, 1, 30, "resolution", [("a.md: v", "demo-000001"), ("a.md: w", "demo-000001")])
            self.add_doc_note(task_id, 2, 20, "ruling", [("a.md: x", "demo-000001")], **ruling)
            self.add_doc_note(task_id, 3, 15, "ruling", [("a.md: y", "demo-000001")], **ruling)
        # A resolution lists its findings afresh, so it replaces what came before it.
        self.add_doc_note("demo-bbbbbb", 4, 10, "resolution", [("a.md: v", "demo-000001")])
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["days_unresolved"], r["findings"], r["finding"]) for r in rows],
                         [("demo-aaaaaa", 40.0, 4, "a.md: v; a.md: w; a.md: x; a.md: y"),
                          ("demo-bbbbbb", 40.0, 1, "a.md: v")])

    def test_unfiled_findings_age_from_the_first_pass_since_the_last_resolution(self):
        review = {"rubric": "v2", "commit": "abc1234"}
        for task_id in ("demo-aaaaaa", "demo-bbbbbb", "demo-cccccc", "demo-dddddd"):
            self.add_record(task_id, "todo", title="Documentation review")
        # a pilot backfill (v1) is no pass of this check: the v2 pass after it starts the clock
        self.add_doc_note("demo-dddddd", 0, 60, "review", [("README.md: x", "demo-000001")], rubric="v1",
                          commit="abc1234", unresolved=4)
        self.add_doc_note("demo-dddddd", 1, 20, "review", [], **review, unresolved=3)
        self.add_doc_note("demo-dddddd", 2, 20, "resolution", [("README.md: x", "demo-000001")])
        self.add_doc_note("demo-cccccc", 0, 50, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-cccccc", 1, 35, "resolution", [("README.md: x", "demo-000001")])   # partial
        self.add_doc_note("demo-aaaaaa", 0, 40, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-aaaaaa", 1, 25, "ruling", [], commit="abc1234", tasked=0, declined=1, answered=0)
        self.add_doc_note("demo-aaaaaa", 2, 10, "review", [], **review, unresolved=2)     # a re-review
        self.add_doc_note("demo-bbbbbb", 0, 60, "review", [], **review, unresolved=1)
        self.add_doc_note("demo-bbbbbb", 1, 60, "resolution", [("README.md: x", "demo-000001")])
        self.add_doc_note("demo-bbbbbb", 2, 30, "review", [], **review, unresolved=2)
        self.add_doc_note("demo-bbbbbb", 3, 5, "review", [], **review, unresolved=1)
        self.add_record("demo-000001", "done")
        rows = runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]
        self.assertEqual([(r["review_task"], r["state"], r["days_unresolved"], r["findings"]) for r in rows],
                         [("demo-cccccc", "unfiled", 50.0, 1), ("demo-aaaaaa", "unfiled", 40.0, 2),
                          ("demo-bbbbbb", "unfiled", 30.0, 1), ("demo-dddddd", "unfiled", 20.0, 2)])

    def test_revisits_orders_elapsed_deferrals_by_open_dependents_then_age(self):
        for task, project, status, days in (
            ("demo-priority", "demo", "blocked", -2),
            ("demo-today", "demo", "todo", 0),
            ("demo-early", "demo", "todo", 1),
            ("demo-closed", "demo", "done", -4),
            ("demo-shelved", "demo", "shelved", -5),
            ("demo-missing", "demo", "todo", -5),
            ("other-oldest", "other", "todo", -9),
        ):
            self.add_record(task, status, project)
            self.conn.execute("UPDATE task_records SET defer_ms = ?, evidence_version = 10 WHERE task_id = ?",
                              (self.NOW + days * self.DAY, task))
        self.conn.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'demo-missing'")
        self.conn.execute("UPDATE task_records SET parent = 'demo-parent' WHERE task_id = 'demo-priority'")
        for task, status in (("other-open", "idea"), ("other-done", "done"), ("other-gone", "blocked")):
            self.add_record(task, status, "other")
            self.conn.execute("UPDATE task_records SET depends = ? WHERE task_id = ?",
                              (json.dumps(["demo-priority", "demo-priority"]), task))
        self.conn.execute("UPDATE task_records SET missing_since_ms = 1 WHERE task_id = 'other-gone'")
        self.add_task_event("demo-priority", 0, self.NOW - 10, "park",
                            detail='{"waiting_on":"user","reason":"review"}')
        self.add_task_event("demo-priority", 1, self.NOW - 10, "park",
                            detail='{"waiting_on":"agent","reason":"dependency"}')
        self.add_task_event("demo-priority", 2, self.NOW, "note")

        result = runner.run_view(self.conn, "revisits", now_ms=self.NOW)
        self.assertEqual([(row["task_id"], row["days_elapsed"], row["open_dependents"]) for row in result["rows"]],
                         [("demo-priority", 2, 1), ("other-oldest", 9, 0), ("demo-today", 0, 0)])
        first = result["rows"][0]
        self.assertEqual((first["defer"], first["parent"], first["claimed_waiting_on"], first["claimed_reason"]),
                         ("2026-10-22", "demo-parent", "agent", "dependency"))
        self.assertIsNone(result["rows"][1]["claimed_waiting_on"])
        filtered = runner.run_view(self.conn, "revisits", project="demo", now_ms=self.NOW)
        self.assertEqual([(row["task_id"], row["open_dependents"]) for row in filtered["rows"]],
                         [("demo-priority", 1), ("demo-today", 0)])
        self.assertEqual(filtered["diagnostics"], {"stale_records": 0})

    def test_doc_findings_age_threshold_is_the_one_constant(self):
        self.add_record("demo-aaaaaa", "todo", title="Documentation review")
        self.add_doc_note("demo-aaaaaa", 0, 20, "resolution", [("README.md: x", "demo-000001")])
        self.add_record("demo-000001", "todo")
        self.assertEqual(len(runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"]), 1)
        with patch.object(apply, "DOC_FINDINGS_DAYS", 21):
            self.assertEqual(runner.run_view(self.conn, "doc_findings", now_ms=self.NOW)["rows"], [])

    def test_task_record_reports_refuse_other_scopes_as_usage_errors(self):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root)}
        for view in ("recurrences", "revisits", "doc_findings", "long_doing"):
            for option in (("--harness", "codex"), ("--since", "7d"), ("--task", "demo-x"),
                           ("--until", "2026-10-01")):
                with self.subTest(view=view, option=option):
                    proc = subprocess.run([sys.executable, "bin/obs", "--state-dir", str(self.root / "obs"),
                                           "report", view, *option], capture_output=True, text=True, env=env)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    if view == "revisits" and option[0] in ("--harness", "--since"):
                        self.assertIn("report revisits takes --project only", proc.stderr)

    def test_doc_findings_refuses_filters_it_cannot_apply(self):
        for option in ({"harness": "codex"}, {"since_ms": 1}, {"task_id": "demo-x"}):
            with self.assertRaises(ValueError, msg=option):
                runner.run_view(self.conn, "doc_findings", now_ms=self.NOW, **option)

    def test_quiet_report_rows(self):
        self.quiet_fixture()
        result = runner.run_view(self.conn, "quiet")
        rows = {(row["task_id"], row["park_note"]): row for row in result["rows"]}
        q = rows[("demo-q", 0)]
        self.assertEqual({key: q[key] for key in (
            "needs", "est_min", "checkout", "session_key", "window_min", "window_end", "runs",
            "longest_lo_min", "longest_hi_min", "union_lo_min", "union_hi_min", "open_runs",
            "observed_class", "attempts", "claimed_min", "outcomes", "causes", "shared_with")}, {
            "needs": "idle", "est_min": 40, "checkout": "/c", "session_key": "claude-code:s",
            "window_min": 125.0, "window_end": "park", "runs": 4,
            "longest_lo_min": 69.0, "longest_hi_min": 69.0,
            "union_lo_min": 75.5, "union_hi_min": 80.7, "open_runs": 1,
            "observed_class": "inferred", "attempts": 1, "claimed_min": 69,
            "outcomes": "hung", "causes": "trace export", "shared_with": "demo-goal"})
        self.assertEqual(q["warnings"], ["wide_bound /a#r5"])
        self.assertEqual([(run["source"], run["lo_min"], run["hi_min"]) for run in q["run_list"]], [
            ("/a#r1", 5.0, 5.0), ("/b#r2", 69.0, 69.0), ("/a#r3", 1.7, 1.7), ("/a#r5", 1.5, 6.7)])
        self.assertEqual(rows[("demo-q", 3)]["session_key"], None)
        first, second = rows[("demo-repark", 0)], rows[("demo-repark", 1)]
        self.assertEqual((first["session_key"], first["attempts"], first["observed_class"]),
                         (None, 0, "none"))
        self.assertEqual((second["attempts"], second["claimed_min"]), (1, 2.4))
        diagnostics = result["diagnostics"]
        self.assertEqual(diagnostics["unstamped_resumes"], ["task:demo-repark:note:1"])
        self.assertEqual((diagnostics["index_wide"]["unmatched_poll"], diagnostics["open_runs"],
                          diagnostics["wide_bound"], diagnostics["unrecognized_run"]), (2, 1, 1, 1))

    def test_claimed_min_sum_is_rounded_to_one_decimal(self):
        quiet = lambda minutes: json.dumps({"reason": "quiet", "waiting_on": "user",
                                            "needs": "idle", "minutes": minutes})
        self.add_task("demo-round")
        self.add_task_event("demo-round", 0, 1_000_000, "park", "claude-code:s", detail=quiet(10))
        self.add_task_event("demo-round", 1, 1_100_000, "run", state="passed", detail=json.dumps(
            {"actual_min": 1.2, "est_min": 10, "est_needs": "idle", "phases": [], "cause": None}))
        self.add_task_event("demo-round", 2, 1_200_000, "run", state="passed", detail=json.dumps(
            {"actual_min": 2.4, "est_min": 10, "est_needs": "idle", "phases": [], "cause": None}))
        result = runner.run_view(self.conn, "quiet")
        rows = {(row["task_id"], row["park_note"]): row for row in result["rows"]}
        self.assertEqual(rows[("demo-round", 0)]["claimed_min"], 3.6)

    def test_candidate_park_notes_keep_their_estimate_in_the_quiet_report(self):
        # notes the tasks park candidate wrote, through the importer and the quiet view
        cases = {"demo-d00001": (park_notes.QUIET_PINNED_PAREN, "idle", 35),
                 "demo-d00002": (park_notes.QUIET_IDLE_TTY, "headless", 40),
                 "demo-d00003": (park_notes.QUIET_RICH, None, 50),
                 "demo-d00004": (park_notes.QUIET_RECORDS, None, 10)}
        stamp = {"harness_session": "claude-code:s", "harness_session_source": "CLAUDE_CODE_SESSION_ID"}
        for task_id, (text, _, _) in cases.items():
            notes = [{"at": "2026-09-17T10:00:00Z", "by": "w", "text": "started", **stamp},
                     {"at": "2026-09-17T10:30:00Z", "by": "w", "text": text, **stamp},
                     {"at": "2026-09-17T11:00:00Z", "by": "w", "text": "resumed", **stamp}]
            show = {"task": {"id": task_id, "title": "Demo", "status": "doing", "priority": 2,
                             "created": "2026-09-17T09:00:00Z", "updated": "2026-09-17T11:00:00Z",
                             "body": "scope", "notes": notes}, "warnings": []}
            _, events, diagnostics = task_index_rows(show, 1, "/c")
            self.assertEqual(diagnostics, [])
            self.add_task(task_id)
            for event in events:
                self.add_task_event(task_id, event["note_index"], event["at_ms"], event["kind"],
                                    event["session_key"], event["state"], event["detail"])
        rows = {row["task_id"]: row for row in runner.run_view(self.conn, "quiet")["rows"]}
        self.assertEqual({task_id: (rows[task_id]["needs"], rows[task_id]["est_min"])
                          for task_id in cases},
                         {task_id: (needs, est) for task_id, (_, needs, est) in cases.items()})

    def test_quiet_report_filters_and_render(self):
        self.quiet_fixture()
        only = runner.run_view(self.conn, "quiet", task_id="demo-repark")
        self.assertEqual({row["task_id"] for row in only["rows"]}, {"demo-repark"})
        self.assertEqual(only["diagnostics"]["unrecognized_run"], 0)
        none = runner.run_view(self.conn, "quiet", task_id="demo-none")
        self.assertEqual((none["rows"], none["diagnostics"]["unrecognized_run"],
                          none["diagnostics"]["index_wide"]["unmatched_poll"]), ([], 0, 2))
        text = runner.render(only)
        self.assertNotIn("run_list", text)
        self.assertIn("diagnostics", text)
        with self.assertRaises(ValueError):
            runner.run_view(self.conn, "skills", task_id="demo-q")

    def test_quiet_runs_follow_nested_subagents_once(self):
        self.quiet_fixture()
        self.conn.execute("INSERT INTO sessions VALUES (2, 'claude-code', 'agent-2', 'demo', 'main', '/c', 'cli', 'm', 'agent-1', NULL, 1, 0, 1000, 2000, "
                          "0, 1, 1, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        self.add_run(2, "agent-2", "r10", 7_200_000, 7_500_000)
        row = runner.run_view(self.conn, "quiet", task_id="demo-q")["rows"][0]
        sources = [run["source"] for run in row["run_list"]]
        self.assertEqual((row["park_note"], row["runs"], sources.count("/b#r10")), (0, 5, 1))

    def test_quiet_helpers(self):
        from obs import intervals
        from obs.reports import quiet
        self.assertEqual(intervals.union_ms([(0, 10), (5, 20), (30, 40), (35, 36)]), 30)
        self.assertEqual(quiet.duration_range({"start_ms": 0, "start_hi_ms": 3000,
                                               "end_lo_ms": 1000, "end_ms": 10500}), (0, 10500))

    def test_declared_views_require_harness_declarations(self):
        expected = ("context", "growth", "cache", "calibration", "cost", "tests", "failures")
        self.assertEqual(set(runner.DECLARED_VIEWS), set(expected))
        for name in expected:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"{name} requires harness declarations"):
                runner.run_view(self.conn, name, now_ms=2000)

    def test_skills_report_includes_inferred_nonresponse_skill_row(self):
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                          "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                          "malformed_lines, indexed_schema, extractors) VALUES "
                          "(2, 'agy', '/b', 2, 1, 1, 1, 1, NULL, 'record', '{}', 0, 0, 20, '')")
        self.conn.execute("INSERT INTO sessions VALUES (2, 'agy', 's-agy', 'demo', 'main', '/c', NULL, 'agy-m', "
                          "NULL, NULL, 0, 1, 1000, 2000, 1, 1, 0, 0, 0, 5.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)")
        self.conn.execute("INSERT INTO skill_calls VALUES (2, 'agy', 's-agy', NULL, 'skill:1', 1500, 'tasks', 'inferred', '/skills/tasks/SKILL.md')")
        rows = runner.run_view(self.conn, "skills", harness="agy", now_ms=2000)
        self.assertEqual(rows, [{"harness": "agy", "skill": "tasks", "kind": "inferred", "project": "demo",
                                 "model": "agy-m", "model_source": "session_first", "invocations": 1,
                                 "sessions": 1, "first_ms": 1500, "last_ms": 1500}])
