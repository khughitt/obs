"""Schema preservation and per-file metadata invalidation."""
from support.harness_metadata import DECLARATIONS
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from obs.harness.index import IndexAdapter
from obs.index import db
from index.test_db import Stub, line
from support import schema9_main
from support.index_facts import frames, wire_client


class SideInputsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_migration_preserves_rows_and_allows_unknown_role(self):
        state = self.root / 'old'
        conn = schema9_main.create(state)
        conn.execute("INSERT INTO files(harness,path,inode,size,mtime_ms,indexed_at_ms) VALUES ('claude-code','/source',1,10,1,1)")
        db._insert_sessions(conn, 1, 'claude-code', Stub.session_rows({'sessions': {'root': {'at': 1}}}))
        before = conn.execute('SELECT * FROM sessions').fetchall()
        conn.close()
        conn = db.open_index(state)
        self.addCleanup(conn.close)
        # The migration appends the session labels unfilled, after every older column.
        self.assertEqual(conn.execute('SELECT * FROM sessions').fetchall(),
                         [row + (None, None) for row in before])
        conn.execute('UPDATE sessions SET subagent=NULL,interactive=NULL')
        self.assertEqual(conn.execute('SELECT subagent,interactive FROM sessions').fetchall(), [(None, None)])
        self.assertEqual(conn.execute('SELECT * FROM live_sessions').fetchall(), [])
        self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_side_input_change_redecodes_unchanged_file_without_checkpoint(self):
        conn = db.open_index(self.root / 'state')
        self.addCleanup(conn.close)
        path = self.root / 'source'
        path.write_text('opaque\n' * 10000)
        def response(fingerprint):
            result = frames()
            result[0]['side_inputs'] = {'summary': fingerprint * 64}
            return result
        value = wire_client([response('a'), response('b')])
        value.capabilities = {'claude-code': {'side_inputs': {'summary': {}}}}
        def factory(span):
            return IndexAdapter(value, span, declaration=DECLARATIONS['claude-code'])
        first = db.index_file(conn, 'claude-code', path, None, 1, adapter_factory=factory,
                              side_inputs={'summary': 'a' * 64})
        self.assertFalse(first['unchanged'])
        equal = db.index_file(conn, 'claude-code', path, None, 2, adapter_factory=factory,
                              side_inputs={'summary': 'a' * 64})
        self.assertTrue(equal['unchanged'])
        changed = db.index_file(conn, 'claude-code', path, None, 3, adapter_factory=factory,
                                side_inputs={'summary': 'b' * 64})
        self.assertFalse(changed['unchanged'])
        self.assertNotIn('state', value.requests[-1]['files'][0])
        self.assertEqual(len(value.requests), 2)
        stored = json.loads(conn.execute('SELECT side_inputs FROM files').fetchone()[0])
        self.assertEqual(stored, {'summary': 'b' * 64})
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM turns').fetchone()[0], 1)

    def test_schema_twenty_index_migrates_to_current_without_rereading_files(self):
        state = self.root / 'schema20'
        source = self.root / 's.jsonl'
        source.write_text(line('r1'))
        conn = db.open_index(state)
        try:
            db.index_file(conn, 'claude-code', source, Stub, 1)
            # Reconstruct main's schema-20 shape: NOT NULL role columns, file stamped 20, user_version 20.
            conn.execute('DROP VIEW live_sessions')
            statement = db.SCHEMA[db.SCHEMA.index('CREATE TABLE IF NOT EXISTS sessions ('):]
            statement = statement[:statement.index(';') + 1]
            not_null = (statement.replace('sessions (', 'sessions_v20 (', 1)
                        .replace('subagent INTEGER,', 'subagent INTEGER NOT NULL,')
                        .replace('interactive INTEGER,', 'interactive INTEGER NOT NULL,'))
            conn.execute(not_null)
            columns = ', '.join(row[1] for row in conn.execute('PRAGMA table_info(sessions)'))
            conn.execute(f'INSERT INTO sessions_v20 ({columns}) SELECT {columns} FROM sessions')
            conn.execute('DROP TABLE sessions')
            conn.execute('ALTER TABLE sessions_v20 RENAME TO sessions')
            conn.execute('CREATE VIEW live_sessions AS SELECT * FROM sessions '
                         'WHERE superseded_by IS NULL AND subagent = 0')
            conn.execute('UPDATE files SET indexed_schema = 20')
            conn.execute('PRAGMA user_version = 20')
            before_sessions = conn.execute('SELECT * FROM sessions').fetchall()
            notnull_before = {r[1]: r[3] for r in conn.execute('PRAGMA table_info(sessions)')
                              if r[1] in ('subagent', 'interactive')}
            self.assertEqual(notnull_before, {'subagent': 1, 'interactive': 1})
        finally:
            conn.close()

        migrated = db.open_index(state)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.execute('PRAGMA user_version').fetchone()[0], 22)
        self.assertEqual(migrated.execute('SELECT * FROM sessions').fetchall(), before_sessions)
        notnull_after = {r[1]: r[3] for r in migrated.execute('PRAGMA table_info(sessions)')
                         if r[1] in ('subagent', 'interactive')}
        self.assertEqual(notnull_after, {'subagent': 0, 'interactive': 0})
        self.assertEqual(migrated.execute('SELECT indexed_schema FROM files').fetchone()[0], 20)
        with patch.object(Stub, 'parse', side_effect=AssertionError('re-read')):
            stats = db.index_file(migrated, 'claude-code', source, Stub, 2)
        self.assertTrue(stats['unchanged'])
        self.assertEqual(stats['bytes'], 0)
        self.assertEqual(migrated.execute('SELECT indexed_schema FROM files').fetchone()[0], 20)
        with patch.object(db, 'CURRENT_SCHEMA', 20), self.assertRaises(ValueError):
            db.open_index_readonly(state)
