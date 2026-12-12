"""The daily self-check (spec §5.5 step 10, §5.6, §6 item 4): the first build at least 24 hours
after the store's rows were last rebuilt from scratch or verified runs the warm path, resolves
from scratch as well, compares the two and the stored bookkeeping with a full derivation, and
goes on with the from-scratch rows, rewriting the store from them. A difference is reported
and fails the build. The clock injected here is the store's (`freeze`'s now_ms); the views'
clock stays at NOW, so moving the store's clock changes no owner row."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from obs.index import db, lock
from obs.views import apply, reuse
from support.dashboard_fixtures import add_call
from support.harness_metadata import DECLARATIONS
from support.reuse_fixtures import (
    AGENT, B1, CC, CTL, NOW, add_copy, at, fixture_index, restamp, rows, scratch_build, turn)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from snapshot_bench import CURSOR_CEILING, explain_cursors  # noqa: E402

HOUR = 3_600_000
DAY = 24 * HOUR
EQUAL = {"outcome": "equal", "owner_rows": 0, "bookkeeping": 0, "sessions": [], "tasks": []}
M2 = "m2"   # a second session id in the controller's file, without a session row


class Fixture(unittest.TestCase):
    """An index and a writer on it; the first build (`establish`) writes the store at NOW."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.writer = fixture_index(self.state)
        self.addCleanup(self.writer.close)
        self.store = self.state / reuse.STORE

    def connection(self):
        conn = db.open_index_readonly(self.state)
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=DECLARATIONS)
        return conn

    def build(self, after_ms, mode="warm", reason=None):
        """A build with the store at NOW + after_ms, asserted to report `mode` and `reason` and
        to read the owner rows a from-scratch build of the same index reads. Returns the report."""
        conn = self.connection()
        try:
            report = reuse.freeze(conn, self.state, NOW + after_ms, declarations=DECLARATIONS, store=self.store)
            owners = rows(conn, "SELECT * FROM turn_owners")
        finally:
            conn.close()
        self.assertEqual((report["mode"], report["reason"]), (mode, reason), report)
        self.assertEqual(owners, scratch_build(self.state)[0])
        return report

    def establish(self):
        report = self.build(0, "from_scratch", "no_store")
        self.assertIsNone(report["verification"])
        self.assertEqual(self.meta(), (NOW, None))
        return report

    def stored(self, sql):
        """Rows of `sql` on the store, read on its own connection."""
        conn = sqlite3.connect(self.store)
        try:
            return rows(conn, sql)
        finally:
            conn.close()

    def alter(self, sql, *params):
        """Change the store by hand, as a defect in a rule would leave it."""
        conn = sqlite3.connect(self.store)
        try:
            changed = conn.execute(sql, params).rowcount
            conn.commit()
        finally:
            conn.close()
        self.assertGreater(changed, 0, sql)

    def meta(self):
        (row,) = self.stored("SELECT rebuilt_ms, verified_ms FROM meta")
        return row

    def assert_bookkeeping_derived(self):
        """The stored file entries and calls without a local turn equal a full derivation, and
        the stored pairs hold every derived pair."""
        conn = db.open_index_readonly(self.state)
        try:
            reuse.attach(conn, self.store)
            derived = reuse.bookkeeping(conn)
            for table in ("file_sessions", "dangling_calls"):
                self.assertEqual(sorted(conn.execute(f"SELECT * FROM reuse.{table}").fetchall()),
                                 derived[table], table)
            self.assertEqual(sorted(conn.execute("SELECT * FROM reuse.partners").fetchall()),
                             derived["partners"])
        finally:
            conn.close()

    def assert_a_warm_build_reads_a_wrong_row(self, after_ms):
        """A warm build at NOW + after_ms that is not due reads owner rows a from-scratch build
        does not: the seeded difference reaches the dashboard."""
        conn = self.connection()
        try:
            report = reuse.freeze(conn, self.state, NOW + after_ms, declarations=DECLARATIONS, store=self.store)
            owners = rows(conn, "SELECT * FROM turn_owners")
        finally:
            conn.close()
        self.assertEqual((report["mode"], report["verification"]), ("warm", None))
        self.assertNotEqual(owners, scratch_build(self.state)[0])

    def assert_stored_owners_are_scratch(self):
        self.assertEqual(self.stored("SELECT * FROM turn_owner_rows"), scratch_build(self.state)[0])


class DueTests(Fixture):
    def test_the_check_is_due_a_day_after(self):
        self.assertEqual(reuse.VERIFY_AFTER_MS, 86_400_000)

    def test_a_build_before_24_hours_does_not_verify(self):
        self.establish()
        report = self.build(DAY - 1)
        self.assertIsNone(report["verification"])
        self.assertFalse(reuse.failed(report))
        self.assertEqual(self.meta(), (NOW, None))

    def test_a_build_at_24_hours_verifies(self):
        self.establish()
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], EQUAL)
        self.assertEqual(self.meta(), (NOW + DAY, NOW + DAY))

    def test_a_late_run_verifies_on_the_next_build(self):
        self.establish()
        self.assertIsNone(self.build(23 * HOUR)["verification"])
        # The hourly job missed a day: the next build, 49 hours on, verifies
        self.assertEqual(self.build(49 * HOUR, "from_scratch", "verification_due")["verification"], EQUAL)
        # and the next check is due a day after that one, not after the rebuild
        self.assertIsNone(self.build(50 * HOUR)["verification"])
        self.assertIsNone(self.build(73 * HOUR - 1)["verification"])
        self.assertEqual(self.build(73 * HOUR, "from_scratch", "verification_due")["verification"], EQUAL)

    def test_a_build_during_an_index_run_leaves_a_due_check_due(self):
        self.establish()
        stored = self.store.read_bytes()
        with lock.hold(self.state):
            report = self.build(25 * HOUR, "from_scratch", "index_run_active")
        self.assertIsNone(report["verification"])
        self.assertFalse(reuse.failed(report))
        self.assertEqual(self.store.read_bytes(), stored)
        report = self.build(26 * HOUR, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], EQUAL)


class CheckTests(Fixture):
    def test_a_due_build_compares_rewrites_and_reports_equal(self):
        self.establish()
        turn(self.writer, 2, AGENT, "a3", 27)
        restamp(self.writer, 2)
        report = self.build(DAY, "from_scratch", "verification_due")
        # The warm path ran first: its counts are reported beside the check's
        self.assertEqual(report, {"mode": "from_scratch", "reason": "verification_due", "dirty_sessions": 1,
                                  "recomputed_owner_rows": 3, "largest_group": 1, "verification": EQUAL,
                                  "error": None})
        self.assertFalse(reuse.failed(report))
        self.assertEqual(self.meta(), (NOW + DAY, NOW + DAY))
        self.assert_stored_owners_are_scratch()
        self.assert_bookkeeping_derived()
        report = self.build(DAY + HOUR)
        self.assertEqual((report["dirty_sessions"], report["verification"]), (0, None))
        self.assertEqual(self.meta(), (NOW + DAY, NOW + DAY))

    def test_a_seeded_difference_is_reported_and_repaired(self):
        self.establish()
        owners, _, (names, _) = scratch_build(self.state)
        response, task = names.index("response_id"), names.index("task_id")
        r1 = [row for row in owners if row[response] == "r1"]
        self.assertTrue(r1)
        self.alter("UPDATE turn_owner_rows SET output_tokens = output_tokens + 1 WHERE response_id = 'r1'")
        # Not due: the warm build reads the wrong stored row (nothing changed, nothing recomputed)
        self.assert_a_warm_build_reads_a_wrong_row(HOUR)
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], {
            "outcome": "different", "owner_rows": 2 * len(r1), "bookkeeping": 0,
            "sessions": [[CC, CTL]], "tasks": sorted({row[task] for row in r1})})
        self.assertTrue(reuse.failed(report))
        # build() asserted turn_owners equal to from scratch; the store is repaired as well
        self.assert_stored_owners_are_scratch()
        report = self.build(DAY + HOUR)
        self.assertIsNone(report["verification"])
        self.assertFalse(reuse.failed(report))

    def test_a_difference_recomputed_before_the_check_is_not_reported(self):
        """The limit of §5.6, pinned: a wrong stored row that the due build's own warm path
        recomputes (here, its file was read again) is right before the comparison and is never
        reported, although an earlier build showed it."""
        self.establish()
        self.alter("UPDATE turn_owner_rows SET output_tokens = output_tokens + 1 WHERE response_id = 'r1'")
        self.assert_a_warm_build_reads_a_wrong_row(HOUR)
        restamp(self.writer, 1)
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], EQUAL)
        self.assertEqual(report["dirty_sessions"], 1)   # the controller, whose file was read again
        self.assertFalse(reuse.failed(report))

    def test_a_split_group_is_found(self):
        turn(self.writer, 2, AGENT, "r2", 25)     # r2 in both files: the two sessions are partners
        self.establish()
        self.assertEqual(self.stored("SELECT * FROM partners"), [(CC, AGENT, CTL)])
        self.alter("DELETE FROM partners")
        self.assertIsNone(self.build(HOUR)["verification"])
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], {
            "outcome": "different", "owner_rows": 0, "bookkeeping": 1,
            "sessions": [[CC, AGENT], [CC, CTL]], "tasks": []})
        self.assertTrue(reuse.failed(report))
        self.assertEqual(self.stored("SELECT * FROM partners"), [(CC, AGENT, CTL)])

    def test_a_group_connected_without_one_derivable_pair_passes(self):
        """A call and the turn it names under two session ids of one file, and a third session
        that later holds the turn: the warm build stores the turn's pair, not the call's (the
        call has a turn in its own file), and the three are one group all the same."""
        add_call(self.writer, 1, CC, CTL, "q1", "kq", at(1))
        turn(self.writer, 1, M2, "q1", 27)
        self.establish()
        self.assertEqual(self.stored("SELECT * FROM partners"), [(CC, CTL, M2)])
        add_copy(self.writer, 4, CC, B1)
        turn(self.writer, 4, B1, "q1", 28)
        self.build(HOUR)
        self.assertEqual(self.stored("SELECT * FROM partners"), [(CC, B1, M2), (CC, CTL, M2)])
        conn = db.open_index_readonly(self.state)
        try:
            derived = reuse.bookkeeping(conn)["partners"]
        finally:
            conn.close()
        self.assertEqual(derived, [(CC, B1, CTL), (CC, B1, M2), (CC, CTL, M2)])
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], EQUAL)
        self.assertFalse(reuse.failed(report))

    def test_a_missing_file_entry_or_dangling_call_is_found(self):
        cases = {  # what is removed from the store by hand, and the session it names
            "a file entry": ("DELETE FROM file_sessions WHERE file_id = 2", AGENT),
            "a call without a turn in its own file": ("DELETE FROM dangling_calls WHERE call_id = 'kd'", CTL),
        }
        for label, (removal, session) in cases.items():
            with self.subTest(label):
                self.setUp()
                add_call(self.writer, 1, CC, CTL, "q9", "kd", at(1))    # q9 has no turn
                self.establish()
                self.assertEqual(self.stored("SELECT session_id, call_id FROM dangling_calls"), [(CTL, "kd")])
                self.alter(removal)
                report = self.build(DAY, "from_scratch", "verification_due")
                self.assertEqual(report["verification"], {
                    "outcome": "different", "owner_rows": 0, "bookkeeping": 1,
                    "sessions": [[CC, session]], "tasks": []})
                self.assertTrue(reuse.failed(report))
                self.assert_bookkeeping_derived()

    def test_the_report_names_at_most_ten_sessions_and_tasks(self):
        self.establish()
        # Twelve stored rows no resolution gives, each of its own session and task
        sessions = [f"s{n:02d}" for n in range(12)]
        tasks = [f"demo-c{n:05d}" for n in range(12)]
        for sid, task_id in zip(sessions, tasks):
            self.alter("INSERT INTO turn_owner_rows SELECT * FROM turn_owner_rows WHERE response_id = 'r1' LIMIT 1")
            self.alter("UPDATE turn_owner_rows SET session_id = ?, task_id = ? WHERE rowid = "
                       "(SELECT MAX(rowid) FROM turn_owner_rows)", sid, task_id)
        report = self.build(DAY, "from_scratch", "verification_due")
        self.assertEqual(report["verification"], {
            "outcome": "different", "owner_rows": 12, "bookkeeping": 0,
            "sessions": [[CC, sid] for sid in sessions[:10]], "tasks": tasks[:10]})


class FailedTests(unittest.TestCase):
    def test_a_defect_or_a_difference_fails_the_build(self):
        self.assertTrue(reuse.failed(reuse.defect_report(sqlite3.OperationalError("disk I/O error"))))
        different = dict(EQUAL, outcome="different", owner_rows=2)
        base = {"mode": "from_scratch", "reason": "verification_due", "dirty_sessions": 0,
                "recomputed_owner_rows": 0, "largest_group": 0, "error": None}
        self.assertTrue(reuse.failed({**base, "verification": different}))
        self.assertFalse(reuse.failed({**base, "verification": EQUAL}))
        for reason in ("no_store", "key_changed", "index_run_active"):
            self.assertFalse(reuse.failed({**base, "reason": reason, "verification": None}), reason)


class DepthTests(Fixture):
    def test_the_check_statements_stay_under_the_cursor_ceiling(self):
        self.establish()
        conn = self.connection()
        self.addCleanup(conn.close)
        report = reuse.freeze(conn, self.state, NOW + DAY, declarations=DECLARATIONS, store=self.store)
        self.assertEqual(report["reason"], "verification_due")
        statements = {"owner differences": (reuse._owner_differences(conn), ()),
                      "group": (reuse._statement("group"), ('[["claude-code", "ctl"]]',))}
        statements.update({table: (reuse._statement(table), ()) for table in reuse.BOOKKEEPING})
        counts = {label: explain_cursors(conn.execute("EXPLAIN " + sql, params))
                  for label, (sql, params) in statements.items()}
        self.assertEqual({label: n for label, n in counts.items() if n > CURSOR_CEILING}, {})


if __name__ == "__main__":
    unittest.main()
