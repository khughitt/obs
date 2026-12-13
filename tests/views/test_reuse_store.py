"""The reuse store (spec §5.1, §5.3, §7): its key, how it is created and attached, how its
status reads, and what a full derivation writes into it."""

import copy
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.index import db
from obs.views import apply, reuse
from support.dashboard_fixtures import add_call, add_turn
from support.harness_metadata import DECLARATIONS
from support.reuse_fixtures import AGENT, CC, CTL, CX, NOW, X1, add_copy, at, build

KEY = reuse.key(DECLARATIONS)


def rows(conn, sql):
    return sorted(conn.execute(sql).fetchall(), key=repr)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"
        self.conn = db.open_index(self.state)
        self.addCleanup(self.conn.close)
        build(self.conn)
        self.path = self.state / reuse.STORE

    def resolve(self, conn=None):
        """A full resolution on `conn`, its stages left in place as establish reads them."""
        conn = conn or self.conn
        apply.apply_views(conn, declarations=DECLARATIONS)
        apply.owner_inputs(conn, declarations=DECLARATIONS)
        apply.owner_rows(conn)
        self.addCleanup(lambda: conn.execute(f"DROP TABLE IF EXISTS temp.{apply.FROZEN}"))
        self.addCleanup(apply.release_owner_stages, conn)

    def establish(self, conn=None, key=KEY):
        conn = conn or self.conn
        reuse.attach(conn, self.path)
        conn.execute("BEGIN")
        reuse.establish(conn, NOW, key)
        conn.execute("COMMIT")

    def established(self):
        self.resolve()
        self.establish()

    def test_the_key_changes_with_each_input_and_is_stable_otherwise(self):
        self.assertEqual(reuse.key(DECLARATIONS), KEY)
        self.assertRegex(KEY, r"^[0-9a-f]{64}$")
        tmp = Path(self.state.parent) / "texts"
        tmp.mkdir()
        # Each statement text, read from an edited copy; an unedited copy keeps the key
        for index, path in enumerate(reuse.KEY_TEXTS):
            folder = tmp / str(index); folder.mkdir()
            moved = folder / path.name
            shutil.copy(path, moved)
            texts = reuse.KEY_TEXTS[:index] + (moved,) + reuse.KEY_TEXTS[index + 1:]
            with patch.object(reuse, "KEY_TEXTS", texts):
                self.assertEqual(reuse.key(DECLARATIONS), KEY, path.name)
                moved.write_text(path.read_text() + "\n-- edited\n")
                self.assertNotEqual(reuse.key(DECLARATIONS), KEY, path.name)
        self.assertEqual({p.name for p in reuse.KEY_TEXTS},
                         {"turn_owners.sql", "cost.sql", "task_windows.sql", "task_closes.sql"})
        # The module's own statements
        statements = tmp / "reuse"
        shutil.copytree(reuse.SQL, statements)
        self.assertTrue(sorted(statements.glob("*.sql")))
        with patch.object(reuse, "SQL", statements):
            self.assertEqual(reuse.key(DECLARATIONS), KEY)
            first = sorted(statements.glob("*.sql"))[0]
            first.write_text(first.read_text() + "\n-- edited\n")
            self.assertNotEqual(reuse.key(DECLARATIONS), KEY)
        # The index schema version and the store's format
        with patch.object(db, "CURRENT_SCHEMA", db.CURRENT_SCHEMA + 1):
            self.assertNotEqual(reuse.key(DECLARATIONS), KEY)
        with patch.object(reuse, "FORMAT", reuse.FORMAT + 1):
            self.assertNotEqual(reuse.key(DECLARATIONS), KEY)
        # Dispatch prompt availability and absent usage counters, per harness
        prompts = copy.deepcopy(DECLARATIONS)
        prompts[CC]["fields"]["calls[].prompt"]["provenance"] = []
        self.assertNotEqual(reuse.key(prompts), KEY)
        absent = copy.deepcopy(DECLARATIONS)
        absent[CC]["fields"]["response.usage.thinking"]["coverage_keys"] = []
        absent[CC]["absent"]["response.usage.thinking"] = "not_recorded"
        self.assertNotEqual(reuse.key(absent), KEY)
        # A declaration the rows do not read leaves the key alone
        unrelated = copy.deepcopy(DECLARATIONS)
        unrelated[CC]["absent"]["identity.version"] = "not_recorded"
        self.assertEqual(reuse.key(unrelated), KEY)

    def test_establish_stores_the_resolution_and_its_inputs(self):
        self.established()
        stored = lambda table: rows(self.conn, f"SELECT * FROM reuse.{table}")
        owners = stored("turn_owner_rows")
        self.assertEqual(owners, rows(self.conn, f"SELECT * FROM temp.{apply.FROZEN}"))
        columns = [d[0] for d in self.conn.execute("SELECT * FROM reuse.turn_owner_rows LIMIT 0").description]
        self.assertEqual(columns, [d[0] for d in self.conn.execute(
            f"SELECT * FROM temp.{apply.FROZEN} LIMIT 0").description])
        # The fixture reaches a shared response and an inherited subagent row
        index = {name: columns.index(name) for name in ("session_id", "ownership", "response_id")}
        self.assertIn("shared", {row[index["ownership"]] for row in owners})
        self.assertIn(AGENT, {row[index["session_id"]] for row in owners})
        self.assertEqual(stored("windows"), rows(self.conn, "SELECT * FROM temp.owner_windows"))
        self.assertEqual(stored("stage_intervals"), rows(self.conn, "SELECT * FROM temp.owner_stage_intervals"))
        self.assertEqual(stored("ancestry"), rows(self.conn, "SELECT * FROM temp.owner_ancestry"))
        for table in ("windows", "stage_intervals", "ancestry"):
            self.assertTrue(stored(table), table)
        self.assertEqual(stored("files"), rows(self.conn, "SELECT file_id, indexed_at_ms FROM main.files"))
        self.assertEqual(stored("session_copies"), rows(
            self.conn, "SELECT file_id, harness, session_id, parent_session, subagent FROM main.sessions"))
        self.assertEqual(stored("dispatch"), [(CC, AGENT, '["demo-a00002"]')])
        derived = reuse.bookkeeping(self.conn)
        self.assertEqual(sorted(derived), ["dangling_calls", "file_sessions", "partners"])
        for table, expected in derived.items():
            self.assertEqual(stored(table), sorted(expected, key=repr), table)
        self.assertEqual(stored("file_sessions"), [(1, CC, CTL), (2, CC, AGENT), (3, CX, X1)])
        self.assertEqual(self.conn.execute("SELECT key, format, rebuilt_ms, verified_ms FROM reuse.meta").fetchall(),
                         [(KEY, reuse.FORMAT, NOW, None)])
        self.assertEqual(reuse.status(self.conn, KEY), "current")
        self.assertEqual(sorted(reuse.TABLES), sorted(name for (name,) in self.conn.execute(
            "SELECT name FROM reuse.sqlite_master WHERE type = 'table'")))

    def test_owner_rows_are_found_by_session_and_by_task(self):
        self.established()
        for where, index in (("harness = ? AND session_id = ?", "turn_owner_rows_by_session"),
                             ("task_id = ?", "turn_owner_rows_by_task")):
            plan = [row[3] for row in self.conn.execute(
                f"EXPLAIN QUERY PLAN SELECT * FROM reuse.turn_owner_rows WHERE {where}",
                ("x",) * where.count("?"))]
            self.assertEqual(len(plan), 1, plan)
            self.assertTrue(plan[0].startswith(f"SEARCH reuse.turn_owner_rows USING INDEX {index} "), plan)

    def test_the_index_derivations_find_each_partner_by_its_shared_id(self):
        # A self-join of turns or tool_calls that searches its inner side by a session range
        # compares every row with every later session's rows of its harness: quadratic in the
        # index's millions of rows. Each inner search must use an equality past the harness.
        for table in (*reuse.INPUTS, *reuse.BOOKKEEPING):
            plan = [row[3] for row in self.conn.execute(
                "EXPLAIN QUERY PLAN " + reuse._statement(table))]
            ranged = [line for line in plan
                      if re.match(r"SEARCH \w+ USING (?:COVERING )?INDEX \w+ \(\w+=\? AND \w+[<>]", line)]
            self.assertEqual(ranged, [], f"{table}: {plan}")

    def test_establish_replaces_a_stale_store(self):
        self.established()
        self.conn.execute("CREATE TABLE reuse.leftover (x)")
        self.conn.execute("INSERT INTO reuse.partners VALUES ('claude-code', 'p', 'q')")
        self.conn.execute("BEGIN")
        reuse.establish(self.conn, NOW + 1, "another")
        self.conn.execute("COMMIT")
        self.assertEqual(reuse.status(self.conn, "another"), "current")
        self.assertEqual(reuse.status(self.conn, KEY), "stale")
        self.assertEqual(self.conn.execute("SELECT * FROM reuse.partners").fetchall(), [])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM reuse.sqlite_master WHERE name = 'leftover'").fetchone())

    def test_establish_runs_inside_the_callers_transaction(self):
        self.resolve()
        reuse.attach(self.conn, self.path)
        with self.assertRaisesRegex(RuntimeError, "transaction"):
            reuse.establish(self.conn, NOW, KEY)
        self.assertEqual(reuse.status(self.conn, KEY), "absent")

    def test_pairs_come_from_each_kind_of_sharing(self):
        def sharing_turn(conn):     # a response held by ctl, copied under another session
            add_copy(conn, 4, CC, "s-copy")
            add_turn(conn, 4, CC, "s-copy", "r1", 1, at(7))
        def sharing_call(conn):     # a call id held by agent-a, copied under another session
            add_copy(conn, 4, CC, "s-call")
            add_call(conn, 4, CC, "s-call", None, "k2", at(15))
        def naming_call(conn):      # a call naming a response whose turn is under agent-a
            add_copy(conn, 4, CC, "s-name")
            add_call(conn, 4, CC, "s-name", "a2", "k-name", at(26))
        def other_harness(conn):    # one response id under two harnesses pairs nothing
            add_copy(conn, 4, CX, "x-copy")
            add_turn(conn, 4, CX, "x-copy", "r1", 1, at(7))
            add_call(conn, 4, CX, "x-copy", "a2", "k2", at(26))
        cases = {
            "a shared response": (sharing_turn, [(CC, CTL, "s-copy")]),
            "a shared call id": (sharing_call, [(CC, AGENT, "s-call")]),
            "a call naming another session's response": (naming_call, [(CC, AGENT, "s-name")]),
            "another harness": (other_harness, []),
        }
        self.assertEqual(reuse.bookkeeping(self.conn)["partners"], [])
        for label, (share, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                conn = db.open_index(Path(tmp) / "obs")
                try:
                    build(conn)
                    share(conn)
                    self.assertEqual(reuse.bookkeeping(conn)["partners"], expected)
                finally:
                    conn.close()

    def test_a_chain_of_pairs_is_one_group(self):
        add_copy(self.conn, 4, CC, "s-copy")
        add_turn(self.conn, 4, CC, "s-copy", "r1", 1, at(7))          # ctl and s-copy
        add_call(self.conn, 4, CC, "s-copy", None, "k-chain", at(8))
        add_copy(self.conn, 5, CC, "s-far")
        add_call(self.conn, 5, CC, "s-far", None, "k-chain", at(9))   # s-copy and s-far
        self.established()
        chain = [(CC, CTL), (CC, "s-copy"), (CC, "s-far")]
        self.assertEqual(len(reuse.bookkeeping(self.conn)["partners"]), 2)
        for seed in chain:
            with self.subTest(seed=seed):
                self.assertEqual(reuse.group(self.conn, [seed]), chain)
        self.assertEqual(reuse.group(self.conn, [(CC, AGENT)]), [(CC, AGENT)])
        self.assertEqual(reuse.group(self.conn, [(CX, CTL)]), [(CX, CTL)])
        self.assertEqual(reuse.group(self.conn, [(CC, AGENT), (CC, "s-far")]), sorted(chain + [(CC, AGENT)]))
        self.assertEqual(reuse.group(self.conn, []), [])

    def test_a_call_without_a_turn_in_its_own_file_is_listed(self):
        add_call(self.conn, 2, CC, AGENT, "r1", "k-away", at(15))     # r1's turn is in file 1
        add_call(self.conn, 2, CC, AGENT, "nowhere", "k-none", at(15))
        add_call(self.conn, 2, CC, AGENT, None, "k-null", at(15))     # names no response
        self.assertEqual(reuse.bookkeeping(self.conn)["dangling_calls"], [
            (2, CC, AGENT, "k-away", "r1"), (2, CC, AGENT, "k-none", "nowhere")])
        self.established()
        self.assertEqual(rows(self.conn, "SELECT * FROM reuse.dangling_calls"), [
            (2, CC, AGENT, "k-away", "r1"), (2, CC, AGENT, "k-none", "nowhere")])

    def test_a_session_id_without_a_session_row_is_still_a_file_entry(self):
        add_turn(self.conn, 1, CC, "ghost-turn", "g1", 9, at(9))
        add_call(self.conn, 2, CC, "ghost-call", "a1", "k-ghost", at(16))
        expected = [(1, CC, CTL), (1, CC, "ghost-turn"), (2, CC, AGENT), (2, CC, "ghost-call"), (3, CX, X1)]
        self.assertEqual(reuse.bookkeeping(self.conn)["file_sessions"], expected)
        self.established()
        self.assertEqual(rows(self.conn, "SELECT * FROM reuse.file_sessions"), expected)

    def test_status_reads_absent_stale_and_current(self):
        self.resolve()
        reuse.attach(self.conn, self.path)
        self.assertEqual(reuse.status(self.conn, KEY), "absent")
        self.establish()
        self.assertEqual(reuse.status(self.conn, KEY), "current")
        self.assertEqual(reuse.status(self.conn, "another key"), "stale")
        with patch.object(reuse, "FORMAT", reuse.FORMAT + 1):
            self.assertEqual(reuse.status(self.conn, KEY), "stale")

    def test_an_unreadable_store_is_a_defect(self):
        self.assertFalse(issubclass(reuse.Defect, sqlite3.Error))
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"not a database " * 400)
        os.close(fd)
        with self.assertRaises(reuse.Defect) as caught:
            reuse.attach(self.conn, self.path)
            reuse.status(self.conn, KEY)
        self.assertIsInstance(caught.exception.__cause__, sqlite3.DatabaseError)
        self.path.unlink()
        # A database with tables but no meta
        other = sqlite3.connect(self.path)
        other.execute("CREATE TABLE turn_owner_rows (x)")
        other.commit(); other.close()
        self.path.chmod(0o600)
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.open_index(Path(tmp) / "obs")
            try:
                reuse.attach(conn, self.path)
                with self.assertRaisesRegex(reuse.Defect, "meta"):
                    reuse.status(conn, KEY)
            finally:
                conn.close()
        self.path.unlink()
        # A current store with a table missing
        self.established()
        self.conn.execute("DROP TABLE reuse.partners")
        with self.assertRaisesRegex(reuse.Defect, "partners"):
            reuse.status(self.conn, KEY)

    def test_an_interrupted_establish_reads_as_absent(self):
        os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.assertEqual(self.path.stat().st_size, 0)
        reuse.attach(self.conn, self.path)
        self.assertEqual(reuse.status(self.conn, KEY), "absent")
        self.resolve()
        self.conn.execute("BEGIN")
        reuse.establish(self.conn, NOW, KEY)
        self.assertEqual(reuse.status(self.conn, KEY), "current")
        self.conn.execute("ROLLBACK")
        self.assertEqual(reuse.status(self.conn, KEY), "absent")
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.open_index(Path(tmp) / "obs")
            try:
                reuse.attach(conn, self.path)
                self.assertEqual(reuse.status(conn, KEY), "absent")
            finally:
                conn.close()

    def test_attach_is_idempotent_for_one_path_and_refuses_another(self):
        reuse.attach(self.conn, self.path)
        reuse.attach(self.conn, self.path)
        reuse.attach(self.conn, self.state / "." / reuse.STORE)
        attached = [(name, file) for _, name, file in self.conn.execute("PRAGMA database_list")]
        self.assertEqual([file for name, file in attached if name == reuse.SCHEMA], [str(self.path)])
        with self.assertRaisesRegex(RuntimeError, "another store"):
            reuse.attach(self.conn, self.state / "other.sqlite")
        self.assertFalse((self.state / "other.sqlite").exists())
        # A freeze after a thaw works with the store still attached
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        apply.thaw_turn_owners(self.conn)
        reuse.attach(self.conn, self.path)
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        apply.thaw_turn_owners(self.conn)

    def test_the_store_is_private(self):
        reuse.attach(self.conn, self.path)
        info = self.path.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        # A rollback journal, whatever mode the index connection set for its own file
        self.assertEqual(self.conn.execute("PRAGMA main.journal_mode").fetchone(), ("wal",))
        self.assertEqual(self.conn.execute(f"PRAGMA {reuse.SCHEMA}.journal_mode").fetchone(), ("delete",))
        refused = {
            "a readable store": lambda path: (path.touch(), path.chmod(0o644)),
            "a symlink": lambda path: path.symlink_to(self.path),
            "a second link": lambda path: os.link(self.path, path),
        }
        for label, make in refused.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                conn = db.open_index(Path(tmp) / "obs")
                try:
                    path = Path(tmp) / "obs" / reuse.STORE
                    make(path)
                    with self.assertRaises(OSError):
                        reuse.attach(conn, path)
                    self.assertEqual([name for _, name, _ in conn.execute("PRAGMA database_list")], ["main"])
                finally:
                    conn.close()

    def test_a_store_left_in_wal_mode_is_attached_with_a_rollback_journal(self):
        other = sqlite3.connect(self.path)
        other.execute("PRAGMA journal_mode = WAL"); other.close()
        self.path.chmod(0o600)
        reuse.attach(self.conn, self.path)
        self.assertEqual(self.conn.execute(f"PRAGMA {reuse.SCHEMA}.journal_mode").fetchone(), ("delete",))

    def test_a_read_only_index_connection_establishes_the_store(self):
        conn = db.open_index_readonly(self.state)
        self.addCleanup(conn.close)
        self.resolve(conn)
        self.establish(conn)
        self.assertEqual(reuse.status(conn, KEY), "current")
        self.assertTrue(rows(conn, "SELECT * FROM reuse.turn_owner_rows"))


if __name__ == "__main__":
    unittest.main()
