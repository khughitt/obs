import unittest
from unittest.mock import patch

from obs.evidence import authorship

from obs.evidence.authorship import CLAIMS_VERSION, attribute, claimed

W = ("demo", "feature")
OTHER = ("demo", "main")
UNRELATED = ("other", "main")
CONFIG = {}


def session(key, harness="claude-code", model="opus", checkout=W, effort="high", checkouts=None, **skills):
    CONFIG[key] = {"harness": harness, "model": model, "effort": effort,
                   **{f"skill:{name}": True for name in skills}}
    return {"checkouts": frozenset({checkout}) if checkouts is None else frozenset(checkouts),
            "start_ms": 0, "end_ms": 1000}


def factors_of(key, interval):
    return CONFIG[key]


def write(key, rel, at=50, checkout=W, status="ok"):
    return {"session": key, "at_ms": at, "checkout": checkout, "rel": rel, "status": status}


def shell(key, cleared, at=60, destinations=(), checkouts=(W,)):
    return {"session": key, "at_ms": at, "cleared": cleared, "destinations": list(destinations),
            "checkouts": None if checkouts is None else frozenset(checkouts)}


def holds(table):
    return lambda key, at: frozenset(table.get(key, ()))


def run(kind, sessions, writes, shells, held=None, claimants=None, path="docs/specs/a.md",
        checkouts=(W,), skills=(), own=frozenset()):
    return attribute(kind, "t-1", (0, 100), path if kind != "impl" else None, set(checkouts),
                     claimants if claimants is not None else set(sessions), sessions, writes, shells,
                     holds(held or {}), factors_of, skills, own=own)


def states(result):
    return {factor: value["state"] for factor, value in result["factors"].items()}


class Spec(unittest.TestCase):
    def test_single_writer_is_attributed(self):
        result = run("spec", {"a": session("a")}, [write("a", "docs/specs/a.md")], [])
        self.assertEqual((result["authors"], states(result)["harness"]), (["a"], "attributed"))

    def test_other_harness_with_an_uncleared_command_is_incomplete(self):
        result = run("spec", {"a": session("a"), "b": session("b", "codex", "gpt")},
                     [write("a", "docs/specs/a.md")], [shell("b", False)])
        self.assertEqual((states(result)["harness"], result["uncleared"]), ("incomplete", ["b"]))

    def test_same_configuration_possible_writer_keeps_attribution(self):
        result = run("spec", {"a": session("a"), "b": session("b")}, [write("a", "docs/specs/a.md")],
                     [shell("b", False)])
        self.assertEqual(states(result)["harness"], "attributed")

    def test_same_relative_path_in_an_unrelated_checkout_is_another_artifact(self):
        result = run("spec", {"a": session("a"), "z": session("z", "codex", "gpt", checkout=UNRELATED)},
                     [write("a", "docs/specs/a.md"), write("z", "docs/specs/a.md", checkout=UNRELATED)],
                     [shell("z", False)])
        self.assertEqual((result["authors"], states(result)["harness"]), (["a"], "attributed"))

    def test_indeterminate_write_is_unresolved(self):
        result = run("spec", {"a": session("a"), "b": session("b", "codex")},
                     [write("a", "docs/specs/a.md"), write("b", "docs/specs/a.md", status="unknown")], [])
        self.assertEqual((result["authors"], result["unresolved"], states(result)["harness"]),
                         (["a"], 1, "incomplete"))

    def test_mkdir_of_a_containing_directory_is_uncleared(self):
        sessions = {"a": session("a"), "b": session("b", "codex", "gpt")}
        result = run("spec", sessions, [write("a", "docs/specs/a.md")],
                     [shell("b", True, destinations=["mkdir:docs/specs"])])
        self.assertEqual(states(result)["harness"], "incomplete")
        result = run("spec", sessions, [write("a", "docs/specs/a.md")],
                     [shell("b", True, destinations=["mkdir:out"])])
        self.assertEqual(states(result)["harness"], "attributed")

    def test_two_writers_are_mixed_and_none_is_unknown(self):
        result = run("spec", {"a": session("a"), "b": session("b", "codex", "gpt")},
                     [write("a", "docs/specs/a.md"), write("b", "docs/specs/a.md")], [])
        self.assertEqual(states(result)["harness"], "mixed")
        empty = run("spec", {"a": session("a")}, [], [])
        self.assertEqual((states(empty)["harness"], empty["factors"]["harness"]["values"]), ("unknown", []))

    def test_no_path_is_unknown_with_reason(self):
        result = run("spec", {"a": session("a")}, [write("a", "docs/specs/a.md")], [], path=None)
        self.assertEqual((result["reason"], states(result)["harness"]), ("no_path", "unknown"))


class Placement(unittest.TestCase):
    def test_a_session_placed_in_several_checkouts_is_screened_in_any_of_them(self):
        sessions = {"a": session("a"), "b": session("b", "codex", "gpt", checkouts={OTHER, W})}
        result = run("spec", sessions, [write("a", SPEC)], [shell("b", False)])
        self.assertEqual((result["uncleared"], states(result)["harness"]), (["b"], "incomplete"))

    def test_an_unparsed_write_is_in_scope_through_any_of_its_sessions_checkouts(self):
        sessions = {"a": session("a"), "b": session("b", "codex", "gpt", checkouts={OTHER, W})}
        result = run("spec", sessions, [write("a", SPEC), write("b", None, checkout=None)], [])
        self.assertEqual(result["unresolved"], 1)

    def test_a_session_placed_nowhere_is_in_scope_nowhere(self):
        sessions = {"a": session("a"), "n": session("n", "codex", "gpt", checkouts=())}
        result = run("spec", sessions, [write("a", SPEC), write("n", None, checkout=None)], [shell("n", False)])
        self.assertEqual((result["authors"], result["unresolved"], result["uncleared"]), (["a"], 0, []))
        result = run("impl", sessions, [write("a", "src/x.py"), write("n", None, checkout=None)],
                     [shell("n", False)], held={"a": {"t-1"}}, claimants={"a", "n"})
        self.assertEqual((result["authors"], result["unresolved"], result["uncleared"]), (["a"], 0, []))

    def test_impl_roots_are_the_claimants_worktrees_else_main(self):
        # The same scope as claim attribution (an observed write under the worktree).
        sessions = {"a": session("a", checkouts={W, OTHER})}
        result = run("impl", sessions, [write("a", "src/x.py"), write("a", "src/z.py", checkout=OTHER)], [],
                     held={"a": {"t-1"}}, claimants={"a"}, checkouts=(W, OTHER))
        self.assertEqual((result["authors"], result["unresolved"]), (["a"], 0))
        result = run("impl", sessions, [write("a", "src/z.py", checkout=OTHER)], [],
                     held={"a": {"t-1"}}, claimants={"a"}, checkouts=(W, OTHER))
        self.assertEqual(result["authors"], [])
        main = {"a": session("a", checkout=OTHER)}
        result = run("impl", main, [write("a", "src/z.py", checkout=OTHER)], [],
                     held={"a": {"t-1"}}, claimants={"a"}, checkouts=(OTHER,))
        self.assertEqual(result["authors"], ["a"])

    def test_a_worktree_claimants_edit_in_main_is_no_impl_author(self):
        sessions = {"ctl": session("ctl", model="opus", checkouts={W, OTHER}),
                    "impl": session("impl", model="sonnet")}
        held = {key: {"t-1"} for key in sessions}
        writes = [write("impl", "src/x.py"), write("ctl", "README.md", checkout=OTHER)]
        shells = [shell("ctl", True, checkouts=(W,))]
        args = ("impl", "t-1", (0, 100), None, {W, OTHER}, set(sessions), sessions, writes, shells,
                holds(held), factors_of, ())
        written = attribute(*args, own=frozenset())
        self.assertEqual((written["authors"], written["unresolved"]), (["impl"], 0))
        self.assertEqual(written["factors"]["model"], {"state": "attributed", "values": ["sonnet"]})
        result = claimed(*args, written, own=frozenset())
        self.assertEqual(participants(result), [("impl", "write", True)])
        self.assertEqual((result["factors"]["model"], result["cross"]["model"]),
                         ({"state": "attributed", "values": ["sonnet"]}, "agree"))


class Impl(unittest.TestCase):
    def test_sibling_child_in_the_same_worktree_is_excluded(self):
        result = run("impl", {"a": session("a"), "s": session("s", "codex", "gpt")},
                     [write("a", "src/x.py"), write("s", "src/y.py")], [shell("s", False)],
                     held={"a": {"t-1"}, "s": {"t-2"}}, claimants={"a"})
        self.assertEqual((result["authors"], states(result)["harness"]), (["a"], "attributed"))

    def test_unclaimed_structured_writer_makes_it_incomplete(self):
        result = run("impl", {"a": session("a"), "u": session("u", "codex", "gpt")},
                     [write("a", "src/x.py"), write("u", "src/y.py")], [],
                     held={"a": {"t-1"}}, claimants={"a"})
        self.assertEqual((result["authors"], result["unresolved"], states(result)["harness"]),
                         (["a"], 1, "incomplete"))

    def test_write_while_holding_both_tasks_is_unresolved(self):
        result = run("impl", {"a": session("a")}, [write("a", "src/x.py")], [],
                     held={"a": {"t-1", "t-2"}}, claimants={"a"})
        self.assertEqual((result["authors"], result["unresolved"]), ([], 1))

    def test_excluded_paths_and_other_checkouts_do_not_count(self):
        result = run("impl", {"a": session("a")},
                     [write("a", "tasks/t-1.md"), write("a", "docs/plans/p.md"), write("a", "src/z.py", checkout=OTHER)],
                     [], held={"a": {"t-1"}}, claimants={"a"})
        self.assertEqual(result["authors"], [])

    def test_controller_running_tests_blocks_only_differing_factors(self):
        sessions = {"ctl": session("ctl", model="opus"), "impl": session("impl", model="sonnet")}
        result = run("impl", sessions, [write("impl", "src/x.py")], [shell("ctl", False)],
                     held={"ctl": {"t-1"}, "impl": {"t-1"}}, claimants={"ctl", "impl"})
        self.assertEqual((states(result)["harness"], states(result)["model"]), ("attributed", "incomplete"))

    def test_skill_factors(self):
        sessions = {"a": session("a", brainstorming=True), "b": session("b")}
        result = run("impl", sessions, [write("a", "src/x.py")], [shell("b", False)],
                     held={"a": {"t-1"}, "b": {"t-1"}}, claimants={"a", "b"}, skills=("tdd",))
        self.assertEqual(states(result)["skill:brainstorming"], "incomplete")
        self.assertEqual(result["factors"]["skill:brainstorming"]["values"], [True])
        self.assertEqual(result["factors"]["skill:tdd"], {"state": "attributed", "values": [False]})


SPEC = "docs/specs/a.md"


class Factors(unittest.TestCase):
    def test_an_unknown_value_beside_a_known_one_is_unknown(self):
        result = run("spec", {"a": session("a"), "b": session("b", effort=None)},
                     [write("a", SPEC), write("b", SPEC)], [])
        self.assertEqual(result["factors"]["effort"], {"state": "unknown", "values": ["high"]})
        self.assertEqual(states(result)["model"], "attributed")

    def test_every_author_unknown_is_unknown(self):
        result = run("spec", {"a": session("a", effort=None)}, [write("a", SPEC)], [])
        self.assertEqual(result["factors"]["effort"], {"state": "unknown", "values": []})

    def test_two_known_values_beside_an_unknown_are_mixed(self):
        sessions = {"a": session("a"), "b": session("b", effort=None), "c": session("c", effort="low")}
        result = run("spec", sessions, [write(key, SPEC) for key in sessions], [])
        self.assertEqual(result["factors"]["effort"], {"state": "mixed", "values": ["high", "low", None]})

    def test_a_skill_only_an_uncleared_session_used_is_incomplete(self):
        result = run("impl", {"a": session("a"), "b": session("b", tdd=True)}, [write("a", "src/x.py")],
                     [shell("b", False)], held={"a": {"t-1"}, "b": {"t-1"}}, claimants={"a", "b"})
        self.assertEqual(result["factors"]["skill:tdd"], {"state": "incomplete", "values": [False]})


def claim(kind, sessions, writes, shells, claimants, held=None, path=SPEC, checkouts=(W,), skills=(),
          written=None, own=frozenset()):
    """Claim attribution beside write attribution for the same round."""
    args = (kind, "t-1", (0, 100), path if kind != "impl" else None, set(checkouts), set(claimants),
            sessions, writes, shells, holds(held or {}), factors_of, skills)
    written = attribute(*args, own=own) if written is None else written
    return claimed(*args, written, own=own), written


def participants(result):
    return [(p["session"], p["evidence"], p["claimant"]) for p in result["participants"]]


class Claims(unittest.TestCase):
    def test_a_sole_claimant_revising_by_shell_edits_is_attributed_while_writes_are_unknown(self):
        result, written = claim("spec", {"a": session("a")}, [], [shell("a", False)], {"a"})
        self.assertEqual(participants(result), [("a", "possible_writer", True)])
        self.assertEqual((result["factors"]["harness"], result["factors"]["model"]),
                         ({"state": "attributed", "values": ["claude-code"]},
                          {"state": "attributed", "values": ["opus"]}))
        self.assertEqual((states(written)["harness"], states(written)["model"]), ("unknown", "unknown"))
        self.assertEqual((result["cross"]["harness"], result["cross"]["model"]),
                         ("write_unavailable", "write_unavailable"))
        self.assertEqual(result["version"], CLAIMS_VERSION)
        self.assertEqual(CLAIMS_VERSION, "claims-v4")

    def test_a_subagent_run_keeps_only_the_implementer_that_wrote(self):
        sessions = {"ctl": session("ctl", model="opus"), "impl": session("impl", model="sonnet"),
                    "rev": session("rev", model="haiku")}
        result, _ = claim("impl", sessions, [write("impl", "src/x.py")],
                          [shell("ctl", False), shell("rev", False), shell("rev", True, at=70)],
                          {"ctl", "impl", "rev"}, held={key: {"t-1"} for key in sessions})
        self.assertEqual(participants(result), [("impl", "write", True)])
        self.assertEqual(result["factors"]["model"], {"state": "attributed", "values": ["sonnet"]})
        self.assertEqual(result["factors"]["harness"], {"state": "attributed", "values": ["claude-code"]})

    def test_a_subagent_run_changed_only_through_shell_counts_every_possible_writer(self):
        sessions = {"ctl": session("ctl", model="opus"), "impl": session("impl", model="sonnet")}
        result, _ = claim("impl", sessions, [], [shell("ctl", False), shell("impl", False, at=70)],
                          {"ctl", "impl"}, held={key: {"t-1"} for key in sessions})
        self.assertEqual(participants(result), [("ctl", "possible_writer", True), ("impl", "possible_writer", True)])
        self.assertEqual(result["factors"]["model"], {"state": "several", "values": ["opus", "sonnet"]})

    def test_a_claimants_unresolved_write_suppresses_the_fallback(self):
        sessions = {"a": session("a"), "b": session("b", model="sonnet")}
        result, _ = claim("spec", sessions, [write("a", None, status="unknown")], [shell("b", False)], {"a", "b"})
        self.assertEqual(participants(result), [("a", "unresolved", True)])

    def test_a_write_that_takes_no_part_leaves_the_fallback_in_place(self):
        # a spec round: another file's write is not the artifact's
        sessions = {"a": session("a"), "b": session("b", "codex", "gpt")}
        result, _ = claim("spec", sessions, [write("a", "src/unrelated.py")], [shell("b", False)], {"a", "b"})
        self.assertEqual(participants(result), [("b", "possible_writer", True)])
        # an impl round: a task record, and another task's code
        sessions = {"a": session("a"), "s": session("s", "codex", "gpt")}
        result, _ = claim("impl", sessions, [write("a", "tasks/t-1.md"), write("s", "src/y.py")],
                          [shell("a", False)], {"a", "s"}, held={"a": {"t-1"}, "s": {"t-2"}})
        self.assertEqual(participants(result), [("a", "possible_writer", True)])

    def test_a_workers_missing_model_is_never_filled_from_its_controller(self):
        sessions = {"ctl": session("ctl", model="opus"), "impl": session("impl", model=None)}
        result, _ = claim("impl", sessions, [write("impl", "src/x.py")], [], {"ctl", "impl"},
                          held={key: {"t-1"} for key in sessions})
        self.assertEqual(participants(result), [("impl", "write", True)])
        self.assertEqual(result["factors"]["model"], {"state": "unknown", "values": []})
        self.assertEqual(result["factors"]["harness"]["state"], "attributed")
        # the controller's commands beside the writer do not make it take part, and its
        # value is still never used
        result, _ = claim("impl", sessions, [write("impl", "src/x.py")], [shell("ctl", False)], {"ctl", "impl"},
                          held={key: {"t-1"} for key in sessions})
        self.assertEqual(participants(result), [("impl", "write", True)])
        self.assertEqual(result["factors"]["model"], {"state": "unknown", "values": []})

    def test_a_handoff_keeps_the_claimants_that_wrote(self):
        sessions = {"s1": session("s1"), "s2": session("s2", "codex", "gpt")}
        result, _ = claim("spec", sessions, [write("s1", SPEC, at=20)], [shell("s2", False, at=70)], {"s1", "s2"})
        self.assertEqual(participants(result), [("s1", "write", True)])
        self.assertEqual(result["factors"]["harness"], {"state": "attributed", "values": ["claude-code"]})
        result, _ = claim("spec", sessions, [write("s1", SPEC, at=20), write("s2", SPEC, at=70)], [], {"s1", "s2"})
        self.assertEqual(participants(result), [("s1", "write", True), ("s2", "write", True)])
        self.assertEqual(result["factors"]["harness"], {"state": "several", "values": ["claude-code", "codex"]})
        self.assertEqual(result["cross"]["harness"], "claim_unavailable")

    def test_a_non_claimant_observed_writer_contradicts_a_claimant_that_wrote(self):
        sessions = {"a": session("a", model="opus"), "x": session("x", model="sonnet")}
        # a claimant that only ran commands beside the observed writer does not take part
        result, written = claim("spec", sessions, [write("x", SPEC)], [shell("a", False)], {"a"})
        self.assertEqual(participants(result), [("x", "write", False)])
        # write attribution still counts the claimant as a possible writer of another model
        self.assertEqual((result["factors"]["model"], result["cross"]["model"]),
                         ({"state": "attributed", "values": ["sonnet"]}, "write_unavailable"))
        # the shared harness agrees with the observed writer
        self.assertEqual((written["authors"], result["cross"]["harness"]), (["x"], "agree"))
        result, written = claim("spec", sessions, [write("x", SPEC), write("a", None, status="unknown")],
                                [shell("a", False)], {"a"})
        self.assertEqual(participants(result), [("a", "unresolved", True), ("x", "write", False)])
        self.assertEqual(result["factors"]["model"], {"state": "several", "values": ["opus", "sonnet"]})
        self.assertEqual(result["cross"]["model"], "contradicted")

    def test_cleared_reads_make_no_participant(self):
        result, _ = claim("spec", {"a": session("a")}, [], [shell("a", True), shell("a", True, at=80)], {"a"})
        self.assertEqual(result["participants"], [])
        self.assertEqual(result["factors"]["harness"], {"state": "unknown", "values": []})
        self.assertEqual(result["cross"]["harness"], "claim_unavailable")

    def test_a_sole_writer_agrees(self):
        result, _ = claim("spec", {"a": session("a")}, [write("a", SPEC)], [], {"a"})
        self.assertEqual(participants(result), [("a", "write", True)])
        self.assertEqual(set(result["cross"].values()), {"agree"})


class ClaimScope(unittest.TestCase):
    def test_activity_outside_the_scope_or_interval_makes_no_participant(self):
        sessions = {"a": session("a", checkouts={W, OTHER})}
        result, _ = claim("spec", sessions, [write("a", SPEC, checkout=OTHER), write("a", SPEC, at=150)],
                          [shell("a", False, checkouts=(OTHER,)), shell("a", False, at=101)], {"a"})
        self.assertEqual(result["participants"], [])

    def test_a_shell_call_with_no_known_directory_is_placed_through_its_session(self):
        placed = claim("spec", {"a": session("a")}, [], [shell("a", False, checkouts=None)], {"a"})[0]
        self.assertEqual(participants(placed), [("a", "possible_writer", True)])
        elsewhere = claim("spec", {"a": session("a", checkout=OTHER)}, [], [shell("a", False, checkouts=None)],
                          {"a"})[0]
        self.assertEqual(elsewhere["participants"], [])
        # directories known, none of them a checkout's: out of scope
        outside = claim("spec", {"a": session("a")}, [], [shell("a", False, checkouts=())], {"a"})[0]
        self.assertEqual(outside["participants"], [])

    def test_unresolved_writes_are_evidence(self):
        result, _ = claim("spec", {"a": session("a"), "b": session("b")},
                          [write("a", SPEC, status="unknown"), write("b", None, checkout=None)], [], {"a", "b"})
        self.assertEqual(participants(result), [("a", "unresolved", True), ("b", "unresolved", True)])

    def test_a_write_of_another_file_in_the_checkout_does_not_produce_the_spec(self):
        result, _ = claim("spec", {"a": session("a")}, [write("a", "docs/specs/b.md")], [], {"a"})
        self.assertEqual(participants(result), [])

    def test_a_mkdir_containing_the_artifact_is_not_cleared(self):
        mkdir = shell("a", True, destinations=["mkdir:docs/specs"])
        self.assertEqual(participants(claim("spec", {"a": session("a")}, [], [mkdir], {"a"})[0]),
                         [("a", "possible_writer", True)])
        other = shell("a", True, destinations=["mkdir:out"])
        self.assertEqual(claim("spec", {"a": session("a")}, [], [other], {"a"})[0]["participants"], [])
        self.assertEqual(participants(claim("impl", {"a": session("a")}, [], [other], {"a"},
                                            held={"a": {"t-1"}})[0]), [("a", "possible_writer", True)])

    def test_impl_leaves_out_excluded_paths_and_another_tasks_work(self):
        sessions = {"a": session("a"), "s": session("s", "codex", "gpt")}
        result, _ = claim("impl", sessions, [write("a", "tasks/t-1.md"), write("a", "docs/plans/p.md"),
                                             write("s", "src/y.py")],
                          [shell("s", False)], {"a", "s"}, held={"a": {"t-1"}, "s": {"t-2"}})
        self.assertEqual(result["participants"], [])

    def test_skill_factors_are_over_every_participant(self):
        sessions = {"a": session("a", tdd=True), "b": session("b")}
        result, _ = claim("impl", sessions, [write("a", "src/x.py"), write("b", "src/y.py")], [], {"a", "b"},
                          held={"a": {"t-1"}, "b": {"t-1"}}, skills=("tdd", "brainstorming"))
        self.assertEqual(result["factors"]["skill:tdd"], {"state": "several", "values": [False, True]})
        self.assertEqual(result["factors"]["skill:brainstorming"], {"state": "several", "values": [False]})


class ClaimImpl(unittest.TestCase):
    def test_an_unclaimed_observed_writer_with_another_model_contradicts(self):
        sessions = {"a": session("a", model="opus"), "u": session("u", "codex", "sonnet")}
        result, written = claim("impl", sessions, [write("a", "src/x.py"), write("u", "src/y.py")], [], {"a"},
                                held={"a": {"t-1"}})
        self.assertEqual(written["authors"], ["a"])
        self.assertEqual(participants(result), [("a", "write", True), ("u", "write", False)])
        self.assertEqual(result["factors"]["model"], {"state": "several", "values": ["opus", "sonnet"]})
        self.assertEqual((result["cross"]["model"], result["cross"]["harness"]), ("contradicted", "contradicted"))

    def test_unclaimed_writes_that_are_not_this_tasks_work_are_left_out(self):
        sessions = {"a": session("a"), "u": session("u", "codex", "gpt")}
        cases = {"another task's": ([write("u", "src/y.py")], {"a": {"t-1"}, "u": {"t-2"}}),
                 "excluded path": ([write("u", "tasks/t-1.md")], {"a": {"t-1"}}),
                 "unresolved": ([write("u", "src/y.py", status="unknown"), write("u", None, checkout=None)],
                                {"a": {"t-1"}}),
                 "outside the scope": ([write("u", "src/y.py", checkout=UNRELATED)], {"a": {"t-1"}})}
        for name, (writes, held) in cases.items():
            with self.subTest(name):
                result, _ = claim("impl", sessions, [write("a", "src/x.py"), *writes], [], {"a"}, held=held)
                self.assertEqual(participants(result), [("a", "write", True)])

    def test_the_scope_is_the_claimants_worktrees_when_any_is_placed_in_one(self):
        # The controller commits the task record in main and runs the gate in the worktree,
        # while the implementer changes the code only through shell: only the worktree
        # command makes the controller a (fallback) participant.
        sessions = {"ctl": session("ctl", model="opus", checkouts={OTHER, W}),
                    "impl": session("impl", model="sonnet")}
        held = {key: {"t-1"} for key in sessions}
        commit = shell("ctl", False, at=40, checkouts=(OTHER,))
        gate = shell("ctl", False, at=60, checkouts=(W,))
        edit = shell("impl", False, at=50, checkouts=(W,))
        result, _ = claim("impl", sessions, [], [commit, gate, edit], set(sessions),
                          held=held, checkouts=(W, OTHER))
        self.assertEqual(participants(result), [("ctl", "possible_writer", True), ("impl", "possible_writer", True)])
        result, _ = claim("impl", sessions, [], [commit, edit], set(sessions),
                          held=held, checkouts=(W, OTHER))
        self.assertEqual(participants(result), [("impl", "possible_writer", True)])
        self.assertEqual(result["factors"]["model"], {"state": "attributed", "values": ["sonnet"]})
        # an unresolved write located in main is outside a worktree round too
        result, _ = claim("impl", sessions, [write("impl", "src/x.py"),
                                             write("ctl", "src/z.py", checkout=OTHER, status="unknown")],
                          [], set(sessions), held=held, checkouts=(W, OTHER))
        self.assertEqual(participants(result), [("impl", "write", True)])
        # and so is an observed write in main: write attribution's impl scope is the same
        result, written = claim("impl", sessions, [write("impl", "src/x.py"), write("ctl", "src/z.py", checkout=OTHER)],
                                [], set(sessions), held=held, checkouts=(W, OTHER))
        self.assertEqual(written["authors"], ["impl"])
        self.assertEqual(participants(result), [("impl", "write", True)])

    def test_with_no_claimant_in_a_worktree_the_scope_is_main(self):
        sessions = {"a": session("a", checkout=OTHER)}
        result, _ = claim("impl", sessions, [], [shell("a", False, checkouts=(OTHER,))], {"a"},
                          held={"a": {"t-1"}}, checkouts=(OTHER,))
        self.assertEqual(participants(result), [("a", "possible_writer", True)])
        # the recipient's worktree placement does not move an impl round out of main
        result, _ = claim("impl", sessions, [], [shell("a", False, checkouts=(OTHER,))], {"a"},
                          held={"a": {"t-1"}}, checkouts=(OTHER, W))
        self.assertEqual(participants(result), [("a", "possible_writer", True)])


class ClaimContract(unittest.TestCase):
    def test_a_session_missing_from_sessions_raises(self):
        sessions = {"a": session("a")}
        written = attribute("spec", "t-1", (0, 100), SPEC, {W}, {"a"}, sessions, [], [], holds({}),
                            factors_of, (), own=frozenset())
        for name, call in {
            "claimant": lambda: claim("spec", sessions, [], [], {"a", "ghost"}, written=written),
            "shell": lambda: claim("spec", sessions, [], [shell("ghost", False)], {"a"}, written=written),
            "author": lambda: claim("spec", sessions, [], [], {"a"}, written={**written, "authors": ["ghost"]}),
        }.items():
            with self.subTest(name), self.assertRaises(KeyError):
                call()

    def test_a_shell_call_without_a_checkouts_set_raises(self):
        for bad in ({**shell("a", False), "checkouts": {W}}, {k: v for k, v in shell("a", False).items()
                                                               if k != "checkouts"}):
            with self.subTest(shell=bad), self.assertRaises(ValueError):
                claim("spec", {"a": session("a")}, [], [bad], {"a"})

    def test_written_must_be_this_versions_write_attribution(self):
        sessions = {"a": session("a")}
        written = attribute("spec", "t-1", (0, 100), SPEC, {W}, {"a"}, sessions, [], [], holds({}),
                            factors_of, (), own=frozenset())
        with self.assertRaises(ValueError):
            claim("spec", sessions, [], [], {"a"}, written={**written, "version": "authorship-v2"})

    def test_a_participants_skill_outside_skills_raises(self):
        # `skills` names every skill a configuration can carry, so both attributions
        # decide the same factors.
        with self.assertRaises(ValueError):
            claim("spec", {"a": session("a", tdd=True)}, [write("a", SPEC)], [], {"a"})


class Contract(unittest.TestCase):
    def test_a_session_missing_from_sessions_raises(self):
        sessions = {"a": session("a")}
        held = {"a": {"t-1"}}
        cases = {
            "unparsed write": lambda: run("spec", sessions, [write("a", SPEC), write("ghost", None)], []),
            "paper shell": lambda: run("spec", sessions, [write("a", SPEC)], [shell("ghost", False)]),
            "code shell": lambda: run("impl", sessions, [write("a", "src/x.py")], [shell("ghost", False)],
                                      held=held, claimants={"a"}),
            "claimant": lambda: run("impl", sessions, [write("a", "src/x.py")], [], held=held,
                                    claimants={"a", "ghost"}),
        }
        for name, call in cases.items():
            with self.subTest(name), self.assertRaises(KeyError):
                call()

    def test_a_session_without_a_checkouts_set_raises(self):
        for bad in ({"checkout": W, "start_ms": 0, "end_ms": 1000},
                    {"checkouts": {W}, "start_ms": 0, "end_ms": 1000}):
            with self.subTest(entry=bad), self.assertRaises(ValueError):
                run("spec", {"a": session("a"), "b": bad}, [write("a", SPEC)], [])

    def test_paths_must_be_repository_relative(self):
        for bad in ("/repo/docs/specs/a.md", "./docs/specs/a.md", "docs/../specs/a.md"):
            with self.subTest(artifact=bad), self.assertRaises(ValueError):
                run("spec", {"a": session("a")}, [], [], path=bad)
            with self.subTest(rel=bad), self.assertRaises(ValueError):
                run("impl", {"a": session("a")}, [write("a", bad)], [], held={"a": {"t-1"}}, claimants={"a"})

    def test_an_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            run("review", {"a": session("a")}, [write("a", SPEC)], [])

    def test_a_screened_session_without_bounds_raises(self):
        sessions = {"a": session("a"), "b": {**session("b"), "end_ms": None}}
        with self.assertRaises(ValueError):
            run("spec", sessions, [write("a", SPEC)], [])


class SeveralParticipants(unittest.TestCase):
    """Claim attribution is `attributed` only with one participant."""

    def test_two_writers_of_one_value_are_several_and_one_is_attributed(self):
        sessions = {"a": session("a"), "b": session("b")}
        result, _ = claim("spec", sessions, [write("a", SPEC), write("b", SPEC)], [], {"a", "b"})
        self.assertEqual(result["factors"]["model"], {"state": "several", "values": ["opus"]})
        result, _ = claim("spec", {"a": session("a")}, [write("a", SPEC)], [], {"a"})
        self.assertEqual(result["factors"]["model"], {"state": "attributed", "values": ["opus"]})
        result, _ = claim("spec", {"a": session("a", model=None)}, [write("a", SPEC)], [], {"a"})
        self.assertEqual(result["factors"]["model"], {"state": "unknown", "values": []})

    def test_several_lists_every_participant_value(self):
        sessions = {"a": session("a"), "b": session("b", model=None), "c": session("c", model="sonnet")}
        result, _ = claim("spec", sessions, [write(key, SPEC) for key in sessions], [], set(sessions))
        self.assertEqual(result["factors"]["model"], {"state": "several", "values": ["opus", "sonnet", None]})
        self.assertEqual(result["cross"]["model"], "claim_unavailable")

    def test_a_shell_only_subagent_run_is_several(self):
        sessions = {"ctl": session("ctl", model="opus"), "impl": session("impl", model="sonnet")}
        result, _ = claim("impl", sessions, [], [shell("ctl", False), shell("impl", False, at=70)],
                          set(sessions), held={key: {"t-1"} for key in sessions})
        self.assertEqual(result["factors"]["harness"]["state"], "several")

    def test_a_non_claimant_writer_of_another_value_contradicts(self):
        sessions = {"a": session("a", model="opus"), "x": session("x", model="sonnet")}
        writes = [write("x", SPEC), write("a", None, status="unknown")]
        result, _ = claim("spec", sessions, writes, [], {"a"})
        self.assertEqual((result["factors"]["model"]["state"], result["cross"]["model"]), ("several", "contradicted"))
        self.assertEqual(result["cross"]["harness"], "claim_unavailable")


class OwnPaths(unittest.TestCase):
    """The task's own recorded spec and plan paths are not implementation work."""

    def test_the_tasks_own_spec_is_no_implementation_write(self):
        sessions = {"s": session("s", model="opus"), "impl": session("impl", model="sonnet")}
        held = {key: {"t-1"} for key in sessions}
        own = frozenset({"design/s.md", "design/p.md"})
        writes = [write("s", path, at=10) for path in own] + [write("impl", "src/x.py")]
        written = run("impl", sessions, writes, [], held=held, own=own)
        self.assertEqual(written["authors"], ["impl"])
        result, _ = claim("impl", sessions, writes, [], set(sessions), held=held, own=own)
        self.assertEqual(participants(result), [("impl", "write", True)])
        self.assertEqual(result["factors"]["model"], {"state": "attributed", "values": ["sonnet"]})

    def test_another_file_in_the_same_directory_still_counts(self):
        sessions = {"s": session("s", model="opus"), "impl": session("impl", model="sonnet")}
        held = {key: {"t-1"} for key in sessions}
        own = frozenset({"design/s.md", "design/p.md"})
        writes = [write("s", "design/other.md", at=10), write("impl", "src/x.py")]
        written = run("impl", sessions, writes, [], held=held, own=own)
        self.assertEqual(written["authors"], ["impl", "s"])
        result, _ = claim("impl", sessions, writes, [], set(sessions), held=held, own=own)
        self.assertEqual(result["factors"]["model"]["state"], "several")


class MigrationPaths(unittest.TestCase):
    def test_six_prefixes_exclude_direct_evidence(self):
        for prefix in ("tasks/", "docs/specs/", "docs/plans/", "docs/notes/",
                       "docs/superpowers/", "docs/designs/"):
            for status in ("ok", "unknown"):
                with self.subTest(prefix=prefix, status=status):
                    result, written = claim("impl", {"a": session("a")},
                                            [write("a", prefix + "a.md", status=status)], [], {"a"},
                                            held={"a": {"t-1"}})
                    self.assertEqual(written["authors"], [])
                    self.assertEqual(written["unresolved"], 0)
                    self.assertEqual(participants(result), [])

    def test_prefix_boundaries_and_overlay_files_remain_eligible(self):
        for path in ("src/docs/notes/a.md", "docs/notes-extra/a.md", "AGENTS.md",
                     "identity.toml", "tools/run.py", "src/main.py"):
            with self.subTest(path=path):
                result, written = claim("impl", {"a": session("a")}, [write("a", path)], [], {"a"},
                                        held={"a": {"t-1"}})
                self.assertEqual(written["authors"], ["a"])
                self.assertEqual(participants(result), [("a", "write", True)])

    def test_document_and_code_keep_only_code_author(self):
        sessions = {key: session(key) for key in ("doc", "code")}
        result, written = claim("impl", sessions,
                                [write("doc", "docs/designs/a.md"), write("code", "src/main.py")], [],
                                set(sessions), held={key: {"t-1"} for key in sessions})
        self.assertEqual(written["authors"], ["code"])
        self.assertEqual(participants(result), [("code", "write", True)])

    def test_document_loss_activates_two_shell_writers(self):
        sessions = {key: session(key) for key in ("a", "b")}
        args = ("impl", sessions, [write("a", "docs/notes/brief.md")],
                [shell("a", False), shell("b", False)], {"a", "b"})
        held = {key: {"t-1"} for key in sessions}
        with patch.object(authorship, "EXCLUDED", ("tasks/", "docs/specs/", "docs/plans/")):
            before, written = claim(*args, held=held)
        self.assertEqual(written["authors"], ["a"])
        self.assertEqual(participants(before), [("a", "write", True)])
        self.assertEqual(before["factors"]["harness"]["state"], "attributed")
        result, written = claim(*args, held=held)
        self.assertEqual(written["authors"], [])
        self.assertEqual(participants(result), [("a", "possible_writer", True),
                                                ("b", "possible_writer", True)])
        self.assertEqual(result["factors"]["harness"]["state"], "several")

    def test_spec_and_plan_documents_remain_attributable(self):
        for kind in ("spec", "plan"):
            with self.subTest(kind=kind):
                result, written = claim(kind, {"a": session("a")},
                                        [write("a", "docs/notes/a.md")], [], {"a"}, path="docs/notes/a.md")
                self.assertEqual(written["authors"], ["a"])
                self.assertEqual(participants(result), [("a", "write", True)])
