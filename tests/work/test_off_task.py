import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from obs.index import db
from obs.work import names
from obs.work import off_task as ot
from obs import intervals
from support.off_task_fixtures import FILE_ID, L139_MS, L163_MS, RELAY_ROWS, RELAY_RUNS, SESSION

FAKE = Path(__file__).resolve().parents[1] / "support" / "fake_tasks_resolve.py"
HOME = "/h"
S = frozenset({"relay-f58531", "relay-0f389a"})
REGISTRY = {"relay": "/w/relay", "ops": "/w/ops"}


def _root(path, prefix):
    root = REGISTRY[prefix]
    return {"kind": "path", "status": "resolved", "prefix": prefix, "root": root, "via": "root",
            "location": root, "relpath": os.path.relpath(path, root)}


def _id(task_id):
    prefix = task_id.rpartition("-")[0]
    return {"kind": "id", "status": "resolved", "id": task_id, "prefix": prefix, "root": REGISTRY[prefix]}


UNREGISTERED = {"kind": "path", "status": "unregistered"}
# Answers the fake resolver gives from REGISTRY alone.
FROM_REGISTRY = {
    **{path: _root(path, "ops") for path in ("/w/ops/bin/capture", "/w/ops/identity-mirror.toml",
                                             "/w/ops/x")},
    **{path: _root(path, "relay") for path in ("/w/relay/x", "/w/relay/.worktrees/typed/docs/plans/p.md")},
    **{task_id: _id(task_id) for task_id in ("ops-1a2b3c", "relay-cb1b45", "relay-f58531")},
    "ops": {"kind": "prefix", "status": "resolved", "prefix": "ops", "root": "/w/ops"},
    "zz": {"kind": "prefix", "status": "unregistered", "prefix": "zz"},
    "/h/.config/tasks/registry.toml": UNREGISTERED,
}
# FAKE_RESOLVE overrides: what the real resolver answers for links, storage, records,
# ambiguity, a per-item error and a renamed prefix.
OVERRIDES = {
    # Link-reached: the resolver follows ~/.agents into ops; the spelled path is outside it.
    "/h/.agents/skills/q/SKILL.md": {**_root("/w/ops/skills/q/SKILL.md", "ops"), "records": "/w/ops"},
    "/h/.agents/skills/tdd/SKILL.md": {**_root("/w/ops/skills/tdd/SKILL.md", "ops"), "records": "/w/ops"},
    # A link whose target shares a string prefix with ops' root but is not inside it.
    "/w/opsx/y": _root("/w/ops/y", "ops"),
    "/w/store/relay/typed/x.py": {"kind": "path", "status": "resolved", "prefix": "relay", "root": "/w/relay",
                                  "records": "/w/relay", "via": "storage", "location": "/w/store/relay",
                                  "worktree": "/w/store/relay/typed", "relpath": "typed/x.py"},
    "/w/records/ops/tasks/ops-1a2b3c.md": {"kind": "path", "status": "resolved", "prefix": "ops",
                                           "root": "/w/ops", "records": "/w/records/ops", "via": "records",
                                           "location": "/w/records/ops", "relpath": "tasks/ops-1a2b3c.md"},
    "/w/amb/x": {"kind": "path", "status": "ambiguous",
                 "candidates": [{"prefix": "ops", "via": "root", "location": "/w/amb"},
                                {"prefix": "relay", "via": "root", "location": "/w/amb"}]},
    "/w/err/x": {"kind": "invalid", "status": "invalid", "detail": "unreadable config"},
    "olda-1a2b3c": {"kind": "id", "status": "resolved", "id": "relay-1a2b3c", "prefix": "relay",
                    "alias": "olda", "root": "/w/relay"},
}
RESULTS = {key: {"input": key, **answer} for key, answer in {**FROM_REGISTRY, **OVERRIDES}.items()}

FOREIGN = "/w/ops/bin/capture"
OWN = "/w/relay/x"


def call(offset=100, at_ms=0, *, parsed=True, tasks=(), paths=(), prefixes=(), seq=0, file_id=FILE_ID):
    return {"file_id": file_id, "harness": "codex", "session_id": SESSION, "call_id": f"c{offset}.{seq}",
            "record_offset": offset, "seq": seq, "at_ms": at_ms, "parsed": int(parsed),
            "tasks": list(tasks), "paths": list(paths), "prefixes": list(prefixes)}


def run(start_offset, end_offset, start_ms, end_ms, file_id=FILE_ID):
    return {"file_id": file_id, "harness": "codex", "session_id": SESSION, "start_offset": start_offset,
            "end_offset": end_offset, "start_ms": start_ms, "end_ms": end_ms}


# A foreign call at 60 s, neutral activity to 90 s, then an own
# call stamped 30 s; the backward gap ends the first run at 90 s and starts a second at 30 s.
RUN1_START_OFFSET = 40
BACK_CALLS = [call(100, 60_000, paths=[FOREIGN]), call(200, 90_000), call(300, 30_000, paths=[OWN])]
BACK_RUNS = [run(RUN1_START_OFFSET, 200, 50_000, 90_000), run(300, 400, 30_000, 40_000)]
# The second run also has own activity from 30 s to 120 s, overlapping [60 s, 90 s) on the clock.
BACK_RUNS_OWN = [run(RUN1_START_OFFSET, 200, 50_000, 90_000), run(300, 400, 30_000, 120_000)]
# A stretch that never closes spans a backward gap: the two runs' parts overlap on the clock.
OVERLAP_CALLS = [call(100, 60_000, paths=[FOREIGN]), call(350, 70_000)]
OVERLAP_RUNS = [run(RUN1_START_OFFSET, 200, 50_000, 90_000), run(300, 500, 30_000, 120_000)]
# A stretch still open at the end of the records: through the last run it overlaps.
OPEN_CALLS = [call(100, 60_000, paths=[FOREIGN]), call(150, 70_000), call(350, 100_000)]
OPEN_RUNS = [run(RUN1_START_OFFSET, 200, 50_000, 90_000), run(300, 400, 90_000, 150_000)]
# A call naming only a sibling step's id, then an own call naming the step.
SIB_CALLS = [call(100, 60_000, tasks=["relay-cb1b45"]), call(150, 70_000), call(200, 90_000, tasks=["relay-f58531"])]
SIB_RUNS = [run(RUN1_START_OFFSET, 300, 50_000, 100_000)]

ALL_CALLS = [*RELAY_ROWS, *BACK_CALLS, *OVERLAP_CALLS, *OPEN_CALLS, *SIB_CALLS]


class Inputs(unittest.TestCase):
    def test_home_paths_ids_and_prefixes(self):
        got = ot.inputs([call(paths=["~/x/y", "~", "/w/a"], tasks=["relay-f58531"], prefixes=["ops"])], HOME)
        self.assertEqual(got, {"/h/x/y", "/h", "/w/a", "relay-f58531", "ops"})

    def test_unparsed_calls_ask_nothing(self):
        self.assertEqual(ot.inputs([call(parsed=False, paths=["/w/a"])], HOME), set())

    def test_results_answer_every_fixture_input(self):   # a missing answer would read as unknown
        self.assertLessEqual(ot.inputs(ALL_CALLS, HOME), set(RESULTS))


class Resolve(unittest.TestCase):
    def test_reads_through_the_fake_resolver_without_storing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "cfg" / "tasks").mkdir(parents=True)
        (root / "cfg" / "tasks" / "projects.toml").write_text(
            "[projects]\n" + "".join(f'{k} = "{v}"\n' for k, v in REGISTRY.items()))
        (root / "fake.json").write_text(json.dumps(OVERRIDES))
        (root / "bin").mkdir()
        (root / "bin" / "tasks").write_text(f'#!/bin/sh\nexec {FAKE} "$@"\n')
        (root / "bin" / "tasks").chmod(0o755)
        env = {"PATH": f"{root / 'bin'}:{os.path.dirname(sys.executable)}:/usr/bin:/bin", "HOME": str(root),
               "XDG_CONFIG_HOME": str(root / "cfg"), "FAKE_RESOLVE": str(root / "fake.json")}
        conn = db.open_index(root / "obs")
        self.addCleanup(conn.close)
        stats = names.Stats()
        self.assertEqual(ot.resolve(conn, set(RESULTS), env, stats), RESULTS)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)
        self.assertEqual((stats.resolved_now, stats.ambiguous), (len(RESULTS), 1))


class Targets(unittest.TestCase):
    def test_link_reached_paths_are_no_target(self):
        self.assertEqual(ot.targets(call(paths=["~/.agents/skills/q/SKILL.md"]), RESULTS, HOME),
                         {"tasks": set(), "projects": set()})

    def test_dotdot_is_normalized_before_containment(self):
        self.assertEqual(ot.targets(call(paths=["/w/relay/../ops/x"]), RESULTS, HOME)["projects"], {"ops"})

    def test_ambiguous_answer_makes_the_call_unknown(self):
        self.assertIsNone(ot.targets(call(paths=["/w/amb/x"]), RESULTS, HOME))

    def test_per_item_error_or_missing_answer_makes_the_call_unknown(self):
        self.assertIsNone(ot.targets(call(paths=[OWN, "/w/err/x"]), RESULTS, HOME))
        self.assertIsNone(ot.targets(call(paths=[OWN, "/w/nowhere/x"]), RESULTS, HOME))
        self.assertIsNone(ot.targets(call(tasks=["relay-f58531", "relay-ffffff"]), RESULTS, HOME))

    def test_unparsed_call_is_unknown(self):
        self.assertIsNone(ot.targets(call(parsed=False, paths=[OWN]), RESULTS, HOME))

    def test_unregistered_is_no_target(self):
        got = ot.targets(call(paths=["~/.config/tasks/registry.toml", FOREIGN], prefixes=["zz"]), RESULTS, HOME)
        self.assertEqual(got, {"tasks": set(), "projects": {"ops"}})

    def test_containment_needs_a_path_boundary(self):
        self.assertEqual(ot.targets(call(paths=["/w/opsx/y"]), RESULTS, HOME)["projects"], set())

    def test_storage_and_records_locations_contain(self):
        got = ot.targets(call(paths=["/w/store/relay/typed/x.py", "/w/records/ops/tasks/ops-1a2b3c.md"]),
                         RESULTS, HOME)
        self.assertEqual(got["projects"], {"relay", "ops"})

    def test_ids_are_canonical_and_prefixes_name_projects(self):
        got = ot.targets(call(tasks=["olda-1a2b3c", "ops-1a2b3c"], prefixes=["ops"]), RESULTS, HOME)
        self.assertEqual(got, {"tasks": {"relay-1a2b3c", "ops-1a2b3c"}, "projects": {"ops"}})


class Classify(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(ot.classify({"tasks": set(), "projects": {"ops"}}, S, "relay"), "foreign")
        self.assertEqual(ot.classify({"tasks": set(), "projects": {"ops", "relay"}}, S, "relay"), "own")
        self.assertEqual(ot.classify({"tasks": {"ops-1a2b3c"}, "projects": set()}, S, "relay"), "foreign")
        self.assertEqual(ot.classify({"tasks": set(), "projects": set()}, S, "relay"), "neutral")
        self.assertEqual(ot.classify(None, S, "relay"), "neutral")

    def test_in_scope_task_id_is_own(self):
        self.assertEqual(ot.classify({"tasks": {"relay-f58531", "ops-1a2b3c"}, "projects": {"ops"}}, S, "relay"),
                         "own")


class Excluded(unittest.TestCase):
    def test_relay_stretch_runs_from_l139_to_l163(self):
        got = ot.excluded(RELAY_ROWS, RELAY_RUNS, S, "relay", RESULTS, HOME)
        self.assertEqual(got["parts"], [(L139_MS, L163_MS)])
        ref = lambda row: {key: row[key] for key in ("file_id", "record_offset", "seq", "at_ms")}
        self.assertEqual(got["stretches"], [{"open": ref(RELAY_ROWS[1]), "close": ref(RELAY_ROWS[4])}])
        self.assertEqual((got["calls"], got["unknown_calls"], got["own_call_ms"]), (5, 1, [L163_MS]))

    def test_backward_time_clamps_per_run(self):
        self.assertEqual(ot.excluded(BACK_CALLS, BACK_RUNS, S, "relay", RESULTS, HOME)["parts"], [(60_000, 90_000)])

    def test_backward_exclusion_stays_with_its_run(self):
        got = ot.excluded(BACK_CALLS, BACK_RUNS_OWN, S, "relay", RESULTS, HOME)["by_run"]
        self.assertEqual(got, {(1, RUN1_START_OFFSET): [(60_000, 90_000)]})

    def test_overlapping_runs_after_backward_time_union_once(self):
        got = ot.excluded(OVERLAP_CALLS, OVERLAP_RUNS, S, "relay", RESULTS, HOME)
        self.assertEqual(got["parts"], intervals.union(got["parts"]))
        self.assertEqual(got["by_run"], {(1, RUN1_START_OFFSET): [(60_000, 90_000)], (1, 300): [(30_000, 120_000)]})
        self.assertEqual(got["parts"], [(30_000, 120_000)])

    def test_open_stretch_runs_to_the_last_record(self):
        got = ot.excluded(OPEN_CALLS, OPEN_RUNS, S, "relay", RESULTS, HOME)
        self.assertEqual(got["parts"], [(60_000, OPEN_RUNS[-1]["end_ms"])])
        self.assertIsNone(got["stretches"][0]["close"])

    def test_sibling_naming_is_foreign_to_step_and_own_to_parent(self):
        self.assertTrue(ot.excluded(SIB_CALLS, SIB_RUNS, frozenset({"relay-0f389a", "relay-f58531"}), "relay",
                                    RESULTS, HOME)["parts"])
        self.assertFalse(ot.excluded(SIB_CALLS, SIB_RUNS, frozenset({"relay-f58531", "relay-0f389a", "relay-cb1b45"}),
                                     "relay", RESULTS, HOME)["parts"])

    def test_unknown_and_neutral_calls_neither_open_nor_close(self):
        calls = [call(100, 55_000, paths=["/w/amb/x"]), call(150, 60_000, paths=[FOREIGN]),
                 call(200, 70_000, parsed=False), call(250, 80_000, paths=["/w/amb/x"]), call(300, 95_000, paths=[OWN])]
        got = ot.excluded(calls, [run(RUN1_START_OFFSET, 400, 50_000, 100_000)], S, "relay", RESULTS, HOME)
        self.assertEqual((got["parts"], got["unknown_calls"]), ([(60_000, 95_000)], 3))

    def test_a_later_foreign_call_does_not_reopen_an_open_stretch(self):
        calls = [call(100, 60_000, paths=[FOREIGN]), call(150, 70_000, paths=[FOREIGN]),
                 call(200, 80_000, paths=[OWN]), call(250, 90_000, tasks=["ops-1a2b3c"])]
        got = ot.excluded(calls, [run(RUN1_START_OFFSET, 300, 50_000, 100_000)], S, "relay", RESULTS, HOME)
        self.assertEqual(got["parts"], [(60_000, 80_000), (90_000, 100_000)])
        self.assertEqual([s["open"]["record_offset"] for s in got["stretches"]], [100, 250])

    def test_stretch_spanning_runs_takes_run_bounds_between_them(self):
        calls = [call(100, 60_000, paths=[FOREIGN]), call(700, 400_000, paths=[OWN])]
        runs = [run(RUN1_START_OFFSET, 200, 50_000, 90_000), run(300, 400, 200_000, 250_000),
                run(600, 800, 380_000, 420_000)]
        got = ot.excluded(calls, runs, S, "relay", RESULTS, HOME)
        self.assertEqual(got["by_run"], {(1, RUN1_START_OFFSET): [(60_000, 90_000)], (1, 300): [(200_000, 250_000)],
                                         (1, 600): [(380_000, 400_000)]})

    def test_calls_out_of_record_order_are_refused(self):
        with self.assertRaises(ValueError):
            ot.excluded([call(200, 1), call(100, 2)], [], S, "relay", RESULTS, HOME)

    def test_another_sessions_runs_are_refused(self):
        other = {**run(300, 400, 0, 1), "session_id": "child"}
        with self.assertRaises(ValueError):
            ot.excluded(BACK_CALLS, [*BACK_RUNS, other], S, "relay", RESULTS, HOME)


if __name__ == "__main__":
    unittest.main()
