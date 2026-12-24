from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path

from obs.views import calendar, holders
from obs.dashboard import snapshot
from obs.reports import runner
from support.dashboard_fixtures import (NOW, TZ, add_call, add_file, add_session, mixed, ms,
                                        open_fixture)


def dicts(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


class Facts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = c = open_fixture(Path(tmp.name) / "obs"); self.addCleanup(c.close)
        mixed(c)
        calendar.register_day(c, TZ)
        holders.prepare(c, calendar.window(NOW, 30, TZ))

    def window_count(self, view):
        return self.conn.execute(f"SELECT COUNT(*) FROM {view} u, dash_params p "
                                 "WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms").fetchone()[0]

    def test_usage_places_in_window_turns_on_their_local_day_and_model(self):
        usage = [r for r in dicts(snapshot.facts(self.conn, "usage", declarations=DECLARATIONS)) if r["session"] == "claude-code:s1"]
        self.assertEqual({(r["day"], r["model"]): r["turns"] for r in usage},
                         {("2026-09-20", "m1"): 1, ("2026-09-20", "m2"): 1, ("2026-09-21", "m2"): 1})
        self.assertEqual({r["project"] for r in usage}, {"a"})

    def test_subagents_are_sessions_of_their_own(self):
        sessions = {r["session"] for r in dicts(snapshot.facts(self.conn, "usage", declarations=DECLARATIONS))}
        self.assertEqual(sessions, {"claude-code:s1", "claude-code:s2", "claude-code:s3", "codex:x1"})

    def test_owned_rows_plus_the_copy_only_items_are_every_unique_item(self):
        usage = dicts(snapshot.facts(self.conn, "usage", declarations=DECLARATIONS))
        tools = dicts(snapshot.facts(self.conn, "tools", declarations=DECLARATIONS))
        self.assertEqual(sum(r["turns"] for r in usage) + 1, self.window_count("turns_unique"))
        self.assertEqual(sum(r["calls"] for r in tools) + 1, self.window_count("tool_calls_unique"))

    def test_codex_errors_are_counted(self):
        tools = dicts(snapshot.facts(self.conn, "tools", declarations=DECLARATIONS))
        self.assertEqual(sum(r["errors"] for r in tools if r["harness"] == "codex"), 1)
        self.assertEqual(sum(r["errors"] for r in tools if r["harness"] == "claude-code"), 1)
        self.assertNotIn("interrupted", snapshot.facts(self.conn, "tools", declarations=DECLARATIONS)["columns"])

    def test_cut_outputs_count_only_calls_with_a_reading(self):
        tools = {(r["session"], r["tool"]): r for r in dicts(snapshot.facts(self.conn, "tools", declarations=DECLARATIONS))}
        self.assertEqual({key: (r["cut"], r["cut_known"]) for key, r in tools.items()}, {
            ("claude-code:s1", "Bash"): (0, 1), ("claude-code:s1", "Read"): (0, 0),
            ("claude-code:s2", "Bash"): (1, 1), ("codex:x1", "exec"): (1, 1)})

    def test_failed_call_takes_the_model_of_its_response(self):
        failed = dicts(snapshot.failed_calls(self.conn, declarations=DECLARATIONS))
        self.assertEqual([(r["session"], r["response_id"], r["model"], r["day"], r["tool"])
                          for r in failed],
                         [("claude-code:s1", "r2", "m2", "2026-09-20", "Read"),
                          ("codex:x1", "x-r1", "gpt", "2026-09-21", "exec")])
        self.assertEqual((failed[0]["mode"], failed[0]["kind"]), (None, None))

    def test_failed_calls_carry_their_stored_labels(self):
        self.conn.execute("UPDATE tool_calls SET failure_mode = 'search_no_match', failure_kind = 'expected' "
                          "WHERE harness = 'codex' AND is_error = 1")
        failed = dicts(snapshot.failed_calls(self.conn, declarations=DECLARATIONS))
        self.assertEqual([(r["harness"], r["mode"], r["kind"]) for r in failed],
                         [("claude-code", None, None), ("codex", "search_no_match", "expected")])

    def test_failure_labels_are_available_where_a_harness_text_is_decoded(self):
        by_key = {(m["harness"], m["measure"]): m for m in snapshot.measures(DECLARATIONS)}
        found = {h: by_key[h, "failure_labels"] for h in snapshot.HARNESSES}
        self.assertEqual({h: (m["available"], m["reason"]) for h, m in found.items()},
                         {"claude-code": (True, None), "codex": (True, None),
                          "agy": (False, "Antigravity failure modes are not classified"),
                          "pi": (False, "Pi tool calls are not decoded")})

    def test_skill_rows_keep_their_kind(self):
        skills = dicts(snapshot.facts(self.conn, "skills", declarations=DECLARATIONS))
        self.assertEqual([(r["session"], r["skill"], r["kind"], r["calls"]) for r in skills],
                         [("claude-code:s2", "tasks", "native", 1)])

    def test_every_page_measure_has_an_entry_per_harness(self):
        names = {m for columns in snapshot.NULLABLE.values() for m in columns.values()}
        names |= {"failed_calls", "failure_labels", "loops", "tests", "ci"}
        by_key = {(m["harness"], m["measure"]): m for m in snapshot.measures(DECLARATIONS)}
        for harness in snapshot.HARNESSES:
            for name in names:
                self.assertIn(by_key[harness, name]["available"], (True, False))
        self.assertNotIn(("opencode", "turns"), by_key)


class CutCopies(unittest.TestCase):
    """A call held by two live files counts its cut as the outputs view does: of its
    copies, one with a truncation reading (obs-964ed1)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = c = open_fixture(Path(tmp.name) / "obs"); self.addCleanup(c.close)
        add_file(c, 1, "claude-code"); add_file(c, 2, "claude-code")
        add_session(c, 1, "claude-code", "s1", "a", ms(2026, 9, 20, 9), ms(2026, 9, 20, 11))
        add_session(c, 2, "claude-code", "twin", "a", ms(2026, 9, 20, 10), ms(2026, 9, 20, 11))
        # The first copy saw no output; the second saw it persisted.
        add_call(c, 1, "claude-code", "s1", None, "cc", ms(2026, 9, 20, 10), "Read",
                 truncation=None)
        add_call(c, 2, "claude-code", "twin", None, "cc", ms(2026, 9, 20, 10), "Read",
                 truncation="persisted")
        add_call(c, 1, "claude-code", "s1", None, "k1", ms(2026, 9, 20, 10), "Read")
        calendar.register_day(c, TZ)
        holders.prepare(c, calendar.window(NOW, 30, TZ))

    def test_the_dashboard_and_the_outputs_view_count_the_same_cuts(self):
        tools = [r for r in dicts(snapshot.facts(self.conn, "tools", declarations=DECLARATIONS)) if r["tool"] == "Read"]
        dashboard = (sum(r["calls"] for r in tools), sum(r["cut"] for r in tools),
                     sum(r["cut_known"] for r in tools))
        view = next(r for r in runner.run_view(self.conn, "outputs") if r["tool"] == "Read")
        self.assertEqual(dashboard, (view["calls"], view["dropped"] + view["persisted"],
                                     view["calls"] - view["unknown"]))
        self.assertEqual(dashboard, (2, 1, 2))
