import copy
import json
from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path

from obs.views import calendar, holders
from obs.index import db
from obs.reports import runner
from obs.views import apply
from support.concurrency_fixture import A, B, C, CA, CB, CTL, G, G1, G2, add_calls, at, build, cte_names


class ConcurrentOwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        build(self.conn)
        apply.apply_views(self.conn, declarations=DECLARATIONS)

    def owners(self):
        found = {}
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            rows = self.conn.execute(
                "SELECT response_id, task_id, ownership, sharers, cause FROM turn_owners").fetchall()
        for response, task, ownership, sharers, cause in rows:
            found.setdefault(response, []).append((task, ownership, sharers, cause))
        return {response: sorted(rows) for response, rows in found.items()}

    def test_dispatch_availability_follows_declared_prompt_provenance(self):
        data = copy.deepcopy(DECLARATIONS)
        data['claude-code']['fields']['calls[].prompt']['provenance'] = []
        with apply.frozen_turn_owners(self.conn, declarations=data):
            causes = {r[0] for r in self.conn.execute("SELECT cause FROM turn_owners WHERE response_id = 'sn-1'")}
        self.assertEqual(causes, {'prompt_unavailable'})

    def test_each_response_resolves_by_the_rule(self):
        self.assertEqual(self.owners(), {
            "ctl-solo": [(A, "sole", 1, None)],
            # B opened later; latest-open would have charged B
            "sa-1": [(A, "prompt", 1, None)],
            "sab-1": [(A, "shared", 2, "prompt_names_several"),
                      (B, "shared", 2, "prompt_names_several")],
            "sz-1": [(A, "shared", 2, "prompt_names_unopened"),
                     (B, "shared", 2, "prompt_names_unopened")],
            # its prompt's only id is not a task, so it names none
            "se-1": [(A, "shared", 2, "prompt_names_none"), (B, "shared", 2, "prompt_names_none")],
            "sn-1": [(A, "shared", 2, "no_prompt"), (B, "shared", 2, "no_prompt")],
            "ctl-1": [(A, "shared", 2, "controller"), (B, "shared", 2, "controller")],
            # names G1 while G and A are open: G, the ancestor, although A opened later
            "sg1-2": [(G, "prompt", 1, None)],
            # names G1 while G and G1 are open, G resumed last: one chain, step 2 skipped
            "sg1-3": [(G, "chain", 1, None)],
            "ctl-4": [(G1, "chain", 1, None)],
            "ctl-5": [(G1, "shared", 2, "controller"), (G2, "shared", 2, "controller")],
            # its own stamped window beats the inherited A and B
            "own-6": [(C, "sole", 1, None)],
            "cxs-7": [(CA, "shared", 2, "prompt_unavailable"),
                      (CB, "shared", 2, "prompt_unavailable")],
            # direct windows of a subagent: shared, although its own prompt names C
            "sd-8": [(A, "shared", 2, "controller"), (C, "shared", 2, "controller")],
        })

    def test_task_turns_holds_owned_responses_once(self):
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        self.addCleanup(apply.thaw_turn_owners, self.conn)
        rows = self.conn.execute(
            "SELECT response_id, COUNT(*) FROM task_turns GROUP BY response_id").fetchall()
        self.assertEqual(sorted(r for r, _ in rows),
                         ["ctl-4", "ctl-solo", "own-6", "sa-1", "sg1-2", "sg1-3"])
        self.assertTrue(all(count == 1 for _, count in rows))
        columns = [d[0] for d in self.conn.execute("SELECT * FROM task_turns LIMIT 0").description]
        self.assertEqual(columns[-2:], ["stage_close_ms", "ownership"])

    def test_leaf_reduction_and_the_prompt_chain_tiebreak(self):
        # Extra scenario on top of the fixture: G, its step G1 and the unrelated A are open
        # together on the controller, then park at once.
        for task_id, minute, kind in ((G, 152, "resume"), (G1, 153, "resume"),
                                      (A, 154, "resume"), (G, 158, "park"),
                                      (G1, 158, "park"), (A, 158, "park")):
            note = self.conn.execute("SELECT MAX(note_index) + 1 FROM task_events "
                                     "WHERE task_id = ?", (task_id,)).fetchone()[0]
            self.conn.execute("INSERT INTO task_events VALUES (?, ?, ?, ?, ?, NULL, NULL, "
                              "'observed')", (task_id, note, at(minute), kind, CTL))
        for response, file_id, session in (("ctl-9", 20, "ctl"), ("sg1-9", 22, "agent-sg1")):
            self.conn.execute("INSERT INTO turns VALUES (?, 'claude-code', ?, ?, 1, ?, 'm', 100, "
                              "20, 5, 80, 10, 0, NULL, 0, 10, 5, '{}', NULL)",
                              (file_id, session, response, at(155) + 30_000))
        found = {k: v for k, v in self.owners().items() if k in ("ctl-9", "sg1-9")}
        self.assertEqual(found, {
            # G is G1's ancestor, so leaf reduction drops it and G1 and A share (rows sorted by id)
            "ctl-9": [(G1, "shared", 2, "controller"), (A, "shared", 2, "controller")],
            # split by A; the prompt names G1, narrowing to the chain G and G1; G1 opened last
            "sg1-9": [(G1, "prompt", 1, None)],
        })

    def nested_child(self, parent_session):
        # The subagent agent-sa dispatches a nested child whose prompt names C while
        # A, B and C are open on the root controller. The dispatch row comes from the
        # dispatcher's own file (21). The index records the root as the child's parent,
        # so the child's work can be attributed using the root's claim windows.
        for task_id, minute, kind in ((A, 170, "resume"), (B, 170, "resume"),
                                      (C, 170, "resume"), (A, 180, "park"),
                                      (B, 180, "park"), (C, 180, "park")):
            note = self.conn.execute("SELECT MAX(note_index) + 1 FROM task_events "
                                     "WHERE task_id = ?", (task_id,)).fetchone()[0]
            self.conn.execute("INSERT INTO task_events VALUES (?, ?, ?, ?, ?, NULL, NULL, "
                              "'observed')", (task_id, note, at(minute), kind, CTL))
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                          "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                          "malformed_lines, indexed_schema, extractors) VALUES (29, 'claude-code', '/concurrency-29', 29, "
                          "1, 1, 1, 1, NULL, 'none', '{}', 0, 0, 13, '')")
        self.conn.execute("INSERT INTO sessions VALUES (29, 'claude-code', 'agent-nest', 'demo', "
                          "'main', '/c', 'cli', 'm', ?, NULL, 1, 1, ?, ?, 1, 1, 0, 0, 0, 1.0, "
                          "0, 0, 0, 0, '{}', 0, 0, '[]', NULL, NULL, NULL)",
                          (parent_session, at(0), at(190)))
        self.conn.execute("INSERT INTO dispatch_prompts VALUES (21, 'claude-code', 'agent-sa', "
                          "'call-nest', 'agent-nest', ?, ?)", (at(171), json.dumps([C])))
        self.conn.execute("INSERT INTO turns VALUES (29, 'claude-code', 'agent-nest', 'nest-1', "
                          "1, ?, 'm', 100, 20, 5, 80, 10, 0, NULL, 0, 10, 5, '{}', NULL)",
                          (at(175) + 30_000,))
        apply.apply_views(self.conn, now_ms=at(200), declarations=DECLARATIONS)
        return self.owners().get("nest-1")

    def test_a_nested_childs_prompt_selects_its_window_under_unrelated_root_windows(self):
        # A and B opened with C, but the nested child's prompt (from agent-sa's file) names C
        self.assertEqual(self.nested_child("ctl"), [(C, "prompt", 1, None)])

    def test_every_resolution_cte_and_stage_is_prefixed(self):
        self.assertEqual(
            cte_names("WITH a AS (SELECT 1), b(x, y) AS MATERIALIZED (SELECT 1, 2), "
                      "c(z) AS NOT MATERIALIZED (SELECT 3) SELECT * FROM a, b, c"),
            ["a", "b", "c"],
        )
        names = cte_names(apply.OWNER_STAGES.read_text())
        self.assertTrue(names)
        self.assertEqual([n for n in names if not n.startswith("owner_")], [])
        _, tables = apply.owner_stages()
        self.assertEqual([t for t in tables if not t.startswith("owner_")], [apply.FROZEN])


class ConcurrentCostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        build(self.conn)

    def cost(self, task, **filters):
        result = runner.run_view(self.conn, "cost", task_id=task, now_ms=at(200), **filters, declarations=DECLARATIONS)
        return {(r["scope"], r["stage"]): r for r in result["rows"]}, result["diagnostics"]

    def test_a_task_is_charged_its_own_and_shown_its_shared(self):
        rows, _ = self.cost(A)
        star = rows[("own", "*")]
        self.assertEqual((star["turns"], star["uncached_tokens"], star["output_tokens"]), (2, 160, 20))
        self.assertEqual((star["shared_turns"], star["shared_uncached_tokens"],
                          star["shared_output_tokens"]), (6, 480, 60))

    def test_a_goal_tree_owns_what_its_steps_share(self):
        goal, _ = self.cost(G)
        self.assertEqual((goal[("own", "*")]["turns"], goal[("own", "*")]["shared_turns"]), (2, 0))
        self.assertEqual((goal[("tree", "*")]["turns"], goal[("tree", "*")]["shared_turns"]), (4, 0))
        step, _ = self.cost(G1)
        self.assertEqual((step[("own", "*")]["turns"], step[("own", "*")]["shared_turns"]), (1, 1))

    def test_a_tree_row_shares_a_response_with_a_sharer_outside_it(self):
        # Extra scenario on top of the fixture: G's steps G1 and G2 open on the controller,
        # the unrelated A two minutes later (G itself is not open), and all park at once.
        # ctl-11, before A opens, is shared by G1 and G2 only: G's tree holds both sharers
        # and owns it. ctl-10 is shared by all three: G's tree holds two of its three
        # sharers (1 < hits < sharers) and only shows it.
        plain = {task: self.cost(task)[0] for task in (G, A)}
        for task_id, minute, kind in ((G1, 160, "resume"), (G2, 160, "resume"),
                                      (A, 162, "resume"), (G1, 170, "park"),
                                      (G2, 170, "park"), (A, 170, "park")):
            note = self.conn.execute("SELECT MAX(note_index) + 1 FROM task_events "
                                     "WHERE task_id = ?", (task_id,)).fetchone()[0]
            self.conn.execute("INSERT INTO task_events VALUES (?, ?, ?, ?, ?, NULL, NULL, "
                              "'observed')", (task_id, note, at(minute), kind, CTL))
        for response, minute in (("ctl-11", 161), ("ctl-10", 165)):
            self.conn.execute("INSERT INTO turns VALUES (20, 'claude-code', 'ctl', ?, 1, ?, "
                              "'m', 100, 20, 5, 80, 10, 0, NULL, 0, 10, 5, '{}', NULL)",
                              (response, at(minute) + 30_000))
        apply.apply_views(self.conn, now_ms=at(200), declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            found = sorted(self.conn.execute(
                "SELECT response_id, task_id, ownership, sharers, cause FROM turn_owners "
                "WHERE response_id IN ('ctl-10', 'ctl-11')"))
        self.assertEqual(found,
            [("ctl-10", G1, "shared", 3, "controller"), ("ctl-10", G2, "shared", 3, "controller"),
             ("ctl-10", A, "shared", 3, "controller"),
             ("ctl-11", G1, "shared", 2, "controller"), ("ctl-11", G2, "shared", 2, "controller")])
        delta = lambda row, before: tuple(row[k] - before[k] for k in (
            "turns", "uncached_tokens", "output_tokens",
            "shared_turns", "shared_uncached_tokens", "shared_output_tokens"))
        goal, _ = self.cost(G)
        # ctl-11 owned (hits 2 = sharers 2), ctl-10 shared (hits 2 < sharers 3)
        self.assertEqual(delta(goal[("tree", "*")], plain[G][("tree", "*")]), (1, 80, 10, 1, 80, 10))
        self.assertEqual(delta(goal[("own", "*")], plain[G][("own", "*")]), (0, 0, 0, 0, 0, 0))
        other, _ = self.cost(A)
        self.assertEqual(delta(other[("own", "*")], plain[A][("own", "*")]), (0, 0, 0, 1, 80, 10))

    def test_a_harness_filter_keeps_whole_responses(self):
        rows, _ = self.cost(CA, harness="codex")
        self.assertEqual((rows[("own", "*")]["turns"], rows[("own", "*")]["shared_turns"]), (0, 1))

    def test_concurrency_counts_each_response_once_by_resolution(self):
        _, diagnostics = self.cost(None)
        figures = lambda n: {"turns": n, "uncached_tokens": 80 * n, "output_tokens": 10 * n}
        self.assertEqual(diagnostics["concurrency"], {
            "prompt": figures(2),
            "shared": {**figures(8), "by_cause": {
                "controller": figures(3), "prompt_names_several": figures(1),
                "prompt_names_unopened": figures(1), "prompt_names_none": figures(1),
                "no_prompt": figures(1), "prompt_unavailable": figures(1)}}})
        # The Codex response is in no session of A's.
        _, diagnostics = self.cost(A)
        self.assertEqual(diagnostics["concurrency"], {
            "prompt": figures(2),
            "shared": {**figures(7), "by_cause": {
                "controller": figures(3), "prompt_names_several": figures(1),
                "prompt_names_unopened": figures(1), "prompt_names_none": figures(1),
                "no_prompt": figures(1), "prompt_unavailable": figures(0)}}})

    def test_the_population_is_owned_shared_and_unowned(self):
        _, diagnostics = self.cost(None)
        population = self.conn.execute("SELECT COUNT(*) FROM turns_unique").fetchone()[0]
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            owned = self.conn.execute("SELECT COUNT(*) FROM task_turns").fetchone()[0]
        unowned = sum(r["turns"] for r in diagnostics["unattributed_turns"]
                      + diagnostics["unjoined_sessions"])
        self.assertEqual(population, owned + diagnostics["concurrency"]["shared"]["turns"] + unowned)
        self.assertEqual((population, owned, unowned), (14, 6, 0))

    def test_the_table_form_prints_the_concurrency_line(self):
        text = runner.render(runner.run_view(self.conn, "cost", task_id=A, now_ms=at(200), declarations=DECLARATIONS))
        self.assertIn("concurrency: prompt 2/180, shared 7/630", text)

    def test_a_cost_report_resolves_ownership_once(self):
        import sqlite3
        from unittest.mock import patch
        names = set(cte_names(apply.OWNER_STAGES.read_text()))
        reads = {"before": 0, "frozen": 0}
        frozen = [False]
        real_freeze, real_thaw = apply.freeze_turn_owners, apply.thaw_turn_owners
        def freeze(conn, **scope):
            real_freeze(conn, **scope); frozen[0] = True
        def thaw(conn):
            frozen[0] = False; real_thaw(conn)
        def authorize(action, table, column, db, source):
            if action == sqlite3.SQLITE_READ and source in names:
                reads["frozen" if frozen[0] else "before"] += 1
            return sqlite3.SQLITE_OK
        self.conn.set_authorizer(authorize)
        try:
            with patch.object(apply, "freeze_turn_owners", freeze), \
                    patch.object(apply, "thaw_turn_owners", thaw):
                runner.run_view(self.conn, "cost", task_id=A, now_ms=at(200), declarations=DECLARATIONS)
        finally:
            self.conn.set_authorizer(None)
        self.assertGreater(reads["before"], 0)    # the freeze itself resolves, once
        self.assertEqual(reads["frozen"], 0)      # rows and every diagnostic read the table
        # the thaw leaves neither the frozen view nor any stage table behind
        self.assertEqual(self.conn.execute(
            "SELECT name FROM temp.sqlite_master WHERE name = 'turn_owners' "
            "OR name LIKE 'owner%' OR name = ?", (apply.FROZEN,)).fetchall(), [])

    def test_a_failing_thaw_does_not_hide_the_cost_errors(self):
        import sqlite3
        from unittest.mock import patch
        with patch.object(runner, "COST_DIAGNOSTICS", {"broken": "SELECT * FROM no_such_table"}), \
                patch.object(apply, "thaw_turn_owners", side_effect=RuntimeError("thaw failed")), \
                self.assertRaises(sqlite3.OperationalError) as caught:
            runner.run_view(self.conn, "cost", task_id=A, now_ms=at(200), declarations=DECLARATIONS)
        self.assertIn("no_such_table", str(caught.exception))
        self.assertTrue(any("thaw failed" in note for note in caught.exception.__notes__))
        # the patched thaw never ran, so drop the frozen view for the cleanup
        apply.thaw_turn_owners(self.conn)

    def test_a_second_freeze_fails(self):
        apply.apply_views(self.conn, now_ms=at(200), declarations=DECLARATIONS)
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        try:
            with self.assertRaises(RuntimeError):
                apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        finally:
            apply.thaw_turn_owners(self.conn)


class ConcurrentCallTests(unittest.TestCase):
    """The cost view counts calls only for the responses its members hold (obs-90ce57)."""
    BOUND = ("    AND (harness, response_id) IN (\n"
             "      SELECT r.harness, r.response_id FROM member_rows r\n"
             "      LEFT JOIN shared_hits h ON h.root_id = r.root_id AND h.scope = r.scope\n"
             "        AND h.harness = r.harness AND h.response_id = r.response_id\n"
             "      WHERE COALESCE(h.hits, 1) = r.sharers\n"
             "    )\n")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        build(self.conn)
        add_calls(self.conn)
        # a since filter selects tasks by completion, after the turns and the early calls
        self.conn.execute("UPDATE task_records SET completed_ms = ?", (at(160),))

    def calls(self, task, **filters):
        rows = runner.run_view(self.conn, "cost", task_id=task, now_ms=at(200), **filters, declarations=DECLARATIONS)["rows"]
        return {(r["scope"], r["stage"]): r["tool_calls"] for r in rows}

    def unbounded(self, **filters):
        """Cost rows from the same SQL with the response bound removed, aggregating every call."""
        sql = (apply.VIEWS / "cost.sql").read_text()
        self.assertEqual(sql.count(self.BOUND), 1)
        apply.apply_views(self.conn, now_ms=at(200), **filters, declarations=DECLARATIONS)
        self.conn.execute("DROP VIEW temp.cost")
        self.conn.execute(sql.replace(self.BOUND, ""))
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            cursor = self.conn.execute("SELECT * FROM cost")
            keys = [column[0] for column in cursor.description]
            return [dict(zip(keys, row)) for row in cursor]

    def test_a_task_counts_its_responses_calls_at_any_time_and_canonical_copy_only(self):
        # ctl-solo and sa-1, two calls each; the later copy, the Codex sa-1 and the
        # changed-response copy stay out
        self.assertEqual(self.calls(A)[("own", "*")], 4)
        self.assertEqual(self.calls(A, since_ms=at(0))[("own", "*")], 4)

    def test_a_goal_tree_counts_its_steps_calls(self):
        # the tree adds G1's ctl-4 and ctl-5, which G1 and G2 share inside it
        goal = self.calls(G)
        self.assertEqual((goal[("own", "*")], goal[("tree", "*")]), (4, 8))

    def test_shared_responses_carry_no_calls(self):
        self.assertEqual(self.calls(CA)[("own", "*")], 0)

    def test_bounding_calls_by_response_changes_no_row(self):
        cases = ({}, {"any_status": True}, {"task_id": A}, {"task_id": G}, {"project": "demo"},
                 {"harness": "claude-code"}, {"harness": "codex"}, {"since_ms": at(60)},
                 {"project": "demo", "harness": "claude-code", "since_ms": at(60)},
                 {"task_id": "demo-missing"}, {"since_ms": at(300)})
        for filters in cases:
            with self.subTest(**filters):
                expected = self.unbounded(**filters)
                apply.apply_views(self.conn, now_ms=at(200), **filters, declarations=DECLARATIONS)
                with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
                    cursor = self.conn.execute("SELECT * FROM cost")
                    keys = [column[0] for column in cursor.description]
                    self.assertEqual([dict(zip(keys, row)) for row in cursor], expected)
        self.assertTrue(self.unbounded())
        self.assertFalse(self.unbounded(task_id="demo-missing"))


class ConcurrentDashboardTests(unittest.TestCase):
    def test_shared_turns_rows_sum_to_the_reports_shared(self):
        from obs.dashboard import snapshot
        from support.dashboard_fixtures import NOW, TZ
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(conn.close)
        build(conn)
        win = calendar.window(NOW, 30, TZ)
        expected = runner.run_view(conn, "cost", since_ms=win["start_ms"], now_ms=NOW, declarations=DECLARATIONS)
        calendar.register_day(conn, TZ)
        holders.prepare(conn, win)
        apply.apply_views(conn, now_ms=NOW, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(conn, declarations=DECLARATIONS):
            table = snapshot.task_diagnostics(conn)
        kind, turns, tasks = (table["columns"].index(c) for c in ("kind", "turns", "tasks"))
        shared = [row for row in table["rows"] if row[kind] == "shared_turns"]
        self.assertEqual(sum(row[turns] for row in shared),
                         expected["diagnostics"]["concurrency"]["shared"]["turns"])
        self.assertIn([A, B], [row[tasks] for row in shared])
        self.assertFalse([row for row in table["rows"] if row[kind] == "unattributed_turns"])


class StageAnchorTests(unittest.TestCase):
    """turn_owners names the interval its stage rank chose: the gate's note, or the implicit rule."""

    def setUp(self):
        from support.dashboard_fixtures import add_event, add_file, add_session, add_task, add_turn, ms
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        self.at = lambda minute: ms(2026, 9, 25, 9) + minute * 60_000
        self.add_event, self.add_task, self.add_turn = add_event, add_task, add_turn
        add_file(self.conn, 1, "claude-code")
        add_session(self.conn, 1, "claude-code", "s", "demo", self.at(0), self.at(60))

    def anchor(self, response):
        apply.apply_views(self.conn, now_ms=self.at(60), declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            return self.conn.execute(
                "SELECT stage, stage_open_note, stage_implicit FROM turn_owners WHERE response_id = ?",
                (response,)).fetchone()

    def window(self, task, process="direct"):
        self.add_task(self.conn, task, "demo", process=process)
        self.add_event(self.conn, task, 0, self.at(0), "start", "claude-code:s")

    def test_stage_anchor_names_the_selected_gate(self):
        self.window(A)
        self.add_event(self.conn, A, 3, self.at(1), "gate", state="implementing")
        self.add_event(self.conn, A, 5, self.at(1), "gate", state="implementing")
        self.add_turn(self.conn, 1, "claude-code", "s", "r1", 1, self.at(2))
        self.assertEqual(self.anchor("r1"), ("implementing", 5, 0))

    def test_implicit_stage_anchor_has_no_note(self):
        self.window(A, process="planned")
        self.add_task(self.conn, B, "demo")
        self.conn.execute("UPDATE task_records SET parent = ? WHERE task_id = ?", (A, B))
        self.add_event(self.conn, B, 0, self.at(1), "start", "claude-code:s")
        self.add_event(self.conn, B, 1, self.at(3), "park", "claude-code:s")
        self.add_event(self.conn, A, 1, self.at(1), "park", "claude-code:s")
        self.add_event(self.conn, A, 2, self.at(4), "resume", "claude-code:s")
        self.add_turn(self.conn, 1, "claude-code", "s", "r1", 1, self.at(5))
        self.assertEqual(self.anchor("r1"), ("implementing", None, 1))

    def test_unstaged_response_has_no_anchor(self):
        self.window(A)
        self.add_turn(self.conn, 1, "claude-code", "s", "r1", 1, self.at(2))
        self.assertEqual(self.anchor("r1"), ("unstaged", None, None))
