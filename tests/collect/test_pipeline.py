from support.harness_metadata import DECLARATIONS
from support.hq_homes import hq_path
import contextlib
import fcntl
import functools
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.evidence import followups
from obs.index import db
from obs.outcomes import derive
from obs.work import names
from support import schema9_main
from obs.reports import runner
from obs.collect import pipeline
from obs.environment import sample
from obs.index import lock
from obs.harness import stores
from obs.work import task_records
from support.tasks_stubs import INGEST_STUB, scratch, tasks_stub
from support.dashboard_fixtures import _insert
from environment.test_sample import FakeRun


class WorktreesTests(unittest.TestCase):
    def test_a_broken_git_repo_gives_none_a_plain_directory_gives_empty(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        broken = root / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: /nonexistent\n")
        plain = root / "plain"
        plain.mkdir()
        self.assertEqual(stores.worktrees({"a": broken, "b": plain}),
                         {"a": None, "b": []})


class RunTests(unittest.TestCase):
    def postparse_fixture(self, fail_input):
        state = self.names_fixture()
        conn = db.open_index(state); self.addCleanup(conn.close)
        _insert(conn, "context_files", harness="claude-code", project="old", scope="p", path="/x",
                bytes=10, swept_at_ms=100, source="")
        _insert(conn, "context_files", harness="claude-code", project="past", scope="p", path="/stored-only",
                bytes=10, swept_at_ms=100, source="")
        for task_id, project, parent in (("old-000001", "old", None), ("a-000001", "a", None),
                                         ("a-000003", "a", "old-000001")):
            _insert(conn, "task_records", project=project, task_id=task_id, status="done", title="t",
                    parent=parent, child_count=0, indexed_at_ms=1, missing_since_ms=1, evidence_version=1)
        _insert(conn, "task_events", task_id="old-000001", note_index=0, at_ms=1, kind="note",
                evidence_class="claimed")
        _insert(conn, "task_events", task_id="a-000003", note_index=0, at_ms=1, kind="concerns",
                detail=json.dumps({"concerns": "old-000001", "kind": "defect"}), evidence_class="claimed")
        _insert(conn, "task_mentions", task_id="a-000003", mentioned="old-000001", field="body")
        _insert(conn, "files", file_id=100, harness="claude-code", path="/prior", inode=1,
                size=1, mtime_ms=1, indexed_at_ms=1)
        counters = dict.fromkeys(("human_turns", "assistant_msgs", "tool_calls", "compactions", "interruptions",
                                  "questions", "questions_with_rec", "rec_accepted", "rec_free_text",
                                  "commits", "test_runs"), 0)
        _insert(conn, "sessions", file_id=100, harness="claude-code", session_id="prior", project="old",
                worktree="before", cwd=str(self.root / "projects" / "a"), superseded_by="keep",
                subagent=0, interactive=1, active_seconds=0, tasks_cmds="{}", waits="[]", **counters)
        _insert(conn, "outcome_unplaced", locator="sentinel", at_ms=1, reason="prior")
        _insert(conn, "review_candidates", file_id=100, harness="claude-code", session_id="prior",
                record_offset=1, at_ms=10, form="block", verdict="accept", artifact="spec",
                artifact_path="/uncached/docs/specs/x.md", labels="{}", rubric="P", extractor="review-v1")
        overrides = self.root / "resolve.json"
        overrides.write_text(json.dumps({prefix: {"kind": "prefix", "status": "resolved",
                                                  "prefix": "a", "root": "/d/a"} for prefix in ("old", "past")}))
        self.env.update(FAKE_RESOLVE=str(overrides), FAIL_RESOLVE_INPUT=fail_input,
                        RESOLVE_LOG=str(self.root / "resolve-calls.jsonl"))
        resolver = self.root / "selective-resolve"
        fake = str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py")
        resolver.write_text("#!/usr/bin/python3\nimport json, os, subprocess, sys\n"
                            "from pathlib import Path\ndata = sys.stdin.read()\n"
                            "with Path(os.environ['RESOLVE_LOG']).open('a') as log:\n"
                            "    log.write(json.dumps(data.splitlines()) + '\\n')\n"
                            "if os.environ['FAIL_RESOLVE_INPUT'] in data.splitlines():\n"
                            "    print('selected resolver failure', file=sys.stderr); sys.exit(1)\n"
                            f"done = subprocess.run([{fake!r}, 'resolve', '--stdin'], input=data, text=True)\n"
                            "sys.exit(done.returncode)\n")
        resolver.chmod(0o755)
        (self.root / "bin" / "tasks").write_text(INGEST_STUB.replace(repr(fake), repr(str(resolver))))
        followups.append_judgments(state, [{"followup": "fail-000002", "concerned": "old-000001",
            "kind": "defect", "rubric": followups.RUBRIC, "judge": "j"}])
        return state, conn

    def name_phase_rows(self, conn):
        return {table: conn.execute(sql).fetchall() for table, sql in {
            **{table: f"SELECT * FROM {table} ORDER BY 1, 2" for table in
               ("context_files", "task_events", "task_mentions", "names", "outcome_unplaced", "outcome_links",
                "outcome_derivations")},
            "task_records": "SELECT task_id, project, parent FROM task_records ORDER BY 1",
            "placements": "SELECT project, worktree, superseded_by FROM sessions WHERE session_id = 'prior'"}.items()}

    def test_cold_judgment_failure_rolls_back_the_entire_name_phase(self):
        state, conn = self.postparse_fixture("fail")
        before = self.name_phase_rows(conn)
        with patch.object(derive, "derive", wraps=derive.derive) as derived:
            report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertEqual(self.name_phase_rows(conn), before)
        self.assertEqual(conn.execute("SELECT project, worktree FROM sessions WHERE session_id = 'agent-ab12'").fetchone(),
                         (None, None))
        self.assertEqual(derived.call_count, 0)
        self.assertNotIn("superseded", report)
        self.assertEqual(conn.execute("SELECT complete FROM index_runs").fetchone()[0], 0)
        batches = [json.loads(line) for line in (self.root / "resolve-calls.jsonl").read_text().splitlines()]
        self.assertEqual(batches, [["fail", "old", "past"]])

    def test_late_outcome_resolution_failure_rolls_back_successful_name_phases(self):
        state, conn = self.postparse_fixture("/uncached/docs/specs/x.md")
        before = self.name_phase_rows(conn)
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertEqual(self.name_phase_rows(conn), before)
        self.assertEqual(conn.execute("SELECT project, worktree FROM sessions WHERE session_id = 'agent-ab12'").fetchone(),
                         (None, None))
        self.assertNotIn("superseded", report)
        self.assertEqual(report["sessions"], {"resolved": 1, "unresolved": 1})
        self.assertEqual(conn.execute("SELECT complete FROM index_runs").fetchone()[0], 0)

    def test_successful_name_phase_combines_judgment_and_stored_prefixes(self):
        state, conn = self.postparse_fixture("")
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        batches = [json.loads(line) for line in (self.root / "resolve-calls.jsonl").read_text().splitlines()]
        self.assertEqual(batches[0], ["fail", "old", "past"])
        self.assertEqual(report["names"]["superseded_tasks"], 1)
        self.assertEqual(conn.execute("SELECT project, worktree FROM sessions WHERE session_id = 'agent-ab12'").fetchone(),
                         ("a", "main"))
        self.assertEqual(conn.execute("SELECT followup, concerned FROM outcome_links").fetchall(),
                         [("a-000003", "a-000001"), ("fail-000002", "a-000001")])
        self.assertEqual(conn.execute("SELECT complete FROM index_runs").fetchone()[0], 1)

    def test_judgment_aliases_map_before_derive_and_later_rows_win(self):
        state = self.names_fixture()
        overrides = self.root / "resolve.json"
        overrides.write_text(json.dumps({"old": {"kind": "prefix", "status": "resolved",
                                                   "prefix": "a", "root": "/d/a"}}))
        self.env["FAKE_RESOLVE"] = str(overrides)
        rows = [{"followup": "old-000002", "concerned": "old-000001", "kind": "none",
                 "rubric": followups.RUBRIC, "judge": "j"},
                {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
                 "rubric": followups.RUBRIC, "judge": "j"}]
        followups.append_judgments(state, rows)
        before = (state / followups.FILE).read_bytes()
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        self.assertEqual(report["names"]["resolved_now"], 3)  # session cwd and two judgment prefixes
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT followup, concerned, kind FROM outcome_links").fetchall(),
                         [("a-000002", "a-000001", "defect")])
        self.assertEqual((state / followups.FILE).read_bytes(), before)

    def test_judgment_resolver_failure_skips_derive_and_marks_run_incomplete(self):
        state = self.names_fixture()
        pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        followups.append_judgments(state, [{"followup": "old-000002", "concerned": "old-000001",
            "kind": "defect", "rubric": followups.RUBRIC, "judge": "j"}])
        before = (state / followups.FILE).read_bytes()
        conn = db.open_index(state); self.addCleanup(conn.close)
        conn.execute("INSERT INTO outcome_unplaced VALUES ('sentinel', 1, 'prior')")
        failing = self.root / "failing_resolve"
        failing.write_text("#!/bin/sh\necho boom >&2\nexit 1\n"); failing.chmod(0o755)
        (self.root / "bin" / "tasks").write_text(INGEST_STUB.replace(
            repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py")), repr(str(failing))))
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        self.assertEqual(conn.execute("SELECT * FROM outcome_unplaced").fetchall(), [("sentinel", 1, "prior")])
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT input FROM names WHERE input = 'old'").fetchall(), [])
        self.assertEqual((state / followups.FILE).read_bytes(), before)

    def names_fixture(self, failing=False):
        self.root, self.env, _ = scratch(self, {"a": "/d/a"})
        project = self.root / "projects" / "a"
        project.mkdir(parents=True)
        (self.root / "cfg" / "tasks" / "projects.toml").write_text(f'[projects]\na = "{project}"\n')
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}, "fail": []}))
        self.env.update(TASK_FIXTURE=str(data), TASK_LOG=str(self.root / "calls.jsonl"))
        (self.root / "bin" / "tasks").write_text(INGEST_STUB)
        claude = self.root / "claude" / "-x" / "s1" / "subagents"
        claude.mkdir(parents=True)
        cwd = str(self.root / "projects" / "a")
        (claude / "agent-ab12.jsonl").write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-09-18T10:00:06.000Z",
            "sessionId": "s1", "agentId": "ab12", "cwd": cwd,
            "entrypoint": "cli", "isSidechain": True, "uuid": "u3",
            "requestId": "req_9", "apiBlockIndex": 0,
            "message": {"role": "assistant", "model": "m",
                        "content": [{"type": "text", "text": "sub"}],
                        "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": 0, "output_tokens": 1}}}) + "\n")
        self.env.update(OBS_CLAUDE_PROJECTS=str(self.root / "claude"),
                        OBS_CODEX_SESSIONS=str(self.root / "codex-missing"))
        if failing:
            script = self.root / "failing_resolve"
            script.write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
            script.chmod(0o755)
            stub = self.root / "bin" / "tasks"
            stub.write_text(INGEST_STUB.replace(
                repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py")), repr(str(script))))
        return self.root / "state"

    def test_run_canonicalizes_before_superseding_and_reports_stderr_warnings(self):
        state = self.names_fixture()
        conn = db.open_index(state); self.addCleanup(conn.close)
        conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                     "VALUES ('claude-code', 'old', 'p', '/x', 10, 100, '')")
        overrides = self.root / "resolve.json"
        overrides.write_text(json.dumps({"old": {"kind": "prefix", "status": "resolved",
                                                  "prefix": "a", "alias": "old", "root": "/d/a"}}))
        self.env["FAKE_RESOLVE"] = str(overrides)
        script = self.root / "warning_resolve"
        script.write_text('#!/bin/sh\necho "resolver warning" >&2\nexec '
                          + str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py") + ' "$@"\n')
        script.chmod(0o755)
        stub = self.root / "bin" / "tasks"
        stub.write_text(INGEST_STUB.replace(
            repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py")), repr(str(script))))
        real = db.supersede_sessions

        def supersede(conn):
            self.assertEqual(conn.execute("SELECT project FROM context_files").fetchall(), [("a",)])
            return real(conn)

        with patch.object(db, "supersede_sessions", supersede):
            report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["prefixes"], {"old": "a"})
        self.assertEqual(report["names"]["rewritten"], {"context_files": 1})
        self.assertGreaterEqual(report["names"]["warnings"], 1)
        self.assertIn("resolver warning", report["names"]["warning_samples"])

    def test_canonicalization_failure_preserves_rows_and_skips_derive(self):
        state = self.names_fixture(failing=True)
        conn = db.open_index(state); self.addCleanup(conn.close)
        conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                     "VALUES ('claude-code', 'old', 'p', '/x', 10, 100, '')")
        before = conn.execute("SELECT * FROM context_files").fetchall()
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        self.assertEqual(conn.execute("SELECT * FROM context_files").fetchall(), before)
        self.assertNotIn("superseded", report)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT complete FROM index_runs").fetchone()[0], 0)

    def test_a_resolver_failure_after_parsing_fails_the_run_loudly(self):
        state = self.names_fixture(failing=True)
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT project, worktree FROM sessions").fetchall(), [(None, None)])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)

    def test_a_resolver_failure_in_the_partial_filter_fails_the_run_loudly(self):
        state = self.names_fixture(failing=True)
        report = pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)

    def test_run_places_unchanged_sessions_with_the_current_resolver_answer(self):
        state = self.names_fixture()
        first = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual((first["names"]["status"], first["names"]["sessions_placed"]), ("ok", 1))
        conn = db.open_index(state); self.addCleanup(conn.close)
        conn.execute("UPDATE sessions SET project = 'stale', worktree = 'old'")
        again = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual((again["files"]["claude-code"]["unchanged"], again["names"]["sessions_placed"]), (1, 1))
        self.assertEqual(conn.execute("SELECT project, worktree FROM sessions").fetchall(), [("a", "main")])
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 1)

    def test_partial_pass_invalidates_credit_without_publishing(self):
        state = self.names_fixture()
        from support.dashboard_fixtures import add_task, add_event
        with contextlib.closing(db.open_index(state)) as conn:
            add_task(conn, "a-000001", "a")
            raw = dict(artifact="impl", round=1, verdict="accept", findings={}, reviewer="human", review_evidence=dict(
                status="bound", author=dict(status="observed"), model_estimate=dict(status="inferred")))
            add_event(conn, "a-000001", 0, 1, "review", detail=json.dumps(raw))
            with patch("obs.collect._attribution.publish", side_effect=AssertionError):
                pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 1000, declarations=DECLARATIONS)
            value, = conn.execute("SELECT detail FROM task_events WHERE kind='review'").fetchone()
            evidence = json.loads(value)["review_evidence"]
            for field in ("author", "model_estimate"):
                self.assertEqual(evidence[field], {"status": "unknown", "reason": "incomplete"})

    def test_partial_filter_indexes_only_the_selected_project_without_marking_others_missing(self):
        state = self.names_fixture()
        path = self.root / "claude" / "-x" / "s1" / "subagents" / "agent-ab12.jsonl"
        other = json.loads(path.read_text())
        other.update(agentId="ab34", cwd=str(self.root / "projects" / "b"), uuid="u4", requestId="req_10")
        path.with_name("agent-ab34.jsonl").write_text(json.dumps(other) + "\n")
        registry = self.root / "cfg" / "tasks" / "projects.toml"
        registry.write_text(registry.read_text() + f'b = "{self.root / "projects" / "b"}"\n')
        pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        report = pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        self.assertEqual((report["files"]["claude-code"]["unchanged"], report["files"]["claude-code"]["missing"]), (1, 0))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT session_id, project FROM sessions ORDER BY session_id").fetchall(),
                         [("agent-ab12", "a"), ("agent-ab34", "b")])
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 0)

    def two_transcripts(self):
        """names_fixture's agent-ab12 plus an unrelated agent-ab34 that sorts after it,
        both in project a, indexed once at 1000."""
        state = self.names_fixture()
        first = self.root / "claude" / "-x" / "s1" / "subagents" / "agent-ab12.jsonl"
        record = json.loads(first.read_text())
        record.update(agentId="ab34", uuid="u4", requestId="req_10")
        second = first.with_name("agent-ab34.jsonl")
        second.write_text(json.dumps(record) + "\n")
        pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        record.update(uuid="u5", requestId="req_11")
        with second.open("a") as handle:
            handle.write(json.dumps(record) + "\n")
        return state, first, second

    def vanishing_after_discovery(self, victim):
        discover = stores.discover

        def racing(*args, **kwargs):
            found = discover(*args, **kwargs)
            if victim.exists():
                victim.unlink()
            return found
        return patch.object(stores, "discover", racing)

    def test_symlinked_transcripts_are_not_indexed_valid_or_dangling(self):
        state = self.names_fixture()
        target = self.root / "claude" / "-x" / "s1" / "subagents" / "agent-ab12.jsonl"
        for session, points_to in (("s2", target), ("s3", target.with_name("agent-gone.jsonl"))):
            link = self.root / "claude" / "-x" / session / "subagents" / target.name
            link.parent.mkdir(parents=True)
            link.symlink_to(points_to)
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        self.assertEqual((report["files"]["claude-code"]["indexed"], report["files"]["claude-code"]["unchanged"]), (1, 0))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT path FROM files").fetchall(), [(str(target),)])

    def test_a_path_vanishing_before_it_is_read_is_marked_missing_and_the_run_continues(self):
        state, first, second = self.two_transcripts()
        with self.vanishing_after_discovery(first):
            report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        counts = report["files"]["claude-code"]
        self.assertEqual((counts["indexed"], counts["unchanged"], counts["missing"], counts["vanished"]),
                         (1, 0, 1, 1))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT path, missing_since_ms FROM files ORDER BY path").fetchall(),
                         [(str(first), 2000), (str(second), None)])

    def test_a_path_vanishing_before_the_project_filter_reads_it_is_marked_missing(self):
        state, first, second = self.two_transcripts()
        with self.vanishing_after_discovery(first):
            report = pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        counts = report["files"]["claude-code"]
        self.assertEqual((counts["indexed"], counts["unchanged"], counts["missing"], counts["vanished"]),
                         (1, 0, 1, 1))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT path, missing_since_ms FROM files ORDER BY path").fetchall(),
                         [(str(first), 2000), (str(second), None)])

    def test_a_path_vanishing_after_the_project_filter_reads_it_is_marked_missing(self):
        state, first, second = self.two_transcripts()
        from obs import decoder
        header = decoder.header

        def racing(*args, **kwargs):
            result = header(*args, **kwargs)
            first.unlink()
            return result
        with patch.object(decoder, "header", racing):
            report = pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "ok")
        counts = report["files"]["claude-code"]
        self.assertEqual((counts["indexed"], counts["unchanged"], counts["missing"], counts["vanished"]),
                         (1, 0, 1, 1))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT path, missing_since_ms FROM files ORDER BY path").fetchall(),
                         [(str(first), 2000), (str(second), None)])

    def test_a_path_vanishing_before_it_was_ever_indexed_is_counted_as_vanished(self):
        state, first, second = self.two_transcripts()
        record = json.loads(first.read_text())
        record.update(agentId="ab56", uuid="u6", requestId="req_12")
        third = first.with_name("agent-ab56.jsonl")
        third.write_text(json.dumps(record) + "\n")
        with self.vanishing_after_discovery(third):
            report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        counts = report["files"]["claude-code"]
        self.assertEqual((counts["indexed"], counts["unchanged"], counts["missing"], counts["vanished"]),
                         (1, 1, 0, 1))
        conn = db.open_index(state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT path FROM files ORDER BY path").fetchall(),
                         [(str(first),), (str(second),)])

    def test_a_missing_file_while_the_project_filter_reads_a_present_path_fails_the_run(self):
        state, first, _ = self.two_transcripts()
        from obs import decoder
        error = FileNotFoundError(2, "No such file or directory", str(first) + ".sidecar")
        with patch.object(decoder, "header", side_effect=error), self.assertRaises(FileNotFoundError):
            pipeline.run(state, self.env, list(stores.HARNESSES), "a", False, 2000, declarations=DECLARATIONS)

    def test_a_missing_file_other_than_a_vanished_transcript_still_fails_the_run(self):
        state, _, second = self.two_transcripts()
        real = pipeline.db.index_file

        def index_file(conn, harness, path, *args, **kwargs):
            if path == second:
                raise FileNotFoundError(2, "No such file or directory", str(path) + ".sidecar")
            return real(conn, harness, path, *args, **kwargs)
        with patch.object(pipeline.db, "index_file", index_file), \
                self.assertRaises(FileNotFoundError):
            pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)

    def test_a_run_with_nothing_vanished_counts_none(self):
        state, _, _ = self.two_transcripts()
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual({harness: counts["vanished"] for harness, counts in report["files"].items()},
                         {h: 0 for h in stores.HARNESSES})

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_transcript_still_fails_the_run(self):
        state, _, second = self.two_transcripts()
        second.chmod(0)
        self.addCleanup(second.chmod, 0o600)
        with self.assertRaises(PermissionError):
            pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)

    def test_outcome_resolution_failure_rolls_back_derivation_and_fails_the_run(self):
        state = self.names_fixture()
        pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
        conn = db.open_index(state); self.addCleanup(conn.close)
        # A review path only outcome placement needs: fail its real resolver subprocess.
        conn.execute("INSERT INTO review_candidates VALUES "
                     "(1, 'claude-code', 'agent-ab12', 1, 10, 'block', 'accept', 'spec', "
                     "'/uncached/docs/specs/x.md', 'P', '{}', 'review-v1')")
        conn.execute("INSERT INTO outcome_unplaced VALUES ('sentinel', 1, 'prior')")
        previous = conn.execute("SELECT * FROM outcome_unplaced").fetchall()
        failing = self.root / "failing_resolve"
        failing.write_text("#!/bin/sh\necho boom >&2\nexit 1\n"); failing.chmod(0o755)
        (self.root / "bin" / "tasks").write_text(INGEST_STUB.replace(
            repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py")), repr(str(failing))))
        report = pipeline.run(state, self.env, list(stores.HARNESSES), None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        self.assertEqual(conn.execute("SELECT complete FROM index_runs ORDER BY started_ms DESC").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT * FROM outcome_unplaced").fetchall(), previous)

    def test_task_ingest_is_incremental_registry_bound_and_retains_missing_rows(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        data_path, log_path = root / "tasks.json", root / "calls.jsonl"
        stub = bin_dir / "tasks"
        stub.write_text(INGEST_STUB)
        stub.chmod(0o755)
        cfg = root / "cfg" / "tasks"
        cfg.mkdir(parents=True)
        project_a, project_b = root / "projects" / "a", root / "projects" / "b"
        project_a.mkdir(parents=True)
        project_b.mkdir(parents=True)
        (cfg / "projects.toml").write_text(
            f'[projects]\na = "{project_a}"\nb = "{project_b}"\n')

        def task(task_id, updated="2026-09-17T10:00:00Z"):
            return {"id": task_id, "title": task_id, "status": "done", "priority": 2,
                    "created": "2026-09-17T09:00:00Z", "updated": updated,
                    "completed": "2026-09-17T10:00:00Z",
                    "notes": [
                        {"at": "2026-09-17T09:00:00Z", "by": "worker", "text": "started",
                         "harness_session": "codex:s1",
                         "harness_session_source": "CODEX_SESSION_ID"},
                        {"at": "2026-09-17T10:00:00Z", "by": "worker", "text": "done",
                         "harness_session": "codex:s1",
                         "harness_session_source": "CODEX_SESSION_ID"},
                    ]}

        records = {item["id"]: item for item in (
            task("a-000001"), task("a-000002"), task("b-000001"), task("b-000002"))}
        records["a-000002"]["parent"] = "a-000001"
        unknown = task("unknown-000001")

        def write_fixture(listed=None, fail=(), warnings=(), raw_list=None):
            listed = list(records.values()) + [unknown] if listed is None else listed
            payload = {"list": listed, "show": records, "fail": list(fail),
                       "warnings": list(warnings)}
            if raw_list is not None:
                payload["raw_list"] = raw_list
            data_path.write_text(json.dumps(payload))

        write_fixture()
        codex_store = root / "codex"
        codex_store.mkdir()
        (codex_store / "s1.jsonl").write_text(json.dumps({
            "timestamp": "2026-09-17T09:00:00.000Z", "type": "session_meta",
            "payload": {"id": "s1", "cwd": str(project_a)},
        }) + "\n")
        env = {"GIT_CONFIG_GLOBAL":"/dev/null", "GIT_CONFIG_NOSYSTEM":"1", "PATH": hq_path(str(bin_dir)), "XDG_CONFIG_HOME": str(root / "cfg"),
               "HOME": str(root), "OBS_CLAUDE_PROJECTS": str(root / "claude-missing"),
               "OBS_CODEX_SESSIONS": str(codex_store),
               "TASK_FIXTURE": str(data_path), "TASK_LOG": str(log_path)}
        state = root / "state"
        second_checkout = root / "other-checkout"
        (second_checkout / "tasks").mkdir(parents=True)
        (second_checkout / "tasks" / "a-000001.md").write_text("altered")
        old_cwd = Path.cwd()
        errors = io.StringIO()
        try:
            os.chdir(second_checkout)
            with contextlib.redirect_stderr(errors):
                first = pipeline.run(state, env, [], None, False, 1000, declarations=DECLARATIONS)["tasks"]
                second = pipeline.run(state, env, [], None, False, 2000, declarations=DECLARATIONS)["tasks"]
                write_fixture([records["a-000001"], records["b-000001"],
                               records["b-000002"], unknown])
                missing = pipeline.run(state, env, [], None, False, 3000, declarations=DECLARATIONS)["tasks"]
                write_fixture()
                back = pipeline.run(state, env, [], None, False, 4000, declarations=DECLARATIONS)["tasks"]
        finally:
            os.chdir(old_cwd)
        lines = errors.getvalue().splitlines()
        self.assertEqual(
            [line for line in lines if not line.startswith("obs index: environment not_configured: ")],
            ["tasks index failed for unknown-000001: unregistered task prefix for unknown-000001"] * 4,
        )
        self.assertEqual(len(lines), 8)
        self.assertEqual(first, {"listed": 5, "reread": 4, "unchanged": 0,
                                 "missing": 0, "failed": 1, "divergent": 0, "held": 0,
                                 "vanished": 0})
        self.assertEqual(second, {"listed": 5, "reread": 0, "unchanged": 4,
                                  "missing": 0, "failed": 1, "divergent": 0, "held": 0,
                                  "vanished": 0})
        conn = db.open_index(state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute(
            "SELECT child_count FROM task_records WHERE task_id = 'a-000001'"
        ).fetchone()[0], 1)
        self.assertEqual(missing, {"listed": 4, "reread": 0, "unchanged": 3,
                                   "missing": 0, "failed": 1, "divergent": 0, "held": 0,
                                   "vanished": 0})
        self.assertEqual(back, {"listed": 5, "reread": 0, "unchanged": 4,
                                "missing": 0, "failed": 1, "divergent": 0, "held": 0,
                                "vanished": 0})
        calls = [json.loads(line) for line in log_path.read_text().splitlines()]
        shows = [call for call in calls if "show" in call["argv"]]
        self.assertEqual(len(shows), 4)
        for call in shows:
            task_id = call["argv"][-1]
            expected_root = project_a if task_id.startswith("a-") else project_b
            self.assertEqual(call["argv"][:2], ["-C", str(expected_root.resolve())])
            self.assertEqual(call["cwd"], str(second_checkout))
        self.assertFalse(any(call["argv"][-1] == unknown["id"] for call in shows))

        records["a-000001"]["updated"] = "2026-09-17T11:00:00Z"
        write_fixture(fail=["a-000001"])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            failed_run = pipeline.run(state, env, list(stores.HARNESSES), None, False, 5000, declarations=DECLARATIONS)
        failed = failed_run["tasks"]
        self.assertEqual(failed_run["files"]["codex"]["indexed"], 1)
        self.assertEqual(failed, {"listed": 5, "reread": 0, "unchanged": 3,
                                  "missing": 0, "failed": 2, "divergent": 0, "held": 0,
                                  "vanished": 0})
        self.assertIn("a-000001", errors.getvalue())
        self.assertIn("show failed", errors.getvalue())
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = 'a-000001'").fetchone()[0], 2)
        conn.execute("UPDATE task_records SET missing_since_ms = 99 WHERE task_id = 'a-000002'")
        before = dict(conn.execute("SELECT task_id, missing_since_ms FROM task_records"))
        before_b = conn.execute(
            "SELECT task_id, updated_ms, checkout, missing_since_ms FROM task_records "
            "WHERE project = 'b' ORDER BY task_id").fetchall()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            no_tasks_run = pipeline.run(state, {**env, "PATH": hq_path("")}, list(stores.HARNESSES),
                                      None, False, 6000, declarations=DECLARATIONS)
        no_tasks = no_tasks_run["tasks"]
        self.assertEqual(no_tasks_run["files"]["codex"]["unchanged"], 1)
        self.assertEqual(no_tasks, {"listed": 0, "reread": 0, "unchanged": 0,
                                    "missing": 0, "failed": 1, "divergent": 0, "held": 0,
                                    "vanished": 0})
        self.assertIn("tasks index failed", errors.getvalue())
        after = dict(conn.execute("SELECT task_id, missing_since_ms FROM task_records"))
        self.assertEqual(after, before)

        records["a-000001"]["updated"] = "2026-09-17T10:00:00Z"
        write_fixture([records["a-000001"], records["a-000002"]],
                      warnings=[f"project b at {project_b} is unreachable"])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            warned_run = pipeline.run(state, env, list(stores.HARNESSES), None, False, 7000, declarations=DECLARATIONS)
        self.assertEqual(warned_run["files"]["codex"]["unchanged"], 1)
        # failed_run cleared a-000001's copies digest on show failure so recovery rereads it even
        # when updated reverts, while a-000002 stays unchanged.
        self.assertEqual(warned_run["tasks"], {"listed": 2, "reread": 1, "unchanged": 1,
                                               "missing": 1, "failed": 1, "divergent": 0,
                                               "held": 2, "vanished": 0})
        self.assertIn(f"tasks index failed for b: project b at {project_b} is unreachable",
                      errors.getvalue())
        self.assertEqual(conn.execute(
            "SELECT task_id, updated_ms, checkout, missing_since_ms FROM task_records "
            "WHERE project = 'b' ORDER BY task_id").fetchall(), before_b)

        write_fixture(raw_list="[]")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            non_object_run = pipeline.run(state, env, list(stores.HARNESSES), None, False, 8000, declarations=DECLARATIONS)
        self.assertEqual(non_object_run["files"]["codex"]["unchanged"], 1)
        self.assertEqual(non_object_run["tasks"], {"listed": 0, "reread": 0, "unchanged": 0,
                                                   "missing": 0, "failed": 1, "divergent": 0,
                                                   "held": 0, "vanished": 0})
        self.assertIn("tasks index failed", errors.getvalue())
        self.assertIn("non-object", errors.getvalue())
        self.assertEqual(dict(conn.execute("SELECT task_id, missing_since_ms FROM task_records")),
                         before)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)

    def test_cli_reports_unowned_injections_for_unchanged_transcript(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = root / "codex"
        store.mkdir()
        for session_id in ("s1", "s2"):
            (store / f"{session_id}.jsonl").write_text(json.dumps({
                "timestamp": "2026-09-18T10:00:00.000Z", "type": "session_meta", "payload": {
                    "id": session_id, "base_instructions": {"text": "instructions"},
                },
            }) + "\n")
        env = {"GIT_CONFIG_GLOBAL":"/dev/null", "GIT_CONFIG_NOSYSTEM":"1", "PATH":os.environ["PATH"], "HOME": str(root), "XDG_CONFIG_HOME": str(root / "cfg"),
               "OBS_CODEX_SESSIONS": str(store)}
        command = [sys.executable, "bin/obs", "--state-dir", str(root / "state"),
                   "index", "--harness", "codex"]
        for unchanged in (0, 2):
            result = subprocess.run(command + ["--json"], env=env, text=True,
                                    capture_output=True, check=True)
            counts = json.loads(result.stdout)["files"]["codex"]
            self.assertEqual(counts.get("unowned_injections"), 2)
            self.assertEqual(counts["unchanged"], unchanged)
        result = subprocess.run(command, env=env, text=True, capture_output=True, check=True)
        lines = result.stdout.splitlines()
        coverage = dict(zip(lines[0].split(), lines[1].split()))
        self.assertEqual(int(coverage["gaps"]), 4)  # two missing usage, two unowned
        self.assertIn("codex_duplicate_threads=0", result.stdout)

    def test_run_reports_coverage_and_unresolved(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        claude = root / "claude" / "-x"
        claude.mkdir(parents=True)
        (claude / "s1" / "subagents").mkdir(parents=True)
        (claude / "s1" / "subagents" / "agent-ab12.jsonl").write_text(
            json.dumps({
                "type": "assistant", "timestamp": "2026-09-18T10:00:06.000Z",
                "sessionId": "s1", "agentId": "ab12", "cwd": "/checkout",
                "entrypoint": "cli", "isSidechain": True, "uuid": "u3",
                "requestId": "req_9", "apiBlockIndex": 0,
                "message": {
                    "role": "assistant", "model": "m",
                    "content": [{"type": "text", "text": "sub"}],
                    "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0, "output_tokens": 1},
                },
            }) + "\n"
        )
        (claude / "s1.jsonl").write_text(
            json.dumps({
                "type": "user", "timestamp": "2026-09-18T10:00:00.000Z",
                "sessionId": "s1", "cwd": "/checkout", "entrypoint": "cli",
                "isSidechain": False, "uuid": "u1",
                "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            }) + "\n" + json.dumps({
                "type": "assistant", "timestamp": "2026-09-18T10:00:05.000Z",
                "sessionId": "s1", "cwd": "/checkout", "entrypoint": "cli",
                "isSidechain": False, "uuid": "u2", "requestId": "req_1",
                "apiBlockIndex": 0, "effort": "high",
                "message": {
                    "role": "assistant", "model": "m",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0, "output_tokens": 1},
                },
            }) + "\n"
        )
        (root / "cfg" / "tasks").mkdir(parents=True)
        (root / "cfg" / "tasks" / "projects.toml").write_text(
            '[projects]\ndemo = "/checkout"\n')
        env = {
            "XDG_CONFIG_HOME": str(root / "cfg"),
            "OBS_CLAUDE_PROJECTS": str(root / "claude"),
            "OBS_CODEX_SESSIONS": str(root / "codex-missing"),
            "HOME": str(root),
        }
        _, resolver_env, _ = scratch(self, {"demo": "/checkout"})
        env.update(resolver_env)
        data = Path(env["HOME"]) / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}}))
        env.update(TASK_FIXTURE=str(data), TASK_LOG=str(data.with_name("calls.jsonl")))
        (Path(env["HOME"]) / "bin" / "tasks").write_text(INGEST_STUB)
        report = pipeline.run(root / "state", env, ["claude-code", "codex"], None,
                            False, 1000, declarations=DECLARATIONS)
        self.assertEqual(report["files"]["claude-code"]["indexed"], 2)
        self.assertEqual(report["files"]["codex"]["indexed"], 0)
        self.assertEqual(report["sessions"]["resolved"], 2)
        self.assertEqual(report["outcomes"],
                         {"series": 0, "rounds": 0, "unplaced": 0, "disagreements": 0, "tasks": 0,
                      "links": 0})
        with contextlib.closing(db.open_index(root / "state")) as conn:
            sub = conn.execute(
                "SELECT session_id, parent_session, subagent FROM sessions WHERE subagent = 1"
            ).fetchone()
        self.assertEqual(tuple(sub), ("agent-ab12", "s1", 1))
        self.assertEqual({key: report["files"]["claude-code"][key] for key in
                          ("effort_known", "effort_unknown", "history_without_effort")},
                         {"effort_known": 1, "effort_unknown": 1, "history_without_effort": 0})
        again = pipeline.run(root / "state", env, ["claude-code"], None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual(again["files"]["claude-code"]["unchanged"], 2)
        with patch.object(db, "_SHARED_EXTRACTORS", "clear-v0"):
            upgraded = pipeline.run(root / "state", env, ["claude-code"], None, False, 3000, declarations=DECLARATIONS)
        self.assertEqual((upgraded["files"]["claude-code"]["unchanged"],
                          upgraded["files"]["claude-code"]["indexed"]), (0, 2))


class StoreRootsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {'PATH':hq_path(os.environ['PATH']), 'HOME':str(self.root),
                    'XDG_CONFIG_HOME':str(self.root/'config'),
                    'GIT_CONFIG_GLOBAL':'/dev/null', 'GIT_CONFIG_NOSYSTEM':'1'}

    def test_decoded_overrides_do_not_discover_default_home_population(self):
        from obs import decoder
        env = {**self.env, 'OBS_CLAUDE_PROJECTS':str(self.root/'chosen'),
               'OBS_AGY_BRAIN':str(self.root/'chosen-brain'),
               'OBS_PI_SESSIONS':str(self.root/'chosen-pi')}
        with patch.object(decoder, 'discover', return_value=[]) as discover:
            self.assertEqual(stores.discover(env, stores.CHECKOUT, harnesses=stores.HARNESSES), [])
        discover.assert_called_once_with(env, stores.CHECKOUT, roots=[
            {'harness':'claude-code', 'path':env['OBS_CLAUDE_PROJECTS']},
            *[{'harness':'codex', 'path':str(root)} for root in
              stores.store_roots(env, harnesses=['codex'])['codex']],
            {'harness':'agy', 'path':env['OBS_AGY_BRAIN']},
            {'harness':'pi', 'path':env['OBS_PI_SESSIONS']}], harnesses=stores.HARNESSES, since_ms=None)

    def test_single_selected_decoded_override_skips_default_home_discovery(self):
        from obs import decoder
        for harness, key in (('claude-code', 'OBS_CLAUDE_PROJECTS'), ('agy', 'OBS_AGY_BRAIN'),
                             ('pi', 'OBS_PI_SESSIONS')):
            env = {**self.env, 'PATH': '', key: str(self.root / 'chosen')}
            with self.subTest(harness=harness), patch.object(decoder, 'discover', return_value=[]) as discover:
                self.assertEqual(stores.discover(env, stores.CHECKOUT, harnesses=[harness]), [])
            self.assertEqual(discover.call_count, 1)
            self.assertTrue(all('home' not in call.kwargs for call in discover.call_args_list))
            self.assertEqual(discover.call_args_list[0].kwargs['roots'], [{'harness': harness, 'path': env[key]}])

    def test_codex_override_replaces_only_its_discovery_population(self):
        from obs import decoder
        env = {**self.env, 'OBS_CODEX_SESSIONS':str(self.root/'chosen-codex')}
        with patch.object(decoder, 'discover', return_value=[]) as discover:
            self.assertEqual(stores.discover(env, stores.CHECKOUT), [])
        roots = discover.call_args.kwargs['roots']
        self.assertEqual([r['path'] for r in roots if r['harness']=='codex'],[env['OBS_CODEX_SESSIONS']])
        self.assertEqual([r['path'] for r in roots if r['harness']=='claude-code'],
                         [str(p) for p in stores.store_roots(self.env)['claude-code']])

    def test_discovered_roots_are_used_without_rereading_the_registry(self):
        rows = [{'object': 'root', 'harness': 'codex', 'path': str(self.root/'listed')}]
        env = {"HOME": str(self.root), "PATH": ""}
        self.assertEqual(stores.store_roots(env, discovered=rows, harnesses=('codex',))['codex'],
                         [self.root/'listed'])

    def test_decoder_enumeration_skips_symlinks(self):
        rollout = self.root/'.codex/sessions/2026/11/19/rollout-a.jsonl'
        rollout.parent.mkdir(parents=True)
        rollout.write_text('{}\n')
        (rollout.parent/'linked.jsonl').symlink_to(rollout)
        discovered = stores.discover(self.env, stores.CHECKOUT, harnesses=('codex',))
        self.assertEqual(list(stores.discovered_files(discovered)), [rollout])

    def test_codex_defaults_cover_sessions_and_archives_in_both_homes(self):
        self.assertEqual(stores.store_roots(self.env)['codex'],
                         [self.root/'.codex/sessions', self.root/'.codex/archived_sessions',
                          self.root/'.codex-work/sessions', self.root/'.codex-work/archived_sessions'])

    def test_a_single_codex_override_replaces_every_default(self):
        env = {**self.env, 'OBS_CODEX_SESSIONS':str(self.root/'o')}
        self.assertEqual(stores.store_roots(env)['codex'], [self.root/'o'])

    def test_a_codex_path_list_override_replaces_every_default(self):
        env = {**self.env, 'OBS_CODEX_SESSIONS':os.pathsep.join(str(self.root/p) for p in ('a','b'))}
        self.assertEqual(stores.store_roots(env)['codex'], [self.root/'a', self.root/'b'])


class CodexDuplicateThreadTests(unittest.TestCase):
    def run_codex(self, layout):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for relative, thread in layout:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "timestamp": "2026-09-18T10:00:00.000Z", "type": "session_meta",
                "payload": {"id": thread, "cwd": "/checkout"},
            }) + "\n")
        _, env, _ = scratch(self, {"demo": "/checkout"})
        data = root / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}}))
        env.update(OBS_CLAUDE_PROJECTS=str(root / "claude-missing"),
                   OBS_CODEX_SESSIONS=os.pathsep.join(
                       [str(root / "sessions"), str(root / "archived_sessions")]),
                   TASK_FIXTURE=str(data), TASK_LOG=str(root / "calls.jsonl"))
        (Path(env["HOME"]) / "bin" / "tasks").write_text(INGEST_STUB)
        self.root, self.env = root, env
        report = pipeline.run(root / "state", env, ["codex"], None, False, 1000, declarations=DECLARATIONS)
        conn = db.open_index(root / "state")
        self.addCleanup(conn.close)
        return report, conn

    def test_an_archived_copy_is_a_second_file_row_and_counts_once(self):
        report, conn = self.run_codex([("sessions/2026/09/18/rollout-t1.jsonl", "t1"),
                                       ("archived_sessions/rollout-t1.jsonl", "t1")])
        rows = conn.execute("SELECT path, missing_since_ms FROM files WHERE harness = 'codex'").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual([missing for _, missing in rows], [None, None])
        self.assertEqual(report["files"]["codex"]["duplicate_threads"], 1)

    def test_distinct_threads_across_roots_count_zero(self):
        report, _ = self.run_codex([("sessions/2026/09/18/rollout-t1.jsonl", "t1"),
                                    ("archived_sessions/rollout-t2.jsonl", "t2")])
        self.assertEqual(report["files"]["codex"]["indexed"], 2)
        self.assertEqual(report["files"]["codex"]["duplicate_threads"], 0)
        self.assertEqual((report["files"]["codex"]["prefix_changed"],
                          report["files"]["codex"]["unstable"]), (0, 0))

    def test_prefix_changed_and_unstable_counts_accumulate_across_files(self):
        _, conn = self.run_codex([("sessions/2026/09/18/rollout-t1.jsonl", "t1"),
                                  ("archived_sessions/rollout-t2.jsonl", "t2")])
        paths = [Path(row[0]) for row in conn.execute("SELECT path FROM files ORDER BY path")]
        for index_, path in enumerate(paths, start=1):
            with open(path, "r+", encoding="utf-8") as handle:
                handle.seek(0)
                handle.write(json.dumps({
                    "timestamp": "2026-09-18T10:00:01.000Z", "type": "session_meta",
                    "payload": {"id": f"rewritten-{index_}", "cwd": "/checkout"},
                }) + "\n" + json.dumps({
                    "timestamp": "2026-09-18T10:00:02.000Z", "type": "token_usage_record",
                    "payload": {"response_id": f"r-{index_}", "usage": {"input_tokens": 5}},
                }) + "\n")
        with patch.object(db, "_stable", return_value=False):
            report = pipeline.run(self.root / "state", self.env, ["codex"], None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual((report["files"]["codex"]["prefix_changed"],
                          report["files"]["codex"]["unstable"]), (2, 2))


class EvidenceVersionTests(unittest.TestCase):
    """An upgraded index re-reads unchanged tasks and ends equal to a fresh one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        bin_dir = self.root / "bin"; bin_dir.mkdir()
        (bin_dir / "tasks").write_text(INGEST_STUB); (bin_dir / "tasks").chmod(0o755)
        project = self.root / "projects" / "a"; project.mkdir(parents=True)
        cfg = self.root / "cfg" / "tasks"; cfg.mkdir(parents=True)
        (cfg / "projects.toml").write_text(f'[projects]\na = "{project}"\n')
        task = {"id": "a-000001", "title": "t", "status": "doing", "priority": 2,
                "created": "2026-09-17T09:00:00Z", "updated": "2026-09-17T10:00:00Z",
                "spec": "docs/specs/x-design.md", "lane": True, "source": "b-00000f", "body": "Follows b-00000f.",
                "depends": ["b-000001"],
                "notes": [{"at": "2026-09-17T09:00:00Z", "by": "add", "text": "created",
                           "harness_session": "codex:reporter", "harness_session_source": "CODEX_THREAD_ID",
                           "origin": "agent"},
                          {"at": "2026-09-17T10:00:00Z", "by": "w",
                           "text": "review: spec round 1 — verdict: revise; findings: P1 1; reviewer: human"},
                          {"at": "2026-09-17T11:00:00Z", "by": "w", "text": "done"}]}
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [task], "show": {"a-000001": task}, "fail": []}))
        self.env = {"PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
                    "XDG_CONFIG_HOME": str(self.root / "cfg"), "XDG_STATE_HOME": str(self.root / "state"),
                    "HOME": str(self.root), "USER": "fixture", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1", "TASK_FIXTURE": str(data),
                    "TASK_LOG": str(self.root / "calls.jsonl")}

    def rows(self, state):
        conn = db.open_index(state)
        try:
            return (conn.execute("SELECT task_id, spec, plan, evidence_version, root_status, depends, source, lane FROM task_records").fetchall(),
                    conn.execute("SELECT task_id, note_index, kind, state, detail, session_key FROM task_events").fetchall(),
                    conn.execute("SELECT task_id, mentioned, field FROM task_mentions ORDER BY 1, 2, 3").fetchall())
        finally:
            conn.close()

    def run_index(self, state, now):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            report = pipeline.run(state, self.env, [], None, False, now, declarations=DECLARATIONS)
        self.assertIn("unstamped_transition (task:a-000001:note:2)", errors.getvalue())
        return report

    def test_upgraded_index_equals_fresh(self):
        fresh, upgraded = self.root / "fresh", self.root / "upgraded"
        self.run_index(fresh, 1000)
        self.run_index(upgraded, 1000)
        conn = db.open_index(upgraded)
        conn.execute("UPDATE task_records SET spec = NULL, evidence_version = 7, source = NULL, lane = 0, "
                     "root_status = NULL, depends = '[]'")
        conn.execute("UPDATE task_events SET kind = 'note', state = NULL, detail = NULL, session_key = NULL")
        conn.execute("DELETE FROM task_mentions")
        conn.close()
        report = self.run_index(upgraded, 2000)
        self.assertEqual(report["tasks"]["reread"], 1)
        self.assertEqual(self.rows(upgraded), self.rows(fresh))
        self.assertIn(("a-000001", 2, "close", "done", None, None), self.rows(fresh)[1])
        self.assertIn(("a-000001", 0, "occurrence", "created", '{"origin": "agent"}', "codex:reporter"),
                      self.rows(upgraded)[1])
        self.assertEqual(self.rows(fresh)[0][0][-2:], ("b-00000f", 1))
        self.assertEqual(self.rows(fresh)[2], [("a-000001", "b-00000f", "body"), ("a-000001", "b-00000f", "source")])

    def test_an_index_at_mains_schema_nine_rereads_every_task(self):
        # Main's schema-9 task_records lack `evidence_version`; a record whose copy has not
        # changed is still re-read, by the version alone, and ends equal to a fresh one.
        fresh = self.root / "fresh"
        self.run_index(fresh, 1000)
        conn = db.open_index(fresh)
        main_columns = ("project", "task_id", "status", "title", "parent", "process", "size",
                        "complexity", "created_ms", "started_ms", "completed_ms", "updated_ms",
                        "child_count", "indexed_at_ms", "missing_since_ms", "checkout",
                        "divergent", "copies")
        record = conn.execute(f"SELECT {', '.join(main_columns)} FROM task_records").fetchone()
        conn.close()
        old = schema9_main.create(self.root / "main9")
        self.assertEqual(tuple(row[1] for row in old.execute("PRAGMA table_info(task_records)")),
                         main_columns)
        old.execute(f"INSERT INTO task_records ({', '.join(main_columns)}) "
                    f"VALUES ({', '.join('?' for _ in main_columns)})", record)
        old.execute("INSERT INTO task_events VALUES ('a-000001', 0, 1, 'note', NULL, NULL, NULL, 'claimed')")
        old.close()
        report = self.run_index(self.root / "main9", 2000)
        self.assertEqual((report["tasks"]["reread"], report["tasks"]["unchanged"]), (1, 0))
        self.assertEqual(self.rows(self.root / "main9"), self.rows(fresh))

    def test_a_recurrence_completed_between_listing_and_show_is_indexed_from_the_show(self):
        # The run lists every task first and shows each later; an occurrence completed in
        # between leaves the listing a cycle behind. The show's own periodic block is the
        # record that is stored, and the run does not fail.
        data = json.loads((self.root / "tasks.json").read_text())
        shown = {**data["show"]["a-000001"], "status": "done", "every": "14d",
                 "last_done": "2026-10-08T17:20:00Z"}
        listed = {**shown, "periodic": {"every": "14d", "last_done": "2026-09-24T17:20:00Z",
                                        "due": "2026-10-08T17:20:00Z", "due_now": True}}
        del listed["every"], listed["last_done"]
        data.update({"list": [listed], "show": {"a-000001": shown},
                     "periodic": {"a-000001": {"every": "14d", "last_done": "2026-10-08T17:20:00Z",
                                               "due": "2026-10-22T17:20:00Z", "due_now": True}}})
        (self.root / "tasks.json").write_text(json.dumps(data))
        state = self.root / "state"
        report = self.run_index(state, 1000)
        self.assertEqual((report["tasks"]["failed"], report["tasks"]["reread"]), (0, 1))
        conn = db.open_index(state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute(
            "SELECT every, last_done_ms, due_ms FROM task_records").fetchall(),
            [("14d", 1791480000000, 1792689600000)])

    def test_the_index_run_folds_in_the_private_judgments(self):
        state = self.root / "state"    # created private by the first append
        row = {"followup": "a-000001", "concerned": "b-00000f", "kind": "extension",
               "rubric": followups.RUBRIC, "judge": "claude-code/claude-opus-5-5"}
        followups.append_judgments(state, [row])
        seen, real = [], derive.derive

        def fake_derive(conn, place, now_ms, judgments):
            seen.append(judgments)
            return real(conn, place, now_ms, judgments)

        with patch.object(derive, "derive", fake_derive):
            self.run_index(state, 1000)
        self.assertEqual(seen, [[row]])


TASKS_STUB = """#!/usr/bin/python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ["resolve", "--stdin"]:
    os.execv(FAKE_RESOLVE_PATH, [FAKE_RESOLVE_PATH, "resolve", "--stdin"])
if sys.argv[1:] == ["projects"]:
    os.execv(FAKE_PROJECTS_PATH, [FAKE_PROJECTS_PATH, "projects"])
data = json.loads(Path(os.environ["TASK_FIXTURE"]).read_text())
args = sys.argv[1:]
checkout = args[args.index("-C") + 1] if "-C" in args else data["root"]
if checkout != data["root"] and not (Path(checkout) / ".git").exists():
    detail = ("io: No such file or directory (os error 2)" if not Path(checkout).exists() else
              f"io: git rev-parse in {checkout} failed (exit status: 128): fatal: not a git repository")
    print(json.dumps({"error": {"detail": detail, "kind": "io"}}), file=sys.stderr)
    raise SystemExit(1)
if checkout in data.get("broken", []) or ("show" in args and checkout in data.get("broken_show", [])):
    print("listing failed", file=sys.stderr)
    raise SystemExit(1)
if checkout in data.get("no_project", []):
    print(json.dumps({"error": {"detail": f"no tasks/.config.toml found above {checkout}",
                                "kind": "no_project"}}), file=sys.stderr)
    raise SystemExit(1)
copies = data["copies"].get(checkout, {})
if "list" in args:
    print(json.dumps({"tasks": list(copies.values()), "warnings": []}))
elif "show" in args:
    task = {key: value for key, value in copies[args[-1]].items() if key != "periodic"}
    shown = {"task": task, "children": [], "warnings": []}
    if "periodic" in copies[args[-1]]:
        shown["periodic"] = copies[args[-1]]["periodic"]
    print(json.dumps(shown))
else:
    raise SystemExit(2)
""".replace("FAKE_RESOLVE_PATH", repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py"))) \
    .replace("FAKE_PROJECTS_PATH", repr(str(Path(__file__).resolve().parents[1] / "support" / "fake_tasks_projects.py")))


class WorktreeTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "tasks").write_text(TASKS_STUB)
        (bin_dir / "tasks").chmod(0o755)
        self.fixture = root / "tasks.json"
        self.main, self.wt = (root / "a").resolve(), (root / "a-wt").resolve()
        self.main.mkdir()
        self.wt.mkdir()
        (self.wt / ".git").write_text("gitdir: elsewhere\n")
        cfg = root / "cfg" / "tasks"
        cfg.mkdir(parents=True)
        (cfg / "projects.toml").write_text(f'[projects]\na = "{self.main}"\n')
        self.env = {"PATH": str(bin_dir), "XDG_CONFIG_HOME": str(root / "cfg"),
                    "HOME": str(root), "TASK_FIXTURE": str(self.fixture)}
        self.conn = db.open_index(root / "state")
        self.addCleanup(self.conn.close)

    def task(self, task_id, updated, *texts):
        return {"id": task_id, "title": task_id, "status": "todo", "priority": 2,
                "created": "2026-09-17T09:00:00Z", "updated": updated,
                "notes": [{"at": f"2026-09-17T10:0{i}:00Z", "by": "w", "text": text,
                           "harness_session": "codex:s1",
                           "harness_session_source": "CODEX_SESSION_ID"}
                          for i, text in enumerate(texts)]}

    def write(self, main, worktree, broken=(), no_project=(), broken_show=()):
        self.fixture.write_text(json.dumps({
            "root": str(self.main), "broken": [str(path) for path in broken],
            "broken_show": [str(path) for path in broken_show],
            "no_project": [str(path) for path in no_project],
            "copies": {str(self.main): {t["id"]: t for t in main},
                       str(self.wt): {t["id"]: t for t in worktree}}}))

    def index(self, now, checkouts=None):
        return pipeline._index_tasks(self.conn, self.env, now,
                                   checkouts or {"a": [self.main, self.wt]})

    def row(self, task_id):
        return self.conn.execute("SELECT checkout, divergent, missing_since_ms FROM task_records "
                                 "WHERE task_id = ?", (task_id,)).fetchone()

    def layout(self, **fields):
        """`tasks projects` answers project a with these fields in place of in-tree's."""
        path = self.fixture.with_name("projects.json")
        path.write_text(json.dumps({"a": fields}))
        self.env["FAKE_PROJECTS"] = str(path)

    def records(self, task_id, data):
        home = self.fixture.with_name("records") / "a"
        (home / "tasks").mkdir(parents=True, exist_ok=True)
        (home / "tasks" / f"{task_id}.md").write_text(data)
        return home

    def test_a_detached_or_linked_project_reads_one_copy_from_the_root(self):
        for n, kind in enumerate(("detached", "linked"), start=1):
            with self.subTest(kind=kind):
                self.layout(kind=kind, records=str(self.records(f"a-00000{n}", "record")))
                self.write([self.task(f"a-00000{n}", "2026-09-17T10:00:00Z", "n0")],
                           [self.task(f"a-00000{n}", "2026-09-17T11:00:00Z", "n0", "n1"),
                            self.task("a-00000f", "2026-09-17T11:00:00Z", "n0")])
                counts = self.index(1000 * n)
                self.assertEqual((counts["listed"], counts["divergent"]), (1, 0))
                self.assertEqual(self.row(f"a-00000{n}"), (str(self.main), None, None))
                self.assertIsNone(self.row("a-00000f"))

    def test_an_in_tree_or_unknown_kind_still_reads_worktree_copies(self):
        for n, kind in enumerate(("in-tree", None), start=1):
            with self.subTest(kind=kind):
                self.layout(kind=kind, records=str(self.main))
                self.write([self.task(f"a-00000{n}", "2026-09-17T10:00:00Z", "n0")],
                           [self.task(f"a-00000{n}", "2026-09-17T11:00:00Z", "n0", "n1")])
                self.index(1000 * n)
                self.assertEqual(self.row(f"a-00000{n}"), (str(self.wt), None, None))

    def test_a_detached_record_is_compared_by_its_bytes_under_records(self):
        home = self.records("a-000001", "v1")
        self.layout(kind="detached", records=str(home))
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")], [])
        self.assertEqual(self.index(1000)["reread"], 1)
        self.assertEqual(self.index(2000)["unchanged"], 1)
        self.records("a-000001", "v2, same updated")
        self.assertEqual(self.index(3000)["reread"], 1)

    def test_a_failed_projects_read_fails_the_task_index(self):
        self.env["FAKE_PROJECTS"] = str(self.fixture.with_name("absent.json"))
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")], [])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual((counts["failed"], counts["reread"]), (1, 0))
        self.assertIn("tasks index failed", errors.getvalue())

    def test_a_registered_prefix_tasks_projects_omits_fails_the_task_index(self):
        self.layout(prefix="b")
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")], [])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual((counts["failed"], counts["reread"]), (1, 0))
        self.assertIn("tasks projects omits a", errors.getvalue())

    def test_a_recurrence_started_in_a_worktree_is_not_missed(self):
        # The root copy is still `done` with its due time passed; the newer worktree copy
        # holds the started occurrence, which the tasks CLI gives no due time.
        due = {"every": "14d", "last_done": "2026-08-01T10:00:00Z", "due": "2026-08-15T10:00:00Z",
               "due_now": True}
        def recurring(task_id, updated, status, periodic, *notes):
            task = self.task(task_id, updated, *notes)
            task.update(status=status, every="14d", last_done="2026-08-01T10:00:00Z", periodic=periodic)
            return task
        started = {key: value for key, value in due.items() if key != "due"} | {"due_now": False}
        self.write([recurring("a-000001", "2026-09-17T10:00:00Z", "done", due, "n0"),
                    recurring("a-000002", "2026-09-17T10:00:00Z", "done", due, "n0")],
                   [recurring("a-000001", "2026-09-17T11:00:00Z", "doing", started, "n0", "started")])
        self.index(1000)
        self.assertEqual(self.conn.execute(
            "SELECT task_id, checkout, status, due_ms IS NULL FROM task_records ORDER BY task_id").fetchall(),
            [("a-000001", str(self.wt), "doing", 1), ("a-000002", str(self.main), "done", 0)])
        self.assertEqual([row["task_id"] for row in
                          runner.run_view(self.conn, "recurrences", now_ms=1_792_800_000_000)["rows"]],
                         ["a-000002"])

    def test_worktree_only_task_is_indexed_from_its_worktree(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
        counts = self.index(1000)
        self.assertEqual(counts, {"listed": 1, "reread": 1, "unchanged": 0, "missing": 0,
                                  "failed": 0, "divergent": 0, "held": 0, "vanished": 0})
        self.assertEqual(self.row("a-000001"), (str(self.wt), None, None))
        self.assertEqual(self.index(2000)["unchanged"], 1)

    def test_main_status_survives_a_strictly_ahead_done_worktree(self):
        for n, status in enumerate(("doing", "todo"), 1):
            with self.subTest(status=status):
                task_id = f"a-00000{n}"
                main = self.task(task_id, "2026-09-17T10:00:00Z", "n0")
                main["status"] = status
                branch = self.task(task_id, "2026-09-17T11:00:00Z", "n0", "n1")
                branch["status"] = "done"
                branch["depends"] = ["b-000001"]
                self.write([main], [branch])
                self.index(n * 1000)
                self.assertEqual(self.conn.execute(
                    "SELECT status, root_status, depends, divergent FROM task_records WHERE task_id = ?",
                    (task_id,)).fetchone(), ("done", status, '["b-000001"]', None))
                main.update(status="done", updated="2026-09-17T10:30:00Z")
                self.write([main], [branch])
                self.index(n * 1000 + 1)
                self.assertEqual(self.conn.execute(
                    "SELECT root_status FROM task_records WHERE task_id = ?", (task_id,)).fetchone(),
                    ("done",))

    def test_worktree_only_record_has_unknown_main_status(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "n0")])
        self.index(1000)
        self.assertEqual(self.conn.execute(
            "SELECT root_status, depends FROM task_records").fetchall(), [(None, "[]")])

    def test_newest_copy_wins_and_ties_go_to_the_root(self):
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0"),
                    self.task("a-000002", "2026-09-17T10:00:00Z", "n0")],
                   [self.task("a-000001", "2026-09-17T11:00:00Z", "n0", "n1"),
                    self.task("a-000002", "2026-09-17T10:00:00Z", "n0")])
        self.index(1000)
        self.assertEqual(self.row("a-000001"), (str(self.wt), None, None))
        self.assertEqual(self.row("a-000002"), (str(self.main), None, None))

    def test_a_note_missing_from_the_chosen_copy_is_divergence(self):
        self.write([self.task("a-000001", "2026-09-17T11:00:00Z", "n0", "main only")],
                   [self.task("a-000001", "2026-09-17T10:00:00Z", "n0", "worktree only")])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual(counts["divergent"], 1)
        self.assertEqual(self.row("a-000001"), (str(self.main), json.dumps([str(self.wt)]), None))
        self.assertIn("divergent_copies", errors.getvalue())

    def test_equal_timestamps_are_still_compared_unless_the_files_match(self):
        self.write([self.task("a-000003", "2026-09-17T10:00:00Z", "n0", "main only"),
                    self.task("a-000004", "2026-09-17T10:00:00Z", "n0", "main only")],
                   [self.task("a-000003", "2026-09-17T10:00:00Z", "n0", "worktree only"),
                    self.task("a-000004", "2026-09-17T10:00:00Z", "n0", "worktree only")])
        for checkout in (self.main, self.wt):
            (checkout / "tasks").mkdir()
            (checkout / "tasks" / "a-000004.md").write_text("same bytes in both copies")
        with contextlib.redirect_stderr(io.StringIO()):
            self.index(1000)
        self.assertEqual(self.row("a-000003"), (str(self.main), json.dumps([str(self.wt)]), None))
        self.assertEqual(self.row("a-000004"), (str(self.main), None, None))

    def test_a_competing_copy_that_appears_later_reruns_the_comparison(self):
        self.write([self.task("a-000005", "2026-09-17T10:00:00Z", "n0", "main only")], [])
        self.index(1000, {"a": [self.main]})
        self.write([self.task("a-000005", "2026-09-17T10:00:00Z", "n0", "main only")],
                   [self.task("a-000005", "2026-09-17T10:00:00Z", "n0", "worktree only")])
        with contextlib.redirect_stderr(io.StringIO()):
            counts = self.index(2000)
        self.assertEqual((counts["reread"], counts["divergent"]), (1, 1))
        self.assertEqual(self.row("a-000005"), (str(self.main), json.dumps([str(self.wt)]), None))
        self.assertEqual(self.index(3000)["unchanged"], 1)

    def test_removed_worktree_leaves_the_record_missing_with_its_rows(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
        self.index(1000)
        self.write([], [])
        counts = self.index(2000, {"a": [self.main]})
        self.assertEqual(counts["missing"], 1)
        self.assertEqual(self.row("a-000001"), (str(self.wt), None, 2000))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = 'a-000001'").fetchone()[0], 1)

    def removing_at_listing(self, remove, before=False):
        """Remove the worktree as its listing is read (by default right after), as a
        merge's cleanup does between git's worktree list and the per-task reads."""
        real = task_records.listing

        def listing(env, checkout=None):
            if before and checkout == self.wt:
                remove()
            listed = real(env, checkout)
            if not before and checkout == self.wt:
                remove()
            return listed
        return patch.object(task_records, "listing", listing)

    def removals(self):
        return {"directory": lambda: shutil.rmtree(self.wt),
                "git file first": lambda: (self.wt / ".git").unlink()}

    def test_a_worktree_removed_after_its_listing_is_read_as_removed(self):
        for name, remove in self.removals().items():
            with self.subTest(removal=name):
                self.setUp()
                self.write([self.task("a-000002", "2026-09-17T10:00:00Z", "n0")],
                           [self.task("a-000001", "2026-09-17T10:00:00Z", "started"),
                            self.task("a-000002", "2026-09-17T10:00:00Z", "n0", "worktree only")])
                # Record files, as real checkouts hold: the copies digest reads them.
                for checkout, ids in ((self.main, ["a-000002"]),
                                      (self.wt, ["a-000001", "a-000002"])):
                    (checkout / "tasks").mkdir()
                    for task_id in ids:
                        (checkout / "tasks" / f"{task_id}.md").write_text(f"{checkout.name}\n")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.index(1000)
                self.assertEqual(self.row("a-000002"), (str(self.main), json.dumps([str(self.wt)]),
                                                        None))
                # A newer root record makes the run read the worktree copy to compare notes.
                (self.main / "tasks" / "a-000002.md").write_text("main, edited\n")
                errors = io.StringIO()
                with self.removing_at_listing(remove), contextlib.redirect_stderr(errors):
                    counts = self.index(2000)
                self.assertEqual((counts["failed"], counts["held"], counts["vanished"],
                                  counts["missing"]), (0, 0, 1, 1))
                self.assertNotIn("failed", errors.getvalue())
                # As if the listing had omitted it: the worktree-only record goes missing
                # with its rows, the shared one is re-read from the root alone.
                self.assertEqual(self.row("a-000001"), (str(self.wt), None, 2000))
                self.assertEqual(self.row("a-000002"), (str(self.main), None, None))

    def test_a_child_held_only_in_a_removed_worktree_leaves_its_parent_childless(self):
        child = {**self.task("a-000003", "2026-09-17T10:00:00Z", "started"), "parent": "a-000002"}
        self.write([self.task("a-000002", "2026-09-17T10:00:00Z", "n0")], [child])
        (self.wt / "tasks").mkdir()
        (self.wt / "tasks" / "a-000003.md").write_text("child\n")
        self.index(1000)
        child_count = "SELECT child_count FROM task_records WHERE task_id = 'a-000002'"
        self.assertEqual(self.conn.execute(child_count).fetchone()[0], 1)
        with self.removing_at_listing(lambda: shutil.rmtree(self.wt)), \
                contextlib.redirect_stderr(io.StringIO()):
            counts = self.index(2000)
        self.assertEqual((counts["failed"], counts["vanished"], counts["missing"]), (0, 1, 1))
        self.assertEqual(self.conn.execute(child_count).fetchone()[0], 0)

    def test_a_worktree_removed_unread_still_goes_missing(self):
        # Unchanged copies need no read, so only the end-of-ingest check sees the removal.
        for name, remove in self.removals().items():
            with self.subTest(removal=name):
                self.setUp()
                self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
                self.index(1000)
                errors = io.StringIO()
                with self.removing_at_listing(remove), contextlib.redirect_stderr(errors):
                    counts = self.index(2000)
                self.assertEqual((counts["failed"], counts["unchanged"], counts["vanished"],
                                  counts["missing"]), (0, 1, 1, 1))
                self.assertIn(f"tasks index: {self.wt} listed by git but gone", errors.getvalue())
                self.assertEqual(self.row("a-000001"), (str(self.wt), None, 2000))

    def test_a_worktree_removed_while_its_listing_runs_is_read_as_removed(self):
        for name, remove in self.removals().items():
            with self.subTest(removal=name):
                self.setUp()
                self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
                self.index(1000)
                errors = io.StringIO()
                with self.removing_at_listing(remove, before=True), \
                        contextlib.redirect_stderr(errors):
                    counts = self.index(2000)
                self.assertEqual((counts["failed"], counts["vanished"], counts["missing"]),
                                 (0, 1, 1))
                self.assertNotIn("failed", errors.getvalue())

    def test_a_worktree_removed_before_its_listing_is_read_as_removed(self):
        for name, remove in self.removals().items():
            with self.subTest(removal=name):
                self.setUp()
                self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
                self.index(1000)
                remove()
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors):
                    counts = self.index(2000)
                self.assertEqual((counts["failed"], counts["vanished"], counts["missing"]),
                                 (0, 1, 1))
                self.assertNotIn("failed", errors.getvalue())
                self.assertIn(f"tasks index: {self.wt} listed by git but gone",
                              errors.getvalue())

    def test_a_read_failure_in_a_present_worktree_still_fails(self):
        self.write([self.task("a-000002", "2026-09-17T10:00:00Z", "n0")],
                   [self.task("a-000001", "2026-09-17T10:00:00Z", "started"),
                    self.task("a-000002", "2026-09-17T10:00:00Z", "n0", "worktree only")],
                   broken_show=[self.wt])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual((counts["failed"], counts["vanished"], counts["missing"]), (2, 0, 0))
        self.assertIn("tasks index failed for a-000001", errors.getvalue())
        self.assertIn("tasks index failed for a-000002", errors.getvalue())
        self.assertIsNone(self.row("a-000001"))

    @unittest.skipIf(os.geteuid() == 0, "root reads an unreadable directory")
    def test_an_unreadable_worktree_is_not_read_as_removed(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
        self.index(1000)
        self.wt.chmod(0)
        self.addCleanup(self.wt.chmod, 0o755)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(2000)
        self.assertEqual((counts["failed"], counts["vanished"], counts["missing"]), (1, 0, 0))
        self.assertIn(f"tasks index failed for {self.wt}", errors.getvalue())
        self.assertIsNone(self.row("a-000001")[2])

    def test_a_read_failing_while_its_worktree_is_still_being_removed_is_retried(self):
        # Removal deletes in directory order: a read can fail on a missing record while
        # .git is still there. By the end of ingest the worktree is gone, so the read
        # is retried from the remaining copies instead of failing the run.
        self.write([self.task("a-000002", "2026-09-17T10:00:00Z", "n0"),
                    self.task("a-000003", "2026-09-17T10:00:00Z", "n0")],
                   [self.task("a-000002", "2026-09-17T10:00:00Z", "n0", "worktree only")])
        for checkout, ids in ((self.main, ["a-000002", "a-000003"]), (self.wt, ["a-000002"])):
            (checkout / "tasks").mkdir()
            for task_id in ids:
                (checkout / "tasks" / f"{task_id}.md").write_text(f"{checkout.name}\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.index(1000)
        for task_id in ("a-000002", "a-000003"):
            (self.main / "tasks" / f"{task_id}.md").write_text("main, edited\n")
        real, failed_once = task_records.show, []

        def show(env, checkout, task_id):
            if checkout == self.wt and not failed_once:
                failed_once.append(task_id)
                raise subprocess.CalledProcessError(1, ["tasks"], "", json.dumps(
                    {"error": {"detail": "io: No such file or directory (os error 2)",
                               "kind": "io"}}))
            if failed_once and self.wt.exists():
                shutil.rmtree(self.wt)   # the removal finishes while ingest goes on
            return real(env, checkout, task_id)
        errors = io.StringIO()
        with patch.object(task_records, "show", show), contextlib.redirect_stderr(errors):
            counts = self.index(2000)
        self.assertEqual(failed_once, ["a-000002"])
        self.assertEqual((counts["failed"], counts["vanished"], counts["reread"]), (0, 1, 2))
        self.assertNotIn("failed", errors.getvalue())
        self.assertIn(f"tasks index: {self.wt} listed by git but gone", errors.getvalue())
        self.assertEqual(self.row("a-000002"), (str(self.main), None, None))

    def test_a_read_retried_after_its_worktree_vanished_counts_only_what_it_stored(self):
        # The first read finds the worktree's copy divergent, then fails after the
        # comparison; the retry reads the root alone, which diverges from nothing.
        self.write([self.task("a-000001", "2026-09-17T11:00:00Z", "n0", "main only")],
                   [self.task("a-000001", "2026-09-17T10:00:00Z", "n0", "worktree only")])
        real, failed_once = pipeline.followups.mentions, []

        def mentions(task):
            if not failed_once:
                failed_once.append(task["id"])
                shutil.rmtree(self.wt)
                raise ValueError("mention read failed as the worktree went")
            return real(task)
        errors = io.StringIO()
        with patch.object(pipeline.followups, "mentions", mentions), \
                contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual(failed_once, ["a-000001"])
        self.assertEqual((counts["failed"], counts["vanished"], counts["reread"],
                          counts["divergent"]), (0, 1, 1, 0))
        self.assertNotIn("divergent_copies", errors.getvalue())
        self.assertEqual(self.row("a-000001"), (str(self.main), None, None))

    def test_a_failed_worktree_listing_changes_no_availability(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
        self.index(1000)
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")], broken=[self.wt])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(2000)
        self.assertEqual((counts["failed"], counts["missing"], counts["held"]), (1, 0, 1))
        self.assertIsNone(self.row("a-000001")[2])

    def test_a_broken_worktree_listing_holds_its_records_and_changes_no_availability(self):
        self.write([], [self.task("a-000001", "2026-09-17T10:00:00Z", "started")])
        self.index(1000)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(2000, {"a": None})
        self.assertEqual((counts["failed"], counts["missing"], counts["held"]), (1, 0, 1))
        self.assertEqual(self.row("a-000001"), (str(self.wt), None, None))

    def test_a_worktree_with_no_tasks_project_lists_no_copies_not_a_failure(self):
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "started")], [],
                   no_project=[self.wt])
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            counts = self.index(1000)
        self.assertEqual((counts["failed"], counts["held"]), (0, 0))
        self.assertEqual(self.row("a-000001"), (str(self.main), None, None))
        self.assertNotIn("failed", errors.getvalue())
        # A task that disappears afterward is still marked missing, not held: the
        # no-project worktree never disabled missing-marking for the run.
        self.write([], [], no_project=[self.wt])
        with contextlib.redirect_stderr(io.StringIO()):
            counts2 = self.index(2000)
        self.assertEqual((counts2["failed"], counts2["held"], counts2["missing"]), (0, 0, 1))
        self.assertEqual(self.row("a-000001")[2], 2000)

    def test_a_broken_worktree_listing_holds_root_visible_records_too(self):
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")],
                   [self.task("a-000001", "2026-09-17T11:00:00Z", "n0", "n1")])
        self.index(1000)
        self.assertEqual(self.row("a-000001")[0], str(self.wt))
        with contextlib.redirect_stderr(io.StringIO()):
            counts = self.index(2000, {"a": None})
        self.assertEqual((counts["held"], counts["reread"]), (1, 0))
        self.assertEqual(self.row("a-000001")[0], str(self.wt))

    def test_a_failed_listing_holds_records_indexed_from_that_checkout(self):
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")],
                   [self.task("a-000001", "2026-09-17T11:00:00Z", "n0", "n1")])
        self.index(1000)
        self.write([self.task("a-000001", "2026-09-17T10:00:00Z", "n0")], [], broken=[self.wt])
        with contextlib.redirect_stderr(io.StringIO()):
            counts = self.index(2000)
        self.assertEqual((counts["held"], counts["reread"], counts["failed"]), (1, 0, 1))
        self.assertEqual(self.row("a-000001"), (str(self.wt), None, None))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = 'a-000001'").fetchone()[0], 2)


class IndexLockTests(unittest.TestCase):
    """One index run at a time per state dir; the loser exits non-zero naming the holder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "obs"
        self.env = tasks_stub(self.root)

    def test_a_second_run_while_one_holds_refuses_and_names_the_holder(self):
        with lock.hold(self.state):
            with self.assertRaises(lock.Busy) as caught:
                pipeline.run(self.state, self.env, [], None, False, 1000, declarations=DECLARATIONS)
        self.assertIn(f"pid {os.getpid()}", str(caught.exception))

    def test_the_lock_releases_when_the_holder_ends(self):
        with lock.hold(self.state):
            pass
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            pipeline.run(self.state, self.env, [], None, False, 1000, declarations=DECLARATIONS)
            pipeline.run(self.state, self.env, [], None, False, 2000, declarations=DECLARATIONS)
        self.assertEqual([line.split(":")[:2] for line in errors.getvalue().splitlines()],
                         [["obs index", " environment not_configured"]] * 2)

    def test_the_default_holder_names_this_process(self):
        with lock.hold(self.state):
            with self.assertRaises(lock.Busy) as caught:
                pipeline.run(self.state, self.env, [], None, False, 1000, declarations=DECLARATIONS)
        self.assertIn(str(os.getpid()), str(caught.exception))

    def test_busy_names_the_kernel_holder_with_stale_or_empty_metadata(self):
        self.state.mkdir(mode=0o700)
        held = os.open(self.state / "index.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for metadata in (b"pid 999 (previous run)", b""):
            with self.subTest(metadata=metadata):
                os.ftruncate(held, 0)
                os.pwrite(held, metadata, 0)
                with self.assertRaises(lock.Busy) as caught:
                    pipeline.run(self.state, self.env, [], None, False, 1000, declarations=DECLARATIONS)
                self.assertIn(f"pid {os.getpid()}", str(caught.exception))


class CandidatePipelineTests(unittest.TestCase):
    """Candidate population checks use the unchanged session-logs native fixtures."""
    def setUp(self):
        from support.session_logs_harness import materialize
        self.root, self.env, _ = scratch(self, {"alpha": "/w/alpha", "beta": "/w/beta"})
        self.home = materialize("home", self.root)
        self.env["HOME"] = str(self.home)
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}}))
        self.env.update(TASK_FIXTURE=str(data), TASK_LOG=str(self.root / "tasks.log"),
                        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        (self.root / "bin" / "tasks").write_text(INGEST_STUB)
        self.old = self.root / "old"
        self.new = self.root / "new"

    def candidate(self, state=None, project=None, now=1000, discovered=None, client=None, **kwargs):
        from obs import decoder
        from obs.decoder.index import IndexClient
        checkout = Path(__file__).resolve().parents[2]
        if discovered is None:
            discovered = stores.discover(self.env, checkout)
        if client is None:
            roots = [{key: row[key] for key in ("harness", "path")}
                     for row in discovered if row["object"] == "root"]
            client = self.enterContext(IndexClient(self.env, checkout,
                                      decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')))
        return pipeline.run(state or self.new, self.env, list(stores.HARNESSES), project, False,
                            now, clock=lambda: now, index_client=client, discovered=discovered, **kwargs, declarations=DECLARATIONS), client

    def rows(self, state):
        conn = db.open_index(state)
        self.addCleanup(conn.close)
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if row[0] != "index_runs" and not row[0].startswith("sqlite_")]
        result = {}
        for table in tables:
            columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                       if table != "files" or row[1] not in ("indexed_at_ms", "extractors", "parser_state")]
            result[table] = sorted(conn.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall(), key=repr)
        return result

    def test_default_pipeline_uses_only_decoder_for_claude(self):
        from obs.decoder.index import IndexClient
        clients = []
        original = IndexClient.__init__
        def constructed(client, *args, **kwargs):
            original(client, *args, **kwargs)
            clients.append(client)
        with patch.object(IndexClient, "__init__", constructed):
            report = pipeline.run(self.new, self.env, ["claude-code"], None, False,
                                  1000, declarations=DECLARATIONS)
        self.assertEqual(report["files"]["claude-code"]["indexed"], 4)
        self.assertEqual(len(clients), 1)
        self.assertTrue(clients[0]._closed)
        self.assertIsNotNone(clients[0].process)
        self.assertIsNotNone(clients[0].process.poll())
        conn = db.open_index_readonly(self.new)
        self.addCleanup(conn.close)
        self.assertTrue(all("decoder" in json.loads(row[0]) for row in
                            conn.execute("SELECT parser_state FROM files")))

        with patch.object(IndexClient, "__init__", constructed):
            unchanged = pipeline.run(self.new, self.env, ["claude-code"], None, False,
                                     2000, declarations=DECLARATIONS)
        self.assertEqual(unchanged['files']['claude-code']['unchanged'], 4)
        self.assertIsNone(clients[1].process)
        self.assertTrue(clients[1]._closed)
        before = self.rows(self.new)
        from obs import decoder
        events = IndexClient.events
        def failed(client, source):
            for event in events(client, source):
                yield event
                raise decoder.DecoderError('injected protocol failure')
        with patch.object(IndexClient, "__init__", constructed), patch.object(IndexClient, 'events', failed):
            with self.assertRaisesRegex(decoder.DecoderError, 'injected protocol failure'):
                pipeline.run(self.new, self.env, ["claude-code"], None, True,
                             3000, declarations=DECLARATIONS)
        self.assertEqual(self.rows(self.new), before)
        self.assertTrue(clients[2]._closed)
        self.assertIsNotNone(clients[2].process.poll())

    def test_default_pin_change_reparses(self):
        pipeline.run(self.new, self.env, list(stores.HARNESSES), None, False, 1000,
                     declarations=DECLARATIONS)
        with patch.object(db, "_SHARED_EXTRACTORS", db._SHARED_EXTRACTORS.replace("decoder:", "decoder:previous-")):
            report = pipeline.run(self.new, self.env, list(stores.HARNESSES), None, False,
                                  2000, declarations=DECLARATIONS)
        self.assertEqual(report["files"]["claude-code"]["indexed"], 4)
        self.assertEqual(report["files"]["codex"]["indexed"], 5)
        conn = db.open_index_readonly(self.new)
        self.addCleanup(conn.close)
        self.assertTrue(all("decoder" in json.loads(row[0]) for row in
                            conn.execute("SELECT parser_state FROM files")))

    def test_shared_mapper_version_reparses_warm_native_codex_and_claude_stamps(self):
        pipeline.run(self.new, self.env, list(stores.HARNESSES), None, False, 1000,
                     declarations=DECLARATIONS)
        with contextlib.closing(db.open_index(self.new)) as conn:
            # A warm file carrying a pre-decoder stamp must start from zero. Its
            # old checkpoint is opaque to the new mapper.
            conn.execute("""UPDATE files SET parser_state='{"usage_source":"count"}'
                            WHERE harness='codex'""")
            previous = ','.join(token for token in db._SHARED_EXTRACTORS.split(',') if token != 'index-mapping-v2')
            conn.execute('UPDATE files SET extractors=?', (previous,))
            self.assertTrue(all('decoder' not in json.loads(row[0]) for row in
                                conn.execute("SELECT parser_state FROM files WHERE harness='codex'")))
        report = pipeline.run(self.new, self.env, list(stores.HARNESSES), None, False, 2000,
                              declarations=DECLARATIONS)
        self.assertEqual({harness: row['indexed'] for harness, row in report['files'].items()},
                         {'claude-code': 4, 'codex': 5, 'agy': 0, 'pi': 0})
        with contextlib.closing(db.open_index_readonly(self.new)) as conn:
            self.assertTrue(all('decoder' in json.loads(row[0]) for row in
                                conn.execute('SELECT parser_state FROM files')))

    def test_owned_shutdown_precedes_complete_run_under_writer_lock(self):
        from obs.decoder import DecoderError
        from obs.decoder.index import IndexClient

        start, close, popen = IndexClient._start, IndexClient.__exit__, subprocess.Popen
        for mode, error in (("ok", None), ("nonzero", "exited 23"),
                            ("timeout", "failed to exit after EOF")):
            with self.subTest(mode=mode):
                state = self.root / mode
                observations, clients = [], []

                def started(client):
                    # Decode the unchanged samples, then fail only after stdin EOF.
                    script = ("import runpy,sys,time\nsys.argv=['harness_evidence','decode']\n"
                              "try: runpy.run_module('harness_evidence',run_name='__main__')\n"
                              "except SystemExit as e:\n if e.code: raise\n")
                    script += {"ok": "", "nonzero": "sys.exit(23)\n",
                               "timeout": "time.sleep(60)\n"}[mode]
                    def launched(argv, **kwargs):
                        # IndexClient supplies its existing key-by-key environment.
                        return popen([argv[0], "-S", "-c", script], **kwargs)
                    with patch.object(subprocess, "Popen", launched):
                        start(client)
                    clients.append(client)
                    wait = client.process.wait
                    if mode == "timeout":
                        # Exercise the real EOF timeout/reap branch without a five-second sleep.
                        client.process.wait = lambda timeout=None: wait(
                            timeout=.05 if timeout == 5 else timeout)

                def observe_shutdown():
                    held = False
                    try:
                        with lock.hold(state):
                            pass
                    except lock.Busy:
                        held = True
                    with contextlib.closing(db.open_index_readonly(state)) as conn:
                        marker = conn.execute(
                            "SELECT finished_ms, complete FROM index_runs").fetchone()
                    observations.append((held, marker))

                def closed(client, *args):
                    observe_shutdown()
                    try:
                        return close(client, *args)
                    finally:
                        observe_shutdown()

                expected = self.assertRaisesRegex(DecoderError, error) if error else contextlib.nullcontext()
                with patch.object(IndexClient, "_start", started), patch.object(
                        IndexClient, "__exit__", closed), expected:
                    pipeline.run(state, self.env, list(stores.HARNESSES), None, False,
                                 1000, clock=lambda: 2000, declarations=DECLARATIONS)

                self.assertEqual(len(clients), 1)
                self.assertTrue(clients[0]._closed)
                self.assertIsNotNone(clients[0].process.poll())
                self.assertEqual(clients[0].process.returncode,
                                 {"ok": 0, "nonzero": 23, "timeout": -15}[mode])
                with contextlib.closing(db.open_index_readonly(state)) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT harness, COUNT(*) FROM files GROUP BY harness ORDER BY harness"
                    ).fetchall(), [("claude-code", 4), ("codex", 5)])
                    self.assertGreater(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
                    self.assertEqual(conn.execute(
                        "SELECT finished_ms, complete FROM index_runs").fetchone(),
                        (None, 0) if error else (2000, 1))
                self.assertEqual(observations, [(True, (None, 0)), (True, (None, 0))])
                with lock.hold(state):
                    pass  # Released after either success or failure.

    def test_claude_index_path_has_no_native_decoding(self):
        import ast
        checkout = Path(__file__).resolve().parents[2]
        self.assertFalse((checkout / "src/obs/harness/_claude.py").exists())
        for relative in ("collect/pipeline.py", "harness/stores.py", "harness/index.py",
                         "index/db.py", "evidence/calls.py", "evidence/call_targets.py",
                         "evidence/dispatch.py"):
            source = (checkout / "src/obs" / relative).read_text()
            tree = ast.parse(source)
            names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            self.assertFalse(names & {"ADAPTERS", "claude_writes", "CLAUDE_PATHS"}, relative)
            literals = {node.value for node in ast.walk(tree)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str)}
            self.assertFalse(literals & {'sessionId', 'requestId', 'toolUseResult',
                             'subagents', 'agent-', '.claude', '.claude-work',
                             'Bash', 'Agent', 'Task', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit'}, relative)

        self.assertFalse((checkout / "src/obs/evidence/truncation.py").exists())

    def test_codex_route_uses_common_decoder(self):
        from obs import decoder
        with patch.object(decoder, "discover", wraps=decoder.discover) as discovered:
            report = pipeline.run(self.new, self.env, ["codex"], None, False,
                                  1000, declarations=DECLARATIONS)
        self.assertEqual(report["files"]["codex"]["indexed"], 5)
        self.assertTrue(discovered.called)
        with contextlib.closing(db.open_index_readonly(self.new)) as conn:
            self.assertTrue(all("decoder" in json.loads(row[0]) for row in
                                conn.execute("SELECT parser_state FROM files")))

    def test_codex_selector_preserves_generic_first_cwd_policy(self):
        from support.session_logs_harness import FIXTURES, path_of
        # Cross-format selector policy controls, not claims about Codex emissions.
        # Each line is unchanged existing sample bytes; no native record is authored.
        top = (FIXTURES / path_of("CA")).read_bytes().splitlines(keepends=True)[0]
        meta, no_cwd = (FIXTURES / path_of("XW")).read_bytes().splitlines(keepends=True)[:2]
        for data, expected in ((top, "/w/alpha"), (top + meta, "/w/alpha"),
                               (meta + top, "/w/beta"), (no_cwd + meta, "/w/beta")):
            with self.subTest(data=data):
                path = self.root/'selector'/'control.jsonl'
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(data)
                rows = stores.discover(self.env, stores.CHECKOUT, roots=[
                    {'harness':'codex','path':str(path.parent)}])
                found = pipeline._candidate_headers(self.env, rows, stores.discovered_files(rows), set())
                self.assertEqual(found[path], expected)

    def test_codex_project_selection_does_not_omit_generic_cwd_control(self):
        from support.session_logs_harness import FIXTURES, path_of
        # Existing sample bytes at the selector seam, never parsed as Codex.
        control = self.root/'selector'/'control.jsonl'
        control.parent.mkdir()
        shutil.copyfile(FIXTURES/path_of('CA'), control)
        env = {**self.env, 'OBS_CODEX_SESSIONS':str(control.parent)}
        with patch.object(db, 'index_file', side_effect=RuntimeError('selected policy control')) as indexed:
            with self.assertRaisesRegex(RuntimeError, 'selected policy control'):
                pipeline.run(self.new, env, ['codex'], 'alpha', False,
                             1000, declarations=DECLARATIONS)
        self.assertEqual(indexed.call_count, 1)
        self.assertEqual(indexed.call_args.args[1:3], ('codex', control))

    def test_candidate_project_selection_matches_old_header_population(self):
        old = pipeline.run(self.old, self.env, list(stores.HARNESSES), "alpha", False, 1000,
                           clock=lambda: 1000, declarations=DECLARATIONS)
        new, client = self.candidate(project="alpha")
        self.assertEqual(new, old)
        self.assertEqual(self.rows(self.new), self.rows(self.old))
        self.assertEqual(new["files"]["claude-code"]["indexed"], 2)
        process = client.process
        again, _ = self.candidate(project="alpha", now=2000, client=client)
        self.assertIs(client.process, process)
        self.assertEqual(again["files"]["claude-code"]["unchanged"], 2)
        self.assertEqual(again["files"]["claude-code"]["missing"], 0)
        self.assertFalse(client._closed)  # Supplied dependency remains caller-owned.

    def test_candidate_mixed_run_preserves_codex(self):
        old = pipeline.run(self.old, self.env, list(stores.HARNESSES), None, False, 1000,
                           clock=lambda: 1000, declarations=DECLARATIONS)
        new, _ = self.candidate()
        self.assertEqual(new, old)
        self.assertEqual(self.rows(self.new), self.rows(self.old))
        self.assertEqual(new["files"]["codex"]["indexed"], 5)

    def test_candidate_unchanged_files_never_start_index_process(self):
        self.candidate()
        again, client = self.candidate(now=2000)
        self.assertIsNone(client.process)
        self.assertEqual(again["files"]["claude-code"]["unchanged"], 4)

    def test_candidate_vanish_and_unreadable_population_is_not_narrowed(self):
        from obs import decoder
        self.candidate()
        listing = stores.discover(self.env, Path(__file__).resolve().parents[2])
        victim = next(row for row in listing if row["object"] == "file" and row["harness"] == "claude-code")
        path = Path(victim["path"])
        path.unlink()
        report, _ = self.candidate(project="alpha", now=2000, discovered=listing)
        self.assertEqual(report["files"]["claude-code"]["vanished"], 1)
        self.assertEqual(report["files"]["claude-code"]["missing"], 1)
        conn = db.open_index(self.new); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT missing_since_ms FROM files WHERE path=?", (str(path),)).fetchone(), (2000,))
        listing = stores.discover(self.env, Path(__file__).resolve().parents[2])
        real_header = decoder.header
        for now, status in enumerate(("unreadable", "invalid_source"), 3000):
            def failed(*args, **kwargs):
                headers = real_header(*args, **kwargs)
                headers[0].update(status=status, error={"type": "fixture", "message": "declared failure"})
                return headers
            before = self.rows(self.new)
            with self.subTest(status=status), patch.object(decoder, "header", failed), self.assertRaises(decoder.DecoderError):
                self.candidate(project="alpha", now=now, discovered=listing)
            self.assertEqual(self.rows(self.new), before)
            self.assertEqual(conn.execute("SELECT finished_ms FROM index_runs WHERE started_ms=?", (now,)).fetchone(), (None,))

    def test_candidate_empty_discovery_is_explicit_and_pair_is_required(self):
        from obs import decoder
        from obs.decoder.index import IndexClient
        checkout = Path(__file__).resolve().parents[2]
        client = self.enterContext(IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=[], harnesses=('claude-code', 'codex')))
        for kwargs in ({"index_client": client}, {"discovered": []}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                pipeline.run(self.new, self.env, ["claude-code"], None, False, 1000, **kwargs, declarations=DECLARATIONS)
        with patch.object(decoder, "discover", side_effect=AssertionError("must not rediscover")):
            report = pipeline.run(self.new, self.env, ["claude-code"], None, False, 1000,
                                  index_client=client, discovered=[], declarations=DECLARATIONS)
        self.assertEqual(report["files"]["claude-code"]["indexed"], 0)
        self.assertIsNone(client.process)

    def test_candidate_protocol_failure_keeps_checkpoint_and_fails_cli(self):
        import argparse
        from obs import decoder
        from obs.commands import index
        from support.index_facts import wire_client, frames
        self.candidate()
        listing = stores.discover(self.env, Path(__file__).resolve().parents[2])
        bad = frames(); bad[-2]["count"] += 1
        client = wire_client([bad])
        before = self.rows(self.new)
        with self.assertRaises(decoder.DecoderError):
            pipeline.run(self.new, self.env, ["claude-code"], None, True, 2000,
                         index_client=client, discovered=listing, declarations=DECLARATIONS)
        self.assertEqual(self.rows(self.new), before)
        args = argparse.Namespace(command="index", replay=None, project=None, harness=None,
                                  state_dir=self.new, full=False)
        output = io.StringIO()
        with patch.object(pipeline, "run", side_effect=decoder.DecoderError("broken protocol")), contextlib.redirect_stderr(output):
            self.assertEqual(index.run(args, "json"), 1)
        self.assertEqual(json.loads(output.getvalue())["error"]["kind"], "index_failed")

    def test_candidate_listing_failures_are_visible_only_for_selected_harness(self):
        import copy
        from obs import decoder
        from obs.decoder.index import IndexClient
        checkout = Path(__file__).resolve().parents[2]
        listing = stores.discover(self.env, checkout)
        client = self.enterContext(IndexClient(self.env, checkout, decoder.pinned_revision(checkout),
                                  roots=[{key: row[key] for key in ("harness", "path")}
                                         for row in listing if row["object"] == "root"], harnesses=('claude-code', 'codex')))
        for now, (kind, status) in enumerate((("root", "unreadable"), ("file", "unreadable")), 1000):
            bad = copy.deepcopy(listing)
            next(row for row in bad if row["object"] == kind and row["harness"] == "claude-code")["state"] = status
            with self.subTest(kind=kind), self.assertRaises(decoder.DecoderError):
                self.candidate(now=now, discovered=bad, client=client)
            # The selected Codex decoder route does not consume Claude discovery.
            report = pipeline.run(self.new, self.env, ["codex"], None, False, now + 100,
                                  index_client=client, discovered=bad, declarations=DECLARATIONS)
            self.assertEqual(report["files"]["codex"]["indexed"] + report["files"]["codex"]["unchanged"], 5)
        self.assertIsNotNone(client.process)

    def test_candidate_invalid_cwd_cannot_select_an_empty_population(self):
        from obs import decoder
        real_header = decoder.header
        def invalid(*args, **kwargs):
            headers = real_header(*args, **kwargs)
            headers[0]["header"]["cwd"] = ["finite", 1]
            return headers
        with patch.object(decoder, "header", invalid), self.assertRaises(decoder.DecoderError):
            self.candidate(project="alpha")
        conn = db.open_index(self.new); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone(), (0,))
        self.assertEqual(conn.execute("SELECT finished_ms FROM index_runs").fetchone(), (None,))

    def test_candidate_malformed_source_line_is_evidence(self):
        from support.session_logs_harness import FIXTURES, PATHS
        destination = next((self.home / ".claude" / "projects").glob("*/*.jsonl"))
        shutil.copy2(FIXTURES / PATHS["CD"], destination)
        old = pipeline.run(self.old, self.env, list(stores.HARNESSES), None, False, 1000, clock=lambda: 1000, declarations=DECLARATIONS)
        new, _ = self.candidate()
        self.assertEqual(new, old)
        self.assertEqual(self.rows(self.new), self.rows(self.old))
        self.assertEqual(new["files"]["claude-code"]["malformed"], 1)

    def test_candidate_explicit_root_override_uses_one_declared_header_batch(self):
        from obs import decoder
        alternate = self.root / "arbitrary-container" / "transcripts"
        shutil.copytree(self.home / ".claude" / "projects", alternate)
        self.env["OBS_CLAUDE_PROJECTS"] = str(alternate)
        old = pipeline.run(self.old, self.env, list(stores.HARNESSES), "alpha", False, 1000,
                           clock=lambda: 1000, declarations=DECLARATIONS)
        listing = stores.discover(self.env, Path(__file__).resolve().parents[2])
        with patch.object(decoder, "header", wraps=decoder.header) as headers, \
                patch.object(decoder, "discover", side_effect=AssertionError("reuse supplied discovery")):
            new, _ = self.candidate(project="alpha", discovered=listing)
        self.assertEqual(new, old)
        self.assertEqual(self.rows(self.new), self.rows(self.old))
        self.assertEqual(headers.call_count, 1)
        self.assertEqual(headers.call_args.kwargs["roots"], [row for row in listing if row["object"] == "root"])
        self.assertEqual(new["files"]["claude-code"]["indexed"], 2)

    def test_candidate_falsy_header_cwd_preserves_old_unselected_population(self):
        from obs import decoder
        checkout = Path(__file__).resolve().parents[2]
        listing = stores.discover(self.env, checkout)
        real_header = decoder.header
        for now, cwd in enumerate((None, False, 0, [], {}), 1000):
            def empty(*args, **kwargs):
                headers = real_header(*args, **kwargs)
                for header in headers:
                    header["header"]["cwd"] = cwd
                return headers
            with self.subTest(cwd=cwd), patch.object(decoder, "header", empty):
                old = pipeline.run(self.old, self.env, ["claude-code"], "alpha", False, now,
                                   clock=lambda: now, declarations=DECLARATIONS)
            from obs.decoder.index import IndexClient
            roots = [{key: row[key] for key in ("harness", "path")}
                     for row in listing if row["object"] == "root"]
            with self.subTest(cwd=cwd), patch.object(decoder, "header", empty), \
                    IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')) as client:
                new = pipeline.run(self.new, self.env, ["claude-code"], "alpha", False, now,
                                   clock=lambda: now, index_client=client, discovered=listing, declarations=DECLARATIONS)
                self.assertIsNone(client.process)
            self.assertEqual(new, old)
            self.assertEqual(new["files"]["claude-code"]["indexed"], 0)

    def test_candidate_invalid_native_value_keeps_failing_file_checkpoint(self):
        from obs import decoder
        self.candidate()
        destination = next((self.home / ".claude" / "projects").glob("*/*.jsonl"))
        sample = Path(__file__).resolve().parents[1] / "fixtures/harness-evidence/native/invalid-value.jsonl"
        shutil.copyfile(sample, destination)
        before = self.rows(self.new)
        for now, project in enumerate(("alpha", None), 2000):
            with self.subTest(project=project), self.assertRaises(decoder.DecoderError):
                self.candidate(project=project, now=now)
            self.assertEqual(self.rows(self.new), before)
        conn = db.open_index(self.new); self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT finished_ms FROM index_runs WHERE started_ms>=2000 ORDER BY started_ms").fetchall(),
                         [(None,), (None,)])

    def test_candidate_directory_replacement_preserves_failure_population_and_checkpoint(self):
        from obs import decoder
        from obs.decoder.index import IndexClient
        from support.session_logs_harness import FIXTURES, PATHS
        checkout = Path(__file__).resolve().parents[2]
        for short in ("CA", "AG"):
            path = self.home / PATHS[short].split("/", 1)[1]
            for project in (None, "alpha"):
                label = f"{short}-{project}"
                old_state, new_state = self.old / label, self.new / label
                pipeline.run(old_state, self.env, list(stores.HARNESSES), None, False, 1000, declarations=DECLARATIONS)
                listing = stores.discover(self.env, checkout)
                roots = [{key: row[key] for key in ("harness", "path")}
                         for row in listing if row["object"] == "root"]
                with IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')) as client:
                    self.candidate(state=new_state, discovered=listing, client=client)
                    before = {state: self.rows(state) for state in (old_state, new_state)}
                    connections = {state: db.open_index(state) for state in (old_state, new_state)}
                    for conn in connections.values():
                        self.addCleanup(conn.close)
                    checkpoints = {state: conn.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
                                   for state, conn in connections.items()}
                    self.assertIsNone(connections[new_state].execute(
                        "SELECT missing_since_ms FROM files WHERE path=?", (str(path),)).fetchone()[0])
                    path.unlink()
                    path.mkdir()
                    try:
                        with self.subTest(source=short, project=project, route="default"), self.assertRaises((IsADirectoryError, decoder.DecoderError)):
                            pipeline.run(old_state, self.env, list(stores.HARNESSES), project, False, 2000, declarations=DECLARATIONS)
                        failure = None
                        try:
                            self.candidate(state=new_state, project=project, now=2000, client=client)
                        except (decoder.DecoderError, IsADirectoryError) as error:
                            failure = error
                        with self.subTest(source=short, project=project, check="visible failure"):
                            self.assertIsNotNone(failure, "a selected directory must fail rather than finish missing-file accounting")
                        for state, conn in connections.items():
                            with self.subTest(source=short, project=project, state=state, check="checkpoint and missing mark"):
                                self.assertEqual(conn.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone(),
                                                 checkpoints[state])
                            with self.subTest(source=short, project=project, state=state, check="all downstream rows"):
                                self.assertEqual(self.rows(state), before[state])
                            with self.subTest(source=short, project=project, state=state, check="unfinished run"):
                                self.assertEqual(conn.execute("SELECT finished_ms FROM index_runs WHERE started_ms=2000").fetchone(),
                                                 (None,))
                    finally:
                        path.rmdir()
                        shutil.copyfile(FIXTURES / PATHS[short], path)


class EnvironmentStepTests(unittest.TestCase):
    """`obs index` samples the host after task evidence is in, then loads the ledger; neither
    step fails the run, and every ledger write stays in the run's own state directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        bin_dir = self.root / "bin"; bin_dir.mkdir()
        (bin_dir / "tasks").write_text(INGEST_STUB); (bin_dir / "tasks").chmod(0o755)
        project = self.root / "projects" / "a"; project.mkdir(parents=True)
        cfg = self.root / "cfg"
        (cfg / "tasks").mkdir(parents=True)
        (cfg / "tasks" / "projects.toml").write_text(f'[projects]\na = "{project}"\n')
        (cfg / "ops").mkdir()
        for directory, name in (("envbin", "tool"), ("sys", "jq")):
            (self.root / directory).mkdir()
            (self.root / directory / name).write_text("#!/bin/sh\n")
            (self.root / directory / name).chmod(0o755)
        self.config = cfg / "ops" / "obs.toml"
        self.config_text = (f'[environment]\nbin_dirs = ["{self.root / "envbin"}"]\nskill_dirs = []\n'
                            f'system_dirs = ["{self.root / "sys"}"]\n')
        self.config.write_text(self.config_text)
        task = {"id": "a-000001", "title": "t", "status": "doing", "priority": 2,
                "created": "2026-09-17T09:00:00Z", "updated": "2026-09-17T10:00:00Z",
                "notes": [{"at": "2026-09-17T09:00:00Z", "by": "add", "text": "created"},
                          {"at": "2026-09-17T10:00:00Z", "by": "w", "text": "tools: jq"}]}
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [task], "show": {"a-000001": task}, "fail": []}))
        (self.root / "home").mkdir()
        self.env = {"PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
                    "XDG_CONFIG_HOME": str(cfg), "XDG_STATE_HOME": str(self.root / "state"),
                    "HOME": str(self.root / "home"), "USER": "fixture", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1", "TASK_FIXTURE": str(data),
                    "TASK_LOG": str(self.root / "calls.jsonl")}
        self.state = self.root / "x"
        fake = FakeRun(self.root)
        patcher = patch.object(sample, "index_step", functools.partial(sample.index_step, run=fake))
        patcher.start(); self.addCleanup(patcher.stop)

    def run_index(self, now, full=False):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            report = pipeline.run(self.state, self.env, [], None, full, now, declarations=DECLARATIONS)
        return report, errors.getvalue()

    def environment_rows(self):
        conn = db.open_index(self.state)
        try:
            return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
                    for table in sample.TABLES}
        finally:
            conn.close()

    def hold_ledger_lock(self):
        holder = os.open(self.state / "environment.jsonl", os.O_RDONLY)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        timeout = patch.object(sample, "TIMEOUT_S", 0.2)
        timeout.start(); self.addCleanup(timeout.stop)

    def test_explicit_state_dir_isolation(self):
        report, _ = self.run_index(1000)
        self.assertEqual(report["environment"]["status"], "sampled")
        self.config.write_text("[spend]\n")
        report, errors = self.run_index(2000)
        self.assertEqual(report["environment"]["status"], "not_configured")
        self.assertIn("obs index: environment not_configured:", errors)
        self.config.write_text(self.config_text)
        self.hold_ledger_lock()
        report, errors = self.run_index(3000)
        self.assertEqual((report["environment"]["status"], report["environment"]["load"]["status"]),
                         ("lock_timeout", "error"))
        self.assertIn("obs index: environment lock_timeout:", errors)
        self.assertEqual(sorted(self.root.rglob("environment.jsonl")), [self.state / "environment.jsonl"])
        self.assertFalse((self.root / "state").exists())
        self.assertFalse((self.root / "home" / ".local").exists())

    def test_sample_after_task_ingestion_sees_new_declaration(self):
        report, _ = self.run_index(1000)
        self.assertEqual(report["tasks"]["reread"], 1)
        self.assertEqual((report["environment"]["status"], report["environment"]["offset"]), ("sampled", 0))
        self.assertEqual((report["environment"]["load"]["status"], report["environment"]["load"]["records"]),
                         ("loaded", 1))
        rows = self.environment_rows()
        declared = [row for row in rows["env_entries"] if row[1] == "declared"]
        self.assertEqual([(row[2], row[3]) for row in declared], [("jq", "found")])
        self.assertEqual(json.loads(declared[0][5])["dir"], str(self.root / "sys"))

    def test_load_failure_keeps_prior_rows_and_index_completes(self):
        self.run_index(1000)
        before = self.environment_rows()
        self.assertEqual(len(before["env_records"]), 1)
        self.hold_ledger_lock()
        report, errors = self.run_index(2000)
        self.assertEqual(report["environment"]["load"]["status"], "error")
        self.assertIn("LockTimeout", report["environment"]["load"]["reason"])
        self.assertIn("obs index: environment load error:", errors)
        self.assertEqual(self.environment_rows(), before)
        self.assertEqual(report["tasks"]["failed"], 0)
        conn = db.open_index(self.state)
        try:
            self.assertIsNotNone(conn.execute(
                "SELECT finished_ms FROM index_runs WHERE started_ms = 2000").fetchone()[0])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
