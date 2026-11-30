"""obs-93f14d: three synthetic cases, three experimental arms; no production rule.

Run checks with just test-one test_ledger_attribution. Export the full evidence with:
PYTHONPATH=tests python3 -c 'import json,test_ledger_attribution as p; print(json.dumps(p.matrix(),indent=2))'
"""

import unittest
from contextlib import contextmanager
from unittest.mock import patch

from obs.evidence import authorship
from obs.work import claims
from evidence.test_authorship import W, factors_of, session, shell, write

ARMS = ("current", "excluded", "demoted")
CASES = ("sibling-report", "shell-producer-report", "observed-writer")
SPEC = ".superpowers/sdd/run/design.md"
PLAN = ".superpowers/sdd/run/plan.md"
REPORT = ".superpowers/sdd/run/task-report.md"
OWN = frozenset({SPEC, PLAN})
FACTORS = ("harness", "model", "effort", "skill:tdd")


@contextmanager
def candidate(arm):
    if arm == "current":
        yield
        return
    if arm not in ("excluded", "demoted"):
        raise ValueError(arm)
    implementation, participants = authorship.implementation, authorship._participants

    def without_metadata(item, own):
        # Only the fixture's known report is metadata; this is no general path classifier.
        return implementation(item, own) and item["rel"] != REPORT

    def demoted(kind, task_id, interval, artifact_path, roots, claimants, sessions, writes,
                shells, holding, written, own):
        args = (kind, task_id, interval, artifact_path, roots, claimants, sessions)
        found = participants(*args, writes, shells, holding, written, own)
        if kind == "impl":
            # Reuse the same scope/claim/own-path checks; reports no longer stop shell fallback.
            with patch.object(authorship, "implementation", implementation):
                ledger = participants(*args, [w for w in writes if w["rel"] == REPORT], [],
                                      holding, {**written, "authors": []}, own)
            found = {**{key: "possible_writer" for key in ledger}, **found}
        return found

    with patch.object(authorship, "implementation", without_metadata):
        if arm == "demoted":
            with patch.object(authorship, "_participants", demoted):
                yield
        else:
            yield


def fixture(case):
    sessions = {"controller": session("controller", model="controller-model"),
                "producer": session("producer", model="producer-model", effort="low", tdd=True)}
    writes = [write("controller", SPEC, at=10), write("controller", PLAN, at=20)]
    shells = [shell("controller", False), shell("producer", False)]
    tasks = ["demo-000001"]
    if case == "sibling-report":
        sessions["sibling"] = session("sibling", model="sibling-model", effort=None)
        writes.append(write("sibling", REPORT))
        tasks.append("demo-000002")
    elif case == "shell-producer-report":
        sessions["peer"] = session("peer", model="peer-model")
        writes += [write("producer", REPORT), write("peer", "src/peer.py")]
    elif case == "observed-writer":
        sessions["reviewer"] = session("reviewer", model="reviewer-model")
        writes.append(write("producer", "src/code.py"))
        shells.append(shell("reviewer", False))
    else:
        raise ValueError(case)
    events = [{"task_id": task, "kind": "start", "session_key": "controller", "at_ms": 0}
              for task in tasks]
    holding = claims.Holding(claims.windows(events, [], lambda key: 100),
                             {key: "controller" for key in sessions if key != "controller"})
    return sessions, writes, shells, holding


def evaluate(case, arm, kind="impl", path=None):
    sessions, writes, shells, holding = fixture(case)
    args = (kind, "demo-000001", (0, 100), path, {W},
            holding.claimants("demo-000001", 0, 100), sessions, writes, shells,
            holding.holding, factors_of, ("tdd",))
    with candidate(arm):
        written = authorship.attribute(*args, own=OWN)
        return {"writes": written, "claims": authorship.claimed(*args, written, own=OWN)}


def matrix():
    return {case: {arm: evaluate(case, arm) for arm in ARMS} for case in CASES}


class LedgerAttribution(unittest.TestCase):
    def check_credit(self, result, participants, claim_states, claim_values, write_states, cross):
        credit, written = result["claims"], result["writes"]
        self.assertEqual(credit["participants"],
                         [{"session": key, "evidence": evidence, "claimant": True}
                          for key, evidence in participants])
        self.assertEqual(credit["factors"],
                         {key: {"state": state, "values": values}
                          for key, state, values in zip(FACTORS, claim_states, claim_values)})
        self.assertEqual([written["factors"][key]["state"] for key in FACTORS], write_states)
        self.assertEqual(credit["cross"], dict(zip(FACTORS, cross)))

    def test_sibling_report_cannot_establish_shell_authorship(self):
        _, _, _, holding = fixture("sibling-report")
        for key in ("controller", "producer", "sibling"):
            self.assertEqual(holding.holding(key, 50), frozenset({"demo-000001", "demo-000002"}))
        rows = {
            "current": ([("sibling", "write")],
                        ["attributed", "attributed", "unknown", "attributed"],
                        [["claude-code"], ["sibling-model"], [], [False]],
                        ["write_unavailable", "write_unavailable", "claim_unavailable", "write_unavailable"]),
            "excluded": ([("controller", "possible_writer"), ("producer", "possible_writer")],
                         ["several"] * 4,
                         [["claude-code"], ["controller-model", "producer-model"], ["high", "low"], [False, True]],
                         ["claim_unavailable"] * 4),
            "demoted": ([("controller", "possible_writer"), ("producer", "possible_writer"),
                         ("sibling", "possible_writer")], ["several"] * 4,
                        [["claude-code"], ["controller-model", "producer-model", "sibling-model"],
                         ["high", "low", None], [False, True]], ["claim_unavailable"] * 4),
        }
        for arm, (people, states, values, cross) in rows.items():
            with self.subTest(arm=arm):
                result = evaluate("sibling-report", arm)
                self.check_credit(result, people, states, values, ["unknown"] * 4, cross)
                self.assertEqual(result["writes"]["unresolved"], 1 if arm == "current" else 0)

    def test_exclusion_can_hide_shell_producer_beside_code_writer(self):
        rows = {
            "current": ([("peer", "write"), ("producer", "write")], ["several"] * 4,
                        [["claude-code"], ["peer-model", "producer-model"], ["high", "low"], [False, True]],
                        ["attributed", "mixed", "mixed", "mixed"], ["claim_unavailable"] * 4),
            "excluded": ([("peer", "write")], ["attributed"] * 4,
                         [["claude-code"], ["peer-model"], ["high"], [False]],
                         ["attributed", "incomplete", "incomplete", "incomplete"],
                         ["agree", "write_unavailable", "write_unavailable", "write_unavailable"]),
            "demoted": ([("peer", "write"), ("producer", "possible_writer")], ["several"] * 4,
                        [["claude-code"], ["peer-model", "producer-model"], ["high", "low"], [False, True]],
                        ["attributed", "incomplete", "incomplete", "incomplete"], ["claim_unavailable"] * 4),
        }
        for arm, (people, states, values, write_states, cross) in rows.items():
            with self.subTest(arm=arm):
                self.check_credit(evaluate("shell-producer-report", arm), people, states, values, write_states, cross)

    def test_observed_writer_still_excludes_tests_and_own_artifacts(self):
        for arm in ARMS:
            with self.subTest(arm=arm):
                self.check_credit(evaluate("observed-writer", arm), [("producer", "write")],
                                  ["attributed"] * 4,
                                  [["claude-code"], ["producer-model"], ["low"], [True]],
                                  ["attributed", "incomplete", "incomplete", "incomplete"],
                                  ["agree", "write_unavailable", "write_unavailable", "write_unavailable"])

    def test_spec_and_plan_under_the_ledger_directory_are_still_artifacts(self):
        for kind, path in (("spec", SPEC), ("plan", PLAN)):
            for arm in ARMS:
                with self.subTest(kind=kind, arm=arm):
                    result = evaluate("observed-writer", arm, kind, path)
                    self.assertEqual(result["writes"]["authors"], ["controller"])
                    self.assertEqual(result["claims"]["participants"],
                                     [{"session": "controller", "evidence": "write", "claimant": True}])
