"""Curation comparisons use distinct projects, modes, clocks and records history."""
from datetime import datetime, timezone
import json
import re
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.reports import curation
from obs.views import style, table


def run(project, key, mode, **extra):
    return dict(project=project, run_id=key, target="tasks", mode=mode, status="completed",
                filters=[], scope="group", coverage=dict(eligible=4, selected=2, judged=1,
                limits=["1 skipped"], unit="task"), completed_at="2026-02-01T00:00:00Z",
                snapshot_at=None, records_revision=None, code_revision=None, **extra)


def passed(when):
    return dict(run("a", "pass", "whole"), completed_at=when)


def project(prefix, *, code=(None, 0), tasks=(None, 0), docs=(None, 0)):
    """One readable report project, each target given as (last pass, changes since)."""
    return dict(project=prefix, retired=False, history="available",
                runs=[tasks[0]] if tasks[0] else [],
                latest={"tasks.whole": tasks[0], "tasks.sample": None, "tasks.organize": None,
                        "docs.review": docs[0], "code.review": code[0]},
                activity={"tasks": dict(count=tasks[1]), "docs.review": dict(count=docs[1]),
                          "code.review": dict(count=code[1])})


def report(*projects):
    return dict(projects=list(projects), warnings=[], as_of="2026-02-10T12:00:00+00:00")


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

    def test_one_row_per_project_with_age_and_change_count(self):
        text = curation.render(report(
            project("short", code=(passed("2026-02-08T23:00:00Z"), 13), tasks=(None, 4), docs=(None, 2355)),
            project("longer", code=(None, 0), tasks=(passed("2026-02-10T00:00:00Z"), 124),
                    docs=(passed("2025-12-01T00:00:00Z"), None))), width=80)
        self.assertEqual(text.splitlines(), [
            "Project  Code        Tasks        Docs",
            "short       1d (13)  never   (4)  never (2355)",
            "longer   never  (0)     0d (124)    71d    (?)"])

    def test_unavailable_history_warns_and_never_reads_as_unreviewed(self):
        offline = dict(project="a", retired=False, history="unavailable", detail="unreadable log",
                       latest={}, activity={})
        text = curation.render(dict(report(offline), warnings=["registry warning"]))
        self.assertIn("Warning  registry warning", text)
        self.assertIn("Warning  a history unavailable: unreadable log", text)
        self.assertRegex(text, r"(?m)^a +\? +\? +\?$")
        self.assertNotIn("never", text)

    def test_retired_projects_show_only_when_named(self):
        old = dict(project("old"), retired=True)
        self.assertNotIn("old", curation.render(report(project("live"), old)))
        self.assertIn("old", curation.render(report(old)))

    def test_task_age_skips_samples_filtered_and_partial_passes(self):
        def at(when, mode, **extra):
            return dict(run("a", when, mode), completed_at=when + "T00:00:00Z", **extra)
        whole = at("2026-01-01", "whole")
        organize = at("2026-02-01", "organize")
        tagged = dict(at("2026-02-08", "organize"), filters=["tag:docs"])
        others = [tagged, at("2026-02-09", "sample"), dict(at("2026-02-09", "whole"), status="partial"),
                  dict(at("2026-02-09", "review"), target="docs")]
        self.assertIs(curation._last_task_pass([whole, *others, organize]), organize)
        self.assertIs(curation._last_task_pass([whole, *others]), whole)
        self.assertIsNone(curation._last_task_pass(others))
        row = dict(project("a"), runs=[organize, tagged])
        row["latest"]["tasks.organize"] = tagged
        self.assertRegex(curation.render(report(row)), r"(?m)^a .* 9d \(0\)")

    def test_backlog_steps_color_cells_without_changing_text(self):
        painter = style.Painter(True, projects={"a": ("#112233", 23)})
        for count, role in ((0, "muted"), (9, "muted"), (10, None), (49, None), (50, "caution"),
                            (199, "caution"), (200, "alert"), (None, None)):
            with self.subTest(count=count):
                value = report(project("a", code=(None, count)))
                color = curation.render(value, width=80, painter=painter)
                cell = f"never ({'?' if count is None else count})"
                expected = style.paint(cell, painter.role(role) if role else None, True)
                self.assertIn(expected + "  ", color)
                self.assertIn(style.paint("a", painter.project("a"), True), color)
                self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", color), curation.render(value, width=80))

    def test_narrow_terminal_labels_each_reading(self):
        value = dict(report(project("a", code=(None, 1234)), project("b")), warnings=["registry warning " * 4])
        text = curation.render(value, width=24)
        self.assertTrue(all(table.display_width(line) <= 24 for line in text.splitlines()), text)
        self.assertIn("  Code: never (1234)", text)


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
        return self.activity(item, mode)

    def activity(self, item, mode, *, filing=True):
        measure = curation._TaskMeasure("a/tasks/", self.pool, item, mode, filing)
        curation._measure_tasks(self.root, [measure], self.env, datetime.now(timezone.utc))
        return measure.result

    def collect(self, pools, calls):
        """Run real Git against the fixture, substituting only the Tasks and Ops replies."""
        read = curation._read

        def command(argv, env, **kwargs):
            if argv[0] == "git":
                calls.append(argv[3:])
                return read(argv, self.env, **kwargs)
            if argv[0] == "tasks":
                if argv[1] == "resolve":
                    return json.dumps(dict(results=[dict(status="resolved", root=str(self.root))]))
                return json.dumps(dict(tasks=pools[Path(argv[2])], warnings=[]))
            if argv[0].name == "curation":
                return json.dumps(report(*(project(name) for name in layouts)))
            self.assertEqual(argv[0].name, "doc-review")
            return json.dumps(dict(projects={name: [dict(base=None, commits=0)] * 2 for name in layouts}))

        layouts = {path.name.lstrip(":"): (path, "detached") for path in pools}
        with (patch.object(curation, "_read", command),
              patch.object(curation.task_records, "layouts", return_value=layouts)):
            rows = curation.collect(None, self.env)["projects"]
        return {row["project"]: row["activity"] for row in rows}

    def test_shared_repository_reads(self):
        self.task("a", "before")
        # A literal directory name, even when Git could take it as a pathspec.
        other = self.root / ":b" / "tasks" / "b-bbbbbb.md"
        other.parent.mkdir(parents=True)
        other.write_text("---\ntitle: Old\n---\n\nbody\n")
        self.git("add", "./:b")
        self.env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
        base = self.commit()
        del self.env["GIT_COMMITTER_DATE"]
        self.task("a", "after\nwith a second line")
        other.write_text("---\ntitle: Old\ntags: [docs]\n---\n\nbody\n")
        self.git("add", "./:b")
        tip = self.commit()
        pools = {self.records: self.pool, other.parent.parent: [dict(self.pool[0], id="b-bbbbbb")]}
        calls = []
        with patch.object(curation, "_material", wraps=curation._material) as parse:
            rows = self.collect(pools, calls)
        for name in ("tasks.whole", "tasks.sample", "tasks.organize", "tasks"):
            self.assertEqual(rows["a"][name]["changed"], 1)
            self.assertEqual(rows["b"][name].get("changed"), 0 if name == "tasks" else 1, rows["b"][name])
            self.assertEqual((rows["b"][name]["base"], rows["b"][name]["head"]), (base, tip))
        commands = [args[0] for args in calls]
        self.assertEqual(commands.count("cat-file"), 1)
        self.assertEqual(parse.call_count, 4)
        self.assertEqual(commands.count("rev-list"), 1)
        self.assertEqual(commands.count("ls-tree"), 2)
        self.assertEqual(sum("HEAD" in args for args in calls), 1)
        self.task("a", "before")
        new_tip = self.commit()
        fresh = self.collect(pools, [])["a"]["tasks"]
        self.assertEqual((fresh["head"], fresh["count"]), (new_tip, 0))

    def test_bad_blob_is_local(self):
        self.task("a", "first")
        self.task("b", "second")
        self.env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
        self.commit()
        del self.env["GIT_COMMITTER_DATE"]
        self.task("a", "updated")
        self.pool[-1]["actions"][0]["available"] = False
        self.task("b", "updated too")
        bad = self.records / "tasks/a-aaaaaa.md"
        bad.write_text("invalid header")
        self.commit()
        oid = self.git("rev-parse", "HEAD:a/tasks/a-aaaaaa.md")
        for missing in (False, True):
            if missing:
                (self.root / ".git/objects" / oid[:2] / oid[2:]).unlink()
            calls = []
            counts = self.collect({self.records: self.pool}, calls)["a"]
            self.assertIsNone(counts["tasks"]["count"])
            self.assertIn(oid if missing else "unpack", counts["tasks"]["reason"])
            self.assertEqual(counts["tasks.sample"]["count"], 1)
            self.assertEqual(sum(args[0] == "cat-file" for args in calls), 1)

    def test_batch_framing(self):
        self.task("a", "before")
        base = self.commit()
        self.task("a", "after")
        self.commit()
        read = curation._read

        def damaged(argv, env, **kwargs):
            data = read(argv, env, **kwargs)
            return damage(data) if "--batch" in argv else data

        for damage in (lambda data: data[:-1], lambda data: data + b"extra", lambda data: b"x" + data):
            with self.subTest(damage=damage), patch.object(curation, "_read", damaged):
                answer = self.measure(base)
                self.assertIsNone(answer["count"])
                self.assertIn("cat-file", answer["reason"])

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
        self.assertEqual(self.activity(None, "whole")["count"], 3)

    def test_filing_alone_is_not_a_content_change(self):
        for key in "abc":
            self.task(key, "original")
        base = self.commit()
        for key, body, fields in (("a", "original", "parent: a-cccccc\ntags: [docs]"),
                                  ("b", "revised", "parent: a-cccccc")):
            self.task(key, body)
            path = self.records / f"tasks/a-{key * 6}.md"
            path.write_text(path.read_text().replace("title: Test", "title: Test\n" + fields))
        self.commit()
        item = dict(run("a", "pass", "organize"), records_revision=base)
        self.assertEqual(self.activity(item, "whole")["changed"], 2)
        counts = self.activity(item, "whole", filing=False)
        self.assertEqual(counts["changed"], 1)

    def test_ineligible_and_missing_records(self):
        self.task("a", "will be closed")
        self.pool[-1]["status"] = "done"
        tip = self.commit()
        self.assertEqual(self.activity(None, "whole")["count"], 0)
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
        result = self.activity(item, "whole")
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
            result = self.activity(None, mode)
            self.assertEqual(result["count"], expected)
            self.assertEqual(result["window"], "last 30 days or available history")
        self.assertEqual(self.measure(tip.upper())["count"], 0)
        item = dict(run("a", "sample", "sample"), snapshot_at="2099-01-01T00:00:00Z")
        result = self.activity(item, "sample")
        self.assertEqual((result["window"], result["base"]), ("estimated from snapshot", tip))

    def test_report_cli_combines_verified_runs_and_reuses_measures(self):
        self.task("a", "new")
        tip = self.commit()
        whole = dict(run("a", "whole", "whole"), records_revision=tip)
        sample = dict(run("a", "sample", "sample"), completed_at="2026-04-01T00:00:00Z")
        docs = dict(run("a", "doc", "review"), target="docs", code_revision="abc1234")
        latest = {"tasks.whole": whole, "tasks.sample": sample, "tasks.organize": None,
                  "docs.review": docs, "code.review": None}
        claims = dict(project="a", retired=False, latest=latest, runs=[whole, sample, docs, docs],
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
                         {**dict(zip(latest, [0, None, 1, 2, 40])), "tasks": 0})
        pretty = invoke("--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        header, line = pretty.stdout.splitlines()
        self.assertEqual(header.split(), ["Project", "Code", "Tasks", "Docs"])
        self.assertRegex(line, r"^a +never \(40\) +\d+d \(0\) +\d+d \(2\)$")
        self.assertEqual(invoke("--since", "7d").returncode, 2)
        tool("curation", (binaries / "curation").read_text().replace(', "--project", "a"', ''))
        unfiltered = subprocess.run([cli, "report", "curation", "--json"], env=self.env,
                                    text=True, capture_output=True)
        self.assertEqual(unfiltered.returncode, 0, unfiltered.stderr)

        # A docs pass without its revision must not receive the all-history count.
        docs["code_revision"] = None
        offline = dict(project="b", retired=False, history="unavailable", runs=[], exclusions=[],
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
        for name in ("tasks", "tasks.sample"):
            self.assertEqual(rows[0]["activity"][name]["reason"], "invalid task")
        self.assertIsNone(rows[0]["activity"]["docs.review"]["count"])
        self.assertEqual(rows[0]["activity"]["code.review"]["count"], 40)
        tool("doc-review", "print(json.dumps(dict(projects=dict(a=[dict(base='bad')] * 2))))")
        self.assertIn("unexpected a activity baseline", invoke("--json").stderr)
        tool("tasks", "print(json.dumps(dict(results=[dict(status='unresolved')])))")
        self.assertIn("ops checkout unavailable", invoke("--json").stderr)
        tool("tasks", "sys.exit('failed lookup')")
        self.assertIn("failed lookup", invoke("--json").stderr)
