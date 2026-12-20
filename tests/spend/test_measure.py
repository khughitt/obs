"""Live tree measurement: per-file ownership, exact-window sums at the measurement clock, roots."""
from contextlib import chdir
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from obs.index import db
from obs.observer.reconcile import Deadline
from obs.spend import _measure as measure
from obs.spend import readers
from obs.spend.config import DEFAULTS
from obs.spend.readers import Increment
from spend.test_readers import codex_reader, count, meta, rec, rollout, source_of, user
from support.hq_homes import hq_path
from support.spend_index import index_conn

NATIVE = Path(__file__).resolve().parents[1] / "fixtures/harness-evidence/index/native"

H = 3_600_000
MB = 1_048_576
NOW = 1_800_000_000_000
WINDOW = DEFAULTS["window_hours"]
INFO = DEFAULTS["info_window_hours"]
STALE = DEFAULTS["stale_ms"]
RATES = {"codex": DEFAULTS["codex_s_per_mb"], "claude-code": DEFAULTS["claude_s_per_mb"]}
THRESHOLD = 1_000


def fixed(now=0.0):
    clock = [now]
    return clock, (lambda: clock[0])


def deadline(seconds=DEFAULTS["cycle_seconds"]):
    return Deadline(seconds, clock=fixed()[1])


def late(used, seconds=DEFAULTS["cycle_seconds"]):
    """A cycle deadline of which `used` seconds went before the first read (discovery)."""
    clock, now = fixed()
    out = Deadline(seconds, clock=now)
    clock[0] = used
    return out


def inc(responses=(), sessions=(("s1", None),), end=10, eof=True, **extra):
    return Increment([tuple(r) for r in responses], [tuple(s) for s in sessions], [],
                     extra.pop("state", {"decoder": {"next_offset": end}}), end, eof, **extra)


def entry(responses, sessions=(("s1", None),), observed_at=NOW, eof_at=NOW, harness="codex",
          codex_home=".codex", **extra):
    return {"device": 1, "inode": 1, "size": 10, "offset": 10, "reader_state": {},
            "observed_at": observed_at, "eof_at": eof_at, "starve_streak": 0, "starve_reason": None,
            "oversized": False, "responses": [list(r) for r in responses],
            "sessions": [list(s) for s in sessions], "harness": harness,
            "codex_home": codex_home, "first_seen_ms": NOW, **extra}


class Fake:
    """Readers keyed by harness, answering each path from a queue of increments."""

    def __init__(self, plan=None, clock=None, cost=0.0):
        self.plan = {str(k): list(v) for k, v in (plan or {}).items()}
        self.calls = []
        self.clock, self.cost = clock, cost

    def _next(self, path, offset, state, extra):
        self.calls.append((str(path), offset, state, extra))
        if self.clock is not None:
            self.clock[0] += self.cost
        queue = self.plan.get(str(path))
        if not queue:
            raise AssertionError(f"unexpected read of {path}")
        return queue.pop(0)

    def codex(self, path, offset, state, deadline, slice_bytes, reserve_s, s_per_mb, admit_factor,
              cycle_seconds, *, allowance, info):
        return self._next(path, offset, state, {"s_per_mb": s_per_mb, "allowance": allowance})

    def claude(self, path, source, state, deadline, reserve_s, est_seconds):
        offset = (state.get("decoder") or {}).get("next_offset", 0)
        return self._next(path, offset, state, {"source": source, "est_seconds": est_seconds})

    def readers(self):
        return {"codex": self.codex, "claude-code": self.claude}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.index_dir = self.dir / "index"
        make_index(self.index_dir, [])

    def file(self, name, size=10):
        path = self.dir / name
        path.write_bytes(b"x" * size)
        return path

    def cycle(self, state, found, fake, now=NOW, dl=None, cfg=None, index_dir=None, rates=RATES):
        with mock.patch.object(measure, "discover", return_value=found):
            return measure.cycle_measure({}, state, now, cfg or dict(DEFAULTS), dl or deadline(),
                                         fake.readers(), rates,
                                         index_dir=index_dir or self.index_dir, discovered=[])


class UpdateFileTests(Base):
    def test_response_update_replaces(self):
        path = self.file("a.jsonl")
        first = measure.update_file(None, path, inc([("r1", NOW, 100, 90)]), NOW)
        second = measure.update_file(first, path, inc([("r1", NOW, 150, 90), ("r2", NOW, 5, 1)], end=20),
                                     NOW + 1)
        self.assertEqual(sorted(second["responses"]), [["r1", NOW, 150, 90], ["r2", NOW, 5, 1]])
        self.assertEqual((second["offset"], second["observed_at"], second["eof_at"]), (20, NOW + 1, NOW + 1))

    def test_partial_read_sets_observed_not_eof_and_streak(self):
        path = self.file("a.jsonl")
        info = path.stat()
        first = measure.update_file(None, path, inc([("r1", NOW, 1, 1)]), NOW)
        self.assertEqual((first["device"], first["inode"], first["size"]),
                         (info.st_dev, info.st_ino, info.st_size))
        partial = measure.update_file(first, path, inc(end=15, eof=False), NOW + 1)
        self.assertEqual((partial["observed_at"], partial["eof_at"]), (NOW + 1, NOW))
        cancelled = measure.update_file(partial, path, inc(sessions=(), end=15, eof=False,
                                                           cancelled=True), NOW + 2)
        cancelled = measure.update_file(cancelled, path, inc(sessions=(), end=15, eof=False,
                                                             cancelled=True), NOW + 3)
        self.assertEqual((cancelled["observed_at"], cancelled["eof_at"], cancelled["starve_streak"]),
                         (NOW + 1, NOW, 2))
        self.assertEqual(cancelled["sessions"], [["s1", None]])
        progress = measure.update_file(cancelled, path, inc(end=16, eof=False), NOW + 4)
        self.assertEqual(progress["starve_streak"], 0)


class TreeSumTests(Base):
    def sums(self, files, roots=None, now=NOW):
        roots = roots or {"codex:s1": ("s1", True)}
        return measure.tree_sums(files, roots, now, WINDOW, INFO, STALE)

    def test_expiry_applies_to_unread_file(self):
        # Read to EOF at NOW, never again: at the new clock its response ages out exactly.
        files = {"a": entry([("r1", NOW - H, 500, 1), ("r2", NOW, 7, 1)], observed_at=NOW, eof_at=NOW)}
        later = NOW - H + WINDOW * H
        tree = self.sums(files, now=later)["codex:s1"]
        self.assertEqual((tree["value"], tree["measured_at"], tree["complete"]), (7, later, False))
        tree = self.sums(files, now=later - 1)["codex:s1"]
        self.assertEqual(tree["value"], 507)

    def test_window_boundaries_exact(self):
        files = {"a": entry([("old", NOW - WINDOW * H, 1000, 1), ("in", NOW - WINDOW * H + 1, 1, 1),
                             ("six", NOW - INFO * H + 1, 10, 3), ("edge6", NOW - INFO * H, 100, 2),
                             ("future", NOW + 1, 10_000, 9)])}
        tree = self.sums(files)["codex:s1"]
        self.assertEqual((tree["value"], tree["value_info"]), (111, 10))
        self.assertEqual((tree["last_context_tokens"], tree["responses_last_hour"]), (3, 0))

    def test_resume_copy_repeated_ids_count_once(self):
        files = {"a": entry([("r1", NOW, 100, 1), ("r2", NOW, 10, 1)], observed_at=NOW - 5),
                 "b": entry([("r1", NOW, 120, 1), ("r2", NOW, 10, 1), ("r3", NOW, 1, 1)],
                            sessions=(("s2", "s1"), ("s1", None)), observed_at=NOW)}
        roots = {"codex:s1": ("s1", True), "codex:s2": ("s1", True)}
        tree = self.sums(files, roots)["codex:s1"]
        # The owning copy of r1 (file a, first seen) counts: 100, not 120 and not 220.
        self.assertEqual(tree["value"], 111)
        self.assertEqual((tree["children"], tree["observed_at"], tree["complete"]), (1, NOW - 5, True))

    def test_controller_diagnostics_from_root_session_files(self):
        files = {"a": entry([("r1", NOW - 2 * H, 5, 50), ("r2", NOW - H // 2, 7, 60)]),
                 "b": entry([("r3", NOW - 60_000, 11, 900)], sessions=(("c1", "s1"),))}
        roots = {"codex:s1": ("s1", True), "codex:c1": ("s1", True)}
        tree = self.sums(files, roots)["codex:s1"]
        self.assertEqual((tree["last_context_tokens"], tree["responses_last_hour"]), (60, 1))
        self.assertEqual(tree["value"], 23)

    def test_controller_diagnostics_zero_without_root_responses(self):
        files = {"a": entry([("r1", NOW - WINDOW * H - 1, 5, 50)]),
                 "b": entry([("r3", NOW - 60_000, 11, 900)], sessions=(("c1", "s1"),))}
        roots = {"codex:s1": ("s1", True), "codex:c1": ("s1", True)}
        tree = self.sums(files, roots)["codex:s1"]
        self.assertEqual((tree["last_context_tokens"], tree["responses_last_hour"]), (0, 0))
        self.assertEqual(tree["value"], 11)

    def test_shared_response_takes_owning_copy_time(self):
        files = {"a": entry([("r1", NOW - 80 * H, 100, 1)], first_seen_ms=NOW - 10 * H,
                            observed_at=NOW - 5),
                 "b": entry([("r1", NOW - H, 100, 1)], sessions=(("s2", None),),
                            first_seen_ms=NOW - H, observed_at=NOW)}
        roots = {"codex:s1": ("s1", True), "codex:s2": ("s2", True)}
        sums = self.sums(files, roots)
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s2"]["value"]), (0, 0))
        # Symmetric in-window check: owner a's copy is at NOW - 30 h (in 72 h, outside 24 h) while
        # fork b's copy is at NOW - 1 h (inside 24 h); s1 uses a's time (value_info stays 0).
        files["a"] = entry([("r1", NOW - 30 * H, 100, 1)], first_seen_ms=NOW - 10 * H,
                           observed_at=NOW - 5)
        sums = self.sums(files, roots)
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s1"]["value_info"],
                          sums["codex:s2"]["value"]), (100, 0, 0))

    def test_trees_separate_by_harness_and_root(self):
        files = {"a": entry([("r1", NOW, 5, 1)]), "b": entry([("r1", NOW, 7, 1)], harness="claude-code",
                                                            codex_home=None),
                 "c": entry([("r9", NOW, 3, 1)], sessions=(("other", None),))}
        roots = {"codex:s1": ("s1", True), "claude-code:s1": ("s1", True), "codex:other": ("other", True)}
        sums = self.sums(files, roots)
        self.assertEqual({k: v["value"] for k, v in sums.items()},
                         {"codex:s1": 5, "claude-code:s1": 7, "codex:other": 3})
        self.assertEqual((sums["claude-code:s1"]["harness"], sums["claude-code:s1"]["root_session"],
                          sums["claude-code:s1"]["codex_home"]), ("claude-code", "s1", None))

    def test_stale_is_diagnostic_only(self):
        files = {"a": entry([("r1", NOW, 5, 1)], observed_at=NOW - STALE - 1, eof_at=NOW - STALE - 1)}
        tree = self.sums(files)["codex:s1"]
        self.assertEqual((tree["stale"], tree["value"], tree["observed_at"]), (True, 5, NOW - STALE - 1))


class CycleTests(Base):
    def test_reset_with_identical_retained_responses_exact_total(self):
        path = self.file("a.jsonl", 20)
        fake = Fake({path: [inc([("r1", NOW, 100, 1), ("r2", NOW, 10, 1)], end=20,
                                state={"old": True})]})
        state = {}
        found = [("codex", path, ".codex")]
        self.cycle(state, found, fake)
        replacement = self.dir / "new.jsonl"
        replacement.write_bytes(b"y" * 30)
        os.replace(replacement, path)
        fake.plan[str(path)] = [inc([("r1", NOW, 100, 1), ("r2", NOW, 10, 1), ("r3", NOW, 1, 1)], end=30)]
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(fake.calls[-1][1:3], (0, {}))
        self.assertEqual(sums["codex:s1"]["value"], 111)
        self.assertEqual(state["files"][str(path)]["inode"], path.stat().st_ino)
        self.assertTrue(sums["codex:s1"]["complete"])
        self.assertEqual((coverage["files_unfinished"], coverage["trees_unfinished"]), (0, []))

    def test_duplicate_copy_owner_reset_exact_total(self):
        # A and B are separate roots that both hold r1; it counts once, in the first-seen
        # holder's tree (A, then B by path on equal first sight), and passes to B when A loses it.
        a, b = self.file("a.jsonl", 20), self.file("b.jsonl", 20)
        fake = Fake({a: [inc([("r1", NOW, 100, 1)], end=20)],
                     b: [inc([("r1", NOW, 100, 1)], sessions=(("s2", None),), end=20)]})
        state = {}
        found = [("codex", a, ".codex"), ("codex", b, ".codex")]
        sums, _, _, _ = self.cycle(state, found, fake)
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s2"]["value"]), (100, 0))
        a.write_bytes(b"")  # truncated in place: same inode, size below the saved offset
        fake.plan[str(a)] = [inc([], end=0)]
        fake.plan[str(b)] = [inc([], sessions=(("s2", None),), end=20)]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual([call[1:3] for call in fake.calls if call[0] == str(a)][-1], (0, {}))
        self.assertEqual(state["files"][str(a)]["responses"], [])
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s2"]["value"]), (0, 100))

    def test_fork_inherited_history_counts_once_in_source_tree(self):
        source, fork = self.file("source.jsonl", 20), self.file("fork.jsonl", 30)
        fake = Fake({source: [inc([("r1", NOW - 10, 100, 1), ("r2", NOW - 9, 10, 1)], sessions=(("src", None),),
                                  end=20)]})
        state = {}
        self.cycle(state, [("codex", source, ".codex")], fake)
        # The fork is its own root, first seen a cycle later, replaying r1 (with new tokens: the
        # owning copy's value counts, here the source's)
        # and r2, then its own r3.
        fake.plan[str(source)] = [inc([], sessions=(), end=20, eof=False, cancelled=True)]
        fake.plan[str(fork)] = [inc([("r1", NOW - 10, 150, 1), ("r2", NOW - 9, 10, 1), ("r3", NOW, 1, 1)],
                                    sessions=(("fork", None), ("src", None)), end=30)]
        found = [("codex", source, ".codex"), ("codex", fork, ".codex")]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(state["files"][str(fork)]["first_seen_ms"], NOW + 1)
        self.assertEqual(state["files"][str(source)]["first_seen_ms"], NOW)
        self.assertEqual((sums["codex:src"]["value"], sums["codex:fork"]["value"]), (110, 1))

    def test_first_seen_kept_for_unread_files_and_across_reset(self):
        a, b = self.file("a.jsonl", 20), self.file("b.jsonl", 20)
        state = {}
        found = [("codex", a, ".codex"), ("codex", b, ".codex")]
        clock, read = fixed()
        cost = DEFAULTS["cycle_seconds"] - DEFAULTS["publish_reserve_seconds"]
        fake = Fake({a: [inc([("r1", NOW, 100, 1)], end=20)]}, clock=clock, cost=cost)
        self.cycle(state, found, fake, dl=Deadline(DEFAULTS["cycle_seconds"], clock=read))
        self.assertNotIn(str(b), state["files"])  # discovered, not read
        clock[0] = 0.0
        fake.cost = 0.0
        a.write_bytes(b"y" * 5)
        fake.plan[str(a)] = [inc([("r1", NOW, 100, 1)], end=5)]
        fake.plan[str(b)] = [inc([("r1", NOW, 100, 1)], sessions=(("s2", None),), end=20)]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 5)
        self.assertEqual((state["files"][str(a)]["first_seen_ms"], state["files"][str(b)]["first_seen_ms"]),
                         (NOW, NOW))
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s2"]["value"]), (100, 0))

    def test_shrink_below_scan_position_rereads(self):
        path = self.file("a.jsonl", 50)
        scan = {"scan": {"offset": 10, "scanned_to": 45}}
        fake = Fake({path: [inc([("r1", NOW, 100, 1)], end=10, eof=False, state=scan)]})
        state = {}
        found = [("codex", path, ".codex")]
        self.cycle(state, found, fake)
        path.write_bytes(b"z" * 30)  # still past the offset, but short of the scanned position
        fake.plan[str(path)] = [inc([("r2", NOW, 5, 1)], end=30)]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(fake.calls[-1][1:3], (0, {}))
        self.assertEqual(sums["codex:s1"]["value"], 5)

    def test_reset_not_reread_keeps_old_contributions(self):
        path = self.file("a.jsonl", 20)
        fake = Fake({path: [inc([("r1", NOW, 100, 1)], end=20)]})
        state = {}
        found = [("codex", path, ".codex")]
        self.cycle(state, found, fake)
        path.write_bytes(b"")
        fake.plan[str(path)] = [inc([], sessions=(), end=0, eof=False, cancelled=True)]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        kept = state["files"][str(path)]
        self.assertEqual((kept["offset"], kept["starve_streak"], kept["observed_at"]), (20, 1, NOW))
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s1"]["complete"]), (100, False))

    def test_restart_rereads_with_seed(self):
        path = self.file("a.jsonl", 20)
        fake = Fake({path: [inc([("r1", NOW, 100, 1)], end=20)]})
        state = {}
        found = [("codex", path, ".codex")]
        self.cycle(state, found, fake)
        path.write_bytes(b"x" * 25)
        fake.plan[str(path)] = [Increment(state={"restarted": True, "usage_source": "record"}, end_offset=0,
                                          restart=True),
                                inc([("r9", NOW, 3, 1)], end=25)]
        sums, _, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(fake.calls[-1][1:3], (0, {"restarted": True, "usage_source": "record"}))
        self.assertEqual(sums["codex:s1"]["value"], 3)

    def test_cold_partial_read_crossing(self):
        path = self.file("a.jsonl", 100)
        fake = Fake({path: [inc([("r1", NOW - 5, 5 * THRESHOLD, 1)], end=40, eof=False)]})
        sums, coverage, _, _ = self.cycle({}, [("codex", path, ".codex")], fake)
        tree = sums["codex:s1"]
        self.assertGreater(tree["value"], THRESHOLD)
        self.assertEqual((tree["complete"], tree["measured_at"], tree["observed_at"]), (False, NOW, NOW))
        self.assertEqual((coverage["files_unfinished"], coverage["trees_unfinished"]), (1, ["codex:s1"]))

    def test_partial_progress_after_ten_minutes(self):
        path = self.file("a.jsonl", 100)
        earlier = NOW - 12 * 60_000
        state = {"files": {str(path): entry([("r1", earlier, 600, 1)], observed_at=earlier,
                                            eof_at=earlier, offset=40, size=100, reader_state={"decoder": {"next_offset": 40}},
                                            device=path.stat().st_dev, inode=path.stat().st_ino)}}
        fake = Fake({path: [inc([("r2", NOW - 1, 600, 1)], end=70, eof=False)]})
        sums, _, _, _ = self.cycle(state, [("codex", path, ".codex")], fake)
        self.assertEqual(fake.calls[0][1], 40)
        tree = sums["codex:s1"]
        self.assertEqual((tree["observed_at"], tree["value"], tree["complete"]), (NOW, 1200, False))
        self.assertGreater(tree["value"], THRESHOLD)

    def test_untouched_stale_file_lower_bound(self):
        path = self.file("a.jsonl", 100)
        earlier = NOW - 15 * 60_000
        responses = [("gone", NOW - WINDOW * H - 1, 9_000, 1), ("kept", NOW - 2 * H, 40, 1),
                     ("recent", earlier, 2, 1)]
        state = {"files": {str(path): entry(responses, observed_at=earlier, eof_at=earlier)}}
        fake = Fake()
        sums, coverage, _, _ = self.cycle(state, [("codex", path, ".codex")], fake, dl=deadline(0.0))
        self.assertEqual(fake.calls, [])
        tree = sums["codex:s1"]
        self.assertEqual((tree["value"], tree["complete"], tree["observed_at"], tree["measured_at"]),
                         (42, False, earlier, NOW))
        self.assertEqual(coverage["files_unfinished"], 1)

    def test_starved_file_listed_after_streak(self):
        path, big = self.file("a.jsonl", 100), self.file("b.jsonl", 100)
        cancel = inc([], sessions=(), end=10, eof=False, cancelled=True)
        fake = Fake({path: [inc([("r1", NOW, 1, 1)], end=10, eof=False)] + [cancel] * 3,
                     big: [inc([], sessions=(("s2", None),), end=0, eof=False, oversized=True)] * 4})
        state = {}
        found = [("claude-code", path, None), ("codex", big, ".codex")]
        listed = []
        for cycle in range(4):
            sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + cycle)
            listed.append(coverage["files_starved"])
            self.assertFalse(sums["claude-code:s1"]["complete"])
        oversized = {"path": str(big), "reason": "record_too_large", "root": "codex:s2"}
        self.assertEqual(listed[0], [oversized])
        self.assertEqual(listed[2], [oversized])
        self.assertEqual(listed[3], [{"path": str(path), "reason": "cancelled", "root": "claude-code:s1"},
                                     oversized])

    def test_claude_estimate_uses_rate_and_unadmissible_is_starved(self):
        # At 10 s per MiB a full allowance (20 - 4 s) admits 1.6 MiB of transcript.
        rates = dict(RATES, **{"claude-code": 10.0})
        path = self.file("a.jsonl", MB)
        fake = Fake({path: [inc([("r1", NOW, 1, 1)], end=MB, state={"decoder": {"next_offset": MB}})]})
        state = {}
        found = [("claude-code", path, None)]
        self.cycle(state, found, fake, rates=rates)
        self.assertAlmostEqual(fake.calls[0][3]["est_seconds"], 10.0)
        info = path.stat()
        self.assertEqual(fake.calls[0][3]["source"], {"path": str(path), "size": info.st_size,
                                                      "identity": {"device": info.st_dev,
                                                                   "inode": info.st_ino}})
        with path.open("ab") as handle:
            handle.write(b"x" * (2 * MB))
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 1, rates=rates)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(coverage["files_starved"],
                         [{"path": str(path), "reason": "record_too_large", "root": "claude-code:s1"}])
        self.assertEqual((sums["claude-code:s1"]["value"], sums["claude-code:s1"]["complete"]), (1, False))
        self.assertEqual(state["files"][str(path)]["offset"], MB)

    def test_claude_file_over_the_cycle_allowance_starves_after_streak(self):
        # 10 s per MiB: a 1 MiB file needs 10 s, within a full allowance (16 s) but not within
        # the 9 s a cycle leaves when discovery took 7 s. It never named a session: no tree.
        rates = dict(RATES, **{"claude-code": 10.0})
        path = self.file("a.jsonl", MB)
        fake = Fake()
        state = {}
        listed = []
        for cycle in range(DEFAULTS["starve_cycles"] + 1):
            _, coverage, _, _ = self.cycle(state, [("claude-code", path, None)], fake, now=NOW + cycle,
                                     dl=late(7.0), rates=rates)
            listed.append(coverage["files_starved"])
        self.assertEqual(fake.calls, [])  # the reader is not asked for a read it cannot admit
        starved = [{"path": str(path), "reason": "over_budget", "root": None}]
        self.assertEqual(listed, [[], [], starved, starved])
        self.assertEqual(state["files"][str(path)]["starve_streak"], DEFAULTS["starve_cycles"] + 1)
        fake.plan[str(path)] = [inc([("r1", NOW, 1, 1)], end=MB, state={"decoder": {"next_offset": MB}})]
        _, coverage, _, _ = self.cycle(state, [("claude-code", path, None)], fake, now=NOW + 9, rates=rates)
        self.assertEqual((coverage["files_starved"], state["files"][str(path)]["starve_streak"]), ([], 0))

    def test_codex_file_over_the_cycle_allowance_starves_after_streak(self):
        # A 1 MiB record at 10 s/MiB (admit_factor 1) costs 10 s: fits a full 16 s cycle, not the
        # 9 s allowance left after 7 s of discovery.
        path = self.file("a.jsonl", 0)
        path.write_bytes(b"x" * (MB - 1) + b"\n")
        cfg = dict(DEFAULTS, slice_bytes=MB // 2, admit_factor=1.0)
        rates = dict(RATES, codex=10.0)
        state = {}
        listed = []
        with mock.patch.object(measure, "discover", return_value=[("codex", path, ".codex")]), \
                codex_reader(path.parent) as reader, mock.patch.object(reader, "read", wraps=reader.read) as spy:
            for cycle in range(DEFAULTS["starve_cycles"] + 1):
                _, coverage, _, _ = measure.cycle_measure(
                    {}, state, NOW + cycle, cfg, late(7.0), {"codex": spy}, rates,
                    index_dir=self.index_dir, discovered=[])
                listed.append(coverage["files_starved"])
        starved = [{"path": str(path), "reason": "over_budget", "root": None}]
        self.assertEqual(listed, [[], [], starved, starved])
        self.assertEqual({call.kwargs["allowance"] for call in spy.call_args_list},
                         {DEFAULTS["cycle_seconds"] - 7.0 - DEFAULTS["publish_reserve_seconds"]})
        self.assertEqual(state["files"][str(path)]["starve_streak"], DEFAULTS["starve_cycles"] + 1)

    def test_claude_skip_after_other_reads_is_not_starved(self):
        # The file fits the cycle's allowance (8 s of 16 s) but a read before it used 10 s.
        rates = dict(RATES, **{"claude-code": 10.0})
        late_file = self.file("b.jsonl", 8 * MB // 10)
        skip = inc([], sessions=(), end=0, eof=False)
        state = {}
        for cycle in range(DEFAULTS["starve_cycles"] + 1):
            first = self.file(f"a{cycle}.jsonl")  # a new cold file, read first by path
            clock, now = fixed()
            fake = Fake({first: [inc([("q", NOW, 1, 1)], sessions=((f"c{cycle}", None),))],
                         late_file: [skip]}, clock=clock, cost=10.0)
            _, coverage, _, _ = self.cycle(state, [("codex", first, ".codex"), ("claude-code", late_file, None)],
                                     fake, now=NOW + cycle, dl=Deadline(DEFAULTS["cycle_seconds"], clock=now),
                                     rates=rates)
            self.assertEqual([call[0] for call in fake.calls], [str(first), str(late_file)])
            self.assertEqual(coverage["files_starved"], [])
        self.assertEqual(state["files"][str(late_file)]["starve_streak"], 0)

    def test_unattributed_unfinished_file_holds_its_harness_trees(self):
        c, d, a = self.file("c.jsonl"), self.file("d.jsonl"), self.file("a.jsonl")
        found = [("claude-code", c, None), ("claude-code", d, None), ("codex", a, ".codex")]
        fake = Fake({c: [inc([("m1", NOW, 5, 1)], sessions=(("cl", None),))],
                     d: [inc([], sessions=(), end=0, eof=False)],
                     a: [inc([("r1", NOW, 5, 1)])]})
        state = {}
        sums, coverage, _, _ = self.cycle(state, found, fake)
        # d names no session yet, so it may belong to any Claude Code tree: none is complete.
        self.assertEqual((sums["claude-code:cl"]["complete"], sums["codex:s1"]["complete"]), (False, True))
        self.assertEqual(coverage["trees_unfinished"], ["claude-code:cl"])
        fake.plan = {str(c): [inc([], sessions=(("cl", None),))],
                     str(d): [inc([("n1", NOW, 1, 1)], sessions=(("d1", None),))],
                     str(a): [inc([], end=10)]}
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual((sums["claude-code:cl"]["complete"], coverage["trees_unfinished"]), (True, []))

    def test_new_file_counts_only_window(self):
        path = self.file("a.jsonl")
        responses = [("r80", NOW - 80 * H, 10_000, 1), ("r30", NOW - 30 * H, 1000, 1), ("r20", NOW - 20 * H, 100, 1), ("r5", NOW - 5 * H, 10, 1),
                     ("now", NOW - 1, 1, 4)]
        fake = Fake({path: [inc(responses)]})
        state = {}
        sums, _, _, _ = self.cycle(state, [("codex", path, ".codex")], fake)
        tree = sums["codex:s1"]
        self.assertEqual((tree["value"], tree["value_info"], tree["responses_last_hour"],
                          tree["last_context_tokens"]), (1111, 111, 1, 4))
        # Contributions are kept for the 72 h window plus one hour, no longer.
        self.assertEqual(sorted(r[0] for r in state["files"][str(path)]["responses"]), ["now", "r20", "r30", "r5"])

    def test_oldest_read_first_ordering(self):
        paths = [self.file(f"{name}.jsonl") for name in ("new", "old", "mid")]
        clock, read = fixed()
        dl = Deadline(DEFAULTS["cycle_seconds"], clock=read)
        cost = DEFAULTS["cycle_seconds"] - DEFAULTS["publish_reserve_seconds"]
        state = {"files": {str(paths[1]): entry([], observed_at=NOW - 100, eof_at=NOW - 100),
                           str(paths[2]): entry([], observed_at=NOW - 50, eof_at=NOW - 50)}}
        for path in paths[1:]:
            info = path.stat()
            state["files"][str(path)].update(device=info.st_dev, inode=info.st_ino)
        fake = Fake({path: [inc(end=10)] for path in paths}, clock=clock, cost=cost)
        found = [("codex", path, ".codex") for path in paths]
        # A file never read sorts first; then the oldest observation.
        self.cycle(state, found, fake, dl=dl)
        self.assertEqual([call[0] for call in fake.calls], [str(paths[0])])
        clock[0] = 0.0
        self.cycle(state, found, fake, now=NOW + 1, dl=Deadline(DEFAULTS["cycle_seconds"], clock=read))
        self.assertEqual([call[0] for call in fake.calls], [str(paths[0]), str(paths[1])])

    def test_files_left_window_dropped(self):
        path = self.file("a.jsonl")
        state = {"files": {"/gone.jsonl": entry([("r1", NOW, 5, 1)])}}
        fake = Fake({path: [inc([("r2", NOW, 3, 1)])]})
        sums, coverage, _, _ = self.cycle(state, [("codex", path, ".codex")], fake)
        self.assertEqual(list(state["files"]), [str(path)])
        self.assertEqual((sums["codex:s1"]["value"], coverage["files_seen"]), (3, 1))

    def test_rate_samples_kept_per_codex_home(self):
        path = self.file("a.jsonl")
        sample = {"at_ms": NOW, "balance": 5.0, "weekly_used_percent": 1.0}
        increment = inc([("r1", NOW, 1, 1)])
        increment.rate_samples = [sample]
        state = {}
        self.cycle(state, [("codex", path, ".codex-work")], Fake({path: [increment]}))
        self.assertEqual(state["samples"], {".codex-work": [sample]})


class RootTests(Base):
    def test_grandchild_dormant_ancestors_resolved_via_index(self):
        conn, add_session, _ = index_conn(self)
        add_session("codex", "R")
        add_session("codex", "P", "R")
        files = {"c": entry([("r1", NOW, 5, 1)], sessions=(("C", "P"),))}
        cached = {}
        roots = measure.resolve_roots(files, conn, cached)
        self.assertEqual(roots, {"codex:C": ("R", True)})
        self.assertEqual(cached, {"codex:C": ["R", True]})
        tree = measure.tree_sums(files, roots, NOW, WINDOW, INFO, STALE)
        self.assertEqual(list(tree), ["codex:R"])
        self.assertEqual((tree["codex:R"]["root_resolved"], tree["codex:R"]["root_session"]), (True, "R"))

        class Refusing:
            def execute(self, *args):
                raise AssertionError("a cached root reads the index")
        self.assertEqual(measure.resolve_roots(files, Refusing(), cached), {"codex:C": ("R", True)})

    def test_live_pairs_resolve_and_cached_roots_skip_index(self):
        conn, _, _ = index_conn(self)
        files = {"a": entry([], sessions=(("W", "R"),)), "b": entry([], sessions=(("R", None),))}
        cached = {}
        self.assertEqual(measure.resolve_roots(files, conn, cached),
                         {"codex:W": ("R", True), "codex:R": ("R", True)})

        class Refusing:
            def execute(self, *args):
                raise AssertionError("cached roots read the index")
        self.assertEqual(measure.resolve_roots(files, Refusing(), cached),
                         {"codex:W": ("R", True), "codex:R": ("R", True)})

    def test_live_null_parent_overridden_by_index_parent(self):
        conn, add_session, _ = index_conn(self)
        add_session("codex", "R")
        add_session("codex", "W", "R")
        files = {"w": entry([], sessions=(("W", None),))}
        cached = {}
        self.assertEqual(measure.resolve_roots(files, conn, cached), {"codex:W": ("R", True)})
        self.assertEqual(cached, {"codex:W": ["R", True]})
        # Another live file naming the real parent wins over a null one as well.
        conn2, _, _ = index_conn(self)
        files = {"w": entry([], sessions=(("W", None),)), "x": entry([], sessions=(("W", "R"), ("R", None)))}
        self.assertEqual(measure.resolve_roots(files, conn2, {})["codex:W"], ("R", True))

    def test_cached_root_invalidated_when_parent_appears(self):
        conn, add_session, _ = index_conn(self)
        files = {"w": entry([], sessions=(("W", None),))}
        cached = {}
        self.assertEqual(measure.resolve_roots(files, conn, cached), {"codex:W": ("W", True)})
        self.assertEqual(cached, {"codex:W": ["W", True]})
        # A live pair later shows W has a parent: the cached root is dropped and re-resolved.
        files["x"] = entry([], sessions=(("W", "R"), ("R", None)))
        self.assertEqual(measure.resolve_roots(files, conn, cached)["codex:W"], ("R", True))
        self.assertEqual(cached["codex:W"], ["R", True])
        # The index later shows the cached root R has a parent, read for another session.
        add_session("codex", "Q")
        add_session("codex", "R", "Q")
        files["n"] = entry([], sessions=(("N", "gone"),))
        roots = measure.resolve_roots(files, conn, cached)
        self.assertEqual((roots["codex:W"], roots["codex:R"]), (("Q", True), ("Q", True)))

    def test_unknown_ancestry_marked_unresolved(self):
        conn, add_session, _ = index_conn(self)
        files = {"c": entry([("r1", NOW, 5, 1)], sessions=(("C", "P"),))}
        cached = {"codex:stale": ["X", True]}
        roots = measure.resolve_roots(files, conn, cached)
        self.assertEqual(roots, {"codex:C": ("C", False)})
        self.assertEqual(cached, {})  # unresolved is not cached; departed sessions are pruned
        tree = measure.tree_sums(files, roots, NOW, WINDOW, INFO, STALE)["codex:C"]
        self.assertFalse(tree["root_resolved"])
        add_session("codex", "P")
        self.assertEqual(measure.resolve_roots(files, conn, cached), {"codex:C": ("P", True)})

    def test_unresolved_open_root_resolved_through_index(self):
        """R -> U -> C: C is live, U (an open episode's unresolved root) is a dormant middle
        ancestor named by no file, indexed with parent R; R is not indexed yet."""
        conn, add_session, _ = index_conn(self)
        add_session("codex", "U", "R")
        files = {"c": entry([], sessions=(("C", "U"),))}
        cached = {}
        roots = measure.resolve_roots(files, conn, cached, unresolved=[("codex", "U")])
        self.assertEqual(roots, {"codex:C": ("U", False), "codex:U": ("U", False)})
        self.assertEqual(cached, {})
        add_session("codex", "R")
        roots = measure.resolve_roots(files, conn, cached, unresolved=[("codex", "U")])
        self.assertEqual(roots, {"codex:C": ("R", True), "codex:U": ("R", True)})
        self.assertEqual(cached, {"codex:C": ["R", True], "codex:U": ["R", True]})

        class Refusing:
            def execute(self, *args):
                raise AssertionError("a cached root reads the index")
        # C's file has left; U, in no file, stays cached while it is asked for.
        roots = measure.resolve_roots({}, Refusing(), cached, unresolved=[("codex", "U")])
        self.assertEqual((roots, cached), ({"codex:U": ("R", True)}, {"codex:U": ["R", True]}))


def make_index(path, sessions):
    """An index built by obs's own schema holding `(harness, session, parent)` rows."""
    conn = db.open_index(path)
    try:
        conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                     "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                     "malformed_lines, indexed_schema, extractors) VALUES (1, 'h', '/f', 1, 1, 1, 1, 1, "
                     "NULL, 'none', '{}', 0, 0, ?, '')", (db.FILE_SCHEMA,))
        for harness, session, parent in sessions:
            conn.execute("INSERT INTO sessions VALUES (1, ?, ?, 'p', 'main', '/c', 'cli', 'm', ?, NULL, "
                         "0, 1, 0, 9999, 0, 0, 0, 0, 0, 0.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)",
                         (harness, session, parent))
    finally:
        conn.close()


class DiscoveryTests(Base):
    def test_relative_native_file_survives_no_progress_then_catches_up(self):
        relative = Path(".codex/sessions/rollout-one.jsonl")
        logical = self.dir / relative
        logical.parent.parent.mkdir()
        physical = self.dir / "physical"
        physical.mkdir()
        logical.parent.symlink_to(physical, target_is_directory=True)
        head = "".join(rollout(1))
        logical.write_text(head + count(200, "900", 11, 1))
        info = logical.stat()
        now = 1794562202000
        env = {"PATH": hq_path(os.defpath), "HOME": str(self.dir), "OBS_CODEX_SESSIONS": str(relative.parent)}
        with chdir(self.dir), codex_reader(logical.parent) as reader:
            rows = measure.discovered_rows(env, 0)
            for blocked in (Increment(cancelled=True), Increment(over_budget=True), Increment()):
                with self.subTest(blocked=blocked):
                    prior = entry([("old-response", now - 1000, 2000, 1)], sessions=(("c1", None),),
                                  device=info.st_dev, inode=info.st_ino, size=len(head), offset=len(head),
                                  reader_state={"usage_source": "count"}, observed_at=now-3000,
                                  eof_at=now-3000, first_seen_ms=now-6000)
                    state = {"files": {str(relative): prior}, "first_seen": {str(relative): now-6000}}
                    def cycle(read):
                        return measure.cycle_measure(env, state, now, DEFAULTS, deadline(), {"codex": read},
                                                     RATES, index_dir=self.index_dir, discovered=rows)

                    stopped = mock.Mock(return_value=blocked)
                    sums, _, _, _ = cycle(stopped)
                    self.assertEqual(stopped.call_args.args[1:3], (0, {}))
                    self.assertEqual(set(state["files"]), {str(logical)})
                    self.assertEqual(state["first_seen"], {str(logical): now-6000})
                    saved = state["files"][str(logical)]
                    for key in ("offset", "reader_state", "sessions", "responses", "observed_at", "eof_at"):
                        self.assertEqual(saved[key], prior[key])
                    self.assertEqual(sums["codex:c1"]["value"], 2000)

                    read = mock.Mock(wraps=reader.read)
                    sums, _, _, _ = cycle(read)
                    self.assertEqual(read.call_args.args[1:3], (0, {}))
                    saved = state["files"][str(logical)]
                    self.assertEqual((saved["offset"], saved["first_seen_ms"]), (info.st_size, now-6000))
                    self.assertEqual(saved["reader_state"]["decoder"]["next_offset"], info.st_size)
                    self.assertEqual(len(saved["responses"]), 2)
                    self.assertEqual(sums["codex:c1"]["value"], 214)

    def test_relative_alias_requires_identity_and_keeps_current_absolute_checkpoint(self):
        path = self.file("rollout-one.jsonl")
        relative = path.name
        info = path.stat()
        cases = ((0, None, NOW), (info.st_ino, info.st_ino, NOW-5),
                 (info.st_ino, info.st_ino, NOW-15), (info.st_ino, 0, NOW-15))
        for legacy_inode, absolute_inode, absolute_seen in cases:
            with self.subTest(legacy_inode=legacy_inode, absolute_inode=absolute_inode, seen=absolute_seen), chdir(self.dir):
                prior = entry([("relative", NOW, 20, 1)], device=info.st_dev, inode=legacy_inode,
                              reader_state={"usage_source": "count"}, first_seen_ms=NOW-10)
                state = {"files": {relative: prior}, "first_seen": {}}
                if absolute_inode is not None:
                    state["files"][str(path)] = entry([("absolute", NOW, 50, 1)],
                                device=info.st_dev, inode=absolute_inode, first_seen_ms=absolute_seen)
                    state["first_seen"][str(path)] = absolute_seen
                self.cycle(state, [("codex", path, ".codex")], Fake(), dl=deadline(0))
                if absolute_inode is None:
                    self.assertEqual(state["files"], {})
                    self.assertEqual(state["first_seen"], {str(path): NOW})
                else:
                    self.assertEqual(set(state["files"]), {str(path)})
                    selected = state["files"][str(path)]
                    owner = "absolute" if absolute_inode == info.st_ino else "relative"
                    self.assertEqual([row[0] for row in selected["responses"]], [owner])
                    expected_seen = min(NOW-10, absolute_seen) if owner == "absolute" else NOW-10
                    self.assertEqual(state["first_seen"], {str(path): expected_seen})

    def test_replaced_checkpoint_then_late_usage_record_replays_once(self):
        path = self.file("rollout.jsonl")
        original = "".join(rollout(1))
        path.write_text(original)
        cfg = dict(DEFAULTS, slice_bytes=500)

        def measured(reader, prior):
            return measure._measure_file("codex", path, path.stat(), prior, deadline(),
                                        {"codex": reader}, cfg, RATES, NOW, 12.)

        with codex_reader(path.parent) as reader:
            prior, _ = measured(reader.read, None)
            # A checkpoint written before the live append mode must rebuild from the new file.
            client = reader._session.open()
            list(client.events(source_of(path), harness="codex"))
            prior["reader_state"]["decoder"] = client.checkpoint
            usage = rec("token_usage_record", {"response_id": "r", "usage": {"input_tokens": 8,
                        "output_tokens": 2, "cached_input_tokens": 0}})
            path.write_text(original.replace('"c1"', '"replacement"') + user("x" * 300) * 5 + usage)

            def cancelled(path, offset, state, *args, **kwargs):
                if offset == 0:
                    return Increment(cancelled=True)
                return reader.read(path, offset, state, *args, **kwargs)

            stopped, _ = measured(cancelled, prior)
            for key in ("offset", "responses", "reader_state", "sessions"):
                self.assertEqual(stopped[key], prior[key])
            current, out = measured(reader.read, prior)
            self.assertTrue(out.at_eof)
            self.assertEqual([row[0] for row in current["responses"]], ["r"])
            self.assertEqual(current["sessions"], [["replacement", None]])
            self.assertEqual([s["balance"] for s in out.rate_samples], [1000.])

    def test_repeated_restart_of_the_same_kind_is_bounded(self):
        path = self.file("rollout.jsonl")
        for state in ({}, {"decoder": {"usage_source": "record"}}):
            with self.subTest(state=state):
                read = mock.Mock(return_value=Increment(state=state, restart=True))
                with self.assertRaisesRegex(ValueError, "restart"):
                    measure._measure_file("codex", path, path.stat(), None, deadline(),
                                          {"codex": read}, DEFAULTS, RATES, NOW, 12.)
                self.assertEqual(read.call_count, 2)

    def test_old_native_state_restarts_cleanly_with_late_record_usage(self):
        head = "".join(rollout(1))
        usage = rec("token_usage_record", {"response_id": "r", "usage": {"input_tokens": 8,
                    "output_tokens": 2, "cached_input_tokens": 0}})
        path = self.file("rollout.jsonl")
        path.write_text(head + usage)
        info = path.stat()
        prior = entry([("old", NOW, 3, 1)], device=info.st_dev, inode=info.st_ino,
                      offset=len(head), reader_state={"usage_source": "count"})
        with codex_reader(path.parent) as reader:
            for size in (len(head), info.st_size):
                with self.subTest(slice_bytes=size):
                    measured, out = measure._measure_file("codex", path, info, prior, deadline(),
                            {"codex": reader.read}, dict(DEFAULTS, slice_bytes=size), RATES, NOW, 12.)
                    self.assertTrue(out.at_eof)
                    self.assertEqual([r[0] for r in measured["responses"]], ["r"])
                    self.assertEqual([s["balance"] for s in out.rate_samples], [1000.])
            stopped, _ = measure._measure_file("codex", path, info, prior, deadline(0),
                            {"codex": reader.read}, DEFAULTS, RATES, NOW, 0.)
            self.assertEqual(stopped["responses"], prior["responses"])

    def test_codex_home_attributed(self):
        home = self.dir / "home"
        personal = home / ".codex/sessions/2026/11/16/rollout-a.jsonl"
        work = home / ".codex-work/sessions/2026/11/16/rollout-b.jsonl"
        old = home / ".codex/archived_sessions/rollout-old.jsonl"
        for path in (personal, work, old):
            path.parent.mkdir(parents=True)
            path.write_text("{}\n")
        now = personal.stat().st_mtime_ns // 1_000_000
        os.utime(old, ns=((now - WINDOW * H - 1) * 1_000_000,) * 2)
        env = {"PATH": hq_path(os.defpath), "HOME": str(home)}
        found = measure.discover(env, now, WINDOW, discovered=measure.discovered_rows(env, now - WINDOW * H))
        self.assertEqual(sorted(found), [("codex", personal, ".codex"), ("codex", work, ".codex-work")])
        state = {}
        fake = Fake({personal: [inc([("r1", now, 5, 1)])],
                     work: [inc([("r2", now, 7, 1)], sessions=(("w", None),))]})
        with mock.patch.object(measure, "discover", return_value=found):
            sums, _, _, _ = measure.cycle_measure({}, state, now, dict(DEFAULTS), deadline(), fake.readers(), RATES,
                                            index_dir=self.index_dir, discovered=[])
        self.assertEqual((sums["codex:s1"]["codex_home"], sums["codex:w"]["codex_home"]), (".codex", ".codex-work"))

    def test_discovery_and_retention_follow_72h(self):
        home = self.dir / "home"
        recent = home / ".codex/sessions/2026/11/16/rollout-recent.jsonl"
        stale = home / ".codex/sessions/2026/11/16/rollout-stale.jsonl"
        for path in (recent, stale):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        for path, hours in ((recent, 71), (stale, 73)):
            os.utime(path, ns=((NOW - hours * H) * 1_000_000,) * 2)
        env = {"PATH": hq_path(os.defpath), "HOME": str(home)}
        found = measure.discover(env, NOW, DEFAULTS["window_hours"], discovered=measure.discovered_rows(env, NOW - WINDOW * H))
        self.assertEqual(found, [("codex", recent, ".codex")])
        path = self.file("a.jsonl")
        responses = [("gone", NOW - 73 * H - 1, 1000, 1), ("kept", NOW - 72 * H - H // 2, 100, 1),
                     ("in", NOW - 30 * H, 10, 1), ("info", NOW - 5 * H, 1, 1)]
        state = {}
        sums, _, _, _ = self.cycle(state, [("codex", path, ".codex")], Fake({path: [inc(responses)]}))
        self.assertEqual(sorted(r[0] for r in state["files"][str(path)]["responses"]),
                         ["in", "info", "kept"])
        tree = sums["codex:s1"]
        self.assertEqual((tree["value"], tree["value_info"]), (11, 1))
        self.assertEqual((tree["window_hours"], tree["info_window_hours"]), (72, 24))

    def test_claude_files_from_decoder_discovery(self):
        projects = self.dir / "projects/-checkout"
        projects.mkdir(parents=True)
        recent = projects / "0b9f1c2e-1111-4222-8333-444455556666.jsonl"
        old = projects / "0b9f1c2e-1111-4222-8333-777788889999.jsonl"
        for path in (recent, old):
            path.write_bytes((NATIVE / "original-029.jsonl").read_bytes())
        now = recent.stat().st_mtime_ns // 1_000_000
        os.utime(old, ns=((now - WINDOW * H - 1) * 1_000_000,) * 2)
        env = {"PATH": hq_path(os.defpath), "HOME": str(self.dir / "home"), "OBS_CLAUDE_PROJECTS": str(projects.parent)}
        self.assertEqual(measure.discover(env, now, WINDOW, discovered=measure.discovered_rows(env, now - WINDOW * H)),
                         [("claude-code", recent, None)])

    def test_discover_requires_discovered(self):
        with self.assertRaises(TypeError):
            measure.discover({}, NOW, 72)

    def test_real_codex_reader_on_temp_store(self):
        home, claude = self.dir / "home", self.dir / "claude"
        claude.mkdir()
        store = home / ".codex/sessions/2026/11/13"
        store.mkdir(parents=True)
        parent, child = store / "rollout-parent.jsonl", store / "rollout-child.jsonl"
        parent.write_text("".join(rollout(3)))
        child.write_text("".join([meta("kid", thread_source="subagent", source={
            "subagent": {"thread_spawn": {"parent_thread_id": "dormant"}}}), user("go"),
            count(500, "9", 1.0, 30)]))
        index_dir = self.dir / "dormant-index"
        make_index(index_dir, [("codex", "dormant", None)])
        at = 1_794_562_200_000  # the fixture records' clock
        now = at + 60_000
        for path in (parent, child):
            os.utime(path, ns=(now * 1_000_000,) * 2)
        env = {"PATH": hq_path(os.defpath), "HOME": str(home), "OBS_CLAUDE_PROJECTS": str(claude)}
        state = {}

        reader = self.enterContext(codex_reader(store))

        def run(now):
            return measure.cycle_measure(env, state, now, dict(DEFAULTS), deadline(),
                                         {"codex": reader.read}, RATES, index_dir=index_dir,
                                         discovered=measure.discovered_rows(env, now - WINDOW * H))
        sums, coverage, _, _ = run(now)
        self.assertEqual(coverage, {"files_seen": 2, "files_unfinished": 0, "files_starved": [],
                                    "files_malformed": [], "files_unparsed": [],
                                    "trees_unfinished": []})
        self.assertEqual(sorted(sums), ["codex:c1", "codex:dormant"])
        self.assertEqual(sums["codex:c1"]["value"], 3 * 107)
        self.assertEqual((sums["codex:dormant"]["value"], sums["codex:dormant"]["root_resolved"],
                          sums["codex:dormant"]["children"]), (107, True, 1))
        self.assertTrue(all(tree["complete"] for tree in sums.values()))
        self.assertEqual(len(state["samples"][".codex"]), 4)
        with parent.open("a") as handle:
            handle.write(user("more") + count(900, "5", 2.0, 40))
        sums, _, _, _ = run(now + 1)
        self.assertEqual(sums["codex:c1"]["value"], 4 * 107)
        self.assertEqual(state["files"][str(parent)]["offset"], parent.stat().st_size)



class MalformedTests(Base):
    def test_malformed_rate_lines_listed_without_touching_completeness(self):
        a, b = self.file("a.jsonl"), self.file("b.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 50, 1)], end=10, state={"rate_malformed": 2})],
                     b: [inc([("q1", NOW - 5, 50, 1)], sessions=(("s2", None),), end=10)]})
        state = {}
        sums, coverage, _, _ = self.cycle(state, [("codex", a, ".codex"), ("codex", b, ".codex")], fake)
        self.assertEqual(coverage["files_malformed"],
                         [{"path": str(a), "root": "codex:s1", "codex_home": ".codex", "lines": 2}])
        # Only credit samples were lost: token sums stay complete and nothing is unfinished.
        self.assertEqual((coverage["files_starved"], coverage["trees_unfinished"]), ([], []))
        self.assertTrue(sums["codex:s1"]["complete"])
        fake.plan[str(a)] = [inc([], end=10, state={})]  # reread from 0 without the bad line
        fake.plan[str(b)] = [inc([], sessions=(("s2", None),), end=10)]
        _, coverage, _, _ = self.cycle(state, [("codex", a, ".codex"), ("codex", b, ".codex")], fake,
                                 now=NOW + 1)
        self.assertEqual(coverage["files_malformed"], [])


def failed(state, end, error="AttributeError: 'list' object has no attribute 'get' at offset 0"):
    """A Codex decoder source error preserves the caller's resume point."""
    return Increment(state=state, end_offset=end, parse_error=error)


class UnparsedTests(Base):
    def test_parse_error_on_first_line_holds_harness(self):
        a, d = self.file("a.jsonl"), self.file("d.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 50, 1)], end=10)], d: [failed({}, 0)]})
        state = {}
        sums, coverage, held, _ = self.cycle(state, [("codex", a, ".codex"), ("codex", d, ".codex")], fake)
        self.assertEqual(held, {"codex"})
        self.assertEqual(coverage["files_unparsed"], [
            {"path": str(d), "root": None, "codex_home": ".codex",
             "error": "AttributeError: 'list' object has no attribute 'get' at offset 0"}])
        # d may hold any Codex tree's responses: none is complete.
        self.assertEqual((sums["codex:s1"]["complete"], coverage["trees_unfinished"]),
                         (False, ["codex:s1"]))
        kept = state["files"][str(d)]
        self.assertEqual((kept["offset"], kept["reader_state"], kept["sessions"], kept["eof_at"]),
                         (0, {}, [], None))

    def test_parse_error_in_named_file_marks_tree_incomplete(self):
        a = self.file("a.jsonl", 20)
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 50, 1)], end=10, state={"decoder": {"next_offset": 10}})]})
        state = {}
        self.cycle(state, found, fake)
        error = "ValueError: Invalid isoformat string: 'yesterday' at offset 10"
        fake.plan[str(a)] = [failed({"decoder": {"next_offset": 10}}, 10, error)]
        sums, coverage, held, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(coverage["files_unparsed"],
                         [{"path": str(a), "root": "codex:s1", "codex_home": ".codex", "error": error}])
        tree = sums["codex:s1"]
        self.assertEqual((tree["value"], tree["complete"]), (50, False))
        self.assertEqual(coverage["trees_unfinished"], ["codex:s1"])
        self.assertEqual(held, set())  # a named file holds only its own tree
        kept = state["files"][str(a)]
        self.assertEqual((kept["offset"], kept["reader_state"], kept["responses"], kept["sessions"],
                          kept["observed_at"], kept["parse_error"]),
                         (10, {"decoder": {"next_offset": 10}}, [["r1", NOW - 5, 50, 1]], [["s1", None]], NOW, error))

    def test_parse_error_kept_across_skip_and_set_by_attempt(self):
        a = self.file("a.jsonl", 20)
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 50, 1)], end=20, state={"decoder": {"next_offset": 20}})]})
        state = {}
        self.cycle(state, found, fake)
        error = "AttributeError: 'str' object has no attribute 'get' at offset 20"
        a.write_bytes(b"x" * 30)
        fake.plan[str(a)] = [failed({"decoder": {"next_offset": 20}}, 20, error)]
        self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(state["files"][str(a)]["parse_error"], error)
        listed = [{"path": str(a), "root": "codex:s1", "codex_home": ".codex", "error": error}]
        # A cycle with no time to read: the persisted entry keeps the listing.
        _, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 2, dl=deadline(0.0))
        self.assertEqual(coverage["files_unparsed"], listed)
        # A read that neither progresses nor errs (a budget skip) keeps it.
        fake.plan[str(a)] = [inc([], sessions=(), end=20, eof=False, state={"decoder": {"next_offset": 20}})]
        _, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 3)
        self.assertEqual(coverage["files_unparsed"], listed)
        # A read that progresses with no error clears it.
        fake.plan[str(a)] = [inc([("r2", NOW, 5, 1)], end=30, state={"decoder": {"next_offset": 30}})]
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 4)
        self.assertEqual((coverage["files_unparsed"], state["files"][str(a)]["parse_error"]), ([], None))
        self.assertTrue(sums["codex:s1"]["complete"])
        # A shrunk file reread from 0 that fails there: `_attempt` records the error and keeps
        # the old contributions until a reread progresses.
        a.write_bytes(b"x" * 5)
        reset_error = "AttributeError: 'list' object has no attribute 'get' at offset 0"
        fake.plan[str(a)] = [failed({}, 0, reset_error)]
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 5)
        self.assertEqual(fake.calls[-1][1:3], (0, {}))
        kept = state["files"][str(a)]
        self.assertEqual((kept["offset"], kept["parse_error"]), (30, reset_error))
        self.assertEqual(coverage["files_unparsed"],
                         [{"path": str(a), "root": "codex:s1", "codex_home": ".codex",
                           "error": reset_error}])
        self.assertEqual((sums["codex:s1"]["value"], sums["codex:s1"]["complete"]), (55, False))
        fake.plan[str(a)] = [inc([("r3", NOW, 7, 1)], end=5, state={"decoder": {"next_offset": 5}})]
        sums, coverage, _, _ = self.cycle(state, found, fake, now=NOW + 6)
        self.assertEqual((coverage["files_unparsed"], state["files"][str(a)]["parse_error"]), ([], None))
        self.assertEqual(sums["codex:s1"]["value"], 7)


class HeldTests(Base):
    def test_held_names_harnesses_with_an_unfinished_unattributed_file(self):
        a, d = self.file("a.jsonl"), self.file("d.jsonl")
        found = [("codex", a, ".codex"), ("codex", d, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 50, 1)], end=10)],
                     d: [inc([], sessions=(), end=5, eof=False)]})
        state = {}
        _, _, held, _ = self.cycle(state, found, fake)
        self.assertEqual(held, {"codex"})
        fake.plan = {str(a): [inc([], end=10)], str(d): [inc([], sessions=(("s2", None),), end=10)]}
        _, _, held, _ = self.cycle(state, found, fake, now=NOW + 1)
        self.assertEqual(held, set())

    def test_claude_rows_scopes_discovery_to_claude_and_skips_home_with_override(self):
        from obs import decoder
        env = {"PATH": hq_path(), "HOME": "/isolated", "OBS_CLAUDE_PROJECTS": "/chosen"}
        with mock.patch.object(decoder, "discover", return_value=[]) as discover:
            self.assertEqual(measure.discovered_rows(env, -1), [])
        self.assertEqual(discover.call_count, 1)
        self.assertNotIn("home", discover.call_args.kwargs)
        self.assertEqual(discover.call_args.kwargs["since_ms"], -1)
        self.assertEqual({r["harness"] for r in discover.call_args.kwargs["roots"]}, {"claude-code", "codex"})


if __name__ == "__main__":
    unittest.main()
