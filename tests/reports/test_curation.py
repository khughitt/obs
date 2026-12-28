"""Curation comparisons use distinct projects, modes, clocks and records history."""
from datetime import datetime, timezone
import json
import math
import re
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ops_terminal as terminal

from obs.reports import _curation_need, curation
from obs.views import style


def run(project, key, mode, **extra):
    return dict(project=project, run_id=key, target="tasks", mode=mode, status="completed",
                filters=[], scope="group", coverage=dict(eligible=4, selected=2, judged=1,
                limits=["1 skipped"], unit="task"), completed_at="2026-02-01T00:00:00Z",
                snapshot_at=None, records_revision=None, code_revision=None, **extra)


def passed(when):
    return dict(run("a", "pass", "whole"), completed_at=when)


def project(prefix, *, code=(None, 0), tasks=(None, 0), docs=(None, 0)):
    """One readable report project, each target given as (last pass, changes since)."""
    return dict(project=prefix, retired=False, history="available", overlay=False, total_tasks=10,
                last_activity="2026-02-10T12:00:00Z",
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
        everything = dict(at("2026-02-05", "sample"), coverage=dict(eligible=3, judged=3))
        unmeasured = dict(at("2026-02-06", "sample"), coverage=dict(eligible=None, judged=None))
        empty = dict(at("2026-02-06", "sample"), coverage=dict(eligible=0, judged=0))
        organize = at("2026-02-01", "organize")
        tagged = dict(at("2026-02-08", "organize"), filters=["tag:docs"])
        others = [tagged, at("2026-02-09", "sample"), dict(at("2026-02-09", "whole"), status="partial"),
                  dict(at("2026-02-09", "review"), target="docs")]
        self.assertIs(curation._last_task_pass([whole, *others, organize]), organize)
        self.assertIs(curation._last_task_pass([whole, *others]), whole)
        self.assertIsNone(curation._last_task_pass([*others, unmeasured, empty]))
        self.assertIs(curation._last_task_pass([organize, everything, unmeasured, empty]), everything)
        row = dict(project("a"), runs=[organize, tagged])
        row["latest"]["tasks.organize"] = tagged
        self.assertRegex(curation.render(report(row)), r"(?m)^a .* 9d \(0\)")

    def test_backlog_colors_cells_on_a_clipped_scale_without_changing_text(self):
        painter = style.Painter("truecolor", projects={"a": ("#112233", 23)})
        seen = []
        for count in (0, 1, 10, 50, 150, 200, 5000, None):
            with self.subTest(count=count):
                value = report(project("a", code=(None, count)))
                color = curation.render(value, width=80, painter=painter)
                cell = f"never ({'?' if count is None else count})"
                sgr = None if count is None else painter.heat(_curation_need.backlog(count))
                self.assertIn(painter.paint(cell, sgr) + "  ", color)
                self.assertIn(painter.paint("a", painter.project("a")), color)
                self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", color), curation.render(value, width=80))
                seen.append(sgr)
        self.assertEqual(len(set(seen[:6])), 6)
        self.assertEqual(seen[5], seen[6])

    def test_scaled_names_and_their_data_share_one_centred_line(self):
        value = report(dict(project("big", code=(None, 7)), total_tasks=1000),
                       dict(project("tiny", code=(None, 1234)), total_tasks=1))
        tall = curation.render(value, width=60, painter=style.Painter("256", sizing=True))
        header, *body = tall.split("\n")
        # Each project reserves its second row, draws from the first and leaves on the second.
        self.assertEqual(len(body), 6)
        self.assertEqual((body[0], body[2], body[3], body[5]), ("", "", "", ""))
        drawn = [re.sub(r"\x1b\[[0-9;]*m", "", body[i]).removeprefix("\x1b[1A") for i in (1, 4)]
        self.assertTrue(drawn[0].startswith("\x1b]66;s=2;big\x07"), ascii(drawn[0]))
        self.assertTrue(drawn[1].startswith("\x1b]66;s=2:n=3:d=5:w=3:v=2;tiny\x07"), ascii(drawn[1]))
        self.assertIn(";never    (7)\x07", drawn[0])
        self.assertIn(";never (1234)\x07", drawn[1])
        plain_header = re.sub(r"\x1b\[[0-9;]*m", "", header)
        for line in drawn:
            # Everything after the full-size or fractional name is centred, never on one row.
            self.assertNotIn(":v=1", line)
            starts, at, used = [], 0, 0
            for run in re.finditer(r"( *)\x1b\]66;s=2(?::n=\d:d=\d:w=(\d):v=2)?;([^\x07]*)\x07", line):
                self.assertEqual(run.start(), at)
                at, used = run.end(), used + len(run[1])
                if run[1] or not starts:
                    starts.append(used)
                used += 2 * (int(run[2]) if run[2] else len(run[3]))
            self.assertEqual(line[at:], "")
            self.assertEqual(starts, [plain_header.index(title) for title in ("Project", "Code", "Tasks", "Docs")])
            self.assertLessEqual(used, 60)

    def test_scaled_rows_give_way_when_too_wide(self):
        value = report(dict(project("big"), total_tasks=1000), dict(project("tiny"), total_tasks=1))
        plain, sized = style.Painter("256"), style.Painter("256", sizing=True)
        fits = [width for width in range(10, 80)
                if curation.render(value, width=width, painter=sized) != curation.render(value, width=width, painter=plain)]
        full = curation.render(value, width=80, painter=sized)
        header = re.sub(r"\x1b\[[0-9;]*m", "", full.split("\n")[0])
        self.assertEqual(fits, list(range(fits[0], 80)))
        # The last column's cells end past its short heading.
        self.assertGreaterEqual(fits[0], len(header))
        self.assertEqual({curation.render(value, width=width, painter=sized) for width in fits}, {full})

    def test_cut_report_says_how_many_projects_it_left_out(self):
        self.assertTrue(curation.render(dict(report(project("a")), omitted=4)).endswith("\n1 of 5 projects"))
        self.assertNotIn("projects", curation.render(dict(report(project("a")), omitted=0)))


    def test_narrow_terminal_labels_each_reading(self):
        value = dict(report(project("a", code=(None, 1234)), project("b")), warnings=["registry warning " * 4])
        text = curation.render(value, width=24)
        self.assertTrue(all(terminal.display_width(line) <= 24 for line in text.splitlines()), text)
        self.assertIn("  Code: never (1234)", text)


class Need(unittest.TestCase):
    AS_OF = datetime(2026, 2, 10, 12, tzinfo=timezone.utc)

    def score(self, row, created="2025-01-01T00:00:00Z", largest=1000):
        return _curation_need.score(row, curation._passes(row), created, largest, self.AS_OF)["score"]

    def row(self, **fields):
        return dict(project("a", code=(None, 50), tasks=(None, 5), docs=(None, 20)), **fields)

    def test_need_grows_with_backlog_wait_size_and_activity(self):
        base = self.score(self.row())
        recent = dict(run("a", "c", "review"), completed_at="2026-02-07T12:00:00Z")
        smaller = {
            "backlog": self.score(project("a", code=(None, 5), tasks=(None, 5), docs=(None, 20))),
            "recent pass": self.score(project("a", code=(recent, 50), tasks=(None, 5), docs=(None, 20))),
            "new project": self.score(self.row(), created="2026-02-07T12:00:00Z"),
            "small project": self.score(self.row(total_tasks=2)),
            "idle project": self.score(self.row(last_activity="2025-10-10T12:00:00Z")),
            "upstream code": self.score(self.row(overlay=True)),
            "unknown count": self.score(project("a", code=(None, None), tasks=(None, 5), docs=(None, 20))),
        }
        for reason, score in smaller.items():
            with self.subTest(reason=reason):
                self.assertGreater(score, 0)
                self.assertLess(score, base)
        self.assertEqual(self.score(project("a", code=(None, 200))), self.score(project("a", code=(None, 9000))))
        self.assertEqual(self.score(self.row(total_tasks=1000)) / base,
                         math.log1p(1000) / math.log1p(10))

    def test_missing_registry_facts_score_zero(self):
        for fields in (dict(total_tasks=None), dict(last_activity=None)):
            self.assertEqual(self.score(self.row(**fields)), 0)
        self.assertEqual(self.score(self.row(), created=None), 0)
        self.assertEqual(self.score(self.row(total_tasks=0), largest=0), 0)
        self.assertEqual(_curation_need.score(self.row(), {}, None, 10, self.AS_OF)["score"], 0)


class Focus(unittest.TestCase):
    COVERAGE = "Stamped sessions include workers."

    def payload(self, projects, *, warnings=(), coverage=COVERAGE):
        return json.dumps(dict(focus=dict(omitted=0, coverage=coverage),
                               projects=projects, warnings=list(warnings))).encode()

    def entry(self, prefix, score, visits=None, sessions=1, unstamped=0):
        return dict(prefix=prefix, score=score, visits=score if visits is None else visits,
                    sessions=sessions, unstamped=unstamped)

    def test_focus_preserves_tasks_order_scores_coverage_and_deduplicates_warnings(self):
        # Deliberately put 'z' before 'a' with equal scores to prove obs trusts tasks's order,
        # not a local float re-sort, and ignores extra projects absent from curation's pool.
        raw = self.payload(
            [self.entry("extra", 99.0), self.entry("m", 5.5, 5.5, 4, 1),
             self.entry("z", 2.0, 2.0, 2, 0), self.entry("a", 2.0, 2.0, 1, 3)],
            warnings=["shared warning", "project broken: unreachable"],
        )
        rows = [project("a"), project("m"), project("z"), dict(project("old"), retired=True)]
        value = dict(report(*rows), warnings=["shared warning"])
        calls = []

        def fake_read(command, env):
            calls.append(command)
            return raw

        with patch.object(curation, "_read", fake_read):
            curation._arrange(value, "focus", False, None, {}, {}, Need.AS_OF)

        self.assertEqual(calls, [["tasks", "projects", "--sort", "focus", "--json"]])
        self.assertEqual([r["project"] for r in value["projects"]], ["m", "z", "a"])
        self.assertEqual(value["focus"], dict(coverage=self.COVERAGE))
        self.assertEqual(value["omitted"], 0)
        self.assertEqual(value["warnings"], ["shared warning", "project broken: unreachable"])
        self.assertEqual(value["projects"][0]["focus"], dict(score=5.5, visits=5.5, sessions=4, unstamped=1))
        self.assertEqual(value["projects"][2]["focus"], dict(score=2.0, visits=2.0, sessions=1, unstamped=3))

    def test_unranked_projects_stay_last_with_null_focus_even_when_reversed(self):
        raw = self.payload([self.entry("b", 10.0), self.entry("a", 1.0)],
                           warnings=["project z: unreachable"])
        for reverse, limit, want_names, want_omitted in (
            (False, None, ["b", "a", "u1", "z"], 0),
            (True, None, ["a", "b", "u1", "z"], 0),
            (True, 2, ["a", "b"], 2),
            (False, 1, ["b"], 3),
        ):
            with self.subTest(reverse=reverse, limit=limit):
                rows = [project("z"), project("a"), project("u1"), project("b")]
                value = dict(report(*rows))
                with patch.object(curation, "_read", return_value=raw):
                    curation._arrange(value, "focus", reverse, limit, {}, {}, Need.AS_OF)
                self.assertEqual([r["project"] for r in value["projects"]], want_names)
                self.assertEqual(value["omitted"], want_omitted)
                for row in value["projects"]:
                    if row["project"] in ("u1", "z"):
                        self.assertIsNone(row["focus"])
                    else:
                        self.assertIsInstance(row["focus"]["score"], float)

    def test_malformed_focus_documents_fail_explicitly(self):
        bad_payloads = [
            b"not json",
            b"[]",
            json.dumps(dict(projects=[], warnings=[])).encode(),
            json.dumps(dict(focus=dict(coverage=1), projects=[], warnings=[])).encode(),
            json.dumps(dict(focus=dict(coverage="ok"), projects={}, warnings=[])).encode(),
            json.dumps(dict(focus=dict(coverage="ok"), projects=[], warnings=[1])).encode(),
            self.payload(["not-a-dict"]),
            self.payload([self.entry("", 1.0)]),
            self.payload([self.entry("a", 1.0), self.entry("a", 2.0)]),
            self.payload([self.entry("a", True)]),
            self.payload([self.entry("a", 1.0, visits=False)]),
            self.payload([self.entry("a", 1.0, sessions=True)]),
            self.payload([self.entry("a", 1.0, sessions=-1)]),
            self.payload([self.entry("a", 1.0, unstamped=-1)]),
            self.payload([self.entry("a", 1.0, sessions=1.5)]),
            b'{"focus":{"coverage":"ok"},"projects":[{"prefix":"a","score":NaN,"visits":0,"sessions":0,"unstamped":0}],"warnings":[]}',
            b'{"focus":{"coverage":"ok"},"projects":[{"prefix":"a","score":Infinity,"visits":0,"sessions":0,"unstamped":0}],"warnings":[]}',
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw[:60]):
                value = dict(report(project("a")))
                with patch.object(curation, "_read", return_value=raw):
                    with self.assertRaises(ValueError):
                        curation._arrange(value, "focus", False, None, {}, {}, Need.AS_OF)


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

    def activity(self, item, mode):
        measure = curation._TaskMeasure("a/tasks/", self.pool, item, mode)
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

        layouts = {path.name.lstrip(":"): dict(records=str(path), kind="detached") for path in pools}
        with (patch.object(curation, "_read", command),
              patch.object(curation.task_records, "projects", return_value=layouts)):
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
        for name in ("tasks.whole", "tasks.sample", "tasks.organize"):
            self.assertEqual(rows["a"][name]["changed"], 1)
            self.assertEqual(rows["b"][name].get("changed"), 1, rows["b"][name])
            self.assertEqual((rows["b"][name]["base"], rows["b"][name]["head"]), (base, tip))
        commands = [args[0] for args in calls]
        self.assertEqual(commands.count("cat-file"), 1)
        self.assertEqual(parse.call_count, 4)
        self.assertEqual(commands.count("rev-list"), 1)
        self.assertEqual(commands.count("ls-tree"), 2)
        self.assertEqual(sum("HEAD" in args for args in calls), 1)
        self.task("a", "before")
        new_tip = self.commit()
        fresh = self.collect(pools, [])["a"]["tasks.whole"]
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
            self.assertIsNone(counts["tasks.whole"]["count"])
            self.assertIn(oid if missing else "unpack", counts["tasks.whole"]["reason"])
            self.assertEqual(counts["tasks"]["count"], 1)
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

    def test_task_backlog_is_what_a_pass_can_draw_now(self):
        self.task("a", "settled")
        self.task("b", "edited lately")
        self.pool[-1]["actions"][0].update(available=False, reasons=[{"code": "sample_recent"}])
        self.task("c", "the log", source="curation:log")
        self.task("d", "closed")
        self.pool[-1]["status"] = "done"
        self.commit()
        counts = self.collect({self.records: self.pool}, [])["a"]
        self.assertEqual(counts["tasks"], dict(count=1, unit="tasks", window="now"))
        self.assertEqual(counts["tasks.whole"]["count"], 2)
        self.pool[0]["actions"] = []
        broken = self.collect({self.records: self.pool}, [])["a"]["tasks"]
        self.assertEqual((broken["count"], broken["reason"]), (None, "missing curate action"))

    def test_unreadable_first_task_warns_and_keeps_the_report(self):
        rows = [dict(project("a"), project=name) for name in ("a", "b")]
        value = dict(report(*rows))
        registry = {name: dict(records=name) for name in ("a", "b")}

        def listing(command, env):
            if command[2] == "b":
                raise ValueError("listing failed")
            return b'{"tasks": [{"created": "2025-01-01T00:00:00Z"}]}'

        with patch.object(curation, "_read", listing):
            curation._arrange(value, "need", False, None, registry, {}, Need.AS_OF)
        self.assertEqual([row["project"] for row in value["projects"]], ["a", "b"])
        self.assertEqual(value["warnings"], ["b first task unknown, so need is understated: listing failed"])

    def test_filing_is_a_change_to_a_whole_pass(self):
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
            path.write_text("#!/usr/bin/env python3\nimport datetime as dt, sys, json\n" + body)
            path.chmod(0o755)

        tool("tasks", f"""
if sys.argv[1] == "resolve":
    print(json.dumps(dict(results=[dict(status="resolved", root={str(self.root)!r})])))
elif sys.argv[1] == "projects":
    import os
    if os.environ.get("TASKS_FORMAT") == "pretty" and "--json" not in sys.argv:
        sys.exit("unexpected table")
    print(json.dumps(dict(projects=[
        dict(prefix="a", records={str(self.records)!r}, kind="detached", total=90,
             last_activity=dt.datetime.now(dt.timezone.utc).isoformat()),
        dict(prefix="b", records={str(self.records)!r}),
        dict(prefix="0b", records={str(self.records)!r}, kind="linked", total=500, last_activity=None),
        dict(prefix="old", records={str(self.records)!r}, kind="detached", total=1, last_activity=None)])))
elif "--status" in sys.argv:
    print(json.dumps(dict(tasks=[dict(created="2020-01-01T00:00:00Z")], warnings=[])))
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
                         {**dict(zip(latest, [0, None, 1, 2, 40])), "tasks": 1})
        self.assertEqual((row["overlay"], row["total_tasks"]), (False, 90))
        pretty = invoke("--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        header, line = pretty.stdout.splitlines()
        self.assertEqual(header.split(), ["Project", "Code", "Tasks", "Docs"])
        self.assertRegex(line, r"^a +never \(40\) +\d+d \(1\) +\d+d \(2\)$")
        self.assertEqual(invoke("--since", "7d").returncode, 2)
        tool("curation", (binaries / "curation").read_text().replace(', "--project", "a"', ''))
        unfiltered = subprocess.run([cli, "report", "curation", "--json"], env=self.env,
                                    text=True, capture_output=True)
        self.assertEqual(unfiltered.returncode, 0, unfiltered.stderr)

        # Sorting, cutting and leaving out overlays work on the live projects.
        blank = dict(latest=dict.fromkeys(latest), runs=[], history="available", exclusions=[], partial=[])
        foreign, retired = dict(blank, project="0b", retired=False), dict(blank, project="old", retired=True)
        tool("curation", f"print(json.dumps(dict(warnings=[], projects={[claims, foreign, retired]!r})))")
        tool("doc-review", """
print(json.dumps(dict(projects={name: [dict(base=base, commits=9) for base in bases]
                                for name, bases in json.load(sys.stdin).items()})))
""")

        def order(*args):
            result = subprocess.run([cli, "report", "curation", "--json", *args], env=self.env,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            value = json.loads(result.stdout)
            return [row["project"] for row in value["projects"]], value.get("omitted")

        self.assertEqual(order(), (["a", "0b", "old"], None))
        self.assertEqual(order("--sort", "project"), (["0b", "a"], 0))
        self.assertEqual(order("--sort", "need"), (["a", "0b"], 0))
        self.assertEqual(order("--sort", "need", "-n", "1"), (["a"], 1))
        self.assertEqual(order("--sort", "need", "--reverse", "-n", "1"), (["0b"], 1))
        self.assertEqual(order("--reverse"), (["a", "0b"], 0))
        self.assertEqual(order("-n", "1"), (["0b"], 1))
        self.assertEqual(order("--no-overlays"), (["a"], None))
        for bad in (["curation", "--project", "a", "--sort", "need"], ["curation", "-n", "0"],
                    ["usage-trend", "--days", "3", "--no-overlays"]):
            result = subprocess.run([cli, "report", *bad], env=self.env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)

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

    def test_report_cli_focus_sort_cuts_before_measuring_and_composes_filters(self):
        self.task("a", "work")
        self.commit()
        rec_c = self.root / "c"
        (rec_c / "tasks").mkdir(parents=True)
        (rec_c / "tasks" / "c-cccccc.md").write_text("---\nid: c-cccccc\ntitle: C\n---\n\nbody\n")
        rec_0b = self.root / "0b"
        (rec_0b / "tasks").mkdir(parents=True)
        (rec_0b / "tasks" / "0b-000000.md").write_text("---\nid: 0b-000000\ntitle: B\n---\n\nbody\n")
        self.git("add", "c", "0b")
        self.git("commit", "-qm", "more projects")

        latest = {"tasks.whole": None, "tasks.sample": None, "tasks.organize": None,
                  "docs.review": None, "code.review": None}
        blank = lambda name, retired=False: dict(project=name, retired=retired, latest=latest, runs=[],
                                                 history="available", exclusions=[], partial=[])
        rows = [
            blank("a"),
            blank("c"),
            blank("0b"),
            dict(project="u", retired=False, latest={}, runs=[], history="unavailable",
                 detail="unreachable records", exclusions=[], partial=[]),
            blank("old", retired=True),
        ]
        binaries = self.root / "bin"
        binaries.mkdir()
        seen_log = self.root / "seen.jsonl"

        def tool(name, body):
            path = binaries / name
            path.write_text("#!/usr/bin/env python3\nimport json, pathlib, sys\n" + body)
            path.chmod(0o755)

        tool("tasks", f"""
log = pathlib.Path({str(seen_log)!r})
if sys.argv[1] == "resolve":
    print(json.dumps(dict(results=[dict(status="resolved", root={str(self.root)!r})])))
elif sys.argv[1] == "projects" and "--sort" in sys.argv:
    assert sys.argv[1:] == ["projects", "--sort", "focus", "--json"]
    print(json.dumps(dict(
        focus=dict(omitted=0, coverage="Stamped sessions include workers."),
        projects=[
            dict(prefix="0b", score=12.5, visits=12.5, sessions=9, unstamped=0),
            dict(prefix="c", score=5.0, visits=5.0, sessions=3, unstamped=1),
            dict(prefix="a", score=1.25, visits=1.25, sessions=1, unstamped=2),
        ],
        warnings=["project u: unreachable"],
    )))
elif sys.argv[1] == "projects":
    print(json.dumps(dict(projects=[
        dict(prefix="a", records={str(self.records)!r}, kind="detached", total=10, last_activity="2026-02-10T12:00:00Z"),
        dict(prefix="c", records={str(rec_c)!r}, kind="detached", total=20, last_activity="2026-02-10T12:00:00Z"),
        dict(prefix="0b", records={str(rec_0b)!r}, kind="linked", total=30, last_activity="2026-02-10T12:00:00Z"),
        dict(prefix="u", records={str(self.root / 'missing')!r}),
        dict(prefix="old", records={str(self.records)!r}, kind="detached", total=1, last_activity="2026-02-10T12:00:00Z"),
    ])))
else:
    with log.open("a") as handle:
        handle.write(json.dumps(["list", pathlib.Path(sys.argv[2]).name]) + "\\n")
    print(json.dumps(dict(tasks=[], warnings=[])))
""")
        tool("curation", f"print(json.dumps(dict(warnings=[], projects={rows!r})))")
        tool("doc-review", f"""
req = json.load(sys.stdin)
with pathlib.Path({str(seen_log)!r}).open("a") as handle:
    handle.write(json.dumps(["doc-review", sorted(req)]) + "\\n")
print(json.dumps(dict(projects={{name: [dict(base=base, commits=4) for base in bases]
                                for name, bases in req.items()}})))
""")
        self.env["PATH"] = str(binaries) + os.pathsep + self.env["PATH"]
        cli = Path(__file__).resolve().parents[2] / "bin/obs"

        def run_cli(*args):
            return subprocess.run([cli, "report", "curation", *args], env=self.env,
                                  text=True, capture_output=True)

        full = run_cli("--sort", "focus", "--json")
        self.assertEqual(full.returncode, 0, full.stderr)
        data = json.loads(full.stdout)
        self.assertEqual([r["project"] for r in data["projects"]], ["0b", "c", "a", "u"])
        self.assertEqual(data["omitted"], 0)
        self.assertEqual(data["focus"], dict(coverage="Stamped sessions include workers."))
        self.assertEqual(data["warnings"], ["project u: unreachable"])
        self.assertEqual(data["projects"][1]["focus"], dict(score=5.0, visits=5.0, sessions=3, unstamped=1))
        self.assertIsNone(data["projects"][3]["focus"])

        seen_log.unlink(missing_ok=True)
        cut = run_cli("--sort", "focus", "-n", "2", "--json")
        self.assertEqual(cut.returncode, 0, cut.stderr)
        cut_data = json.loads(cut.stdout)
        self.assertEqual([r["project"] for r in cut_data["projects"]], ["0b", "c"])
        self.assertEqual(cut_data["omitted"], 2)
        measured = [json.loads(line) for line in seen_log.read_text().splitlines()]
        self.assertEqual(measured, [["list", "0b"], ["list", "c"], ["doc-review", ["0b", "c"]]])

        pretty = run_cli("--sort", "focus", "-n", "2", "--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn("Warning  project u: unreachable", pretty.stdout)
        self.assertTrue(pretty.stdout.rstrip().endswith("\n2 of 4 projects"), pretty.stdout)
        body_names = [line.split()[0] for line in pretty.stdout.splitlines()
                      if line and not line.startswith(("Warning", "Project", "2 of"))]
        self.assertEqual(body_names, ["0b", "c"])

        no_ov = json.loads(run_cli("--sort", "focus", "--no-overlays", "-n", "2", "--json").stdout)
        self.assertEqual([r["project"] for r in no_ov["projects"]], ["c", "a"])
        self.assertEqual(no_ov["omitted"], 1)

        rev = json.loads(run_cli("--sort", "focus", "--reverse", "-n", "2", "--json").stdout)
        self.assertEqual([r["project"] for r in rev["projects"]], ["a", "c"])
        self.assertEqual(rev["omitted"], 2)

        for bad in (["curation", "--project", "a", "--sort", "focus"],
                    ["usage-trend", "--days", "3", "--sort", "focus"]):
            res = subprocess.run([cli, "report", *bad], env=self.env, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2, res.stderr)

        tool("tasks", (binaries / "tasks").read_text().replace(
            'assert sys.argv[1:] == ["projects", "--sort", "focus", "--json"]',
            'sys.exit("focus unavailable")'))
        failed = run_cli("--sort", "focus", "--json")
        self.assertEqual((failed.returncode, failed.stdout), (1, ""))
        err = json.loads(failed.stderr)["error"]
        self.assertEqual(err["kind"], "report_failed")
        self.assertIn("focus unavailable", err["detail"])
