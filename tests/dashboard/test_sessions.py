from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path

from obs.views import calendar, holders
from obs.dashboard import snapshot
from obs.views import apply
from support.dashboard_fixtures import NOW, TZ, add_event, add_task, mixed, ms, open_fixture


def dicts(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


class Sessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = c = open_fixture(Path(tmp.name) / "obs"); self.addCleanup(c.close)
        mixed(c)
        add_task(c, "a-000001", "a")
        add_event(c, "a-000001", 0, ms(2026, 9, 20, 9, 30), "start", key="claude-code:s1")
        self.env = {"XDG_CONFIG_HOME": str(Path(tmp.name) / "config")}  # no quiet hours
        calendar.register_day(c, TZ)
        holders.prepare(c, calendar.window(NOW, 30, TZ))
        apply.apply_views(c, now_ms=NOW)

    def test_sessions_are_the_owned_keys_with_parent_links(self):
        rows = {r["session"]: r for r in dicts(snapshot.sessions(self.conn, self.env, declarations=DECLARATIONS))}
        self.assertEqual(set(rows), {"claude-code:s1", "claude-code:s2", "claude-code:s3", "codex:x1"})
        self.assertEqual((rows["claude-code:s2"]["parent"], rows["claude-code:s2"]["subagent"]),
                         ("claude-code:s1", 1))
        self.assertIsNone(rows["claude-code:s1"]["parent"])
        self.assertEqual(rows["claude-code:s1"]["transcript"], "/t/1.jsonl")
        self.assertEqual(rows["claude-code:s1"]["start_day"], "2026-08-01")

    def test_session_measures_stalls_and_naming_tasks(self):
        rows = {r["session"]: r for r in dicts(snapshot.sessions(self.conn, self.env, declarations=DECLARATIONS))}
        s1, x1 = rows["claude-code:s1"], rows["codex:x1"]
        self.assertEqual(s1["stalls"], 1)                  # one 700 s wait, nothing masked
        self.assertEqual(s1["turn_one_context"], 1000)    # seq 1, even before the window
        self.assertEqual(s1["tasks"], ["a-000001"])
        self.assertEqual(x1["tasks"], [])
        self.assertEqual((x1["questions_with_rec"], x1["rec_accepted"]), (None, None))
        self.assertNotIn("waits", snapshot.sessions(self.conn, self.env, declarations=DECLARATIONS)["columns"])

    def test_coverage_counts_sessions_effort_missing_files_and_unowned(self):
        rows = {(r["harness"], r["project"]): r for r in dicts(snapshot.coverage(self.conn))}
        a = rows[("claude-code", "a")]
        self.assertEqual((a["sessions"], a["effort_known"], a["effort_unknown"], a["missing_files"]),
                         (3, 0, 5, 1))
        self.assertEqual((a["unowned_responses"], a["unowned_calls"], a["unowned_skill_calls"]),
                         (1, 1, 0))
        self.assertEqual(rows[("codex", "b")]["sessions"], 1)

    def test_owned_plus_unowned_reconcile_with_the_unique_views(self):
        def window_count(view):
            return self.conn.execute(f"SELECT COUNT(*) FROM {view} u, dash_params p "
                                     "WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms").fetchone()[0]
        coverage = dicts(snapshot.coverage(self.conn))
        pairs = (("usage", "turns", "unowned_responses", "turns_unique"),
                 ("tools", "calls", "unowned_calls", "tool_calls_unique"),
                 ("skills", "calls", "unowned_skill_calls", "skill_calls_unique"))
        for table, column, unowned, view in pairs:
            owned = sum(r[column] for r in dicts(snapshot.facts(self.conn, table, declarations=DECLARATIONS)))
            self.assertEqual(owned + sum(r[unowned] for r in coverage), window_count(view), table)
