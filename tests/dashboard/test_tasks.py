from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path

from obs.index import db
from obs.views import calendar, holders
from obs.dashboard import snapshot
from obs.reports import runner
from obs.views import apply
from obs.work import join
from support.dashboard_fixtures import (NOW, TZ, add_event, add_file, add_session, add_task,
                                add_turn, ms, open_fixture, tasks_fixture)


def dicts(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


class Tasks(unittest.TestCase):
    """Two open tasks name one session that has two turns before either started; a closed
    task; an open task whose stamped session was never indexed; an unstamped start; an
    unjoined Codex session; and a task closed before the window."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = c = open_fixture(Path(tmp.name) / "obs"); self.addCleanup(c.close)
        tasks_fixture(c)
        # a parent whose own turns are attributed, a child closed in the window whose turns roll into the
        # parent's tree row, and a reopened task
        add_file(c, 4, "claude-code"); add_file(c, 5, "claude-code"); add_file(c, 6, "claude-code")
        add_session(c, 4, "claude-code", "s4", "a", ms(2026, 9, 20, 12), ms(2026, 9, 20, 13))
        add_session(c, 5, "claude-code", "s5", "a", ms(2026, 9, 20, 13), ms(2026, 9, 20, 14))
        add_session(c, 6, "claude-code", "s6", "a", ms(2026, 9, 10, 9), ms(2026, 9, 10, 10))
        add_turn(c, 4, "claude-code", "s4", "r7", 1, ms(2026, 9, 20, 12, 10), output=250)   # parent
        add_turn(c, 5, "claude-code", "s5", "r8", 1, ms(2026, 9, 20, 13, 10), output=400)   # child
        add_turn(c, 6, "claude-code", "s6", "r9", 1, ms(2026, 9, 10, 9, 10), output=300)    # reopened
        add_task(c, "a-00000c", "a", status="done", completed=ms(2026, 9, 20, 12, 30))
        add_event(c, "a-00000c", 0, ms(2026, 9, 20, 12, 5), "start", key="claude-code:s4")
        add_event(c, "a-00000c", 1, ms(2026, 9, 20, 12, 30), "close", key="claude-code:s4")
        add_task(c, "a-00000d", "a", status="done", completed=ms(2026, 9, 20, 13, 30))   # child, closed in the window
        c.execute("UPDATE task_records SET parent = 'a-00000c' WHERE task_id = 'a-00000d'")
        c.execute("UPDATE task_records SET child_count = 1 WHERE task_id = 'a-00000c'")
        add_event(c, "a-00000d", 0, ms(2026, 9, 20, 13, 5), "start", key="claude-code:s5")
        add_event(c, "a-00000d", 1, ms(2026, 9, 20, 13, 30), "close", key="claude-code:s5")
        add_task(c, "a-00000b", "a", status="doing", completed=ms(2026, 9, 10, 10))   # reopened, open again
        add_event(c, "a-00000b", 0, ms(2026, 9, 10, 9, 5), "start", key="claude-code:s6")
        add_event(c, "a-00000b", 1, ms(2026, 9, 10, 10), "close", key="claude-code:s6")
        self.win = calendar.window(NOW, 30, TZ)
        calendar.register_day(c, TZ)
        holders.prepare(c, self.win)
        apply.apply_views(c, now_ms=NOW, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            self.tables = {"task_usage": snapshot.facts(c, "task_usage", declarations=DECLARATIONS),
                           "task_diagnostics": snapshot.task_diagnostics(c)}
            self.tables["tasks"] = snapshot.tasks(c, self.tables)

    def test_task_usage_is_task_turns_in_the_window_and_inside_usage(self):
        rows = dicts(self.tables["task_usage"])
        self.assertEqual({(r["task"], r["stage"], r["session"], r["turns"]) for r in rows},
                         # r3 (s1, 10:10) is shared between the unrelated a-000001 and
                         # a-000002, so it is not in task_turns
                         {("a-000003", "unstaged", "claude-code:s2", 1),
                          ("a-00000c", "unstaged", "claude-code:s4", 1),
                          ("a-00000d", "unstaged", "claude-code:s5", 1),
                          ("a-00000b", "unstaged", "claude-code:s6", 1)})
        usage = {(r["session"], r["day"], r["model"]) for r in dicts(snapshot.facts(self.conn, "usage", declarations=DECLARATIONS))}
        self.assertTrue({(r["session"], r["day"], r["model"]) for r in rows} <= usage)

    def test_a_session_two_tasks_name_is_counted_once_with_both_tasks(self):
        shared = [r for r in dicts(self.tables["task_diagnostics"]) if r["kind"] == "unattributed_turns"]
        self.assertEqual(len(shared), 1)
        row = shared[0]
        self.assertEqual((row["session"], row["tasks"], row["task"], row["count"], row["context_tokens"]),
                         # r1 and r2 precede the windows (context 1000 + 1500)
                         ("claude-code:s1", ["a-000001", "a-000002"], None, 2, 2500))
        # r3 falls in both unrelated windows, so it is shared, not unattributed
        shared_rows = [r for r in dicts(self.tables["task_diagnostics"]) if r["kind"] == "shared_turns"]
        self.assertEqual([(r["session"], r["tasks"], r["turns"]) for r in shared_rows],
                         [("claude-code:s1", ["a-000001", "a-000002"], 1)])

    def test_diagnostics_sum_to_the_cost_report(self):
        expected = runner.run_view(self.conn, "cost", since_ms=self.win["start_ms"], now_ms=NOW, declarations=DECLARATIONS)["diagnostics"]
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        rows = dicts(self.tables["task_diagnostics"])
        def total(kind, column):
            return sum(r[column] for r in rows if r["kind"] == kind)
        self.assertEqual(total("unattributed_turns", "turns"), sum(r["turns"] for r in expected["unattributed_turns"]))
        self.assertEqual(total("unattributed_turns", "context_tokens"),
                         sum(r["context_tokens"] for r in expected["unattributed_turns"]))
        self.assertEqual(total("unjoined_session", "turns"), sum(r["turns"] for r in expected["unjoined_sessions"]))
        self.assertEqual(total("key_without_session", "count"), sum(r["events"] for r in expected["keys_without_sessions"]))
        self.assertEqual(total("unstamped_transition", "count"), expected["unstamped_transitions"])
        self.assertEqual(total("ambiguous_close", "count"), expected["ambiguous_closes"])
        unjoined = [r for r in rows if r["kind"] == "unjoined_session"]
        self.assertEqual([(r["session"], r["tasks"]) for r in unjoined], [("codex:x1", [])])

    def test_open_task_with_a_missing_join_is_kept_and_flagged(self):
        tasks = {r["task"]: r for r in dicts(self.tables["tasks"])}
        self.assertEqual(set(tasks), {"a-000001", "a-000002", "a-000003", "a-000004", "a-000005",
                                   "a-00000b", "a-00000c", "a-00000d"})
        self.assertEqual(tasks["a-000004"]["flags"], ["key_without_session"])
        self.assertEqual(tasks["a-000005"]["flags"], ["unstamped_transition"])
        # a flag is every diagnostic kind naming the task; s1's shared r3 names both windows
        self.assertEqual(tasks["a-000002"]["flags"], ["shared_turns", "unattributed_turns"])
        self.assertEqual(tasks["a-000003"]["flags"], [])
        self.assertEqual(tasks["a-000003"]["closed_day"], "2026-09-20")

    def view_rows(self, **view_args):
        apply.apply_views(self.conn, now_ms=NOW, **view_args, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            cursor = self.conn.execute("SELECT * FROM cost")
            return [c[0] for c in cursor.description], [list(r) for r in cursor]

    def test_the_filtered_any_status_rows_equal_the_since_rows(self):
        columns, direct = self.view_rows(since_ms=self.win["start_ms"])
        columns_all, rows = self.view_rows(any_status=True)
        apply.apply_views(self.conn, now_ms=NOW, declarations=DECLARATIONS)
        roots = snapshot.closed_roots(self.conn, self.win["start_ms"])
        task, scope, output = (columns.index(c) for c in ("task_id", "scope", "output_tokens"))
        self.assertEqual(columns_all, columns)
        self.assertEqual([r for r in rows if r[task] in roots], direct)
        # the comparison is not vacuous: a tree row with the child's tokens, and rows outside the stage set
        self.assertTrue(any(r[task] == "a-00000c" and r[scope] == "tree" and r[output] == 650 for r in direct))
        self.assertTrue({r[task] for r in rows} - {r[task] for r in direct})

    def test_stage_rows_are_the_cost_reports_for_tasks_closed_in_the_window(self):
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            stages = dicts(snapshot.task_stages(self.conn, self.win, self.tables,
                                                 snapshot.cost_rows(self.conn, NOW)))
        self.assertEqual({r["task"] for r in stages}, {"a-000003", "a-00000c", "a-00000d"})
        star = [r for r in stages if r["task"] == "a-000003" and r["scope"] == "own" and r["stage"] == "*"]
        self.assertEqual((star[0]["turns"], star[0]["closed_day"]), (1, "2026-09-20"))
        # cost_rows restores the default parameters: only closed tasks are selected again.
        self.assertEqual(self.conn.execute("SELECT any_status FROM report_params").fetchone()[0], 0)

    def test_dropped_tasks_use_last_close_event_for_closed_day_and_window_selection(self):
        c = self.conn
        add_task(c, "a-00000e", "a", status="dropped", completed=None)
        add_event(c, "a-00000e", 0, ms(2026, 7, 1, 10), "close", state="dropped")
        add_event(c, "a-00000e", 1, ms(2026, 9, 21, 15), "close", state="dropped")
        add_task(c, "a-00000f", "a", status="dropped", completed=None)
        add_event(c, "a-00000f", 0, ms(2026, 7, 2, 10), "close", state="dropped")
        add_task(c, "a-00000g", "a", status="dropped", completed=None)

        apply.apply_views(c, now_ms=NOW, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            tables = {"task_usage": snapshot.facts(c, "task_usage", declarations=DECLARATIONS),
                      "task_diagnostics": snapshot.task_diagnostics(c)}
            tables["tasks"] = snapshot.tasks(c, tables)
            stages = dicts(snapshot.task_stages(c, self.win, tables, snapshot.cost_rows(c, NOW)))

        tasks = {r["task"]: r for r in dicts(tables["tasks"])}
        self.assertEqual((tasks["a-00000e"]["closed_ms"], tasks["a-00000e"]["closed_day"]),
                         (ms(2026, 9, 21, 15), "2026-09-21"))
        self.assertNotIn("a-00000f", tasks)
        self.assertNotIn("a-00000g", tasks)
        self.assertEqual({r["task"] for r in stages}, {"a-000003", "a-00000c", "a-00000d", "a-00000e"})
        drop_stage = [r for r in stages if r["task"] == "a-00000e" and r["scope"] == "own" and r["stage"] == "*"]
        self.assertEqual(drop_stage[0]["closed_day"], "2026-09-21")

        columns, direct = self.view_rows(since_ms=self.win["start_ms"])
        _, rows = self.view_rows(any_status=True)
        apply.apply_views(c, now_ms=NOW, declarations=DECLARATIONS)
        roots = snapshot.closed_roots(c, self.win["start_ms"])
        self.assertIn("a-00000e", roots)
        self.assertNotIn("a-00000f", roots)
        self.assertNotIn("a-00000g", roots)
        task_idx = columns.index("task_id")
        self.assertEqual([r for r in rows if r[task_idx] in roots], direct)

    def test_decayed_drops_are_excluded_from_close_counts_until_confirmed(self):
        c = self.conn
        receipt = "decayed: was todo; class default; lifetime 30d; last attention 2026-08-01"
        fixtures = [
            # Decayed record (no prior close)
            {"task": {"id": "a-000010", "title": "Decayed", "status": "dropped", "tags": ["decayed"],
                      "created": "2026-08-01T10:00:00Z", "updated": "2026-09-21T15:00:00Z",
                      "notes": [{"at": "2026-08-01T10:00:00Z", "by": "add", "text": "created"},
                                {"at": "2026-09-21T15:00:00Z", "by": "decay", "text": receipt}]}},
            # Decayed record that previously had a deliberate close before reopening and decaying
            {"task": {"id": "a-000011", "title": "Reopened then decayed", "status": "dropped",
                      "tags": ["decayed"],
                      "created": "2026-08-01T10:00:00Z", "updated": "2026-09-21T16:00:00Z",
                      "notes": [{"at": "2026-08-01T10:00:00Z", "by": "add", "text": "created"},
                                {"at": "2026-09-19T12:00:00Z", "by": "drop", "text": "dropped"},
                                {"at": "2026-09-21T16:00:00Z", "by": "decay", "text": receipt}]}},
            # Deliberate drop
            {"task": {"id": "a-000012", "title": "Deliberate drop", "status": "dropped",
                      "created": "2026-08-01T10:00:00Z", "updated": "2026-09-21T15:00:00Z",
                      "notes": [{"at": "2026-08-01T10:00:00Z", "by": "add", "text": "created"},
                                {"at": "2026-09-21T15:00:00Z", "by": "drop", "text": "dropped"}]}},
            # Confirmed decayed drop (--rm-tag decayed)
            {"task": {"id": "a-000013", "title": "Confirmed drop", "status": "dropped",
                      "created": "2026-08-01T10:00:00Z", "updated": "2026-09-22T15:00:00Z",
                      "notes": [{"at": "2026-08-01T10:00:00Z", "by": "add", "text": "created"},
                                {"at": "2026-09-21T15:00:00Z", "by": "decay", "text": receipt},
                                {"at": "2026-09-22T15:00:00Z", "by": "edit", "text": "decay confirmed"}]}},
        ]
        for payload in fixtures:
            rec, evs, _ = join.task_index_rows(payload, NOW, "/c")
            db.replace_task(c, rec, evs, [])

        apply.apply_views(c, now_ms=NOW, declarations=DECLARATIONS)
        with apply.frozen_turn_owners(c, declarations=DECLARATIONS):
            tables = {"task_usage": snapshot.facts(c, "task_usage", declarations=DECLARATIONS),
                      "task_diagnostics": snapshot.task_diagnostics(c)}
            tables["tasks"] = snapshot.tasks(c, tables)
            stages = dicts(snapshot.task_stages(c, self.win, tables, snapshot.cost_rows(c, NOW)))

        roots = snapshot.closed_roots(c, self.win["start_ms"])
        added_roots = roots & {"a-000010", "a-000011", "a-000012", "a-000013"}
        self.assertEqual(added_roots, {"a-000012", "a-000013"})
        self.assertEqual({r["task"] for r in stages} & {"a-000010", "a-000011", "a-000012", "a-000013"},
                         {"a-000012", "a-000013"})
        # A decay receipt does not pull a decayed task into active dashboard tasks.
        tasks = {r["task"]: r for r in dicts(tables["tasks"])}
        self.assertNotIn("a-000010", tasks)
        # Even if pulled in by an earlier event, closed_ms stays NULL for a decayed record.
        self.assertIsNone(tasks["a-000011"]["closed_ms"])
        self.assertIsNotNone(tasks["a-000012"]["closed_ms"])
        self.assertIsNotNone(tasks["a-000013"]["closed_ms"])

        # Default cost view without since_ms also excludes decayed drops, while --task still works.
        columns, unwindowed = self.view_rows()
        task_idx = columns.index("task_id")
        unwindowed_ids = {r[task_idx] for r in unwindowed} & {"a-000010", "a-000011", "a-000012", "a-000013"}
        self.assertEqual(unwindowed_ids, {"a-000012", "a-000013"})
        _, explicit = self.view_rows(task_id="a-000010")
        self.assertEqual({r[task_idx] for r in explicit}, {"a-000010"})
