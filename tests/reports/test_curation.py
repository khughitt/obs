"""Curation comparisons use distinct projects, modes, clocks and records history."""
import json
import re
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.reports import curation
from obs.views import style, table


def run(project, key, mode, **extra):
    return dict(project=project, run_id=key, target="tasks", mode=mode, status="completed",
                filters=[], scope="group", coverage=dict(eligible=4, selected=2, judged=1,
                limits=["1 skipped"], unit="task"), completed_at="2026-02-01T00:00:00Z",
                snapshot_at=None, records_revision=None, code_revision=None, **extra)


class History(unittest.TestCase):
    def test_group_retry_and_superseded_pass_survive_as_one_per_project(self):
        a = run("a", "group", "sample")
        b = run("b", "group", "sample")
        old = dict(run("a", "late", "sample"), completed_at="2025-01-01T00:00:00Z",
                   recorded_at="2026-04-01T00:00:00Z")
        grouped = curation.index_runs([a, old, b, a])
        self.assertEqual(len(grouped), 3)
        self.assertEqual(grouped["a", "late"]["completed_at"], "2025-01-01T00:00:00Z")
        with self.assertRaises(ValueError):
            curation.index_runs([a, dict(a, scope="other")])

    def test_unavailable_history_never_becomes_no_pass(self):
        row = dict(project="a", history="unavailable", detail="unreadable log",
                   exclusions=["retired"], latest={"tasks.whole": None}, activity={})
        report = curation.render(dict(projects=[row], warnings=["registry warning"]))
        self.assertIn("History unavailable  unreadable log", report)
        self.assertIn("registry warning", report)
        self.assertNotIn("no pass", report)

    def test_render_distinguishes_limits_and_unknown_counts(self):
        item = run("a", "whole", "whole")
        report = {"warnings": [], "projects": [
            dict(project="a", history="available", exclusions=["configured skip"],
                 latest={"tasks.whole": item, "docs.review": None},
                 activity={"tasks.whole": dict(count=2, unit="tasks", window="revision"),
                           "docs.review": dict(count=None, unit="commits", reason="checkout unavailable")})]}
        text = curation.render(report)
        for token in ("configured skip", "tasks.whole", "2026-02-01", "1/4", "1 skipped",
                      "2 tasks", "no pass", "checkout unavailable"):
            self.assertIn(token, text)

    def test_aligned_activity_and_shared_notes(self):
        projects = []
        for prefix, count in (("short", 4), ("longer", 1234)):
            item = run(prefix, "pass", "sample")
            projects.append(dict(project=prefix, history="available", exclusions=[],
                latest={"tasks.whole": None, "tasks.sample": item, "docs.review": None},
                activity={
                    "tasks.whole": dict(count=0, unit="tasks", new=0, changed=0,
                                        window="last 30 days or available history"),
                    "tasks.sample": dict(count=count, unit="tasks", new=0, changed=count, window="revision"),
                    "docs.review": dict(count=count, unit="commits", window="available history"),
                }))
        text = curation.render(dict(projects=projects, warnings=[]), width=80)
        lines = text.splitlines()
        rows = [line for line in lines if line.lstrip().startswith(("tasks.", "docs."))]
        self.assertEqual(len(rows), 6)
        for line in rows:
            self.assertEqual(line.index("no pass" if "sample" not in line else "2026"), rows[0].index("no pass"))
            self.assertEqual(re.search(r" (tasks|commits)\b", line).start(), rows[0].index(" tasks"))
        self.assertIn("0 tasks", rows[0])
        self.assertRegex(rows[1], r"4 tasks +4 +1/4 +\[1\]$")
        self.assertRegex(rows[4], r"1234 tasks +1234 +1/4 +\[1\]$")
        self.assertEqual(text.count("1 skipped"), 1)
        self.assertEqual(" ".join(text.split()).count("last 30 days"), 1)
        self.assertEqual(" ".join(text.split()).count("available history"), 2)
        self.assertEqual(text.count("maintained project content"), 1)
        self.assertGreater(text.index("Activity windows"), text.rindex("docs.review"))
        self.assertTrue(all(table.display_width(line) <= 80 and line == line.rstrip() for line in lines))

    def test_narrow_rows_keep_qualifications(self):
        item = dict(run("a", "pass", "organize"), filters=["tag:docs"], scope="資料 é " * 12)
        item["coverage"].update(eligible=None)
        row = dict(project="a", history="available", exclusions=["configured skip"],
                   partial=[dict(target="code", mode="review", run_id="partial-id")],
                   latest={"tasks.organize": item, "code.review": None},
                   activity={"tasks.organize": dict(count=1, new=1, changed=0, unit="tasks",
                                                      window="estimated from snapshot"),
                             "code.review": dict(count=None, reason="missing baseline", unit="commits")})
        report = dict(projects=[row], warnings=["registry warning " * 4])
        painter = style.Painter(True, projects={"a": ("#112233", 23)})
        for width in (32, 55, 100):
            plain = curation.render(report, width=width)
            color = curation.render(report, width=width, painter=painter)
            self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", color), plain)
            self.assertTrue(all(table.display_width(line) <= width for line in plain.splitlines()), plain)
            for token in ("2026-02-01T00:00:00Z", "1/?", "tag:docs", "estimated from snapshot",
                          "configured skip", "Partial", "partial-id", "unknown", "missing baseline"):
                self.assertIn(token, " ".join(plain.split()))
            self.assertEqual(" ".join(plain.split()).count("資料 é"), 12)


class Records(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.root), GIT_CONFIG_GLOBAL="/dev/null",
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.org")
        self.git("init", "-q")
        self.assertEqual(Path(self.git("rev-parse", "--show-toplevel")), self.root)
        for args in [("--absolute-git-dir",), ("--path-format=absolute", "--git-path", "index")]:
            self.assertTrue(Path(self.git("rev-parse", *args)).resolve().is_relative_to(self.root))
        self.records = self.root / "a"
        (self.records / "tasks").mkdir(parents=True)
        self.pool = []

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True).strip()

    def task(self, key, body, note="", **data):
        ident = "a-" + key * 6
        task = dict(id=ident, status="todo", actions=[dict(action="curate", available=True)], **data)
        self.pool = [t for t in self.pool if t["id"] != ident] + [task]
        (self.records / "tasks" / (ident + ".md")).write_text(
            f"---\nid: {ident}\ntitle: Test\nupdated: {len(note)}\n---\n\n{body}\n\n## Notes\n\n{note}\n")

    def commit(self):
        self.git("add", "a")
        self.git("commit", "-qm", "update")
        return self.git("rev-parse", "HEAD")

    def measure(self, baseline, mode="whole", filters=()):
        item = dict(run("a", "pass", mode), records_revision=baseline, filters=list(filters))
        return curation.task_activity(self.records, self.pool, item, mode, self.env)

    def test_material_changes_exclude_notes_logs_and_outside_filter(self):
        self.task("a", "original")
        self.task("b", "kept")
        base = self.commit()
        self.task("a", "revised", tags=["docs"])
        self.task("b", "kept", "- curate: refined")
        self.task("c", "new", parent="a-aaaaaa")
        self.task("d", "log", source="curation:log")
        self.commit()
        got = self.measure(base)
        self.assertEqual((got["new"], got["changed"], got["count"]), (1, 1, 2))
        self.assertEqual(self.measure(base, "organize", ["tag:docs"])["count"], 1)
        self.assertEqual(self.measure(base, "organize", ["tag:other"])["count"], 0)
        self.assertIsNone(self.measure(base, "organize", ["other"])["count"])
        self.assertEqual(self.measure(self.git("rev-parse", "HEAD"))["count"], 0)
        self.assertEqual(curation.task_activity(self.records, self.pool, None, "whole", self.env)["count"], 3)

    def test_ineligible_and_missing_records(self):
        self.task("a", "will be closed")
        self.pool[-1]["status"] = "done"
        tip = self.commit()
        self.assertEqual(curation.task_activity(self.records, self.pool, None, "whole", self.env)["count"], 0)
        self.task("b", "uncommitted")
        self.assertIn("uncommitted", self.measure(tip)["reason"])

    def test_body_delimiters_depend_on_record_format(self):
        for key in "abc":
            self.task(key, "First\n## Entries\nBefore")
        second = self.records / "tasks/a-bbbbbb.md"
        second.write_text(second.read_text().replace("id:", "format: 2\nid:", 1))
        base = self.commit()
        self.task("a", "First\n## Entries\nAfter")
        second.write_text(second.read_text().replace("Before", "After"))
        self.task("c", "    First\n## Entries\nBefore")
        self.commit()
        self.assertEqual(self.measure(base)["changed"], 2)

    def test_empty_project_is_not_all_projects(self):
        cli = Path(__file__).resolve().parents[2] / "bin/obs"
        stub = self.root / "tasks"
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        result = subprocess.run([cli, "report", "curation", "--project", "", "--json"],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--project", result.stderr)

    def test_before_project_history_is_unknown(self):
        (self.records / "README.md").write_text("Empty registry")
        base = self.commit()
        self.task("a", "new")
        self.commit()
        self.assertEqual(self.measure(base)["reason"], "no comparable task records at baseline")

    def test_missing_revision_never_becomes_zero(self):
        self.task("a", "a")
        self.commit()
        for missing in (None, "--help", "a"*40):
            self.assertIsNone(self.measure(missing)["count"])

    def test_divergence_and_imports_are_distinct_from_new_tasks(self):
        self.task("a", "original")
        base = self.commit()
        self.git("switch", "-qc", "other")
        self.task("b", "another")
        other = self.commit()
        self.git("switch", "-q", "-")
        self.task("b", "imported", created="2020-01-01T00:00:00Z")
        self.commit()
        self.assertEqual(self.measure(base)["count"], 0)
        self.assertEqual(self.measure(other)["reason"], "divergent records revision")

    def test_snapshot_time_excludes_tasks_created_before_it(self):
        self.task("a", "original")
        base = self.commit()
        created = self.git("show", "-s", "--format=%cI", base)
        self.task("b", "predates snapshot", created=created)
        self.commit()
        item = dict(run("a", "whole", "whole"), records_revision=base,
                    snapshot_at="2099-01-01T00:00:00Z")
        result = curation.task_activity(self.records, self.pool, item, "whole", self.env)
        self.assertEqual(result["count"], 0)

    def test_current_candidates_and_snapshot_estimate(self):
        self.task("a", "waiting")
        self.pool[0]["actions"][0].update(available=False, reasons=[{"code": "decision_open"}])
        self.task("b", "claimed")
        self.pool[1]["actions"][0].update(available=False, reasons=[{"code": "claim_unknown"}])
        self.task("c", "parent", child_count=1)
        self.task("d", "review", source="curate-docs")
        tip = self.commit()
        for mode, expected in [("sample", 1), ("whole", 2), ("organize", 0)]:
            result = curation.task_activity(self.records, self.pool, None, mode, self.env)
            self.assertEqual(result["count"], expected)
            self.assertEqual(result["window"], "last 30 days or available history")
        self.assertEqual(self.measure(tip.upper())["count"], 0)
        item = dict(run("a", "sample", "sample"), snapshot_at="2099-01-01T00:00:00Z")
        result = curation.task_activity(self.records, self.pool, item, "sample", self.env)
        self.assertEqual((result["window"], result["base"]), ("estimated from snapshot", tip))

    def test_report_cli_combines_verified_runs_and_reuses_measures(self):
        self.task("a", "new")
        tip = self.commit()
        whole = dict(run("a", "whole", "whole"), records_revision=tip)
        sample = dict(run("a", "sample", "sample"), completed_at="2026-04-01T00:00:00Z")
        docs = dict(run("a", "doc", "review"), target="docs", code_revision="abc1234")
        latest = {"tasks.whole": whole, "tasks.sample": sample, "tasks.organize": None,
                  "docs.review": docs, "code.review": None}
        claims = dict(project="a", latest=latest, runs=[whole, sample, docs, docs],
                      history="available", exclusions=[], partial=[])
        binaries = self.root / "bin"
        binaries.mkdir()

        def tool(name, body):
            path = binaries / name
            path.write_text("#!/usr/bin/env python3\nimport sys, json\n" + body)
            path.chmod(0o755)

        tool("tasks", f"""
if sys.argv[1] == "resolve":
    print(json.dumps(dict(results=[dict(status="resolved", root={str(self.root)!r})])))
elif sys.argv[1] == "projects":
    import os
    if os.environ.get("TASKS_FORMAT") == "pretty" and "--json" not in sys.argv:
        sys.exit("unexpected table")
    print(json.dumps(dict(projects=[dict(prefix="a", records={str(self.records)!r})])))
else:
    assert sys.argv[1:] == ["-C", {str(self.records)!r}, "list", "--actions", "--json"]
    print(json.dumps(dict(tasks={self.pool!r}, warnings=[])))
""")
        tool("curation", f"""
assert sys.argv[1:] == ["last", "--include-runs", "--json", "--project", "a"]
print(json.dumps(dict(warnings=[], projects=[{claims!r}])))
""")
        tool("doc-review", """
assert sys.argv[1:] == ["--activity", "--json"]
assert json.load(sys.stdin) == {"a":["abc1234",None]}
print(json.dumps(dict(projects=dict(a=[dict(base="abc1234", commits=2),
                                       dict(base=None, commits=40)]))))
""")
        self.env["TASKS_FORMAT"] = "pretty"
        self.env["PATH"] = str(binaries) + os.pathsep + self.env["PATH"]
        cli = Path(__file__).resolve().parents[2] / "bin/obs"

        def invoke(*args):
            return subprocess.run([cli, "report", "curation", "--project", "a", *args],
                                  env=self.env, text=True, capture_output=True)

        answer = invoke("--json")
        self.assertEqual(answer.returncode, 0, answer.stderr)
        report = json.loads(answer.stdout)
        self.assertEqual(report["evidence_class"], "claimed")
        self.assertTrue(report["as_of"])
        row, = report["projects"]
        self.assertEqual(row["latest"], latest)
        self.assertEqual(len(row["runs"]), 3)
        self.assertEqual({k: v["count"] for k, v in row["activity"].items()},
                         dict(zip(latest, [0, None, 1, 2, 40])))
        pretty = invoke("--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        for token in ("tasks.whole", "tasks.sample", "missing records baseline",
                      "2 commits", "40 commits", "available history",
                      "maintained project content", "New", "Changed"):
            self.assertIn(token, " ".join(pretty.stdout.split()))
        self.assertNotIn("0 new", pretty.stdout)
        self.assertNotIn("0 changed", pretty.stdout)
        self.assertEqual(invoke("--since", "7d").returncode, 2)
        tool("curation", (binaries / "curation").read_text().replace(', "--project", "a"', ''))
        unfiltered = subprocess.run([cli, "report", "curation", "--json"], env=self.env,
                                    text=True, capture_output=True)
        self.assertEqual(unfiltered.returncode, 0, unfiltered.stderr)

        # A docs pass without its revision must not receive the all-history count.
        docs["code_revision"] = None
        offline = dict(project="b", history="unavailable", runs=[], exclusions=[],
                       detail="invalid evidence", latest={})
        tool("curation", f"print(json.dumps(dict(warnings=[], projects={[claims, offline]!r})))")
        tool("doc-review", """
assert json.load(sys.stdin) == {"a":[None,None]}
print(json.dumps(dict(projects=dict(a=[dict(base=None, commits=40),
                                       dict(base=None, commits=40)]))))
""")
        tool("tasks", (binaries / "tasks").read_text().replace("warnings=[]", "warnings=['invalid task']"))
        rows = json.loads(invoke("--json").stdout)["projects"]
        self.assertEqual(rows[1]["activity"], {})
        self.assertEqual(rows[0]["activity"]["tasks.sample"]["reason"], "invalid task")
        self.assertIsNone(rows[0]["activity"]["docs.review"]["count"])
        self.assertEqual(rows[0]["activity"]["code.review"]["count"], 40)
        tool("doc-review", "print(json.dumps(dict(projects=dict(a=[dict(base='bad')] * 2))))")
        self.assertIn("unexpected a activity baseline", invoke("--json").stderr)
        tool("tasks", "print(json.dumps(dict(results=[dict(status='unresolved')])))")
        self.assertIn("ops checkout unavailable", invoke("--json").stderr)
        tool("tasks", "sys.exit('failed lookup')")
        self.assertIn("failed lookup", invoke("--json").stderr)
