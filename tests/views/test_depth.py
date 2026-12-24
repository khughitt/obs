"""SQLite's nesting limit over the view stack.

SQLite copies a view's or CTE's whole subtree for every reference to it, so a statement's
cursor count grows with the number of reference paths, MATERIALIZED or not. SQLite 3.54
refuses to expand a CTE once a statement holds SQLITE_LIMIT_EXPR_DEPTH cursors ('VIEWs
and/or subqueries nested too deep'). These tests fail loudly when a view stops compiling or
grows past the limit, before a later SQLite turns that growth into a broken report.

The limit is SQLite's default SQLITE_MAX_EXPR_DEPTH unless this build's is lower: some
distributions raise it (Arch builds 10000), and a view that only fits under a raised limit
breaks on every other host."""

from support.harness_metadata import DECLARATIONS
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from obs.views import calendar, holders
from obs.dashboard import snapshot
from obs.index import db
from obs.reports import runner
from obs.views import apply
from support.dashboard_fixtures import NOW, TZ
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from snapshot_bench import CURSOR_CEILING, DEFAULT_LIMIT, HEADROOM, explain_cursors  # noqa: E402


def cursors(conn, sql, parameters=()):
    """The cursors one compiled statement allocates: an Open opcode's P1 is its cursor."""
    return explain_cursors(conn.execute("EXPLAIN " + sql, parameters))


class ViewDepth(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        apply.apply_views(self.conn, declarations=DECLARATIONS)
        # Lowered to the default where a build raised it, so the guard itself runs here too
        self.conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, DEFAULT_LIMIT)
        self.limit = self.conn.getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH)

    def views(self):
        return [name for (name,) in self.conn.execute(
            "SELECT name FROM temp.sqlite_master WHERE type = 'view' "
            "UNION SELECT name FROM main.sqlite_master WHERE type = 'view' ORDER BY 1")]

    def test_each_owner_stage_stays_well_under_the_limit(self):
        apply.freeze_turn_owners(self.conn, declarations=DECLARATIONS)
        apply.thaw_turn_owners(self.conn)
        statements, tables = apply.owner_stages()
        self.addCleanup(lambda: [self.conn.execute(f"DROP TABLE IF EXISTS temp.{t}") for t in tables])
        counts = {}
        for statement, table in zip(statements, tables):
            counts[table] = cursors(self.conn, statement)
            self.conn.execute(statement)
        self.assertEqual({t: n for t, n in counts.items() if n > self.limit // 2}, {},
                         f"a stage of the ownership resolution nears the limit of {self.limit}; "
                         f"split it into another stage table: {counts}")

    def statements(self):
        """Every view, cost diagnostic and dashboard query, by label, with turn_owners frozen
        and the dashboard's window prepared."""
        found = {f"view {name}": f'SELECT * FROM "{name}"' for name in self.views()}
        found.update({f"diagnostic {name}": query for name, query in runner.COST_DIAGNOSTICS.items()})
        found["diagnostic unattributed_turns for a task"] = runner.TASK_UNATTRIBUTED_TURNS
        found["sessions of a task"] = apply.TASK_SESSIONS
        found.update({f"dashboard {path.stem}": path.read_text()
                      for path in sorted(snapshot.SQL.glob("*.sql")) if path.stem != "owners"})
        report_sql = Path(__file__).resolve().parents[2] / 'src/obs/reports/sql'
        found.update({f'report {path.stem}':path.read_text() for path in report_sql.glob('*.sql')})
        return found

    def measured(self):
        calendar.register_day(self.conn, TZ)
        win = calendar.window(NOW, 30, TZ)
        holders.prepare(self.conn, win)
        parameters = {
            "diagnostic unattributed_turns for a task": ("[]",),
            "sessions of a task": ("demo-000001",),
            "dashboard health_daily": (win["first_day"],),
            "dashboard health_hooks": (win["start_ms"], win["end_ms"]),
            "dashboard health_sessions": (db.COMPACTION_SCHEMA,),
            "report usage_calibration": (win["start_ms"],win["end_ms"]),
        }
        # dashboard.tasks fills this before tasks.sql runs
        self.conn.execute("CREATE TEMP TABLE dash_tasks(task_id TEXT PRIMARY KEY)")
        counts, failed = {}, {}
        with apply.frozen_turn_owners(self.conn, declarations=DECLARATIONS):
            for label, sql in self.statements().items():
                try:
                    counts[label] = cursors(self.conn, sql, parameters.get(label, ()))
                except sqlite3.OperationalError as error:
                    failed[label] = str(error)
        return counts, failed

    def test_every_statement_compiles_with_turn_owners_frozen(self):
        counts, failed = self.measured()
        self.assertEqual(failed, {}, f"SQLite {sqlite3.sqlite_version}")
        self.assertIn("view context", counts)
        self.assertIn("report usage_cohort", counts)
        self.assertIn("dashboard task_usage", counts)
        self.assertIn("dashboard health_daily", counts)
        self.assertIn("dashboard health_hooks", counts)

    def test_every_statement_keeps_headroom_under_the_limit(self):
        counts, _ = self.measured()
        ceiling = min(CURSOR_CEILING, int(self.limit * HEADROOM))
        self.assertEqual({label: n for label, n in counts.items() if n > ceiling}, {},
                         f"over {ceiling} cursors ({HEADROOM:.0%} of {self.limit}); read each CTE "
                         f"once, or stage the statement as views/staged/turn_owners.sql does")

    def test_turn_owners_has_no_unfrozen_form(self):
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: turn_owners"):
            self.conn.execute("SELECT * FROM task_turns")
