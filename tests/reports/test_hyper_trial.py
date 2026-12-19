from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from obs.index.db import SCHEMA
from support.hyper_trial import CONFIGS, END, SEATS, START, TrialFixture


class HyperTrialReportTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("obs.reports.hyper_trial"), "v2 report required")
        from obs.reports.hyper_trial import build
        self.build = build
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = TrialFixture(Path(temporary.name))

    def report(self, *, calibration=True, edit_index=None):
        if calibration and not any(row["cohort"] == "calibration" for row in self.fixture.data["attempts"]):
            for packet in self.fixture.cases["calibration"]:
                for seat in SEATS:
                    self.fixture.judgment(packet, seat, "rejected" if packet["known_critical_defect"] else "accepted")
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(SCHEMA)
            self.fixture.index(conn)
            if edit_index:
                edit_index(conn)
                conn.commit()
            return self.build(conn, self.fixture.load())

    def paired(self, ident, config="hyper-kimi", **kwargs):
        f = self.fixture
        row = f.worker(ident, config, **kwargs)
        f.add_session(row)
        for seat in f.cases["review_pairs"][row["case_id"]][config]:
            f.judgment(row, seat)
        f.check(row)
        return row

    def test_controlled_review_dispositions(self):
        f = self.fixture
        first = self.paired("first")
        f.data["checks"][0]["result"] = "fail"
        self.paired("fix", corrects=first["attempt_id"])
        self.paired("extra", case="i03", config="hyper-glm")
        f.data["judgments"][-1]["scores"]["Behavioral correctness"] = 0
        item = f.worker("missing", "claude", case="i01")
        f.add_session(item)
        f.check(item)
        f.judgment(item, "judge-carbon")
        extra = f.worker("repeat", "hyper-glm", case="i03", cohort="repeat", repeats="extra", status="interrupted")
        report = self.report()
        results = {row["attempt_id"]: row for row in report["controlled_reviews"]}
        self.assertEqual(results["first"]["decision"], "rejected")
        self.assertTrue(results["first"]["check_conflict"])
        self.assertEqual(results["fix"]["decision"], "accepted")
        self.assertEqual(results["extra"]["decision"], "unverified")
        self.assertTrue(results["extra"]["raw_material_disagreement"])
        self.assertEqual(results["missing"]["decision"], "unverified")
        self.assertEqual(results[extra["attempt_id"]]["decision"], "unverified")
        pair = next(row for row in report["paired_cases"] if row["case_id"] == "i01")
        self.assertEqual(pair["configurations"]["hyper-kimi"], {"first":"rejected","corrected":"accepted","repeat":None})
        corrected = next(row for row in report["rows"] if row["outcome_basis"] == "corrected")
        workflow = next(row for row in report["workflow_allowance"] if row["outcome_basis"] == "corrected")
        self.assertEqual((corrected["accepted_first"], corrected["accepted_after_correction"]), (0,1))
        self.assertEqual({(r["account_id"],r["role"],r["attempts"]) for r in workflow["components"]}, {
            ("hyper-account","worker",1), ("hyper-account","correction",1),
            ("codex-account","reviewer",2), ("google-account","reviewer",2),
        })

    def test_bound_child_session_is_part_of_the_worker_attempt(self):
        worker = self.paired("parent")
        child = self.fixture.add_session(worker, identity="child")
        child["parent_session_id"] = "parent"
        result = self.report()["controlled_reviews"][0]
        self.assertEqual(result["decision"], "accepted")

    def test_missing_required_check_is_not_a_pass(self):
        self.paired("candidate")
        f = self.fixture
        case = next(case for case in f.cases["cases"] if case["case_id"] == "i01")
        case["verification_ref"] = f.artifact("verification.json", {
            "required": [f.data["checks"][0]["criterion"], "private test passes"]})
        self.assertEqual(self.report()["controlled_reviews"][0]["decision"], "unverified")

    def test_correction_without_bound_corroboration_stays_unverified(self):
        f = self.fixture
        first = self.paired("first")
        f.data["checks"][0]["result"] = "fail"
        fix = self.paired("fix", corrects=first["attempt_id"])
        fix["correction_findings_ref"] = f.artifact("unbound-correction.json", {"failed_checks": ["other"]})
        result = next(row for row in self.report()["controlled_reviews"] if row["attempt_id"] == "fix")
        self.assertEqual((result["review_decision"], result["decision"]), ("accepted", "unverified"))

    def test_inconsistent_review_does_not_pass_calibration(self):
        f = self.fixture
        for packet in f.cases["calibration"]:
            for seat in SEATS:
                item = f.judgment(packet, seat)
                if packet["known_critical_defect"]:
                    item["decision"] = "rejected"
        result = self.report()["calibration"]
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["seats"]["judge-astra"]["usable"], 11)

    def test_calibration_rejection_with_gaps_requires_a_defect(self):
        f = self.fixture
        packet = f.cases["calibration"][0]
        for seat, material, critical in (
            ("judge-astra", True, False),
            ("judge-opus", False, True),
            ("judge-carbon", False, False),
        ):
            review = f.judgment(packet, seat, "rejected")
            review.update(material_defect=material, critical_defect=critical,
                          unverified_requirements=["Required test result"])
        reviews = self.report()["calibration"]["packet_reviews"][packet["packet_id"]]
        self.assertTrue(reviews["judge-astra"]["usable"])
        self.assertTrue(reviews["judge-opus"]["usable"])
        self.assertFalse(reviews["judge-carbon"]["usable"])

    def test_controlled_pair_rejects_with_defects_and_gaps(self):
        self.paired("candidate")
        for review in self.fixture.data["judgments"]:
            review.update(decision="rejected", material_defect=True,
                          unverified_requirements=["Required test result"])
        report = self.report()["controlled_reviews"][0]
        self.assertTrue(report["complete_pair"])
        self.assertEqual(report["decision"], "rejected")

    def test_drifted_worker_is_not_counted_in_the_planned_cell(self):
        worker = self.paired("drift")
        f = self.fixture
        worker["creator_models"] = ["glm-5.3"]
        worker["creator_evidence_ref"] = f.artifact("drift.json", {
            "basis": "observed", "model_response_counts": {"glm-5.3": 1}})
        f.data["sessions"][0]["model_observed"] = "glm-5.3"
        report = self.report()
        self.assertEqual(report["rows"][0]["worker_route"]["status"], "drifted")
        self.assertEqual(report["rows"][0]["worker_route"]["observed"], [
            {"model": "glm-5.3", "model_basis": "observed", "effort": "high"}])
        case = next(case for case in report["paired_cases"] if case["case_id"] == "i01")
        self.assertIsNone(case["configurations"]["hyper-kimi"]["first"])

    def test_gemini_model_variant_is_comparable_without_separate_effort(self):
        self.paired("gemini-worker", config="gemini", case="i02")
        self.paired("hyper-worker", case="i02")
        session = self.fixture.data["sessions"][0]
        session.update(effort_observed=None, coverage={"effort_observed": "not reported by Antigravity"})

        def remove_effort(conn):
            conn.execute("UPDATE turns SET effort=NULL WHERE session_id='gemini-worker'")

        report = self.report(edit_index=remove_effort)
        case = next(case for case in report["paired_cases"] if case["case_id"] == "i02")
        self.assertEqual(case["configurations"]["gemini"]["first"], "accepted")
        orientation = next(row for row in report["controlled_review_coverage"]["common_pair_cases"]
                           if row["case_id"] == "i02")
        self.assertEqual(orientation["outcomes"], {"gemini": "accepted", "hyper-kimi": "accepted"})
        self.assertIsNone(report["worker_routes"]["gemini-worker"]["observed"][0]["effort"])

    def test_ordinary_coverage_separates_producing_routes(self):
        f = self.fixture
        for ident in ("intended", "drifted"):
            worker = f.worker(ident, "hyper-kimi", case=None, cohort="ordinary")
            if ident == "drifted":
                worker.update(creator_models=["glm-5.3"], creator_evidence_ref=f.artifact(
                    "ordinary-drift.json", {"basis": "observed", "model_response_counts": {"glm-5.3": 1}}))
            f.add_session(worker, model=worker["creator_models"][0])
            f.check(worker)
            f.ordinary_review(worker)
        rows = self.report()["ordinary_review_coverage"]["rows"]
        unexpected = {row["worker_route"]["status"]: row["accepted"] for row in rows
                      if row["configuration_id"] == "hyper-kimi" and row["category"] is None}
        self.assertEqual(unexpected, {"as_assigned": 1, "drifted": 1})

    def test_correction_requires_all_listed_findings_to_be_supported(self):
        f = self.fixture
        first = self.paired("first")
        check = f.data["checks"][0]
        check["result"] = "fail"
        fix = self.paired("fix", corrects=first["attempt_id"])
        for additions in ({"failed_checks": [check["check_id"], "unrelated"]},
                          {"material_finding_ids": ["only-one-reviewer"]}):
            with self.subTest(additions=additions):
                packet = {"failed_checks": [check["check_id"]], **additions}
                fix["correction_findings_ref"] = f.artifact("mixed-findings.json", packet)
                view = next(row for row in self.report()["controlled_reviews"] if row["attempt_id"] == "fix")
                self.assertEqual(view["decision"], "unverified")

    def test_indexed_copies_do_not_charge_twice_and_pi_absence_stays_unknown(self):
        worker = self.paired("owner")
        child = self.fixture.add_session(worker, identity="copied")
        child["parent_session_id"] = "owner"

        def copy_response(conn):
            conn.execute("UPDATE turns SET response_id='owner:response' WHERE session_id='copied'")
            for file_id, session in conn.execute("SELECT file_id,session_id FROM sessions WHERE harness='pi'"):
                conn.executemany("INSERT INTO field_presence VALUES (?, 'pi', ?, '2026-11-20', "
                    "'applied:usage', ?, 1, 1)", [(file_id, session, field)
                    for field in ("input:context_total","input:uncached_total","input:cacheRead","input:output")])

        report = self.report(edit_index=copy_response)
        measured = report["attempt_usage"]["owner"]
        self.assertEqual(measured["context_tokens"], {"value":100,"coverage":"measured"})
        self.assertEqual(measured["thinking_tokens"], {"value":None,"coverage":"declared_absent"})

        def conflict(conn):
            copy_response(conn)
            conn.execute("UPDATE turns SET output_tokens=30 WHERE session_id='copied'")

        conflicts = self.report(edit_index=conflict)["attempt_usage"]["owner"]
        self.assertEqual(conflicts["response_conflicts"], 1)
        self.assertIsNone(conflicts["output_tokens"]["value"])

    def test_uncalibrated_judgments_remain_advisory(self):
        self.paired("candidate")
        view = self.report(calibration=False)["controlled_reviews"][0]
        self.assertEqual(view["review_decision"], "accepted")
        self.assertEqual(view["decision"], "unverified")

    def test_unresolved_pi_fork_excludes_exact_usage(self):
        worker = self.paired("owner")
        child = self.fixture.add_session(worker, identity="unresolved")
        child["parent_session_id"] = "owner"

        def unresolved_origin(conn):
            for file_id, session in conn.execute("SELECT file_id, session_id FROM sessions WHERE harness='pi'"):
                conn.execute("INSERT INTO field_presence VALUES (?, 'pi', ?, '2026-11-20', "
                             "'applied:usage', 'input:context_total', 1, 1)", (file_id, session))
                if session == "unresolved":
                    conn.execute("INSERT INTO field_presence VALUES (?, 'pi', ?, '2026-11-20', "
                                 "'applied:fork_origin', 'input:verified', 1, 0)", (file_id, session))

        usage = self.report(edit_index=unresolved_origin)["attempt_usage"]["owner"]
        self.assertEqual(usage["context_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 100})

    def test_reviewer_pair_coverage(self):
        self.paired("k", "hyper-kimi")
        self.paired("g", "hyper-glm")
        report = self.report()
        coverage = report["controlled_review_coverage"]
        rows = [row for row in coverage["rows"] if row["category"] == "implementation"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row["attempted"], row["judgeable"], row["complete_pairs"]), (1,1,1))
            self.assertEqual(set(row["reviewers"]), {"judge-astra", "judge-carbon"})
        self.assertEqual(coverage["common_pair_cases"][0]["configurations"], ["hyper-glm","hyper-kimi"])
        self.assertEqual(coverage["hyper_pairs"][0]["complete_pairs"], 2)

    def test_calibration_pairs_and_fallback(self):
        f = self.fixture
        special = None
        for packet in f.cases["calibration"]:
            for seat in SEATS:
                decision = "rejected" if packet["known_critical_defect"] else "accepted"
                if packet["packet_id"] == "P15" and seat == "judge-astra":
                    decision = "rejected"
                item = f.judgment(packet, seat, decision)
                if packet["packet_id"] == "P14" and seat == "judge-astra":
                    special = item
        report = self.report()
        self.assertEqual(report["calibration"]["status"], "pass")
        self.assertEqual(report["calibration"]["seats"]["judge-astra"]["author_key_agreement"], 14)
        special.update(decision="rejected", material_defect=True)
        self.assertEqual(self.report()["calibration"]["status"], "fail")
        f.data["judgments"][0].update(decision="accepted")
        f.data["judgments"].remove(special)
        failed = self.report()["calibration"]
        self.assertEqual(failed["status"], "fail")
        self.assertEqual(failed["seats"]["judge-astra"]["critical_false_accepts"], 1)
        self.assertTrue(failed["eligible_configurations"]["codex"])
        f.data["judgments"][0].update(decision="rejected")
        self.assertEqual(self.report()["calibration"]["status"], "inconclusive")

    def test_ordinary_final_review_chain(self):
        f = self.fixture
        worker = f.worker("ordinary-chain", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        review = f.ordinary_review(worker, chain=True)
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "accepted")
        full = review["members"].pop(0)
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")
        review["members"].insert(0,full)
        latest = review["members"][-1]
        original = latest["base_output_ref"]
        latest["base_output_ref"] = latest["output_ref"]
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")
        latest["base_output_ref"] = original
        review["unresolved_conflict"] = True
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_chain_rejects_unrelated_delta_even_if_reviewed(self):
        f = self.fixture
        worker = f.worker("chain", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        scoped = f.ordinary_review(worker, chain=True)["members"][1]
        closure = json.loads((f.root / scoped["closure_ref"]["path"]).read_text())
        closure.update(delta_ref=f.ref, reviewed_delta_ref=f.ref)
        scoped["closure_ref"] = f.artifact("unrelated-closure.json", closure)
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_chain_cannot_drop_an_open_finding(self):
        f = self.fixture
        worker = f.worker("chain", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        full = f.ordinary_review(worker, chain=True)["members"][0]
        receipt = json.loads((f.root / full["review_ref"]["path"]).read_text())
        receipt["open_finding_ids"].append("unresolved")
        full["review_ref"] = f.artifact("full-review-findings.json", receipt)
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_chain_cannot_reuse_another_members_proof(self):
        f = self.fixture
        worker = f.worker("chain", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        review = f.ordinary_review(worker, chain=True)
        full, first = review["members"]
        receipt = json.loads((f.root / full["review_ref"]["path"]).read_text())
        full["review_ref"] = f.artifact("full-no-findings.json", {**receipt, "open_finding_ids": []})
        closure = json.loads((f.root / first["closure_ref"]["path"]).read_text())
        first["closure_ref"] = f.artifact("no-findings-closure.json", {**closure, "closed_finding_ids": []})
        first_receipt = json.loads((f.root / first["review_ref"]["path"]).read_text())
        first["review_ref"] = f.artifact("middle-revision.json", {
            **first_receipt, "creator_evidence_refs": receipt["creator_evidence_refs"]})
        final = f.artifact("last-revision.txt", "new material change")
        worker["output_ref"] = review["final_output_ref"] = final
        review["members"].append({**first, "base_output_ref": first["output_ref"], "output_ref": final,
            "review_ref": f.artifact("last-review.json", {**first_receipt, "output_ref": final})})
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_review_consumption_is_counted_once_even_if_ineligible(self):
        f = self.fixture
        worker = f.worker("worker", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        review = f.ordinary_review(worker, model="not-an-eligible-reviewer")
        f.data["ordinary_reviews"].append({**review, "review_id": "duplicate-mapping"})

        def mark_usage(conn):
            for file_id, session in conn.execute("SELECT file_id, session_id FROM sessions WHERE harness='codex'"):
                conn.execute("INSERT INTO field_presence VALUES (?, 'codex', ?, '2026-11-20', "
                             "'applied:usage', 'input:output_tokens', 1, 1)", (file_id, session))

        report = self.report(edit_index=mark_usage)
        self.assertEqual(report["ordinary_reviews"][0]["decision"], "unverified")
        work = report["workflow_allowance"][0]
        reviewer = next(row for row in work["components"] if row["role"] == "reviewer")
        self.assertEqual(reviewer["account_id"], "codex-account")
        self.assertEqual(reviewer["usage"]["output_tokens"]["value"], 10)

    def test_existing_review_breaks_isolation_on_its_paying_account(self):
        f = self.fixture
        worker = f.worker("hyper-work", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        f.ordinary_review(worker)
        other = f.worker("codex-work", "codex", cohort="ordinary", case=None)
        f.add_session(other)
        window = f.window("codex", "codex-account")
        f.meter(window, "before", START, 100, attempt="codex-work")
        f.meter(window, "after", END, 90, attempt="codex-work")
        row = next(row for row in self.report(calibration=False)["rows"] if row["configuration_id"] == "codex")
        self.assertIsNone(row["U"])
        self.assertIn("overlap", row["coverage"]["U"])

    def test_ordinary_conflicting_saved_reviews_block_acceptance(self):
        f = self.fixture
        worker = f.worker("ordinary-conflict", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        accepted = f.ordinary_review(worker)
        f.data["ordinary_reviews"].append({
            **accepted, "review_id": "contrary", "designated": False,
            "scores": {**accepted["scores"], "Behavioral correctness": 0},
        })
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_defect_rejects_with_gaps(self):
        f = self.fixture
        worker = f.worker("ordinary-gap", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        review = f.ordinary_review(worker)
        review["unverified_requirements"] = ["Required test result"]
        review["scores"]["Behavioral correctness"] = 1
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

        review["material_defect"] = True
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "rejected")

    def test_ordinary_defect_with_gaps_conflicts_with_acceptance(self):
        f = self.fixture
        worker = f.worker("ordinary-conflict-gap", "hyper-kimi", cohort="ordinary", case=None)
        f.add_session(worker)
        f.check(worker)
        accepted = f.ordinary_review(worker)
        f.data["ordinary_reviews"].append({
            **accepted, "review_id": "contrary", "designated": False, "material_defect": True,
            "unverified_requirements": ["Required test result"],
        })
        self.assertEqual(self.report()["ordinary_reviews"][0]["decision"], "unverified")

    def test_ordinary_coverage_and_invoice(self):
        f = self.fixture
        for ident, config, model in (("h","hyper-kimi","gpt-6.2-astra"),("c","codex","gpt-6.2-sol"),
                                     ("g","hyper-glm","gpt-6-astra"),("a","claude","gpt-6.2-astra")):
            worker = f.worker(ident, config, case=None, cohort="ordinary")
            f.add_session(worker)
            f.check(worker)
            review = f.ordinary_review(worker, model=model, eligible=ident != "g")
            if ident == "g":
                review["members"][0]["reviewer_evidence_ref"] = f.artifact("g-claim.json", {"basis":"claimed"})
                f.data["ordinary_reviews"].remove(review)
        f.data["invoices"].append(dict(account_id="hyper-account", period_start="2026-11-20T00:00:00Z",
            period_end="2026-12-20T00:00:00Z", currency="USD", amount=220, evidence_ref=f.ref, basis="observed"))
        result = self.report()
        self.assertEqual(result["ordinary_work_yield"]["accepted"], 1)
        self.assertEqual(result["ordinary_work_yield"]["invoice_per_accepted_task"], 220)
        rows = {row["configuration_id"]:row for row in result["ordinary_review_coverage"]["rows"]}
        self.assertEqual(rows["codex"]["review_eligible"], 0)
        self.assertEqual(rows["claude"]["review_eligible"], 1)
        f.data["ordinary_reviews"] = [row for row in f.data["ordinary_reviews"] if row["attempt_id"] != "h"]
        self.assertIsNone(self.report()["ordinary_work_yield"]["invoice_per_accepted_task"])

    def test_allowance_formula_and_unknown_meter(self):
        f = self.fixture
        later = "2026-11-20T03:00:00Z"
        self.paired("a", case="i01")
        second = self.paired("b", case="i02")
        second.update(started_at=END, ended_at=later)
        for row in f.data["sessions"]:
            if row["attempt_id"] == "b":
                row.update(started_at=END, ended_at=later)
        window = f.window("w","hyper-account")
        for ident, start, stop, begin, after in (("a", START, END, 1200, 1195),("b",END,later,1195,1188)):
            f.meter(window, f"{ident}-s",start,begin,attempt=ident)
            f.meter(window, f"{ident}-e",stop,after,attempt=ident)
        row = self.report()["rows"][0]
        self.assertEqual((row["U"],row["Q"],row["allowance_percentage_points"],
                          row["accepted_per_percentage_point"]), (12,1200,1,2))
        f.data["meters"][-1]["intervening_activity"] = "unrelated"
        self.assertIsNone(self.report()["rows"][0]["U"])
        f.data["meters"][-1].update(intervening_activity="none", precision=1, value=1195)
        result = self.report()["rows"][0]
        self.assertIsNone(result["accepted_per_percentage_point"])
        self.assertEqual(result["U_bounds"], [5,6])

    def test_overlapping_worker_episodes_cannot_claim_isolated_meter(self):
        f = self.fixture
        self.paired("isolated")
        self.paired("overlap", case="i02")
        window = f.window("w", "hyper-account")
        for ident in ("isolated","overlap"):
            f.meter(window, f"{ident}-before", START, 1200, attempt=ident)
            f.meter(window, f"{ident}-after", END, 1195, attempt=ident)
        row = self.report()["rows"][0]
        self.assertIsNone(row["U"])
        self.assertIn("overlap", row["coverage"]["U"])

    def test_meter_checks_intermediate_account_readings(self):
        self.paired("work")
        f = self.fixture
        window = f.window("week", "hyper-account")
        f.meter(window, "before", START, 100, attempt="work")
        f.meter(window, "after", END, 90, attempt="work")
        f.meter(window, "middle", "2026-11-20T01:30:00Z", 125)
        self.assertIsNone(self.report()["rows"][0]["U"])
        f.data["meters"][-1].update(value=95, intervening_activity="unrelated")
        self.assertIsNone(self.report()["rows"][0]["U"])
        f.data["meters"][-1]["intervening_activity"] = "none"
        self.assertEqual(self.report()["rows"][0]["U"], 10)

    def test_account_and_episode_readings_must_reconcile(self):
        self.paired("work")
        f = self.fixture
        window = f.window("week", "hyper-account")
        f.meter(window, "account-open", START, 120)
        f.meter(window, "account-close", END, 90)
        f.meter(window, "episode-open", START, 100, attempt="work")
        f.meter(window, "episode-close", END, 90, attempt="work")
        broken = self.report()
        self.assertIsNone(broken["rows"][0]["U"])
        self.assertIsNone(broken["account_usage"][0]["U"])
        f.data["meters"][0]["value"] = 100
        agreed = self.report()
        self.assertEqual(agreed["rows"][0]["U"], 10)
        self.assertEqual(agreed["account_usage"][0]["U"], 10)
        f.meter(window, "episode-intermediate", "2026-11-20T01:30:00Z", 125, attempt="work")
        changed = self.report()
        self.assertIsNone(changed["rows"][0]["U"])
        self.assertIsNone(changed["account_usage"][0]["U"])

    def test_raw_disagreement_is_separate_from_complete_pair_counts(self):
        self.paired("work")
        f = self.fixture
        f.data["judgments"][0]["scores"]["Behavioral correctness"] = 0
        f.data["judgments"][1].update(decision="rejected", material_defect=True)
        report = self.report()
        for population in ("rows", "hyper_pairs"):
            row = report["controlled_review_coverage"][population][0]
            self.assertEqual((row["complete_pairs"], row["material_disagreements"]), (0, 0))
            self.assertEqual((row["eligible_pairs"], row["raw_material_disagreements"]), (1, 1))

    def test_allocation_uses_idle_grant_windows_in_the_same_invoice(self):
        self.paired("work")
        f = self.fixture
        used = f.window("used", "hyper-account")
        idle = f.window("idle", "hyper-account")
        idle.update(start=used["end"], end="2026-11-22T00:00:00Z")
        f.data["invoices"].append(dict(account_id="hyper-account", period_start=used["start"],
            period_end=idle["end"], currency="USD", amount=240, evidence_ref=f.ref, basis="observed"))
        f.meter(used, "before", START, 1200, attempt="work")
        f.meter(used, "after", END, 1188, attempt="work")
        row = self.report()["rows"][0]
        self.assertEqual(row["Q"], 1200)
        self.assertEqual(row["allocated_subscription_dollars"], 1.2)

    def test_ordinary_attempt_coverage_keeps_earlier_attempts(self):
        f = self.fixture
        first = f.worker("abandoned", "hyper-kimi", cohort="ordinary", status="abandoned", case=None)
        second = f.worker("delivered", "hyper-kimi", cohort="ordinary", case=None)
        first["task_id"] = second["task_id"]
        f.add_session(second)
        f.check(second)
        f.ordinary_review(second)
        coverage = self.report()["ordinary_review_coverage"]["overall"]
        self.assertEqual((coverage["attempted"], coverage["unverified"], coverage["accepted"]), (2, 1, 1))

    def test_corrected_duration_and_usage_are_per_case(self):
        first = self.paired("first")
        self.fixture.data["checks"][0]["result"] = "fail"
        self.paired("correction", corrects=first["attempt_id"])

        def record_usage(conn):
            for file_id, session in conn.execute("SELECT file_id, session_id FROM sessions WHERE harness='pi'"):
                conn.execute("INSERT INTO field_presence VALUES (?, 'pi', ?, '2026-11-20', "
                             "'applied:usage', 'input:context_total', 1, 1)", (file_id, session))

        row = next(row for row in self.report(edit_index=record_usage)["rows"] if row["outcome_basis"] == "corrected")
        self.assertEqual(row["elapsed_seconds"], {"median": 7200, "range": [7200, 7200], "known": 1, "population": 1})
        self.assertEqual(row["usage_distribution"]["context_tokens"],
                         {"median": 200, "range": [200, 200], "known": 1, "population": 1})

    def test_check_conflict_belongs_to_the_review_that_accepted(self):
        self.paired("conflict")
        f = self.fixture
        f.data["checks"][0]["result"] = "fail"
        opposite = f.data["judgments"][1]
        opposite.update(decision="rejected", material_defect=True)
        coverage = self.report()["controlled_review_coverage"]["rows"][0]
        self.assertEqual(coverage["material_disagreements"], 1)
        self.assertEqual(coverage["reviewers"]["judge-astra"]["conflicting"], 1)
        self.assertEqual(coverage["reviewers"]["judge-carbon"]["conflicting"], 0)

    def test_missing_attention_is_not_measured_zero(self):
        item = self.paired("work")
        item["intervention_minutes"] = None
        item["coverage"]["intervention_minutes"] = "not captured"
        result = self.report()["rows"][0]["intervention_minutes"]
        self.assertEqual((result["median"], result["known"], result["population"]), (None, 0, 1))

    def test_shared_account_review_meter(self):
        f = self.fixture
        packet = f.cases["calibration"][0]
        row = f.judgment(packet, "judge-opus", "rejected")
        window = f.window("shared", CONFIGS["judge-opus"][3], granted=100, unit="percentage_points")
        f.meter(window, "start", START, 95)
        f.meter(window, "end", END, 90)
        f.data["review_blocks"].append(dict(block_id="block", account_id=window["account_id"],
            pool_id="main", window_id="shared", attempt_ids=[row["judge_attempt_id"]], start_reading_id="start",
            end_reading_id="end", isolation_ref=f.ref, coverage={}))
        totals = self.report()["account_usage"]
        self.assertEqual(len(totals), 1)
        self.assertEqual(totals[0]["U"], 5)
        self.assertEqual(totals[0]["roles"]["reviewer"], 5)
        f.data["review_blocks"][0].update(isolation_ref=None, coverage={"isolation_ref":"shared activity"})
        totals = self.report()["account_usage"]
        self.assertEqual(totals[0]["U"], 5)
        self.assertIsNone(totals[0]["roles"]["reviewer"])
        f.data["attempts"][0].update(ended_at=None, coverage={"ended_at": "scorer still open"})
        f.data["review_blocks"][0].update(isolation_ref=f.ref, coverage={})
        self.assertIsNone(self.report()["account_usage"][0]["roles"]["reviewer"])

    def _real_pi_worker(self, ident, config="hyper-kimi", *, cohort="ordinary", case=None,
                        requested="kimi-k3.1-pro", creator_basis="convention"):
        f = self.fixture
        worker = f.worker(ident, config, cohort=cohort, case=case)
        worker["creator_models"] = [requested]
        worker["creator_evidence_ref"] = f.artifact(f"creator-{ident}.json", {
            "basis": creator_basis, "model_response_counts": {requested: 1}})
        session = f.add_session(worker)
        session.update(model_observed=None, effort_observed=None, coverage={
            "model_observed": "pi_requested_model is convention-only",
            "effort_observed": "providerThinkingLevel absent",
        })
        return worker, session

    def test_pi_requested_model_is_convention_identity_and_never_relabelled_observed(self):
        from obs.reports.hyper_trial import render
        f = self.fixture
        worker, _ = self._real_pi_worker("pi-ord")
        f.check(worker)
        f.ordinary_review(worker)
        native = json.dumps({"requestedModel": "kimi-k3.1-pro", "requestedThinkingLevel": "high"})

        def pi_convention_index(conn):
            conn.execute("UPDATE turns SET model=NULL, effort=NULL, native=? WHERE session_id='pi-ord'", (native,))

        report = self.report(calibration=False, edit_index=pi_convention_index)
        self.assertEqual(report["ordinary_reviews"][0]["decision"], "accepted")
        self.assertTrue(report["ordinary_reviews"][0]["review_eligible"])
        self.assertEqual(report["worker_routes"]["pi-ord"]["status"], "unknown")
        self.assertEqual(report["worker_routes"]["pi-ord"]["observed"], [
            {"model": "kimi-k3.1-pro", "model_basis": "convention", "effort": None}])
        self.assertIn("kimi-k3.1-pro [convention] at unknown", render(report))

        # Even if Pi effort were observed, a convention-only model never becomes as_assigned.
        def pi_convention_with_effort(conn):
            conn.execute("UPDATE turns SET model=NULL, effort='high', native=? WHERE session_id='pi-ord'", (native,))

        with_effort = self.report(calibration=False, edit_index=pi_convention_with_effort)
        self.assertEqual(with_effort["worker_routes"]["pi-ord"]["status"], "unknown")
        self.assertEqual(with_effort["worker_routes"]["pi-ord"]["observed"], [
            {"model": "kimi-k3.1-pro", "model_basis": "convention", "effort": "high"}])

        # Claiming basis=observed on convention-only Pi turns must fail verification.
        worker["creator_evidence_ref"] = f.artifact("creator-obs.json", {
            "basis": "observed", "model_response_counts": {"kimi-k3.1-pro": 1}})
        relabelled = self.report(calibration=False, edit_index=pi_convention_index)
        self.assertEqual(relabelled["ordinary_reviews"][0]["decision"], "unverified")
        self.assertIn("unbound worker creator identity", relabelled["ordinary_reviews"][0]["coverage"])

        # Observed responseModel (turns.model non-null) takes precedence over requestedModel.
        def pi_observed_response_model(conn):
            conn.execute("UPDATE turns SET model='kimi-k3.1-pro', effort=NULL, native=? WHERE session_id='pi-ord'",
                         (native,))

        observed_report = self.report(calibration=False, edit_index=pi_observed_response_model)
        self.assertEqual(observed_report["ordinary_reviews"][0]["decision"], "accepted")
        self.assertEqual(observed_report["worker_routes"]["pi-ord"]["observed"], [
            {"model": "kimi-k3.1-pro", "model_basis": "observed", "effort": None}])

    def test_pi_convention_drift_missing_conflicts_and_non_pi_unchanged(self):
        f = self.fixture
        drifted, _ = self._real_pi_worker("pi-drift", config="hyper-kimi", requested="glm-5.3")
        f.check(drifted)
        f.ordinary_review(drifted)
        missing, _ = self._real_pi_worker("pi-missing", config="hyper-kimi", requested="kimi-k3.1-pro")
        f.check(missing)
        f.ordinary_review(missing)
        codex = f.worker("codex-null", "codex", cohort="ordinary", case=None)
        f.add_session(codex)
        f.check(codex)
        f.ordinary_review(codex, model="claude-opus-5-5")

        def setup_rows(conn):
            conn.execute("UPDATE turns SET model=NULL, effort=NULL, native=? WHERE session_id='pi-drift'",
                         (json.dumps({"requestedModel": "glm-5.3"}),))
            conn.execute("UPDATE turns SET model=NULL, effort=NULL, native='{}' WHERE session_id='pi-missing'",)
            conn.execute("UPDATE turns SET model=NULL, native=? WHERE session_id='codex-null'",
                         (json.dumps({"requestedModel": "gpt-6.2-sol"}),))

        report = self.report(calibration=False, edit_index=setup_rows)
        by_id = {row["attempt_id"]: row for row in report["ordinary_reviews"]}
        self.assertEqual(report["worker_routes"]["pi-drift"]["status"], "drifted")
        self.assertEqual(report["worker_routes"]["pi-drift"]["observed"], [
            {"model": "glm-5.3", "model_basis": "convention", "effort": None}])
        self.assertEqual(by_id["pi-drift"]["decision"], "accepted")
        self.assertEqual(report["worker_routes"]["pi-missing"]["observed"], [
            {"model": None, "model_basis": None, "effort": None}])
        self.assertEqual(by_id["pi-missing"]["decision"], "unverified")
        self.assertEqual(report["worker_routes"]["codex-null"]["observed"], [
            {"model": None, "model_basis": None, "effort": "high"}])
        self.assertEqual(by_id["codex-null"]["decision"], "unverified")

        # Duplicate Pi response copies disagreeing on requestedModel must trigger response_conflicts.
        child = f.add_session(drifted, identity="pi-drift-copy")
        child.update(parent_session_id="pi-drift", model_observed=None, effort_observed=None, coverage={
            "model_observed": "convention", "effort_observed": "absent"})

        def conflict_requested(conn):
            setup_rows(conn)
            conn.execute("UPDATE turns SET response_id='pi-drift:response', model=NULL, effort=NULL, native=? "
                         "WHERE session_id='pi-drift-copy'", (json.dumps({"requestedModel": "kimi-k3.1-pro"}),))

        conflict_report = self.report(calibration=False, edit_index=conflict_requested)
        self.assertEqual(conflict_report["attempt_usage"]["pi-drift"]["response_conflicts"], 1)

        # Duplicate Pi copies where one is observed and the other is convention also conflict.
        def conflict_basis(conn):
            setup_rows(conn)
            conn.execute("UPDATE turns SET response_id='pi-drift:response', model='glm-5.3', effort=NULL, native=? "
                         "WHERE session_id='pi-drift-copy'", (json.dumps({"requestedModel": "glm-5.3"}),))

        basis_conflict = self.report(calibration=False, edit_index=conflict_basis)
        self.assertEqual(basis_conflict["attempt_usage"]["pi-drift"]["response_conflicts"], 1)

        # Malformed native JSON or blank requestedModel on Pi stays unknown without raising.
        for bad_native in ("not-json", json.dumps({"requestedModel": "  "})):
            with self.subTest(native=bad_native):
                def set_bad_native(conn, payload=bad_native):
                    setup_rows(conn)
                    conn.execute("UPDATE turns SET model=NULL, effort=NULL, native=? WHERE session_id='pi-missing'",
                                 (payload,))

                bad_report = self.report(calibration=False, edit_index=set_bad_native)
                self.assertEqual(bad_report["worker_routes"]["pi-missing"]["observed"], [
                    {"model": None, "model_basis": None, "effort": None}])

    def test_pi_ordinary_review_chain_convention_creator_and_observed_reviewer(self):
        f = self.fixture
        worker, session = self._real_pi_worker("pi-chain")
        f.check(worker)
        review = f.ordinary_review(worker, chain=True)
        full = review["members"][0]
        receipt = json.loads((f.root / full["review_ref"]["path"]).read_text())
        pi_creator = f.artifact("pi-earlier-creator.json", {
            **session, "basis": "convention", "model_requested": "kimi-k3.1-pro", "model_observed": None})
        full["review_ref"] = f.artifact("pi-full-receipt.json", {
            **receipt, "creator_evidence_refs": [pi_creator]})

        def pi_index(conn):
            conn.execute("UPDATE turns SET model=NULL, effort=NULL, native=? WHERE session_id='pi-chain'",
                         (json.dumps({"requestedModel": "kimi-k3.1-pro"}),))

        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "accepted")

        # Earlier Pi creator cannot claim observed on convention-only turns.
        obs_creator = f.artifact("pi-earlier-obs.json", {
            **session, "basis": "observed", "model_observed": "kimi-k3.1-pro"})
        full["review_ref"] = f.artifact("pi-full-receipt-obs.json", {
            **receipt, "creator_evidence_refs": [obs_creator]})
        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "unverified")

        # Earlier Pi creator cannot mix model_observed into basis=convention.
        mixed_creator = f.artifact("pi-earlier-mixed.json", {
            **session, "basis": "convention", "model_requested": "kimi-k3.1-pro", "model_observed": "kimi-k3.1-pro"})
        full["review_ref"] = f.artifact("pi-full-receipt-mixed.json", {
            **receipt, "creator_evidence_refs": [mixed_creator]})
        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "unverified")

        # Reviewer identity still requires observed evidence; convention is rejected for both identity and usage.
        full["review_ref"] = f.artifact("pi-full-receipt-ok.json", {
            **receipt, "creator_evidence_refs": [pi_creator]})
        rev_ev = json.loads((f.root / full["reviewer_evidence_ref"]["path"]).read_text())
        full["reviewer_evidence_ref"] = f.artifact("rev-convention.json", {
            **rev_ev, "basis": "convention", "model_requested": rev_ev["model_observed"], "model_observed": None})

        def pi_index_with_reviewer_usage(conn):
            pi_index(conn)
            for file_id, session_id in conn.execute("SELECT file_id, session_id FROM sessions WHERE harness='codex'"):
                conn.execute("INSERT INTO field_presence VALUES (?, 'codex', ?, '2026-11-20', "
                             "'applied:usage', 'input:output_tokens', 1, 1)", (file_id, session_id))

        rev_conv_report = self.report(calibration=False, edit_index=pi_index_with_reviewer_usage)
        self.assertEqual(rev_conv_report["ordinary_reviews"][0]["decision"], "unverified")
        # Member 0 (convention) must not contribute ordinary review usage; only member 1 (observed) contributes 10.
        rev_components = [c for c in rev_conv_report["workflow_allowance"][0]["components"] if c["role"] == "reviewer"]
        unattributed = next(c for c in rev_components if c["account_id"] is None)
        self.assertEqual(unattributed["usage"]["output_tokens"], {"value": None, "coverage": "incomplete"})
        attributed = next(c for c in rev_components if c["account_id"] == "codex-account")
        self.assertEqual(attributed["usage"]["output_tokens"], {"value": 10, "coverage": "measured"})

        # Non-JSON / non-dict evidence in creator_evidence_refs stays unverified instead of crashing.
        full["reviewer_evidence_ref"] = f.artifact("rev-observed-restored.json", rev_ev)
        full["review_ref"] = f.artifact("pi-full-receipt-nondict.json", {
            **receipt, "creator_evidence_refs": [f.ref]})
        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "unverified")

        # Mismatched model_requested on an earlier Pi convention creator stays unverified.
        wrong_model_creator = f.artifact("pi-earlier-wrong-model.json", {
            **session, "basis": "convention", "model_requested": "glm-5.3", "model_observed": None})
        full["review_ref"] = f.artifact("pi-full-receipt-wrong-model.json", {
            **receipt, "creator_evidence_refs": [wrong_model_creator]})
        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "unverified")

        # Non-Pi earlier creator in a chain cannot use basis=convention either.
        codex_conv = f.artifact("codex-earlier-conv.json", {
            **rev_ev, "basis": "convention", "model_requested": rev_ev["model_observed"], "model_observed": None})
        full["review_ref"] = f.artifact("pi-full-receipt-codex-conv.json", {
            **receipt, "creator_evidence_refs": [codex_conv]})
        self.assertEqual(self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"][0]["decision"],
                         "unverified")

        # A non-Pi worker's chain cannot accept a convention-basis Pi earlier-revision creator entry.
        codex_worker = f.worker("codex-chain", "codex", cohort="ordinary", case=None)
        f.add_session(codex_worker)
        f.check(codex_worker)
        codex_review = f.ordinary_review(codex_worker, model="claude-opus-5-5", chain=True)
        codex_full = codex_review["members"][0]
        codex_receipt = json.loads((f.root / codex_full["review_ref"]["path"]).read_text())
        codex_full["review_ref"] = f.artifact("codex-full-receipt-pi-conv.json", {
            **codex_receipt, "creator_evidence_refs": [pi_creator]})
        by_id = {row["attempt_id"]: row for row in self.report(calibration=False, edit_index=pi_index)["ordinary_reviews"]}
        self.assertEqual(by_id["codex-chain"]["decision"], "unverified")

    def test_pi_controlled_attempt_with_convention_creator_and_observed_judges(self):
        f = self.fixture
        worker, _ = self._real_pi_worker("pi-ctrl", config="hyper-kimi", cohort="primary", case="i01")
        for seat in f.cases["review_pairs"]["i01"]["hyper-kimi"]:
            f.judgment(worker, seat)
        f.check(worker)

        def pi_index(conn):
            conn.execute("UPDATE turns SET model=NULL, effort=NULL, native=? WHERE session_id='pi-ctrl'",
                         (json.dumps({"requestedModel": "kimi-k3.1-pro"}),))

        report = self.report(edit_index=pi_index)
        self.assertEqual(report["controlled_reviews"][0]["decision"], "accepted")
        self.assertEqual(report["worker_routes"]["pi-ctrl"]["status"], "unknown")
        self.assertEqual(report["worker_routes"]["pi-ctrl"]["observed"], [
            {"model": "kimi-k3.1-pro", "model_basis": "convention", "effort": None}])
        case = next(row for row in report["paired_cases"] if row["case_id"] == "i01")
        self.assertIsNone(case["configurations"]["hyper-kimi"]["first"])

        worker["creator_evidence_ref"] = f.artifact("ctrl-obs.json", {
            "basis": "observed", "model_response_counts": {"kimi-k3.1-pro": 1}})
        self.assertEqual(self.report(edit_index=pi_index)["controlled_reviews"][0]["decision"], "unverified")

    def test_pi_per_turn_usage_and_other_harnesses_per_day_presence(self):
        f = self.fixture
        pi_worker, _ = self._real_pi_worker("pi-usage")
        codex_worker = f.worker("codex-usage", "codex", cohort="ordinary", case=None)
        f.add_session(codex_worker)
        native = json.dumps({"requestedModel": "kimi-k3.1-pro"})

        def seed_turns(conn):
            fid, at_ms = conn.execute("SELECT file_id, at_ms FROM turns WHERE session_id='pi-usage'").fetchone()
            conn.execute("DELETE FROM turns WHERE session_id='pi-usage'")
            conn.executemany(
                "INSERT INTO turns VALUES (?, 'pi', 'pi-usage', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, NULL, 0, 10, 5, ?, NULL)",
                [
                    (fid, "pi-usage:t1", 1, at_ms, 1000, 400, 5, 600, 50, 2, native),
                    (fid, "pi-usage:t2", 2, at_ms + 1000, 2000, 0, 5, 2000, 80, 2, native),
                    (fid, "pi-usage:t3", 3, at_ms + 2000, 0, 0, 0, 0, 0, 0, native),
                ],
            )
            cfid, cat_ms = conn.execute("SELECT file_id, at_ms FROM turns WHERE session_id='codex-usage'").fetchone()
            conn.execute("DELETE FROM turns WHERE session_id='codex-usage'")
            conn.executemany(
                "INSERT INTO turns VALUES (?, 'codex', 'codex-usage', ?, ?, ?, 'gpt-6.2-sol', ?, ?, ?, ?, ?, ?, "
                "NULL, 0, 10, 5, '{}', 'high')",
                [
                    (cfid, "codex-usage:t1", 1, cat_ms, 100, 0, 0, 100, 10, 0),
                    (cfid, "codex-usage:t2", 2, cat_ms + 1000, 200, 0, 0, 200, 0, 0),
                ],
            )
            conn.executemany(
                "INSERT INTO field_presence VALUES (?, 'codex', 'codex-usage', '2026-11-20', 'applied:usage', ?, ?, ?)",
                [
                    (cfid, "input:cached_input_tokens", 2, 2),
                    (cfid, "input:output_tokens", 2, 1),
                ],
            )

        report = self.report(calibration=False, edit_index=seed_turns)
        pi_u = report["attempt_usage"]["pi-usage"]
        self.assertEqual(pi_u["context_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 3000})
        self.assertEqual(pi_u["uncached_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 2600})
        self.assertEqual(pi_u["output_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 130})
        self.assertEqual(pi_u["cached_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 400})
        self.assertEqual(pi_u["cache_write_tokens"], {"value": None, "coverage": "declared_absent"})
        self.assertEqual(pi_u["thinking_tokens"], {"value": None, "coverage": "declared_absent"})

        # Non-Pi harnesses keep the per-day field_presence rule (measured zero and no per-turn lower_bound).
        codex_u = report["attempt_usage"]["codex-usage"]
        self.assertEqual(codex_u["cached_tokens"], {"value": 0, "coverage": "measured"})
        self.assertEqual(codex_u["output_tokens"], {"value": None, "coverage": "incomplete"})

        # Without the zero-counter error turn, context/uncached/output are measured; cached keeps its lower_bound.
        def without_error_turn(conn):
            seed_turns(conn)
            conn.execute("DELETE FROM turns WHERE response_id='pi-usage:t3'")

        clean_u = self.report(calibration=False, edit_index=without_error_turn)["attempt_usage"]["pi-usage"]
        self.assertEqual(clean_u["context_tokens"], {"value": 3000, "coverage": "measured"})
        self.assertEqual(clean_u["uncached_tokens"], {"value": 2600, "coverage": "measured"})
        self.assertEqual(clean_u["output_tokens"], {"value": 130, "coverage": "measured"})
        self.assertEqual(clean_u["cached_tokens"], {"value": None, "coverage": "incomplete", "lower_bound": 400})

        # All-zero cached_tokens leaves incomplete with no lower_bound.
        def all_zero_cache(conn):
            without_error_turn(conn)
            conn.execute("UPDATE turns SET cached_tokens=0 WHERE session_id='pi-usage'")

        zero_u = self.report(calibration=False, edit_index=all_zero_cache)["attempt_usage"]["pi-usage"]
        self.assertEqual(zero_u["cached_tokens"], {"value": None, "coverage": "incomplete"})

        # File-level guards still leave positive Pi counters unknown, while declared_absent remains declared_absent.
        for label, sql in (
            ("partial_tail", "UPDATE files SET partial_tail=1 WHERE harness='pi'"),
            ("malformed_lines", "UPDATE files SET malformed_lines=1 WHERE harness='pi'"),
            ("usage_source_none", "UPDATE files SET usage_source='none' WHERE harness='pi'"),
        ):
            with self.subTest(guard=label):
                def apply_guard(conn, stmt=sql):
                    without_error_turn(conn)
                    conn.execute(stmt)

                guarded = self.report(calibration=False, edit_index=apply_guard)["attempt_usage"]["pi-usage"]
                self.assertEqual(guarded["context_tokens"], {"value": None, "coverage": "incomplete"})
                self.assertEqual(guarded["thinking_tokens"], {"value": None, "coverage": "declared_absent"})
