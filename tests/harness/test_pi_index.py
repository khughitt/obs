"""Offline Pi indexing through the pinned decoder and the public index command."""

from datetime import timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from obs.collect import pipeline
from obs.dashboard import snapshot
from obs.harness import index as normalized_index, metadata
from obs.index import db
from obs.reports import usage_trend
from obs.views import apply
from obs.work import join
from support.dashboard_fixtures import empty_resolve
from support.tasks_stubs import tasks_stub


CHECKOUT = Path(__file__).resolve().parents[2]
FIXTURES = CHECKOUT / "tests/fixtures/harness-evidence/pi"
START = 1767225600000
NOW = START + 60000


class PiIndex(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / "state"
        self.store = self.root / "pi"
        self.store.mkdir()
        tasks_stub(self.root)
        self.env = {
            "HOME": str(self.root), "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "OBS_CLAUDE_PROJECTS": str(self.root / "claude"),
            "OBS_AGY_BRAIN": str(self.root / "agy" / "brain"),
            "OBS_CODEX_SESSIONS": str(self.root / "codex"),
            "OBS_PI_SESSIONS": str(self.store),
        }

    def native(self, name="session", store=None):
        target = (self.store if store is None else store) / f"{name}.jsonl"
        return Path(shutil.copyfile(FIXTURES / target.name, target))

    def cli(self, *args):
        return subprocess.run([str(CHECKOUT / "bin/obs"), "--state-dir", str(self.state), *args],
                              env=self.env, text=True, capture_output=True, timeout=30)

    def index(self, *args):
        run = self.cli("index", "--json", *args)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def open_index(self):
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        return conn

    def test_pi_index_roundtrip(self):
        self.native()
        source = self.native("sanitized-observed")
        before = source.read_bytes()
        report = self.index()
        self.assertEqual(report["files"].get("pi", {}).get("indexed"), 2)
        self.assertEqual(source.read_bytes(), before)
        conn = self.open_index()
        rows = conn.execute(
            "SELECT response_id, model, effort, at_ms, context_tokens, uncached_tokens, "
            "output_tokens, cache_write_tokens, thinking_tokens, native FROM turns "
            "WHERE response_id IN ('pi-example:00000007','pi-observed:00000001') "
            "ORDER BY response_id").fetchall()
        self.assertEqual([row[:-1] for row in rows], [
            ("pi-example:00000007", "glm-5.3", "high", START + 7000, 104, 84, 15, 0, 0),
            ("pi-observed:00000001", None, None, START + 1000, 4778, 4778, 928, 0, 0),
        ])
        observed = json.loads(rows[1][-1])
        self.assertEqual((observed["cacheWrite"], observed["reasoning"]), (4775, 713))
        self.assertEqual(conn.execute(
            "SELECT assistant_msgs, compactions FROM sessions WHERE session_id='pi-example'"
        ).fetchone(), (3, 1))

    def test_pi_normalized_responses_preserve_totals_and_auxiliary_usage(self):
        frames = [json.loads(line) for line in (FIXTURES / "responses.jsonl").read_text().splitlines()]
        declaration = metadata.declarations(self.env, CHECKOUT)["pi"]
        state = {}
        turns = [row for event in frames for row in
                 normalized_index._map(event, state, harness="pi", declaration=declaration)]
        turns.extend(normalized_index._finish(state))
        self.assertEqual([(row["context_tokens"], row["output_tokens"]) for row in turns
                          if row["table"] == "turns"],
                         [(1000, 50), (104, 15), (0, 0), (0, 0)])
        session = state["sessions"]["pi-example"]
        self.assertEqual((session["assistant_msgs"], session["interruptions"]), (3, 1))

    def test_pi_requested_model_is_retained_without_served_model_credit(self):
        self.native()
        self.index()
        conn = self.open_index()
        model, effort, native = conn.execute(
            "SELECT model, effort, native FROM turns WHERE response_id='pi-example:00000004'"
        ).fetchone()
        self.assertEqual((model, effort), (None, None))
        self.assertEqual(json.loads(native)["requestedModel"], "kimi-k3.1-pro")

    def test_pi_replay_idempotent(self):
        path = self.native()
        conn = self.open_index()

        def totals():
            return conn.execute("SELECT COUNT(*), SUM(output_tokens) FROM turns_unique").fetchone()

        self.index()
        self.assertEqual(totals(), (6, 70))
        report = self.index()
        self.assertEqual(report["files"]["pi"]["unchanged"], 1)
        self.assertEqual(totals(), (6, 70))
        response = {"type": "usage", "id": "0000000d", "parentId": "0000000c",
                    "timestamp": "2026-01-01T00:00:13Z", "usage": {"input": 9, "output": 3}}
        with path.open("a") as handle:
            handle.write(json.dumps(response))
        report = self.index()
        self.assertEqual(report["files"]["pi"]["partial_tails"], 1)
        self.assertEqual(totals(), (6, 70))
        with path.open("a") as handle:
            handle.write("\n")
        self.index()
        self.assertEqual(totals(), (7, 73))

    def test_pi_archive_replay_requires_selected_population(self):
        archive = self.root / "archive"
        archive.mkdir()
        source = self.native(store=archive)
        declarations = metadata.declarations(self.env, CHECKOUT)
        with self.assertRaises(pipeline.ReplayInvalid):
            pipeline.run(self.state, self.env, ("claude-code", "codex", "agy"), None, False, NOW,
                         replay=[(archive, self.store)], declarations=declarations)
        self.assertFalse((self.state / "index.sqlite").exists())

        report = self.index("--replay", str(archive), str(self.store))
        self.assertEqual([(row["harness"], row["adopted"]) for row in report["replay"]], [("pi", 1)])
        self.assertEqual(self.open_index().execute(
            "SELECT path, read_path FROM files WHERE harness='pi'"
        ).fetchone(), (str(self.store / source.name), str(source)))

    def test_pi_missing_usage_not_zero(self):
        self.native()
        self.index()
        conn = self.open_index()
        self.assertEqual(dict(conn.execute(
            "SELECT field, present FROM field_presence WHERE record_kind='applied:usage' "
            "AND harness='pi' AND session_id='pi-example' AND seen=6"
        ).fetchall()), {
            "input:cacheRead": 2, "input:cacheWrite": 4, "input:context_total": 2,
            "input:input": 5, "input:output": 4, "input:reasoning": 4,
            "input:totalTokens": 2, "input:uncached_total": 5,
        })
        declarations = metadata.declarations(self.env, CHECKOUT)
        self.assertEqual(declarations["pi"]["absent"]["response.usage.thinking"], "not_recorded")

    def test_pi_root_override_private(self):
        default = self.root / ".pi/agent/sessions"
        default.mkdir(parents=True)
        self.native(store=default)
        selected = self.native("sanitized-observed")
        self.index()
        conn = self.open_index()
        self.assertEqual(conn.execute("SELECT path FROM files WHERE harness='pi'").fetchall(),
                         [(str(selected),)])

    def test_pi_copy_conflict_visible(self):
        parent = self.native()
        fork = self.native("fork")
        body = fork.read_text().replace("/example/sessions/session.jsonl", str(parent))
        fork.write_text(body)
        report = self.index()
        conn = self.open_index()
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM turns WHERE response_id='pi-example:00000004'"
        ).fetchone(), (2,))
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM turns_unique WHERE response_id='pi-example:00000004'"
        ).fetchone(), (1,))
        self.assertEqual(report["files"]["pi"]["unresolved_response_origins"], 0)
        fork.write_text(body.replace('"output":50', '"output":51'))
        report = self.index()
        self.assertEqual(report["files"]["pi"]["unresolved_response_origins"], 1)
        self.assertEqual(conn.execute(
            "SELECT response_id, output_tokens FROM turns_unique WHERE response_id LIKE '%:00000004' "
            "ORDER BY response_id"
        ).fetchall(), [("pi-example:00000004", 50), ("pi-fork:00000004", 51)])

    def test_pi_qualified_task_join(self):
        self.native()
        codex = Path(self.env["OBS_CODEX_SESSIONS"])
        codex.mkdir()
        (codex / "session.jsonl").write_text(
            '{"type":"session_meta","timestamp":"2026-01-01T00:00:00Z",'
            '"payload":{"id":"pi-example","cwd":"/example"}}\n')
        self.index()
        claim = {"session": "pi:pi-example", "owner": "fixture", "host": "fixture",
                 "worktree": "fixture", "started": "2026-01-01T00:00:00Z",
                 "seen": "2026-01-01T00:00:11Z"}
        task = join.normalize_task({"task": {"id": "a-000001", "status": "doing"}},
                                   {"claims": {"a-000001": claim}}, "fixture")
        self.assertEqual(task["session_key"], "pi:pi-example")
        self.assertIsNone(task["harness_session_source"])
        conn = self.open_index()
        self.assertEqual(conn.execute(
            "SELECT harness FROM sessions WHERE session_id='pi-example' ORDER BY harness"
        ).fetchall(), [("codex",), ("pi",)])
        self.assertEqual(conn.execute(
            "SELECT harness FROM sessions WHERE harness || ':' || session_id = ?",
            (task["session_key"],),
        ).fetchall(), [("pi",)])

    def test_pi_conflicting_usage_for_same_response_id_is_diagnostic(self):
        path = self.native()
        copy = self.store / "copy.jsonl"
        copy.write_bytes(path.read_bytes())
        report = self.index()
        self.assertEqual(report["files"]["pi"].get("conflicting_response_ids"), 0)
        copy.write_text(path.read_text().replace('"output":50', '"output":51'))
        report = self.index()
        self.assertEqual(report["files"]["pi"]["conflicting_response_ids"], 1)

    def test_pi_default_index_preserves_cli_contract(self):
        report = self.index()
        self.assertEqual(report["skills"]["coverage"],
                         {"claude-code": "native", "codex": "inferred",
                          "agy": "inferred", "pi": "inferred"})
        conn = self.open_index()
        self.assertEqual(conn.execute("SELECT complete FROM index_runs").fetchone(), (1,))

    def test_pi_is_a_public_index_and_report_harness(self):
        self.native()
        report = self.index("--harness", "pi")
        self.assertEqual(set(report["files"]), {"pi"})
        self.assertEqual(report["files"]["pi"]["indexed"], 1)
        conn = self.open_index()
        self.assertEqual(conn.execute("SELECT DISTINCT harness FROM sessions").fetchall(), [("pi",)])
        run = self.cli("report", "usage-trend", "--harness", "pi", "--days", "30", "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn({"reason": "weighting_basis_unestablished", "harness": "pi", "metric": "weighted"},
                      json.loads(run.stdout)["diagnostics"])

    def test_pi_does_not_break_dashboard_or_usage_trend(self):
        self.native()
        self.index()
        conn = self.open_index()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns WHERE harness='pi'").fetchone(), (6,))
        declarations = metadata.declarations(self.env, CHECKOUT)
        snap = snapshot.snapshot(conn, self.state, NOW, 7, timezone.utc, self.env, "fixture",
                                 run_names=empty_resolve, declarations=declarations)
        self.assertTrue("usage" in snap["tables"], snap["sections"])
        self.assertTrue("usage_trends" in snap["tables"], snap["sections"])
        usage = snap["tables"]["usage"]
        self.assertIn("pi", {row[usage["columns"].index("harness")] for row in usage["rows"]})
        pi = {m["measure"]: (m["available"], m["reason"]) for m in snap["measures"] if m["harness"] == "pi"}
        self.assertEqual(pi["turns"], (True, None))
        for name in ("tool_calls", "skill_calls", "tool_errors", "failed_calls", "truncated_outputs",
                     "questions", "questions_with_rec", "rec_accepted", "failure_labels"):
            self.assertEqual(pi[name], (False, "Pi tool calls are not decoded"), name)
        self.assertEqual(pi["cache_write_tokens"], (False, "Pi does not record cache-write tokens"))
        report = usage_trend.report(conn, start_ms=START, now_ms=NOW, tz=timezone.utc,
                                    declarations=declarations)
        self.assertIn("rows", report)

    def test_pi_unknown_breakdowns_do_not_enter_calibration(self):
        self.native()
        self.index()
        conn = self.open_index()
        # Exercise the absence filter independently of Pi's unknown session role.
        conn.execute("UPDATE sessions SET subagent=0 WHERE harness='pi'")
        self.assertEqual(conn.execute(
            "SELECT output_tokens, thinking_tokens, output_text_bytes FROM turns "
            "WHERE response_id='pi-example:00000004'"
        ).fetchone(), (50, 0, 14))
        apply.apply_views(conn, now_ms=NOW, declarations=metadata.declarations(self.env, CHECKOUT))
        self.assertEqual(conn.execute("SELECT * FROM calibration").fetchall(), [])
