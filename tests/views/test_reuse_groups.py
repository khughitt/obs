"""Partner groups (spec §5.3, §6 items 7 and 8): a changed file dirties every session in the
partner group of each session it carries. Pairs are found in the build in which the sharing
first appears, from either side, and stay until the store is next rebuilt from scratch."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from obs.index import db
from obs.views import apply, reuse
from support.dashboard_fixtures import add_call
from support.harness_metadata import DECLARATIONS
from support.reuse_fixtures import (
    AGENT, B1, CC, CTL, GROUP_SEEDS, NOW, RANDOM_SEEDS, SEQUENCES, Sequence, Step, add_copy, at,
    fixture_index, random_sequence, restamp, run, scratch_build, turn)
from views.test_reuse_rules import assert_unscanned, explain_warm

LOWER = SEQUENCES["group: a response copied into a lower file under another session id"]
HIGHER = SEQUENCES["group: a response copied into a higher file under another session id"]
# The statements that update the bookkeeping for the changed files, before the rules run
BOOKKEEPING_UPDATE = reuse.SQL / "changed_bookkeeping.sql"


def owners_of(state, response):
    """The sessions a from-scratch resolution of the index at `state` gives `response`'s owner
    rows, sorted."""
    owners, _, (names, _) = scratch_build(state)
    response_at, session_at = names.index("response_id"), names.index("session_id")
    return sorted({row[session_at] for row in owners if row[response_at] == response})


def stored(state, sql, *params):
    """Rows of `sql` on the store at `state`, read on its own connection."""
    conn = sqlite3.connect(state / reuse.STORE)
    try:
        return sorted(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def pairs(state):
    return stored(state, "SELECT harness, session_a, session_b FROM partners")


def stored_group(state, *sessions):
    """reuse.group over the store at `state` for the given Claude Code sessions."""
    conn = db.open_index_readonly(state)
    try:
        reuse.attach(conn, state / reuse.STORE)
        return reuse.group(conn, [(CC, sid) for sid in sessions])
    finally:
        conn.close()


def store_removed(conn):
    """A from-scratch rebuild on demand: the store file removed (spec §5.8)."""
    index = next(Path(file) for _, name, file in conn.execute("PRAGMA database_list") if name == "main")
    (index.parent / reuse.STORE).unlink()


def call(file_id, sid, response, call_id):
    """A change: the call `call_id` of `sid`, naming `response`, arrives in `file_id`."""
    def change(conn):
        add_call(conn, file_id, CC, sid, response, call_id, at(1))
        restamp(conn, file_id)
    return change


def reread(file_id):
    """A change: the file is read again with the same rows."""
    return lambda conn: restamp(conn, file_id)


class Recorder:
    """An after_build callback that keeps each build's report and the store's pairs."""

    def __init__(self):
        self.reports, self.pairs = [], []

    def __call__(self, state, report):
        self.reports.append(report)
        self.pairs.append(pairs(state))

    def dirty(self):
        return [(r["dirty_sessions"], r["largest_group"]) for r in self.reports]


class ResponseCopyTests(unittest.TestCase):
    def test_a_response_copied_into_a_lower_file_moves_its_owner_row(self):
        seen = []
        self.assertEqual(run(self, LOWER, after_build=lambda state, _: seen.append(owners_of(state, "a2"))), [])
        # The owner row moves to the lower file's session and the higher file's row goes
        self.assertEqual(seen, [[AGENT], [CTL]])
        found = run(self, LOWER, without="group")
        self.assertNotEqual(found, [])
        step = LOWER.steps[0].label
        self.assertEqual([d for d in found if not d.startswith(f"{step}:")], [], found)

    def test_a_response_copied_into_a_higher_file_moves_its_owner_row_two_builds_later(self):
        seen, recorder = [], Recorder()

        def after(state, report):
            seen.append(owners_of(state, "r2"))
            recorder(state, report)

        self.assertEqual(run(self, HIGHER, after_build=after), [])
        # The copy's arrival changes no owner row but stores the pair; the lower file's
        # rewrite moves the row to the untouched higher file's session
        self.assertEqual(seen, [[CTL], [CTL], [AGENT]])
        self.assertEqual(recorder.pairs, [[], [(CC, AGENT, CTL)], [(CC, AGENT, CTL)]])
        # Without the Group rule (same key, every build warm): equal on the copy's arrival,
        # different on the rewrite
        found = run(self, HIGHER, without="group")
        self.assertNotEqual(found, [])
        arrival, rewrite = (step.label for step in HIGHER.steps)
        self.assertEqual([d for d in found if d.startswith(f"{arrival}:")], [], found)
        self.assertEqual([d for d in found if not d.startswith(f"{rewrite}:")], [], found)


class PairTests(unittest.TestCase):
    def test_a_turn_arriving_after_a_call_that_names_it_pairs_the_two_sessions(self):
        recorder = Recorder()
        sequence = Sequence(None, (
            Step("a call naming q1 arrives in the controller's file", call(1, CTL, "q1", "kq")),
            Step("q1 arrives in the subagent's file", lambda c: (turn(c, 2, AGENT, "q1", 27), restamp(c, 2))),
            Step("the controller's file read again", reread(1)),
            Step("the subagent's file read again", reread(2)),
        ))
        self.assertEqual(run(self, sequence, after_build=recorder), [])
        # No pair while the call names nothing; stored in the build that sees the turn
        self.assertEqual(recorder.pairs[:3], [[], [], [(CC, AGENT, CTL)]])
        # Then a change to either session's file dirties both
        self.assertEqual(recorder.dirty()[3:], [(2, 2), (2, 2)])

    def test_a_call_arriving_after_the_turn_it_names_pairs_the_two_sessions(self):
        # The other side: the call's file changes, the turn's file does not
        recorder = Recorder()
        sequence = Sequence(None, (
            Step("a call naming the controller's r1 arrives in the subagent's file", call(2, AGENT, "r1", "kr")),
            Step("the controller's file read again", reread(1)),
        ))
        self.assertEqual(run(self, sequence, after_build=recorder), [])
        self.assertEqual(recorder.pairs[1], [(CC, AGENT, CTL)])
        self.assertEqual(recorder.dirty()[2], (2, 2))

    def test_a_shared_call_id_pairs_the_two_sessions(self):
        recorder = Recorder()
        sequence = Sequence(None, (
            Step("the controller's call k1 arrives in the subagent's file", call(2, AGENT, None, "k1")),
            Step("the controller's file read again", reread(1)),
            Step("the subagent's file read again", reread(2)),
        ))
        self.assertEqual(run(self, sequence, after_build=recorder), [])
        self.assertEqual(recorder.pairs[1], [(CC, AGENT, CTL)])
        self.assertEqual(recorder.dirty()[2:], [(2, 2), (2, 2)])

    def test_a_chain_dirties_every_session_of_the_group(self):
        recorder = Recorder()

        def b1_shares_k2(conn):
            add_copy(conn, 4, CC, B1)
            add_call(conn, 4, CC, B1, None, "k2", at(1))

        sequence = Sequence(None, (
            Step("r2 copied into the subagent's file", lambda c: (turn(c, 2, AGENT, "r2", 25), restamp(c, 2))),
            Step("a third session holds the subagent's call k2", b1_shares_k2),
            Step("the controller's file read again", reread(1)),
        ))
        self.assertEqual(run(self, sequence, after_build=recorder), [])
        self.assertEqual(recorder.pairs[2], [(CC, AGENT, B1), (CC, AGENT, CTL)])
        # Three sessions, two pairs: the controller's file reaches all three
        self.assertEqual(recorder.dirty()[3], (3, 3))

    def test_a_pair_outlives_the_row_that_made_it(self):
        recorder, groups = Recorder(), []

        def after(state, report):
            recorder(state, report)
            groups.append(stored_group(state, CTL))

        sequence = Sequence(None, (
            Step("the controller's call k1 arrives in the subagent's file", call(2, AGENT, None, "k1")),
            Step("the subagent's file rewritten without k1", lambda c: (
                c.execute("DELETE FROM tool_calls WHERE file_id = 2 AND call_id = 'k1'"), restamp(c, 2))),
            Step("the controller's file read again", reread(1)),
            Step("the store removed", store_removed, mode="from_scratch", reason="no_store"),
            Step("the controller's file read again after the rebuild", reread(1)),
        ))
        self.assertEqual(run(self, sequence, after_build=after), [])
        both = [(CC, AGENT), (CC, CTL)]
        # The pair holds after the row is gone, and still dirties the subagent
        self.assertEqual(groups[1:4], [both, both, both])
        self.assertEqual(recorder.dirty()[3], (2, 2))
        # A from-scratch rebuild derives the pairs afresh: none
        self.assertEqual(recorder.pairs[4:], [[], []])
        self.assertEqual(groups[4:], [[(CC, CTL)], [(CC, CTL)]])
        self.assertEqual(recorder.dirty()[5], (1, 1))


class BookkeepingTests(unittest.TestCase):
    def test_the_stored_bookkeeping_equals_a_full_derivation_after_each_step(self):
        checked = []

        def compare(state, report):
            conn = db.open_index_readonly(state)
            try:
                reuse.attach(conn, state / reuse.STORE)
                derived = reuse.bookkeeping(conn)
                for table in ("file_sessions", "dangling_calls"):
                    self.assertEqual(sorted(conn.execute(f"SELECT * FROM reuse.{table}").fetchall()),
                                     derived[table], table)
                # Stored pairs may be more than the derived ones, never fewer groups
                for harness, a, b in derived["partners"]:
                    self.assertIn((harness, b), reuse.group(conn, [(harness, a)]), (harness, a, b))
            finally:
                conn.close()
            checked.append((report["mode"], len(derived["partners"])))

        named = {name: s for name, s in SEQUENCES.items()}
        named.update({f"seed {seed}": random_sequence(seed) for seed in (RANDOM_SEEDS[0], GROUP_SEEDS[0])})
        for name, sequence in named.items():
            with self.subTest(name):
                self.assertEqual(run(self, sequence, after_build=compare), [])
        self.assertIn("warm", {mode for mode, _ in checked})
        self.assertTrue([n for mode, n in checked if mode == "warm" and n], "no warm build held a pair")


class LookupPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.writer = fixture_index(self.state)
        self.addCleanup(self.writer.close)
        self.store = self.state / reuse.STORE

    def freeze(self, conn):
        return reuse.freeze(conn, self.state, NOW, declarations=DECLARATIONS, store=self.store)

    def connection(self):
        conn = db.open_index_readonly(self.state)
        self.addCleanup(conn.close)
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        return conn

    def test_each_lookup_starts_from_the_changed_rows(self):
        """Every kind of lookup finds something, and no statement the warm path runs scans
        turns, tool_calls or the stored owner rows."""
        add_call(self.writer, 1, CC, CTL, "q1", "kq", at(1))     # stored as a call without a turn
        restamp(self.writer, 1)
        self.assertEqual(self.freeze(self.connection())["mode"], "from_scratch")
        turn(self.writer, 2, AGENT, "q1", 27)                    # a turn: the stored dangling call
        turn(self.writer, 2, AGENT, "r2", 25)                    # a turn: another file's turn
        add_call(self.writer, 2, CC, AGENT, None, "k1", at(1))   # a call: another file's copy
        add_call(self.writer, 2, CC, AGENT, "r1", "kr", at(1))   # a call: the turn it names
        add_call(self.writer, 2, CC, AGENT, "q9", "kd", at(1))   # a new call without a turn
        restamp(self.writer, 2)
        plans, cursors = explain_warm(self, self.connection(), self.freeze)
        for statement in reuse._statements(BOOKKEEPING_UPDATE):
            self.assertTrue([s for s in plans if statement in s], f"not explained: {statement}")
        self.assertTrue([s for s in plans if reuse.RULES["group"].strip() in s], "the group rule was not explained")
        assert_unscanned(self, plans, cursors)
        self.assertEqual(stored(self.state, "SELECT session_id, call_id FROM dangling_calls"),
                         [(AGENT, "kd"), (AGENT, "kr"), (CTL, "kq")])
        self.assertEqual(pairs(self.state), [(CC, AGENT, CTL)])


class RandomTests(unittest.TestCase):
    def test_random_sequences_stay_equal_to_from_scratch(self):
        """Item 8: fixed seeds, one change per step drawn from the catalogue of the named
        sequences, every build compared with from scratch and asserted warm."""
        logs = {}
        for seed in RANDOM_SEEDS:
            logs[seed] = []
            with self.subTest(seed=seed):
                self.assertEqual(run(self, random_sequence(seed, log=logs[seed])), [], logs[seed])
        # The draws cover the catalogue
        drawn = {entry for log in logs.values() for entry in log}
        for kind in ("turn", "call", "moved", "file", "session row", "parent", "gate", "moves under",
                     "record", "dispatch prompt", " on "):
            self.assertTrue([e for e in drawn if kind in e], kind)

    def test_a_seed_reaches_the_group_rule(self):
        # The draws include a response whose lowest copy moves to another session's file
        self.assertTrue(set(GROUP_SEEDS) <= set(RANDOM_SEEDS))
        self.assertNotEqual(run(self, random_sequence(GROUP_SEEDS[0]), without="group"), [])

    def test_a_replay_makes_the_same_changes(self):
        """Task 7 replays the seeds: one sequence run twice, and a new one of the same seed,
        make the same changes."""
        log, again = [], []
        sequence = random_sequence(RANDOM_SEEDS[0], log=log)
        self.assertEqual(run(self, sequence), [])
        first = list(log)
        self.assertEqual(run(self, sequence), [])
        self.assertEqual(log, first)
        run(self, random_sequence(RANDOM_SEEDS[0], log=again))
        self.assertEqual(again, first)


if __name__ == "__main__":
    unittest.main()
