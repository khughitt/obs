import tempfile
import unittest
from pathlib import Path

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
