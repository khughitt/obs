import json
import unittest

from obs.evidence import review_text as rt

CODEX_REVIEW = """I'd revise the spec before implementation.

1. **[P1] Receiving a review does not establish authorship.** [D4, line 76](/w/.worktrees/x/docs/specs/2026-09-28-a-design.md:76) ...
2. **[P2] "Important" is incorrectly classified.** ...
- P2 — uid fixture portability
"""


class Findings(unittest.TestCase):
    def test_labels_rubric_verdict_and_path(self):
        found = rt.classify(CODEX_REVIEW)
        self.assertEqual((found["form"], found["verdict"], found["artifact"], found["rubric"]),
                         ("findings", "revise", "spec", "p-scale"))
        self.assertEqual(json.loads(found["labels"]), {"P1": 1, "P2": 2})
        self.assertEqual(found["artifact_path"], "docs/specs/2026-09-28-a-design.md")
        self.assertEqual(found["extractor"], "review-v1")

    def test_paste_wrapper_is_transparent(self):
        wrapped = '<pasted_content id="4250">\n' + CODEX_REVIEW + '</pasted_content id="4250">\n'
        self.assertEqual(json.loads(rt.classify(wrapped)["labels"]), {"P1": 1, "P2": 2})

    def test_acceptance_with_remaining_findings(self):
        found = rt.classify("Approved. One optional polish item:\n- P3 — rename the helper")
        self.assertEqual((found["verdict"], json.loads(found["labels"])), ("accept", {"P3": 1}))

    def test_findings_without_statement_are_unknown(self):
        self.assertEqual(rt.classify("- **P1 — x is wrong**\n- **P2 — y**")["verdict"], "unknown")

    def test_mixed_rubrics(self):
        self.assertEqual(rt.classify("**[P1] a** and **Important: b**")["rubric"], "mixed")
        self.assertIsNone(rt.rank("Important", "mixed"))
        self.assertEqual(rt.rank("Important", "superpowers"), 2)
        self.assertEqual(rt.rank("P2", "p-scale"), 2)

    def test_plain_turn_without_pending_is_not_a_review(self):
        self.assertIsNone(rt.classify("How are things progressing?"))

    def test_unknown_label_rubric(self):
        self.assertEqual(rt.rubric_of({"Nit": 2}), "unknown")
        self.assertEqual(rt.rubric_of({"P1": 1, "Nit": 1}), "mixed")
        self.assertIsNone(rt.rank("Nit", "unknown"))


class Requests(unittest.TestCase):
    def test_request_kinds(self):
        self.assertEqual(rt.review_request("Spec written and committed to docs/specs/a.md. Please review it and "
                                           "let me know before I write the implementation plan."), "spec")
        self.assertEqual(rt.review_request("`lit-19322c` is parked awaiting your approval; on it I'll go to writing-plans."),
                         "spec")
        self.assertEqual(rt.review_request("Parked `--waiting-on user --reason review`. On approval I'd execute "
                                           "inline with the executing-plans skill."), "plan")
        self.assertEqual(rt.review_request("`obs-bc2bf8` is parked for your review. Once you approve, I'll close "
                                           "obs-732036 and finish the branch."), "impl")
        self.assertEqual(rt.review_request("Implementation complete. What would you like to do?\n\n"
                                           "1. Merge back to main locally\n2. Push and create a Pull Request"),
                         "finish")
        self.assertIsNone(rt.review_request("Task 5 is running now; Tasks 6–8 remain queued."))


class Pending(unittest.TestCase):
    def test_short_acceptance_after_a_request(self):
        found = rt.classify("Looks good! Let's create the implementation plan.", pending="spec")
        self.assertEqual((found["form"], found["verdict"], found["artifact"]), ("pending", "accept", "spec"))

    def test_finishing_choice_is_an_implementation_acceptance(self):
        found = rt.classify("1", pending="finish")
        self.assertEqual((found["verdict"], found["artifact"]), ("accept", "impl"))

    def test_turn_after_a_request_without_wording_is_unknown(self):
        self.assertEqual(rt.classify("Where are the scratch copies?", pending="impl")["verdict"], "unknown")

    def test_open_revise_needs_wording(self):
        self.assertIsNone(rt.classify("Did the test run finish?", open_revise=["plan"]))
        found = rt.classify("Both corrections are verified; the plan is ready for execution.", open_revise=["plan"])
        self.assertEqual((found["verdict"], found["artifact"]), ("accept", "plan"))

    def test_session_state_round_trip(self):
        session = {}
        rt.on_assistant_text(session, "Please review the spec before I write the implementation plan.")
        first = rt.on_human_turn(session, "I'd revise this before implementation planning:\n1. **[P1] x**")
        self.assertEqual((first["verdict"], session["_open_revise"]), ("revise", ["spec"]))
        self.assertNotIn("_review_pending", session)
        second = rt.on_human_turn(session, "No blocking findings; the spec is ready for implementation planning.")
        self.assertEqual((second["verdict"], second["artifact"], session["_open_revise"]), ("accept", "spec", []))
