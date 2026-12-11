import copy
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.views import calendar, holders
from obs.dashboard import snapshot
from obs.harness import stores
from support.harness_metadata import DECLARATIONS
from support.dashboard_fixtures import empty_resolve
from obs.reports import runner
from obs.views import apply
from support.concurrency_fixture import cte_names
from support.dashboard_fixtures import (NOW, TZ, _insert, add_event, add_file, add_outcome_series, add_outcome_task,
                                add_session, add_task, add_turn, costed_fixture, mixed, ms, open_fixture)
from support.outcome_credit import credit

GOLDEN = Path(__file__).with_name("golden_dashboard_tables.json")

LIVE = {"schema": 1, "generated_at": NOW - 30_000, "complete": True, "diagnostics": [],
        "findings": [{"id": "f1", "kind": "stalled", "task_id": "a-000001",
                      "session_key": "claude-code:s1", "owner": "agent", "next_action": "resume",
                      "first_seen": NOW - 600_000, "last_seen": NOW - 30_000,
                      "evidence_class": "observed"},
                     {"id": "d1", "kind": "drift", "first_seen": 1,
                      "series": {"name": "x", "category": None, "harness": "codex", "model": None}}]}
DRIFT = {"schema": 1, "evaluated_at": NOW - 60_000, "complete": True, "diagnostics": [],
         "episodes": [{"series": {"name": "sessions.questions/human_turns", "category": None,
                                  "harness": "codex", "model": None},
                       "detector": "zero-collapse", "direction": "loss", "cause": "observed",
                       "first_day": "2026-09-05", "detected_day": "2026-09-05",
                       "first_seen": NOW - 86_400_000, "last_seen": NOW - 60_000,
                       "evidence_class": "inferred"}]}


class Snapshot(unittest.TestCase):
    def test_harnesses_is_the_shared_constant(self):
        self.assertIs(snapshot.HARNESSES, stores.HARNESSES)

    def test_pi_rows_enter_the_usage_table(self):
        for file_id, harness in ((1, "codex"), (2, "pi")):
            add_file(self.conn, file_id, harness)
            add_session(self.conn, file_id, harness, "session", "a", NOW - 2000, NOW - 1000)
            add_turn(self.conn, file_id, harness, "session", "response", 1, NOW - 1500)
        tables = self.build()["tables"]
        self.assertEqual({row[1] for row in tables["usage"]["rows"]}, {"codex", "pi"})
        self.assertEqual({row[0] for row in tables["coverage"]["rows"]}, {"codex", "pi"})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.conn = open_fixture(self.state); self.addCleanup(self.conn.close)
        self.env = {"XDG_CONFIG_HOME": str(Path(tmp.name) / "config")}

    def build(self):
        return snapshot.snapshot(self.conn, self.state, NOW, 30, TZ, self.env, "fixture", run_names=empty_resolve, declarations=DECLARATIONS)

    def with_activity(self):
        mixed(self.conn)
        self.conn.execute("INSERT INTO index_runs (started_ms, finished_ms, complete) VALUES (?, ?, 1)",
                          (NOW - 3_700_000, NOW - 3_600_000))
        (self.state / "findings.json").write_text(json.dumps(LIVE))
        (self.state / "drift.json").write_text(json.dumps(DRIFT))

    def test_contract(self):
        self.with_activity()
        snap = self.build()
        self.assertEqual(set(snap), {"schema", "host", "built_at_ms", "tz", "window", "index",
                                     "measures", "attention", "tables", "sections", "harness_colors"})
        self.assertEqual((snap["schema"], snap["host"], snap["tz"], snap["built_at_ms"]),
                         (snapshot.SCHEMA, "fixture", "America/New_York", NOW))
        self.assertEqual(snap["index"]["last_complete_run_ms"], NOW - 3_600_000)
        self.assertEqual(set(snap["tables"]), {"usage", "tools", "skills", "failed_calls", "sessions",
                                               "coverage", "task_usage", "task_diagnostics",
                                               "tasks", "task_stages", "recurrences", "revisits", "doc_findings",
                                               "long_doing", *snapshot.HEALTH_TABLES, *snapshot.OUTCOME_TABLES, *snapshot.USAGE_TREND_TABLES})
        for name, section in snap["sections"].items():
            self.assertTrue(set(section["evidence"].values()) <= snapshot.EVIDENCE, name)
        self.assertEqual({n: s["waiting_on"] for n, s in snap["sections"].items() if s["status"] == "pending"},
                         {"loops": [], "tests": [], "ci": []})
        self.assertEqual(snap["sections"]["tool_failures"],
                         {"status": "ok", "waiting_on": [],
                          "evidence": {"errors": "observed", "labels": "inferred"}})
        self.assertTrue(all(not m["waiting_on"] for m in snap["measures"]))
        json.dumps(snap)  # serializable as is

    def test_test_timings_are_unavailable_on_the_dashboard(self):
        measures = [m for m in self.build()["measures"] if m["measure"] == "tests"]
        self.assertTrue(measures)
        for measure in measures:
            self.assertFalse(measure["available"])
            self.assertEqual(measure["reason"], "Test timings are not shown in the dashboard yet")

    def test_attention_lists_missed_recurrences_as_of_the_build(self):
        day = 86_400_000
        for task_id, status, overdue in (("demo-missed", "done", 3), ("demo-due", "done", 0.5)):
            self.conn.execute(
                "INSERT INTO task_records (project, task_id, status, title, child_count, "
                "indexed_at_ms, every, last_done_ms, due_ms) VALUES ('demo', ?, ?, ?, 0, 1, '14d', ?, ?)",
                (task_id, status, task_id, NOW - int(overdue * day) - 14 * day, NOW - int(overdue * day)))
        snap = self.build()
        table = snap["tables"]["recurrences"]
        rows = [dict(zip(table["columns"], row)) for row in table["rows"]]
        self.assertEqual([(r["task_id"], r["project"], r["days_overdue"]) for r in rows],
                         [("demo-missed", "demo", 3.0)])
        self.assertEqual(table["stale_records"], 2)   # both rows predate evidence version 4
        self.assertIn("recurrences", snapshot.SECTIONS["attention"]["tables"])
        self.assertEqual(snap["sections"]["attention"]["evidence"]["recurrences"], "claimed")

    def test_attention_lists_elapsed_deferrals_as_of_the_build(self):
        _insert(self.conn, "task_records", project="demo", task_id="demo-revisit", title="Revisit",
                status="todo", child_count=0, indexed_at_ms=1,
                defer_ms=ms(2026, 8, 1), evidence_version=10)
        add_task(self.conn, "demo-stale", "demo", status="todo")
        snap = self.build()
        table = snap["tables"]["revisits"]
        rows = [dict(zip(table["columns"], row)) for row in table["rows"]]
        self.assertEqual([(r["task_id"], r["defer"]) for r in rows], [("demo-revisit", "2026-08-01")])
        self.assertEqual(table["stale_records"], 1)
        self.assertEqual(snap["sections"]["attention"]["evidence"]["revisits"], "per entry")

    def test_attention_lists_aged_doc_findings_as_of_the_build(self):
        day = 86_400_000
        for task_id, status in (("demo-aaaaaa", "todo"), ("demo-000001", "todo"), ("demo-000002", "todo")):
            self.conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                              "indexed_at_ms) VALUES ('demo', ?, ?, ?, 0, 1)", (task_id, status, task_id))
        for note_index, owner, age in ((0, "demo-000001", 20), (1, "demo-000002", 2)):
            self.conn.execute("INSERT INTO task_events VALUES ('demo-aaaaaa', ?, ?, 'doc_review', NULL, "
                              "'resolution', ?, 'claimed')",
                              (note_index, NOW - age * day,
                               json.dumps({"findings": [{"text": "README.md: x", "owner": owner}]})))
        snap = self.build()
        table = snap["tables"]["doc_findings"]
        self.assertEqual([dict(zip(table["columns"], row))["owner"] for row in table["rows"]], ["demo-000001"])
        self.assertEqual((table["min_days"], table["stale_records"]), (14, 3))
        self.assertIn("doc_findings", snapshot.SECTIONS["attention"]["tables"])
        self.assertEqual(snap["sections"]["attention"]["evidence"]["doc_findings"], "claimed")

    def test_attention_lists_long_doing_tasks_as_of_the_build(self):
        day = 86_400_000
        for task_id, status, root_status, started, checkout in (
                ("demo-nostart", "doing", "doing", None, None),
                ("demo-branch", "done", "doing", NOW - day, "/w/topic"),
                ("demo-silent", "doing", "doing", NOW - 9 * day, None),
                ("demo-recent", "doing", "doing", NOW - day, None)):
            _insert(self.conn, "task_records", project="demo", task_id=task_id, title=f"Title {task_id}",
                    status=status, root_status=root_status, size="s", created_ms=NOW - 2 * day,
                    started_ms=started, checkout=checkout, child_count=0, indexed_at_ms=NOW)
        snap = self.build()
        table = snap["tables"]["long_doing"]
        rows = [dict(zip(table["columns"], row)) for row in table["rows"]]
        self.assertEqual([(r["task_id"], r["inferred_shape"]) for r in rows],
                         [("demo-silent", "silent"), ("demo-nostart", "no-start"), ("demo-branch", "done-on-branch")])
        self.assertEqual(rows[0]["title"], "Title demo-silent")
        self.assertEqual(rows[0]["age_over_floor"], 3)
        self.assertIn("long_doing", snapshot.SECTIONS["attention"]["tables"])
        self.assertEqual(snap["sections"]["attention"]["evidence"]["long_doing"], "per entry")
        self.assertEqual(snap["sections"]["attention"]["status"], "ok")

    def test_a_failed_long_doing_query_marks_only_that_table(self):
        with patch.object(snapshot, "long_doing", side_effect=sqlite3.OperationalError("boom")):
            snap = self.build()
        self.assertNotIn("long_doing", snap["tables"])
        self.assertIn("recurrences", snap["tables"])
        self.assertEqual(snap["sections"]["attention"]["error"], {"long_doing": "OperationalError"})
        self.assertEqual([name for name, section in snap["sections"].items() if section["status"] == "error"],
                         ["attention"])

    def test_attention_keeps_published_times_and_leaves_drift_to_drift_json(self):
        self.with_activity()
        attention = self.build()["attention"]
        live, drift = attention["live"], attention["drift"]
        self.assertEqual((live["status"], live["published_at_ms"], live["stale_after_ms"]),
                         ("ok", NOW - 30_000, 120_000))
        self.assertEqual([(e["kind"], e["task"], e["project"], e["harness"]) for e in live["entries"]],
                         [("stalled", "a-000001", "a", "claude-code")])
        self.assertEqual((drift["status"], drift["published_at_ms"], drift["stale_after_ms"]),
                         ("ok", NOW - 60_000, 10_800_000))
        self.assertEqual([(e["series"], e["harness"], e["project"]) for e in drift["entries"]],
                         [("sessions.questions/human_turns", "codex", None)])

    def test_an_incomplete_source_says_so_apart_from_freshness(self):
        self.with_activity()
        partial = dict(LIVE, complete=False, findings=[],
                       diagnostics=[{"kind": "deadline_exceeded"}, {"kind": "worktree_missing"},
                                    {"kind": "worktree_missing"}])
        (self.state / "findings.json").write_text(json.dumps(partial))
        live = self.build()["attention"]["live"]
        self.assertEqual((live["status"], live["complete"], live["entries"]), ("ok", False, []))
        self.assertEqual(live["diagnostics"], {"deadline_exceeded": 1, "worktree_missing": 2})
        drift = self.build()["attention"]["drift"]
        self.assertEqual((drift["complete"], drift["diagnostics"]), (True, {}))

    def test_a_failing_table_marks_its_sections_and_keeps_the_rest(self):
        self.with_activity()
        with patch.object(snapshot, "coverage", side_effect=sqlite3.OperationalError("boom")):
            snap = self.build()
        self.assertEqual(snap["sections"]["coverage"]["status"], "error")
        self.assertEqual(snap["sections"]["coverage"]["error"], {"coverage": "OperationalError"})
        self.assertEqual(snap["sections"]["spend"]["status"], "ok")
        self.assertNotIn("coverage", snap["tables"])

    def test_empty_window_builds(self):
        snap = self.build()
        # The headline measures, their scalar coverage and their windows always report.
        self.assertTrue(all(table["rows"] == [] for name, table in snap["tables"].items()
                            if name not in ("outcomes_measures", "outcomes_coverage", "outcomes_windows", *snapshot.USAGE_TREND_TABLES)))
        self.assertIn(["m1", "series", 0, "rounds", "E1"], snap["tables"]["outcomes_measures"]["rows"])
        self.assertEqual(snap["tables"]["outcomes_coverage"]["rows"],
                         [["verdict_unknown", "", 0],
                          *(["done_without_close", cause, 0]
                            for cause in ("no_done_marker", "stale_record", "recurring", "not_derived")),
                          ["contradicted", "rounds", 0]])
        self.assertEqual(len(snap["tables"]["outcomes_windows"]["rows"]), 3)
        self.assertEqual({s["status"] for s in snap["sections"].values()}, {"ok", "pending"})
        self.assertEqual(snap["attention"]["live"]["status"], "missing")
        self.assertIsNone(snap["index"]["last_complete_run_ms"])

    def test_unreadable_findings_do_not_stop_the_build(self):
        self.with_activity()
        (self.state / "findings.json").write_text('{"schema": 1, "generated_')
        snap = self.build()
        self.assertEqual(snap["attention"]["live"]["status"], "unreadable")
        self.assertEqual(snap["attention"]["drift"]["status"], "ok")
        self.assertTrue(snap["tables"]["usage"]["rows"])

    def test_a_findings_path_that_cannot_be_read_is_unreadable(self):
        self.with_activity()
        (self.state / "findings.json").unlink()
        (self.state / "findings.json").mkdir()
        snap = self.build()
        self.assertEqual(snap["attention"]["live"]["status"], "unreadable")
        self.assertEqual(snap["attention"]["drift"]["status"], "ok")
        self.assertTrue(snap["tables"]["usage"]["rows"])

    def test_no_transcript_text_reaches_the_snapshot(self):
        self.with_activity()
        c = self.conn
        add_file(c, 6, "claude-code")
        add_session(c, 6, "claude-code", "s6", "a", ms(2026, 9, 22, 9), ms(2026, 9, 22, 10),
                    cwd="/MARKER-cwd", worktree="MARKER-worktree", tasks_cmds='{"MARKER-cmd": 1}')
        c.execute("INSERT INTO turns (file_id, harness, session_id, response_id, seq, at_ms, model, "
                  "context_tokens, cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, "
                  "thinking_tokens, after_compaction, output_text_bytes, prompt_bytes, native, effort) "
                  "VALUES (6, 'claude-code', 's6', 'r6', 1, ?, 'm1', 1, 0, 0, 1, 1, 0, 0, 0, 0, "
                  "'{\"MARKER-native\": 1}', NULL)", (ms(2026, 9, 22, 9, 5),))
        c.execute("INSERT INTO injections (file_id, harness, session_id, record_offset, piece_index, "
                  "response_id, at_ms, kind, source, bytes) VALUES (6, 'claude-code', 's6', 0, 0, 'r6', ?, "
                  "'instructions', 'MARKER-source', 10)", (ms(2026, 9, 22, 9, 5),))
        add_task(c, "a-000007", "a")
        add_event(c, "a-000007", 0, ms(2026, 9, 22, 9, 10), "gate", key="claude-code:s6",
                  state="verified", detail="MARKER-detail")
        self.assertNotIn("MARKER", json.dumps(self.build()))


class Outcomes(unittest.TestCase):
    """The outcomes section: comparison cells beside both
    attributions' retained/total tables and the cross-check, the headline measures and
    their coverage, all labelled inferred."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.conn = open_fixture(self.state); self.addCleanup(self.conn.close)
        self.env = {"XDG_CONFIG_HOME": str(Path(tmp.name) / "config")}

    def build(self):
        return snapshot.snapshot(self.conn, self.state, NOW, 30, TZ, self.env, "fixture", run_names=empty_resolve, declarations=DECLARATIONS)

    def add(self, task, harness, verdicts, state="attributed", writes=None, at=None):
        add_outcome_series(self.conn, task, credit(state, harness, writes=writes), verdicts, at=at)

    def add_task(self, task, harness, close, complete=1, reopens=0, dispositions=None):
        add_outcome_task(self.conn, task, credit("attributed", harness), close, complete=complete,
                         reopens=reopens, dispositions=dispositions)

    def seed_costed(self):
        costed_fixture(self.conn)

    def test_tables_match_the_golden(self):
        self.seed_costed()
        tables = self.build()["tables"]
        for name in ("task_usage", "task_stages", "outcomes", "tasks"):
            self.assertTrue(tables[name]["rows"], name)
        stages = [dict(zip(tables["task_stages"]["columns"], r)) for r in tables["task_stages"]["rows"]]
        self.assertTrue(any(r["output_tokens"] > 0 for r in stages))
        self.assertTrue(any(r["stage"] == "implementing" for r in stages))
        cost_cells = [r for r in tables["outcomes"]["rows"] if r[tables["outcomes"]["columns"].index("measure")] == "cost_output_tokens"]
        self.assertTrue(any(r[tables["outcomes"]["columns"].index("n")] > 0 for r in cost_cells))
        got = json.loads(json.dumps({k:v for k,v in tables.items() if k not in snapshot.USAGE_TREND_TABLES}))
        if os.environ.get("OBS_WRITE_GOLDEN") == "1":
            GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        self.assertEqual(got, json.loads(GOLDEN.read_text()))

    def rows(self, snap, name):
        table = snap["tables"][name]
        return [dict(zip(table["columns"], row)) for row in table["rows"]]

    def test_outcomes_table_and_section(self):
        snap = self.build()
        self.assertEqual(snap["tables"]["outcomes"]["columns"],
                         ["factor", "measure", "stratum", "value", "total", "attributed", "n", "mean", "suppressed",
                          "suppressed_reason", "scope"])
        self.assertEqual(snap["sections"]["outcomes"]["status"], "ok")

    def test_every_view_is_labelled_inferred(self):
        evidence = self.build()["sections"]["outcomes"]["evidence"]
        self.assertEqual(evidence["comparisons"], "inferred")
        self.assertEqual(evidence["authorship"], "inferred")
        self.assertEqual(set(snapshot.SECTIONS["outcomes"]["tables"]), set(snapshot.OUTCOME_TABLES))

    def test_an_unvalidated_comparison_is_suppressed_with_its_reason_and_no_mean(self):
        for i in range(6):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
            self.add(f"demo-00002{i}", "codex", ["accept"])
        self.add("demo-000099", "gemini", ["revise", "accept"], at=ms(2026, 8, 1))   # before the window
        rows = [r for r in self.rows(self.build(), "outcomes")
                if r["factor"] == "harness" and r["measure"] == "m1_revisions"]
        stratum = json.dumps({"artifact": "spec", "complexity": "mid", "process": "planned", "project": "demo",
                              "size": "m"})
        self.assertEqual(rows, [{"factor": "harness", "measure": "m1_revisions", "stratum": stratum,
                                 "value": "claude-code", "total": 6, "attributed": 6, "n": 6, "mean": None,
                                 "suppressed": True, "suppressed_reason": "unvalidated:E1", "scope": "rounds"},
                                {"factor": "harness", "measure": "m1_revisions", "stratum": stratum,
                                 "value": "codex", "total": 6, "attributed": 6, "n": 6, "mean": None,
                                 "suppressed": True, "suppressed_reason": "unvalidated:E1", "scope": "rounds"}])

    def test_a_single_value_comparison_is_left_out_and_counted(self):
        for i in range(6):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
        snap = self.build()
        self.assertEqual([r for r in self.rows(snap, "outcomes") if r["factor"] == "harness"], [])
        omitted = {r["name"]: r["value"] for r in self.rows(snap, "outcomes_coverage")
                   if r["part"] == "comparisons_under_two_values"}
        # m1_revisions and m2_rank1 over the one stratum; model and effort are unassigned, so
        # their comparisons have no cell at all and count too.
        self.assertEqual(omitted, {"harness": 2, "model": 2, "effort": 2})
        # The retained and cross-check tables still carry the factor.
        self.assertTrue([r for r in self.rows(snap, "outcomes_retained") if r["factor"] == "harness"])

    def test_a_suppressed_comparison_keeps_its_counts_and_carries_no_mean(self):
        for i in range(6):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
        for i in range(6):
            self.add(f"demo-00002{i}", "codex", ["accept"], state="attributed" if i < 2 else "mixed",
                     writes="unknown")
        cells = {r["value"]: r for r in self.rows(self.build(), "outcomes")
                 if r["factor"] == "harness" and r["measure"] == "m1_revisions"}
        self.assertEqual({(c["suppressed"], c["suppressed_reason"]) for c in cells.values()}, {(True, "low_retention")})
        # claude-code alone would have a mean over 6 series; a suppressed comparison shows none.
        self.assertEqual({value: (c["total"], c["attributed"], c["n"], c["mean"]) for value, c in cells.items()},
                         {"claude-code": (6, 6, 6, None), "codex": (6, 2, 2, None), "gemini": (4, 0, 0, None)})

    def test_retained_tables_of_both_methods_and_the_cross_check(self):
        for i in range(3):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"], writes="unknown")
        self.add("demo-000020", "codex", ["accept"], state="several", writes="unknown")
        snap = self.build()
        self.assertEqual(snap["tables"]["outcomes_retained"]["columns"][:8],
                         ["method", "factor", "value", "artifact", "total", "attributed", "several", "unknown"])
        retained = {(r["method"], r["value"]): r for r in self.rows(snap, "outcomes_retained")
                    if r["factor"] == "harness"}
        self.assertEqual({key: (r["total"], r["attributed"], r["several"], r["unknown"])
                          for key, r in retained.items()},
                         {("claims", "claude-code"): (6, 6, 0, 0), ("claims", None): (1, 0, 1, 0),
                          ("writes", None): (7, 0, 0, 7)})
        self.assertEqual(snap["tables"]["outcomes_cross"]["columns"],
                         ["factor", "value", "artifact", "total", "agree", "write_unavailable", "contradicted",
                          "claim_unavailable"])
        cross = {r["value"]: r for r in self.rows(snap, "outcomes_cross") if r["factor"] == "harness"}
        self.assertEqual((cross["claude-code"]["total"], cross["claude-code"]["write_unavailable"]), (6, 6))
        self.assertEqual((cross[None]["total"], cross[None]["claim_unavailable"]), (1, 1))

    def test_headline_measures_and_coverage(self):
        for i in range(5):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
        snap = self.build()
        measures = {(r["measure"], r["name"]): r["value"] for r in self.rows(snap, "outcomes_measures")}
        scopes = {r["measure"]: r["scope"] for r in self.rows(snap, "outcomes_measures")}
        unvalidated = {r["measure"]: r["unvalidated"] for r in self.rows(snap, "outcomes_measures")}
        self.assertEqual(unvalidated, {"m1": "E1", "m2": "E1", "m3": "E1", "m4": None, "m5": None, "m6": None,
                                       "m7": None})
        self.assertEqual(scopes, {"m1": "rounds", "m2": "rounds", "m3": "rounds", "m4": "tasks", "m5": "tasks",
                                  "m6": "tasks", "m7": "dispositions"})
        self.assertEqual((measures[("m1", "series")], measures[("m1", "accepted")],
                          measures[("m1", "mean_revisions")]), (5, 5, 1.0))
        self.assertEqual(measures[("m2", "rank1")], 5)
        self.assertEqual(measures[("m3", "round1.rank1")], 5)
        self.assertEqual({m for m, _ in measures}, {"m1", "m2", "m3", "m4", "m5", "m6", "m7"})
        self.assertIn("task-to-commit join", measures[("m4", "limitation")])
        coverage = {(r["part"], r["name"]): r["value"] for r in self.rows(snap, "outcomes_coverage")}
        self.assertEqual(coverage[("series", "inferred.complete")], 5)
        self.assertEqual(coverage[("rounds", "inferred")], 10)
        self.assertEqual(coverage[("contradicted", "rounds")], 0)
        # The fixture's five done tasks carry no lifecycle markers.
        self.assertEqual(coverage[("done_without_close", "no_done_marker")], 5)

    def test_a_mean_revisions_under_five_series_is_left_out(self):
        for i in range(4):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
        measures = {(r["measure"], r["name"]): r["value"] for r in self.rows(self.build(), "outcomes_measures")}
        self.assertEqual((measures[("m1", "accepted")], measures[("m1", "mean_revisions")]), (4, None))

    def test_a_failing_report_marks_only_the_outcomes_section(self):
        with patch.object(snapshot.report, "report", side_effect=sqlite3.OperationalError("boom")):
            snap = self.build()
        self.assertEqual(snap["sections"]["outcomes"]["status"], "error")
        self.assertEqual(snap["sections"]["outcomes"]["error"],
                         dict.fromkeys(snapshot.OUTCOME_TABLES, "OperationalError"))
        self.assertEqual(snap["sections"]["coverage"]["status"], "ok")
        self.assertFalse(set(snapshot.OUTCOME_TABLES) & set(snap["tables"]))

    def test_stale_attribution_fails_only_outcomes(self):
        self.add("demo-000001", "claude-code", ["accept"])
        before = self.build()
        self.assertEqual(before["sections"]["outcomes"]["status"], "ok")
        self.conn.execute("UPDATE outcome_derivations SET versions = ?",
                          (json.dumps({"tasks": 2, "authorship": "authorship-v4", "claims": "claims-v3"}),))
        snap = self.build()
        self.assertEqual(snap["sections"]["outcomes"]["status"], "error")
        self.assertEqual(snap["sections"]["outcomes"]["error"],
                         dict.fromkeys(snapshot.OUTCOME_TABLES, "ValueError"))
        self.assertFalse(set(snapshot.OUTCOME_TABLES) & set(snap["tables"]))
        self.assertEqual({n: s["status"] for n, s in snap["sections"].items() if n != "outcomes"},
                         {n: s["status"] for n, s in before["sections"].items() if n != "outcomes"})

    def test_task_measures_use_their_own_follow_up_window(self):
        day = 86_400_000
        self.add_task("demo-000a01", "claude-code", NOW - 40 * day, reopens=1, dispositions={"fixed": 1})
        self.add_task("demo-000a02", "codex", NOW - 40 * day, dispositions={"fixed": 2})
        self.add_task("demo-000a03", "claude-code", NOW - 10 * day, complete=0, reopens=1)   # follow-up open
        self.add_task("demo-000a04", "codex", NOW - 70 * day, reopens=1)                     # before it
        snap = self.build()
        measures = {(r["measure"], r["name"]): r["value"] for r in self.rows(snap, "outcomes_measures")}
        self.assertEqual((measures[("m6", "tasks")], measures[("m6", "reopened")]), (2, 1))
        self.assertEqual((measures[("m7", "tasks")], measures[("m7", "fixed")]), (3, 3))
        m6 = [r for r in self.rows(snap, "outcomes") if r["factor"] == "harness" and r["measure"] == "m6_reopened"]
        self.assertEqual({r["value"]: (r["total"], r["scope"]) for r in m6},
                         {"claude-code": (1, "tasks"), "codex": (1, "tasks")})
        windows = {r["scope"]: r for r in self.rows(snap, "outcomes_windows")}
        # The dashboard window is 2026-08-28 to 2026-09-26; tasks start 30 days earlier and
        # count for M4–M6 only when closed at least 30 days before the build.
        self.assertEqual((windows["rounds"]["first_day"], windows["rounds"]["last_day"]),
                         ("2026-08-28", "2026-09-26"))
        self.assertEqual(windows["tasks"]["label"],
                         "tasks closed 2026-07-29 – 2026-08-27, 30-day follow-up complete")
        self.assertEqual((windows["dispositions"]["first_day"], windows["dispositions"]["last_day"]),
                         ("2026-07-29", "2026-09-26"))

    def test_the_report_reads_the_snapshot_time_and_the_task_window(self):
        real = snapshot.report.report
        with patch.object(snapshot.report, "report", wraps=real) as report:
            self.build()
        window = calendar.window(NOW, 30, TZ)
        self.assertEqual(report.call_args.kwargs,
                         {"since_ms": window["start_ms"], "now_ms": NOW,
                          "task_since_ms": ms(2026, 7, 29, 0), "costs": {}, "declarations": DECLARATIONS})

    def test_a_badly_stored_round_marks_only_the_outcomes_section(self):
        self.add("demo-000b01", "claude-code", ["accept"])
        self.conn.execute("UPDATE outcome_rounds SET findings = '[]'")
        snap = self.build()
        self.assertEqual(snap["sections"]["outcomes"]["status"], "error")
        self.assertEqual(snap["sections"]["outcomes"]["error"],
                         dict.fromkeys(snapshot.OUTCOME_TABLES, "AttributeError"))
        self.assertEqual({s["status"] for n, s in snap["sections"].items() if n != "outcomes"}, {"ok", "pending"})

    def test_link_coverage_is_flattened_by_kind(self):
        close = NOW - 40 * 86_400_000
        self.add_task("demo-000c01", "claude-code", close)
        for followup, kind, evidence, conflict in (("demo-000c02", "defect", "claimed", 0),
                                                   ("demo-000c03", "change", "inferred", 1)):
            _insert(self.conn, "task_records", project="demo", task_id=followup, status="todo", title="f",
                    created_ms=close + 86_400_000, child_count=0, indexed_at_ms=0)
            _insert(self.conn, "outcome_links", followup=followup, concerned="demo-000c01", kind=kind,
                    evidence=evidence, conflict=conflict)
        coverage = {(r["part"], r["name"]): r["value"] for r in self.rows(self.build(), "outcomes_coverage")}
        self.assertEqual({key: value for key, value in coverage.items() if key[0].startswith("link")},
                         {("links", "defect.claimed"): 1, ("links", "change.inferred"): 1,
                          ("link_conflicts", "change"): 1})


class FrozenTurnOwners(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.conn = open_fixture(self.state); self.addCleanup(self.conn.close)
        self.env = {"XDG_CONFIG_HOME": str(Path(tmp.name) / "config")}
        costed_fixture(self.conn)

    def build(self):
        return snapshot.snapshot(self.conn, self.state, NOW, 30, TZ, self.env, "fixture", run_names=empty_resolve, declarations=DECLARATIONS)

    def kinds(self):
        return dict(self.conn.execute(
            "SELECT name, type FROM temp.sqlite_master "
            "WHERE name IN ('turn_owners', ?) OR name LIKE 'owner%'", (apply.FROZEN,)).fetchall())

    def view_sql(self):
        return self.conn.execute("SELECT sql FROM temp.sqlite_master WHERE name = 'turn_owners'").fetchone()[0]

    def columns(self):
        return [d[0] for d in self.conn.execute("SELECT * FROM turn_owners LIMIT 0").description]

    def assertThawed(self):
        # checked before any apply_views, so a skipped thaw cannot be repaired by the test
        self.assertEqual(self.kinds(), {})

    def test_a_snapshot_leaves_no_frozen_view_or_table(self):
        self.build()
        self.assertThawed()
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)              # must not fail on DROP VIEW
        runner.run_view(self.conn, "cost", now_ms=NOW, declarations=DECLARATIONS)

    def test_a_failed_snapshot_restores_the_views_too(self):
        with patch.object(snapshot, "attention", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.build()
        self.assertThawed()
        runner.run_view(self.conn, "cost", now_ms=NOW, declarations=DECLARATIONS)
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)

    def test_a_failing_thaw_does_not_hide_a_snapshot_error(self):
        real_apply = apply.apply_views
        unwinding = False

        def fail_attention(_state):
            nonlocal unwinding
            unwinding = True
            raise sqlite3.OperationalError("snapshot boom")

        def fail_on_thaw(*args, **kwargs):
            if unwinding:
                raise sqlite3.OperationalError("views boom")
            return real_apply(*args, **kwargs)

        with patch.object(snapshot, "attention", side_effect=fail_attention), \
                patch.object(apply, "apply_views", side_effect=fail_on_thaw), \
                patch.object(apply, "thaw_turn_owners", side_effect=sqlite3.OperationalError("drop boom")), \
                self.assertRaisesRegex(sqlite3.OperationalError, "snapshot boom") as caught:
            self.build()
        self.assertTrue(any("views boom" in note for note in caught.exception.__notes__))
        self.assertTrue(any("drop boom" in note for note in caught.exception.__notes__))
        snapshot.thaw_turn_owners(self.conn, NOW)
        self.assertThawed()

    def test_a_second_snapshot_sees_rows_changed_after_the_first(self):
        first = {r[0] for r in self.build()["tables"]["task_usage"]["rows"]}
        add_task(self.conn, "a-0000f2", "a", status="done", completed=ms(2026, 9, 21, 9, 20))
        add_event(self.conn, "a-0000f2", 0, ms(2026, 9, 21, 9, 5), "start", key="codex:x1")
        add_event(self.conn, "a-0000f2", 1, ms(2026, 9, 21, 9, 20), "close", key="codex:x1")
        second = {r[0] for r in self.build()["tables"]["task_usage"]["rows"]}
        self.assertEqual(second - first, {"a-0000f2"})

    def test_a_failing_freeze_fails_the_tables_that_read_it_and_only_those(self):
        with patch.object(snapshot, "freeze_turn_owners", side_effect=sqlite3.OperationalError("boom")):
            snap = self.build()
        for name in (*snapshot.NEEDS_TURN_OWNERS, *snapshot.OUTCOME_TABLES):
            self.assertNotIn(name, snap["tables"], name)
        self.assertEqual(snap["sections"]["tasks"]["error"]["task_usage"], "OperationalError")
        self.assertEqual(snap["sections"]["outcomes"]["status"], "error")
        for name in ("coverage", "skills", "sessions"):
            self.assertEqual(snap["sections"][name]["status"], "ok", name)
        self.assertThawed()

    def test_the_freeze_stays_in_effect_through_cost_rows(self):
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        snapshot.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        try:
            snapshot.cost_rows(self.conn, NOW)
            self.assertIn(apply.FROZEN, self.view_sql())
        finally:
            snapshot.thaw_turn_owners(self.conn, NOW)
        self.assertThawed()

    def test_the_frozen_table_keeps_every_turn_owners_column(self):
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        snapshot.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        try:
            self.assertEqual(self.columns(), [
                "task_id", "harness", "response_id", "file_id", "session_id", "at_ms", "model",
                "effort", "context_tokens", "cached_tokens", "cache_write_tokens",
                "uncached_tokens", "output_tokens", "thinking_tokens", "subagent",
                "window_session_key", "window_open_ms", "window_close_ms", "window_open_note",
                "window_close_note", "basis", "stage", "stage_open_ms", "stage_close_ms",
                "stage_open_note", "stage_implicit",
                "ownership", "sharers", "cause"])
        finally:
            snapshot.thaw_turn_owners(self.conn, NOW)

    def consumers(self):
        """Each reader of the resolution, run once; the label names which one read."""
        return {
            "task_turns": lambda: self.conn.execute("SELECT * FROM task_turns").fetchall(),
            "cost": lambda: snapshot.cost_rows(self.conn, NOW),
            "cost_diagnostics": lambda: [self.conn.execute(q).fetchall()
                                         for q in runner.COST_DIAGNOSTICS.values()],
            "dashboard_diagnostics": lambda: snapshot.task_diagnostics(self.conn),
        }

    def resolution_reads(self, names):
        """Per consumer, the reads SQLite attributes to a resolution CTE. The authorizer
        names the innermost view or CTE behind a read, so a CTE name, not the view's, is
        what shows that the resolution was compiled again."""
        found = {}
        for label, run in self.consumers().items():
            seen = []
            def authorize(action, table, column, db, source):
                if action == sqlite3.SQLITE_READ and (source in names or table in names):
                    seen.append(source or table)
                return sqlite3.SQLITE_OK
            self.conn.set_authorizer(authorize)
            try:
                run()
            finally:
                self.conn.set_authorizer(None)
            found[label] = len(seen)
        return found

    def test_the_resolution_is_compiled_once_per_snapshot(self):
        views = Path(apply.VIEWS)
        declared = lambda path: set(cte_names(path.read_text()))
        names = (declared(views / "staged/turn_owners.sql") | set(apply.owner_stages()[1][:-1])) - set().union(
            *(declared(p) for p in (views / "task_turns.sql", views / "cost.sql", snapshot.SQL / "diagnostics.sql")))
        self.assertTrue(names, "no CTE name tells the resolution apart")
        win = calendar.window(NOW, 30, TZ)
        calendar.register_day(self.conn, TZ)
        holders.prepare(self.conn, win)
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        # The negative control: unfrozen, no consumer can reach a resolution at all
        for label, run in self.consumers().items():
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: turn_owners", msg=label):
                run()
        snapshot.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        try:
            self.assertEqual(self.resolution_reads(names), dict.fromkeys(self.consumers(), 0))
        finally:
            snapshot.thaw_turn_owners(self.conn, NOW)
        self.assertThawed()

    def test_the_cost_view_is_evaluated_once(self):
        with patch.object(snapshot, "cost_rows", wraps=snapshot.cost_rows) as rows:
            self.build()
        self.assertEqual(rows.call_count, 1)

    def test_a_failing_cost_evaluation_fails_stages_and_outcomes_only(self):
        with patch.object(snapshot, "cost_rows", side_effect=sqlite3.OperationalError("boom")):
            snap = self.build()
        for name in ("task_stages", *snapshot.OUTCOME_TABLES):
            self.assertNotIn(name, snap["tables"], name)
        self.assertEqual(snap["sections"]["cost_per_task"]["status"], "error")
        for name in ("coverage", "spend", "sessions"):
            self.assertEqual(snap["sections"][name]["status"], "ok", name)
        self.assertIn("task_usage", snap["tables"])
        self.assertThawed()

    def test_the_dashboard_supplies_the_outcome_report_its_cost_map(self):
        real = snapshot.report.report
        with patch.object(snapshot.report, "_costs", side_effect=AssertionError("recomputed")), \
             patch.object(snapshot.report, "report", wraps=real) as report_:
            self.build()
        self.assertIsInstance(report_.call_args.kwargs["costs"], dict)
        self.assertTrue(report_.call_args.kwargs["costs"])


class NativeFacts(unittest.TestCase):
    def test_native_fact_metadata_keeps_published_availability(self):
        measures = snapshot.measures(DECLARATIONS)
        by_key = {(r["harness"], r["measure"]): r for r in measures}
        self.assertTrue(by_key["claude-code", "questions_with_rec"]["available"])
        self.assertFalse(by_key["codex", "questions_with_rec"]["available"])
        self.assertEqual(by_key["codex", "questions_with_rec"]["reason"], "Codex questions carry no recommendation labels")
        changed = copy.deepcopy(DECLARATIONS)
        changed["claude-code"]["features"]["question_option_labels"] = False
        self.assertFalse(snapshot.measure("claude-code", "questions_with_rec", declarations=changed)["available"])
        del changed["claude-code"]["features"]["question_option_labels"]
        with self.assertRaises(KeyError):
            snapshot.measures(changed)
