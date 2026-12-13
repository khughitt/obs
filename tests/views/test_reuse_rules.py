"""Warm owner rows (spec §5.3, §5.5, §5.7, §6 items 2 and 7): a build with a current store
recomputes only the sessions the rules reach, and its turn_owners and cost rows equal a
from-scratch build of the same index. Each rule's sequences fail without that rule."""

import contextlib
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.index import db, lock
from obs.views import apply, reuse
from support.dashboard_fixtures import add_turn
from support.harness_metadata import DECLARATIONS
from support.reuse_fixtures import (
    AGENT, CC, NOW, SEQUENCES, at, fixture_index, reuse_build, rows, run, scratch_build)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from snapshot_bench import CURSOR_CEILING, explain_cursors  # noqa: E402

RULE_NAMES = ("file", "group", "linkage", "windows", "ancestry", "stage_intervals", "dispatch")
# The stored inputs and how a fresh connection derives each from the index.
DERIVED = {"files": "SELECT file_id, indexed_at_ms FROM main.files",
           "session_copies": "SELECT file_id, harness, session_id, parent_session, subagent FROM main.sessions",
           "windows": "SELECT * FROM temp.owner_windows",
           "stage_intervals": "SELECT * FROM temp.owner_stage_intervals",
           "ancestry": "SELECT * FROM temp.owner_ancestry"}
# Tables a rule or lookup must never scan: the index's two largest and the stored owner rows.
UNSCANNED = ("turns", "tool_calls", "turn_owner_rows")


def store_tables(path):
    """Every table of the store at `path`, read on its own connection: {table: rows}."""
    conn = sqlite3.connect(path)
    try:
        names = [n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY 1")]
        return {name: rows(conn, f'SELECT * FROM "{name}"') for name in names}
    finally:
        conn.close()


def explain_warm(test, conn, freeze):
    """Run `freeze` (a warm one) on `conn` and explain every statement it ran that reads or
    writes the store or a warm build's temp table, with every table still in place: {statement:
    query plan details} and {statement: cursors}."""
    seen, plans, cursors = [], {}, {}
    release = apply.release_owner_stages

    def explain(conn):
        conn.set_trace_callback(None)
        for statement in seen:
            body = re.sub(r"^\s*CREATE TEMP TABLE \w+ AS\s*", "", statement)
            head = re.sub(r"^(?:--[^\n]*\n|\s)*", "", body).split(None, 1)[0].upper()
            if re.search(r"\breuse[._]", statement) and head in ("SELECT", "WITH", "INSERT", "DELETE"):
                plans[statement] = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + body)]
                cursors[statement] = explain_cursors(conn.execute("EXPLAIN " + body))
        release(conn)

    conn.set_trace_callback(seen.append)
    with patch.object(apply, "release_owner_stages", explain):
        test.assertEqual(freeze(conn)["mode"], "warm")
    return plans, cursors


def assert_unscanned(test, plans, cursors):
    """No explained statement scans turns, tool_calls or the stored owner rows (under any alias),
    and each stays under test_depth's cursor ceiling."""
    for statement, plan in plans.items():
        aliases = set(UNSCANNED) | set(re.findall(
            rf"\b(?:FROM|JOIN)\s+(?:\w+\.)?(?:{'|'.join(UNSCANNED)})\s+(?:AS\s+)?(\w+)", statement))
        scans = [d for d in plan if (m := re.match(r"SCAN (?:\w+\.)?(\w+)", d)) and m.group(1) in aliases]
        test.assertEqual(scans, [], f"{statement}\n{plan}")
    test.assertEqual({s: n for s, n in cursors.items() if n > CURSOR_CEILING}, {})


class Fixture(unittest.TestCase):
    """An index and a writer on it; `self.state` holds the store once a build ran."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.writer = fixture_index(self.state)
        self.addCleanup(self.writer.close)
        self.store = self.state / reuse.STORE

    def build(self, mode="warm", reason=None):
        """A build with the store, asserted to report `mode` and to equal from scratch."""
        report, owners, cost = reuse_build(self.state)
        self.assertEqual((report["mode"], report["reason"]), (mode, reason))
        expected_owners, expected_cost, _ = scratch_build(self.state)
        self.assertEqual(owners, expected_owners)
        self.assertEqual(cost, expected_cost)
        return report, owners

    def connection(self):
        conn = db.open_index_readonly(self.state)
        self.addCleanup(conn.close)
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        return conn

    def freeze(self, conn):
        return reuse.freeze(conn, self.state, NOW, declarations=DECLARATIONS, store=self.store)


class RuleTests(unittest.TestCase):
    def check(self, rule):
        sequences = {name: s for name, s in SEQUENCES.items() if s.rule == rule}
        self.assertTrue(sequences, rule)
        for name, sequence in sequences.items():
            with self.subTest(name):
                self.assertEqual(run(self, sequence), [])
            with self.subTest(name, without=rule):
                self.assertNotEqual(run(self, sequence, without=rule), [],
                                    f"{name}: equal to from scratch without the {rule} rule")

    def test_rules_are_named_in_order(self):
        self.assertEqual(tuple(reuse.RULES), RULE_NAMES)
        self.assertTrue({s.rule for s in SEQUENCES.values()} >= set(RULE_NAMES))

    def test_the_file_rule(self):
        self.check("file")

    def test_the_linkage_rule(self):
        self.check("linkage")

    def test_the_windows_rule(self):
        self.check("windows")

    def test_the_ancestry_rule(self):
        self.check("ancestry")

    def test_the_stage_intervals_rule(self):
        self.check("stage_intervals")

    def test_the_dispatch_rule(self):
        self.check("dispatch")

    def test_each_children_clause_changes_only_a_childs_inherited_row(self):
        # run() asserts `only`; these are the three sequences that carry it
        self.assertEqual(sorted(s.rule for s in SEQUENCES.values() if any(step.only for step in s.steps)),
                         ["linkage", "stage_intervals", "windows"])

    def test_a_changed_key_resolves_everything(self):
        reports = []
        sequence = SEQUENCES["key: a changed key resolves everything"]
        self.assertEqual(run(self, sequence, after_build=lambda state, report: reports.append(report)), [])
        self.assertEqual([(r["mode"], r["reason"], r["dirty_sessions"]) for r in reports],
                         [("from_scratch", "no_store", None), ("from_scratch", "key_changed", None),
                          ("warm", None, 0)])

    def test_nothing_changed_recomputes_nothing(self):
        reports = []
        self.assertEqual(run(self, SEQUENCES["nothing changed"],
                             after_build=lambda state, report: reports.append(report)), [])
        self.assertEqual(reports[1], {"mode": "warm", "reason": None, "dirty_sessions": 0,
                                      "recomputed_owner_rows": 0, "largest_group": 0, "verification": None,
                                      "error": None})
        self.assertEqual(reports[0], {"mode": "from_scratch", "reason": "no_store", "dirty_sessions": None,
                                      "recomputed_owner_rows": None, "largest_group": None, "verification": None,
                                      "error": None})

    def test_a_warm_build_counts_what_it_recomputed(self):
        reports = []
        self.assertEqual(run(self, SEQUENCES["file: turns appended"],
                             after_build=lambda state, report: reports.append(report)), [])
        # The subagent's file reaches the subagent alone, a group of one; it holds three responses now
        self.assertEqual((reports[1]["dirty_sessions"], reports[1]["recomputed_owner_rows"],
                          reports[1]["largest_group"]), (1, 3, 1))

    def test_a_warm_build_leaves_the_stored_inputs_equal_to_the_index(self):
        checked = []

        def compare(state, report):
            conn = db.open_index_readonly(state)
            try:
                apply.apply_views(conn, declarations=DECLARATIONS)
                reuse.attach(conn, state / reuse.STORE)
                apply.owner_inputs(conn, declarations=DECLARATIONS)
                for table, sql in DERIVED.items():
                    self.assertEqual(rows(conn, f"SELECT * FROM reuse.{table}"), rows(conn, sql), table)
                self.assertEqual(rows(conn, "SELECT * FROM reuse.dispatch"),
                                 rows(conn, (reuse.SQL / "dispatch.sql").read_text()))
                self.assertEqual(rows(conn, "SELECT * FROM reuse.file_sessions"),
                                 reuse.bookkeeping(conn)["file_sessions"])
                apply.owner_rows(conn)
                self.assertEqual(rows(conn, "SELECT * FROM reuse.turn_owner_rows"),
                                 rows(conn, f"SELECT * FROM temp.{apply.FROZEN}"))
            finally:
                conn.close()
            checked.append(report["mode"])

        for name, sequence in SEQUENCES.items():
            with self.subTest(name):
                self.assertEqual(run(self, sequence, after_build=compare), [])
        self.assertIn("warm", checked)


class IndexRunTests(Fixture):
    VARIANTS = {  # index_runs before the writing run: (started_ms, finished_ms, complete)
        "older than a finished run": ([(at(300), at(301), 1)], at(200)),
        "newer than a finished run": ([(at(200), at(201), 1)], at(300)),
        "with an abandoned unfinished run": ([(at(150), None, 0), (at(200), at(201), 1)], at(300)),
    }

    def test_a_build_between_two_commits_of_one_run_leaves_the_store_alone(self):
        for label, (runs, stamp) in self.VARIANTS.items():
            with self.subTest(label):
                self.setUp()
                self.build("from_scratch", "no_store")
                for started, finished, complete in runs:
                    self.writer.execute("INSERT INTO index_runs VALUES (?, ?, ?)", (started, finished, complete))
                stored = self.store.read_bytes()
                with lock.hold(self.state):
                    db.begin_run(self.writer, stamp)
                    add_turn(self.writer, 2, CC, AGENT, "a3", 3, at(27))
                    self.writer.execute("UPDATE files SET indexed_at_ms = ? WHERE file_id = 2", (stamp,))
                    conn = self.connection()
                    report = self.freeze(conn)
                    self.assertEqual(report, {"mode": "from_scratch", "reason": "index_run_active",
                                              "dirty_sessions": None, "recomputed_owner_rows": None,
                                              "largest_group": None, "verification": None, "error": None})
                    self.assertEqual([name for _, name, _ in conn.execute("PRAGMA database_list")], ["main", "temp"])
                    self.assertEqual(rows(conn, "SELECT * FROM turn_owners"), scratch_build(self.state)[0])
                    self.assertEqual(self.store.read_bytes(), stored)
                    # The same run commits the file's rows again, under the same stamp
                    add_turn(self.writer, 2, CC, AGENT, "a4", 4, at(28))
                    self.writer.execute("UPDATE files SET indexed_at_ms = ? WHERE file_id = 2", (stamp,))
                    db.finish_run(self.writer, stamp, stamp + 1, True)
                self.assertEqual(self.store.read_bytes(), stored)
                report, owners = self.build()
                self.assertEqual(report["dirty_sessions"], 1)
                self.assertTrue({"a3", "a4"} <= {row[2] for row in owners})

    def test_the_state_is_fixed_before_the_index_lock_is_released(self):
        self.build("from_scratch", "no_store")
        before = scratch_build(self.state)[0]
        stamp = at(400)
        released = []
        shared = lock.shared

        @contextlib.contextmanager
        def paused(state_dir):
            with shared(state_dir):
                yield
            # Just after the release: an index run commits a turn to the subagent's file
            add_turn(self.writer, 2, CC, AGENT, "a3", 3, at(27))
            self.writer.execute("UPDATE files SET indexed_at_ms = ? WHERE file_id = 2", (stamp,))
            released.append(True)

        conn = self.connection()
        with patch.object(lock, "shared", paused):
            report = self.freeze(conn)
        self.assertEqual(released, [True])
        self.assertEqual(report["mode"], "warm")
        self.assertEqual(rows(conn, "SELECT * FROM turn_owners"), before)
        self.assertEqual(conn.execute("SELECT indexed_at_ms FROM reuse.files WHERE file_id = 2").fetchone(),
                         (at(102),))
        conn.close()
        report, owners = self.build()
        self.assertEqual(report["dirty_sessions"], 1)
        self.assertIn("a3", {row[2] for row in owners})


class FreezeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.build("from_scratch", "no_store")
        add_turn(self.writer, 2, CC, AGENT, "a3", 3, at(27))
        self.writer.execute("UPDATE files SET indexed_at_ms = indexed_at_ms + 1 WHERE file_id = 2")

    def temp_objects(self, conn):
        return rows(conn, "SELECT type, name FROM temp.sqlite_master")

    def test_a_second_freeze_of_either_kind_is_refused_after_a_warm_freeze(self):
        conn = self.connection()
        self.assertEqual(self.freeze(conn)["mode"], "warm")
        owners = rows(conn, "SELECT * FROM turn_owners")
        self.assertEqual(owners, scratch_build(self.state)[0])
        with self.assertRaisesRegex(RuntimeError, "turn_owners is already frozen"):
            apply.freeze_turn_owners(conn, declarations=DECLARATIONS)
        with self.assertRaisesRegex(RuntimeError, "turn_owners is already frozen"):
            self.freeze(conn)
        self.assertEqual(rows(conn, "SELECT * FROM turn_owners"), owners)

    def test_thaw_after_a_warm_freeze_leaves_no_temp_object(self):
        conn = self.connection()
        before = self.temp_objects(conn)
        self.assertEqual(self.freeze(conn)["mode"], "warm")
        self.assertEqual([o for o in self.temp_objects(conn) if o not in before], [("view", "turn_owners")])
        apply.thaw_turn_owners(conn)
        self.assertEqual(self.temp_objects(conn), before)

    def test_freeze_thaw_freeze_works_on_one_connection(self):
        conn = self.connection()
        expected = scratch_build(self.state)[0]
        for _ in range(2):
            self.assertEqual(self.freeze(conn)["mode"], "warm")
            self.assertEqual(rows(conn, "SELECT * FROM turn_owners"), expected)
            apply.thaw_turn_owners(conn)
        # From scratch, then a plain freeze, on the same connection with the store attached
        apply.freeze_turn_owners(conn, declarations=DECLARATIONS)
        self.assertEqual(rows(conn, "SELECT * FROM turn_owners"), expected)
        apply.thaw_turn_owners(conn)
        self.assertEqual(self.freeze(conn)["mode"], "warm")

    def test_each_rule_statement_starts_from_the_changed_rows(self):
        """No statement the warm path runs on the store scans turns, tool_calls or the stored
        owner rows, and each stays under test_depth's cursor ceiling."""
        plans, cursors = explain_warm(self, self.connection(), self.freeze)
        for name, statement in reuse.RULES.items():
            self.assertTrue([s for s in plans if statement.strip() in s], f"rule {name} was not explained")
        self.assertTrue([s for s in plans if "DELETE FROM reuse.turn_owner_rows" in s])
        assert_unscanned(self, plans, cursors)

    def test_an_error_before_the_commit_is_a_defect_and_changes_no_stored_row(self):
        stored = store_tables(self.store)
        injected = sqlite3.OperationalError("injected")
        cases = {
            "in a rule": lambda: patch.dict(reuse.RULES, {"file": "SELECT harness, session_id FROM no_such_table"}),
            "after the store's writes": lambda: patch.object(apply, "release_owner_stages", side_effect=injected),
        }
        for label, failing in cases.items():
            with self.subTest(label):
                conn = db.open_index_readonly(self.state)
                apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
                with failing(), self.assertRaises(reuse.Defect) as caught:
                    self.freeze(conn)
                self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)
                conn.close()
                self.assertEqual(store_tables(self.store), stored)
        # With no store: the establishing write is not committed either
        self.store.unlink()
        conn = db.open_index_readonly(self.state)
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        with patch.object(apply, "release_owner_stages", side_effect=injected), \
                self.assertRaises(reuse.Defect) as caught:
            self.freeze(conn)
        self.assertIs(caught.exception.__cause__, injected)
        conn.close()
        self.assertEqual(store_tables(self.store), {})
        # And the next build goes on from what the last commit left
        self.build("from_scratch", "no_store")

    def test_a_defect_reports_the_original_error(self):
        original = sqlite3.OperationalError("database or disk is full")
        try:
            try:
                raise original
            except sqlite3.Error as error:
                raise reuse.Defect(f"the reuse store's update failed: {error}") from error
        except reuse.Defect as defect:
            caught = defect
        expected = {"mode": "from_scratch", "reason": "defect", "dirty_sessions": None,
                    "recomputed_owner_rows": None, "largest_group": None, "verification": None,
                    "error": {"type": "OperationalError", "message": "database or disk is full"}}
        self.assertEqual(reuse.defect_report(caught), expected)
        self.assertEqual(reuse.defect_report(original), expected)
        unreadable = reuse.Defect("the reuse store has tables but no meta: ['x']")
        self.assertEqual(reuse.defect_report(unreadable)["error"],
                         {"type": "Defect", "message": "the reuse store has tables but no meta: ['x']"})


if __name__ == "__main__":
    unittest.main()
