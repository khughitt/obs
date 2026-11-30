from support.harness_metadata import DECLARATIONS
import datetime
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from support.index_samples import index_sample, index_harness
from obs.harness import stores
from obs.index import db
from obs.collect import pipeline
from support.tasks_stubs import tasks_stub


class SchemaFiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "obs"
        self.state.mkdir(mode=0o700)

    def test_tasks_stub_clears_host_tt_overrides(self):
        with patch.dict(os.environ, {'TT_LOG': '/host/log.jsonl', 'XDG_DATA_HOME': '/host/data'}):
            env = tasks_stub(self.root)
        self.assertFalse('TT_LOG' in env)
        self.assertFalse('XDG_DATA_HOME' in env)
        self.assertEqual(env['HOME'], str(self.root))

    def test_fresh_index_has_the_new_tables_and_column(self):
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"record_counts", "field_presence", "index_runs"} <= tables)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        self.assertIn("harness_version", columns)

    def test_schema_four_index_migrates_in_place(self):
        conn = db.open_index(self.state)
        conn.execute("DROP TABLE record_counts")
        conn.execute("DROP TABLE field_presence")
        conn.execute("DROP TABLE index_runs")
        conn.execute("PRAGMA user_version = 4")
        conn.close()
        # a schema-4 sessions table has no harness_version: rebuild it without the column
        raw = sqlite3.connect(self.state / "index.sqlite")
        columns = [row[1] for row in raw.execute("PRAGMA table_info(sessions)")
                   if row[1] != "harness_version"]
        raw.executescript(f"""
            DROP VIEW live_sessions;
            CREATE TABLE sessions_old AS SELECT {', '.join(columns)} FROM sessions;
            DROP TABLE sessions;
            ALTER TABLE sessions_old RENAME TO sessions;""")
        raw.close()
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertIn("harness_version",
                      {row[1] for row in conn.execute("PRAGMA table_info(sessions)")})
        conn.execute("SELECT harness_version FROM live_sessions").fetchall()

    def test_latest_eligible_day_needs_a_complete_run_a_day_later(self):
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        self.assertIsNone(db.latest_eligible_day(conn))
        start = int(datetime.datetime(2026, 9, 10, 0, 30, tzinfo=datetime.timezone.utc)
                    .timestamp() * 1000)
        db.begin_run(conn, start)
        self.assertIsNone(db.latest_eligible_day(conn))
        db.finish_run(conn, start, start + 1000, True)
        self.assertEqual(db.latest_eligible_day(conn), datetime.date(2026, 9, 8))
        later = start + 86_400_000
        db.begin_run(conn, later)
        db.finish_run(conn, later, later + 1000, False)
        self.assertEqual(db.latest_eligible_day(conn), datetime.date(2026, 9, 8))

    def test_readonly_open_refuses_old_schema_and_writes(self):
        with self.assertRaisesRegex(ValueError, "obs index"):
            db.open_index_readonly(self.state)
        conn = db.open_index(self.state)
        conn.execute("PRAGMA user_version = 4")
        conn.close()
        with self.assertRaisesRegex(ValueError, "obs index"):
            db.open_index_readonly(self.state)
        conn = db.open_index(self.state)
        conn.close()
        reader = db.open_index_readonly(self.state)
        self.addCleanup(reader.close)
        with self.assertRaises(sqlite3.OperationalError):
            reader.execute("INSERT INTO index_runs VALUES (1, 1, 1)")
        reader.execute("CREATE TEMP TABLE scratch (x)")

    def test_only_a_full_run_is_complete(self):
        env = tasks_stub(self.root)
        pipeline.run(self.state, env, list(stores.INDEX_HARNESSES), None, False, 1000,
                     clock=lambda: 2000, declarations=DECLARATIONS)
        pipeline.run(self.state, env, ["codex"], None, False, 3000, clock=lambda: 4000, declarations=DECLARATIONS)
        pipeline.run(self.state, env, list(stores.HARNESSES), "obs", False, 5000, clock=lambda: 6000, declarations=DECLARATIONS)
        pipeline.run(self.state, env, list(stores.HARNESSES), None, False, 7000,
                     clock=lambda: 8000, declarations=DECLARATIONS)
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute(
            "SELECT started_ms, finished_ms, complete FROM index_runs ORDER BY 1").fetchall(),
            [(1000, 2000, 1), (3000, 4000, 0), (5000, 6000, 0), (7000, 8000, 0)])

    def test_adapters_keep_the_harness_version(self):
        meta = json.dumps({"timestamp": "2026-09-04T09:38:28.000Z", "type": "session_meta",
                           "payload": {"id": "c1", "cwd": "/x", "originator": "codex-tui",
                                       "cli_version": "0.153.4"}}) + "\n"
        user = json.dumps({"timestamp": "2026-09-04T09:38:28.000Z", "type": "user",
                           "sessionId": "s1", "version": "2.1.281", "cwd": "/x",
                           "message": {"content": "hello"}}) + "\n"
        path = self.root / 'version.jsonl'
        path.write_text(user)
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        codex_path = self.root / 'codex-version.jsonl'
        codex_path.write_text(meta)
        index_harness(conn, 'codex', codex_path, 1)
        self.assertEqual(conn.execute("SELECT harness_version FROM sessions WHERE harness='codex'").fetchone()[0],
                         "0.153.4")
        index_sample(conn, path, 1)
        self.assertEqual(conn.execute('SELECT harness_version FROM sessions WHERE harness="claude-code"').fetchone()[0], "2.1.281")
