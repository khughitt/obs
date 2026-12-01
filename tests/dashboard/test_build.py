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
from dashboard.test_snapshot import LIVE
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
        self.assertEqual((snap["host"], snap["schema"], snap["tz"]), ("fixture", 1, "America/New_York"))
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
        self.assertIn("largest tables", str(caught.exception))
        self.assertEqual((self.out / "snapshot.js").read_text(), "previous")

    def test_a_section_error_is_written_and_reported(self):
        with patch.object(snapshot, "coverage", side_effect=sqlite3.OperationalError("boom")):
            result = self.build()
        self.assertEqual(result["errors"], {"coverage": {"coverage": "OperationalError"}})
        self.assertEqual(snapshot.read_snapshot(self.out)["sections"]["coverage"]["status"], "error")

    def test_summary_reads_live_findings_not_the_snapshots_copy(self):
        (self.state / "findings.json").write_text(json.dumps(LIVE))
        self.build()
        fresh = dict(LIVE, generated_at=NOW + 60_000,
                     findings=[dict(LIVE["findings"][0], task_id="a-000042")])
        (self.state / "findings.json").write_text(json.dumps(fresh))
        payload = snapshot.summary(self.state, self.out, NOW + 90_000)
        self.assertEqual(payload["elsewhere"]["live"], {"status":"ok","open":1,"stale":False})
        live = snapshot.attention_view(self.state,NOW+90_000)["live"]
        self.assertEqual([e["task"] for e in live["entries"]],["a-000042"])
        self.assertEqual(payload["snapshot"]["age_ms"],90_000)
        self.assertEqual(payload["snapshot"]["index_age_ms"],60_000)
        self.assertEqual(payload["health"]["window"],"24h")

    def test_summary_of_a_partial_snapshot_keeps_what_was_built(self):
        (self.state / "findings.json").write_text(json.dumps(dict(
            LIVE,generated_at=NOW,complete=False,diagnostics=[{"kind":"deadline_exceeded"}])))
        with patch.object(snapshot._health,"health_hooks",side_effect=sqlite3.OperationalError("boom")):
            self.build()
        payload = snapshot.summary(self.state,self.out,NOW+1000)
        self.assertIsNone(payload["health"]["hooks"])
        self.assertEqual(payload["health"]["missing"],["health_hooks"])
        self.assertEqual(len(payload["health"]["daily"]),30)
        self.assertEqual(payload["elsewhere"]["live"]["status"],"incomplete")
        self.assertIsNone(payload["elsewhere"]["live"]["open"])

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
                (self.out / "snapshot.js").write_text(snapshot.PREFIX + json.dumps(old) + snapshot.SUFFIX)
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
    def test_column_dictionaries_reduce_bytes_and_roundtrip_every_value(self):
        repeated={'columns':['harness','amount','tags','empty'],
                  'rows':[['claude-code',i,{'scope':['global','project']},None] for i in range(100)]}
        snap={'tables':{'example':repeated}}
        original=json.loads(json.dumps(snap))
        encoded=snapshot.encode(snap)
        self.assertLess(len(encoded),len(snapshot.PREFIX+json.dumps(snap,separators=(',',':'))+snapshot.SUFFIX))
        self.assertEqual(snap,original)  # encoding never changes the builder's fact tables
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp);(out/'snapshot.js').write_text(encoded)
            self.assertEqual(snapshot.read_snapshot(out),original)
