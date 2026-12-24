"""The cost report for one task: ownership is resolved only for the sessions its subtree
can own responses in, and the rows are those a resolution of every session gives."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from obs.index import db
from obs.reports import runner
from obs.views import apply
from support.concurrency_fixture import A, B, C, CA, CB, G, G1, G2, Z, at, build
from support.harness_metadata import DECLARATIONS

NOW = at(200)
OWNER_DIAGNOSTICS = ("unattributed_turns", "unjoined_sessions", "concurrency")
CTL_TREE = {("claude-code", sid) for sid in (
    "ctl", "agent-sa", "agent-sg1", "agent-sab", "agent-sz", "agent-se", "agent-sn", "agent-own", "agent-sd")}
SUBTREES = {A: {A}, B: {B}, C: {C}, G: {G, G1, G2}, G1: {G1}, G2: {G2}, CA: {CA}, CB: {CB}, Z: {Z}}


class TaskCostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        build(self.conn)
        # Unowned responses: on the controller between windows, on a subagent of it, and in
        # a session no window names.
        self.add_session(40, "claude-code", "orphan")
        for file_id, harness, sid, response, minute in (
                (20, "claude-code", "ctl", "ctl-gap", 15), (21, "claude-code", "agent-sa", "sa-gap", 35),
                (30, "codex", "cxr", "cxr-gap", 135), (40, "claude-code", "orphan", "orphan-1", 5)):
            self.add_turn(file_id, harness, sid, response, minute)

    def add_session(self, file_id, harness, sid, parent=None, subagent=0):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
            "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, malformed_lines, "
            "indexed_schema, extractors) VALUES (?, ?, ?, ?, 1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 13, '')",
            (file_id, harness, f"/cost-{file_id}", file_id))
        self.conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, 'demo', 'main', '/c', 'cli', 'm', ?, NULL, ?, 1, ?, ?, "
            "1, 1, 0, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)",
            (file_id, harness, sid, parent, subagent, at(0), at(160)))

    def add_turn(self, file_id, harness, sid, response, minute):
        self.conn.execute("INSERT INTO turns VALUES (?, ?, ?, ?, 1, ?, 'm', 100, 20, 5, 80, 10, 0, "
                          "NULL, 0, 10, 5, '{}', NULL)", (file_id, harness, sid, response, at(minute)))

    def report(self, task_id, **scope):
        return runner.run_view(self.conn, "cost", task_id=task_id, now_ms=NOW,
                               declarations=DECLARATIONS, **scope)

    def dicts(self, sql, parameters=()):
        cursor = self.conn.execute(sql, parameters)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]

    def sessions(self, task_id):
        apply.apply_views(self.conn, task_id=task_id, now_ms=NOW, declarations=DECLARATIONS)
        return apply.task_sessions(self.conn, task_id)

    def full(self, task_id, **scope):
        """The task's cost rows, its subtree's owner rows and the owner diagnostics over a
        resolution of every session."""
        apply.apply_views(self.conn, task_id=task_id, now_ms=NOW, declarations=DECLARATIONS, **scope)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            return (self.dicts("SELECT * FROM cost"), self.owners(SUBTREES[task_id]),
                    {name: self.dicts(runner.COST_DIAGNOSTICS[name]) for name in OWNER_DIAGNOSTICS})

    def owners(self, members):
        return sorted((row for row in self.dicts("SELECT * FROM turn_owners") if row["task_id"] in members), key=repr)

    def test_a_task_reports_the_rows_a_full_resolution_gives(self):
        ownerships, bases = set(), set()
        for task_id, members in SUBTREES.items():
            with self.subTest(task_id):
                cost, owners, _ = self.full(task_id)
                self.assertEqual(self.report(task_id)["rows"], cost)
                with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS,
                                              sessions=self.sessions(task_id)):
                    self.assertEqual(self.owners(members), owners)
                ownerships |= {(row["ownership"], row["sharers"]) for row in owners}
                bases |= {row["window_session_key"] == f"{row['harness']}:{row['session_id']}" for row in owners}
        # The fixture reaches responses shared with a task outside the subtree, and both
        # direct and inherited ownership.
        self.assertTrue({("sole", 1), ("chain", 1), ("prompt", 1), ("shared", 2)} <= ownerships, ownerships)
        self.assertEqual(bases, {True, False})

    def test_a_task_resolves_its_sessions_and_their_subagents_only(self):
        self.assertEqual(set(self.sessions(A)), CTL_TREE)
        self.assertEqual(set(self.sessions(C)), {("claude-code", "agent-own"), ("claude-code", "agent-sd")})
        self.assertEqual(set(self.sessions(CA)), {("codex", "cxr"), ("codex", "cxs")})

    def test_a_goal_resolves_its_descendants_sessions(self):
        self.conn.execute("DELETE FROM task_events WHERE task_id = ?", (G,))
        self.conn.execute("UPDATE task_records SET parent = ? WHERE task_id = ?", (G2, CA))
        self.assertEqual(set(self.sessions(G)), CTL_TREE | {("codex", "cxr"), ("codex", "cxs")})
        self.conn.execute("UPDATE task_records SET parent = ? WHERE task_id = ?", (CA, G))    # a cycle
        self.assertEqual(set(self.sessions(CA)), CTL_TREE | {("codex", "cxr"), ("codex", "cxs")})

    def test_a_task_without_windows_resolves_no_session(self):
        for task_id in (Z, "demo-unknown"):
            with self.subTest(task_id):
                self.assertEqual(self.sessions(task_id), [])
                found = self.report(task_id)
                self.assertEqual(found["diagnostics"]["unattributed_turns"], [])
                self.assertEqual(found["diagnostics"]["concurrency"]["shared"]["turns"], 0)
                self.assertEqual([row["turns"] for row in found["rows"]], [0] if task_id == Z else [])

    def test_a_subagent_flag_on_any_copy_brings_the_session_in(self):
        self.add_session(41, "claude-code", "late-child")
        self.add_session(42, "claude-code", "late-child", parent="ctl", subagent=1)
        self.add_session(43, "claude-code", "resumed", parent="ctl")    # a parent, but no subagent
        self.assertEqual(set(self.sessions(A)), CTL_TREE | {("claude-code", "late-child")})

    def test_owner_diagnostics_cover_the_tasks_sessions(self):
        for task_id in SUBTREES:
            for scope in ({}, {"harness": "claude-code"}, {"since_ms": at(20)}, {"project": "other"}):
                with self.subTest(task=task_id, **scope):
                    keys = {f"{harness}:{sid}" for harness, sid in self.sessions(task_id)}
                    _, _, every = self.full(task_id, **scope)
                    found = self.report(task_id, **scope)["diagnostics"]
                    self.assertEqual(found["unattributed_turns"],
                                     [row for row in every["unattributed_turns"] if row["session_key"] in keys])
                    self.assertEqual(found["unjoined_sessions"], [])
                    self.assertFalse(keys & {row["session_key"] for row in every["unjoined_sessions"]})
        self.assertEqual([row["session_key"] for row in self.report(A)["diagnostics"]["unattributed_turns"]],
                         ["claude-code:agent-sa", "claude-code:ctl"])
        # C's sessions meet no two unrelated windows but its own subagent's; CA's one shared
        # response is not A's.
        self.assertEqual(self.report(CA)["diagnostics"]["concurrency"]["shared"]["turns"], 1)
        self.assertGreater(self.report(A)["diagnostics"]["concurrency"]["shared"]["turns"], 1)

    def test_a_report_without_a_task_keeps_every_session(self):
        found = runner.run_view(self.conn, "cost", now_ms=NOW, declarations=DECLARATIONS)["diagnostics"]
        self.assertEqual([row["session_key"] for row in found["unjoined_sessions"]], ["claude-code:orphan"])
        self.assertIn("codex:cxr", {row["session_key"] for row in found["unattributed_turns"]})

    def test_the_scoped_diagnostic_reads_turns_by_session(self):
        sessions = self.sessions(A)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS, sessions=sessions):
            plan = [row[3] for row in self.conn.execute(
                "EXPLAIN QUERY PLAN " + runner.TASK_UNATTRIBUTED_TURNS, (json.dumps(sessions),))]
        self.assertIn("SEARCH t USING INDEX turns_by_session (harness=? AND session_id=?)", plan)
        self.assertEqual([step for step in plan if re.match(r"SCAN (t|u|s)\b", step)], [], plan)


if __name__ == "__main__":
    unittest.main()
