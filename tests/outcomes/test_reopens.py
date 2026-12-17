import unittest

from obs.outcomes._reopens import in_window, task_outcome


def e(at, kind, state=None, detail=None):
    return {"at_ms": at, "kind": kind, "state": state, "detail": detail}


GATE = ("tree:" + "a" * 40 + " — checks: ok; review: important addressed x, minor deferred y; "
        "reviewer: codex/x")

# First two details: flows flow/gate-notes.jsonl at 3b79ed0c6f250d2052f969bd7da44c1c31d989eb.
RECOVERIES = (
    "— reopened: commit 0123abc landed tree:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb, "
    "verified tree:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "— reopened: verified gate recorded commit f5eaf94 instead of the required content fingerprint; "
    "landed tree is 0983566083ae3876e8206a597acec00231360aad",
    "— reopened: commit failed: hook",
)


COVERED = ("tree:" + "a" * 40 + " — checks: just test-one x 3 passed; review: covered by flows-0a0b0c impl 2 "
           "sha256:" + "b" * 64 + "; reviewer: none")


class Reopens(unittest.TestCase):
    def test_reopen_after_done_and_commit_recovery_exclusion(self):
        for detail in RECOVERIES:
            with self.subTest(detail=detail):
                found = task_outcome([e(1, "start"), e(2, "gate", "verified", GATE), e(3, "close", "done"),
                                      e(4, "resume"), e(5, "gate", "implementing", detail),
                                      e(6, "close", "done"), e(7, "resume"), e(8, "close", "done")])
                self.assertEqual(found["first_close_ms"], 3)
                self.assertEqual(found["reopens"], [{"close_ms": 3, "reopen_ms": 4, "excluded": True},
                                                    {"close_ms": 6, "reopen_ms": 7, "excluded": False}])
                self.assertEqual(in_window(found, 3), {"reopened": False, "excluded": 1})
                self.assertEqual(in_window(found, 10), {"reopened": True, "excluded": 1})
                self.assertEqual(in_window(found, 0), {"reopened": False, "excluded": 0})
                self.assertEqual(found["dispositions"], {"important_addressed": 1, "important_deferred": 0,
                                                         "minor_addressed": 0, "minor_deferred": 1})

    def test_only_an_implementing_recovery_gate_excludes_a_reopen(self):
        for kind, state, detail in (
                ("gate", "implementing", None),
                ("gate", "implementing", "— reopened: fix a regression"),
                ("gate", "implementing", "— reopened: verified gate recorded commitment"),
                ("gate", "verified", RECOVERIES[1]),
                ("note", None, RECOVERIES[1])):
            with self.subTest(kind=kind, state=state, detail=detail):
                found = task_outcome([e(1, "close", "done"), e(2, "resume"),
                                      e(2, kind, state, detail), e(2, "close", "done")])
                self.assertEqual(in_window(found, 30), {"reopened": True, "excluded": 0})

    def test_one_window_from_the_first_close(self):
        day = 86_400_000
        found = task_outcome([e(0, "start"), e(day, "close", "done"), e(50 * day, "start"),
                              e(51 * day, "close", "done"), e(52 * day, "start")])
        self.assertEqual(in_window(found, 30 * day), {"reopened": False, "excluded": 0})
        found = task_outcome([e(0, "start"), e(day, "close", "done"), e(10 * day, "start")])
        self.assertEqual(in_window(found, 30 * day), {"reopened": True, "excluded": 0})

    def test_drops_and_recurring_are_not_eligible(self):
        found = task_outcome([e(1, "start"), e(2, "close", "dropped"), e(3, "start"),
                              e(4, "close", "recurring"), e(5, "start")])
        self.assertEqual((found["first_close_ms"], found["reopens"]), (None, []))

    def test_a_reopen_lasts_until_the_next_close_of_any_kind(self):
        found = task_outcome([e(1, "close", "done"), e(2, "start"), e(3, "close", "dropped"), e(4, "start"),
                              e(5, "gate", "implementing", "— reopened: commit failed: hook"),
                              e(6, "close", "done")])
        self.assertEqual(found["reopens"], [{"close_ms": 1, "reopen_ms": 2, "excluded": False},
                                            {"close_ms": 1, "reopen_ms": 4, "excluded": True}])

    def test_a_verified_gate_whose_review_does_not_parse_is_counted_unparsed(self):
        found = task_outcome([e(1, "start"), e(2, "gate", "verified", "tree:" + "a" * 40
                                                 + " — checks: ok; review: P1 fixed; reviewer: codex/x"),
                              e(3, "close", "done")])
        self.assertEqual(found["dispositions"], "unparsed")

    def test_a_verified_gate_whose_review_is_deferred_is_its_own_state(self):
        deferred = ("tree:" + "a" * 40 + " — checks: just test-one tests 3 passed; "
                    "review: deferred to flows-0a0b0c; reviewer: none")
        found = task_outcome([e(1, "start"), e(2, "gate", "verified", deferred), e(3, "close", "done")])
        self.assertEqual(found["dispositions"], "review_deferred")

    def test_m7_reads_a_deferral_by_flows_grammar_exactly(self):
        # Texts: flows flow/gate-notes.jsonl at d007f9bf696ba1995247257b1d7755140645c2c6 (its
        # deferral lines, verbatim), then flows' parser rules (bin/flow-state _parse_verdict and
        # _parse_fields): fields checks, review and reviewer each once and non-empty, a tree
        # token of 40 lowercase hex, exactly `deferred to <task-id>`, reviewer exactly `none`.
        # Only the note flows accepts as a deferral is review_deferred; the rest are unparsed.
        tree = "tree:" + "a" * 40
        corpus = [
            ("gate: verified " + tree + " — checks: just test-one bin 12 passed; review: deferred to fl-0a0b0c; "
             "reviewer: none", "review_deferred"),
            ("gate: verified " + tree + " — checks: x; review: deferred to the parent; reviewer: none", "unparsed"),
            ("gate: verified " + tree + " — checks: x; review: deferred to fl-0a0b0c; reviewer: codex/gpt-6.1-sol",
             "unparsed"),
            ("gate: verified " + tree + " — checks: x; review: deferred to  fl-0a0b0c; reviewer: none", "unparsed"),
            ("gate: verified " + tree + " — checks: x; review: deferred to fl-0a0b0c; reviewer: none session:codex:abc",
             "unparsed"),
        ]
        rules = [
            (tree + " - checks: x; review: deferred to fl-0a0b0c; reviewer: none", "review_deferred"),
            (tree + " checks: x; review: deferred to fl-0a0b0c; reviewer: none", "review_deferred"),
            (tree + " — checks: x; review: deferred to fl-0a0b0c; reviewer: none; review: none", "unparsed"),
            (tree + " — checks: x; review: deferred  to fl-0a0b0c; reviewer: none", "unparsed"),
            (tree + " — checks: x; review: deferred to 1a-0a0b0c; reviewer: none", "unparsed"),
            (tree + " — checks: x; review: deferred to fl-0a0b0c,; reviewer: none", "unparsed"),
            (tree + " — review: deferred to fl-0a0b0c; reviewer: none", "unparsed"),
            (tree + " — checks: ; review: deferred to fl-0a0b0c; reviewer: none", "unparsed"),
            (tree + " — checks: x; review: deferred to fl-0a0b0c; reviewer: none; reviewer: none", "unparsed"),
            (tree + " — checks: x; review: deferred to fl-0a0b0c; reviewer: none; note: y", "unparsed"),
            ("tree:abc — checks: x; review: deferred to fl-0a0b0c; reviewer: none", "unparsed"),
        ]
        cases = [(text.removeprefix("gate: verified "), state) for text, state in corpus] + rules
        for detail, state in cases:
            with self.subTest(detail=detail):
                found = task_outcome([e(1, "start"), e(2, "gate", "verified", detail), e(3, "close", "done")])
                self.assertEqual(found["dispositions"], state)

    def test_coverage_is_its_own_state_and_a_malformed_one_is_unparsed(self):
        tree = "tree:" + "a" * 40
        for detail, state in (
                (COVERED, "review_covered"),
                (COVERED.removeprefix(tree + " "), "unparsed"),
                (f"checks: ran {tree}; " + COVERED.split("; ", 1)[1], "unparsed"),
                (COVERED.replace("reviewer: none", "reviewer: codex/x"), "unparsed")):
            with self.subTest(detail=detail):
                found = task_outcome([e(1, "start"), e(2, "gate", "verified", detail), e(3, "close", "done")])
                self.assertEqual(found["dispositions"], state)

    def test_replacing_a_covered_gate_after_close_is_a_reopen_and_keeps_the_first_close(self):
        """A superseded primary review makes the consumer verify again: rework for M6, inside the
        window to its last millisecond, unless flow's own commit recovery says otherwise."""
        window = 30 * 86_400_000
        for detail, at, expected in (
                ("— reopened: primary review superseded by round 2", window, {"reopened": True, "excluded": 0}),
                ("— reopened: primary review superseded by round 2", window + 1, {"reopened": False, "excluded": 0}),
                (RECOVERIES[0], window, {"reopened": False, "excluded": 1})):
            with self.subTest(detail=detail, at=at):
                found = task_outcome([e(-2, "start"), e(-1, "gate", "verified", COVERED), e(0, "close", "done"),
                                      e(at, "start"), e(at, "gate", "implementing", detail),
                                      e(at + 1, "gate", "verified", GATE), e(at + 2, "close", "done")])
                self.assertEqual(in_window(found, window), expected)
                self.assertEqual((found["first_close_ms"], found["dispositions"]), (0, "review_covered"))

    def test_a_verified_gate_without_a_review_field_has_no_verdict(self):
        for detail in (None, "— checks: preview: ok", "tree:" + "a" * 40, "tree:" + "a" * 40 + " — checks: ok; reviewer: codex/x"):
            found = task_outcome([e(1, "gate", "verified", detail), e(2, "close", "done")])
            self.assertEqual(found["dispositions"], "no_verdict", detail)

    def test_historical_dispositions_need_only_the_review_field(self):
        detail = "tree:" + "a" * 40 + " — review: minor addressed wording"
        found = task_outcome([e(1, "gate", "verified", detail), e(2, "close", "done")])
        self.assertEqual(found["dispositions"]["minor_addressed"], 1)

    def test_an_ambiguous_close_is_not_eligible(self):
        found = task_outcome([e(1, "start"), e(2, "close", None, "ambiguous"), e(3, "start")])
        self.assertEqual((found["first_close_ms"], found["reopens"]), (None, []))

    def test_a_verified_gate_after_the_first_close_is_not_its_disposition(self):
        found = task_outcome([e(1, "start"), e(2, "close", "done"), e(3, "start"),
                              e(4, "gate", "verified", GATE), e(5, "close", "done")])
        self.assertIsNone(found["dispositions"])

    def test_a_recovery_note_after_the_next_close_does_not_exclude(self):
        for detail in RECOVERIES:
            for close in ("done", "dropped", "recurring"):
                with self.subTest(detail=detail, close=close):
                    found = task_outcome([e(1, "close", "done"), e(2, "start"), e(3, "close", close),
                                          e(3, "gate", "implementing", detail)])
                    self.assertEqual(found["reopens"], [{"close_ms": 1, "reopen_ms": 2, "excluded": False}])


if __name__ == "__main__":
    unittest.main()
