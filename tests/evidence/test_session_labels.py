import unittest

from obs.evidence import session_labels as sl


class Intent(unittest.TestCase):
    def test_workflow_openings_and_their_variants(self):
        cases = {
            "Let's take obs-b2cedd": "take",
            "Let's tackle obs-b2cedd": "take",
            "Let take mm30-b2a789": "take",
            "Let's see if we can close out ops-fc74f7": "take",
            "Pleaes review the plan at docs/plans/x.md": "review",
            "rview the spec": "review",
            "Let's review the design": "review",
            "Let's scope obs-b2cedd": "scope",
            "What should we tackle next?": "next",
            "Let's execute docs/plans/x.md": "execute",
            "pair on obs-b2cedd, lead": "pair",
            "Follow /x/skills/pair/SKILL.md: pair on obs-b2cedd, reviewer": "pair",
            "You are the fresh independent reviewer for round 2.": "brief",
            "Drops approved": "reply",
            "obs-5f6419: agree with your recommendations.": "reply",
            "obs-5f6419 is done and merged into main": "relayed-status",
            "**band-db9a19 is parked for your review.** I recommend approving": "relayed-status",
            "Host will be quiet for the next 8 hours": "quiet-window",
            "Task idea: label sessions": "idea",
            "How can I deploy the app locally?": "question",
            "Whose abusing the CPU?": "question",
            "The statusline is minimal.": "other",
        }
        for text, label in cases.items():
            with self.subTest(text=text):
                self.assertEqual(sl.intent_of(text, "/w/obs"), label)

    def test_paste_wrapper_and_curly_apostrophe_are_transparent(self):
        self.assertEqual(sl.intent_of('<pasted_content id="1">\nLet’s take obs-b2cedd</pasted_content id="1">',
                                      "/w/obs"), "take")

    def test_probes_are_tests_by_cwd_or_prompt_shape(self):
        self.assertEqual(sl.intent_of("Let's take obs-b2cedd", "/tmp/x"), "test")
        self.assertEqual(sl.intent_of("Reply with the single word ok", "/w/obs"), "test")
        self.assertEqual(sl.intent_of("", "/tmp/x", "/scope"), "test")

    def test_commands(self):
        self.assertEqual(sl.intent_of("obs-b2cedd", "/w/obs", "/scope"), "scope")
        self.assertEqual(sl.intent_of("", "/w/obs", "/curate"), "other-skill")


class Opening(unittest.TestCase):
    def test_configuration_commands_leave_the_opening_open(self):
        session = {"intent": None}
        sl.on_command(session, "<command-name>/clear</command-name><command-args></command-args>", "/w")
        sl.on_command(session, "<command-name>/model</command-name><command-args>opus</command-args>", "/w")
        self.assertIsNone(session.get("intent"))
        sl.on_human_turn(session, "Let's take obs-b2cedd", "/w")
        self.assertEqual(session["intent"], "take")

    def test_a_command_record_is_the_opening_and_later_turns_do_not_relabel_it(self):
        session = {"intent": None}
        sl.on_command(session, "<command-message>scope</command-message>\n<command-name>/scope</command-name>", "/w")
        sl.on_human_turn(session, "Drops approved", "/w")
        self.assertEqual(session["intent"], "scope")

    def test_typed_commands_count_like_command_records(self):
        session = {"intent": None}
        sl.on_human_turn(session, "/clear", "/w")
        self.assertIsNone(session.get("intent"))
        sl.on_human_turn(session, "$scope obs-b2cedd", "/w")
        self.assertEqual(session["intent"], "scope")

    def test_a_path_or_variable_is_not_a_command(self):
        for text in ("/mnt/ssd/x is broken", "$HOME is unset"):
            with self.subTest(text=text):
                session = {"intent": None}
                sl.on_human_turn(session, text, "/w")
                self.assertEqual(session["intent"], "other")

    def test_a_configuration_command_typed_ahead_of_the_prompt_is_skipped(self):
        session = {"intent": None}
        sl.on_human_turn(session, "/clear\nLet's take obs-b2cedd", "/w")
        self.assertEqual(session["intent"], "take")
        session = {"intent": None}
        sl.on_human_turn(session, "/model opus\nLet's take obs-b2cedd", "/w")
        self.assertEqual(session["intent"], "take")

    def test_state_saved_before_the_labels_leaves_the_opening_unknown(self):
        session = {"human_turns": 3}
        sl.on_command(session, "<command-name>/scope</command-name>", "/w")
        sl.on_human_turn(session, "Let's take obs-b2cedd", "/w")
        self.assertNotIn("intent", session)


class Outcome(unittest.TestCase):
    def test_lead_labels(self):
        cases = {
            "obs-b00808 is done: agy indexing is live.": "done",
            "Closed atoms-6a916d and merged `e778143` into local `main`.": "done",
            "**Verdict: accept.** The revision fixes all three findings.": "review-accept",
            "Plan round 1 verdict: accept. One minor gap remains.": "review-accept",
            "I recommend approving the revised plan.": "review-accept",
            "**Revise before planning.** I reviewed the spec.": "review-revise",
            "I'd change three things in this spec.": "review-revise",
            "Plan revision 3 is ready for your approval: all findings are folded in.": "parked",
            "I need your approval before merging the branch.": "parked",
            "Approve the revised plan? I recommend it because it removes a review.": "parked",
            "Done. The fixture is updated.": "done",
            "Nothing was merged; the branch waits on CI.": "other",
            "The fix has not landed yet.": "other",
            "The fix hasn't landed yet.": "other",
            "Nothing was merged.": "other",
            "Done — merged with no conflicts and closed obs-x.": "done",
            "obs-x is done: no regressions, merged into main.": "done",
            "Scoped two MM30 follow-ups and shelved one.": "scoped",
            "Yes. I filed two follow-ups under the existing goal.": "filed",
            "Dropped ops-e83c0c as a duplicate.": "dropped",
            "I've recorded your approval on both decisions.": "recorded",
            "I’d tackle hq-d1dd06 next. It is a P1.": "recommend-next",
            "The join succeeded; the peer wait is still running.": "running",
            "Which of the two should I keep?": "question",
            "Yes. The simplest way is caffeine mode.": "other",
            "   ": "none",
        }
        for text, label in cases.items():
            with self.subTest(text=text):
                self.assertEqual(sl.outcome_of(text), label)

    def test_only_the_lead_is_read(self):
        late = "The cutover is live on the host. The tool now runs from the runtime. " + "x " * 200 + "I filed one."
        self.assertEqual(sl.outcome_of(late), "done")
        self.assertEqual(sl.outcome_of("Hosted CI is green. Run 4 passed. Later I dropped one."), "other")

    def test_the_last_nonempty_text_wins(self):
        session = {}
        sl.on_assistant_text(session, "obs-b2cedd is done.")
        sl.on_assistant_text(session, "")
        self.assertEqual(session["outcome"], "done")
        sl.on_assistant_text(session, "Which should I keep?")
        self.assertEqual(session["outcome"], "question")

    def test_labels_are_declared(self):
        self.assertEqual(len(set(sl.INTENTS)), len(sl.INTENTS))
        self.assertTrue({label for label, _ in sl.INTENT_RULES} <= set(sl.INTENTS))
        self.assertTrue({label for label, _ in sl.OUTCOME_RULES} <= set(sl.OUTCOMES))


if __name__ == "__main__":
    unittest.main()
