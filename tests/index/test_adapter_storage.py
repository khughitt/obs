"""Production SQLite transaction, rollback, and storage-limit guards for db.index_file + IndexAdapter."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from obs.decoder import DecoderError
from obs.harness.index import IndexAdapter
from obs.index import db
from support.harness_metadata import DECLARATIONS
from support.index_facts import CORPUS, frames, source, storage_case, wire_client


class IndexAdapterStorageTests(unittest.TestCase):
    def test_protocol_failure_rolls_back_only_incomplete_file(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            a, b = root / 'a', root / 'b'
            a.write_text('not native JSON\n')
            b.write_text('also opaque\n')
            conn = db.open_index(root / 'state')
            self.addCleanup(conn.close)
            bad = frames()
            bad[-2]['count'] += 1
            client = wire_client([frames(), bad])
            self.assertTrue(db.index_file(
                conn, 'claude-code', a,
                IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 10)['rows'])
            with self.assertRaises(DecoderError):
                db.index_file(
                    conn, 'claude-code', b,
                    IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 10)
            self.assertEqual(conn.execute('select path from files').fetchall(), [(str(a),)])

    def test_original_sqlite_storage_limits_are_not_silently_serialized(self):
        for case, error in [('fix1-stop-equality.jsonl', sqlite3.ProgrammingError),
                            ('fix2-usage-surviving-large-integer.jsonl', OverflowError)]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                physical = root / 'source'
                physical.write_text('opaque\n')
                conn = db.open_index(root / 'state')
                try:
                    with self.assertRaises(error):
                        db.index_file(
                            conn, 'claude-code', physical,
                            IndexAdapter(wire_client([frames(case)]), source(),
                                         declaration=DECLARATIONS['claude-code']), 0)
                    self.assertEqual(conn.execute('select count(*) from files').fetchone()[0], 0)
                finally:
                    conn.close()

    def test_incomplete_append_retains_previous_rows_checkpoint_and_completed_file(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            a, b = root / 'a', root / 'b'
            a.write_text('a\n')
            b.write_text('b\n')
            conn = db.open_index(root / 'state')
            self.addCleanup(conn.close)
            bad = frames()
            bad[-2]['count'] += 1
            client = wire_client([frames(), frames(), bad])
            db.index_file(conn, 'claude-code', a,
                          IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
            db.index_file(conn, 'claude-code', b,
                          IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
            previous = conn.execute('select * from files order by path').fetchall()
            rows = conn.execute('select * from turns order by file_id').fetchall()
            b.write_text('b\nappended\n')
            with self.assertRaises(DecoderError):
                db.index_file(conn, 'claude-code', b,
                              IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 2)
            self.assertEqual(conn.execute('select * from files order by path').fetchall(), previous)
            self.assertEqual(conn.execute('select * from turns order by file_id').fetchall(), rows)

    def test_opaque_counter_scalar_binding_and_container_rollback(self):
        for key in ('output', 'thinking'):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                physical = root / 'source'
                physical.write_text('opaque\n')
                values = frames('sizes.jsonl')
                next(x['response'] for x in values if x.get('response'))['usage'][key] = 'kept verbatim'
                next(x['response'] for x in values if x.get('response'))['usage_present'][key] = True
                conn = db.open_index(root / 'state')
                try:
                    db.index_file(
                        conn, 'claude-code', physical,
                        IndexAdapter(wire_client([values]), source(),
                                     declaration=DECLARATIONS['claude-code']), 0)
                    column = 'output_tokens' if key == 'output' else 'thinking_tokens'
                    self.assertEqual(conn.execute('select ' + column + ' from turns').fetchone()[0],
                                     'kept verbatim')
                    old = conn.execute('select * from files').fetchall()
                    bad = frames('sizes.jsonl')
                    next(x['response'] for x in bad if x.get('response'))['usage'][key] = {'unsupported': []}
                    next(x['response'] for x in bad if x.get('response'))['usage_present'][key] = True
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.index_file(
                            conn, 'claude-code', physical,
                            IndexAdapter(wire_client([bad]), source(),
                                         declaration=DECLARATIONS['claude-code']), 1, full=True)
                    self.assertEqual(conn.execute('select * from files').fetchall(), old)
                finally:
                    conn.close()

    def test_actual_storage_binding_null_containers_and_completed_file_survive(self):
        controls = CORPUS['cases']['task2-usage-storage.jsonl']['control']
        expected = {row['response_id']: row for row in controls['rows'] if row['table'] == 'turns'}
        for response_id, row in expected.items():
            with self.subTest(response_id=response_id), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                first, current = root / 'first', root / 'current'
                first.write_text('first\n')
                current.write_text('current\n')
                conn = db.open_index(root / 'state')
                try:
                    client = wire_client([storage_case('absent'), storage_case(response_id)])
                    db.index_file(
                        conn, 'claude-code', first,
                        IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 0)
                    before = conn.execute('select * from files').fetchall()
                    counters = (row['output_tokens'], row['thinking_tokens'])
                    if any(value is None for value in counters):
                        error = sqlite3.IntegrityError
                    elif any(isinstance(value, (dict, list)) for value in counters):
                        error = sqlite3.ProgrammingError
                    else:
                        error = None
                    if error is not None:
                        with self.assertRaises(error):
                            db.index_file(
                                conn, 'claude-code', current,
                                IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
                        self.assertEqual(conn.execute('select * from files').fetchall(), before)
                        self.assertEqual(conn.execute('select count(*) from turns').fetchone()[0], 1)
                    else:
                        db.index_file(
                            conn, 'claude-code', current,
                            IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
                        # SQLite INTEGER affinity preserves the original binder's scalar rules.
                        values = conn.execute(
                            'select output_tokens,thinking_tokens from turns '
                            'where file_id=(select file_id from files where path=?)',
                            (str(current),)).fetchone()
                        self.assertEqual(values, tuple(int(value) if isinstance(value, bool) else value
                                                       for value in counters))
                finally:
                    conn.close()

    def test_policy_controls_preserve_sqlite_outcomes_and_earlier_completed_file(self):
        for name, case in CORPUS['cases'].items():
            if not name.startswith('task2-policy-'):
                continue
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first, current = root / 'first', root / 'current'
                first.write_text('first\n')
                current.write_text('current\n')
                conn = db.open_index(root / 'state')
                try:
                    client = wire_client([frames(), frames(name)])
                    db.index_file(
                        conn, 'claude-code', first,
                        IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 0)
                    before = conn.execute('select * from files').fetchall()
                    if case['control']['outcome']['consumer'] == 'error':
                        self.assertEqual(case['control']['error_category'], 'consumer_policy')
                        with self.assertRaisesRegex(AttributeError, 'items'):
                            db.index_file(
                                conn, 'claude-code', current,
                                IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
                        self.assertEqual(conn.execute('select * from files').fetchall(), before)
                    else:
                        db.index_file(
                            conn, 'claude-code', current,
                            IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code']), 1)
                        self.assertEqual(
                            conn.execute(
                                'select duration_ms from tool_calls '
                                'where file_id=(select file_id from files where path=?)',
                                (str(current),)).fetchone()[0], 2000)
                        self.assertEqual(conn.execute('select count(*) from files').fetchone()[0], 2)
                finally:
                    conn.close()


if __name__ == '__main__':
    unittest.main()
