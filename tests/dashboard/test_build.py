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
from pathlib import Path
from unittest.mock import patch

from obs.dashboard import snapshot
from support.dashboard_fixtures import empty_resolve
from support.dashboard_fixtures import NOW, mixed, open_fixture
from dashboard.test_snapshot import DRIFT
from support.usage_snapshot_fixture import tables as usage_tables

ROOT = Path(__file__).resolve().parents[2]


class Build(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "obs"
        conn = open_fixture(self.state)
        mixed(conn)
        conn.execute("INSERT INTO index_runs (started_ms, finished_ms, complete) VALUES (?, ?, 1)",
                     (NOW - 120_000, NOW - 60_000))
        conn.commit()
        conn.close()
        self.out = self.root / "page"
        self.env = {"PATH":os.environ["PATH"], "HOME":str(self.root),
                    "XDG_CONFIG_HOME":str(self.root / "config"), "TZ":"America/New_York"}

    def build(self, state=None):
        return snapshot.build(state or self.state, self.out, NOW, 30, self.env, "fixture", run_names=empty_resolve, declarations=DECLARATIONS)

    def test_build_writes_the_snapshot_and_the_page(self):
        result = self.build()
        self.assertEqual(result["errors"], {})
        snap = snapshot.read_snapshot(self.out)
        self.assertEqual((snap["host"], snap["schema"], snap["tz"]), ("fixture", 2, "America/New_York"))
        for name in snapshot.ASSETS:
            self.assertEqual((self.out / name).read_bytes(), (snapshot.PAGE / name).read_bytes(), name)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         sorted([*snapshot.ASSETS, "snapshot.js"]))  # no temp files left behind

    def test_browser_keeps_harness_colors_when_filtered_and_restored(self):
        playwright = os.environ.get("OBS_PLAYWRIGHT_PATH")
        if not playwright:
            self.skipTest("Set OBS_PLAYWRIGHT_PATH to the Playwright package with Chromium installed")
        real_snapshot = snapshot.snapshot

        def synthetic_snapshot(*args, **kwargs):
            data = real_snapshot(*args, **kwargs)
            data["tables"].update(usage_tables())
            trend = data["tables"]["usage_trends"]
            harness_column = trend["columns"].index("harness")
            codex = next(row for row in trend["rows"] if row[harness_column] == "codex")
            for harness in ("agy", "unrecognised"):
                trend["rows"].append([harness if i == harness_column else value
                                      for i, value in enumerate(codex)])
            usage = data["tables"]["usage"]
            harness_column = usage["columns"].index("harness")
            codex = next(row for row in usage["rows"] if row[harness_column] == "codex")
            for harness in ("agy", "unrecognised"):
                usage["rows"].append([harness if i == harness_column else value
                                      for i, value in enumerate(codex)])
            return data

        with patch.object(snapshot, "snapshot", side_effect=synthetic_snapshot):
            self.build()
        env = dict(self.env, OBS_PLAYWRIGHT_PATH=playwright)
        env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright"))
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("harness-colors.cjs")),
             (self.out / "index.html").as_uri()],
            env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lore_context_panel_replays_the_supplied_receipt(self):
        from obs.reports import lore_context
        from reports.test_lore_context import receipt, row
        value = receipt([row(n) for n in range(5)])
        path = self.root / "receipt.json"
        lore_context.write(path, value)
        self.assertEqual(self.build()["errors"], {})
        self.assertEqual(snapshot.read_snapshot(self.out)["lore_context"], {"status": "unavailable",
                                                                            "reason": "no_receipt"})
        snapshot.build(self.state, self.out, NOW, 30, self.env, "fixture", run_names=empty_resolve,
                       declarations=DECLARATIONS, lore_context_receipt=path)
        panel = snapshot.read_snapshot(self.out)["lore_context"]
        report = json.loads(json.dumps(lore_context.report(value)))
        self.assertEqual(panel, {"status": "ok", **report})
        self.assertNotIn("rows", panel)
        seal = lore_context.seal(value, {"routes": ["r"], "projection": {"status": "supported"},
                                         "threshold_bytes": 100_000}, 0)
        lore_context.write(self.root / "seal.json", seal)
        snapshot.build(self.state, self.out, NOW, 30, self.env, "fixture", run_names=empty_resolve,
                       declarations=DECLARATIONS, lore_context_receipt=path, lore_context_seal=self.root / "seal.json")
        sealed = snapshot.read_snapshot(self.out)["lore_context"]
        self.assertEqual((sealed["threshold"], sealed["cells"][0]["verdict"]),
                         ({"bytes": 100_000, "status": "sealed"}, "in_range"))
        previous = (self.out / "snapshot.js").read_bytes()
        path.write_text("{}\n")
        with self.assertRaises(lore_context.ReceiptError):
            snapshot.build(self.state, self.out, NOW, 30, self.env, "fixture", run_names=empty_resolve,
                           declarations=DECLARATIONS, lore_context_receipt=path)
        self.assertEqual((self.out / "snapshot.js").read_bytes(), previous)

    def test_the_cap_is_measured_on_the_bytes_written(self):
        self.build()
        written = (self.out / "snapshot.js").read_bytes()
        unpacked = snapshot.PREFIX + json.dumps(snapshot.read_snapshot(self.out), separators=(",", ":")) + snapshot.SUFFIX
        self.assertLess(len(written), len(unpacked.encode()))  # the two sizes differ, so the boundary tells them apart
        with patch.object(snapshot, "MAX_BYTES", len(written)):
            self.build()
        self.assertEqual((self.out / "snapshot.js").read_bytes(), written)
        with patch.object(snapshot, "MAX_BYTES", len(written) - 1):
            with self.assertRaisesRegex(snapshot.TooLarge, f"^snapshot is {len(written)} bytes, over {len(written) - 1};"):
                self.build()

    def test_missing_index_keeps_the_previous_snapshot(self):
        self.out.mkdir()
        (self.out / "snapshot.js").write_text("previous")
        with self.assertRaises(ValueError):
            self.build(state=self.root / "nowhere")
        self.assertEqual((self.out / "snapshot.js").read_text(), "previous")

    def test_an_oversized_snapshot_is_refused_and_the_previous_kept(self):
        self.out.mkdir()
        (self.out / "snapshot.js").write_text("previous")
        with patch.object(snapshot, "MAX_BYTES", 100):
            with self.assertRaises(snapshot.TooLarge) as caught:
                self.build()
        self.assertEqual((self.out / "snapshot.js").read_text(), "previous")
        # The refusal names the tables by the bytes they take in the file, largest first.
        self.build()
        wire = json.loads((self.out / "snapshot.js").read_text()[len(snapshot.PREFIX):-len(snapshot.SUFFIX)])
        sizes = sorted(((len(json.dumps(table, separators=(",", ":"))), name)
                        for name, table in wire["tables"].items()), reverse=True)[:3]
        self.assertRegex(str(caught.exception), r"^snapshot is \d+ bytes, over 100; largest tables as packed: "
                         + ", ".join(f"{name} {size}" for size, name in sizes) + "; build fewer --days$")

    def test_a_section_error_is_written_and_reported(self):
        with patch.object(snapshot, "coverage", side_effect=sqlite3.OperationalError("boom")):
            result = self.build()
        self.assertEqual(result["errors"], {"coverage": {"coverage": "OperationalError"}})
        self.assertEqual(snapshot.read_snapshot(self.out)["sections"]["coverage"]["status"], "error")

    def test_summary_reads_the_published_drift_not_the_snapshots_copy(self):
        (self.state / "drift.json").write_text(json.dumps(DRIFT))
        self.build()
        moved = dict(DRIFT["episodes"][0], cause="input_loss")
        (self.state / "drift.json").write_text(json.dumps(
            dict(DRIFT, evaluated_at=NOW + 60_000, episodes=[*DRIFT["episodes"], moved])))
        payload = snapshot.summary(self.state, self.out, NOW + 90_000)
        self.assertEqual(payload["elsewhere"]["drift_open"], 2)
        self.assertNotIn("live", payload["elsewhere"])
        drift = snapshot.attention_view(self.state, NOW + 90_000)["drift"]
        self.assertEqual([e["cause"] for e in drift["entries"]], ["observed", "input_loss"])
        self.assertEqual((drift["age_ms"], drift["stale"]), (30_000, False))
        late = snapshot.attention_view(self.state, NOW + 60_000 + 10_800_001)["drift"]
        self.assertTrue(late["stale"])
        self.assertEqual(payload["snapshot"]["age_ms"],90_000)
        self.assertEqual(payload["snapshot"]["index_age_ms"],60_000)
        self.assertEqual(payload["health"]["window"],"24h")

    def test_summary_of_a_partial_snapshot_keeps_what_was_built(self):
        (self.state / "drift.json").write_text(json.dumps(dict(
            DRIFT, complete=False, diagnostics=[{"kind": "no_eligible_day"}])))
        with patch.object(snapshot._health,"health_hooks",side_effect=sqlite3.OperationalError("boom")):
            self.build()
        payload = snapshot.summary(self.state,self.out,NOW+1000)
        self.assertIsNone(payload["health"]["hooks"])
        self.assertEqual(payload["health"]["missing"],["health_hooks"])
        self.assertEqual(len(payload["health"]["daily"]),30)
        self.assertIsNone(payload["elsewhere"]["drift_open"])

    def test_summary_lists_the_snapshots_missed_recurrences(self):
        conn = sqlite3.connect(self.state / "index.sqlite")
        conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                     "indexed_at_ms, every, last_done_ms, due_ms, evidence_version) "
                     "VALUES ('ops', 'ops-000001', 'done', 'Sweep', 0, 1, '14d', ?, ?, 8)",
                     (NOW - 17 * 86_400_000, NOW - 3 * 86_400_000))
        conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                     "indexed_at_ms, every, evidence_version) "
                     "VALUES ('ops', 'ops-000002', 'done', 'Audit', 0, 1, '7d', 8)")
        conn.commit()
        conn.close()
        self.build()
        payload = snapshot.task_records(self.out)
        self.assertEqual([(r["task_id"], r["days_overdue"]) for r in payload["recurrences"]["rows"]],
                         [("ops-000002", None), ("ops-000001", 3.0)])
        self.assertEqual(payload["recurrences"]["stale_records"], 0)

    def test_summary_says_when_records_predate_the_reports_evidence(self):
        conn = sqlite3.connect(self.state / "index.sqlite")
        for task_id, version in (("ops-000001", 3), ("ops-000002", 4)):
            conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                         "indexed_at_ms, evidence_version) VALUES ('ops', ?, 'todo', 't', 0, 1, ?)",
                         (task_id, version))
        conn.commit()
        conn.close()
        self.build()
        payload = snapshot.task_records(self.out)
        self.assertEqual((payload["recurrences"]["stale_records"], payload["doc_findings"]["stale_records"]),
                         (1, 2))

    def test_summary_lists_the_snapshots_aged_doc_findings(self):
        conn = sqlite3.connect(self.state / "index.sqlite")
        for task_id in ("ops-aaaaaa", "ops-000001"):
            conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                         "indexed_at_ms, evidence_version) VALUES ('ops', ?, 'todo', ?, 0, 1, 8)",
                         (task_id, f"Fix {task_id}"))
        conn.execute("INSERT INTO task_events VALUES ('ops-aaaaaa', 0, ?, 'doc_review', NULL, 'resolution', ?, "
                     "'claimed')", (NOW - 15 * 86_400_000,
                                    json.dumps({"findings": [{"text": "README.md: x", "owner": "ops-000001"}]})))
        conn.execute("INSERT INTO task_events VALUES ('ops-aaaaaa', 1, ?, 'doc_review', NULL, 'review', ?, "
                     "'claimed')", (NOW - 14 * 86_400_000,
                                    json.dumps({"rubric": "v2", "commit": "abc1234", "unresolved": 2,
                                                "findings": []})))
        conn.commit()
        conn.close()
        self.build()
        payload = snapshot.task_records(self.out)
        self.assertEqual([(r["owner"], r["days_unresolved"]) for r in payload["doc_findings"]["rows"]],
                         [("ops-000001", 15.0), (None, 14.0)])
        self.assertEqual(payload["doc_findings"]["min_days"], 14)

    def test_summary_refuses_a_snapshot_built_before_its_task_record_fields(self):
        self.build()
        snap = snapshot.read_snapshot(self.out)
        for name, field in (("recurrences", "stale_records"), ("doc_findings", "min_days")):
            with self.subTest(name=name):
                old = json.loads(json.dumps(snap))
                del old["tables"][name][field]
                (self.out / "snapshot.js").write_text(snapshot.encode(old))
                with self.assertRaisesRegex(ValueError, f"{name} table has no {field}.*run obs dashboard build"):
                    snapshot.summary(self.state, self.out, NOW + 1_000)

    def test_summary_of_a_snapshot_without_doc_findings_says_so(self):
        with patch.object(snapshot, "doc_findings", side_effect=sqlite3.OperationalError("boom")):
            self.build()
        payload = snapshot.task_records(self.out)
        self.assertIsNone(payload["doc_findings"])

    def test_summary_of_a_snapshot_without_recurrences_says_so(self):
        with patch.object(snapshot, "recurrences", side_effect=sqlite3.OperationalError("boom")):
            self.build()
        payload = snapshot.task_records(self.out)
        self.assertIsNone(payload["recurrences"])

    def test_summary_counts_the_snapshots_long_doing_tasks(self):
        conn = sqlite3.connect(self.state / "index.sqlite")
        day = 86_400_000
        for task_id, status, started, checkout in (("ops-000001", "doing", None, None),
                                                   ("ops-000002", "done", NOW - day, "/w/topic"),
                                                   ("ops-000003", "doing", NOW - 9 * day, None)):
            conn.execute("INSERT INTO task_records (project, task_id, status, root_status, title, size, "
                         "created_ms, started_ms, checkout, child_count, indexed_at_ms, evidence_version) "
                         "VALUES ('ops', ?, ?, 'doing', 't', 's', ?, ?, ?, 0, 1, 8)",
                         (task_id, status, NOW - 2 * day, started, checkout))
        conn.commit()
        conn.close()
        self.build()
        payload = snapshot.task_records(self.out)
        self.assertEqual([r["task_id"] for r in payload["long_doing"]["rows"]],
                         ["ops-000003", "ops-000001", "ops-000002"])

    def test_summary_of_a_snapshot_without_long_doing_says_so(self):
        with patch.object(snapshot, "long_doing", side_effect=sqlite3.OperationalError("boom")):
            self.build()
        payload = snapshot.task_records(self.out)
        self.assertIsNone(payload["long_doing"])

    def test_summary_without_a_snapshot(self):
        payload = snapshot.summary(self.state, self.out, NOW)
        self.assertEqual(payload["snapshot"], {"status": "missing"})

    def test_cli_failure_is_the_json_error_object(self):
        out = subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.root / "nowhere"),
                              "--json", "dashboard", "build", "--out", str(self.out)],
                             capture_output=True, text=True, env=self.env)
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "dashboard_failed")
        bad = subprocess.run([sys.executable, str(ROOT / "bin/obs"), "dashboard", "build", "--days", "0"],
                             capture_output=True, text=True, env=self.env)
        self.assertEqual(bad.returncode, 2)

    def test_summary_cli_uses_saved_facts_for_all_heights_and_color_depths(self):
        self.build()
        facts=(self.out/'snapshot.js').read_bytes()
        (self.state/'index.sqlite').rename(self.root/'unused-index.sqlite')
        self.env['OBS_COLOR']='never'
        self.env['NO_COLOR']='1'
        self.env['COLORTERM']='truecolor'
        command=[sys.executable,str(ROOT/'bin/obs'),'--state-dir',str(self.state),
                 'dashboard','summary','--out',str(self.out)]
        colored=[]
        for height in ('1','2','3'):
            out=subprocess.run([*command,'--graph-height',height,'--color','always'],
                               env=self.env,text=True,capture_output=True)
            self.assertEqual(out.returncode,0,out.stderr)
            self.assertIn('\x1b[38;2;',out.stdout)
            self.assertIn('none recorded',out.stdout)
            self.assertIn('built ',out.stdout.splitlines()[-1])
            colored.append(out.stdout)
        self.assertEqual(len(colored[1].splitlines()),len(colored[0].splitlines())+3)
        self.assertEqual(len(colored[2].splitlines()),len(colored[1].splitlines())+3)
        plain=subprocess.run(command,env=self.env,text=True,capture_output=True)
        self.assertEqual(plain.returncode,0,plain.stderr)
        self.assertNotIn('\x1b',plain.stdout)
        self.env['COLORTERM']=''
        indexed=subprocess.run([*command,'--color','always'],env=self.env,text=True,capture_output=True)
        self.assertIn('\x1b[38;5;',indexed.stdout)
        data=subprocess.run([*command,'--json','--color','always'],env=self.env,text=True,capture_output=True)
        self.assertEqual(data.returncode,0,data.stderr)
        health=json.loads(data.stdout)['health']
        self.assertNotIn('other',health)
        self.assertTrue(all(r['sessions']>=1 for r in health['rows']))
        self.assertNotIn('\x1b',data.stdout)
        self.assertEqual((self.out/'snapshot.js').read_bytes(),facts)
        self.assertFalse((self.state/'index.sqlite').exists())

    def test_summary_color_precedence_on_pipe_and_terminal(self):
        from obs import cli

        self.build()
        command = ["obs", "--state-dir", str(self.state), "dashboard", "summary", "--out", str(self.out)]
        cases = [
            ([], {}, (False, False)),
            ([], {"OBS_COLOR": "always", "NO_COLOR": ""}, (True, True)),
            ([], {"OBS_COLOR": "always", "NO_COLOR": "0"}, (False, False)),
            ([], {"OBS_COLOR": "auto"}, (False, True)),
            (["--color", "always"], {"NO_COLOR": "0"}, (True, True)),
            (["--color", "never"], {"OBS_COLOR": "always"}, (False, False)),
            (["--color", "auto"], {"OBS_COLOR": "always"}, (False, True)),
            (["--color", "auto"], {"OBS_COLOR": "never", "NO_COLOR": ""}, (False, True)),
            (["--color", "auto"], {"OBS_COLOR": "always", "NO_COLOR": "0"}, (False, False)),
            (["--color", "auto"], {"OBS_COLOR": "always", "NO_COLOR": "1"}, (False, False)),
        ]
        for flags, env, expected in cases:
            for tty, colored in zip((False, True), expected, strict=True):
                out = io.StringIO()
                out.isatty = lambda: tty
                with (
                    self.subTest(flags=flags, env=env, tty=tty),
                    patch.dict(os.environ, {**self.env, **env}, clear=True),
                    patch.object(sys, "argv", [*command, *flags]),
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(cli.main(), 0, err.getvalue())
                    self.assertEqual("\x1b[" in out.getvalue(), colored)
                    self.assertNotIn("\x1b", err.getvalue())

    def test_cli_build_takes_a_lore_context_receipt(self):
        import contextlib
        import io
        from obs import cli
        from obs.reports import lore_context
        from reports.test_lore_context import receipt, row
        path = self.root / "receipt.json"
        lore_context.write(path, receipt([row(n) for n in range(5)]))
        out = io.StringIO()
        build = snapshot.build
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(snapshot, "build", lambda *a, **kw: build(*a, run_names=empty_resolve, **kw)), \
                patch.object(sys, "argv", ["obs", "--state-dir", str(self.state), "--json", "dashboard", "build",
                                           "--out", str(self.out), "--lore-context-receipt", str(path)]), \
                contextlib.redirect_stdout(out):
            rc = cli.main()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(snapshot.read_snapshot(self.out)["lore_context"]["cells"][0]["verdict"], "breach")

    def test_cli_failure_names_both_the_snapshot_cause_and_a_thaw_failure(self):
        from obs import cli
        err = io.StringIO()
        with patch.dict(os.environ,self.env,clear=True), \
                patch.object(snapshot, "attention", side_effect=sqlite3.OperationalError("snapshot boom")), \
                patch.object(snapshot, "thaw_turn_owners", side_effect=sqlite3.OperationalError("thaw boom")), \
                patch.object(sys, "argv", ["obs", "--state-dir", str(self.state), "--json",
                                           "dashboard", "build", "--out", str(self.out)]), \
                contextlib.redirect_stderr(err):
            rc = cli.main()
        self.assertEqual(rc, 1)
        payload = json.loads(err.getvalue())["error"]
        self.assertEqual(payload["kind"], "dashboard_failed")
        self.assertIn("snapshot boom", payload["detail"])
        self.assertIn("thaw boom", payload["detail"])

class Encoding(unittest.TestCase):
    """The file packs each table column by column; reading it gives the builder's tables back."""

    def wire(self, snap):
        text = snapshot.encode(snap)
        return json.loads(text[len(snapshot.PREFIX):-len(snapshot.SUFFIX)])

    def read(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "snapshot.js").write_text(text)
            return snapshot.read_snapshot(Path(tmp))

    def packed(self, table):
        return self.read(snapshot.PREFIX + json.dumps(
            {"schema": snapshot.SCHEMA, "tables": {"example": table}}) + snapshot.SUFFIX)

    def test_every_value_and_table_field_reads_back_as_built(self):
        cells = [None, 0, 0.0, False, "", [], {}, "claude-code", 1, 1.0, True, [None], {"scope": ["global", "project"]}]
        tables = {
            "mixed": {"columns": ["cell", "repeat", "index"],
                      "rows": [[cell, "claude-code", i] for i, cell in enumerate(cells * 3)]},
            "runs": {"columns": ["harness", "empty", "tags"],
                     "rows": [[h, None, {"scope": ["global", "project"]}]
                              for h in ["claude-code"] * 40 + ["codex"] * 40 + ["claude-code"] * 40]},
            "fields": {"columns": ["task_id"], "rows": [["obs-000001"]], "stale_records": 2, "min_days": 14},
            "empty": {"columns": ["task_id", "title"], "rows": [], "stale_records": 0},
            "no_columns": {"columns": [], "rows": [[], []]},
        }
        snap = {"schema": snapshot.SCHEMA, "host": "fixture", "tables": tables}
        original = json.loads(json.dumps(snap))
        encoded = snapshot.encode(snap)
        self.assertEqual(snap, original)  # encoding never changes the builder's fact tables
        back = self.read(encoded)
        self.assertEqual(back, original)
        # Equal cells of different types stay apart: 0, 0.0 and False, 1, 1.0 and True.
        self.assertEqual([type(row[0]) for row in back["tables"]["mixed"]["rows"]],
                         [type(row[0]) for row in original["tables"]["mixed"]["rows"]])

    def test_a_column_is_written_in_the_shortest_of_its_three_forms(self):
        days = [f"2026-11-{day:02d}" for day in range(1, 31)]
        rows = [[harness, days[(i * 7) % 30], i * 1001] for i, harness in
                enumerate(["claude-code"] * 200 + ["codex"] * 200)]
        table = self.wire({"schema": snapshot.SCHEMA, "tables": {
            "example": {"columns": ["harness", "day", "n"], "rows": rows, "stale_records": 1}}})["tables"]["example"]
        self.assertEqual({key: table[key] for key in ("columns", "count", "stale_records")},
                         {"columns": ["harness", "day", "n"], "count": 400, "stale_records": 1})
        self.assertNotIn("rows", table)
        harness, day, n = table["data"]
        self.assertEqual(harness, {"values": ["claude-code", "codex"], "runs": [0, 200, 1, 200]})
        self.assertEqual((day["values"], day["codes"][:5]), ([days[(i * 7) % 30] for i in range(30)], [0, 1, 2, 3, 4]))
        self.assertEqual(n, [i * 1001 for i in range(400)])
        size = lambda value: len(json.dumps(value, separators=(",", ":")))
        for column, cells in zip(table["data"], zip(*rows)):
            values = list(dict.fromkeys(cells))
            codes = [values.index(cell) for cell in cells]
            runs = [x for code in dict.fromkeys(codes) for x in (code, codes.count(code))]
            others = [list(cells), {"values": values, "codes": codes}]
            if column is harness:   # the only column here whose equal cells are all adjacent
                others.append({"values": values, "runs": runs})
            self.assertLessEqual(size(column), min(size(other) for other in others))

    def test_a_selection_table_of_long_runs_packs_to_a_fraction_of_its_rows(self):
        """The shape that reached the size cap: selections, harnesses and days repeated in long
        runs beside one varying piece and mostly empty measures (obs-2238a3)."""
        rows = [[days, scope, harness, f"2026-11-{day:02d}", f"/skills/piece-{piece}/SKILL.md", 0, None, None,
                 "estimated tokens", ["model"], ["skill"], ["not_seen_loading"]]
                for days in (7, 30) for scope in ("all", "project") for harness in ("claude-code", "codex")
                for day in range(1, 31) for piece in range(25)]
        table = {"columns": ["selection_days", "selection_scope", "harness", "day", "piece", "n_observed", "mean",
                             "median", "unit", "ratio_sources", "scopes", "flags"], "rows": rows}
        encoded = snapshot.encode({"schema": snapshot.SCHEMA, "tables": {"usage_trend_composition": table}})
        self.assertEqual(self.read(encoded)["tables"]["usage_trend_composition"], table)
        plain = len(json.dumps(table, separators=(",", ":")))
        self.assertLess(len(encoded), plain * 0.05)
        # Row-wise packing wrote a code and a comma for each of a row's twelve cells at best.
        self.assertLess(len(encoded), len(rows) * 12 * 2 * 0.2)

    def test_object_cells_that_differ_only_in_key_order_stay_apart(self):
        rows = [[{"cell": 1, "size": 2}], [{"size": 2, "cell": 1}], [{"cell": 1, "size": 2}]]
        text = snapshot.encode({"schema": snapshot.SCHEMA, "tables": {"example": {"columns": ["fallback"], "rows": rows}}})
        back = self.read(text)["tables"]["example"]["rows"]
        self.assertEqual([list(row[0]) for row in back], [["cell", "size"], ["size", "cell"], ["cell", "size"]])

    def test_a_table_field_named_for_the_packing_is_refused(self):
        for field in ("count", "data"):
            with self.subTest(field=field), self.assertRaisesRegex(
                    ValueError, f"example table: its field '{field}' is a name the packing writes"):
                snapshot.encode({"schema": snapshot.SCHEMA, "tables": {
                    "example": {"columns": ["k"], "rows": [["a"]], field: 3}}})

    def test_a_row_of_another_width_is_refused(self):
        for rows in ([["a", 1], ["b"]], [["a", 1], ["b", 2, 3]]):
            with self.subTest(rows=rows), self.assertRaisesRegex(
                    ValueError, "example table: row 1 has .* cells for 2 columns"):
                snapshot.encode({"schema": snapshot.SCHEMA, "tables": {"example": {"columns": ["k", "v"], "rows": rows}}})

    def test_the_reader_refuses_another_schema(self):
        for schema in (1, 3, None):
            with self.subTest(schema=schema):
                text = snapshot.PREFIX + json.dumps({"schema": schema, "tables": {
                    "usage": {"columns": ["day"], "rows": [["2026-11-01"]]}}}) + snapshot.SUFFIX
                with self.assertRaisesRegex(ValueError, f"snapshot schema {schema}.*reads schema 2.*run obs dashboard build"):
                    self.read(text)

    def test_the_reader_refuses_a_column_that_does_not_hold_one_cell_per_row(self):
        for name, table in (
                ("short plain", {"columns": ["k"], "count": 3, "data": [["a", "b"]]}),
                ("long codes", {"columns": ["k"], "count": 1, "data": [{"values": ["a"], "codes": [0, 0]}]}),
                ("short runs", {"columns": ["k"], "count": 3, "data": [{"values": ["a"], "runs": [0, 2]}]}),
                ("missing column", {"columns": ["k", "v"], "count": 1, "data": [["a"]]}),
                ("extra column", {"columns": ["k"], "count": 1, "data": [["a"], ["b"]]}),
                ("short second column", {"columns": ["k", "v"], "count": 2, "data": [["a", "b"], ["x"]]}),
                ("long last column", {"columns": ["k", "v", "w"], "count": 1, "data": [["a"], ["x"], {"values": ["y"], "codes": [0, 0]}]})):
            with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError, "example table: its packed columns do not hold"):
                self.packed(table)

    def test_the_reader_refuses_a_column_that_is_not_one_of_the_three_forms(self):
        coded = lambda codes, values=("a", "b"): {"columns": ["k"], "count": len(codes),
                                                  "data": [{"values": values, "codes": codes}]}
        runs = lambda runs, count: {"columns": ["k"], "count": count, "data": [{"values": ["a", "b"], "runs": runs}]}
        for name, table in (
                ("negative code", coded([0, -1])), ("code past the values", coded([0, 2])),
                ("fractional code", coded([0, 1.0])), ("text code", coded([0, "1"])), ("true as a code", coded([0, True])),
                ("codes not a list", coded("01")), ("values not a list", coded([0, 1], values="ab")),
                ("no values", {"columns": ["k"], "count": 1, "data": [{"codes": [0]}]}),
                ("neither codes nor runs", {"columns": ["k"], "count": 1, "data": [{"values": ["a"]}]}),
                ("text column", {"columns": ["k"], "count": 2, "data": ["ab"]}),
                ("null column", {"columns": ["k"], "count": 0, "data": [None]}),
                ("odd runs", runs([0, 1, 1], 1)), ("negative run code", runs([-1, 2], 2)),
                ("run code past the values", runs([2, 2], 2)), ("negative run length", runs([0, 3, 1, -1], 2)),
                ("fractional run length", runs([0, 2.0], 2)), ("runs not a list", runs({"0": 2}, 2)),
                ("a run far longer than the table", runs([0, 10 ** 12], 2)),
                ("data not a list", {"columns": ["k"], "count": 1, "data": {"0": ["a"]}}),
                ("no data", {"columns": ["k"], "count": 1}), ("no count", {"columns": ["k"], "data": [["a"]]}),
                ("text count", {"columns": ["k"], "count": "1", "data": [["a"]]}),
                ("true count", {"columns": ["k"], "count": True, "data": [["a"]]}),
                ("negative count", {"columns": [], "count": -1, "data": []})):
            with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError, "example table: its packed columns do not hold"):
                self.packed(table)

    def test_an_empty_run_reads_as_no_rows(self):
        table = self.packed({"columns": ["k"], "count": 2, "data": [{"values": ["a", "b"], "runs": [1, 0, 0, 2]}]})
        self.assertEqual(table["tables"]["example"]["rows"], [["a"], ["a"]])

    def test_each_packed_form_reads_back(self):
        table = self.packed({"columns": ["plain", "coded", "run"], "count": 4, "note": "kept", "data": [
            [1, None, [], {"a": 0}], {"values": [None, "x"], "codes": [1, 0, 0, 1]},
            {"values": ["a", None], "runs": [0, 1, 1, 2, 0, 1]}]})["tables"]["example"]
        self.assertEqual(table, {"columns": ["plain", "coded", "run"], "note": "kept", "rows": [
            [1, "x", "a"], [None, None, None], [[], None, None], [{"a": 0}, "x", "a"]]})
