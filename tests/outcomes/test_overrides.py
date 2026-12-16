"""Unit tests for `obs.outcomes.overrides` (flow override and ungated close counts)."""

import datetime
import json
from pathlib import Path
import tempfile
import unittest

from obs.index import db
from obs.outcomes import overrides
from obs.work import join
from support.dashboard_fixtures import _insert


def ms(iso: str) -> int:
    return int(datetime.datetime.fromisoformat(iso).timestamp() * 1000)


class OverridesReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)

    def add_task(self, task_id, *, project=None, status="done", parent=None, lane=0,
                 missing_since_ms=None, evidence_version=join.EVIDENCE_VERSION):
        prefix = project or task_id.rpartition("-")[0]
        _insert(self.conn, "task_records", project=prefix, task_id=task_id, status=status,
                title=task_id, parent=parent, lane=lane, child_count=0, indexed_at_ms=0,
                missing_since_ms=missing_since_ms, evidence_version=evidence_version)

    def add_events(self, task_id, events):
        for idx, (at_iso, kind, state, detail) in enumerate(events):
            _insert(self.conn, "task_events", task_id=task_id, note_index=idx,
                    at_ms=ms(at_iso), kind=kind, state=state, detail=detail,
                    evidence_class="observed" if kind == "close" else "claimed")

    def ov(self, reason, trial="flow-default"):
        return json.dumps({"reason": reason, "trial": trial}, sort_keys=True)

    def doc_close(self, ref="docs/specs/demo.md"):
        return json.dumps({"reference": ref, "revision": "a" * 40}, sort_keys=True)

    def impl_review(self, verdict="accept", artifact="impl"):
        return json.dumps({"artifact": artifact, "findings": {}, "reviewer": "codex",
                           "round": 1, "verdict": verdict}, sort_keys=True)

    def test_blocked_and_start_overrides_are_counted_apart_with_reasons(self):
        # Blocked after implementing; blocked after scoped only (lore-fe0576 shape);
        # blocked after an earlier verified gate (nexc-09b6ef shape); kept out from start (no gates).
        self.add_task("lore-a8ee72")
        self.add_events("lore-a8ee72", [
            ("2026-12-07T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-07T10:05:00Z", "gate", "implementing", ".worktrees/lore-a8ee72"),
            ("2026-12-07T21:10:00Z", "arm_override", "flow-default", self.ov("note-only impl round")),
            ("2026-12-07T21:18:35Z", "close", "done", None),
        ])
        self.add_task("lore-fe0576")
        self.add_events("lore-fe0576", [
            ("2026-12-09T17:50:21Z", "gate", "scoped", "— adopted"),
            ("2026-12-09T17:58:57Z", "arm_override", "flow-default", self.ov("scoped-only override")),
            ("2026-12-09T18:00:05Z", "close", "done", None),
        ])
        self.add_task("nexc-09b6ef")
        self.add_events("nexc-09b6ef", [
            ("2026-12-07T14:17:53Z", "gate", "scoped", "— adopted"),
            ("2026-12-07T14:18:00Z", "gate", "implementing", ".worktrees/nex-504"),
            ("2026-12-07T15:15:18Z", "gate", "verified", "tree:" + "a" * 40),
            ("2026-12-07T20:33:46Z", "arm_override", "flow-default", self.ov("close outside flow after merge")),
            ("2026-12-07T20:34:37Z", "close", "done", None),
        ])
        self.add_task("packs-56774a")
        self.add_events("packs-56774a", [
            ("2026-12-05T19:18:36Z", "arm_override", "flow-default", self.ov("research build outside flow")),
            ("2026-12-06T00:27:10Z", "close", "done", None),
        ])
        self.add_task("demo-000001")
        self.add_events("demo-000001", [
            ("2026-12-08T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-08T10:05:00Z", "gate", "implementing", ".worktrees/demo-000001"),
            ("2026-12-08T11:00:00Z", "gate", "verified", "tree:" + "b" * 40),
            ("2026-12-08T11:01:00Z", "close", "done", None),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-06T00:00:00Z"),
                                 until_ms=ms("2026-12-13T00:00:00Z"))
        self.assertEqual(found["evidence"], "inferred")
        self.assertEqual(found["window"], {
            "since": "2026-12-06", "until": "2026-12-12", "project": None, "week_rule": "utc_monday",
        })
        self.assertEqual(found["totals"], {
            "blocked_overrides": 3, "blocked_override_projects": 2,
            "ungated": 0, "ungated_projects": 0,
            "start_overrides": 1, "start_override_projects": 1,
        })
        self.assertEqual(found["coverage"]["closed_tasks"], 5)
        self.assertEqual(found["coverage"]["flow_run_closes"], 4)
        self.assertEqual(found["coverage"]["stale_records"], 0)
        self.assertEqual([(w["week_start"], w["week_end"], w["partial"]) for w in found["weeks"]], [
            ("2026-11-30", "2026-12-06", True),
            ("2026-12-07", "2026-12-13", True),
        ])
        w0, w1 = found["weeks"]
        self.assertEqual([p["project"] for p in w0["projects"]], ["packs"])
        self.assertEqual(w0["projects"][0]["start_overrides"][0]["task_id"], "packs-56774a")
        self.assertEqual(w0["projects"][0]["start_overrides"][0]["reason"], "research build outside flow")
        self.assertIsNone(w0["projects"][0]["start_overrides"][0]["last_gate"])
        self.assertEqual([p["project"] for p in w1["projects"]], ["lore", "nexc"])
        lore_rows = w1["projects"][0]["blocked_overrides"]
        self.assertEqual([(r["task_id"], r["last_gate"], r["reason"]) for r in lore_rows], [
            ("lore-a8ee72", "implementing", "note-only impl round"),
            ("lore-fe0576", "scoped", "scoped-only override"),
        ])
        nexc_rows = w1["projects"][1]["blocked_overrides"]
        self.assertEqual([(r["task_id"], r["last_gate"], r["reason"]) for r in nexc_rows], [
            ("nexc-09b6ef", "verified", "close outside flow after merge"),
        ])

    def test_ungated_closes_and_parent_combined_review_exclusion(self):
        # Covered by direct non-lane parent's accepted impl review (even when parent review lands later)
        self.add_task("ops-87e71d", status="done")
        self.add_events("ops-87e71d", [
            ("2026-12-13T22:02:21Z", "gate", "scoped", "— adopted"),
            ("2026-12-14T01:04:40Z", "review", "accept", self.impl_review("accept", "impl")),
            ("2026-12-14T01:06:41Z", "close", "done", None),
        ])
        self.add_task("ops-fd87bb", parent="ops-87e71d")
        self.add_events("ops-fd87bb", [
            ("2026-12-07T12:57:52Z", "gate", "scoped", "— adopted"),
            ("2026-12-07T12:59:38Z", "gate", "implementing", ".worktrees/ops-fd87bb"),
            ("2026-12-07T13:21:17Z", "close", "done", None),
        ])
        # Covered by parent's verified gate
        self.add_task("plan-000001")
        self.add_events("plan-000001", [
            ("2026-12-08T12:00:00Z", "gate", "verified", "tree:" + "c" * 40),
            ("2026-12-08T12:01:00Z", "close", "done", None),
        ])
        self.add_task("plan-000002", parent="plan-000001")
        self.add_events("plan-000002", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/plan-000001"),
            ("2026-12-08T11:00:00Z", "close", "done", None),
        ])
        # Lane parent with accepted impl review MUST NOT suppress ungated
        self.add_task("lane-000001", lane=1, status="todo")
        self.add_events("lane-000001", [
            ("2026-12-09T12:00:00Z", "review", "accept", self.impl_review("accept", "impl")),
        ])
        self.add_task("lane-000002", parent="lane-000001")
        self.add_events("lane-000002", [
            ("2026-12-09T10:00:00Z", "gate", "implementing", ".worktrees/lane-000002"),
            ("2026-12-09T11:00:00Z", "close", "done", None),
        ])
        # Parent with only revise or spec accept MUST NOT suppress ungated
        self.add_task("spec-000001", status="todo")
        self.add_events("spec-000001", [
            ("2026-12-09T12:00:00Z", "review", "accept", self.impl_review("accept", "spec")),
            ("2026-12-09T12:05:00Z", "review", "revise", self.impl_review("revise", "impl")),
        ])
        self.add_task("spec-000002", parent="spec-000001")
        self.add_events("spec-000002", [
            ("2026-12-09T10:00:00Z", "gate", "implementing", ".worktrees/spec-000002"),
            ("2026-12-09T11:00:00Z", "close", "done", None),
        ])
        # Parent whose review predates the child's first gate MUST NOT suppress ungated
        self.add_task("oldp-000001")
        self.add_events("oldp-000001", [
            ("2026-12-01T10:00:00Z", "gate", "verified", "tree:" + "d" * 40),
            ("2026-12-01T10:01:00Z", "close", "done", None),
        ])
        self.add_task("oldp-000002", parent="oldp-000001")
        self.add_events("oldp-000002", [
            ("2026-12-09T10:00:00Z", "gate", "implementing", ".worktrees/oldp-000002"),
            ("2026-12-09T11:00:00Z", "close", "done", None),
        ])
        # Standalone ungated close (tui-b03ada / relay-2a834e shape)
        self.add_task("tui-b03ada")
        self.add_events("tui-b03ada", [
            ("2026-12-09T02:28:17Z", "gate", "scoped", "— adopted"),
            ("2026-12-09T02:28:20Z", "gate", "implementing", ".worktrees/tui-b03ada"),
            ("2026-12-09T02:40:37Z", "close", "done", None),
        ])
        # Parent combined review MUST NOT suppress an explicit override
        self.add_task("nexc-2ac788", parent="plan-000001")
        self.add_events("nexc-2ac788", [
            ("2026-12-08T01:00:00Z", "gate", "implementing", ".worktrees/nexc-2ac788"),
            ("2026-12-08T02:00:00Z", "arm_override", "flow-default", self.ov("child override")),
            ("2026-12-08T02:22:50Z", "close", "done", None),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-06T00:00:00Z"),
                                 until_ms=ms("2026-12-13T00:00:00Z"))
        self.assertEqual(found["coverage"]["covered_by_parent"], 2)
        self.assertEqual(found["totals"]["blocked_overrides"], 1)
        self.assertEqual(found["totals"]["ungated"], 4)
        self.assertEqual(found["totals"]["ungated_projects"], 4)
        ungated_ids = sorted(
            r["task_id"] for w in found["weeks"] for p in w["projects"] for r in p["ungated"]
        )
        self.assertEqual(ungated_ids, ["lane-000002", "oldp-000002", "spec-000002", "tui-b03ada"])

    def test_document_closeout_and_scoped_only_without_override(self):
        # Legitimate document close (designed + closeout: document) is not ungated
        self.add_task("tasks-be2aaa")
        self.add_events("tasks-be2aaa", [
            ("2026-12-10T10:25:09Z", "gate", "scoped", "— adopted"),
            ("2026-12-10T11:20:39Z", "gate", "designed", "docs/specs/demo.md"),
            ("2026-12-10T11:21:00Z", "closeout", "document", self.doc_close()),
            ("2026-12-10T11:21:54Z", "close", "done", None),
        ])
        # Designed without closeout: document IS ungated
        self.add_task("tasks-000002")
        self.add_events("tasks-000002", [
            ("2026-12-10T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-10T10:30:00Z", "gate", "designed", "docs/specs/other.md"),
            ("2026-12-10T11:00:00Z", "close", "done", None),
        ])
        # Closeout after designed followed by implementing without verified IS ungated
        self.add_task("tasks-000003")
        self.add_events("tasks-000003", [
            ("2026-12-10T10:00:00Z", "gate", "designed", "docs/specs/x.md"),
            ("2026-12-10T10:10:00Z", "closeout", "document", self.doc_close()),
            ("2026-12-10T10:20:00Z", "gate", "implementing", ".worktrees/tasks-000003"),
            ("2026-12-10T10:30:00Z", "close", "done", None),
        ])
        # Scoped-only close with no override (e.g. non-code / direct goal) is not ungated
        self.add_task("ops-87e71d")
        self.add_events("ops-87e71d", [
            ("2026-12-10T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-10T11:00:00Z", "close", "done", None),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                 until_ms=ms("2026-12-14T00:00:00Z"))
        self.assertEqual(found["coverage"]["document_closes"], 1)
        ungated = [(r["task_id"], r["last_gate"])
                   for w in found["weeks"] for p in w["projects"] for r in p["ungated"]]
        self.assertEqual(ungated, [("tasks-000003", "implementing"), ("tasks-000002", "designed")])

    def test_multi_close_dedup_reopen_isolation_and_non_done_exclusions(self):
        # Two override closes in the same week collapse to one task with both reasons (nexc-44f2ae)
        self.add_task("nexc-44f2ae")
        self.add_events("nexc-44f2ae", [
            ("2026-12-08T18:19:43Z", "gate", "scoped", "— direct"),
            ("2026-12-08T18:20:22Z", "gate", "implementing", ".worktrees/nexc-44f2ae"),
            ("2026-12-08T18:45:21Z", "arm_override", "flow-default", self.ov("reason one")),
            ("2026-12-08T18:47:46Z", "close", "done", None),
            ("2026-12-08T19:27:36Z", "arm_override", "flow-default", self.ov("reason two")),
            ("2026-12-08T19:27:50Z", "close", "done", None),
        ])
        # Premature ungated close fixed 1 min later with verified gate in same week (flows-df94ce)
        self.add_task("flows-df94ce")
        self.add_events("flows-df94ce", [
            ("2026-12-12T12:55:30Z", "gate", "scoped", "— step"),
            ("2026-12-12T14:55:15Z", "gate", "implementing", ".worktrees/flows-0af7bf"),
            ("2026-12-12T15:10:13Z", "close", "done", None),
            ("2026-12-12T15:11:04Z", "gate", "verified", "tree:" + "e" * 40),
            ("2026-12-12T15:11:24Z", "close", "done", None),
        ])
        # Override in week 1, reopened and cleanly verified in week 2: week 1 keeps override, week 2 clean
        self.add_task("demo-000010")
        self.add_events("demo-000010", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/demo-000010"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-default", self.ov("week 1 block")),
            ("2026-12-08T10:15:00Z", "close", "done", None),
            ("2026-12-15T10:00:00Z", "gate", "implementing", "— reopened: follow up"),
            ("2026-12-15T10:10:00Z", "gate", "verified", "tree:" + "f" * 40),
            ("2026-12-15T10:15:00Z", "close", "done", None),
        ])
        # Clean close in week 1, reopened and blocked override in week 2: week 2 catches it
        self.add_task("demo-000011")
        self.add_events("demo-000011", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/demo-000011"),
            ("2026-12-08T10:10:00Z", "gate", "verified", "tree:" + "1" * 40),
            ("2026-12-08T10:15:00Z", "close", "done", None),
            ("2026-12-15T10:00:00Z", "gate", "implementing", "— reopened: fix"),
            ("2026-12-15T10:10:00Z", "arm_override", "flow-default", self.ov("week 2 block")),
            ("2026-12-15T10:15:00Z", "close", "done", None),
        ])
        # Open task with override, dropped task, recurring close, ambiguous close: never counted
        self.add_task("grain-a6c40f", status="doing")
        self.add_events("grain-a6c40f", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/grain-a6c40f"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-default", self.ov("still open")),
        ])
        self.add_task("demo-000012", status="dropped")
        self.add_events("demo-000012", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/demo-000012"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-default", self.ov("dropped")),
            ("2026-12-08T10:15:00Z", "close", "dropped", None),
        ])
        self.add_task("demo-000013")
        self.add_events("demo-000013", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/demo-000013"),
            ("2026-12-08T10:15:00Z", "close", "recurring", None),
            ("2026-12-08T10:15:00Z", "close", None, "ambiguous"),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                 until_ms=ms("2026-12-21T00:00:00Z"))
        self.assertEqual(found["totals"]["blocked_overrides"], 3)
        self.assertEqual(found["totals"]["ungated"], 0)
        by_week = {w["week_start"]: {p["project"]: p for p in w["projects"]} for w in found["weeks"]}
        nexc_entry = by_week["2026-12-07"]["nexc"]["blocked_overrides"][0]
        self.assertEqual(nexc_entry["task_id"], "nexc-44f2ae")
        self.assertEqual(nexc_entry["reasons"], ["reason one", "reason two"])
        self.assertEqual(nexc_entry["reason"], "reason two")
        self.assertEqual([r["task_id"] for r in by_week["2026-12-07"]["demo"]["blocked_overrides"]],
                         ["demo-000010"])
        self.assertEqual([r["task_id"] for r in by_week["2026-12-14"]["demo"]["blocked_overrides"]],
                         ["demo-000011"])

    def test_stale_records_other_trials_missing_records_and_project_filter(self):
        self.add_task("demo-000020", evidence_version=11)
        self.add_events("demo-000020", [
            ("2026-12-08T10:00:00Z", "close", "done", None),
        ])
        self.add_task("demo-000021", missing_since_ms=ms("2026-12-10T00:00:00Z"))
        self.add_events("demo-000021", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/demo-000021"),
            ("2026-12-08T10:05:00Z", "close", "done", None),
        ])
        self.add_task("material-6fd4cb")
        self.add_events("material-6fd4cb", [
            ("2026-12-08T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-08T10:05:00Z", "arm_override", "flow", self.ov("other trial", trial="flow")),
            ("2026-12-08T10:10:00Z", "close", "done", None),
        ])
        self.add_task("other-000001")
        self.add_events("other-000001", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/other-000001"),
            ("2026-12-08T10:05:00Z", "arm_override", "flow-default", self.ov("other proj")),
            ("2026-12-08T10:10:00Z", "close", "done", None),
        ])

        all_found = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                     until_ms=ms("2026-12-14T00:00:00Z"))
        self.assertEqual(all_found["coverage"]["stale_records"], 1)
        self.assertEqual(all_found["coverage"]["missing_records"], 1)
        self.assertEqual(all_found["coverage"]["other_trial_overrides"], 1)
        self.assertEqual(all_found["totals"]["blocked_overrides"], 1)

        scoped = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                  until_ms=ms("2026-12-14T00:00:00Z"), project="demo")
        self.assertEqual(scoped["window"]["project"], "demo")
        self.assertEqual(scoped["totals"]["blocked_overrides"], 0)
        self.assertEqual(scoped["coverage"]["stale_records"], 1)
        self.assertEqual(scoped["coverage"]["missing_records"], 1)
        self.assertEqual(scoped["coverage"]["other_trial_overrides"], 0)

        with self.assertRaises(ValueError):
            overrides.report(self.conn, since_ms=ms("2026-12-10T00:00:00Z"),
                             until_ms=ms("2026-12-10T00:00:00Z"))

    def test_render_prints_totals_coverage_reasons_and_stale_warning(self):
        self.add_task("lore-a8ee72")
        self.add_events("lore-a8ee72", [
            ("2026-12-07T10:00:00Z", "gate", "implementing", ".worktrees/lore-a8ee72"),
            ("2026-12-07T21:10:00Z", "arm_override", "flow-default", self.ov("line 1\nline 2")),
            ("2026-12-07T21:18:35Z", "close", "done", None),
        ])
        self.add_task("tui-b03ada")
        self.add_events("tui-b03ada", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/tui-b03ada"),
            ("2026-12-08T11:00:00Z", "close", "done", None),
        ])
        self.add_task("packs-56774a", evidence_version=11)
        self.add_events("packs-56774a", [
            ("2026-12-08T10:00:00Z", "arm_override", "flow-default", self.ov("kept out")),
            ("2026-12-08T11:00:00Z", "close", "done", None),
        ])
        text = overrides.render(overrides.report(self.conn))
        self.assertIn("blocked_overrides=1 (1 projects)", text)
        self.assertIn("ungated=1 (1 projects)", text)
        self.assertIn("start_overrides=1 (1 projects)", text)
        self.assertIn("lore-a8ee72", text)
        self.assertIn("line 1 line 2", text)
        self.assertIn("tui-b03ada", text)
        self.assertIn("packs-56774a", text)
        self.assertIn("stale_records=1", text)

    def test_reclose_after_prior_override_without_new_gate_is_not_ungated(self):
        # I1a: cross-week metadata re-close after an earlier flow-default override (no new gate)
        self.add_task("ovrc-000001")
        self.add_events("ovrc-000001", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/ovrc-000001"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-default", self.ov("blocked week 1")),
            ("2026-12-08T10:15:00Z", "close", "done", None),
            ("2026-12-15T10:00:00Z", "close", "done", None),
        ])
        # I1b: same UTC Monday week split by Sunday --since (Sat override+close, Sun re-close)
        self.add_task("ovrc-000002")
        self.add_events("ovrc-000002", [
            ("2026-12-12T10:00:00Z", "gate", "implementing", ".worktrees/ovrc-000002"),
            ("2026-12-12T10:10:00Z", "arm_override", "flow-default", self.ov("blocked saturday")),
            ("2026-12-12T10:15:00Z", "close", "done", None),
            ("2026-12-13T10:00:00Z", "close", "done", None),
        ])
        # Contrast: new flow gate AFTER a prior override, closed without verified or new override -> ungated
        self.add_task("ovrc-000003")
        self.add_events("ovrc-000003", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/ovrc-000003"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-default", self.ov("blocked week 1")),
            ("2026-12-08T10:15:00Z", "close", "done", None),
            ("2026-12-15T10:00:00Z", "gate", "implementing", "— reopened: new code"),
            ("2026-12-15T10:15:00Z", "close", "done", None),
        ])

        sun_window = overrides.report(self.conn, since_ms=ms("2026-12-13T00:00:00Z"),
                                      until_ms=ms("2026-12-20T00:00:00Z"))
        ungated_ids = [
            r["task_id"] for w in sun_window["weeks"] for p in w["projects"] for r in p["ungated"]
        ]
        self.assertEqual(ungated_ids, ["ovrc-000003"])
        self.assertEqual(sun_window["totals"]["blocked_overrides"], 0)
        self.assertEqual(sun_window["totals"]["ungated"], 1)

    def test_parent_combined_review_must_be_at_or_after_child_last_gate(self):
        # I2a: child covered in week 1, reopened with new implementing gate in week 2 without new parent review
        self.add_task("reop-000001")
        self.add_events("reop-000001", [
            ("2026-12-08T12:00:00Z", "gate", "verified", "tree:" + "a" * 40),
            ("2026-12-08T12:01:00Z", "close", "done", None),
        ])
        self.add_task("reop-000002", parent="reop-000001")
        self.add_events("reop-000002", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/reop-000001"),
            ("2026-12-08T11:00:00Z", "close", "done", None),
            ("2026-12-15T10:00:00Z", "gate", "implementing", "— reopened: new fix"),
            ("2026-12-15T11:00:00Z", "close", "done", None),
        ])
        # I2b: child scoped Dec 1 under parent reviewed Dec 2, then implemented Dec 10 and closed ungated
        self.add_task("erly-000001")
        self.add_events("erly-000001", [
            ("2026-12-02T12:00:00Z", "review", "accept", self.impl_review("accept", "impl")),
            ("2026-12-02T12:05:00Z", "close", "done", None),
        ])
        self.add_task("erly-000002", parent="erly-000001")
        self.add_events("erly-000002", [
            ("2026-12-01T10:00:00Z", "gate", "scoped", "— adopted"),
            ("2026-12-10T10:00:00Z", "gate", "implementing", ".worktrees/erly-000002"),
            ("2026-12-10T11:00:00Z", "close", "done", None),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                 until_ms=ms("2026-12-21T00:00:00Z"))
        self.assertEqual(found["coverage"]["covered_by_parent"], 1)
        ungated = sorted(
            (w["week_start"], r["task_id"])
            for w in found["weeks"] for p in w["projects"] for r in p["ungated"]
        )
        self.assertEqual(ungated, [
            ("2026-12-07", "erly-000002"),
            ("2026-12-14", "reop-000002"),
        ])

    def test_dropped_close_resets_override_episode_and_other_trial_stays_visible_in_ungated(self):
        # M1: abandoned override before a dropped close must not leak onto a later verified done close
        self.add_task("drop-000001")
        self.add_events("drop-000001", [
            ("2026-12-07T10:00:00Z", "gate", "implementing", ".worktrees/drop-000001"),
            ("2026-12-07T10:10:00Z", "arm_override", "flow-default", self.ov("abandoned attempt")),
            ("2026-12-07T10:15:00Z", "close", "dropped", None),
            ("2026-12-09T10:00:00Z", "gate", "implementing", ".worktrees/drop-000001"),
            ("2026-12-09T10:30:00Z", "gate", "verified", "tree:" + "b" * 40),
            ("2026-12-09T10:35:00Z", "close", "done", None),
        ])
        # M2: non-flow-default override after implementing counts other_trial_overrides and stays visible in ungated
        self.add_task("tril-000001")
        self.add_events("tril-000001", [
            ("2026-12-08T10:00:00Z", "gate", "implementing", ".worktrees/tril-000001"),
            ("2026-12-08T10:10:00Z", "arm_override", "flow-trial-1", self.ov("trial override", trial="flow-trial-1")),
            ("2026-12-08T10:15:00Z", "close", "done", None),
        ])

        found = overrides.report(self.conn, since_ms=ms("2026-12-07T00:00:00Z"),
                                 until_ms=ms("2026-12-14T00:00:00Z"))
        self.assertEqual(found["totals"]["blocked_overrides"], 0)
        self.assertEqual(found["totals"]["start_overrides"], 0)
        self.assertEqual(found["coverage"]["other_trial_overrides"], 1)
        ungated_ids = [
            r["task_id"] for w in found["weeks"] for p in w["projects"] for r in p["ungated"]
        ]
        self.assertEqual(ungated_ids, ["tril-000001"])


if __name__ == "__main__":
    unittest.main()
