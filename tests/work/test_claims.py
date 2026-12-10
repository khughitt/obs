import unittest

from obs.work.claims import Holding, windows

END = {"claude-code:a": 1000, "claude-code:b": 1000, "codex:c": 1000}


def event(at, kind, session, task="t-000001"):
    return {"task_id": task, "at_ms": at, "kind": kind, "session_key": session}


def command(at, verb, session, task="t-000002"):
    return {"session": session, "at_ms": at, "verb": verb, "task_id": task}


class Windows(unittest.TestCase):
    def test_observed_windows_from_stamped_events(self):
        found = windows([event(10, "start", "claude-code:a"), event(50, "park", "claude-code:a"),
                         event(60, "resume", "claude-code:b"), event(90, "close", None)], [], END.get)
        self.assertEqual([(w["session"], w["start_ms"], w["end_ms"], w["ended_by"], w["evidence"]) for w in found],
                         [("claude-code:a", 10, 50, "park", "observed"),
                          ("claude-code:b", 60, 90, "close", "observed")])

    def test_takeover_ends_the_previous_holder(self):
        found = windows([event(10, "start", "claude-code:a"), event(30, "start", "claude-code:b")], [], END.get)
        self.assertEqual([(w["session"], w["end_ms"], w["ended_by"]) for w in found],
                         [("claude-code:a", 30, "takeover"), ("claude-code:b", 1000, "end")])

    def test_unstamped_task_falls_back_to_commands(self):
        found = windows([event(10, "start", None, "t-000002")],
                        [command(9, "start", "codex:c"), command(40, "done", "codex:c")], END.get)
        self.assertEqual([(w["session"], w["start_ms"], w["end_ms"], w["evidence"]) for w in found],
                         [("codex:c", 9, 40, "inferred")])


class Holdings(unittest.TestCase):
    def test_subagent_inherits_parent_and_claimants(self):
        found = windows([event(10, "start", "claude-code:a"), event(90, "close", None)], [], END.get)
        holding = Holding(found, {"claude-code:agent-1": "claude-code:a"})
        self.assertEqual(holding.holding("claude-code:agent-1", 20), frozenset({"t-000001"}))
        self.assertEqual(holding.holding("claude-code:a", 95), frozenset())
        self.assertEqual(holding.claimants("t-000001", 0, 15), {"claude-code:a", "claude-code:agent-1"})

    def test_review_arriving_while_parked_targets_the_parked_task(self):
        found = windows([event(10, "start", "claude-code:a"), event(50, "park", "claude-code:a"),
                         event(80, "resume", "claude-code:a")], [], END.get)
        holding = Holding(found, {})
        self.assertEqual(holding.holding("claude-code:a", 60), frozenset())
        self.assertEqual(holding.review_target("claude-code:a", 60), frozenset({"t-000001"}))
        self.assertEqual(holding.review_target("claude-code:a", 85), frozenset({"t-000001"}))

    def test_a_later_window_on_another_task_ends_the_target(self):
        found = windows([event(10, "start", "claude-code:a"), event(50, "park", "claude-code:a"),
                         event(55, "start", "claude-code:a", "t-000009"),
                         event(58, "park", "claude-code:a", "t-000009")], [], END.get)
        holding = Holding(found, {})
        self.assertEqual(holding.review_target("claude-code:a", 60), frozenset({"t-000009"}))
        self.assertEqual(holding.review_target("claude-code:b", 60), frozenset())

    def test_claimants_and_first_start_read_only_the_tasks_own_windows(self):
        found = windows([event(30, "start", "claude-code:a"), event(50, "park", "claude-code:a"),
                         event(10, "start", "claude-code:b", "t-000009"), event(70, "resume", "codex:c"),
                         event(90, "close", None)], [], END.get)
        holding = Holding(found, {})
        self.assertEqual(holding.claimants("t-000001", 0, 40), {"claude-code:a"})
        self.assertEqual(holding.claimants("t-000001", 51, 69), set())
        self.assertEqual(holding.claimants("t-000001", 90, 95), {"codex:c"})
        self.assertEqual(holding.claimants("t-000009", 0, 5), set())
        self.assertEqual(holding.claimants("t-000009", 10, 10), {"claude-code:b"})
        self.assertEqual((holding.first_start("t-000001"), holding.first_start("t-000009")), (30, 10))
        self.assertIsNone(holding.first_start("t-000404"))
