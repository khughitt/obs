import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from obs.views import calendar, holders
from obs.dashboard import snapshot
from support.dashboard_fixtures import (NOW, TZ, add_call, add_file, add_session, add_skill,
                                add_turn, ms, open_fixture)


class ZoneAndWindow(unittest.TestCase):
    def test_zone_prefers_ops_config_then_tz(self):
        with tempfile.TemporaryDirectory() as config:
            (Path(config) / "ops").mkdir()
            (Path(config) / "ops" / "obs.toml").write_text('tz = "Europe/Berlin"\n')
            self.assertEqual(str(calendar.zone({"XDG_CONFIG_HOME": config, "TZ": "Asia/Tokyo"})),
                             "Europe/Berlin")
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(str(calendar.zone({"XDG_CONFIG_HOME": empty, "TZ": ":Asia/Tokyo"})),
                             "Asia/Tokyo")

    def test_window_counts_today_among_its_days(self):
        win = calendar.window(NOW, 30, TZ)
        self.assertEqual((win["first_day"], win["today"]), ("2026-08-28", "2026-09-26"))
        self.assertEqual(win["start_ms"], ms(2026, 8, 28, 0))
        self.assertEqual(win["end_ms"], NOW)

    def test_window_start_is_local_midnight_across_dst(self):
        # 2026-11-01 is the fall-back day in America/New_York.
        win = calendar.window(ms(2026, 11, 2, 12), 2, TZ)
        self.assertEqual(win["start_ms"], ms(2026, 11, 1, 0))

    def test_day_uses_the_zone_not_utc(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = open_fixture(Path(tmp) / "obs")
            calendar.register_day(conn, TZ)
            late = ms(2026, 9, 20, 23, 30)  # 03:30 UTC on the 21st
            self.assertEqual(conn.execute("SELECT obs_day(?)", (late,)).fetchone()[0], "2026-09-20")
            self.assertIsNone(conn.execute("SELECT obs_day(NULL)").fetchone()[0])
            conn.close()


class Ownership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = open_fixture(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)
        c = self.conn
        # The fork was indexed first (lower file id), so turns_unique picks its copy;
        # the parent started earlier and must own the shared responses anyway.
        add_file(c, 1, "codex"); add_file(c, 2, "codex"); add_file(c, 3, "codex")
        add_session(c, 2, "codex", "parent", "a", ms(2026, 9, 20, 9), ms(2026, 9, 20, 11))
        add_session(c, 1, "codex", "fork", "b", ms(2026, 9, 20, 10), ms(2026, 9, 20, 12))
        add_session(c, 3, "codex", "copy", "a", ms(2026, 9, 20, 8), ms(2026, 9, 20, 9),
                    superseded_by="parent")
        for file_id, sid in ((2, "parent"), (1, "fork"), (3, "copy")):
            add_turn(c, file_id, "codex", sid, "r1", 1, ms(2026, 9, 20, 9, 5))
            add_turn(c, file_id, "codex", sid, "r2", 2, ms(2026, 9, 20, 9, 10))
            add_call(c, file_id, "codex", sid, "r2", "c2", ms(2026, 9, 20, 9, 10))
            add_skill(c, file_id, "codex", sid, "r2", "c2", ms(2026, 9, 20, 9, 10), "tasks", "inferred")
            add_call(c, file_id, "codex", sid, None, "c-orphan", ms(2026, 9, 20, 9, 11))
        add_turn(c, 1, "codex", "fork", "r3", 3, ms(2026, 9, 20, 10, 5))
        # A response just before a 7-day window's start, whose call falls inside it; only
        # the fork's copy recorded the call.
        for file_id, sid in ((2, "parent"), (1, "fork")):
            add_turn(c, file_id, "codex", sid, "r-edge", 4, ms(2026, 9, 19, 23, 55))
        add_call(c, 1, "codex", "fork", "r-edge", "c-edge", ms(2026, 9, 20, 0, 5))
        add_turn(c, 3, "codex", "copy", "r-only-copy", 3, ms(2026, 9, 20, 8, 30))
        add_turn(c, 2, "codex", "parent", "r-old", 3, ms(2026, 7, 1))  # before the window
        calendar.register_day(c, TZ)
        holders.prepare(c, calendar.window(NOW, 30, TZ))

    def owners(self, table, key):
        return dict(self.conn.execute(f"SELECT {key}, session_id FROM {table}"))

    def test_shared_responses_belong_to_the_earliest_live_holder(self):
        self.assertEqual(self.owners("response_owner", "response_id"),
                         {"r1": "parent", "r2": "parent", "r3": "fork", "r-edge": "parent"})

    def test_calls_follow_their_response_or_the_same_rule_without_one(self):
        self.assertEqual(self.owners("call_owner", "call_id"),
                         {"c2": "parent", "c-orphan": "parent", "c-edge": "parent"})
        self.assertEqual(self.owners("skill_owner", "call_id"), {"c2": "parent"})

    def test_call_ownership_does_not_depend_on_the_window(self):
        # 7 days start on 2026-09-20, after r-edge; 8 days start on the 19th, before it.
        for days, inside in ((7, 0), (8, 1)):
            holders.prepare(self.conn, calendar.window(NOW, days, TZ))
            self.assertEqual(self.owners("call_owner", "call_id")["c-edge"], "parent", days)
            flags = dict(self.conn.execute("SELECT response_id, in_window FROM response_owner"))
            self.assertEqual(flags["r-edge"], inside, days)

    def test_superseded_copies_never_own_and_old_turns_are_outside(self):
        owned = self.owners("response_owner", "response_id")
        self.assertNotIn("r-only-copy", owned)
        self.assertNotIn("r-old", owned)

    TABLES = ("dash_params", "response_owner", "call_owner", "skill_owner")

    def prepared(self, win, **options):
        """The window's tables, rows in stored order, with the indexes they carry."""
        holders.prepare(self.conn, win, **options)
        indexes = sorted(self.conn.execute(
            "SELECT name, tbl_name FROM sqlite_temp_master WHERE type = 'index' AND tbl_name IN (?, ?, ?)",
            self.TABLES[1:]))
        return {name: self.conn.execute(f"SELECT * FROM {name}").fetchall() for name in self.TABLES}, indexes

    def test_a_window_read_from_a_wider_resolution_equals_its_own_preparation(self):
        # 120 days reach r-old; 7 and 8 days put r-edge's turn outside and inside the window,
        # its call staying inside; 1 day holds nothing. A second, earlier call names r-edge
        # from outside the 7 days: the latest naming decides, not the first.
        add_call(self.conn, 1, "codex", "fork", "r-edge", "c-edge-early", ms(2026, 9, 19, 23, 56))
        # A window starts with its first millisecond: a turn, a call and a skill call exactly
        # there, the call naming a response whose turn came a minute before.
        start = calendar.window(NOW, 7, TZ)["start_ms"]
        add_turn(self.conn, 2, "codex", "parent", "r-start", 5, start)
        add_turn(self.conn, 2, "codex", "parent", "r-prior", 4, start - 60_000)
        add_call(self.conn, 2, "codex", "parent", "r-prior", "c-start", start)
        # A response only a skill call names from inside the window, its turn before it.
        add_turn(self.conn, 2, "codex", "parent", "r-skilled", 3, start - 120_000)
        add_skill(self.conn, 2, "codex", "parent", "r-skilled", "c-skilled", start + 60_000, "flow")
        add_skill(self.conn, 2, "codex", "parent", None, "c-start", start, "tasks", "inferred")
        own = {days: self.prepared(calendar.window(NOW, days, TZ)) for days in (1, 6, 7, 8, 30, 120)}
        week = own[7][0]
        self.assertEqual({row[1]: row[4] for row in week["response_owner"]},
                         {"r1": 1, "r2": 1, "r3": 1, "r-start": 1, "r-prior": 0, "r-skilled": 0,
                          "r-edge": 0})
        self.assertEqual({row[1] for row in week["call_owner"]}, {"c2", "c-orphan", "c-edge", "c-start"})
        self.assertEqual({row[1] for row in week["skill_owner"]}, {"c2", "c-start", "c-skilled"})
        self.assertEqual({row[1]: row[4] for row in own[8][0]["response_owner"]}["r-edge"], 1)
        self.assertEqual(own[1][0], {"dash_params": own[1][0]["dash_params"], "response_owner": [],
                                     "call_owner": [], "skill_owner": []})
        self.assertEqual(len(own[30][1]), 3)
        self.assertNotEqual(own[7], own[8])
        self.assertNotEqual(own[30][0], own[120][0])
        holders.resolve(self.conn, calendar.window(NOW, 120, TZ))
        for days, expected in own.items():
            self.conn.execute("DELETE FROM sessions")   # a shared read resolves nothing again
            self.assertEqual(self.prepared(calendar.window(NOW, days, TZ), shared=True), expected, days)

    def test_a_window_the_resolution_does_not_cover_is_resolved_again(self):
        wide, narrow = calendar.window(NOW, 120, TZ), calendar.window(NOW, 7, TZ)
        own = self.prepared(wide)
        holders.resolve(self.conn, narrow)
        self.assertEqual(self.prepared(wide, shared=True), own)
        # The same start with another end is another window: the resolution has no rows past its end.
        earlier = {**wide, "end_ms": ms(2026, 9, 20, 9, 7)}
        own = self.prepared(earlier)
        self.assertNotEqual(own[0]["response_owner"], self.prepared(wide)[0]["response_owner"])
        holders.resolve(self.conn, wide)
        self.assertEqual(self.prepared(earlier, shared=True), own)

    def test_a_resolution_that_failed_is_not_shared(self):
        narrow, wide = calendar.window(NOW, 30, TZ), calendar.window(NOW, 120, TZ)
        own = self.prepared(wide)
        holders.resolve(self.conn, narrow)
        with mock.patch.object(holders, "_run", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                holders.resolve(self.conn, wide)
        # The 30-day rows are still there; nothing may read them as the 120 days'.
        self.assertEqual(self.prepared(wide, shared=True), own)
        self.assertIn("r-old", self.owners("response_owner", "response_id"))

    def test_a_resolution_that_failed_before_naming_its_span_is_not_shared(self):
        class FailsToNameTheSpan:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *parameters):
                if sql.startswith("INSERT INTO holder_span"):
                    raise sqlite3.OperationalError("disk I/O error")
                return self.conn.execute(sql, *parameters)

        narrow, wide = calendar.window(NOW, 30, TZ), calendar.window(NOW, 120, TZ)
        own = self.prepared(wide)
        holders.resolve(self.conn, narrow)
        with self.assertRaises(sqlite3.OperationalError):
            holders.resolve(FailsToNameTheSpan(self.conn), wide)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE name = 'holder_span'").fetchone()[0], 0)
        self.assertEqual(self.prepared(wide, shared=True), own)

    def test_without_sharing_every_preparation_resolves_again(self):
        win = calendar.window(NOW, 30, TZ)
        holders.resolve(self.conn, win)
        self.conn.execute("DELETE FROM turns WHERE response_id = 'r3'")
        holders.prepare(self.conn, win, shared=True)
        self.assertIn("r3", self.owners("response_owner", "response_id"))
        holders.prepare(self.conn, win)
        self.assertNotIn("r3", self.owners("response_owner", "response_id"))
