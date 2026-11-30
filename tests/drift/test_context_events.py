import datetime
import json
import os
import subprocess
import tempfile
import unittest
import zoneinfo
from pathlib import Path

from obs.drift import context_events
from obs.index import db
from support.git_fixture import GitFixture

D = datetime.date


def ms(day):
    return int(datetime.datetime(day.year, day.month, day.day, 12,
                                 tzinfo=datetime.timezone.utc).timestamp() * 1000)


def resolve_run(answers):
    def run(argv, **kwargs):
        lines = kwargs["input"].split()
        return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
            {"input": l, **answers.get(l, {"kind": "prefix", "status": "unregistered", "prefix": l})}
            for l in sorted(set(lines))], "warnings": []}), "")
    return run


class InstructionRootsTests(unittest.TestCase):
    def test_a_renamed_project_reads_its_new_root_on_every_drift_run(self):
        answers = {"tack": {"kind": "prefix", "status": "resolved", "prefix": "hq", "alias": "tack", "root": "/d/hq"},
                   "lore": {"kind": "prefix", "status": "resolved", "prefix": "lore", "root": "/d/lore"},
                   "dots": {"kind": "prefix", "status": "resolved", "prefix": "dots", "root": "/d/dots"}}
        for _ in range(2):
            roots, diagnostics = context_events.instruction_roots({}, run=resolve_run(answers))
            self.assertEqual(roots, {"dots": Path("/d/dots"), "lore": Path("/d/lore"), "tack": Path("/d/hq")})
            self.assertEqual(diagnostics, [])
        answers["tack"]["root"] = "/d/moved"
        roots, _ = context_events.instruction_roots({}, run=resolve_run(answers))
        self.assertEqual(roots["tack"], Path("/d/moved"))

    def test_an_unregistered_name_and_a_failed_call_are_context_unavailable(self):
        roots, diagnostics = context_events.instruction_roots({}, run=resolve_run({}))
        self.assertEqual(roots, {})
        self.assertEqual({d["project"] for d in diagnostics}, {"dots", "lore", "tack"})
        failing = lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "boom")
        roots, diagnostics = context_events.instruction_roots({}, run=failing)
        self.assertEqual((roots, diagnostics[0]["kind"], diagnostics[0]["source"]),
                         ({}, "context_unavailable", "instruction_roots"))


class ContextEventTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = self.root / "obs"
        state.mkdir(mode=0o700)
        self.conn = db.open_index(state)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                          "VALUES (1, 'codex', '/f', 1, 1, 1, 1)")
        for number, (version, day) in enumerate((("0.153.2", D(2026, 9, 1)), ("0.153.4", D(2026, 9, 5)))):
            self.conn.execute(
                "INSERT INTO sessions (file_id, harness, session_id, subagent, interactive, start_ms, "
                "end_ms, human_turns, assistant_msgs, tool_calls, compactions, interruptions, "
                "active_seconds, questions, questions_with_rec, rec_accepted, rec_free_text, "
                "tasks_cmds, commits, test_runs, waits, harness_version, model_first) "
                "VALUES (1, 'codex', ?, 0, 1, ?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '{}', 0, 0, '[]', ?, 'm')",
                (f"s{number}", ms(day), ms(day), version))
        self.conn.execute(
            "INSERT INTO turns (file_id, harness, session_id, response_id, seq, at_ms, model, "
            "context_tokens, cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, "
            "thinking_tokens, after_compaction, output_text_bytes, prompt_bytes, native) "
            "VALUES (1, 'codex', 's1', 'r1', 1, ?, 'gpt-5.6-sol', 0, 0, 0, 0, 0, 0, 0, 0, 0, '{}')",
            (ms(D(2026, 9, 5)),))
        self.tack = self.root / "tack"
        self.tack.mkdir()
        self.git = GitFixture(self.tack)
        self.env = self.git.env
        (self.tack / "AGENTS.md").write_text("rules\n")
        self.git.commit("tighten rules", "2026-09-05T10:00:00Z")
        self.conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                          "VALUES ('codex', '', 'global', ?, 6, 1, '')", (str(self.tack / "AGENTS.md"),))

    def path_answers(self):
        return {"tack": {"kind": "prefix", "status": "resolved", "prefix": "tack", "root": str(self.tack)},
                str(self.tack / "AGENTS.md"): {"kind": "path", "status": "resolved",
                "prefix": "tack", "root": str(self.tack), "relpath": "AGENTS.md",
                "via": "root", "location": str(self.tack)}}

    def test_versions_models_and_commits(self):
        events, diagnostics = context_events.collect(
            self.conn, {"tack": self.tack.resolve()}, D(2026, 9, 1), D(2026, 9, 10), self.env, run_names=resolve_run(self.path_answers()))
        texts = {(event["kind"], event["day"], event["text"]) for event in events}
        self.assertIn(("harness_version", "2026-09-05", "codex 0.153.2 → 0.153.4"), texts)
        self.assertIn(("harness_version", "2026-09-01", "codex 0.153.2 first seen"), texts)
        self.assertIn(("model", "2026-09-05", "codex gpt-5.6-sol first seen"), texts)
        self.assertTrue(any(kind == "instruction_commit" and day == "2026-09-05"
                            and text.startswith("tack ") and text.endswith("tighten rules")
                            for kind, day, text in texts))
        self.assertEqual(diagnostics, [])

    def test_a_failing_git_log_is_a_diagnostic(self):
        broken = self.root / "notgit"
        broken.mkdir()
        self.conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                          "VALUES ('codex', '', 'global', ?, 6, 1, '')", (str(broken / "x.md"),))
        answers = self.path_answers()
        answers["dots"] = {"kind": "prefix", "status": "resolved", "prefix": "dots", "root": str(broken)}
        answers[str(broken / "x.md")] = {"kind": "path", "status": "resolved", "prefix": "dots",
            "root": str(broken), "relpath": "x.md", "via": "root", "location": str(broken)}
        _, diagnostics = context_events.collect(
            self.conn, {"tack": self.tack.resolve(), "dots": broken.resolve()}, D(2026, 9, 1), D(2026, 9, 10), self.env, run_names=resolve_run(answers))
        self.assertEqual([item["project"] for item in diagnostics], ["dots"])

    def test_old_instruction_path_uses_authority_and_keeps_the_listed_label(self):
        old = "/former/AGENTS.md"
        self.conn.execute("UPDATE context_files SET path = ?, project = 'past'", (old,))
        answers = {"tack": {"kind": "prefix", "status": "resolved", "prefix": "hq", "root": str(self.tack)},
                   "past": {"kind": "prefix", "status": "resolved", "prefix": "hq", "root": str(self.tack)},
                   old: {"kind": "path", "status": "resolved", "prefix": "hq", "root": str(self.tack),
                         "relpath": "AGENTS.md", "via": "former-root", "location": "/former"}}
        env = {**self.env, "XDG_CONFIG_HOME": "/private-registry"}
        def resolver(argv, **kwargs):
            self.assertEqual(kwargs["env"], env)
            return resolve_run(answers)(argv, **kwargs)
        def git(argv, **kwargs):
            self.assertEqual(argv[:3], ["git", "-C", str(self.tack)])
            self.assertEqual(argv[-2:], ["--", "AGENTS.md"])
            self.assertEqual(kwargs["env"], {**env, "TZ": "UTC"})
            return subprocess.run(argv, **kwargs)
        events, diagnostics = context_events.collect(self.conn, {"tack": self.tack},
            D(2026, 9, 1), D(2026, 9, 10), env, run=git, run_names=resolver)
        self.assertEqual(diagnostics, [])
        self.assertTrue(any(event["text"].startswith("tack ") and event["text"].endswith("tighten rules")
                            for event in events if event["kind"] == "instruction_commit"))

    def test_linked_checkout_and_worktree_paths_read_commits_from_code_checkout(self):
        overlay = self.root / "overlay" / "tack"
        (overlay / "tasks").mkdir(parents=True)
        (overlay / "tasks" / ".config.toml").write_text(
            f'prefix = "tack"\n\n[checkout]\npath = "{self.tack}"\n'
        )
        checkout_file = str(self.tack / "AGENTS.md")
        storage_wt_file = "/storage/tack/.worktrees/w1/AGENTS.md"
        local_wt_file = str(self.tack / ".worktrees" / "w1" / "AGENTS.md")
        self.conn.execute("DELETE FROM context_files")
        for path in (checkout_file, storage_wt_file, local_wt_file):
            self.conn.execute(
                "INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                "VALUES ('claude-code', 'tack', 'project', ?, 6, 1, '')", (path,))
        answers = {
            "tack": {"kind": "prefix", "status": "resolved", "prefix": "tack", "root": str(overlay)},
            checkout_file: {"kind": "path", "status": "resolved", "prefix": "tack",
                            "root": str(overlay), "via": "checkout", "location": str(self.tack.resolve()),
                            "relpath": "AGENTS.md"},
            storage_wt_file: {"kind": "path", "status": "resolved", "prefix": "tack",
                              "root": str(overlay), "via": "storage", "location": "/storage/tack/.worktrees",
                              "worktree": "/storage/tack/.worktrees/w1", "relpath": "AGENTS.md"},
            local_wt_file: {"kind": "path", "status": "resolved", "prefix": "tack",
                            "root": str(overlay), "via": "checkout", "location": str(self.tack.resolve()),
                            "relpath": ".worktrees/w1/AGENTS.md"},
        }
        seen = []
        def git(argv, **kwargs):
            seen.append(argv)
            return subprocess.run(argv, **kwargs)
        events, diagnostics = context_events.collect(
            self.conn, {"tack": overlay}, D(2026, 9, 1), D(2026, 9, 10), self.env,
            run=git, run_names=resolve_run(answers))
        self.assertEqual(diagnostics, [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:3], ["git", "-C", str(self.tack.resolve())])
        self.assertEqual(seen[0][-2:], ["--", "AGENTS.md"])
        self.assertTrue(any(event["text"].startswith("tack ") and event["text"].endswith("tighten rules")
                            for event in events if event["kind"] == "instruction_commit"))

    def test_unresolved_instruction_paths_diagnose_without_unrelated_noise(self):
        self.conn.execute("UPDATE context_files SET project = 'tack'")
        self.conn.execute("INSERT INTO context_files VALUES ('codex', 'other', 'project', '/other/x', 1, 1, '')")
        self.conn.execute("INSERT INTO context_files VALUES ('codex', '', 'global', '/home/x', 1, 1, '')")
        for status in ("unregistered", "ambiguous", "invalid"):
            with self.subTest(status=status):
                answers = self.path_answers()
                answers[str(self.tack / "AGENTS.md")] = {"kind": "path", "status": status}
                events, diagnostics = context_events.collect(self.conn, {"tack": self.tack},
                    D(2026, 9, 1), D(2026, 9, 10), self.env, run_names=resolve_run(answers))
                self.assertEqual(len(diagnostics), 1)
                self.assertEqual((diagnostics[0]["kind"], diagnostics[0]["project"]),
                                 ("context_unavailable", "tack"))
                self.assertIn(status, diagnostics[0]["error"])
                self.assertTrue(any(event["kind"] == "model" for event in events))

    def test_path_batch_failure_keeps_other_events_and_findings(self):
        failing = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", "path source outage")
        events, diagnostics = context_events.collect(self.conn, {"tack": self.tack},
            D(2026, 9, 1), D(2026, 9, 10), self.env, run_names=failing)
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["source"], "instruction_paths")
        self.assertIn("path source outage", diagnostics[0]["error"])
        finding = {"series": {"harness": "codex"}, "first_day": "2026-09-05",
                   "baseline": {"to": "2026-09-04"}}
        attached = context_events.attach(finding, events, diagnostics)
        self.assertFalse(attached["explanations_complete"])
        self.assertTrue(any(event["kind"] == "model" for event in attached["possible_explanations"]))

    def test_attach_filters_by_window_and_harness(self):
        events = [{"kind": "harness_version", "harness": "codex", "day": "2026-09-05", "text": "a"},
                  {"kind": "harness_version", "harness": "claude-code", "day": "2026-09-05", "text": "b"},
                  {"kind": "instruction_commit", "harness": None, "day": "2026-09-04", "text": "c"},
                  {"kind": "model", "harness": "codex", "day": "2026-08-01", "text": "d"}]
        finding = {"series": {"harness": "codex"}, "first_day": "2026-09-05",
                   "baseline": {"to": "2026-09-04"}}
        attached = context_events.attach(dict(finding), events, [])
        self.assertEqual([event["text"] for event in attached["possible_explanations"]], ["a", "c"])
        self.assertTrue(attached["explanations_complete"])
        failed = context_events.attach(dict(finding), events,
                                       [{"kind": "context_unavailable", "source": "instruction_commit"}])
        self.assertFalse(failed["explanations_complete"])


class DashboardContextTests(unittest.TestCase):
    setUp = ContextEventTests.setUp
    path_answers = ContextEventTests.path_answers
    def test_collect_buckets_days_in_the_given_zone(self):
        at = int(datetime.datetime(2026, 9, 20, 2, 30, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        self.conn.execute("UPDATE sessions SET start_ms = ?, harness_version = 'v'", (at,))
        for tz, wanted, tzname in ((datetime.timezone.utc, "2026-09-20", "UTC"),
                (zoneinfo.ZoneInfo("America/New_York"), "2026-09-19", "America/New_York")):
            def run(argv, **kwargs):
                self.assertEqual(kwargs["env"]["TZ"], tzname)
                return subprocess.CompletedProcess(argv, 0, "", "")
            events, _ = context_events.collect(self.conn, {"tack": self.tack}, D(2026,9,19),
                D(2026,9,20), self.env, run=run, run_names=resolve_run(self.path_answers()), tz=tz)
            self.assertEqual([e["day"] for e in events if e["kind"] == "harness_version"], [wanted])

    def test_instruction_roots_resolves_the_given_projects(self):
        answers = {p: {"status": "resolved", "kind": "prefix", "prefix": p, "root": "/d/"+p}
                   for p in ("lore", "hq")}
        def run(argv, **kwargs):
            self.assertEqual(set(kwargs["input"].split()), {"lore", "hq"})
            return resolve_run(answers)(argv, **kwargs)
        roots, diagnostics = context_events.instruction_roots({}, run=run, projects=("lore", "hq"))
        self.assertEqual(set(roots), {"lore", "hq"})
        self.assertEqual(diagnostics, [])

    def test_day_bounds_are_local_midnights(self):
        for tz, suffix in ((zoneinfo.ZoneInfo("America/New_York"), "-04:00"),
                           (datetime.timezone.utc, "Z")):
            self.assertEqual(context_events.day_bounds(D(2026,9,20), D(2026,9,26), tz),
                ("2026-09-20T00:00:00"+suffix, "2026-09-27T00:00:00"+suffix))

    def test_instruction_commits_near_both_local_boundaries(self):
        for at in ("2026-09-19T23:50:00-04:00", "2026-09-20T00:10:00-04:00",
                   "2026-09-26T22:00:00-04:00", "2026-09-27T00:10:00-04:00"):
            (self.tack / "AGENTS.md").write_text(at)
            self.git.commit(at, at)
        events, diagnostics = context_events.collect(self.conn, {"tack": self.tack},
            D(2026,9,20), D(2026,9,26), self.env, run_names=resolve_run(self.path_answers()),
            tz=zoneinfo.ZoneInfo("America/New_York"))
        self.assertEqual(diagnostics, [])
        self.assertEqual(sorted(e["day"] for e in events if e["kind"] == "instruction_commit"),
                         ["2026-09-20", "2026-09-26"])

    def test_collect_reports_unresolved_paths_only_for_the_given_projects(self):
        self.conn.execute("UPDATE context_files SET path='/missing/AGENTS.md', project='dots'")
        for projects, count in ((context_events.INSTRUCTION_PROJECTS, 1), (("lore",), 0)):
            _, diagnostics = context_events.collect(self.conn, {}, D(2026,9,1), D(2026,9,10),
                self.env, run_names=resolve_run({}), projects=projects)
            self.assertEqual(len(diagnostics), count)
