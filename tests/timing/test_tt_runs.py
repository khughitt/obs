from support.harness_metadata import DECLARATIONS
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs.collect import pipeline
from obs.timing import tt_runs
from support.dashboard_fixtures import add_file, add_session
from support.tasks_stubs import tasks_stub


def wrapper(**changes):
    return {'at': '2026-10-06T12:00:00Z', 'project': 'demo', 'target': 'test-fast',
            'command': 'private-command-canary', 'seconds': 2.0, 'exit': 0,
            'tests': None, 'rev': 'abc123', 'dirty': False, 'by': 'private-owner-canary',
            'agent': 'claude', 'session': 'controller', 'source': 'wrapper', **changes}


def skipped(**changes):
    return wrapper(**dict(dict(execution='skipped', execution_reason='policy-disabled',
                               seconds=0.01, exit=None, tests=None, selection=None, slowest=None), **changes))


class IngestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'runs.jsonl'
        self.env = {'HOME': str(self.root), 'TT_LOG': str(self.log)}
        self.conn = db.open_index(self.root / 'state')
        self.addCleanup(self.conn.close)

    def write(self, *records):
        self.log.write_text(''.join(json.dumps(row) + '\n' for row in records))

    def ingest(self, now=1, **flags):
        return tt_runs.ingest(self.conn, self.env, now, **flags)

    def test_execution_outcomes_preserve_skips_without_private_text(self):
        self.write(wrapper(seconds=10), wrapper(seconds=20, exit=1, execution='ran', execution_reason='forced'), skipped())
        self.assertEqual(self.ingest()['rows'], 3)
        rows = tt_runs.runs(self.conn)
        self.assertEqual([(r['execution'], r['execution_reason'], r['exit_code']) for r in rows],
                         [('ran', 'default', 0), ('ran', 'forced', 1), ('skipped', 'policy-disabled', None)])
        self.assertEqual(self.ingest(2)['rows'], 0)
        dump = '\n'.join(self.conn.iterdump())
        self.assertNotIn('private-command-canary', dump)
        self.assertNotIn('private-owner-canary', dump)

    def test_execution_pair_and_contradictions_are_malformed(self):
        bad = [wrapper(execution='ran'), wrapper(execution_reason='default'),
               wrapper(execution='unknown', execution_reason='default'),
               wrapper(execution='ran', execution_reason='policy-disabled')]
        bad += [skipped(**{key: value}) for key, value in (
            ('exit', 0), ('tests', 0), ('selection', 'affected'), ('slowest', []),
            ('execution_reason', 'forced'), ('seconds', float('nan')))]
        self.write(*bad)
        self.assertEqual(self.ingest()['source']['counts']['malformed'], len(bad))
        self.assertEqual(tt_runs.runs(self.conn), [])

    def test_schema16_migration_preserves_rows_offsets_indexes_and_missing_source(self):
        # Build the actual old table, including NOT NULL exit, in a populated index.
        self.conn.execute('DROP TABLE tt_runs')
        self.conn.executescript('''
            CREATE TABLE tt_runs (
              source_id INTEGER NOT NULL REFERENCES tt_source(source_id),
              record_offset INTEGER NOT NULL, at_ms INTEGER NOT NULL,
              project TEXT, target TEXT NOT NULL, seconds REAL NOT NULL,
              exit_code INTEGER NOT NULL, tests INTEGER, rev TEXT, dirty INTEGER,
              agent TEXT, session TEXT, selection TEXT, harness TEXT, session_key TEXT,
              PRIMARY KEY (source_id, record_offset));
            CREATE INDEX tt_runs_by_session ON tt_runs(harness, session_key, at_ms);
            CREATE INDEX tt_runs_by_project ON tt_runs(project, at_ms);
            PRAGMA user_version = 16;
        ''')
        self.conn.execute('INSERT INTO tt_source (source_id,path,byte_offset,parser_version,indexed_at_ms) VALUES (1,?,123,1,1)',
                          (str(self.log),))
        self.conn.execute("INSERT INTO tt_runs VALUES (1,17,1000,'demo','test',10,0,5,'abc',0,'claude','root',NULL,'claude-code','claude-code:root')")
        add_file(self.conn, 1, 'claude-code')
        self.conn.execute('UPDATE files SET byte_offset=456,indexed_schema=16')
        self.conn.execute("INSERT INTO names VALUES ('keep','kept','fixture')")
        migrated = db.open_index(self.root / 'state')
        self.addCleanup(migrated.close)
        [row] = tt_runs.runs(migrated)
        self.assertEqual((row['record_offset'], row['session_key'], row['execution'], row['execution_reason']),
                         (17, 'claude-code:root', 'ran', 'default'))
        self.assertEqual(migrated.execute('SELECT byte_offset FROM tt_source').fetchone(), (123,))
        # Schema 17's tt-only change carries the file over; schema 18's activity runs need
        # a reparse, so the file stays at 17 until the next index run re-reads it.
        self.assertEqual(migrated.execute('SELECT byte_offset,indexed_schema FROM files').fetchone(), (456, 17))
        self.assertEqual(migrated.execute('SELECT result FROM names').fetchone(), ('kept',))
        self.assertTrue({'tt_runs_by_session', 'tt_runs_by_project'} <=
                        {r[1] for r in migrated.execute('PRAGMA index_list(tt_runs)')})
        tt_runs.ingest(migrated, self.env, 2)
        self.assertEqual(tt_runs.runs(migrated), [row], 'missing source must not erase history')
        self.write(wrapper(), skipped())
        self.assertTrue(tt_runs.ingest(migrated, self.env, 3)['restarted'])
        self.assertEqual(len(tt_runs.runs(migrated)), 2)
        self.assertIsNone(tt_runs.runs(migrated)[1]['exit_code'])
        self.assertEqual(tt_runs.ingest(migrated, self.env, 4)['rows'], 0)

    def test_append_duplicate_lines_and_pending_tail(self):
        line = (json.dumps(wrapper()) + '\n').encode()
        self.log.write_bytes(line + line[:12])
        first = self.ingest()
        self.assertEqual(first['rows'], 1)
        self.assertTrue(first['source']['partial_tail'])
        self.assertEqual(self.ingest(2)['bytes'], 0)
        with self.log.open('ab') as handle:
            handle.write(line[12:])
        second = self.ingest(3)
        self.assertEqual(second['bytes'], len(line))
        self.assertEqual([r['record_offset'] for r in tt_runs.runs(self.conn)], [0, len(line)])
        self.assertEqual(self.ingest(4)['bytes'], 0)
        dump = '\n'.join(self.conn.iterdump())
        self.assertNotIn('private-command-canary', dump)
        self.assertNotIn('private-owner-canary', dump)

    def test_categories_unknown_vocab_and_nulls_are_visible(self):
        self.write(wrapper(), {'source': 'hook'}, {'harvest': 'batch'}, [],
                   {'source': 'future'}, wrapper(agent='future', selection='new-selector',
                                               session='child', tests=0, exit=-9))
        with self.log.open('a') as handle:
            handle.write('bad-json\n')
        stats = self.ingest()
        self.assertEqual(stats['source']['counts'],
                         {'wrapper': 2, 'hook': 1, 'harvest': 1, 'malformed': 2,
                          'unsupported_source': 1})
        rows = tt_runs.runs(self.conn)
        self.assertIsNone(rows[0]['selection'])
        self.assertIsNone(rows[0]['tests'])
        self.assertEqual((rows[1]['tests'], rows[1]['exit_code']), (0, -9))
        self.assertIsNone(rows[1]['harness'])
        self.assertIsNone(rows[1]['session_key'])
        cov = tt_runs.root_coverage(self.conn)
        self.assertEqual((cov['runs'], cov['unknown_agent_runs'], cov['unknown_selection_runs']),
                         (2, 1, 1))

    def test_invalid_wrapper_types_are_malformed(self):
        cases = [{'seconds': True}, {'seconds': -1}, {'seconds': float('nan')},
                 {'seconds': float('inf')}, {'exit': False}, {'tests': True}, {'tests': -1},
                 {'at': 'bad'}, {'at': '2026-10-06T12:00:00'},
                 {'at': '2026-10-06T12:00:00+01:00'}, {'dirty': 1},
                 {'target': ''}, {'agent': []}, {'session': ''}, {'command': None},
                 {'by': []}, {'selection': 0}, {'project': ''}, {'rev': ''}]
        missing = wrapper(); del missing['command']
        self.write(*(wrapper(**changes) for changes in cases), missing)
        self.assertEqual(self.ingest()['source']['counts']['malformed'], len(cases) + 1)
        self.assertEqual(tt_runs.runs(self.conn), [])

    def test_unpaired_surrogates_are_malformed_and_cursor_advances(self):
        fields = ('project', 'target', 'rev', 'agent', 'session', 'selection')
        self.write(wrapper(target='test-☃'),
                   *(wrapper(**{field: '\ud800'}) for field in fields),
                   wrapper(target='test-😀'))
        result = self.ingest()
        self.assertEqual(result['source']['counts']['malformed'], len(fields))
        self.assertEqual([r['target'] for r in tt_runs.runs(self.conn)],
                         ['test-☃', 'test-😀'])
        self.assertEqual(self.ingest(2)['bytes'], 0)

    def test_qualified_and_conflicting_keys(self):
        self.write(wrapper(session='claude:one'), wrapper(session='codex:one'),
                   wrapper(session='sid:12'), wrapper(agent='codex', session='two'),
                   wrapper(session=None))
        self.ingest()
        self.assertEqual([r['session_key'] for r in tt_runs.runs(self.conn)],
                         ['claude-code:one', None, None, 'codex:two', None])

    def test_agy_runs_join_by_conversation_id(self):
        self.write(wrapper(agent='agy', session='conv-1'), wrapper(agent='agy', session='agy:conv-2'),
                   wrapper(agent='agy', session='codex:conv-3'), wrapper(agent='agy', session='sid:7'),
                   wrapper(agent='agy', session=None))
        self.ingest()
        rows = tt_runs.runs(self.conn)
        self.assertEqual([r['harness'] for r in rows], ['agy'] * 5)
        self.assertEqual([r['session_key'] for r in rows], ['agy:conv-1', 'agy:conv-2', None, None, None])
        self.assertEqual(tt_runs.root_coverage(self.conn)['unknown_agent_runs'], 0)

    def test_rows_stored_before_agy_mapping_reparse(self):
        self.write(wrapper(agent='agy', session='conv-1'))
        with patch.object(tt_runs, 'AGENTS', {'claude': 'claude-code', 'codex': 'codex'}), \
                patch.object(tt_runs, 'PARSER_VERSION', 3):
            self.ingest()
        self.assertIsNone(tt_runs.runs(self.conn)[0]['harness'])
        self.ingest(2)
        self.assertEqual(tt_runs.runs(self.conn)[0]['session_key'], 'agy:conv-1')

    def test_source_configuration_does_not_borrow_real_home(self):
        for env in ({}, {'HOME': ''}, {'TT_LOG': 'relative'},
                    {'HOME': str(self.root), 'XDG_DATA_HOME': 'relative'}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                tt_runs.source_path(env)
        self.assertEqual(tt_runs.source_path({'HOME': str(self.root)}),
                         self.root / '.local/share/ops/runs.jsonl')
        self.assertEqual(tt_runs.source_path({'XDG_DATA_HOME': str(self.root)}),
                         self.root / 'ops/runs.jsonl')

    def test_atomic_harvest_replacement_and_truncation_mirror_the_log(self):
        self.write(wrapper())
        self.ingest()
        next_log = self.root / 'next.jsonl'
        next_log.write_text(self.log.read_text() + json.dumps({'harvest': 'batch'}) + '\n'
                            + json.dumps(wrapper(target='check')) + '\n')
        next_log.replace(self.log)
        self.assertTrue(self.ingest(2)['restarted'])
        self.assertEqual([r['target'] for r in tt_runs.runs(self.conn)], ['test-fast', 'check'])
        self.write(wrapper(target='x'))
        self.assertTrue(self.ingest(3)['restarted'])
        self.assertEqual([r['target'] for r in tt_runs.runs(self.conn)], ['x'])

    def test_same_size_rewrite_full_and_parser_change(self):
        self.write(wrapper(target='one'))
        self.ingest()
        self.write(wrapper(target='two'))
        os.utime(self.log, ns=(self.log.stat().st_atime_ns, self.log.stat().st_mtime_ns + 1))
        self.assertTrue(self.ingest(2)['restarted'])
        self.assertEqual(tt_runs.runs(self.conn)[0]['target'], 'two')
        self.assertTrue(self.ingest(3, full=True)['restarted'])
        self.conn.execute('UPDATE tt_source SET parser_version = 0')
        self.assertTrue(self.ingest(4)['restarted'])
        self.assertEqual(len(tt_runs.runs(self.conn)), 1)

    def test_missing_default_retains_rows_but_new_missing_override_fails(self):
        with self.assertRaises(ValueError):
            self.ingest()
        default = {'HOME': str(self.root)}
        missing = tt_runs.ingest(self.conn, default, 1)
        self.assertTrue(missing['source']['missing'])
        self.write(wrapper())
        self.ingest(2)
        self.log.unlink()
        self.assertTrue(self.ingest(3)['source']['missing'])
        self.assertEqual(len(tt_runs.runs(self.conn)), 1)
        before = tt_runs.source_status(self.conn)
        with self.assertRaises(ValueError):
            tt_runs.ingest(self.conn, {'TT_LOG': str(self.root / 'elsewhere')}, 4)
        self.assertEqual(tt_runs.source_status(self.conn), before)

    def test_new_source_selects_a_new_dataset(self):
        self.write(wrapper())
        self.ingest()
        other = self.root / 'other.jsonl'
        other.write_text(json.dumps(wrapper(target='other')) + '\n')
        result = tt_runs.ingest(self.conn, {'TT_LOG': str(other)}, 2)
        self.assertTrue(result['restarted'])
        self.assertEqual([r['target'] for r in tt_runs.runs(self.conn)], ['other'])

    def test_failed_replacement_rolls_back_rows_and_cursor(self):
        self.write(wrapper())
        self.ingest()
        before = tt_runs.source_status(self.conn)
        self.conn.execute("CREATE TRIGGER refuse_tt BEFORE INSERT ON tt_runs "
                          "BEGIN SELECT RAISE(ABORT, 'forced insert failure'); END")
        self.write(wrapper(target='other'))
        with self.assertRaises(sqlite3.IntegrityError):
            self.ingest(2, full=True)
        self.assertEqual(tt_runs.source_status(self.conn), before)
        self.assertEqual(tt_runs.runs(self.conn)[0]['target'], 'test-fast')

    def test_open_handle_snapshot_survives_atomic_replacement(self):
        self.write(wrapper(target='before'))
        original = db.read_lines
        def replace_after_open(path, offset, **kwargs):
            replacement = self.root / 'replacement'
            replacement.write_text(json.dumps(wrapper(target='after')) + '\n')
            replacement.replace(self.log)
            return original(path, offset, **kwargs)
        with patch.object(db, 'read_lines', side_effect=replace_after_open):
            self.ingest()
        self.assertEqual(tt_runs.runs(self.conn)[0]['target'], 'before')
        self.assertTrue(self.ingest(2)['restarted'])
        self.assertEqual(tt_runs.runs(self.conn)[0]['target'], 'after')

    def test_filters_and_duplicate_sessions_do_not_inflate_root_coverage(self):
        self.write(wrapper(), wrapper(project='other', agent='codex', session='code',
                                      at='2026-10-07T12:00:00Z'))
        self.ingest()
        for fid in (1, 2):
            add_file(self.conn, fid, 'claude-code')
            add_session(self.conn, fid, 'claude-code', 'controller', 'demo', 0, 9999)
        cov = tt_runs.root_coverage(self.conn, 'demo', 'claude-code')
        self.assertEqual((cov['runs'], cov['usable_session_runs'], cov['root_matches'],
                          cov['root_match_rate']), (1, 1, 1, 1.0))
        self.assertEqual(len(tt_runs.runs(self.conn)), 2)
        self.assertEqual(len(tt_runs.runs(self.conn, since_ms=1791374400000)), 1)

    def test_v6_content_and_slowest_fields_and_old_line_nulls(self):
        slow = [{'test': f'pkg.Test › test_{i}', 'seconds': 5.5 - i} for i in range(5)]
        v6 = wrapper(content='0123456789abcdef', slowest=slow)
        old = wrapper(at='2026-10-06T12:00:01Z', target='check')
        empty_slow = wrapper(at='2026-10-06T12:00:02Z', target='test', content=None, slowest=[])
        kind_v6, parsed_v6 = tt_runs.parse_line(json.dumps(v6), 0)
        kind_old, parsed_old = tt_runs.parse_line(json.dumps(old), 100)
        self.assertEqual((kind_v6, parsed_v6['content'], parsed_v6['slowest']),
                         ('wrapper', '0123456789abcdef', slow))
        self.assertEqual((kind_old, parsed_old['content'], parsed_old['slowest']),
                         ('wrapper', None, None))
        self.write(v6, old, empty_slow)
        self.assertEqual(self.ingest()['rows'], 3)
        rows = tt_runs.runs(self.conn)
        self.assertEqual([r['content'] for r in rows], ['0123456789abcdef', None, None])
        stored_slow = self.conn.execute(
            'SELECT source_id, record_offset, rank, test, seconds FROM tt_slowest ORDER BY record_offset, rank'
        ).fetchall()
        self.assertEqual(stored_slow, [(1, rows[0]['record_offset'], i, s['test'], s['seconds'])
                                       for i, s in enumerate(slow)])
        dump = '\n'.join(self.conn.iterdump())
        self.assertNotIn('private-command-canary', dump)
        self.assertNotIn('private-owner-canary', dump)

    def test_malformed_content_and_slowest_are_rejected(self):
        entry = {'test': 'pkg.Test.test_ok', 'seconds': 1.25}
        bad = [
            wrapper(content='0123456789ABCDEF'),
            wrapper(content='0123456789abcdeg'),
            wrapper(content='0123456789abcde'),
            wrapper(content='0123456789abcdef0'),
            wrapper(content='0123456789abcdef\n'),
            wrapper(content=''),
            wrapper(content=7),
            wrapper(content=True),
            wrapper(content=['0123456789abcdef']),
            wrapper(slowest='t'),
            wrapper(slowest=1),
            wrapper(slowest=True),
            wrapper(slowest=entry),
            wrapper(slowest=[entry] * 6),
            wrapper(slowest=['t']),
            wrapper(slowest=[{'test': 't'}]),
            wrapper(slowest=[{'seconds': 1.0}]),
            wrapper(slowest=[{'test': 't', 'seconds': 1.0, 'extra': 1}]),
            wrapper(slowest=[{'test': 1, 'seconds': 1.0}]),
            wrapper(slowest=[{'test': None, 'seconds': 1.0}]),
            wrapper(slowest=[{'test': '', 'seconds': 1.0}]),
            wrapper(slowest=[{'test': '\ud800', 'seconds': 1.0}]),
            wrapper(slowest=[{'test': 't', 'seconds': -0.1}]),
            wrapper(slowest=[{'test': 't', 'seconds': float('nan')}]),
            wrapper(slowest=[{'test': 't', 'seconds': float('inf')}]),
            wrapper(slowest=[{'test': 't', 'seconds': True}]),
            wrapper(slowest=[{'test': 't', 'seconds': '1.0'}]),
            wrapper(slowest=[{'test': 't', 'seconds': None}]),
            wrapper(slowest=[{'test': 't', 'seconds': 10 ** 400}]),
            skipped(slowest=[entry]),
        ]
        self.write(*bad)
        self.assertEqual(self.ingest()['source']['counts']['malformed'], len(bad))
        self.assertEqual(tt_runs.runs(self.conn), [])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tt_slowest').fetchone()[0], 0)

    def test_schema13_migration_and_parser_version_bump_reparse_once(self):
        self.conn.execute('DROP TABLE IF EXISTS tt_slowest')
        self.conn.execute('DROP TABLE tt_runs')
        self.conn.executescript('''
            CREATE TABLE tt_runs (
              source_id INTEGER NOT NULL REFERENCES tt_source(source_id),
              record_offset INTEGER NOT NULL, at_ms INTEGER NOT NULL,
              project TEXT, target TEXT NOT NULL, seconds REAL NOT NULL,
              exit_code INTEGER, tests INTEGER, rev TEXT, dirty INTEGER,
              agent TEXT, session TEXT, selection TEXT, harness TEXT, session_key TEXT,
              execution TEXT NOT NULL DEFAULT 'ran',
              execution_reason TEXT NOT NULL DEFAULT 'default',
              PRIMARY KEY (source_id, record_offset));
            CREATE INDEX tt_runs_by_session ON tt_runs(harness, session_key, at_ms);
            CREATE INDEX tt_runs_by_project ON tt_runs(project, at_ms);
            PRAGMA user_version = 13;
        ''')
        self.write(wrapper(content='fedcba9876543210',
                           slowest=[{'test': 'slow.one', 'seconds': 4.0},
                                    {'test': 'slow.two', 'seconds': 2.0}]))
        info = self.log.stat()
        self.conn.execute(
            'INSERT INTO tt_source (source_id, path, device, inode, size, mtime_ns, '
            'byte_offset, parser_version, indexed_at_ms, counts) VALUES (1, ?, ?, ?, ?, ?, ?, 2, 1, ?)',
            (str(self.log), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
             info.st_size, json.dumps(dict.fromkeys(tt_runs.CATEGORIES, 0))))
        self.conn.execute(
            "INSERT INTO tt_runs VALUES (1, 0, 1000, 'demo', 'test-fast', 2.0, 0, NULL, "
            "'abc123', 0, 'claude', 'controller', NULL, 'claude-code', 'claude-code:controller', "
            "'ran', 'default')")
        add_file(self.conn, 1, 'claude-code')
        self.conn.execute('UPDATE files SET byte_offset = 321, indexed_schema = 13')

        migrated = db.open_index(self.root / 'state')
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.execute('PRAGMA user_version').fetchone()[0], db.CURRENT_SCHEMA)
        [before_reparse] = tt_runs.runs(migrated)
        self.assertIsNone(before_reparse['content'])
        self.assertEqual(migrated.execute('SELECT * FROM tt_slowest').fetchall(), [])

        first = tt_runs.ingest(migrated, self.env, 2)
        self.assertTrue(first['restarted'])
        self.assertEqual(first['rows'], 1)
        [after_reparse] = tt_runs.runs(migrated)
        self.assertEqual(after_reparse['content'], 'fedcba9876543210')
        self.assertEqual(
            migrated.execute('SELECT rank, test, seconds FROM tt_slowest ORDER BY rank').fetchall(),
            [(0, 'slow.one', 4.0), (1, 'slow.two', 2.0)])

        second = tt_runs.ingest(migrated, self.env, 3)
        self.assertFalse(second['restarted'])
        self.assertEqual((second['bytes'], second['rows']), (0, 0))

        # Restarting on a rewritten log deletes the previous run's slowest child rows.
        self.write(wrapper(content='1111222233334444', slowest=None))
        os.utime(self.log, ns=(self.log.stat().st_atime_ns, self.log.stat().st_mtime_ns + 1))
        third = tt_runs.ingest(migrated, self.env, 4)
        self.assertTrue(third['restarted'])
        self.assertEqual([r['content'] for r in tt_runs.runs(migrated)], ['1111222233334444'])
        self.assertEqual(migrated.execute('SELECT * FROM tt_slowest').fetchall(), [])

    def test_additive_tables_preserve_transcript_stamps(self):
        add_file(self.conn, 1, 'claude-code')
        self.conn.execute('UPDATE files SET byte_offset = 123, indexed_schema = 13')
        before = self.conn.execute('SELECT indexed_schema, byte_offset FROM files').fetchall()
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        self.conn.execute('DROP TABLE IF EXISTS tt_slowest')
        self.conn.execute('DROP TABLE tt_runs'); self.conn.execute('DROP TABLE tt_source')
        other = db.open_index(self.root / 'state')
        try:
            self.assertEqual(other.execute('PRAGMA user_version').fetchone()[0], version)
            self.assertEqual(other.execute('SELECT indexed_schema, byte_offset FROM files').fetchall(), before)
            other.execute('SELECT * FROM tt_source').fetchall()
            other.execute('SELECT * FROM tt_slowest').fetchall()
        finally:
            other.close()

    def test_filtered_index_imports_the_shared_source_globally(self):
        self.write(wrapper(), wrapper(project='other'))
        env = tasks_stub(self.root)
        env['TT_LOG'] = str(self.log)
        result = pipeline.run(self.root / 'integrated', env, ['claude-code'], 'demo', False, 1000, declarations=DECLARATIONS)
        self.assertEqual((result['tt']['rows'], result['tt']['runs']), (2, 1))
        other = db.open_index(self.root / 'integrated')
        try:
            self.assertEqual(len(tt_runs.runs(other)), 2)
        finally:
            other.close()
