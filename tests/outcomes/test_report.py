from support.harness_metadata import DECLARATIONS
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.index import db
from obs.outcomes import report
from obs.views import apply
from support.cohort_fixture import recount, shown
from support.dashboard_fixtures import _insert, add_current_derivation
from support.outcome_credit import credit

DAY = 86_400_000
D = 1_788_998_400_000   # 2026-09-10T00:00:00Z: `obs.since_ms` of `--since 2026-09-10`


def with_flow(raw, flow):
    """`raw` credit with a `skill:flow` factor in both attributions: True or False
    attributed, None unknown."""
    found = json.loads(raw)
    entry = UNKNOWN_FLOW if flow is None else {"state": "attributed", "values": [flow]}
    for method in ("claims", "writes"):
        found[method]["factors"]["skill:flow"] = entry
    found["claims"]["cross"]["skill:flow"] = "agree" if flow is not None else "claim_unavailable"
    return json.dumps(found)


UNKNOWN_FLOW = {"state": "unknown", "values": []}


class M1(unittest.TestCase):
    def test_revisions_before_first_accept_and_censoring(self):
        self.assertEqual(report.m1(["revise", "revise", "accept"]), 2)
        self.assertEqual(report.m1(["accept"]), 0)
        self.assertIsNone(report.m1(["revise"]))
        self.assertIsNone(report.m1(["revise", "unknown", "accept"]))


class Report(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)
        add_current_derivation(self.conn)

    def add(self, task, harness, verdicts, state="attributed", complete=1, reason=None, unresolved=0,
            project="demo", start_ms=1000, writes=None, artifact="spec"):
        if not self.conn.execute("SELECT 1 FROM task_records WHERE task_id = ?", (task,)).fetchone():
            _insert(self.conn, "task_records", project=project, task_id=task, status="done", title=task,
                    size="m", complexity="mid", process="planned", child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_series", task_id=task, artifact=artifact, source="inferred",
                complete=complete, reason=reason, rounds=len(verdicts))
        for seq, verdict in enumerate(verdicts):
            _insert(self.conn, "outcome_rounds", task_id=task, artifact=artifact, seq=seq, n=seq + 1,
                    at_ms=start_ms + seq, verdict=verdict, rubric="p-scale",
                    findings=json.dumps({"P1": 1} if verdict == "revise" else {}), evidence="inferred",
                    recipient="k", locator=f"{task}#{seq}",
                    authorship=credit(state, harness, unresolved, writes))

    def test_measures_and_truncated_exclusion(self):
        self.add("demo-000001", "claude-code", ["revise", "accept"])
        self.add("demo-000002", "claude-code", ["revise"], complete=0, reason="numbering")
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m1"], {"series": 1, "censored": 0, "revisions": [1]})
        self.assertEqual(out["measures"]["m2"], {"rank1": 1, "rank2": 0, "rank3": 0, "unknown": 0})
        self.assertEqual(out["coverage"]["series"]["inferred"],
                         {"complete": 1, "truncated": {"numbering": 1}})

    def test_unassigned_units_stay_in_the_denominator(self):
        for i in range(5):
            self.add(f"demo-00003{i}", "claude-code", ["revise", "accept"])
        for i in range(95):
            self.add(f"demo-1{i:05x}", "claude-code", ["revise", "accept"], state="unknown")
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m2] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m2_rank1"]
        self.assertEqual((m2["units"], m2["unassigned"], m2["suppressed"], m2["suppressed_reason"]),
                         (100, 95, True, "unassigned"))
        unassigned = [r for r in out["retained"]
                      if r["factor"] == "harness" and r["value"] is None and r["method"] == "claims"]
        self.assertEqual((unassigned[0]["total"], unassigned[0]["unknown"]), (190, 190))

    def test_a_several_round_is_unassigned(self):
        # More than one participant leaves a round out of every cell
        for i in range(5):
            self.add(f"demo-00004{i}", "claude-code", ["revise", "accept"])
            self.add(f"demo-00005{i}", "claude-code", ["revise", "accept"], state="several", writes="unknown")
        out = report.report(self.conn, declarations=DECLARATIONS)
        for measure in ("m1_revisions", "m2_rank1"):
            [found] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == measure]
            self.assertEqual((found["units"], found["unassigned"]), (10, 5), measure)
            self.assertEqual([(cell["value"], cell["total"], cell["attributed"]) for cell in found["cells"]],
                             [("claude-code", 5, 5)], measure)
        retained = {r["value"]: r for r in out["retained"] if r["factor"] == "harness" and r["method"] == "claims"}
        self.assertEqual((retained[None]["total"], retained[None]["several"]), (10, 10))
        self.assertEqual((retained["claude-code"]["total"], retained["claude-code"]["attributed"]), (10, 10))
        cross = {r["value"]: r for r in out["cross_check"] if r["factor"] == "harness"}
        self.assertEqual((cross[None]["total"], cross[None]["claim_unavailable"]), (10, 10))

    def test_measures_that_failed_validation_stay_suppressed(self):
        # Both values keep every series attributed and over five: only validation holds them back.
        for i in range(6):
            self.add(f"demo-00006{i}", "claude-code", ["revise", "accept"])
            self.add(f"demo-00007{i}", "codex", ["accept"])
        out = report.report(self.conn, declarations=DECLARATIONS)
        found = [c for c in out["comparisons"] if c["factor"] == "harness"]
        self.assertEqual({c["measure"] for c in found}, {"m1_revisions", "m2_rank1"})
        for comparison in found:
            self.assertEqual((comparison["suppressed"], comparison["suppressed_reason"]), (True, "unvalidated:E1"))
            self.assertEqual([(c["n"], c["mean"]) for c in comparison["cells"]], [(6, None), (6, None)])
        # E2 cleared in the 2026-12-11 validation: only the E1 measures stay held back.
        self.assertEqual(report.VALIDATION, "validation-2026-12-11")
        self.assertEqual(out["unvalidated"], {"version": report.VALIDATION,
                                              "measures": {"m1": "E1", "m2": "E1", "m3": "E1"}})
        # The M1–M3 counts still show.
        self.assertEqual(out["measures"]["m1"]["series"], 12)

    def test_small_cells_have_no_rate_and_low_retention_suppresses(self):
        for i in range(6):
            self.add(f"demo-00001{i}", "claude-code", ["revise", "accept"])
        for i in range(6):
            self.add(f"demo-00002{i}", "codex", ["accept"], state="attributed" if i < 2 else "mixed",
                     writes="attributed" if i < 2 else "incomplete", unresolved=0 if i < 2 else 1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m1] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m1_revisions"]
        self.assertEqual((m1["suppressed"], m1["suppressed_reason"]), (True, "low_retention"))
        cells = {c["value"]: c for c in m1["cells"]}
        # M1 failed validation (E1): even under another reason it carries no rate.
        self.assertEqual((cells["claude-code"]["n"], cells["claude-code"]["mean"]), (6, None))
        self.assertEqual((cells["codex"]["attributed"], cells["codex"]["total"], cells["codex"]["mean"]), (2, 6, None))
        retained = {(r["method"], r["value"], r["artifact"]): r for r in out["retained"] if r["factor"] == "harness"}
        self.assertEqual(retained[("writes", "codex", "spec")]["incomplete_unresolved"], 4)
        self.assertEqual(retained[("claims", "codex", "spec")]["mixed"], 4)

    def test_unplaced_filtered_by_since_but_not_project(self):
        self.add("demo-000001", "claude-code", ["accept"], start_ms=1000)
        _insert(self.conn, "outcome_unplaced", locator="loc1", at_ms=500, reason="no_task")
        _insert(self.conn, "outcome_unplaced", locator="loc2", at_ms=1500, reason="no_task")
        out_all = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out_all["coverage"]["unplaced"], {"no_task": 2})
        out_since = report.report(self.conn, since_ms=1000, declarations=DECLARATIONS)
        self.assertEqual(out_since["coverage"]["unplaced"], {"no_task": 1})

    def test_until_bounds_series_and_unplaced_by_their_own_times(self):
        for task, start in (("demo-000001", D), ("demo-000002", D + DAY - 2), ("demo-000003", D + DAY)):
            self.add(task, "claude-code", ["accept"], start_ms=start)
        for locator, at in (("loc1", D + DAY - 1), ("loc2", D + DAY)):
            _insert(self.conn, "outcome_unplaced", locator=locator, at_ms=at, reason="no_task")
        out = report.report(self.conn, since_ms=D, until_ms=D + DAY, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m1"]["series"], 2)
        self.assertEqual(out["coverage"]["unplaced"], {"no_task": 1})

    def test_a_window_reads_only_the_rounds_of_the_series_it_selects(self):
        """Findings and authorship are most of the table's bytes: a series outside the window or the
        project never has its rounds' documents read."""
        self.add("demo-000001", "claude-code", ["revise", "accept"], start_ms=D)
        self.add("demo-000002", "claude-code", ["revise", "accept"], start_ms=D - DAY)
        self.add("else-000001", "claude-code", ["accept"], start_ms=D, project="else")
        self.conn.execute("UPDATE outcome_rounds SET authorship = 'unread', findings = 'unread' "
                          "WHERE task_id != 'demo-000001'")
        out = report.report(self.conn, since_ms=D, project="demo", declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m1"], {"series": 1, "censored": 0, "revisions": [1]})
        self.assertEqual(out["coverage"]["rounds"], {"inferred": 2})

    def test_a_series_is_placed_in_the_window_by_its_first_round(self):
        self.add("demo-000001", "claude-code", ["revise", "accept"], start_ms=D - 1)
        self.add("demo-000002", "claude-code", ["revise", "revise", "accept"], start_ms=D)
        out = report.report(self.conn, since_ms=D, project="demo", declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m1"], {"series": 1, "censored": 0, "revisions": [2]})

    def test_comparisons_list_their_strata_in_one_order_for_every_measure(self):
        self.add("else-000001", "claude-code", ["accept"], project="else")
        self.add("demo-000001", "claude-code", ["revise", "accept"], project="demo")
        self.add("able-000001", "claude-code", ["accept"], project="able")
        out = report.report(self.conn, declarations=DECLARATIONS)
        for measure in ("m1_revisions", "m2_rank1"):
            with self.subTest(measure=measure):
                self.assertEqual([c["stratum"]["project"] for c in out["comparisons"]
                                  if c["factor"] == "harness" and c["measure"] == measure], ["able", "demo", "else"])

    def test_each_series_of_a_task_has_its_own_rounds_and_first_round_rank(self):
        """A task's spec and plan are separate series: each is measured on its own rounds, and its
        rank-1 count is its own first round's, not a later round's or another series'."""
        for i in range(3):
            self.add(f"demo-00000{i}", "claude-code", ["revise", "revise", "accept"])
            self.add(f"demo-00000{i}", "claude-code", ["accept"], artifact="plan")
        self.add("demo-000009", "claude-code", ["accept", "accept"])
        self.conn.execute("UPDATE outcome_rounds SET findings = ? WHERE task_id = 'demo-000001' "
                          "AND artifact = 'spec' AND seq = 0", (json.dumps({"P1": 3, "P2": 4}),))
        self.conn.execute("UPDATE outcome_rounds SET findings = ? WHERE artifact = 'spec' AND seq = 1",
                          (json.dumps({"P1": 7}),))
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m1"], {"series": 7, "censored": 0, "revisions": [2, 0, 2, 0, 2, 0, 0]})
        self.assertEqual(out["coverage"]["rounds"], {"inferred": 14})
        found = {(c["stratum"]["artifact"], c["measure"]): c["cells"] for c in out["comparisons"]
                 if c["factor"] == "harness"}
        self.assertEqual([(cell["value"], cell["n"], cell["sum"]) for cell in found[("spec", "m2_rank1")]],
                         [("claude-code", 4, 5)])
        self.assertEqual([(cell["value"], cell["n"], cell["sum"]) for cell in found[("plan", "m2_rank1")]],
                         [("claude-code", 3, 0)])
        self.assertEqual([(cell["value"], cell["n"], cell["sum"]) for cell in found[("spec", "m1_revisions")]],
                         [("claude-code", 4, 6)])

    def test_disagreements_filtered_by_project_and_since(self):
        self.add("demo-000001", "claude-code", ["accept"], project="demo", start_ms=1000)
        self.add("other-000001", "claude-code", ["accept"], project="other", start_ms=1000)
        self.add("demo-000002", "claude-code", ["accept"], project="demo", start_ms=5000)
        _insert(self.conn, "outcome_disagreements", task_id="demo-000001", note_index=0, field="verdict")
        _insert(self.conn, "outcome_disagreements", task_id="other-000001", note_index=0, field="artifact")
        _insert(self.conn, "outcome_disagreements", task_id="demo-000002", note_index=0, field="findings")
        out_all = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out_all["coverage"]["disagreements"], {"verdict": 1, "artifact": 1, "findings": 1})
        out_project = report.report(self.conn, project="demo", declarations=DECLARATIONS)
        self.assertEqual(out_project["coverage"]["disagreements"], {"verdict": 1, "findings": 1})
        out_since = report.report(self.conn, since_ms=2000, declarations=DECLARATIONS)
        self.assertEqual(out_since["coverage"]["disagreements"], {"findings": 1})

    def test_unknown_factor_with_a_known_value_stays_unassigned(self):
        found = json.loads(credit("unknown"))
        for method in ("claims", "writes"):
            found[method]["factors"]["harness"]["values"] = ["claude-code"]
        credit_json = json.dumps(found)
        _insert(self.conn, "task_records", project="demo", task_id="demo-000001", status="done",
                title="demo-000001", size="m", complexity="mid", process="planned", child_count=0,
                indexed_at_ms=0)
        _insert(self.conn, "outcome_series", task_id="demo-000001", artifact="spec", source="inferred",
                complete=1, reason=None, rounds=1)
        _insert(self.conn, "outcome_rounds", task_id="demo-000001", artifact="spec", seq=0, n=1,
                at_ms=1000, verdict="accept", rubric="p-scale", findings="{}", evidence="inferred",
                recipient="k", locator="demo-000001#0", authorship=credit_json)
        out = report.report(self.conn, declarations=DECLARATIONS)
        rows = [r for r in out["retained"] if r["factor"] == "harness" and r["artifact"] == "spec"]
        self.assertEqual([(r["method"], r["value"]) for r in rows], [("claims", None), ("writes", None)])
        self.assertEqual((rows[0]["total"], rows[0]["unknown"]), (1, 1))
        cross = [r for r in out["cross_check"] if r["factor"] == "harness"]
        self.assertEqual([(r["value"], r["total"], r["claim_unavailable"]) for r in cross], [(None, 1, 1)])

    def test_comparisons_use_claim_attribution_beside_both_retained_tables_and_the_cross_check(self):
        for i in range(6):
            self.add(f"demo-00004{i}", "claude-code", ["revise", "accept"], writes="unknown")
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["evidence"], "inferred")
        [m1] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m1_revisions"]
        self.assertEqual((m1["suppressed"], m1["suppressed_reason"], m1["unassigned"]), (True, "unvalidated:E1", 0))
        self.assertEqual([(c["value"], c["attributed"], c["n"], c["mean"]) for c in m1["cells"]],
                         [("claude-code", 6, 6, None)])
        retained = {(r["method"], r["value"]): (r["total"], r["attributed"], r["unknown"])
                    for r in out["retained"] if r["factor"] == "harness"}
        self.assertEqual(retained, {("claims", "claude-code"): (12, 12, 0), ("writes", None): (12, 0, 12)})
        rounds = 12
        for factor in ("harness", "model", "effort"):
            rows = [r for r in out["cross_check"] if r["factor"] == factor and r["artifact"] == "spec"]
            self.assertEqual(sum(r["total"] for r in rows), rounds, factor)
            for row in rows:
                self.assertEqual(row["agree"] + row["write_unavailable"] + row["contradicted"]
                                 + row["claim_unavailable"], row["total"])
        [harness] = [r for r in out["cross_check"] if r["factor"] == "harness"]
        self.assertEqual((harness["value"], harness["write_unavailable"]), ("claude-code", 12))
        self.assertEqual(out["contradicted"], [])

    def test_the_cross_check_counts_each_round_once_per_factor_and_artifact(self):
        self.add("demo-000060", "claude-code", ["revise", "accept"])                  # agree x2
        self.add("demo-000061", "codex", ["accept"], writes="unknown")                # write_unavailable
        self.add("demo-000062", "claude-code", ["revise", "accept"], state="several")  # claim_unavailable x2
        out = report.report(self.conn, declarations=DECLARATIONS)
        rows = {r["value"]: r for r in out["cross_check"] if r["factor"] == "harness" and r["artifact"] == "spec"}
        self.assertEqual(sum(r["total"] for r in rows.values()), 5)
        self.assertEqual({value: (r["total"], r["agree"], r["write_unavailable"], r["claim_unavailable"])
                          for value, r in rows.items()},
                         {"claude-code": (2, 2, 0, 0), "codex": (1, 0, 1, 0), None: (2, 0, 0, 2)})
        for factor in ("model", "effort"):
            self.assertEqual([(r["value"], r["total"]) for r in out["cross_check"] if r["factor"] == factor],
                             [(None, 5)])

    def test_a_cross_check_without_the_factor_raises(self):
        self.add("demo-000070", "claude-code", ["accept"])
        found = json.loads(self.conn.execute("SELECT authorship FROM outcome_rounds").fetchone()[0])
        del found["claims"]["cross"]["harness"]
        self.conn.execute("UPDATE outcome_rounds SET authorship = ?", (json.dumps(found),))
        with self.assertRaises(KeyError):
            report.report(self.conn, declarations=DECLARATIONS)

    def test_contradicted_rounds_are_listed_for_inspection(self):
        self.add("demo-000050", "claude-code", ["accept"])
        found = json.loads(self.conn.execute("SELECT authorship FROM outcome_rounds").fetchone()[0])
        found["claims"]["factors"]["harness"] = {"state": "several", "values": ["claude-code", "codex"]}
        found["claims"]["cross"]["harness"] = "contradicted"
        self.conn.execute("UPDATE outcome_rounds SET authorship = ?", (json.dumps(found),))
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["contradicted"], [{"task": "demo-000050", "artifact": "spec", "n": 1,
                                                "locator": "demo-000050#0", "factors": ["harness"]}])
        # counted once, unassigned: a contradiction is no claim of the outsider's value
        rows = [(r["value"], r["total"], r["contradicted"]) for r in out["cross_check"] if r["factor"] == "harness"]
        self.assertEqual(rows, [(None, 1, 1)])


    def test_defects_and_changes(self):
        _insert(self.conn, "task_records", project="demo", task_id="demo-00000a", status="done", title="t",
                size="s", complexity="low", process="direct", child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_tasks", task_id="demo-00000a", first_close_ms=1, window_complete=1,
                reopens=0, reopens_excluded=0, dispositions=None, authorship=credit(),
                defects=2, changes=1, extensions=0)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m4"], {"tasks": 1, "with_defects": 1, "defects": 2})
        self.assertEqual(out["measures"]["m5"], {"changes": 1, "extensions": 0})


class DerivationVersions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)

    def test_attribution_versions_match_running_code(self):
        _insert(self.conn, "outcome_unplaced", locator="loc", at_ms=1, reason="no_task")
        for key in ("authorship", "claims"):
            for value in (f"{key}-v3", "missing", None, f"{key}-v99"):
                with self.subTest(key=key, value=value):
                    versions = {"tasks": 2, "authorship": "authorship-v4", "claims": "claims-v4"}
                    if value == "missing":
                        del versions[key]
                    else:
                        versions[key] = value
                    self.conn.execute("DELETE FROM outcome_derivations")
                    _insert(self.conn, "outcome_derivations", derived_at_ms=1,
                            versions=json.dumps(versions), counts="{}")
                    with self.assertRaisesRegex(ValueError, "run obs index"):
                        report.report(self.conn, declarations=DECLARATIONS)

    def test_latest_derivation_controls_acceptance(self):
        add_current_derivation(self.conn, at=1)
        report.report(self.conn, declarations=DECLARATIONS)
        _insert(self.conn, "outcome_derivations", derived_at_ms=2,
                versions=json.dumps({"tasks": 2, "authorship": "authorship-v4", "claims": "claims-v3"}),
                counts="{}")
        with self.assertRaisesRegex(ValueError, "run obs index"):
            report.report(self.conn, declarations=DECLARATIONS)
        add_current_derivation(self.conn, at=3)
        report.report(self.conn, declarations=DECLARATIONS)

    def test_rows_without_provenance_refuse(self):
        rows = {
            "outcome_tasks": dict(task_id="demo-000001", first_close_ms=1, window_complete=1,
                                  reopens=0, reopens_excluded=0, authorship=credit()),
            "outcome_series": dict(task_id="demo-000001", artifact="impl", source="inferred",
                                   complete=1, rounds=1),
            "outcome_rounds": dict(task_id="demo-000001", artifact="impl", seq=0, n=1, at_ms=1,
                                   verdict="accept", rubric="none", findings="{}", evidence="inferred",
                                   locator="loc", authorship=credit()),
            "outcome_unplaced": dict(locator="loc", at_ms=1, reason="no_task"),
            "outcome_disagreements": dict(task_id="demo-000001", note_index=0, field="verdict"),
            "outcome_links": dict(followup="demo-000002", concerned="demo-000001", kind="defect",
                                  evidence="claimed", conflict=0),
        }
        for table, row in rows.items():
            with self.subTest(table=table):
                _insert(self.conn, table, **row)
                try:
                    with self.assertRaisesRegex(ValueError, "run obs index"):
                        report.check_derivation(self.conn)
                finally:
                    self.conn.execute(f"DELETE FROM {table}")

    def test_empty_index_preserves_layout_behavior(self):
        self.assertTrue(report.check_derivation(self.conn))
        self.assertEqual(report.report(self.conn, costs={}, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 0)
        self.conn.execute("ALTER TABLE outcome_tasks DROP COLUMN first_start_ms")
        self.assertFalse(report.check_derivation(self.conn))
        self.assertEqual(report.report(self.conn, costs={}, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 0)

    def test_stale_derivation_without_rows_still_refuses(self):
        _insert(self.conn, "outcome_derivations", derived_at_ms=1, versions='{"tasks": 2}', counts="{}")
        with self.assertRaisesRegex(ValueError, "run obs index"):
            report.report(self.conn, declarations=DECLARATIONS)


class TaskMeasures(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)

    def add_task(self, task, close=1, complete=1, reopens=0, excluded=0, dispositions=None, state="attributed",
                 harness="claude-code", writes=None, project="demo", status="done", defects=0, changes=0,
                 extensions=0, start=None, flow="absent"):
        add_current_derivation(self.conn)
        _insert(self.conn, "task_records", project=project, task_id=task, status=status, title="t",
                size="s", complexity="low", process="direct", child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_tasks", task_id=task, first_close_ms=close, window_complete=complete,
                reopens=reopens, reopens_excluded=excluded,
                dispositions=json.dumps(dispositions) if dispositions is not None else None,
                authorship=credit(state, harness, writes=writes) if flow == "absent"
                else with_flow(credit(state, harness, writes=writes), flow),
                defects=defects, changes=changes, extensions=extensions, first_start_ms=start)

    def add_link(self, followup, concerned, kind, evidence, created):
        add_current_derivation(self.conn)
        _insert(self.conn, "task_records", project="demo", task_id=followup, status="todo", title="f",
                created_ms=created, child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_links", followup=followup, concerned=concerned, kind=kind,
                evidence=evidence, conflict=0)

    def test_units_are_listed_only_on_request(self):
        self.add_task("demo-0001d0", start=D, close=D)
        self.assertNotIn("units", report.report(self.conn, declarations=DECLARATIONS))
        self.assertEqual(len(report.report(self.conn, unit_rows=True, declarations=DECLARATIONS)["units"]), 1)

    def test_a_unit_row_carries_its_window_factors_counts_and_links(self):
        self.add_task("demo-0001e0", start=D, close=D + 10, flow=True, defects=1, changes=1, reopens=2)
        self.add_task("demo-0001e1", start=None, close=D + 20, flow=None)          # no known start
        self.add_task("demo-0001e2", start=D, close=D + 30, complete=0, defects=1)  # window still open
        self.add_link("demo-0001f0", "demo-0001e0", "defect", "claimed", D + 11)
        self.add_link("demo-0001f1", "demo-0001e0", "change", "inferred", D + 12)
        self.add_link("demo-0001f2", "demo-0001e0", "defect", "inferred", D + 10 + 31 * DAY)  # after the window
        self.add_link("demo-0001f3", "demo-0001e2", "defect", "claimed", D + 31)
        out = report.report(self.conn, unit_rows=True, declarations=DECLARATIONS)
        self.assertEqual([row["task"] for row in out["units"]], ["demo-0001e0", "demo-0001e1"])
        first, second = out["units"]
        self.assertEqual(first, {
            "task": "demo-0001e0", "first_start_ms": D, "first_close_ms": D + 10,
            "stratum": {"project": "demo", "size": "s", "complexity": "low", "process": "direct",
                        "artifact": "task"},
            "factors": {"harness": {"state": "attributed", "values": ["claude-code"]},
                        "model": {"state": "unknown", "values": []},
                        "effort": {"state": "unknown", "values": []},
                        "skill:flow": {"state": "attributed", "values": [True]}},
            "defects": 1, "changes": 1, "extensions": 0, "reopens": 2,
            "links": [{"followup": "demo-0001f0", "kind": "defect", "evidence": "recorded"},
                      {"followup": "demo-0001f1", "kind": "change", "evidence": "inferred"}],
            "output_tokens": 0})                  # the cost view's row for a task with no turns
        self.assertEqual((second["first_start_ms"], second["factors"]["skill:flow"], second["links"]),
                         (None, {"state": "unknown", "values": []}, []))

    def test_unit_rows_recount_to_the_comparison_rows(self):
        flows = [True] * 6 + [False] * 6 + [None] * 2
        for i, flow in enumerate(flows):
            self.add_task(f"demo-0002{i:02x}", start=D, close=D + i, flow=flow, defects=int(i % 3 == 0),
                          project="demo" if i % 2 else "other")
        out = report.report(self.conn, unit_rows=True, declarations=DECLARATIONS)
        for factor in ("skill:flow", "harness"):
            self.assertEqual(recount(out["units"], factor, lambda unit: int(unit["defects"] > 0)),
                             shown(out["comparisons"], factor, "m4_defective"), factor)
            self.assertEqual(recount(out["units"], factor, lambda unit: int(unit["reopens"] > 0)),
                             shown(out["comparisons"], factor, "m6_reopened"), factor)

    def test_until_is_inclusive_through_the_end_of_its_utc_day(self):
        # --since 2026-09-10 --until 2026-09-10: since_ms = D, until_ms = D + DAY (exclusive).
        for task, close in (("demo-000101", D - 1), ("demo-000102", D), ("demo-000103", D + DAY - 1),
                            ("demo-000104", D + DAY)):
            self.add_task(task, close=close)
        out = report.report(self.conn, since_ms=D, until_ms=D + DAY, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"]["tasks"], 2)
        self.assertEqual(out["measures"]["m7"]["tasks"], 2)

    def test_a_cohort_needs_a_known_start_inside_the_window(self):
        self.add_task("demo-000111", start=D - 1, close=D + 5)          # started the day before
        self.add_task("demo-000112", start=D, close=D + 5)              # started and closed inside
        self.add_task("demo-000113", start=None, close=D + 5)           # start unknown
        self.add_task("demo-000114", start=D + 1, close=D + DAY)        # closed after the window
        plain = report.report(self.conn, since_ms=D, until_ms=D + DAY, declarations=DECLARATIONS)
        self.assertEqual(plain["measures"]["m6"]["tasks"], 3)
        self.assertNotIn("cohort_unknown_start", plain["coverage"])
        out = report.report(self.conn, since_ms=D, until_ms=D + DAY, cohort=True, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"]["tasks"], 1)
        self.assertEqual(out["measures"]["m7"]["tasks"], 1)
        self.assertEqual(out["coverage"]["cohort_unknown_start"], 1)

    def test_the_cohort_is_applied_before_suppression(self):
        # Over the close window 10 attributed tasks started before it keep the unassigned
        # share under half; over the cohort only the 6 unassigned and 2 attributed remain.
        for i in range(10):
            self.add_task(f"demo-00012{i}", start=D - DAY, close=D + 10)
        for i in range(6):
            self.add_task(f"demo-00013{i}", start=D + 1, close=D + 10, state="unknown")
        for i in range(2):
            self.add_task(f"demo-00014{i}", start=D + 1, close=D + 10)

        def m6(**window):
            out = report.report(self.conn, since_ms=D, until_ms=D + DAY, **window, declarations=DECLARATIONS)
            [row] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
            return row["units"], row["unassigned"], row["suppressed_reason"]

        self.assertEqual(m6(), (18, 6, None))
        self.assertEqual(m6(cohort=True), (8, 6, "unassigned"))

    def test_a_cohort_without_both_bounds_is_refused(self):
        for window in ({}, {"since_ms": D}, {"until_ms": D}):
            with self.assertRaisesRegex(ValueError, "both window bounds"):
                report.report(self.conn, cohort=True, **window, declarations=DECLARATIONS)

    def test_rows_derived_before_first_start_are_refused(self):
        self.add_task("demo-000150", start=D, close=D)
        report.report(self.conn, declarations=DECLARATIONS)                                # current provenance: reads
        _insert(self.conn, "outcome_derivations", derived_at_ms=1, versions=json.dumps({"review": "v"}),
                counts="{}")
        with self.assertRaisesRegex(ValueError, r"predate first_start_ms \(tasks version 1\); run obs index"):
            report.report(self.conn, declarations=DECLARATIONS)
        add_current_derivation(self.conn, at=2)
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 1)

    def test_a_never_derived_index_without_first_start_reads_as_empty(self):
        # A schema-10 index from before this change, opened read-only (no migration) and
        # never derived: no task rows, and no first_start_ms column to select.
        self.conn.execute("ALTER TABLE outcome_tasks DROP COLUMN first_start_ms")
        out = report.report(self.conn, since_ms=D, until_ms=D + DAY, cohort=True, declarations=DECLARATIONS)
        self.assertEqual((out["measures"]["m6"]["tasks"], out["coverage"]["cohort_unknown_start"]), (0, 0))
        _insert(self.conn, "task_records", project="demo", task_id="demo-000160", status="done", title="t",
                child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_tasks", task_id="demo-000160", first_close_ms=D, window_complete=1,
                reopens=0, reopens_excluded=0, authorship=credit())
        with self.assertRaisesRegex(ValueError, r"predate first_start_ms \(tasks version 1\)"):
            report.report(self.conn, declarations=DECLARATIONS)
    def test_task_level_reopens(self):
        self.add_task("demo-000009", reopens=1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"], {"tasks": 1, "reopened": 1, "excluded": 0})
        self.assertTrue(any(c["measure"] == "m6_reopened" for c in out["comparisons"]))

    def test_task_measures_follow_the_report_window(self):
        for task, close in (("demo-00000b", 1_000), ("demo-00000c", 50_000)):
            self.add_task(task, close=close, reopens=1)
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 2)
        self.assertEqual(report.report(self.conn, since_ms=10_000, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 1)
        self.assertEqual(report.report(self.conn, project="other", declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 0)

    def test_m6_and_cost_comparisons_are_not_held_back_by_validation(self):
        for i in range(6):
            self.add_task(f"demo-00016{i}", harness="claude-code", reopens=int(i < 2))
            self.add_task(f"demo-00017{i}", harness="codex")
        out = report.report(self.conn, declarations=DECLARATIONS)
        for measure in ("m6_reopened", "cost_output_tokens"):
            [found] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == measure]
            self.assertEqual((found["suppressed"], found["suppressed_reason"]), (False, None), measure)
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual({c["value"]: (c["mean"], c["sum"]) for c in m6["cells"]},
                         {"claude-code": (0.333, 2), "codex": (0.0, 0)})

    def test_m4_shows_its_rates_with_its_exact_sums(self):
        for i in range(6):
            self.add_task(f"demo-00018{i}", harness="claude-code", defects=int(i < 2) * 3)
            self.add_task(f"demo-00019{i}", harness="codex")
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertNotIn("m4", out["unvalidated"]["measures"])
        [m4] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m4_defective"]
        self.assertEqual((m4["suppressed"], m4["suppressed_reason"]), (False, None))
        self.assertEqual({c["value"]: (c["n"], c["sum"], c["mean"]) for c in m4["cells"]},
                         {"claude-code": (6, 2, 0.333), "codex": (6, 0, 0.0)})
        self.assertIn("m4 defects after close: tasks=12 with_defects=2 defects=6", report.render(out).splitlines())

    def test_m4_is_held_back_unless_its_links_were_derived_under_the_validated_rubric(self):
        self.assertEqual(report.E2_RUBRIC, "followup-rubric-v4")
        for i in range(6):
            self.add_task(f"demo-0001d{i}", harness="claude-code", defects=int(i < 2) * 3, reopens=int(i < 1))
            self.add_task(f"demo-0001e{i}", harness="codex")
        current = json.loads(self.conn.execute("SELECT versions FROM outcome_derivations").fetchone()[0])
        for followup in ("followup-rubric-v3", "followup-rubric-v5", None, "missing"):
            with self.subTest(followup=followup):
                versions = {**current, "followup": followup}
                if followup == "missing":
                    del versions["followup"]
                self.conn.execute("UPDATE outcome_derivations SET versions = ?", (json.dumps(versions),))
                out = report.report(self.conn, declarations=DECLARATIONS)
                self.assertEqual(out["unvalidated"]["measures"],
                                 {"m1": "E1", "m2": "E1", "m3": "E1", "m4": "E2"})
                [m4] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m4_defective"]
                self.assertEqual((m4["suppressed"], m4["suppressed_reason"]), (True, "unvalidated:E2"))
                self.assertEqual({c["value"]: (c["n"], c["sum"], c["mean"]) for c in m4["cells"]},
                                 {"claude-code": (6, 2, None), "codex": (6, 0, None)})
                self.assertIn("m4 defects after close: tasks=12 with_defects=2 defects=6 [unvalidated: E2]",
                              report.render(out).splitlines())
                # the rubric gates M4 alone
                [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
                self.assertEqual((m6["suppressed"], m6["suppressed_reason"]), (False, None))

    def test_an_empty_cohort_still_reports_m4_without_a_gate(self):
        self.add_task("demo-0001a0", start=D - DAY, close=D + 1)
        out = report.report(self.conn, since_ms=D, until_ms=D + DAY, cohort=True, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m4"]["tasks"], 0)
        self.assertEqual([c for c in out["comparisons"] if c["measure"] == "m4_defective"], [])
        self.assertNotIn("m4", out["unvalidated"]["measures"])

    def test_coverage_suppression_still_holds_m4_comparisons_back(self):
        for i in range(6):
            self.add_task(f"demo-0001b{i}", state="unknown", defects=1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m4] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m4_defective"]
        self.assertEqual((m4["suppressed"], m4["suppressed_reason"]), (True, "unassigned"))
        self.assertNotIn("m4", out["unvalidated"]["measures"])

    def test_small_cells_carry_their_sum(self):
        for i in range(2):
            self.add_task(f"demo-0001c{i}", reopens=1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual([(c["n"], c["sum"], c["mean"]) for c in m6["cells"]], [(2, 2, None)])

    def test_done_tasks_without_an_eligible_close_are_counted_by_cause(self):
        self.add_task("demo-000180")                                     # has its outcome row
        for task, project, status in (("demo-000181", "demo", "done"), ("demo-000182", "demo", "done"),
                                      ("demo-000183", "demo", "done"), ("demo-000184", "demo", "done"),
                                      ("demo-000185", "demo", "todo"), ("other-000186", "other", "done")):
            _insert(self.conn, "task_records", project=project, task_id=task, status=status, title="t",
                    completed_ms=5, child_count=0, indexed_at_ms=0)
        # 181: no lifecycle marker at all (predates markers).
        self.conn.execute("UPDATE task_records SET missing_since_ms = 9 WHERE task_id = 'demo-000182'")
        _insert(self.conn, "task_events", task_id="demo-000183", note_index=0, at_ms=5, kind="close",
                state="recurring", detail="completed; next due 2026-10-01", evidence_class="claimed")
        # 184: a done close the derivation has not seen: the index needs `obs index`.
        _insert(self.conn, "task_events", task_id="demo-000184", note_index=0, at_ms=5, kind="close",
                state="done", detail="done", evidence_class="claimed")
        out = report.report(self.conn, project="demo", declarations=DECLARATIONS)
        self.assertEqual(out["coverage"]["done_without_close"],
                         {"no_done_marker": 1, "stale_record": 1, "recurring": 1, "not_derived": 1})
        # Never measured from the record's completed field.
        self.assertEqual(out["measures"]["m6"]["tasks"], 1)
        self.assertIn("coverage done without an eligible close: no_done_marker=1 stale_record=1 recurring=1 "
                      "not_derived=1", report.render(out).splitlines())

    def test_task_units_follow_their_own_window(self):
        # A task whose 30-day follow-up is complete closed before a short report window
        # began: task_since_ms selects task units apart from the rounds' since_ms.
        for task, close in (("demo-00000f", 1_000), ("demo-000010", 50_000)):
            self.add_task(task, close=close, reopens=1, dispositions={"fixed": 1})
        out = report.report(self.conn, since_ms=10_000, task_since_ms=0, declarations=DECLARATIONS)
        self.assertEqual((out["measures"]["m6"]["tasks"], out["measures"]["m7"]["tasks"]), (2, 2))
        self.assertEqual(report.report(self.conn, since_ms=10_000, task_since_ms=20_000, declarations=DECLARATIONS)
                         ["measures"]["m6"]["tasks"], 1)
        # Without it, task units follow since_ms, as the CLI reads them.
        self.assertEqual(report.report(self.conn, since_ms=10_000, declarations=DECLARATIONS)["measures"]["m6"]["tasks"], 1)

    def test_costs_read_the_views_at_the_given_now(self):
        self.add_task("demo-000011")
        real = report.apply.apply_views
        with patch.object(report.apply, "apply_views", wraps=real) as views:
            report.report(self.conn, now_ms=123_456, declarations=DECLARATIONS)
        self.assertTrue(views.call_args_list)
        self.assertEqual({call.kwargs["now_ms"] for call in views.call_args_list}, {123_456})

    def test_a_supplied_cost_map_reaches_the_report_and_replaces_the_views_read(self):
        self.add_task("demo-000011")
        with patch.object(report.apply, "apply_views", side_effect=AssertionError("views read")):
            [unit] = report.report(self.conn, costs={"demo-000011": 7}, unit_rows=True, declarations=DECLARATIONS)["units"]
        self.assertEqual(unit["output_tokens"], 7)

    def test_an_explicit_empty_cost_map_is_used_as_given(self):
        self.add_task("demo-000011")
        with patch.object(report, "_costs", side_effect=AssertionError("recomputed")):
            [unit] = report.report(self.conn, costs={}, unit_rows=True, declarations=DECLARATIONS)["units"]
        self.assertIsNone(unit["output_tokens"])

    def test_m6_counts_only_tasks_whose_window_is_complete(self):
        self.add_task("demo-00000d", reopens=1, excluded=1)
        self.add_task("demo-00000e", complete=0, reopens=1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"], {"tasks": 1, "reopened": 1, "excluded": 1})
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual(m6["units"], 1)

    def test_a_recent_cohort_is_pending_where_a_mature_one_is_measured(self):
        follow = 30 * DAY
        now = D + 40 * DAY
        for i in range(3):
            self.add_task(f"demo-0001f{i}", close=D + i, defects=1, reopens=1)                       # mature
            self.add_task(f"demo-00020{i}", close=now - (i + 1) * DAY, complete=0, defects=1, reopens=1)
        mature = report.report(self.conn, since_ms=D, until_ms=D + DAY, now_ms=now, declarations=DECLARATIONS)
        recent = report.report(self.conn, since_ms=now - 14 * DAY, now_ms=now, declarations=DECLARATIONS)
        self.assertEqual([mature["measures"][m]["tasks"] for m in ("m4", "m6", "m7")], [3, 3, 3])
        self.assertEqual([recent["measures"][m]["tasks"] for m in ("m4", "m6", "m7")], [0, 0, 3])
        self.assertEqual(mature["follow_up"], {"rule": report.FOLLOW_UP_RULE, "days": 30, "eligible": 3,
                                               "awaiting_index": 0, "pending": []})
        self.assertEqual({k: v for k, v in recent["follow_up"].items() if k != "pending"},
                         {"rule": report.FOLLOW_UP_RULE, "days": 30, "eligible": 0, "awaiting_index": 0})
        # the first to mature first
        self.assertEqual(recent["follow_up"]["pending"],
                         [{"task": f"demo-00020{i}", "first_close_ms": now - (i + 1) * DAY,
                           "matures_ms": now - (i + 1) * DAY + follow} for i in (2, 1, 0)])
        rule = "follow-up rule: m4-m6 leave out a task until 30 days after its first eligible close"
        # D is 2026-09-10, so now is 2026-10-20 and the last three closes mature from 2026-11-16
        for out, complete, pending in (
                (mature, "follow-up complete=3", "pending follow-up: tasks=0"),
                (recent, "follow-up complete=0", "pending follow-up: tasks=3 (left out of m4-m6; listed in "
                                                   "JSON) maturing (UTC) 2026-11-16=1 2026-11-17=1 2026-11-18=1")):
            lines = report.render(out).splitlines()
            self.assertIn(f"{rule}; {complete}", lines)
            self.assertIn(pending, lines)
            # the defect limits show whether or not a task is eligible
            [limit] = [line for line in lines if line.startswith("limitation m4: ")]
            self.assertIn("no exposure", limit)
            self.assertIn("precision and recall of recorded concerns are unmeasured", limit)

    def test_a_closure_matured_since_the_last_derivation_waits_for_the_index(self):
        now = D + 30 * DAY
        self.add_task("demo-000210", close=D, complete=0)          # matures exactly now
        self.add_task("demo-000211", close=D + 1, complete=0)      # a millisecond short
        out = report.report(self.conn, now_ms=now, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"]["tasks"], 0)
        self.assertEqual([row["matures_ms"] - now for row in out["follow_up"]["pending"]], [0, 1])
        self.assertEqual(out["follow_up"]["awaiting_index"], 1)
        self.assertIn("pending follow-up: tasks=2 (left out of m4-m6; listed in JSON) maturing (UTC) "
                      "2026-10-10=2; already matured=1, run obs index", report.render(out).splitlines())

    def test_pending_closures_follow_the_task_selection(self):
        self.add_task("demo-000220", start=D, close=D + 5, complete=0)
        self.add_task("demo-000221", start=D - 1, close=D + 5, complete=0)        # started before
        self.add_task("demo-000222", start=D, close=D + DAY, complete=0)          # closed after
        self.add_task("other-000223", start=D, close=D + 5, complete=0, project="other")

        def pending(**bounds):
            out = report.report(self.conn, declarations=DECLARATIONS, **bounds)
            self.assertEqual(out["follow_up"]["eligible"] + len(out["follow_up"]["pending"]),
                             out["measures"]["m7"]["tasks"])
            return {row["task"] for row in out["follow_up"]["pending"]}

        window = {"since_ms": D, "until_ms": D + DAY}
        self.assertEqual(pending(**window), {"demo-000220", "demo-000221", "other-000223"})
        self.assertEqual(pending(**window, project="demo"), {"demo-000220", "demo-000221"})
        self.assertEqual(pending(**window, project="demo", cohort=True), {"demo-000220"})

    def test_m7_sums_dispositions_over_flow_tasks_closed_in_the_window(self):
        # Dispositions are known at close: no post-close window applies to them.
        counts = {"important_addressed": 2, "important_deferred": 0, "minor_addressed": 1, "minor_deferred": 3}
        self.add_task("demo-00000f", dispositions=counts)
        self.add_task("demo-000010", complete=0, dispositions=counts)
        self.add_task("demo-000011")
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["measures"]["m7"],
                         {"tasks": 3, "flow_tasks": 2, "with_dispositions": 2, "no_verdict": 0, "unparsed": 0,
                          "review_deferred": 0, "review_covered": 0, "important_addressed": 4,
                          "important_deferred": 0, "minor_addressed": 2, "minor_deferred": 6})

    def test_m7_counts_a_verified_gate_whose_review_does_not_parse(self):
        self.add_task("demo-000012", dispositions="unparsed")
        self.add_task("demo-000013")
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["measures"]["m7"],
                         {"tasks": 2, "flow_tasks": 1, "with_dispositions": 0, "no_verdict": 0, "unparsed": 1,
                          "review_deferred": 0, "review_covered": 0})

    def test_m7_counts_a_verified_gate_without_a_review_field_as_no_verdict(self):
        counts = {"important_addressed": 1, "important_deferred": 0, "minor_addressed": 0, "minor_deferred": 0}
        self.add_task("demo-000014", dispositions="no_verdict")
        self.add_task("demo-000015", dispositions="no_verdict")
        self.add_task("demo-000016", dispositions="unparsed")
        self.add_task("demo-000017", dispositions=counts)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m7"], {"tasks": 4, "flow_tasks": 4, "with_dispositions": 1,
                                                 "no_verdict": 2, "unparsed": 1, "review_deferred": 0, "review_covered": 0, **counts})
        [line] = [line for line in report.render(out).splitlines() if line.startswith("m7 ")]
        self.assertTrue(line.startswith("m7 dispositions at close: dispositions for 1 of 4 flow tasks "
                                        "(no_verdict=2 unparsed=1 review_deferred=0 review_covered=0)"), line)

    def test_m7_counts_a_deferred_child_review_in_its_own_state(self):
        # A planned step child closed on its checks: its parent's whole-branch review covers it,
        # so it has no dispositions of its own and is no review without findings.
        counts = {"important_addressed": 1, "important_deferred": 0, "minor_addressed": 0, "minor_deferred": 0}
        self.add_task("demo-000018", dispositions="review_deferred")
        self.add_task("demo-000019", dispositions=counts)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m7"], {"tasks": 2, "flow_tasks": 2, "with_dispositions": 1,
                                                 "no_verdict": 0, "unparsed": 0, "review_deferred": 1, "review_covered": 0, **counts})
        [line] = [line for line in report.render(out).splitlines() if line.startswith("m7 ")]
        self.assertIn("(no_verdict=0 unparsed=0 review_deferred=1 review_covered=0)", line)
        self.assertNotIn("review_deferred=1 ", line.split(")", 1)[1])

    def test_m7_counts_a_combined_review_once_across_its_tasks(self):
        # One combined review: the primary holds its dispositions; the consumer is a flow task
        # whose gate only points to them.
        counts = {"important_addressed": 1, "important_deferred": 0, "minor_addressed": 0, "minor_deferred": 0}
        self.add_task("demo-00001a", dispositions=counts)
        self.add_task("demo-00001b", dispositions="review_covered")
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m7"], {"tasks": 2, "flow_tasks": 2, "with_dispositions": 1,
                                                 "no_verdict": 0, "unparsed": 0, "review_deferred": 0,
                                                 "review_covered": 1, **counts})
        [line] = [line for line in report.render(out).splitlines() if line.startswith("m7 ")]
        self.assertIn("dispositions for 1 of 2 flow tasks "
                      "(no_verdict=0 unparsed=0 review_deferred=0 review_covered=1)", line)
        self.assertNotIn("review_covered", line.split(")", 1)[1])

    def test_task_tables_beside_m6_describe_the_windowed_units(self):
        for i in range(5):
            self.add_task(f"demo-00006{i}")
            self.add_task(f"demo-00007{i}", complete=0)        # closed last week
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual(m6["units"], 5)
        for method in ("claims", "writes"):
            self.assertEqual(sum(r["total"] for r in out["retained"] if r["factor"] == "harness"
                                 and r["artifact"] == "task" and r["method"] == method), 5, method)
        self.assertEqual(sum(r["total"] for r in out["cross_check"]
                             if r["factor"] == "harness" and r["artifact"] == "task"), 5)
        self.assertEqual(out["measures"]["m7"]["tasks"], 10)

    def test_a_reopened_task_still_in_progress_has_its_cost(self):
        # Closed on day 1, reopened and still doing: the rework task keeps its whole-task cost.
        self.add_task("demo-000080", reopens=1, status="doing")
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m6"], {"tasks": 1, "reopened": 1, "excluded": 0})
        [cost] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "cost_output_tokens"]
        self.assertEqual([(c["value"], c["n"]) for c in cost["cells"]], [("claude-code", 1)])
        # the views are left as the cost report and the dashboard expect them
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM cost WHERE task_id = 'demo-000080'").fetchone()[0], 0)

    def test_contradicted_task_authorships_are_listed(self):
        self.add_task("demo-000090")
        found = json.loads(self.conn.execute("SELECT authorship FROM outcome_tasks").fetchone()[0])
        found["claims"]["factors"]["harness"] = {"state": "several", "values": ["claude-code", "codex"]}
        found["claims"]["cross"]["harness"] = "contradicted"
        self.conn.execute("UPDATE outcome_tasks SET authorship = ?", (json.dumps(found),))
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["contradicted"],
                         [{"task": "demo-000090", "artifact": "task", "n": None, "locator": "demo-000090",
                           "factors": ["harness"]}])

    def test_task_comparisons_use_claim_attribution_and_several_is_unassigned(self):
        for i in range(5):
            self.add_task(f"demo-00002{i}", reopens=int(i < 2), writes="unknown")
        self.add_task("demo-000030", state="several", writes="unknown")
        out = report.report(self.conn, declarations=DECLARATIONS)
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual((m6["stratum"]["artifact"], m6["units"], m6["unassigned"]), ("task", 6, 1))
        self.assertEqual([(c["value"], c["attributed"], c["n"], c["mean"]) for c in m6["cells"]],
                         [("claude-code", 5, 5, 0.4)])
        retained = {(r["method"], r["value"]): (r["total"], r["attributed"], r["several"], r["unknown"])
                    for r in out["retained"] if r["factor"] == "harness" and r["artifact"] == "task"}
        self.assertEqual(retained, {("claims", "claude-code"): (5, 5, 0, 0), ("claims", None): (1, 0, 1, 0),
                                    ("writes", None): (6, 0, 0, 6)})
        cross = {r["value"]: (r["total"], r["write_unavailable"], r["claim_unavailable"])
                 for r in out["cross_check"] if r["factor"] == "harness" and r["artifact"] == "task"}
        self.assertEqual(cross, {"claude-code": (5, 5, 0), None: (1, 0, 1)})

    def test_cost_sits_beside_quality_from_the_whole_task_cost_rows(self):
        self.add_task("demo-000040")
        out = report.report(self.conn, declarations=DECLARATIONS)
        [cost] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "cost_output_tokens"]
        self.assertEqual([(c["value"], c["n"]) for c in cost["cells"]], [("claude-code", 1)])

    def test_m4_and_m5_count_only_tasks_whose_window_is_complete(self):
        for i in range(5):
            self.add_task(f"demo-00010{i}", defects=int(i < 2), changes=1)
        self.add_task("demo-000110", complete=0, defects=3, extensions=2)     # closed last week
        self.add_task("demo-000111", state="several", defects=1)
        out = report.report(self.conn, declarations=DECLARATIONS)
        self.assertEqual(out["measures"]["m4"], {"tasks": 6, "with_defects": 3, "defects": 3})
        self.assertEqual(out["measures"]["m5"], {"changes": 5, "extensions": 0})
        [m4] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m4_defective"]
        # the same units as M6, with several unassigned, and the task tables beside both
        self.assertEqual((m4["stratum"]["artifact"], m4["units"], m4["unassigned"]), ("task", 6, 1))
        self.assertEqual([(c["value"], c["attributed"], c["n"], c["sum"], c["mean"]) for c in m4["cells"]],
                         [("claude-code", 5, 5, 2, 0.4)])
        [m6] = [c for c in out["comparisons"] if c["factor"] == "harness" and c["measure"] == "m6_reopened"]
        self.assertEqual(m6["units"], m4["units"])
        self.assertEqual(sum(r["total"] for r in out["retained"] if r["factor"] == "harness"
                             and r["artifact"] == "task" and r["method"] == "claims"), 6)
        self.assertIn("m4", out["limitations"])

    def test_link_coverage_follows_the_task_units_and_the_window(self):
        self.add_task("demo-000120", close=1_000)
        self.add_task("demo-000121", close=1_000, complete=0)
        self.add_task("demo-000122", close=1_000, project="other")
        month = 30 * 86_400_000
        for task, created in (("demo-000130", 2_000), ("demo-000131", 3_000), ("demo-000132", 1_000 + month + 1),
                              ("demo-000133", 4_000), ("demo-000134", 5_000)):
            _insert(self.conn, "task_records", project="demo", task_id=task, status="todo", title="f",
                    created_ms=created, child_count=0, indexed_at_ms=0)
        for followup, concerned, evidence, conflict in (
                ("demo-000130", "demo-000120", "claimed", 1), ("demo-000131", "demo-000120", "inferred", 0),
                ("demo-000132", "demo-000120", "inferred", 0),      # past the window
                ("demo-000133", "demo-000121", "inferred", 0),      # window incomplete
                ("demo-000134", "demo-000122", "inferred", 0)):     # another project
            _insert(self.conn, "outcome_links", followup=followup, concerned=concerned, kind="defect",
                    evidence=evidence, conflict=conflict)
        coverage = report.report(self.conn, project="demo", declarations=DECLARATIONS)["coverage"]
        self.assertEqual((coverage["links"], coverage["link_conflicts"]),
                         ({"defect": {"claimed": 1, "inferred": 1}}, {"defect": 1}))

    def test_the_link_evidence_mix_is_kept_per_kind(self):
        self.add_task("demo-000140", close=1_000)
        for i in range(6):
            _insert(self.conn, "task_records", project="demo", task_id=f"demo-00015{i}", status="todo",
                    title="f", created_ms=2_000 + i, child_count=0, indexed_at_ms=0)
            _insert(self.conn, "outcome_links", followup=f"demo-00015{i}", concerned="demo-000140",
                    kind="defect" if i == 0 else "change", evidence="claimed" if i == 0 else "inferred",
                    conflict=0)
        coverage = report.report(self.conn, declarations=DECLARATIONS)["coverage"]
        self.assertEqual((coverage["links"], coverage["link_conflicts"]),
                         ({"defect": {"claimed": 1}, "change": {"inferred": 5}}, {}))
