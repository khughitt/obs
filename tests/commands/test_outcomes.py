"""`obs outcomes report | candidates | judge` end to end, through the binary."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from obs.evidence import followups  # noqa: E402
from obs.index import db  # noqa: E402
from obs.work import names  # noqa: E402
from obs.commands import outcomes  # noqa: E402
from support import cohort_fixture  # noqa: E402
from obs.outcomes import report  # noqa: E402
from support.dashboard_fixtures import _insert, add_file, add_session  # noqa: E402
from support.git_fixture import GitFixture  # noqa: E402
from support.subprocess_env import subprocess_env  # noqa: E402
from support.tasks_stubs import scratch  # noqa: E402

GOOD = {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
        "rubric": followups.RUBRIC, "judge": "j"}
# A stand-in `tasks show <id>`: the judge's text for the two fixture tasks.
FAKE_TASKS = """#!/usr/bin/env python3
import json, sys
texts = {"a-000001": {"title": "Build x", "body": "c", "notes": [{"text": "a concerned note"}]},
         "a-000002": {"title": "Fix x", "body": "see a-000001", "notes": [{"text": "n1"}]}}
if sys.argv[1] == "resolve":
    task_id = sys.stdin.read().strip()
    print(json.dumps({"results": [{"input": task_id, "kind": "id", "status": "resolved",
        "id": task_id, "prefix": "a", "root": "/a"}], "warnings": []}))
else:
    assert sys.argv[1] == "show", sys.argv
    print(json.dumps({"task": {"id": sys.argv[2], **texts[sys.argv[2]]}}))
"""


class OutcomesCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "obs"
        db.open_index(self.state).close()
        self.judgments = self.state / followups.FILE

    def obs(self, *args, env=None):
        return subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state), *args],
                              capture_output=True, text=True,
                              env=subprocess_env(self.dir, **(env or {})))

    def assertCleanFailure(self, result, *needles):
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        error = json.loads(result.stderr)["error"]   # outcomes default to json
        self.assertEqual(error["kind"], "outcomes_failed")
        for needle in needles:
            self.assertIn(needle, error["detail"])

    def one_candidate(self):
        """a-000002 mentions a-000001 and was created after its first eligible close."""
        conn = db.open_index(self.state)
        try:
            for task, created in (("a-000001", 1000), ("a-000002", 7000)):
                _insert(conn, "task_records", project="a", task_id=task, status="todo", title="t",
                        created_ms=created, child_count=0, indexed_at_ms=0)
            _insert(conn, "outcome_tasks", task_id="a-000001", first_close_ms=6000, window_complete=1,
                    reopens=0, reopens_excluded=0, dispositions=None, authorship="{}")
            _insert(conn, "task_mentions", task_id="a-000002", mentioned="a-000001", field="body")
        finally:
            conn.close()

    def fake_tasks(self):
        bin_dir = self.dir / "bin"; bin_dir.mkdir()
        script = bin_dir / "tasks"
        script.write_text(FAKE_TASKS)
        script.chmod(0o755)
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    # report

    def test_report_on_an_empty_index(self):
        result = self.obs("outcomes", "report")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        self.assertEqual(found["measures"]["m1"]["series"], 0)
        self.assertEqual(found["evidence"], "inferred")

    def test_report_takes_project_and_since_as_report_does(self):
        for since in ("7d", "2w", "2026-09-13"):
            result = self.obs("outcomes", "report", "--project", "a", "--since", since)
            self.assertEqual(result.returncode, 0, (since, result.stderr))
        result = self.obs("outcomes", "report", "--since", "7")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--since", result.stderr)

    def test_until_before_since_and_a_cohort_without_both_bounds_are_usage_errors(self):
        for args, needle in ((("--since", "2026-09-10", "--until", "2026-09-09"), "--until is before --since"),
                             (("--cohort", "--since", "2026-09-10"), "--cohort needs both"),
                             (("--cohort", "--until", "2026-09-10"), "--cohort needs both")):
            result = self.obs("outcomes", "report", *args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn(needle, result.stderr)
        self.assertEqual(self.obs("outcomes", "report", "--since", "2026-09-10", "--until", "2026-09-10",
                                  "--cohort").returncode, 0)

    def test_units_with_pretty_output_is_a_usage_error(self):
        result = self.obs("--pretty", "outcomes", "report", "--units")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--units is JSON only", result.stderr)
        result = self.obs("outcomes", "report", "--units", env={"OBS_FORMAT": "pretty"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("--units is JSON only", result.stderr)
        self.assertEqual(self.obs("--json", "outcomes", "report", "--units").returncode, 0)

    def test_report_on_rows_derived_before_first_start_is_a_clean_error(self):
        conn = db.open_index(self.state)
        try:
            _insert(conn, "outcome_derivations", derived_at_ms=1, versions="{}", counts="{}")
            conn.commit()
        finally:
            conn.close()
        self.assertCleanFailure(self.obs("outcomes", "report"), "predate first_start_ms", "run obs index")

    def test_stale_attribution_is_a_clean_error(self):
        conn = db.open_index(self.state)
        try:
            _insert(conn, "outcome_derivations", derived_at_ms=1,
                    versions='{"tasks": 2, "authorship": "authorship-v3", "claims": "claims-v4"}', counts="{}")
            conn.commit()
        finally:
            conn.close()
        for name in ("bin", "home", "config"):
            (self.dir / name).mkdir()
        env = {"PATH": str(self.dir / "bin"), "HOME": str(self.dir / "home"),
               "XDG_CONFIG_HOME": str(self.dir / "config")}
        result = subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state),
                                 "outcomes", "report"], capture_output=True, text=True, env=env)
        self.assertCleanFailure(result, "run obs index")

    def test_a_never_derived_index_from_before_first_start_reports_empty(self):
        conn = db.open_index(self.state)
        try:
            conn.execute("ALTER TABLE outcome_tasks DROP COLUMN first_start_ms")
            conn.commit()
        finally:
            conn.close()
        result = self.obs("outcomes", "report", "--since", "2026-09-10", "--until", "2026-09-10", "--cohort",
                          "--units")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        self.assertEqual((found["measures"]["m4"]["tasks"], found["units"]), (0, []))

    def test_a_populated_cohort_report_recounts_from_its_unit_rows(self):
        # The producer half of the producer-to-consumer check: the report
        # tack's flow-outcome-verdict reads, from the binary, over a populated cohort.
        cohort_fixture.build(self.state)
        result = self.obs("--json", "outcomes", "report", "--since", cohort_fixture.SINCE,
                          "--until", cohort_fixture.UNTIL, "--cohort", "--units")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        self.assertEqual(sorted(row["task"] for row in found["units"]),
                         [f"a-00010{i}" for i in range(1, 7)] + [f"a-00020{i}" for i in range(1, 7)])
        self.assertEqual(found["coverage"]["cohort_unknown_start"], 1)
        self.assertNotIn("m4", found["unvalidated"]["measures"])
        rows = cohort_fixture.shown(found["comparisons"], "skill:flow", "m4_defective")
        self.assertEqual(cohort_fixture.recount(found["units"], "skill:flow", lambda u: int(u["defects"] > 0)),
                         rows)
        [row] = rows.values()
        self.assertEqual(row, {"units": 12, "unassigned": 0,
                               "cells": {True: {"n": 6, "sum": 2}, False: {"n": 6, "sum": 1}}})
        evidence = {link["evidence"] for row in found["units"] for link in row["links"]}
        self.assertEqual(evidence, {"recorded", "inferred"})

    def test_report_renders_text_under_pretty(self):
        # JSON unflagged, text under OBS_FORMAT=pretty or --pretty, --json wins over the env
        self.assertIsInstance(json.loads(self.obs("outcomes", "report").stdout), dict)
        for result in (self.obs("--pretty", "outcomes", "report"),
                       self.obs("outcomes", "report", env={"OBS_FORMAT": "pretty"})):
            self.assertEqual(result.returncode, 0, result.stderr)
            with self.assertRaises(json.JSONDecodeError):
                json.loads(result.stdout)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[0], "outcomes evidence=inferred")
            self.assertIn("m1 rounds to acceptance: series=0 censored=0 accepted=0 mean_revisions=- "
                          "[unvalidated: E1]", lines)
            # never derived: no links were made under the validated rubric
            self.assertIn("m4 defects after close: tasks=0 with_defects=0 defects=0 [unvalidated: E2]", lines)
            self.assertIn("comparisons: -", lines)
            self.assertIn("skill comparisons: factors=0 with_shown=0", lines)
        self.assertIsInstance(json.loads(self.obs("--json", "outcomes", "report",
                                                  env={"OBS_FORMAT": "pretty"}).stdout), dict)

    def test_render_counts_comparisons_shown_and_suppressed_per_factor(self):
        found = json.loads(self.obs("outcomes", "report").stdout)
        found["measures"]["m1"].update(series=3, censored=1, revisions=[0, 2])
        found["measures"]["m3"] = {"1": {"rank1": 2, "rank2": 0}}
        found["coverage"]["series"] = {"recorded": {"complete": 2, "truncated": {"gap": 1}}}
        found["coverage"]["links"] = {"defect": {"claimed": 1, "inferred": 2}}
        found["comparisons"] = [
            {"factor": "effort", "suppressed": True, "suppressed_reason": "unassigned"},
            {"factor": "harness", "suppressed": False, "suppressed_reason": None},
            {"factor": "harness", "suppressed": True, "suppressed_reason": "unvalidated:E1"},
            {"factor": "model", "suppressed": True, "suppressed_reason": "unassigned"},
            *({"factor": "skill:flow", "suppressed": False, "suppressed_reason": None} for _ in range(3)),
            {"factor": "skill:tasks", "suppressed": False, "suppressed_reason": None},
            {"factor": "skill:tasks", "suppressed": True, "suppressed_reason": "unassigned"},
            *({"factor": f"skill:s{i}", "suppressed": False, "suppressed_reason": None} for i in range(1, 5)),
            {"factor": "skill:idle", "suppressed": True, "suppressed_reason": "unassigned"},
        ]
        lines = report.render(found).splitlines()
        self.assertLessEqual(len(lines), 20)
        self.assertIn("m1 rounds to acceptance: series=3 censored=1 accepted=2 mean_revisions=1.00 "
                      "[unvalidated: E1]", lines)
        self.assertIn("m3 findings per round: round1 rank1=2 rank2=0 [unvalidated: E1]", lines)
        self.assertIn("coverage series: recorded complete=2 truncated=1", lines)
        self.assertIn("coverage links: defect=3", lines)
        self.assertIn("comparisons: harness shown=1 suppressed=1; model shown=0 suppressed=1; "
                      "effort shown=0 suppressed=1", lines)
        self.assertIn("skill comparisons: factors=7 with_shown=6; skill:flow shown=3 suppressed=0; "
                      "skill:s1 shown=1 suppressed=0; skill:s2 shown=1 suppressed=0; "
                      "skill:s3 shown=1 suppressed=0; skill:s4 shown=1 suppressed=0", lines)
        self.assertIn("suppressed by reason: unassigned=4 unvalidated:E1=1", lines)
        self.assertTrue(any(line.startswith("limitation m4: no exposure") for line in lines))

    def test_report_without_an_index_is_a_clean_error_and_creates_nothing(self):
        self.state = self.dir / "fresh"
        self.state.mkdir(mode=0o700)
        self.assertCleanFailure(self.obs("outcomes", "report"), "obs index")
        self.assertEqual(list(self.state.iterdir()), [])

    # judge

    def test_judge_rejects_an_invalid_file_and_writes_nothing(self):
        bad = self.dir / "bad.jsonl"
        bad.write_text(json.dumps({**GOOD, "kind": "bug"}) + "\n")
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(bad)), "a-000002")
        self.assertFalse(self.judgments.exists())

    def test_judge_appends_and_reports_the_count(self):
        good = self.dir / "good.jsonl"
        good.write_text(json.dumps(GOOD) + "\n\n" + json.dumps({**GOOD, "followup": "a-000003", "kind": "none"}) + "\n")
        result = self.obs("outcomes", "judge", "--input", str(good))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"judged": 2})
        self.assertEqual(len(followups.load_judgments(self.state, names.IDENTITY)), 2)
        self.assertEqual(stat.S_IMODE(os.stat(self.judgments).st_mode), 0o600)

    def test_judge_pretty_prints_key_value(self):
        good = self.dir / "good.jsonl"
        good.write_text(json.dumps(GOOD) + "\n")
        result = self.obs("--pretty", "outcomes", "judge", "--input", str(good))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "judged=1\n", ""))

    def test_judge_refuses_an_edited_judgments_file_unchanged(self):
        edited = (json.dumps(GOOD) + "\n" + json.dumps({**GOOD, "kind": "bogus"}) + "\n").encode()
        self.judgments.write_bytes(edited)
        good = self.dir / "good.jsonl"
        good.write_text(json.dumps({**GOOD, "followup": "a-000003"}) + "\n")
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(good)), f"{self.judgments}:2")
        self.assertEqual(self.judgments.read_bytes(), edited)

    def test_judge_names_the_line_of_a_torn_row_that_parses(self):
        # the last row is whole JSON but lacks its newline: an append would glue onto it
        torn = (json.dumps(GOOD) + "\n" + json.dumps({**GOOD, "followup": "a-000003"})).encode()
        self.judgments.write_bytes(torn)
        good = self.dir / "good.jsonl"
        good.write_text(json.dumps(GOOD) + "\n")
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(good)),
                                f"{self.judgments}:2", "torn")
        self.assertEqual(self.judgments.read_bytes(), torn)

    def test_judge_names_the_input_line_that_does_not_parse(self):
        bad = self.dir / "bad.jsonl"
        bad.write_text(json.dumps(GOOD) + "\n" + '{"followup": "a-00\n')
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(bad)), f"{bad}:2")
        self.assertFalse(self.judgments.exists())

    def test_judge_refuses_a_torn_judgments_file_unchanged(self):
        torn = (json.dumps(GOOD) + "\n" + '{"followup": "a-00').encode()
        self.judgments.write_bytes(torn)
        good = self.dir / "good.jsonl"
        good.write_text(json.dumps(GOOD) + "\n")
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(good)), f"{self.judgments}:2")
        self.assertEqual(self.judgments.read_bytes(), torn)

    def test_judge_missing_input_is_a_clean_error(self):
        self.assertCleanFailure(self.obs("outcomes", "judge", "--input", str(self.dir / "absent.jsonl")))

    def test_pretty_failure_is_one_line(self):
        bad = self.dir / "bad.jsonl"
        bad.write_text("[]\n")
        result = self.obs("--pretty", "outcomes", "judge", "--input", str(bad))
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertTrue(result.stderr.startswith("obs: "))
        self.assertEqual(len(result.stderr.splitlines()), 1)

    # candidates

    def test_candidates_skip_alias_judgments_without_writing_cache_or_ledger(self):
        cohort_fixture.build(self.state)
        conn = db.open_index(self.state)
        _insert(conn, "task_mentions", task_id="a-000901", mentioned="a-000102", field="body")
        self.assertEqual(followups.candidates(conn, []), [{"followup": "a-000901", "concerned": "a-000102"}])
        conn.close()
        root, env, _ = scratch(self, {})
        overrides = root / "resolve.json"
        overrides.write_text(json.dumps({"old": {"kind": "prefix", "status": "resolved",
                                                   "prefix": "a", "root": "/d/a"}}))
        env["FAKE_RESOLVE"] = str(overrides)
        followups.append_judgments(self.state, [{**GOOD, "followup": "old-000901",
                                               "concerned": "old-000102", "kind": "none"}])
        before = self.judgments.read_bytes()
        out = self.dir / "c.jsonl"
        result = self.obs("outcomes", "candidates", "--out", str(out), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["candidates"], 0)
        self.assertEqual(out.read_bytes(), b"")
        self.assertEqual(self.judgments.read_bytes(), before)
        conn = db.open_index_readonly(self.state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)

    def test_candidates_resolver_failure_is_clean_and_preserves_export(self):
        followups.append_judgments(self.state, [GOOD])
        before = self.judgments.read_bytes()
        root, env, _ = scratch(self, {})
        (root / "bin" / "tasks").write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
        out = self.dir / "c.jsonl"
        out.write_text("keep\n")
        self.assertCleanFailure(self.obs("outcomes", "candidates", "--out", str(out), env=env), "boom")
        self.assertEqual(out.read_text(), "keep\n")
        self.assertEqual(self.judgments.read_bytes(), before)

    def test_candidates_before_names_table_fail_cleanly_without_initializing(self):
        conn = db.open_index(self.state)
        conn.execute("DROP TABLE names")
        conn.close()
        followups.append_judgments(self.state, [GOOD])
        out = self.dir / "c.jsonl"
        self.assertCleanFailure(self.obs("outcomes", "candidates", "--out", str(out)), "no such table: names")
        self.assertFalse(out.exists())
        conn = db.open_index_readonly(self.state)
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name = 'names'").fetchall(), [])
        conn.close()
        # Initialization remains a writable-open operation, with no schema version bump.
        conn = db.open_index(self.state)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)
        conn.close()

    def test_candidates_file_is_private(self):
        out = self.dir / "c.jsonl"
        result = self.obs("outcomes", "candidates", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"candidates": 0, "out": str(out)})
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)

    def test_candidates_pretty_prints_key_value(self):
        out = self.dir / "c.jsonl"
        result = self.obs("--pretty", "outcomes", "candidates", "--out", str(out))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f"candidates=0 out={out}\n", ""))

    def test_candidates_export_both_tasks_text_through_tasks_show(self):
        self.one_candidate()
        out = self.dir / "c.jsonl"
        out.write_text("stale\n"); out.chmod(0o644)
        result = self.obs("outcomes", "candidates", "--out", str(out), env=self.fake_tasks())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"candidates": 1, "out": str(out)})
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(rows, [{"followup": "a-000002", "concerned": "a-000001",
                                 "followup_text": {"title": "Fix x", "body": "see a-000001", "notes": ["n1"]},
                                 "concerned_text": {"title": "Build x", "body": "c",
                                                    "notes": [{"at": None, "text": "a concerned note"}]}}])
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_export_task_text_follows_alias_and_refuses_mismatched_show(self):
        env = self.fake_tasks()
        script = self.dir / "bin" / "tasks"
        script.write_text(FAKE_TASKS.replace('"id": task_id', '"id": "a-000001"'))
        with patch.dict(os.environ, env):
            self.assertEqual(outcomes.show_task("old-000001")["title"], "Build x")
            script.write_text(script.read_text().replace('"id": sys.argv[2]', '"id": "a-000002"'))
            with self.assertRaisesRegex(ValueError, "tasks defect"):
                outcomes.show_task("old-000001")

    def test_candidates_use_existing_worktree_checkout_fall_back_when_removed_and_memoize(self):
        wt_live = self.dir / "wt-live"
        wt_live.mkdir()
        (wt_live / ".git").write_text("gitdir: /a/.git/worktrees/wt-live\n")
        wt_removed = self.dir / "wt-removed"
        conn = db.open_index(self.state)
        try:
            _insert(conn, "task_records", project="a", task_id="a-000001", status="done", title="t",
                    created_ms=1000, child_count=0, indexed_at_ms=0, checkout=str(wt_live))
            _insert(conn, "task_records", project="a", task_id="a-000002", status="todo", title="t",
                    created_ms=7000, child_count=0, indexed_at_ms=0, checkout=str(wt_removed))
            _insert(conn, "task_records", project="a", task_id="a-000003", status="todo", title="t",
                    created_ms=8000, child_count=0, indexed_at_ms=0, checkout=None)
            _insert(conn, "outcome_tasks", task_id="a-000001", first_close_ms=6000, window_complete=1,
                    reopens=0, reopens_excluded=0, dispositions=None, authorship="{}")
            _insert(conn, "task_mentions", task_id="a-000002", mentioned="a-000001", field="body")
            _insert(conn, "task_mentions", task_id="a-000003", mentioned="a-000001", field="body")
            conn.commit()
        finally:
            conn.close()
        for name in ("bin-wt", "home", "config"):
            (self.dir / name).mkdir()
        calls = self.dir / "calls.jsonl"
        mismatch = self.dir / "mismatch"
        script = self.dir / "bin-wt" / "tasks"
        script.write_text(f"""#!{sys.executable}
import json, pathlib, sys
texts = {{"a-000001": {{"title": "Build x", "body": "in worktree", "notes": []}},
         "a-000002": {{"title": "Fix x", "body": "see a-000001", "notes": [{{"text": "n1"}}]}},
         "a-000003": {{"title": "Extend x", "body": "also a-000001", "notes": [{{"text": "n2"}}]}}}}
args = sys.argv[1:]
if args[0] == "resolve":
    for task_id in sys.stdin.read().splitlines():
        if task_id:
            rows = [{{"input": task_id, "kind": "id", "status": "resolved",
                      "id": task_id, "prefix": "a", "root": "/a"}}]
            print(json.dumps({{"results": rows, "warnings": []}}))
    sys.exit(0)
with open({str(calls)!r}, "a") as handle:
    handle.write(json.dumps(args) + "\\n")
if args[:2] == ["-C", {str(wt_live)!r}] and args[2:] == ["show", "a-000001"]:
    task_id = "a-000999" if pathlib.Path({str(mismatch)!r}).exists() else "a-000001"
    print(json.dumps({{"task": {{"id": task_id, **texts["a-000001"]}}}}))
elif args == ["show", "a-000002"] or args == ["show", "a-000003"]:
    print(json.dumps({{"task": {{"id": args[1], **texts[args[1]]}}}}))
else:
    sys.stderr.write(f"task_not_found: {{args}}\\n")
    sys.exit(1)
""")
        script.chmod(0o755)
        env = {"PATH": str(self.dir / "bin-wt"), "HOME": str(self.dir / "home"),
               "XDG_CONFIG_HOME": str(self.dir / "config")}
        out = self.dir / "c.jsonl"
        result = subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state),
                                 "outcomes", "candidates", "--out", str(out)],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"candidates": 2, "out": str(out)})
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(rows, [
            {"followup": "a-000002", "concerned": "a-000001",
             "followup_text": {"title": "Fix x", "body": "see a-000001", "notes": ["n1"]},
             "concerned_text": {"title": "Build x", "body": "in worktree", "notes": []}},
            {"followup": "a-000003", "concerned": "a-000001",
             "followup_text": {"title": "Extend x", "body": "also a-000001", "notes": ["n2"]},
             "concerned_text": {"title": "Build x", "body": "in worktree", "notes": []}},
        ])
        logged = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(logged, [
            ["show", "a-000002"],
            ["-C", str(wt_live), "show", "a-000001"],
            ["show", "a-000003"],
        ])
        mismatch.write_text("1")
        bad_out = self.dir / "bad.jsonl"
        bad = subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state),
                              "outcomes", "candidates", "--out", str(bad_out)],
                             capture_output=True, text=True, env=env)
        self.assertCleanFailure(bad, "tasks defect")
        self.assertFalse(bad_out.exists())

    def test_candidates_skip_pairs_already_judged_none_included(self):
        self.one_candidate()
        followups.append_judgments(self.state, [{**GOOD, "kind": "none"}])
        out = self.dir / "c.jsonl"
        result = self.obs("outcomes", "candidates", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["candidates"], 0)

    def test_candidates_refuse_a_torn_judgments_file_and_write_no_export(self):
        self.one_candidate()
        self.judgments.write_text(json.dumps(GOOD) + "\n" + '{"followup": "a-00')
        out = self.dir / "c.jsonl"
        self.assertCleanFailure(self.obs("outcomes", "candidates", "--out", str(out)), f"{self.judgments}:2")
        self.assertFalse(out.exists())

    def test_candidates_never_write_through_a_symlink(self):
        target = self.dir / "elsewhere"
        target.write_text("keep\n")
        out = self.dir / "c.jsonl"
        out.symlink_to(target)
        self.assertCleanFailure(self.obs("outcomes", "candidates", "--out", str(out)))
        self.assertEqual(target.read_text(), "keep\n")


class OverridesCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "obs"
        self.home = self.dir / "home"
        self.home.mkdir()

    def run_obs(self, *args, extra_env=None):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "USER": "fixture"}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state), *args],
            capture_output=True, text=True, env=env,
        )

    def test_overrides_json_pretty_filters_and_usage_errors(self):
        conn = db.open_index(self.state)
        try:
            _insert(conn, "task_records", project="nexc", task_id="nexc-03c635", status="done",
                    title="t", child_count=0, indexed_at_ms=0, evidence_version=12)
            _insert(conn, "task_events", task_id="nexc-03c635", note_index=0,
                    at_ms=1796810000000, kind="gate", state="implementing", detail=".worktrees/nexc-03c635",
                    evidence_class="claimed")
            _insert(conn, "task_events", task_id="nexc-03c635", note_index=1,
                    at_ms=1796810100000, kind="arm_override", state="flow-default",
                    detail=json.dumps({"trial": "flow-default", "reason": "note-only round"}),
                    evidence_class="claimed")
            _insert(conn, "task_events", task_id="nexc-03c635", note_index=2,
                    at_ms=1796810200000, kind="close", state="done", detail=None,
                    evidence_class="observed")
            conn.commit()
        finally:
            conn.close()
        out = self.run_obs("outcomes", "overrides", "--since", "2026-12-06", "--until", "2026-12-12")
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual(payload["totals"]["blocked_overrides"], 1)
        self.assertEqual(payload["weeks"][0]["projects"][0]["blocked_overrides"][0]["reason"], "note-only round")

        pretty = self.run_obs("outcomes", "overrides", "--pretty", "--project", "nexc",
                              "--since", "2026-12-06", "--until", "2026-12-12")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn("nexc-03c635", pretty.stdout)
        self.assertIn("note-only round", pretty.stdout)

        bad = self.run_obs("outcomes", "overrides", "--since", "2026-12-12", "--until", "2026-12-06")
        self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertIn("--until is before --since", bad.stderr)

    def exposure_fixture(self):
        """A flows checkout with one stamped skill commit and a unit whose session loaded it."""
        stamp = f"<!-- flow-render 1; inputs sha256:{'a' * 64}; body sha256:{'b' * 64}. -->"
        flows = GitFixture(self.home / "flows")
        skill = flows.root / "skills/flow/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: flow\n---\n{stamp}\n")
        commit = flows.commit("skill", "2026-12-07T00:00:00Z")
        transcript = self.home / "s1.jsonl"
        transcript.write_text(json.dumps({"timestamp": "2026-12-07T09:00:00Z", "content": skill.read_text()}) + "\n")
        conn = db.open_index(self.state)
        try:
            add_file(conn, 1, "claude-code", path=str(transcript))
            add_session(conn, 1, "claude-code", "s1", "nexc", 0, 1)
            _insert(conn, "task_records", project="nexc", task_id="nexc-03c635", status="done",
                    title="t", child_count=0, indexed_at_ms=0, evidence_version=12)
            for index, (at_ms, kind, state) in enumerate(
                    ((1796810000000, "gate", "implementing"), (1796810200000, "close", "done"))):
                _insert(conn, "task_events", task_id="nexc-03c635", note_index=index, at_ms=at_ms, kind=kind,
                        state=state, session_key="claude-code:s1", evidence_class="claimed")
            conn.commit()
        finally:
            conn.close()
        return flows, commit

    def register(self, **projects):
        path = self.home / ".config/tasks/projects.toml"
        path.parent.mkdir(parents=True)
        path.write_text("[projects]\n" + "".join(f'{prefix} = "{root}"\n' for prefix, root in projects.items()))

    def test_skill_exposure_json_pretty_and_usage_errors(self):
        flows, commit = self.exposure_fixture()
        self.register(flows=flows.root)
        window = ("--since", "2026-12-06", "--until", "2026-12-12")
        out = self.run_obs("outcomes", "skill-exposure", *window)
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual([(row["commit"], row["one"]) for row in payload["revisions"]], [(commit, ["nexc-03c635"])])
        self.assertEqual(payload["window"], {"since": "2026-12-06", "until": "2026-12-12", "project": None})
        pretty = self.run_obs("outcomes", "skill-exposure", "--pretty", "--project", "nexc", *window)
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn(f"commit={commit[:12]}", pretty.stdout)
        self.assertIn("  one: nexc-03c635", pretty.stdout)
        bad = self.run_obs("outcomes", "skill-exposure", "--since", "2026-12-12", "--until", "2026-12-06")
        self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertIn("--until is before --since", bad.stderr)

    def test_skill_exposure_without_a_registered_flows_checkout_fails(self):
        self.exposure_fixture()
        out = self.run_obs("outcomes", "skill-exposure")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertIn("no flows checkout in the tasks project registry", json.loads(out.stderr)["error"]["detail"])

    def test_overrides_missing_index_fails_read_only(self):
        out = self.run_obs("outcomes", "overrides")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "outcomes_failed")
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
