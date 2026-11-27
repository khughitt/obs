from support.harness_metadata import DECLARATIONS
import json
from contextlib import closing
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from obs.reports import _hooks
from obs.index import db
from obs.reports import runner

GUARD, OTHER = "~/src/ops/hooks/claim-guard --harness claude-code", "~/src/ops/hooks/open"
NOTICE = "user_injection:<task-notification>"


class HookReportTests(unittest.TestCase):
    """One main session `m` in project demo, a subagent of it, and a session `o` in
    another project. The guard blocks five main-thread turn ends from 1000 on, each round
    showing one response; one more block at 500 falls before the window."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                          "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                          "malformed_lines, indexed_schema, extractors) VALUES (1, 'claude-code', '/a', 1, 1, 1, 1, 1, NULL, "
                          "'none', '{}', 0, 0, ?, '')", (db.FILE_SCHEMA,))
        self.session("m", "demo", waits=[[4900, 5000], [6400, 6500], [8900, 9000]])
        self.session("agent-x", "demo", subagent=True)
        self.session("o", "other")
        self.turn_end("m", "te0", 500, guard=True)
        self.turn("m", "r0", 550, 50, 5)
        self.turn_end("m", "te0b", 600)
        self.turn("m", "rw", 950, 1000, 100)                   # in the window, in no round
        self.turn_end("m", "te1", 1000, guard=True)
        self.turn("m", "r1", 1500, 300, 10)
        self.turn_end("m", "te2", 2000, guard_ms=70)
        self.notice("m", 2600)                                 # follows te1's reply
        self.turn_end("m", "te3", 3000, guard=True)
        self.turn("m", "r2", 3100, 400, 20)
        self.call("m", "c1", 3100, lifecycle="park")
        self.turn_end("m", "te4", 3500, guard_ms=80)
        self.turn_end("m", "te5", 4000, guard=True)
        self.turn("m", "r3", 4100, 500, 30)
        self.call("m", "c2", 4100, tool="Read")
        self.call("m", "c3", 4100, lifecycle="done")
        self.turn_end("m", "te6", 4200, guard_ms=90)
        self.turn_end("m", "te7", 6000, guard=True)
        self.turn("m", "r4", 6100, 600, 40)
        self.call("m", "c4", 6100)
        self.turn("m", "r5", 6600, 700, 50)                    # after the human turn at 6500
        self.turn_end("m", "te8", 7000, guard_ms=60)
        self.turn_end("m", "te9", 8000, guard=True)
        self.turn("m", "r6", 8100, 800, 60)
        self.turn_end("m", "te10", 8200, guard_ms=100)
        self.notice("m", 9500)                                 # after the human turn at 9000
        self.turn_end("agent-x", "tx", 1200, guard=True)
        self.turn("agent-x", "rx", 1300, 9999, 99)
        self.turn_end("o", "to", 2000, guard=True)
        self.turn("o", "ro", 2100, 50, 1)
        self.turn_end("o", "to2", 2300, guard_ms=75)

    def session(self, sid, project, subagent=False, waits=()):
        self.conn.execute(
            "INSERT INTO sessions VALUES (1, 'claude-code', ?, ?, 'main', '/c', 'cli', 'm', NULL, NULL, "
            "?, 1, 0, 9999, 0, 0, 0, 0, 0, 0.0, 0, 0, 0, 0, '{}', 0, 0, ?, NULL, NULL, NULL)",
            (sid, project, int(subagent), json.dumps(list(waits))))

    def turn_end(self, sid, turn_end_id, at_ms, guard=False, guard_ms=None):
        """A turn end running the guard (blocking, or allowing in `guard_ms`) and a second hook."""
        self.conn.execute("INSERT INTO turn_ends VALUES (1, 'claude-code', ?, ?, ?, 2, ?, ?)",
                          (sid, turn_end_id, at_ms, int(guard), 40 if guard else 0))
        self.conn.execute("INSERT INTO hook_runs VALUES (1, 'claude-code', ?, ?, 0, ?, ?, ?, ?, ?)",
                          (sid, turn_end_id, at_ms, GUARD, None if guard else guard_ms,
                           int(guard), 40 if guard else None))
        self.conn.execute("INSERT INTO hook_runs VALUES (1, 'claude-code', ?, ?, 1, ?, ?, 10, 0, NULL)",
                          (sid, turn_end_id, at_ms, OTHER))

    def turn(self, sid, response_id, at_ms, context, output):
        self.conn.execute(
            "INSERT INTO turns VALUES (1, 'claude-code', ?, ?, 0, ?, 'm', ?, 0, 0, ?, ?, 0, NULL, 0, 0, 0, '{}', NULL)",
            (sid, response_id, at_ms, context, context, output))

    def call(self, sid, call_id, at_ms, tool="Bash", lifecycle=None, status="ok"):
        self.conn.execute("INSERT INTO tool_calls (file_id, harness, session_id, response_id, call_id, "
                          "at_ms, tool, input_bytes, result_bytes, is_error, interrupted, duration_ms, "
                          "truncation, original_tokens, original_bytes) "
                          "VALUES (1, 'claude-code', ?, NULL, ?, ?, ?, 1, 1, 0, 0, 1, 'none', NULL, NULL)",
                          (sid, call_id, at_ms, tool))
        if lifecycle:
            self.conn.execute("INSERT INTO task_commands VALUES (1, 'claude-code', ?, ?, 0, ?, ?, 'demo-1', ?)",
                              (sid, call_id, at_ms, lifecycle, status))

    def notice(self, sid, at_ms):
        self.conn.execute("INSERT INTO injections VALUES (1, 'claude-code', ?, ?, 0, NULL, ?, ?, "
                          "'<task-notification>', 100, NULL)", (sid, at_ms, at_ms, NOTICE))

    def hooks(self, **window):
        found = _hooks.report(self.conn, **window)
        return found, {row["command"]: row for row in found["hooks"]}

    def test_rate_responses_cost_and_notices_per_hook(self):
        found, rows = self.hooks(project="demo", since_ms=900)
        self.assertEqual(found["turn_ends"], 10)
        guard = rows[GUARD]
        self.assertEqual((guard["turn_ends"], guard["blocks"], guard["block_rate"]), (10, 5, 0.5))
        self.assertEqual((guard["duration_ms_median"], guard["duration_ms_p90"]), (80, 100))
        self.assertEqual(guard["responses"], {"reply_only": 2, "park": 1, "done": 0, "other_tools": 1,
                                              "tools_then_park_or_done": 1})
        # te1 and te9 are reply-only; te7's round ends open at the human turn and leaves r5 out.
        self.assertEqual(guard["reply_only_cost"], {"requests": 2, "input_tokens": 1100,
                                                    "output_tokens": 70, "seconds": 1.2,
                                                    "seconds_median": 1.0, "closed": 2})
        totals = {"sessions": 1, "requests": 7, "input_tokens": 1000 + 300 + 400 + 500 + 600 + 700 + 800,
                  "output_tokens": 100 + 10 + 20 + 30 + 40 + 50 + 60}
        self.assertEqual(guard["main_thread"], totals)
        self.assertEqual(guard["reply_only_share"],
                         {"requests": round(2 / 7, 4), "input_tokens": round(1100 / 4300, 4),
                          "output_tokens": round(70 / 310, 4)})
        self.assertEqual((guard["reply_only_then_notice"], guard["notice_wait_seconds_median"]), (1, 0.6))
        other = rows[OTHER]
        self.assertEqual((other["turn_ends"], other["blocks"], other["duration_ms_median"]), (10, 0, 10))
        self.assertEqual(other["responses"]["reply_only"], 0)
        self.assertEqual([row["command"] for row in found["hooks"]], [GUARD, OTHER])

    def test_window_project_and_main_thread_filters(self):
        _, rows = self.hooks()
        self.assertEqual((rows[GUARD]["turn_ends"], rows[GUARD]["blocks"]), (14, 7))
        self.assertEqual(rows[GUARD]["main_thread"]["sessions"], 2)
        _, rows = self.hooks(project="other")
        self.assertEqual(rows[GUARD]["responses"]["reply_only"], 1)
        self.assertEqual(rows[GUARD]["reply_only_cost"]["seconds"], 0.3)
        _, rows = self.hooks(project="demo", since_ms=900, until_ms=4000)
        self.assertEqual((rows[GUARD]["turn_ends"], rows[GUARD]["blocks"]), (4, 2))
        # a round closes at the next turn end even past the window's end
        _, rows = self.hooks(project="demo", since_ms=3000, until_ms=3001)
        self.assertEqual(rows[GUARD]["responses"]["park"], 1)
        found, rows = self.hooks(harness="codex")
        self.assertEqual((found["turn_ends"], rows), (0, {}))

    def test_a_hook_run_block_without_summary_errors_and_a_failed_done(self):
        # The summary lists no errors, but a blocking-error attachment named the guard.
        self.turn_end("m", "te11", 10000, guard=True)
        self.conn.execute("UPDATE turn_ends SET blocked = 0 WHERE turn_end_id = 'te11'")
        self.turn("m", "r7", 10100, 10, 1)
        self.call("m", "c5", 10100, lifecycle="done", status="failed")
        self.turn_end("m", "te12", 10200, guard_ms=50)
        _, rows = self.hooks(since_ms=9500)
        self.assertEqual(rows[GUARD]["blocks"], 1)
        self.assertEqual(rows[GUARD]["responses"]["other_tools"], 1)

    def test_through_run_view_and_render(self):
        found = runner.run_view(self.conn, "hooks", "demo", since_ms=900)
        self.assertEqual(found["hooks"][0]["blocks"], 5)
        text = runner.render(found)
        self.assertIn("turn ends 10  blocks 5 (50.0%)  duration median 80 ms  p90 100 ms", text)
        self.assertIn("after a block: reply only 2, park 1, done 0, other tools 1, "
                      "tools then park or done 1", text)
        self.assertIn("reply-only rounds then a child's completion notice: 1 of 2 (median wait 0.6 s)", text)
        with self.assertRaisesRegex(ValueError, "--until is only valid for the hooks report"):
            runner.run_view(self.conn, "cost", until_ms=1, declarations=DECLARATIONS)

    def test_coverage_counts_missing_files_from_before_notices(self):
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                          "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                          "malformed_lines, indexed_schema, extractors) VALUES (2, 'claude-code', '/b', 2, 1, 1, 1, 1, 5, "
                          "'none', '{}', 0, 0, 11, '')")
        found, _ = self.hooks()
        self.assertEqual(found["coverage"]["claude-code"],
                         {"turn_ends_total": 15, "history_without_turn_ends": 0,
                          "history_without_notices": 1})

    def test_hook_report_includes_isolated_turn_pause_by_default(self):
        found = _hooks.report(self.conn, project='demo', since_ms=900)
        self.assertEqual(found['turn_ends'], 10)
        self.assertEqual(found['turn_pause']['coverage']['status'], 'unavailable')
        self.assertEqual(found['turn_pause']['diagnostics'][0]['reason'], 'handoff_not_supplied')

    def test_hook_report_and_interruptions_view_with_handoff(self):
        fixture = json.loads((Path(__file__).parents[1] / 'fixtures' / 'turn_pause_handoff_cases.json').read_text())
        hooks = runner.run_view(self.conn, 'hooks', handoff=fixture)
        direct = runner.run_view(self.conn, 'interruptions', until_ms=2_000_000_000_000, handoff=fixture)
        self.assertEqual(hooks['turn_pause']['counts']['interruptions'], 8)
        self.assertEqual(direct['counts']['episodes'], 11)
        self.assertIn('turn-pause', runner.render(hooks))
        self.assertIn('terminal_counters', runner.render(direct))


class HookReportCLITests(unittest.TestCase):
    def test_cli_nullable_pause_snapshot(self):
        root = Path(__file__).resolve().parents[2]
        payload = json.loads((root / 'tests/fixtures/turn_pause_handoff_cases.json').read_text())
        payload['cases'] = payload['cases'][:1]
        payload['cases'][0]['hook_events'][2]['snapshot'] = None
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / 'handoff.json'
            fixture.write_text(json.dumps(payload))
            env = {'PATH': os.defpath, 'HOME': directory, 'OBS_HQ_PAUSE_FILE': str(fixture),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            result = subprocess.run([sys.executable, str(root / 'bin/obs'), '--state-dir',
                                     str(Path(directory) / 'state'), 'report', 'hooks', '--json'],
                                    env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)['turn_pause']['rows'][0]
            self.assertEqual(row['category'], 'enforced_pause')
            self.assertIsNone(row['terminal_counters'])

    def test_cli_report_hooks_readonly_missing_and_older_schema_index(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory) / 'state'
            env = {'PATH': os.defpath, 'HOME': directory,
                   'OBS_HQ_PAUSE_FILE': str(root / 'tests/fixtures/turn_pause_handoff_cases.json'),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            for older in (False, True):
                with self.subTest(older=older):
                    db = state_dir / 'index.sqlite'
                    if older:
                        state_dir.mkdir(exist_ok=True)
                        with closing(sqlite3.connect(db)) as conn:
                            conn.executescript('PRAGMA user_version=1; CREATE TABLE sentinel (value TEXT); '
                                               "INSERT INTO sentinel VALUES ('preserved');")
                        db.chmod(0o600)
                        before = hashlib.sha256(db.read_bytes()).hexdigest()
                    result = subprocess.run([sys.executable, str(root / 'bin/obs'), '--state-dir',
                                             str(state_dir), 'report', 'hooks', '--json'],
                                            env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    found = json.loads(result.stdout)
                    self.assertFalse(found['turn_pause']['freshness']['index_available'])
                    self.assertFalse(found['turn_pause']['coverage']['zero_events_proves_none'])
                    self.assertEqual(found['turn_pause']['counts']['interruptions'], 8)
                    if older:
                        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)
                        with closing(sqlite3.connect(db)) as conn:
                            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
                            self.assertEqual(conn.execute('SELECT value FROM sentinel').fetchone()[0], 'preserved')
                    else:
                        self.assertFalse(db.exists())


if __name__ == "__main__":
    unittest.main()
