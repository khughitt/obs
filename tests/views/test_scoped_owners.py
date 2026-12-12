"""Owner resolution for a set of sessions (spec §5.2): the scoped resolution runs the same
statements as the full one and gives exactly the full rows of the responses whose canonical
turn copy belongs to the set."""

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.index import db
from obs.views import apply
from support.concurrency_fixture import A, G, G1, SESSIONS, at, build
from support.harness_metadata import DECLARATIONS

EVERY_SESSION = sorted({(harness, sid) for _, harness, sid, _, _ in SESSIONS})
LEFTOVERS = ("SELECT name FROM temp.sqlite_master WHERE name = 'turn_owners' "
             "OR name LIKE 'owner%' OR name = ?")
# Where cost.sql's stage intervals end: the test reads the view's definition up to here.
INTERVALS_MARKER = "), intervals AS MATERIALIZED ("
INTERVAL_COLUMNS = "task_id, state, open_ms, close_ms, open_note, implicit"


class ScopedOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        build(self.conn)
        apply.apply_views(self.conn, declarations=DECLARATIONS)

    def frozen(self, sessions=None):
        """The rows a freeze for `sessions` gives, thawed again."""
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS, sessions=sessions)
        try:
            self.columns = [d[0] for d in self.conn.execute("SELECT * FROM turn_owners LIMIT 0").description]
            return self.rows("turn_owners")
        finally:
            apply.thaw_turn_owners(self.conn)

    def rows(self, table):
        return sorted(self.conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)

    def restricted(self, rows, sessions):
        """The full rows whose canonical turn copy belongs to `sessions`."""
        harness, session = self.columns.index("harness"), self.columns.index("session_id")
        return [row for row in rows if (row[harness], row[session]) in set(sessions)]

    def leftovers(self):
        return self.conn.execute(LEFTOVERS, (apply.FROZEN,)).fetchall()

    def test_a_session_set_resolves_exactly_its_responses(self):
        full = self.frozen()
        sets = {f"alone {sid}": [(harness, sid)] for harness, sid in EVERY_SESSION}
        sets["parent with its subagent"] = [("claude-code", "ctl"), ("claude-code", "agent-sa")]
        sets["subagent without its parent"] = [("claude-code", "agent-sab")]
        sets["codex parent with its subagent"] = [("codex", "cxr"), ("codex", "cxs")]
        covered = set()
        for label, sessions in sets.items():
            with self.subTest(label):
                expected = self.restricted(full, sessions)
                self.assertEqual(self.frozen(sessions), expected)
                covered.update(expected)
        # The sets reach a shared response, an inherited subagent response and a window on a
        # parent session, so the fixture exercises each part of the rule.
        responses = {row[self.columns.index("response_id")] for row in covered}
        self.assertTrue({"sab-1", "sa-1", "ctl-solo", "cxs-7", "own-6"} <= responses, responses)
        self.assertEqual(sorted(covered, key=repr), full)

    def test_no_set_resolves_every_session(self):
        full = self.frozen()
        self.assertTrue(full)
        self.assertEqual(self.frozen(EVERY_SESSION), full)

    def test_both_forms_run_the_same_statements(self):
        def created(sessions):
            seen = []
            self.conn.set_trace_callback(seen.append)
            try:
                self.frozen(sessions)
            finally:
                self.conn.set_trace_callback(None)
            return [s for s in seen if re.match(r"(?:--[^\n]*\n|\s)*CREATE TEMP TABLE ", s)]
        full, scoped = created(None), created([("claude-code", "agent-sa")])
        self.assertEqual(scoped, full)
        statements, _ = apply.owner_stages()
        self.assertEqual(set(full), set(statements))

    def test_the_candidate_stage_reads_turns_by_session(self):
        apply.owner_inputs(self.conn, declarations=DECLARATIONS)
        self.addCleanup(apply.release_owner_stages, self.conn)
        statements, tables = apply.owner_stages()
        top = statements[tables.index("owner_top")]
        plan = [row[3] for row in self.conn.execute("EXPLAIN QUERY PLAN " + top)]
        # turns_unique reads turns as t and u; the statement may name turns or sessions itself
        aliases = {"t", "u", "turns", "sessions"} | set(re.findall(
            r"\b(?:FROM|JOIN)\s+(?:turns_unique|turns|sessions)\s+(?:AS\s+)?(\w+)", top))
        self.assertIn("SEARCH t USING INDEX turns_by_session (harness=? AND session_id=?)", plan)
        scans = [detail for detail in plan if re.match(r"SCAN (\w+)", detail)
                 and re.match(r"SCAN (\w+)", detail).group(1) in aliases]
        self.assertEqual(scans, [], plan)

    def test_stage_intervals_match_the_cost_views(self):
        # Explicit gates on A, a close after its last gate; G planned with a child window and
        # no implementing gate (the implicit interval), closed by a verified gate.
        self.conn.execute("UPDATE task_records SET process = 'planned' WHERE task_id = ?", (G,))
        notes = {}
        for task_id, minute, kind, state in ((A, 2, "gate", "designed"), (A, 4, "gate", "implementing"),
                                             (A, 8, "close", None), (G, 39, "gate", "planned"),
                                             (G, 95, "gate", "verified")):
            note = notes[task_id] = notes.get(task_id, self.conn.execute(
                "SELECT MAX(note_index) FROM task_events WHERE task_id = ?", (task_id,)).fetchone()[0]) + 1
            self.conn.execute("INSERT INTO task_events VALUES (?, ?, ?, ?, NULL, ?, NULL, 'observed')",
                              (task_id, note, at(minute), kind, state))
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        cost = (apply.VIEWS / "cost.sql").read_text()
        self.assertIn(INTERVALS_MARKER, cost, "cost.sql no longer has its intervals step")
        head = cost.split(INTERVALS_MARKER)[0].replace("CREATE TEMP VIEW cost AS", "", 1)
        expected = sorted(self.conn.execute(
            f"{head})\nSELECT {INTERVAL_COLUMNS} FROM raw_intervals").fetchall(), key=repr)
        apply.owner_inputs(self.conn, declarations=DECLARATIONS)
        self.addCleanup(apply.release_owner_stages, self.conn)
        found = sorted(self.conn.execute(
            f"SELECT {INTERVAL_COLUMNS} FROM owner_stage_intervals").fetchall(), key=repr)
        self.assertEqual(found, expected)
        self.assertIn((G, "implementing", at(40), at(95), -1, 1), found)    # G1's first window
        self.assertIn((A, "implementing", at(4), at(8), 9, 0), found)       # closed by the close

    def test_the_resolution_can_run_twice_on_one_connection(self):
        full = self.frozen()
        first, second = [("claude-code", "ctl")], [("claude-code", "agent-sa"), ("codex", "cxs")]
        apply.owner_inputs(self.conn, declarations=DECLARATIONS)
        try:
            apply.owner_rows(self.conn, first)
            self.assertEqual(self.rows(apply.FROZEN), self.restricted(full, first))
            apply.owner_rows(self.conn, second)
            found = self.rows(apply.FROZEN)
            self.assertEqual(self.rows(apply.OWNER_SESSIONS), sorted(second, key=repr))
        finally:
            apply.release_owner_stages(self.conn)
        self.assertEqual(found, self.restricted(full, second))
        self.assertTrue(found)
        self.assertEqual(self.leftovers(), [(apply.FROZEN,)])
        self.conn.execute(f"DROP TABLE temp.{apply.FROZEN}")

    def test_a_failed_scoped_freeze_leaves_nothing_behind(self):
        statements, tables = apply.owner_stages()
        for stage, table in enumerate(tables):
            broken = list(statements)
            broken[stage] = f"CREATE TEMP TABLE {table} AS SELECT * FROM no_such_table"
            with self.subTest(table=table):
                with patch.object(apply, "owner_stages", return_value=(broken, tables)), \
                        self.assertRaisesRegex(sqlite3.OperationalError, "no_such_table"):
                    apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS,
                                             sessions=[("claude-code", "agent-sa")])
                self.assertEqual(self.leftovers(), [])
        # A malformed session row fails while owner_sessions is filled
        with self.assertRaises(sqlite3.ProgrammingError):
            apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS, sessions=[("claude-code",)])
        self.assertEqual(self.leftovers(), [])
        self.assertTrue(self.frozen([("claude-code", "agent-sa")]))

    def test_a_second_freeze_is_refused_by_the_view(self):
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        self.addCleanup(apply.thaw_turn_owners, self.conn)
        # Later work points the view at a table elsewhere: the frozen temp table is gone
        self.conn.execute(f"DROP TABLE temp.{apply.FROZEN}")
        with self.assertRaisesRegex(RuntimeError, "turn_owners is already frozen"):
            apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS,
                                     sessions=[("claude-code", "agent-sa")])
        self.assertEqual(self.conn.execute(
            "SELECT type FROM temp.sqlite_master WHERE name = 'turn_owners'").fetchall(), [("view",)])
        self.assertEqual([name for (name,) in self.leftovers()], ["turn_owners"])


if __name__ == "__main__":
    unittest.main()
