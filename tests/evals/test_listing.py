"""Tests for obs.evals.listing: read-time fold into series, versions, flags and table rendering."""

import unittest

from obs.evals import listing


def v(answer, version, judged_at, version_at=None, **kw) -> dict:
    """Build a verdict dict for listing fold tests."""
    expected = kw.get("expected", {
        "type": "choice",
        "claim": "works",
        "choices": ["pass", "fail"],
        "value": "pass",
    })
    ans = answer if isinstance(answer, dict) else {"value": answer}
    subject = {
        "kind": kw.get("subject_kind", "tool"),
        "name": kw.get("subject", "flow-gate"),
        "version": version,
    }
    if version_at is not None:
        subject["version_at"] = version_at
    refs = kw.get("refs", [{"role": "target", "kind": "fixture", "ref": "test_a"}])
    return {
        "schema": 1,
        "kind": "eval-verdict",
        "case": {
            "project": kw.get("project", "flows"),
            "id": kw.get("case", "gate-take-is-idempotent"),
            "revision": kw.get("revision", "a" * 40),
            "digest": kw.get("digest", "d" * 64),
        },
        "subject": subject,
        "expected": expected,
        "answer": ans,
        "judge": {
            "kind": kw.get("judge_kind", "check"),
            "identity": kw.get("judge", "just test-one"),
        },
        "evidence": {
            "class": kw.get("evidence_class", "observed"),
            "refs": refs,
        },
        "judged_at": judged_at,
    }


class EvalListing(unittest.TestCase):
    maxDiff = None

    def test_regression_and_changed_between_ordered_versions(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
            v("pass", ["v3"], "2026-11-03T10:00:00Z", version_at="2026-11-03T00:00:00Z"),
        ]
        report = listing.fold(rows)
        self.assertEqual(report["lines"], 3)
        self.assertEqual(len(report["series"]), 1)
        vers = report["series"][0]["versions"]
        self.assertEqual([item["version"] for item in vers], [["v1"], ["v2"], ["v3"]])
        self.assertEqual(vers[0]["flags"], [])
        self.assertEqual(set(vers[1]["flags"]), {"changed", "regression"})
        self.assertEqual(vers[2]["flags"], ["changed"])

    def test_backfilled_old_version_raises_no_regression(self):
        # v2 (pass) judged first, v1 (fail) judged later, with version_at v1 < v2.
        rows = [
            v("pass", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
            v("fail", ["v1"], "2026-11-05T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
        ]
        report = listing.fold(rows)
        vers = report["series"][0]["versions"]
        self.assertEqual([item["version"] for item in vers], [["v1"], ["v2"]])
        self.assertEqual(vers[0]["flags"], [])
        self.assertEqual(vers[1]["flags"], ["changed"])
        self.assertNotIn("regression", vers[1]["flags"])

    def test_conflicting_dates_make_version_unordered(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("pass", ["v1"], "2026-11-03T10:00:00Z", version_at="2026-11-03T00:00:00Z"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
        ]
        report = listing.fold(rows)
        by_ver = {tuple(item["version"]): item for item in report["series"][0]["versions"]}
        self.assertFalse(by_ver[("v1",)]["ordered"])
        self.assertIsNone(by_ver[("v1",)]["date"])
        self.assertIn("unordered", by_ver[("v1",)]["flags"])
        for item in report["series"][0]["versions"]:
            self.assertNotIn("changed", item["flags"])
            self.assertNotIn("regression", item["flags"])

    def test_missing_date_inherits_agreed_date(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("pass", ["v1"], "2026-11-01T12:00:00Z", version_at=None),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
        ]
        report = listing.fold(rows)
        vers = report["series"][0]["versions"]
        self.assertTrue(vers[0]["ordered"])
        self.assertEqual(vers[0]["date"], "2026-11-01T00:00:00Z")
        self.assertEqual(set(vers[1]["flags"]), {"changed", "regression"})

    def test_shared_date_is_unordered(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("fail", ["v2"], "2026-11-01T11:00:00Z", version_at="2026-11-01T00:00:00Z"),
        ]
        report = listing.fold(rows)
        for item in report["series"][0]["versions"]:
            self.assertFalse(item["ordered"])
            self.assertIn("unordered", item["flags"])
            self.assertNotIn("changed", item["flags"])
            self.assertNotIn("regression", item["flags"])

    def test_insufficient_takes_no_part(self):
        # Pass, insufficient, pass across three ordered versions -> no changed.
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v({"insufficient": "timeout"}, ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
            v("pass", ["v3"], "2026-11-03T10:00:00Z", version_at="2026-11-03T00:00:00Z"),
        ]
        report = listing.fold(rows)
        vers = report["series"][0]["versions"]
        self.assertEqual(vers[1]["flags"], ["no answer"])
        self.assertEqual(vers[2]["flags"], [])

        # Answer plus insufficient at one version -> no disagreement, answer still counts across versions.
        rows2 = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v({"insufficient": "flaky env"}, ["v1"], "2026-11-01T11:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z"),
        ]
        report2 = listing.fold(rows2)
        vers2 = report2["series"][0]["versions"]
        self.assertEqual(vers2[0]["answer"], "pass")
        self.assertEqual(vers2[0]["flags"], [])
        self.assertEqual(len(vers2[0]["rows"]), 2)
        self.assertEqual(set(vers2[1]["flags"]), {"changed", "regression"})

    def test_all_insufficient_is_no_answer(self):
        rows = [
            v({"insufficient": "r1"}, ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v({"insufficient": "r2"}, ["v1"], "2026-11-01T11:00:00Z", version_at="2026-11-01T00:00:00Z"),
        ]
        report = listing.fold(rows)
        ver = report["series"][0]["versions"][0]
        self.assertIsNone(ver["answer"])
        self.assertIsNone(ver["matches"])
        self.assertIn("no answer", ver["flags"])

    def test_disagreement_at_one_version(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z"),
            v("fail", ["v1"], "2026-11-01T11:00:00Z", version_at="2026-11-01T00:00:00Z"),
        ]
        report = listing.fold(rows)
        ver = report["series"][0]["versions"][0]
        self.assertEqual(ver["answer"], "fail")
        self.assertFalse(ver["matches"])
        self.assertIn("disagreement", ver["flags"])

    def test_null_version_is_version_unknown_and_never_compared(self):
        rows = [
            v("pass", None, None, judge_kind="recorded", evidence_class="claimed"),
            v("fail", None, None, judge_kind="recorded", evidence_class="claimed", judge="second-import"),
            v("fail", ["v1"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z",
              judge_kind="recorded", evidence_class="claimed"),
        ]
        report = listing.fold(rows)
        vers = report["series"][0]["versions"]
        unknown = [item for item in vers if item["version"] is None][0]
        known = [item for item in vers if item["version"] is not None][0]
        self.assertFalse(unknown["ordered"])
        self.assertIn("version unknown", unknown["flags"])
        self.assertNotIn("disagreement", unknown["flags"])
        self.assertEqual(len(unknown["rows"]), 2)
        self.assertEqual(known["flags"], [])

    def test_large_integer_score_precision_preserved(self):
        expected = {"type": "score", "claim": "exact id", "value": 9007199254740992, "rubric": "exact"}
        rows = [
            v(9007199254740992, ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z", expected=expected),
            v(9007199254740993, ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z", expected=expected),
        ]
        report = listing.fold(rows)
        vers = report["series"][0]["versions"]
        self.assertTrue(vers[0]["matches"])
        self.assertFalse(vers[1]["matches"])
        self.assertEqual(set(vers[1]["flags"]), {"changed", "regression"})

    def test_classes_and_subject_names_form_separate_series(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z",
              subject="config-a", evidence_class="observed"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z",
              subject="config-a", evidence_class="claimed"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z",
              subject="config-b", evidence_class="observed"),
        ]
        report = listing.fold(rows)
        self.assertEqual(len(report["series"]), 3)
        for series in report["series"]:
            for ver in series["versions"]:
                self.assertNotIn("regression", ver["flags"])
                self.assertNotIn("changed", ver["flags"])

    def test_digest_change_starts_series_with_case_changed(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", digest="1" * 64),
            v("pass", ["v1"], "2026-11-01T11:00:00Z", case="other-case", digest="9" * 64),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", digest="2" * 64),
        ]
        report = listing.fold(rows)
        self.assertEqual(len(report["series"]), 3)
        self.assertEqual(report["series"][0]["case"], "gate-take-is-idempotent")
        self.assertEqual(report["series"][0]["digest"], "1" * 64)
        self.assertNotIn("case_changed", report["series"][0])
        self.assertEqual(report["series"][1]["case"], "gate-take-is-idempotent")
        self.assertEqual(report["series"][1]["digest"], "2" * 64)
        self.assertTrue(report["series"][1].get("case_changed"))
        self.assertEqual(report["series"][2]["case"], "other-case")

    def test_subject_name_edit_with_new_digest_still_marks_case_changed(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", digest="1" * 64, subject="old-name"),
            v("pass", ["v2"], "2026-11-02T10:00:00Z", digest="2" * 64, subject="new-name"),
        ]
        report = listing.fold(rows)
        self.assertEqual([s["subject"] for s in report["series"]], ["old-name", "new-name"])
        self.assertNotIn("case_changed", report["series"][0])
        self.assertTrue(report["series"][1].get("case_changed"))

    def test_evidence_class_split_does_not_mark_case_changed(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", evidence_class="observed"),
            v("pass", ["v1"], "2026-11-01T11:00:00Z", evidence_class="claimed"),
        ]
        report = listing.fold(rows)
        self.assertEqual(len(report["series"]), 2)
        for series in report["series"]:
            self.assertNotIn("case_changed", series)

    def test_render_marks_match_or_miss_on_each_answered_row(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", judge="first"),
            v("fail", ["v1"], "2026-11-01T11:00:00Z", judge="second"),
            v({"insufficient": "no evidence"}, ["v1"], "2026-11-01T12:00:00Z", judge="third"),
        ]
        lines = listing.render(listing.fold(rows)).splitlines()
        row_lines = [line for line in lines if line.startswith("    ")]
        self.assertEqual(len(row_lines), 3)
        self.assertIn("pass (match)", row_lines[0])
        self.assertIn("fail (miss)", row_lines[1])
        self.assertNotIn("match", row_lines[2])
        self.assertNotIn("miss", row_lines[2])

    def test_fractional_free_times_compare_as_instants_ties_by_ledger_order(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", judge="first-tie"),
            v("fail", ["v1"], "2026-11-01T10:00:00Z", judge="second-tie"),
            v("pass", ["v1"], None, judge="undated"),
        ]
        report = listing.fold(rows)
        ver = report["series"][0]["versions"][0]
        self.assertEqual([r["judge"] for r in ver["rows"]], ["undated", "first-tie", "second-tie"])
        self.assertEqual(ver["answer"], "fail")

    def test_filters_are_exact(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", project="flows", case="gate-x", subject="flow-gate"),
            v("pass", ["v1"], "2026-11-01T10:00:00Z", project="obs", case="other", subject="obs-eval"),
        ]
        self.assertEqual(listing.fold(rows, case="gate")["series"], [])
        self.assertEqual(listing.fold(rows, case="gate")["lines"], 2)
        self.assertEqual(len(listing.fold(rows, project="flows", case="gate-x", subject="flow-gate")["series"]), 1)

    def test_render_lists_every_series(self):
        rows = [
            v("pass", ["v1"], "2026-11-01T10:00:00Z", version_at="2026-11-01T00:00:00Z",
              case="case-a", subject="subj-a", evidence_class="observed"),
            v("fail", ["v2"], "2026-11-02T10:00:00Z", version_at="2026-11-02T00:00:00Z",
              case="case-b", subject="subj-b", evidence_class="claimed", judge_kind="recorded"),
        ]
        rendered = listing.render(listing.fold(rows))
        self.assertIn("case-a", rendered)
        self.assertIn("case-b", rendered)
        self.assertIn("observed", rendered)
        self.assertIn("claimed", rendered)


if __name__ == "__main__":
    unittest.main()
