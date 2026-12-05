"""Cutover verdicts fail on changed evidence and never retain trial stdout."""
import copy
import hashlib
from contextlib import closing
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import tarfile
import io
import shutil
import tomllib
import unittest
from unittest.mock import patch

from support.hq_homes import hq_path
from obs.pilots import _index_compare


class ComparisonTests(unittest.TestCase):
    def test_all_session_and_outcome_tables_are_compared(self):
        summarize = getattr(_index_compare, 'summarize', None)
        self.assertTrue(callable(summarize), 'missing outcome-blind table comparison')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for side in ('old', 'new'):
                with closing(sqlite3.connect(root / side)) as conn, conn:
                    conn.executescript('''
                        CREATE TABLE files(file_id INTEGER, path TEXT, indexed_at_ms INTEGER,
                            extractors TEXT, parser_state TEXT, first_seen_ms INTEGER);
                        INSERT INTO files VALUES(1,'logical',1,'old','{}',10);
                        CREATE TABLE outcome_tasks(task_id TEXT, defects INTEGER);
                        INSERT INTO outcome_tasks VALUES('opaque-id',0);
                        CREATE TABLE field_presence(file_id INTEGER, present INTEGER);
                        INSERT INTO field_presence VALUES(1,1);
                        CREATE TABLE index_runs(operational TEXT);
                    ''')
            old, new = root / 'old', root / 'new'
            with closing(sqlite3.connect(new)) as conn, conn:
                conn.execute("UPDATE files SET file_id=2,indexed_at_ms=9,extractors='new',parser_state='opaque'")
                conn.execute('UPDATE field_presence SET file_id=2')
            self.assertTrue(summarize(old, new)['equal'])
            for table, statement in (
                ('outcome_tasks', 'UPDATE outcome_tasks SET defects=1'),
                ('field_presence', 'UPDATE field_presence SET present=0'),
                ('files', 'UPDATE files SET first_seen_ms=11'),
            ):
                with closing(sqlite3.connect(new)) as conn, conn:
                    conn.execute(statement)
                result = summarize(old, new)
                self.assertFalse(result['equal'])
                self.assertIn(table, result['different_tables'])
                self.assertNotIn('opaque-id', json.dumps(result))
                self.assertNotIn('rows', result['tables'][table]['old'])

    def test_environment_tables_an_older_schema_lacks_are_left_out(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for side in ('old', 'new'):
                with closing(sqlite3.connect(root / side)) as conn, conn:
                    conn.executescript('CREATE TABLE files(file_id INTEGER, path TEXT, indexed_at_ms INTEGER, '
                                       'extractors TEXT, parser_state TEXT);'
                                       "INSERT INTO files VALUES(1,'logical',1,'e','{}');")
            with closing(sqlite3.connect(root / 'new')) as conn, conn:
                conn.executescript('CREATE TABLE env_cursor(singleton INTEGER, prefix_sha256 TEXT);'
                                   "INSERT INTO env_cursor VALUES(1,'x');")
            self.assertTrue(_index_compare.summarize(root / 'old', root / 'new')['equal'])
            self.assertTrue(_index_compare.summarize(root / 'new', root / 'old')['equal'])
            with closing(sqlite3.connect(root / 'old')) as conn, conn:
                conn.execute('CREATE TABLE env_cursor(singleton INTEGER, prefix_sha256 TEXT)')
            self.assertEqual(_index_compare.summarize(root / 'old', root / 'new')['different_tables'],
                             ['env_cursor'])

    def test_relocation_proofs_an_older_schema_lacks_are_left_out(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for side in ('old', 'new'):
                with closing(sqlite3.connect(root / side)) as conn, conn:
                    conn.executescript('CREATE TABLE files(file_id INTEGER, path TEXT, indexed_at_ms INTEGER, '
                                       'extractors TEXT, parser_state TEXT);'
                                       "INSERT INTO files VALUES(1,'logical',1,'e','{}');")
            relocations = ('CREATE TABLE file_relocations(file_id INTEGER, old_path TEXT, new_path TEXT, '
                           'old_missing_since_ms INTEGER, relinked_at_ms INTEGER);'
                           "INSERT INTO file_relocations VALUES(1,'a','b',1,2);")
            with closing(sqlite3.connect(root / 'new')) as conn, conn:
                conn.executescript(relocations)
            self.assertTrue(_index_compare.summarize(root / 'old', root / 'new')['equal'])
            self.assertTrue(_index_compare.summarize(root / 'new', root / 'old')['equal'])
            with closing(sqlite3.connect(root / 'old')) as conn, conn:
                conn.executescript(relocations.replace("VALUES(1,'a','b',1,2)", "VALUES(1,'a','c',1,2)"))
            self.assertEqual(_index_compare.summarize(root / 'old', root / 'new')['different_tables'],
                             ['file_relocations'])

    def test_a_label_column_both_builds_have_is_compared_beside_one_only_new_has(self):
        # store_origin predates index_host: a build between them still compares store_origin.
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def database(name, values):
                path = root / name
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.execute('CREATE TABLE files(file_id, path, indexed_at_ms, extractors, '
                                 + ', '.join(values) + ')')
                    conn.execute('INSERT INTO files VALUES(1, ?, 0, ?' + ', ?' * len(values) + ')',
                                 ['p', '', *values.values()])
                return path
            between = database('between', {'store_origin': 'default'})
            same = database('same', {'store_origin': 'default', 'index_host': 'h'})
            moved = database('moved', {'store_origin': 'override', 'index_host': 'h'})
            self.assertTrue(_index_compare.summarize(between, same)['equal'])
            self.assertEqual(_index_compare.summarize(between, moved)['different_tables'], ['files'])
            self.assertEqual(_index_compare.summarize(moved, between)['different_tables'], ['files'])

    def test_failure_labels_compared_when_both_schemas_have_them(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def database(name, schema):
                path = root / name
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.execute(f'PRAGMA user_version={schema}')
                    conn.execute('CREATE TABLE files(file_id, path, indexed_at_ms, extractors)')
                    conn.execute("INSERT INTO files VALUES(1, 'p', 0, '')")
                    for table, labels in _index_compare.LABELS.items():
                        if table != 'files':
                            conn.execute(f'CREATE TABLE {table}(row_id)')
                            conn.execute(f'INSERT INTO {table} VALUES(1)')
                        if schema == 22:
                            for column in labels:
                                conn.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
                return path

            old, new = database('old', 22), database('new', 22)
            historical = [database('historical-' + str(schema), schema) for schema in (20, 21)]
            for table, labels in _index_compare.LABELS.items():
                for label in labels[:2]:
                    with self.subTest(table=table, label=label), closing(sqlite3.connect(new)) as conn:
                        conn.execute(f"UPDATE {table} SET {label}='changed'")
                        conn.commit()
                        self.assertEqual(_index_compare.summarize(old, new)['different_tables'], [table])
                        for path in historical:
                            self.assertTrue(_index_compare.summarize(path, new)['equal'])
                            self.assertTrue(_index_compare.summarize(new, path)['equal'])
                        conn.execute(f'UPDATE {table} SET {label}=NULL')
                        conn.commit()

    def test_every_schema_table_has_a_row_sensitive_comparison(self):
        from obs.index import db
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            old, new = root / 'old', root / 'new'
            with closing(sqlite3.connect(old)) as conn, conn:
                conn.executescript(db.SCHEMA)
                tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'index_runs'")]
                mutations = {}
                for table in tables:
                    columns = list(conn.execute('PRAGMA table_info("' + table + '")'))
                    # A CHECK-constrained class column takes one of its declared values.
                    values = [('unknown' if (table, row[1]) == ('compaction_events', 'class') else 'original')
                              if row[2] == 'TEXT' else 1 for row in columns]
                    conn.execute('INSERT INTO "' + table + '" VALUES(' + ','.join('?' for _ in columns) + ')', values)
                    mutations[table] = next(row[1] for row in columns if row[2] == 'TEXT')
            shutil.copyfile(old, new)
            result = _index_compare.summarize(old, new)
            self.assertEqual(set(result['tables']), set(tables))
            self.assertTrue(result['equal'])
            for table, column in mutations.items():
                with self.subTest(table=table):
                    with closing(sqlite3.connect(new)) as conn, conn:
                        conn.execute('UPDATE "' + table + '" SET "' + column + '"=?', ('changed',))
                    self.assertIn(table, _index_compare.summarize(old, new)['different_tables'])
                    with closing(sqlite3.connect(new)) as conn, conn:
                        conn.execute('UPDATE "' + table + '" SET "' + column + '"=?', ('original',))

    def test_task_evidence_version_bump_is_allowed_only_when_exact(self):
        from obs.index import db
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def database(side, versions, title='title'):
                path = root / side
                path.unlink(missing_ok=True)
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.executescript(db.SCHEMA)
                    for number, version in enumerate(versions):
                        conn.execute('INSERT INTO task_records(project,task_id,status,title,child_count,'
                                     'indexed_at_ms,evidence_version) VALUES(?,?,?,?,?,?,?)',
                                     ('zz', 'zz-00000' + str(number), 'todo', title, 0, 7, version))
                return path
            bump = _index_compare.summarize(database('old', [8, 8]), database('new', [9, 9]))
            self.assertTrue(bump['equal'], bump)
            self.assertEqual(bump['allowed_differences'],
                             [{'table': 'task_records', 'column': 'evidence_version', 'old': 8, 'new': 9}])
            same = _index_compare.summarize(database('old', [8, 8]), database('new', [8, 8]))
            self.assertTrue(same['equal'])
            self.assertEqual(same['allowed_differences'], [])
            for label, old_versions, new_versions in (('mixed new side', [8, 8], [9, 8]),
                                                      ('mixed old side', [7, 8], [9, 9]),
                                                      ('downgrade', [9, 9], [8, 8])):
                with self.subTest(label):
                    result = _index_compare.summarize(database('old', old_versions),
                                                      database('new', new_versions))
                    self.assertEqual(result['different_tables'], ['task_records'])
                    self.assertEqual(result['allowed_differences'], [])
            other = _index_compare.summarize(database('old', [8, 8]), database('new', [9, 9], 'changed'))
            self.assertEqual(other['different_tables'], ['task_records'])
            self.assertEqual(other['allowed_differences'],
                             [{'table': 'task_records', 'column': 'evidence_version', 'old': 8, 'new': 9}])

    def test_added_side_inputs_are_excluded_only_with_null_claude_proof(self):
        with tempfile.TemporaryDirectory() as name:
            paths = [Path(name) / side for side in ('old', 'new')]
            for path in paths:
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.executescript("CREATE TABLE files(file_id INTEGER, path TEXT, harness TEXT, indexed_at_ms INTEGER, extractors TEXT, parser_state TEXT);")
                    conn.execute("INSERT INTO files VALUES(1,'logical','claude-code',1,'pin','{}')")
            with closing(sqlite3.connect(paths[1])) as conn, conn:
                conn.execute('ALTER TABLE files ADD COLUMN side_inputs TEXT')
            self.assertTrue(_index_compare.summarize(*paths)['equal'])
            with closing(sqlite3.connect(paths[1])) as conn, conn:
                conn.execute("UPDATE files SET side_inputs='{}'")
            with self.assertRaisesRegex(ValueError, 'Claude.*side_inputs'):
                _index_compare.summarize(*paths)

    def test_exact_historical_flush_vector_is_required(self):
        # Two response flushes are two contributions, not one per replay slice.
        event = {'path': 'logical', 'session_id': 'session', 'day': '2026-10-05',
                 'response_id': 'first', 'inputs': {'input_tokens': True, 'output_tokens': False}}
        second = {**event, 'response_id': 'second', 'day': '2026-10-06'}
        full = {'logical': [event, second]}
        replay = {'logical': [event, event, second, second, second]}
        explanation = _index_compare.explain_flushes(full, replay)
        self.assertEqual(len(explanation['extra_flushes']), 3)
        values = {(row['key']['day'], row['key']['field']):
                  (row['seen_delta'], row['present_delta']) for row in explanation['vectors']}
        self.assertEqual(values, {('2026-10-05', 'input:input_tokens'): (1, 1),
                                  ('2026-10-05', 'input:output_tokens'): (1, 0),
                                  ('2026-10-06', 'input:input_tokens'): (2, 2),
                                  ('2026-10-06', 'input:output_tokens'): (2, 0)})
        diagnostic = {'allowed': True, 'old_oracle_vectors': explanation['vectors']}
        self.assertTrue(_index_compare.matches_explanation(diagnostic, explanation))
        wrong = json.loads(json.dumps(explanation))
        wrong['vectors'][0]['present_delta'] += 1
        self.assertFalse(_index_compare.matches_explanation(diagnostic, wrong))


class BlindPipeTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('obs.pilots.index_cutover'),
                             'missing cutover runner')
        return importlib.import_module('obs.pilots.index_cutover')

    def test_trial_output_only_reaches_hasher(self):
        cutover = self.module()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env = {'PATH': os.defpath, 'HOME': str(root),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            secret = b'outcome values must remain inside the kernel pipe\n' * 10000
            command = [sys.executable, '-c',
                       "import sys; sys.stdout.buffer.write(b'outcome values must remain inside the kernel pipe\\n'*10000)"]
            real_popen, real_read = subprocess.Popen, os.read
            producer_fds = set()
            def popen(argv, **kwargs):
                process = real_popen(argv, **kwargs)
                if argv == command:
                    producer_fds.add(process.stdout.fileno())
                    # Popen.communicate can use either the file method or os.read.
                    process.stdout.read = lambda *args: self.fail('parent read trial stdout')
                return process
            def read(fd, size):
                self.assertNotIn(fd, producer_fds, 'parent read producer pipe')
                return real_read(fd, size)
            with patch.object(subprocess, 'Popen', side_effect=popen), patch.object(os, 'read', side_effect=read):
                result = cutover._blind(command, env=env, cwd=root)
            self.assertEqual(result['digest'], hashlib.sha256(secret).hexdigest())
            self.assertEqual((result['producer_status'], result['hash_status']), (0, 0))
            self.assertEqual(list(root.iterdir()), [])
            self.assertNotIn('outcome values', json.dumps(result))
            failed = cutover._blind([sys.executable, '-c', 'raise SystemExit(7)'], env=env, cwd=root)
            self.assertEqual(failed['producer_status'], 7)
            self.assertFalse(cutover._trial_equal(result, failed))
            self.assertFalse(cutover._trial_equal(result, {**result, 'hash_status': 2}))
            self.assertFalse(cutover._trial_equal(result, {**result, 'digest': '0' * 64}))
            self.assertFalse(cutover._trial_equal(result, {**result, 'provider_status': 64}))

    def test_two_failed_empty_producers_are_execution_failure(self):
        cutover = self.module()
        with tempfile.TemporaryDirectory() as name:
            env = {'PATH': os.defpath, 'HOME': name}
            failed = [cutover._blind([sys.executable, '-c', 'raise SystemExit(7)'],
                                    env=env, cwd=name) for _ in range(2)]
            self.assertFalse(cutover._trial_equal(*failed))
            self.assertEqual(cutover._trial_verdict({'outcomes': dict(zip(('old', 'new'), failed))})['status'],
                             'execution_failure')

    def test_changed_frozen_dependency_and_source_fail(self):
        cutover = self.module()
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'frozen'
            path.write_bytes(b'exact frozen bytes')
            descriptor = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            self.assertEqual(cutover._checked_file(descriptor), path)
            path.write_bytes(b'changed dependency')
            with self.assertRaisesRegex(ValueError, 'changed'):
                cutover._checked_file(descriptor)
            with self.assertRaises(ValueError):
                cutover._checked_file({**descriptor, 'sha256': 'not-a-digest'})



class BuildSelectionTests(unittest.TestCase):
    def test_decoder_route_binds_each_checkout_to_its_own_pin(self):
        from obs.pilots import index_cutover as cutover
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            manifest = {'builds': {side: {'route': 'decoder', 'decoder': {'revision': pin}}
                        for side, pin in (('old', 'a' * 40), ('new', 'b' * 40))}}
            with patch.object(cutover, '_build_identity', return_value={'source': 'bound'}), \
                 patch.object(cutover, '_decoder_source', side_effect=lambda checkout, spec: spec['revision']) as decoded:
                for side in ('old', 'new'):
                    checkout = root / side; checkout.mkdir()
                    pin = manifest['builds'][side]['decoder']['revision']
                    (checkout / 'harness-evidence.toml').write_text('commit = ' + json.dumps(pin))
                    identity = cutover._build_state(checkout, manifest, side)
                    self.assertEqual(identity['decoder_sha256'], pin)
                    decoded.assert_called_with(checkout, manifest['builds'][side]['decoder'])
                (root / 'old/harness-evidence.toml').write_text('commit = ' + json.dumps('b' * 40))
                with self.assertRaisesRegex(ValueError, 'old pin'):
                    cutover._build_state(root / 'old', manifest, 'old')
            with self.assertRaisesRegex(ValueError, 'unknown build route'):
                cutover._build_route({'builds': {'old': {'route': 'guess'}}}, 'old')

class WorkerFailureTests(unittest.TestCase):
    def test_worker_reports_completion_checks_by_phase(self):
        from obs.index import db
        from obs.pilots import index_cutover as cutover

        checkout = Path(__file__).resolve().parents[2]
        ok = {'tasks': {'failed': 0}, 'names': {'status': 'ok'}, 'outcomes': {}, 'replay': []}
        cases = (
            ({'tasks': {'failed': 2}}, {}, {'initial_pipeline': ['task_refresh_failed']}),
            ({}, {'names': {'status': 'error'}}, {'archive_replay': ['name_resolution_failed']}),
            ({'outcomes': {'skipped': 'private reason'}}, {}, {'initial_pipeline': ['outcomes_skipped']}),
            ({}, {'replay': [{'refused': True}]}, {'archive_replay': ['archive_replay_refused']}),
            ({'tasks': {'failed': 1}, 'names': {'status': 'error'}}, {'outcomes': {'skipped': True}},
             {'initial_pipeline': ['task_refresh_failed', 'name_resolution_failed'],
              'archive_replay': ['outcomes_skipped']}),
            ({}, {}, {}),
        )
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            # Substitute only the pipeline reports and source discovery. Run the real worker,
            # receipt writer and parent failure handling in the usual subprocess boundary.
            shim = root / 'reports.py'
            shim.write_text(f'''
import json, runpy, sys
from pathlib import Path
from unittest.mock import patch

job = json.loads(Path(sys.argv[1]).read_text())
sys.path.insert(0, str(Path(job['checkout']) / 'src'))
from obs.collect import pipeline
from obs.harness import metadata, stores

main = runpy.run_path({str(cutover.WORKER)!r})['main']
with patch.object(stores, 'store_roots', return_value={{key: [] for key in stores.HARNESSES}}), \\
     patch.object(stores, 'discover', return_value=[]), \\
     patch.object(metadata, 'declarations', return_value=[]), \\
     patch.object(pipeline, 'run', side_effect=job['reports']):
    raise SystemExit(main())
''')
            for number, (initial, archive, failures) in enumerate(cases):
                with self.subTest(failures=failures):
                    state = root / str(number)
                    db.open_index(state).close()
                    receipt = state / 'step.receipt.json'
                    env = {'PATH': os.defpath, 'HOME': name,
                           'FROZEN_REFUSALS': str(state / 'refusals.status')}
                    job = {'mode': 'pipeline', 'side': 'new', 'route': 'decoder', 'checkout': str(checkout),
                           'state': str(state), 'receipt': str(receipt), 'env': env, 'files': [],
                           'roots': [], 'full': True, 'now_ms': 1234, 'hostname': 'fixture',
                           'dependencies': {'registry': {'path': '/unused'}, 'registry_roots': {},
                                            'records': {}, 'configs': {}, 'links': {}, 'removed': {},
                                            'tt': None, 'judgments': None},
                           'archives': [{'archive': '/archive', 'root': '/root'}],
                           'reports': [ok | initial, ok | archive]}
                    with patch.object(cutover, 'WORKER', shim):
                        if failures:
                            with self.assertRaisesRegex(ValueError, 'worker failed with status 1') as error:
                                cutover._job(job, state / 'step.job.json')
                            for phase, checks in failures.items():
                                self.assertIn(phase + '=' + ','.join(checks), str(error.exception))
                            body = json.loads(receipt.read_text())
                            self.assertEqual(body['completion_failures'], failures)
                            self.assertEqual(body['status'], 1)
                            self.assertEqual(len(body['operational_resets']), 2)
                            self.assertNotIn('private reason', receipt.read_text())
                        else:
                            body = cutover._job(job, state / 'step.job.json')
                            self.assertIs(body['result']['complete'], True)
                            self.assertEqual(body['result']['postprocessing_runs'], 2)
                            self.assertNotIn('completion_failures', body)


class ProviderTests(unittest.TestCase):
    def test_undeclared_requests_record_only_bounded_namespace_inputs(self):
        from support import frozen_tasks
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            bundle = root / 'bundle.json'
            bundle.write_text(json.dumps({'answers': []}))
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            marker = root / 'refused.status'
            env = {'PATH': os.defpath, 'HOME': name, 'FROZEN_TASKS_SHA256': digest,
                   'FROZEN_REFUSALS': str(marker)}
            env.update(frozen_tasks.prepare(bundle, digest, root / 'prepared'))
            provider = [sys.executable, str(frozen_tasks.__file__)]
            cases = (
                ('tasks', ['resolve', '--stdin'], '/checkout/.worktrees/test\nobs\n', True),
                ('tasks', ['resolve', '--json', 'obs-123abc', '/checkout'], '', True),
                ('tasks', ['resolve', '--json', 'a1', 'a1234567-123abc'], '', True),
                ('git', ['-C', '/checkout', 'worktree', 'list', '--porcelain'], '', True),
                ('tasks', ['resolve', '--stdin'], '/checkout\nsecret=value\n', False),
                ('tasks', ['resolve', '--stdin'], 'privatepayloadabcdef123456\n', False),
                ('tasks', ['resolve', '--stdin'], 'a\n', False),
                ('tasks', ['resolve', '--json', 'longname9-123abc'], '', False),
                ('tasks', ['resolve', '--stdin'], 'obs\n' * 3000, False),
                ('tasks', ['resolve', '--json', '--help'], '', False),
                ('tasks', ['show', '--json', 'private-non-namespace-input'], 'private payload', False),
            )
            for number, (program, argv, stdin, exact) in enumerate(cases):
                with self.subTest(case=number):
                    path = root / f'{number}.diagnostic.json'
                    result = subprocess.run([*provider, program, *argv], input=stdin, text=True,
                        env=env | {'FROZEN_REFUSAL_DIAGNOSTIC': str(path)}, capture_output=True, timeout=5)
                    self.assertEqual((result.returncode, result.stdout), (64, ''))
                    self.assertEqual(result.stderr, 'frozen provider refused: undeclared frozen request\n')
                    expected = {'reason': 'undeclared_frozen_request',
                                'request_sha256': frozen_tasks.request_key(program, argv, stdin)}
                    if exact:
                        expected.update(program=program, argv=argv, stdin=stdin)
                    self.assertTrue(path.is_file(), 'missing private refusal diagnostic')
                    self.assertEqual(json.loads(path.read_text()), expected)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(marker.read_text().splitlines(), ['64'] * len(cases))

    def test_pipeline_retains_first_refusal_and_blind_trial_uses_status_only(self):
        from obs.pilots import index_cutover as cutover
        from support import frozen_tasks
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            bundle = root / 'bundle.json'
            bundle.write_text(json.dumps({'answers': []}))
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            marker = root / 'refused.status'
            env = {'PATH': os.defpath, 'HOME': name, 'FROZEN_TASKS_SHA256': digest,
                   'FROZEN_REFUSALS': str(marker)}
            env.update(frozen_tasks.prepare(bundle, digest, root / 'prepared'))
            worker = root / 'worker.py'
            worker.write_text(f'''
import os, subprocess, sys

env = {{key: os.environ[key] for key in (
    'PATH', 'HOME', 'FROZEN_TASKS_SHA256', 'FROZEN_REFUSALS',
    'FROZEN_REQUESTS', 'FROZEN_REQUESTS_SHA256', 'FROZEN_RESPONSES')}}
if 'FROZEN_REFUSAL_DIAGNOSTIC' in os.environ:
    env['FROZEN_REFUSAL_DIAGNOSTIC'] = os.environ['FROZEN_REFUSAL_DIAGNOSTIC']
for path in ('/logical/live', '/logical/archive'):
    command = [sys.executable, {str(frozen_tasks.__file__)!r}, 'git', '-C', path,
               'worktree', 'list', '--porcelain']
    assert subprocess.run(command, input=b'', env=env, timeout=5).returncode == 64
''')
            job = {'mode': 'pipeline', 'env': env, 'receipt': str(root / 'step.receipt.json')}
            path = root / 'step.job.json'
            with patch.object(cutover, 'WORKER', worker):
                with self.assertRaisesRegex(ValueError, 'worker failed with status 0'):
                    cutover._job(job, path)
            diagnostic = root / 'step.job.provider-refusal.json'
            self.assertTrue(diagnostic.is_file(), 'nonblind pipeline did not admit a private diagnostic')
            self.assertEqual(json.loads(diagnostic.read_text())['argv'],
                             ['-C', '/logical/live', 'worktree', 'list', '--porcelain'])
            self.assertNotIn('FROZEN_REFUSAL_DIAGNOSTIC', env)
            marker.unlink()
            before = {item.name for item in root.iterdir()}
            blind = cutover._blind([sys.executable, str(worker)], env=env, cwd=root)
            self.assertEqual((blind['producer_status'], blind['hash_status'], blind['provider_status']),
                             (0, 0, 64))
            self.assertFalse(cutover._trial_equal(blind, blind))
            self.assertEqual({item.name for item in root.iterdir()} - before, {marker.name})
            marker.unlink()
            with patch.object(cutover, 'WORKER', worker):
                blind = cutover._job(job | {'mode': 'cli'}, root / 'trial.job.json', blind=True)
            self.assertEqual(blind['provider_status'], 64)
            self.assertEqual(set(root.glob('*.provider-refusal.json')), {diagnostic})

    def test_prepared_provider_checks_membership_and_selected_response_bytes(self):
        from support import frozen_tasks
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            bundle = root / 'bundle.json'
            rows = [{'program': 'tasks', 'argv': ['show', '--json', task], 'stdin': '',
                     'stdout': value, 'stderr': '', 'status': 0}
                    for task, value in [('zz-000021', 'first exact response'),
                                        ('zz-000022', 'second exact response')]]
            bundle.write_text(json.dumps({'answers': rows}))
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            prepare = getattr(frozen_tasks, 'prepare', None)
            self.assertTrue(callable(prepare), 'missing checked per-request provider lookup')
            env = {'PATH': os.defpath, 'HOME': str(root), 'FROZEN_TASKS_SHA256': digest,
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            env.update(prepare(bundle, digest, root / 'prepared'))
            provider = Path(frozen_tasks.__file__)
            def run(task):
                return subprocess.run([sys.executable, str(provider), 'tasks', 'show', '--json', task],
                    env=env, input='', text=True, capture_output=True, timeout=5)
            self.assertEqual(run('zz-000021').stdout, rows[0]['stdout'])
            self.assertEqual(run('zz-000099').returncode, 64)
            # Corrupt an unselected payload: unaffected requests stay bound to their own bytes.
            responses = Path(env['FROZEN_RESPONSES'])
            original = responses.read_bytes()
            responses.write_bytes(original.replace(b'second exact', b'SECOND exact'))
            self.assertEqual(run('zz-000021').returncode, 0)
            self.assertEqual(run('zz-000022').returncode, 64)
            responses.write_bytes(original.replace(b'first exact', b'FIRST exact'))
            self.assertEqual(run('zz-000021').returncode, 64)
            responses.write_bytes(original)
            requests = Path(env['FROZEN_REQUESTS'])
            requests.write_bytes(requests.read_bytes() + b' ')
            self.assertEqual(run('zz-000021').returncode, 64)
            # Canonical mutation is refused at derivation, without trusting a previous lookup.
            bundle.write_bytes(bundle.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'changed'):
                prepare(bundle, digest, root / 'changed')

    def test_fixed_clock_reset_changes_only_matching_operational_row(self):
        import runpy
        from obs.pilots import index_cutover
        from obs.index import db
        worker = runpy.run_path(str(index_cutover.WORKER))
        with tempfile.TemporaryDirectory() as name:
            state = Path(name) / 'state'
            conn = db.open_index(state)
            try:
                conn.execute('INSERT INTO index_runs VALUES (1,2,1)')
                conn.execute('INSERT INTO index_runs VALUES (3,NULL,0)')
            finally:
                conn.close()
            before, _ = _index_compare.snapshot(state / 'index.sqlite')
            self.assertEqual(worker['_reset_run_log'](state, 3), [[3, None, 0]])
            after, _ = _index_compare.snapshot(state / 'index.sqlite')
            self.assertEqual(before, after)
            with closing(sqlite3.connect(state / 'index.sqlite')) as conn:
                self.assertEqual(conn.execute('SELECT * FROM index_runs').fetchall(), [(1, 2, 1)])

    def test_frozen_provider_refuses_unknown_argv_stdin_and_changed_bytes(self):
        provider = Path(__file__).resolve().parents[1] / 'support/frozen_tasks.py'
        self.assertTrue(provider.is_file(), 'missing strict captured-answer provider')
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            payload = (Path(__file__).resolve().parents[1] /
                       'fixtures/session-logs/captures/tasks-show-zz-000021.json').read_text()
            fixture = root / 'answers.json'
            fixture.write_text(json.dumps({'answers': [{'program': 'tasks',
                'argv': ['show', '--json', 'zz-000021'], 'stdin': '',
                'stdout': payload, 'stderr': '', 'status': 0}]}))
            env = {'PATH': os.defpath, 'HOME': str(root), 'FROZEN_TASKS': str(fixture),
                   'FROZEN_TASKS_SHA256': hashlib.sha256(fixture.read_bytes()).hexdigest(),
                   'FROZEN_REFUSALS': str(root / 'refused'),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            from support.frozen_tasks import prepare
            env.update(prepare(fixture, env['FROZEN_TASKS_SHA256'], root / 'prepared'))
            def run(argv, stdin=''):
                return subprocess.run([sys.executable, str(provider), 'tasks', *argv],
                                      env=env, input=stdin, text=True, capture_output=True, timeout=5)
            found = run(['show', '--json', 'zz-000021'])
            self.assertEqual((found.returncode, found.stdout), (0, payload))
            for argv, stdin in ((['note', 'zz-000021', 'forbidden'], ''),
                                (['show', '--json', 'zz-000021'], 'unexpected\n'),
                                (['show', '--json', 'zz-000022'], '')):
                found = run(argv, stdin)
                self.assertNotEqual(found.returncode, 0)
                self.assertEqual(found.stdout, '')
                self.assertTrue((root / 'refused').exists())
            fixture.write_text(fixture.read_text() + ' ')
            with self.assertRaisesRegex(ValueError, 'changed'):
                prepare(fixture, env['FROZEN_TASKS_SHA256'], root / 'changed')
            fixture.write_text(json.dumps({'answers': [{'program': 'tasks',
                'argv': ['note', 'zz-000021', 'forbidden'], 'stdin': '',
                'stdout': 'must not replay a write', 'stderr': '', 'status': 0}]}))
            env['FROZEN_TASKS_SHA256'] = hashlib.sha256(fixture.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, 'non-read'):
                prepare(fixture, env['FROZEN_TASKS_SHA256'], root / 'write-request')

    def test_blind_pipe_timeout_reaps_both_process_groups(self):
        from obs.pilots import index_cutover
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            pidfile = root / 'pid'
            command = [sys.executable, '-c',
                       'import os,time,pathlib; pathlib.Path(' + repr(str(pidfile)) +
                       ').write_text(str(os.getpid())); time.sleep(60)']
            env = {'PATH': os.defpath, 'HOME': str(root)}
            processes = []
            real_popen = subprocess.Popen
            def popen(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process
            with patch.object(subprocess, 'Popen', side_effect=popen), \
                 self.assertRaises(subprocess.TimeoutExpired):
                index_cutover._blind(command, env=env, cwd=root, timeout=0.2)
            self.assertEqual(len(processes), 2)
            self.assertTrue(all(process.poll() is not None for process in processes))
            pid = int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_hasher_failure_and_late_spawn_fault_reap_the_producer(self):
        from obs.pilots import index_cutover
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env = {'PATH': os.defpath, 'HOME': str(root)}
            real_popen = subprocess.Popen
            for fault in ('exit', 'spawn'):
                processes = []
                def popen(argv, **kwargs):
                    if argv == ['/usr/bin/sha256sum']:
                        if fault == 'spawn':
                            raise OSError('synthetic hasher spawn failure')
                        argv = [sys.executable, '-c', 'raise SystemExit(9)']
                    process = real_popen(argv, **kwargs)
                    processes.append(process)
                    return process
                with patch.object(subprocess, 'Popen', side_effect=popen):
                    command = [sys.executable, '-c', 'pass']
                    if fault == 'spawn':
                        with self.assertRaisesRegex(OSError, 'synthetic hasher'):
                            index_cutover._blind(command, env=env, cwd=root)
                    else:
                        result = index_cutover._blind(command, env=env, cwd=root)
                        self.assertEqual(result['hash_status'], 9)
                        self.assertIsNone(result['digest'])
                        self.assertFalse(index_cutover._trial_equal(result, result))
                self.assertTrue(all(process.poll() is not None for process in processes))

    def test_frozen_read_boundary_keeps_logical_identity_and_refuses_unknown_reads(self):
        import runpy
        from obs.pilots import index_cutover
        from obs.work import registry, names, task_records
        worker = runpy.run_path(str(index_cutover.WORKER))
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            logical = root / 'logical'
            (logical / 'tasks').mkdir(parents=True)
            (logical / 'tasks/.config.toml').write_text('live must never be read')
            copied = root / 'copied'
            copied.mkdir()
            registry_file = copied / 'tasks/projects.toml'
            registry_file.parent.mkdir()
            registry_file.write_text('[projects]\nzz = ' + json.dumps(str(logical)) + '\n')
            config = copied / 'config'
            config.write_bytes(b'prefix = "zz"\n')
            record = copied / 'record'
            record.write_bytes(b'unchanged copied record')
            def descriptor(path):
                return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            data = {'registry': descriptor(registry_file), 'registry_roots': {'zz': str(logical)},
                    'records': {str(logical / 'tasks/zz-000021.md'): descriptor(record)},
                    'configs': {str(logical / 'tasks/.config.toml'): descriptor(config)},
                    'links': {str(logical): '-'}, 'removed': {str(logical): False},
                    'resolved_paths': {str(logical): str(logical)}}
            env = {'HOME': str(root), 'XDG_CONFIG_HOME': str(copied)}
            expected = hashlib.sha256()
            expected.update(registry_file.read_bytes())
            expected.update(('\0zz\0-').encode())
            expected.update(b'\0' + config.read_bytes())
            with worker['_dependencies'](data):
                self.assertEqual(registry.registry(env), {'zz': logical})
                self.assertEqual(names.fingerprint(env), expected.hexdigest())
                self.assertEqual(task_records.record_bytes(logical, 'zz-000021'), record.read_bytes())
                self.assertFalse(task_records.removed(logical))
                with self.assertRaisesRegex(ValueError, 'undeclared'):
                    task_records.record_bytes(logical, 'zz-000022')
                with self.assertRaisesRegex(ValueError, 'undeclared'):
                    names._link_target(root / 'unknown')
            self.assertEqual((logical / 'tasks/.config.toml').read_text(), 'live must never be read')


class WarmNamespaceTests(unittest.TestCase):
    """Normalized task/alias controls; no native scan or trial producer runs here."""

    def fixture(self, root):
        from obs.collect import pipeline
        from obs.index import db
        from obs.work import join, names, task_records
        from work.test_names import ALIAS
        source = Path(__file__).resolve().parents[1] / 'fixtures/session-logs/captures/tasks-show-zz-000021.json'
        show = json.loads(source.read_text())
        # Adapt the existing synthetic task and normalized alias controls explicitly.
        task = show['task']
        task['body'] = 'old-000001 new-000001 sha256-abcdef zz-000004'
        task['notes'].append({'at': task['updated'], 'by': 'fixture',
                             'text': 'concerns: old-000001 defect — normalized alias control'})
        roots = {'zz': '/d/zz', 'new': '/d/new'}
        facts = {'old': {'input': 'old', **ALIAS['old']},
                 'new': {'input': 'new', 'kind': 'prefix', 'status': 'resolved',
                         'prefix': 'new', 'root': '/d/new'},
                 'sha256': {'input': 'sha256', 'kind': 'prefix', 'status': 'unregistered'},
                 # A live key is ineligible for stale-prefix rewriting, despite this reply.
                 'zz': {'input': 'zz', 'kind': 'prefix', 'status': 'resolved',
                        'prefix': 'new', 'root': '/d/new'}}
        def answer(argv, body, stdin=''):
            return {'program': 'tasks', 'argv': argv, 'stdin': stdin,
                    'stdout': json.dumps(body), 'stderr': '', 'status': 0}
        bulk = answer(['resolve', '--stdin'], {'results': list(facts.values()), 'warnings': []},
                      '\n'.join(sorted(facts)) + '\n')
        answers = [answer(['projects'], {'projects': [
            {'prefix': key, 'root': value, 'records': '/records/' + key}
            for key, value in roots.items()]}),
            answer(['list', '--all-projects'], {'tasks': [task]}),
            answer(['-C', roots['zz'], 'show', task['id']], show), bulk]
        dependencies = {'registry_roots': roots,
                        'records': {'/records/zz/tasks/zz-000021.md': None}}
        def resolve(argv, **kwargs):
            self.assertEqual(argv, ['tasks', *bulk['argv']])
            self.assertEqual(kwargs['input'], bulk['stdin'])
            return subprocess.CompletedProcess(argv, 0, bulk['stdout'], '')
        checkout = Path(roots['zz'])
        with closing(db.open_index(root / 'state')) as conn, \
             patch.object(task_records, 'show', return_value=show), \
             patch.object(task_records, 'record_bytes', return_value=None):
            pipeline._index_record(conn, {}, 7, task['id'],
                [(checkout, join.epoch_ms(task['updated']), task)], checkout,
                {checkout: Path('/records/zz')}, set(), False,
                {'held': 0, 'unchanged': 0, 'divergent': 0, 'reread': 0}, {})
            names.lookup(conn, set(facts), {}, names.Stats(), run=resolve)
            names.canonicalize(conn, set(roots), {}, names.Stats(), run=resolve)
            mentions = {tuple(row) for row in conn.execute('SELECT mentioned,field FROM task_mentions')}
            self.assertIn(('new-000001', 'body'), mentions)
            self.assertNotIn(('old-000001', 'body'), mentions)
            self.assertIn(('sha256-abcdef', 'body'), mentions)
            self.assertIn(('zz-000004', 'body'), mentions)
            detail = conn.execute("SELECT detail FROM task_events WHERE kind='concerns'").fetchone()[0]
            self.assertEqual(json.loads(detail)['concerns'], 'new-000001')
            conn.execute('PRAGMA journal_mode=DELETE')
        return dependencies, answers, root / 'state/index.sqlite'

    def check(self, root, dependencies, answers, index):
        from obs.pilots import index_cutover
        before = hashlib.sha256(index.read_bytes()).hexdigest()
        files = sorted(root.rglob('*'))
        connect = sqlite3.connect
        def readonly_or_memory(database, *args, **kwargs):
            self.assertIn(database, (':memory:', index.as_uri() + '?mode=ro&immutable=1'))
            return connect(database, *args, **kwargs)
        try:
            with patch.object(sqlite3, 'connect', side_effect=readonly_or_memory):
                return index_cutover._task_snapshot(dependencies, answers, index)
        finally:
            self.assertEqual(hashlib.sha256(index.read_bytes()).hexdigest(), before)
            self.assertEqual(sorted(root.rglob('*')), files)

    def test_completed_pipeline_aliases_dedupe_and_live_prefix_eligibility(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            data = self.fixture(root)
            # Both actual supported request forms must agree on overlapping inputs.
            bulk = json.loads(data[1][-1]['stdout'])
            old = next(row for row in bulk['results'] if row['input'] == 'old')
            old = {**old, 'records': '/private/records/new',
                   'entry': {'records': '/private/records/new',
                             'config': '/private/records/new/tasks/.config.toml'}}
            data[1].append({'program': 'tasks', 'argv': ['resolve', '--json', 'old'], 'stdin': '',
                            'stdout': json.dumps({'results': [old], 'warnings': []}),
                            'stderr': '', 'status': 0})
            self.assertEqual(self.check(root, *data)['warm_records'], 1)
            with closing(sqlite3.connect(data[2])) as conn:
                self.assertEqual(conn.execute('SELECT indexed_at_ms FROM task_records').fetchall(), [(7,)])

    def test_corrupt_canonical_references_and_matching_cache_still_refuse(self):
        for mutation in ('mention', 'concerns', 'matching-cache', 'record', 'orphan'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                dependencies, answers, index = self.fixture(root)
                with closing(sqlite3.connect(index)) as conn, conn:
                    if mutation in ('mention', 'matching-cache'):
                        conn.execute("UPDATE task_mentions SET mentioned='wrong-000001' WHERE mentioned='new-000001'")
                    if mutation in ('concerns', 'matching-cache'):
                        conn.execute("UPDATE task_events SET detail=json_set(detail,'$.concerns','wrong-000001') WHERE kind='concerns'")
                    if mutation == 'matching-cache':
                        conn.execute("UPDATE names SET result=json_set(result,'$.prefix','wrong') WHERE input='old'")
                    elif mutation == 'record':
                        conn.execute("UPDATE task_records SET spec='unrelated-spec'")
                    elif mutation == 'orphan':
                        conn.execute("INSERT INTO task_mentions VALUES('zz-000099','new-000001','body')")
                with self.assertRaisesRegex(ValueError, 'warm task'):
                    self.check(root, dependencies, answers, index)

    def test_missing_and_conflicting_frozen_namespace_facts_refuse(self):
        for mutation in ('missing', 'conflicting', 'conflicting-json',
                         'conflicting-status', 'conflicting-root', 'unsupported'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                dependencies, answers, index = self.fixture(root)
                if mutation == 'missing':
                    answers = answers[:-1]
                else:
                    row = {**answers[-1], 'stdin': 'old\n', 'stdout': json.dumps({'warnings': [],
                        'results': [{'input': 'old', 'kind': 'prefix', 'status': 'resolved',
                                     'prefix': 'wrong', 'root': '/d/wrong'}]})}
                    answers = [*answers, row]
                    if mutation == 'conflicting-json':
                        row['argv'], row['stdin'] = ['resolve', '--json', 'old'], ''
                    elif mutation == 'unsupported':
                        row['argv'], row['stdin'] = ['resolve', '--other', 'old'], ''
                    elif mutation in ('conflicting-status', 'conflicting-root'):
                        original = next(item for item in json.loads(answers[-2]['stdout'])['results']
                                        if item['input'] == 'old')
                        field, value = ('status', 'unregistered') if mutation == 'conflicting-status' else (
                            'root', '/d/wrong')
                        row['stdout'] = json.dumps({'results': [{**original, field: value}], 'warnings': []})
                        row['argv'], row['stdin'] = ['resolve', '--json', 'old'], ''
                with self.assertRaisesRegex(ValueError, 'frozen namespace'):
                    self.check(root, dependencies, answers, index)


def missing_commits(root, revisions):
    """The revisions the Git checkout at `root` does not hold. The public repository starts
    at a fresh root, so the older obs builds these tests export exist only in the
    maintainer's checkout of the earlier private history. Git's own failure (no
    repository, an unreadable one) raises: it is not missing history."""
    env = {'PATH': os.defpath, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    missing = []
    for revision in revisions:
        found = subprocess.run(['/usr/bin/git', '-C', str(root), 'rev-parse', '--verify', '--quiet',
                                revision + '^{commit}'], env=env, capture_output=True, timeout=30)
        if found.returncode == 1:
            missing.append(revision)
        elif found.returncode != 0:
            raise subprocess.CalledProcessError(found.returncode, found.args, found.stdout, found.stderr)
    return missing


class HistoryGuardTests(unittest.TestCase):
    def test_missing_commits_names_only_absent_revisions(self):
        root = Path(__file__).resolve().parents[2]
        env = {'PATH': os.defpath, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
        head = subprocess.run(['/usr/bin/git', '-C', str(root), 'rev-parse', 'HEAD'], env=env,
                              capture_output=True, text=True, check=True, timeout=30).stdout.strip()
        absent = '0' * 40
        self.assertEqual(missing_commits(root, (head, absent)), [absent])
        self.assertEqual(missing_commits(root, (head,)), [])

    def test_a_git_failure_raises_instead_of_reading_as_missing_history(self):
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaises(subprocess.CalledProcessError):
                missing_commits(Path(name), ('0' * 40,))


class PipelineTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[2]
    OLD = 'bc85fed9ab83fdfc8e9c447ba2a17fac61927c9e'
    # Old side = the merged OBS main at its own pin (amendment 1, Task 11's old side).
    BASELINE = '7a2804cec979543182b402f2f97efd96c513f0bc'
    DECODER = tomllib.loads((ROOT / 'harness-evidence.toml').read_text())['commit']

    @classmethod
    def setUpClass(cls):
        missing = missing_commits(cls.ROOT, (cls.OLD, cls.BASELINE))
        if missing:
            raise unittest.SkipTest('the old builds need obs commits from before the public root, '
                                    'absent from this checkout: ' + ', '.join(missing))

    def export(self, root, revision, target):
        env = {'PATH': os.defpath, 'HOME': str(target.parent),
               'XDG_CONFIG_HOME': str(target.parent / 'config'),
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
        raw = subprocess.run(['/usr/bin/git', '-C', str(root), 'archive', revision, '--', '.',
                              ':(exclude)evals/context-exposure'],
                             env=env, capture_output=True, check=True, timeout=30).stdout
        target.mkdir()
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            archive.extractall(target, filter='data')

    def agy_capture(self, root, frozen, agy_root):
        """Two synthetic agy transcripts and their summaries side input, frozen at the declared root."""
        from obs import decoder
        from obs.pilots import _index_inputs
        from support.agy_store import build
        from support.index_facts import ROOT
        store = root / 'agy-source'
        with tempfile.TemporaryDirectory() as home:
            env = {'PATH': os.environ['PATH'], 'HOME': home, 'XDG_CONFIG_HOME': home + '/config',
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            capabilities = decoder.capabilities(env, ROOT)
        brain, paths, declaration = build(store, capabilities, Path('/w/alpha'))
        files = []
        for number, path in enumerate(paths):
            frozen_file = _index_inputs.capture_file(path, frozen / ('agy-' + str(number)))
            files.append({**frozen_file, 'path': agy_root + '/' + str(path.relative_to(brain)),
                          'identity': {'device': 1, 'inode': 10 + number}, 'mtime_ns': 1000000000,
                          'mode': 0o100600, 'path_facts': {}})
        side = _index_inputs.capture_sqlite(store / declaration['path'], frozen / 'agy-summaries')
        side['path'] = str(Path(agy_root).parent / declaration['path'])
        return files, side

    def fixture(self, root, *, archive=False, archive_harness='codex'):
        from obs.decoder import pinned_revision
        from obs.index import db
        from obs.harness import stores
        from harness.test_claude import fixture
        from support.index_facts import ROOT
        frozen = root / 'frozen'
        frozen.mkdir()
        def file(name, raw):
            path = frozen / name
            path.write_bytes(raw)
            return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}
        source_home = str(root / 'cutover-original-home')
        Path(source_home).mkdir()
        roots = [{'harness': key, 'path': str(value)}
                 for key, values in stores.store_roots({'HOME': source_home, 'PATH': hq_path()}).items() for value in values]
        claude = next(row['path'] for row in roots if row['harness'] == 'claude-code')
        lines = fixture()  # Unchanged pre-existing native fixture; no new native records.
        raw = ''.join(lines).encode()
        source = file('claude.jsonl', raw)
        logical = claude + '/p/session.jsonl'
        entries = [{'path': logical, 'blob': source['path'], 'sha256': source['sha256'],
                    'status': 'captured', 'identity': {'device': 1, 'inode': 1}, 'size': len(raw),
                    'mtime_ns': 1000000000, 'mode': 0o100600, 'complete_records': len(lines),
                    'path_facts': {'parent': None, 'subagent': False}}]
        # An unchanged Codex control from the pinned synthetic sample corpus.
        sample = next((ROOT / 'tests/fixtures/session-logs/home/.codex/sessions').rglob('*.jsonl'))
        codex_raw = sample.read_bytes()
        codex = file('codex.jsonl', codex_raw)
        codex_root = next(row['path'] for row in roots if row['harness'] == 'codex')
        controls = [{'path': codex_root + '/' + sample.name, 'blob': codex['path'],
                        'sha256': codex['sha256'], 'status': 'captured',
                        'harness': 'codex', 'provenance': 'synthetic-control',
                        'source': {'repository': str(ROOT), 'revision': self.OLD,
                                   'path': str(sample.relative_to(ROOT))},
                        'identity': {'device': 1, 'inode': 2}, 'size': len(codex_raw),
                        'mtime_ns': 1000000000, 'mode': 0o100600,
                        'complete_records': codex_raw.count(b'\n'), 'path_facts': {}}]
        agy_root = next(row['path'] for row in roots if row['harness'] == 'agy')
        agy_files, agy_side = self.agy_capture(root, frozen, agy_root)
        capture = file('capture.json', json.dumps({'schema': 'obs-index-pilot/1', 'complete': True,
                        'roots': [row for row in roots if row['path'] in (claude, codex_root, agy_root)],
                        'files': entries + [{key: value for key, value in controls[0].items()
                                            if key not in ('provenance', 'source')}] + agy_files,
                        'side_inputs': [agy_side]}).encode())
        task = json.loads((ROOT / 'tests/fixtures/session-logs/captures/tasks-show-zz-000021.json').read_text())
        registry_roots = {prefix: '/logical/' + prefix for prefix in ('zz', 'obs', 'tack')}
        registry = file('registry.toml', ('[projects]\n' + ''.join(
            key + ' = ' + json.dumps(value) + '\n' for key, value in registry_roots.items())).encode())
        answers = []
        def answer(program, argv, value, stdin='', status=0):
            answers.append({'program': program, 'argv': argv, 'stdin': stdin,
                            'stdout': value if isinstance(value, str) else json.dumps(value),
                            'stderr': '', 'status': status})
        statuses = [part for status in ('idea', 'todo', 'doing', 'blocked', 'shelved', 'done', 'dropped')
                    for part in ('--status', status)]
        answer('tasks', ['list', '--all-projects', *statuses], {'tasks': [task['task']], 'warnings': []})
        projects = [{'prefix': key, 'root': value, 'checkout': value, 'records': '/logical/records/' + key,
                     'kind': 'detached', 'reachable': True} for key, value in registry_roots.items()]
        answer('tasks', ['projects'], {'projects': projects, 'warnings': []})
        answer('tasks', ['-C', '/logical/zz', 'show', 'zz-000021'], task)
        for prefix, path in registry_roots.items():
            answer('git', ['-C', path, 'worktree', 'list', '--porcelain'], 'worktree ' + path + '\n\n')
            answer('tasks', ['list', '--json', '--project', prefix, *statuses],
                   {'tasks': [task['task']] if prefix == 'zz' else [], 'warnings': []})
        answer('git', ['rev-parse', '--show-toplevel'], '', status=128)
        def resolved(value):
            if value in registry_roots:
                return {'input': value, 'kind': 'prefix', 'status': 'resolved',
                        'prefix': value, 'root': registry_roots[value]}
            return {'input': value, 'kind': 'path', 'status': 'unregistered'}
        # These are normalized dependency fixtures, never a fallback for unknown requests.
        import itertools
        names = sorted({'zz', 'obs', 'tack', '/checkout', '/w/alpha', '/w/beta', '/w/gamma'})
        for size in range(1, len(names) + 1):
            for subset in itertools.combinations(names, size):
                answer('tasks', ['resolve', '--stdin'],
                       {'results': [resolved(value) for value in subset], 'warnings': []},
                       '\n'.join(subset) + '\n')
        answer('tasks', ['resolve', '--json', 'obs', 'tack'],
               {'results': [resolved('obs'), resolved('tack')], 'warnings': []})
        dependencies = {'registry': registry, 'registry_roots': registry_roots,
            'source_receipts': [{'repository': str(ROOT), 'revision': self.OLD,
                                 'before': self.OLD, 'after': self.OLD,
                                 'scope': 'unchanged captured synthetic task fixture and normalized read boundary'}],
            'answers': file('answers.json', json.dumps({'answers': answers}).encode()),
            'records': {'/logical/records/zz/tasks/zz-000021.md': None},
            'configs': {value + '/tasks/.config.toml': None for value in registry_roots.values()},
            'links': {value: '-' for value in registry_roots.values()},
            'removed': {value: False for value in registry_roots.values()},
            'resolved_paths': {value: value for value in registry_roots.values()},
            'tt': file('tt.jsonl', b''), 'judgments': file('judgments.jsonl', b'')}
        dependency_file = file('dependencies.json', json.dumps(dependencies).encode())
        state = root / 'initial'
        old, new = root / 'old-build', root / 'new-build'
        # The old build tests native Codex beside decoded Claude and Antigravity.
        self.export(ROOT, self.BASELINE, old)
        old_decoder = pinned_revision(old)
        old_cache = '.cache/harness-evidence/' + old_decoder
        shutil.copytree(ROOT / old_cache, old / old_cache, ignore=shutil.ignore_patterns('__pycache__'))
        subprocess.run([sys.executable, '-B', '-S', '-c',
            'from obs.index import db; from pathlib import Path; db.open_index(Path("initial")).close()'],
            env={'PATH': os.defpath, 'HOME': str(root), 'PYTHONPATH': str(old / 'src')},
            cwd=root, check=True, capture_output=True)
        initial = {'path': str(state / 'index.sqlite'),
                   'sha256': hashlib.sha256((state / 'index.sqlite').read_bytes()).hexdigest(),
                   'dependencies_sha256': dependency_file['sha256']}
        # Bind the actual working source under test, not an older feature commit.
        from support.git_fixture import GitFixture
        repo = GitFixture(new)
        shutil.copytree(ROOT / 'src', new / 'src', ignore=shutil.ignore_patterns('__pycache__'))
        pipeline_source = new / 'src/obs/collect/pipeline.py'
        pipeline_source.write_text(pipeline_source.read_text() + '''
_default_run_under_test = run

def run(*args, **kwargs):
    assert 'index_client' not in kwargs and 'discovered' not in kwargs, 'verifier bypassed default ownership'
    return _default_run_under_test(*args, **kwargs)
''')
        shutil.copytree(ROOT / 'vendor', new / 'vendor')
        (new / 'bin').mkdir()
        (new / 'tools').mkdir()
        for relative in ('bin/obs', 'metrics.toml', 'harness-evidence.toml', 'tools/palette.toml'):
            shutil.copyfile(ROOT / relative, new / relative)
        new_revision = repo.commit('test: freeze current candidate source', '2026-11-14T00:00:00Z')
        # Import-only source completeness check contains no outcome/index read.
        subprocess.run([sys.executable, '-B', '-S', '-c', 'import obs.cli'],
                       env={'PATH': os.defpath, 'HOME': str(new), 'PYTHONPATH': str(new / 'src'),
                            'XDG_CONFIG_HOME': str(new / 'config'), 'GIT_CONFIG_GLOBAL': '/dev/null',
                            'GIT_CONFIG_NOSYSTEM': '1'},
                       check=True, capture_output=True, timeout=10)
        cache = '.cache/harness-evidence/' + self.DECODER
        shutil.copytree(ROOT / cache, new / cache, ignore=shutil.ignore_patterns('__pycache__'))
        manifest = {'schema': 'obs-index-cutover/1', 'storage_root': str(root),
            'fixed': {'now_ms': 1792000000000, 'hostname': 'frozen-host', 'source_home': source_home},
            'builds': {'old': {'repository': str(ROOT), 'revision': self.BASELINE, 'route': 'decoder',
                               'decoder': {'revision': old_decoder, 'repository': 'unused-by-unit-seam'}},
                       'new': {'repository': str(new), 'revision': new_revision, 'route': 'decoder'}},
            'decoder': {'revision': self.DECODER, 'repository': 'unused-by-unit-seam'},
            'changed_harness': 'codex',
            'populations': {**{harness: {'provenance': 'real-capture', 'paths': [path]}
                               for harness, path in [('claude-code', logical), ('codex', controls[0]['path'])]},
                            'agy': {'provenance': 'real-capture', 'paths': sorted(row['path'] for row in agy_files),
                                    'side_inputs': [agy_side['path']]}},
            'roots': [{**row, 'population': 'capture' if row['path'] in (claude, codex_root, agy_root)
                      else 'absent'} for row in roots],
            'controls': [],
            'captures': [capture], 'dependencies': dependency_file, 'starting_index': initial,
            'trial': {'checkout': str(root / 'trial'), 'since': '2026-10-05',
                      'until': '2027-01-10', 'read_on': '2027-02-16'},
            'schedules': [{'name': 'full', 'steps': [{'capture': 0}]},
                          {'name': 'append', 'steps': [
                              {'capture': 0, 'cuts': {logical: len(''.join(lines[:5]).encode())}},
                              {'capture': 0, 'cuts': {logical: len(''.join(lines[:6]).encode()) + 20}},
                              {'capture': 0}]}]}
        if archive:
            captured = json.loads(Path(capture['path']).read_text())
            captured['files'][0 if archive_harness == 'claude-code' else 1]['archive_control'] = True
            Path(capture['path']).write_text(json.dumps(captured))
            capture['sha256'] = hashlib.sha256(Path(capture['path']).read_bytes()).hexdigest()
            manifest['archive_roots'] = [claude if archive_harness == 'claude-code' else codex_root]
            if archive_harness == 'codex':
                manifest['schedules'].append({'name': 'restart', 'steps': [
                    {'capture': 0},
                    {'capture': 0, 'cuts': {logical: len(''.join(lines[:5]).encode())}},
                    {'capture': 0},
                    {'capture': 0, 'cuts': {logical: len(''.join(lines[:5]).encode())}},
                    {'capture': 0}]})
        path = root / 'cutover-inputs.json'
        path.write_text(json.dumps(manifest))
        return path, old, new, manifest

    def warm_start(self, root, inputs, manifest, mutation=None):
        from obs.collect import pipeline
        from obs.work import join, task_records
        dependencies = json.loads(Path(manifest['dependencies']['path']).read_text())
        answers = json.loads(Path(dependencies['answers']['path']).read_text())['answers']
        show = json.loads(next(row['stdout'] for row in answers if 'show' in row['argv']))
        checkout = Path('/logical/zz')
        task = show['task']
        with closing(sqlite3.connect(root / 'initial/index.sqlite')) as conn, \
             patch.object(task_records, 'show', return_value=show), \
             patch.object(task_records, 'record_bytes', return_value=None):
            pipeline._index_record(conn, {}, 7, task['id'],
                [(checkout, join.epoch_ms(task['updated']), task)], checkout,
                {checkout: Path('/logical/records/zz')}, set(), False,
                {'held': 0, 'unchanged': 0, 'divergent': 0, 'reread': 0}, {})
            if mutation == 'warm-event':
                conn.execute('UPDATE task_events SET at_ms=at_ms+1')
            elif mutation == 'warm-record':
                conn.execute("UPDATE task_records SET spec='unrelated-spec'")
            elif mutation == 'warm-mention':
                conn.execute("INSERT INTO task_mentions VALUES('zz-000021','zz-000022','body')")
            conn.commit()
        manifest['starting_index']['sha256'] = hashlib.sha256(
            Path(manifest['starting_index']['path']).read_bytes()).hexdigest()
        inputs.write_text(json.dumps(manifest))

    def run_fixture(self, root, mutation=None, *, segmented=False, archive_harness='codex'):
        from obs.pilots import index_cutover
        inputs, old, new, manifest = self.fixture(root, archive=mutation in ('archive-restart', 'claude-archive'), archive_harness=archive_harness)
        if mutation == 'archive-restart':
            from support.dashboard_fixtures import add_file, add_session, add_turn
            with closing(sqlite3.connect(root / 'initial/index.sqlite')) as conn:
                for offset, harness in [(100, 'claude-code'), (200, 'codex')]:
                    for number in (1, 2):
                        sid = harness + '-historical-' + str(number)
                        add_file(conn, offset + number, harness, path='/historical/' + sid)
                        add_session(conn, offset + number, harness, sid, None, 1, 2, cwd='/checkout')
                        for response in range(number):
                            add_turn(conn, offset + number, harness, sid, 'shared-' + str(response), response, 1)
                conn.commit()
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                conn.execute('PRAGMA journal_mode=DELETE')
            manifest['starting_index']['sha256'] = hashlib.sha256(
                Path(manifest['starting_index']['path']).read_bytes()).hexdigest()
            inputs.write_text(json.dumps(manifest))
        if mutation and mutation.startswith('warm'):
            self.warm_start(root, inputs, manifest, mutation)
        if mutation == 'local-project':
            poisoned = root / 'poisoned-live-project/tasks'
            poisoned.mkdir(parents=True)
            (poisoned / '.config.toml').write_text('must never parse this live config')
            deps_path = Path(manifest['dependencies']['path'])
            deps = json.loads(deps_path.read_text())
            answers_path = Path(deps['answers']['path'])
            answers = json.loads(answers_path.read_text())
            row = next(row for row in answers['answers'] if row['program'] == 'git'
                       and row['argv'] == ['rev-parse', '--show-toplevel'])
            row.update(status=0, stdout=str(poisoned.parent) + '\n')
            answers_path.write_text(json.dumps(answers))
            deps['answers']['sha256'] = hashlib.sha256(answers_path.read_bytes()).hexdigest()
            deps_path.write_text(json.dumps(deps))
            manifest['dependencies']['sha256'] = hashlib.sha256(deps_path.read_bytes()).hexdigest()
            manifest['starting_index']['dependencies_sha256'] = manifest['dependencies']['sha256']
            inputs.write_text(json.dumps(manifest))
        if mutation == 'source':
            (new / 'bin/obs').write_text('changed source')
        if mutation == 'dependency':
            (root / 'frozen/registry.toml').write_text('changed dependency')
        actual_blind, actual_job, actual_snapshot = index_cutover._blind, index_cutover._job, _index_compare.snapshot
        trial_started = False
        def snapshot(path, **kwargs):
            self.assertFalse(trial_started, 'DB inspected after trial commands began')
            return actual_snapshot(path, **kwargs)
        def job(value, path, **kwargs):
            try:
                result = actual_job(value, path, **kwargs)
            except ValueError as error:
                log = path.with_suffix('.stderr.log')
                raise AssertionError(str(error) + ' (worker log: ' + str(log) + ')\n'
                                     + log.read_text()) from error
            changes = {'derived': "UPDATE outcome_derivations SET counts='{}'",
                       'presence': 'UPDATE field_presence SET present=present+1 WHERE rowid=(SELECT MIN(rowid) FROM field_presence)',
                       'descriptor': 'UPDATE files SET mtime_ns=mtime_ns+1'}
            if (mutation in changes and value['mode'] == 'pipeline'
                    and value['side'] == 'new' and '/full/' in value['state']):
                with closing(sqlite3.connect(Path(value['state']) / 'index.sqlite')) as conn, conn:
                    conn.execute(changes[mutation])
            if (mutation == 'answers-after-prepare' and value['mode'] == 'pipeline'
                    and value['side'] == 'old' and '/full/' in value['state']):
                answers = root / 'frozen/answers.json'
                answers.write_bytes(answers.read_bytes() + b' ')
            if mutation == 'archive-restart' and value['mode'] == 'pipeline':
                with closing(sqlite3.connect(Path(value['state']) / 'index.sqlite')) as conn:
                    self.assertEqual(conn.execute("SELECT DISTINCT missing_since_ms FROM files WHERE path LIKE '/historical/%'").fetchall(), [(1792000000000,)])
                    self.assertEqual(conn.execute("SELECT harness,superseded_by FROM sessions WHERE session_id LIKE '%-historical-1' ORDER BY harness").fetchall(),
                                     [('claude-code', 'claude-code-historical-2'), ('codex', 'codex-historical-2')])
            if mutation == 'warm-valid' and value['mode'] == 'pipeline':
                with closing(sqlite3.connect(Path(value['state']) / 'index.sqlite')) as conn:
                    self.assertEqual(conn.execute('SELECT indexed_at_ms FROM task_records').fetchall(), [(7,)])
            return result
        def blind(command, **kwargs):
            nonlocal trial_started
            self.assertNotEqual(mutation, 'answers-after-prepare',
                                'canonical dependency change reached a blind producer')
            trial_started = True
            target = command[-1]
            if command[-2:] == ['census', 'flow-trial-1']:
                # Actual flows source is a separate local integration, never a fallback.
                command = [sys.executable, '-c', 'print("opaque census fixture")']
            result = actual_blind(command, **kwargs)
            if str(target).endswith('new-cli.job.json'):
                if mutation == 'digest':
                    result['digest'] = '0' * 64
                elif mutation in ('producer_status', 'hash_status'):
                    result[mutation] = 7
            return result
        with patch.object(index_cutover, '_decoder_source', return_value='fixture-package-bound'), \
             patch.object(index_cutover, '_trial_source', return_value={
                 'since': '2026-10-05', 'until': '2027-01-10', 'read_on': '2027-02-16'}), \
             patch.object(index_cutover, '_job', side_effect=job), \
             patch.object(index_cutover, '_blind', side_effect=blind), \
             patch.object(_index_compare, 'snapshot', side_effect=snapshot):
            kwargs = dict(old_checkout=old, new_checkout=new, decoder_revision=self.DECODER,
                          now_ms=manifest['fixed']['now_ms'], hostname='frozen-host')
            if not segmented:
                return index_cutover.run(inputs, root / 'result', **kwargs)
            for number, job_id in enumerate(('old/full', 'old/append', 'new/full', 'new/append')):
                partial = index_cutover.run(inputs, root / 'result', resume=number > 0, jobs=[job_id], **kwargs)
                self.assertEqual(partial['status'], 'incomplete')
                self.assertFalse(partial['ok'])
                self.assertEqual(len(partial['completed_jobs']), number + 1)
            result = index_cutover.run(inputs, root / 'result', resume=True, jobs=['verify'], **kwargs)
            with self.assertRaisesRegex(ValueError, 'already started'):
                index_cutover.run(inputs, root / 'result', resume=True, jobs=['verify'], **kwargs)
            return result

    def test_completed_jobs_resume_into_actual_blind_verification(self):
        with tempfile.TemporaryDirectory() as name:
            result = self.run_fixture(Path(name), segmented=True)
            self.assertTrue(result['ok'])
            self.assertEqual(result['status'], 'qualified')
            self.assertEqual(result['replays']['append']['codex'], {'old_equal': True, 'new_equal': True})
            self.assertEqual(result['replays']['append']['agy'], {'old_equal': True, 'new_equal': True})

    def test_old_reader_refuses_new_schema(self):
        from obs.index import db
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            old = root / 'old'; self.export(self.ROOT, self.OLD, old)
            conn = db.open_index(root / 'state'); conn.close()
            env = {'PATH': os.defpath, 'HOME': str(root), 'PYTHONPATH': str(old / 'src'),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            result = subprocess.run([sys.executable, '-B', '-S', '-c',
                'from obs.index.db import open_index_readonly; open_index_readonly(__import__("pathlib").Path("state"))'],
                env=env, cwd=root, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'schema', result.stderr.lower())

    def test_actual_pipelines_and_cli_use_declared_clock_and_frozen_inputs(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            result = self.run_fixture(root)
            self.assertTrue(result['ok'], result)
            self.assertTrue(result['comparisons']['full']['equal'])
            self.assertTrue(result['comparisons']['append']['equal'])
            self.assertFalse(result['replays']['append']['old_full_equal'])
            self.assertFalse(result['replays']['append']['new_full_equal'])
            self.assertTrue(result['replays']['append']['historical_explanation_matches'])
            for side in ('old', 'new'):
                receipt = json.loads((root / 'result' / (side + '-cli.receipt.json')).read_text())
                self.assertEqual(receipt['clock']['now_ms'], 1792000000000)
                self.assertEqual(receipt['clock']['hostname'], 'frozen-host')
                # One time read is the worker preflight; the CLI must read it again.
                self.assertGreater(receipt['clock']['time_reads'], 1)
                self.assertGreater(receipt['clock']['host_reads'], 0)

    def baseline_evidence_version(self):
        """BASELINE's own `join.EVIDENCE_VERSION`, read from its Git object."""
        import re
        with tempfile.TemporaryDirectory() as home:
            env = {'PATH': os.defpath, 'HOME': home, 'XDG_CONFIG_HOME': home + '/config',
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            source = subprocess.run(['/usr/bin/git', '-C', str(self.ROOT), 'show',
                                     self.BASELINE + ':src/obs/work/join.py'],
                                    env=env, capture_output=True, check=True, timeout=30, text=True).stdout
        return int(re.search(r'^EVIDENCE_VERSION = (\d+)', source, re.MULTILINE).group(1))

    def test_warm_task_evidence_correspondence_and_preserved_indexed_time(self):
        from obs.work import join
        # A lower old evidence version re-reads the warm record by design: nothing to preserve.
        old, new = self.baseline_evidence_version(), join.EVIDENCE_VERSION
        if old != new:
            self.skipTest(f"warm preservation needs equal evidence versions: baseline {old}, current {new}")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            result = self.run_fixture(root, 'warm-valid')
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['identities']['task_snapshot']['warm_records'], 1)
            with closing(sqlite3.connect(root / 'initial/index.sqlite')) as conn:
                self.assertEqual(conn.execute('SELECT indexed_at_ms FROM task_records').fetchall(), [(7,)])
        for mutation in ('warm-event', 'warm-record', 'warm-mention'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                with self.assertRaisesRegex(ValueError, 'warm task'):
                    self.run_fixture(root, mutation)
                self.assertFalse((root / 'result').exists())

    def test_census_positive_local_project_is_refused_before_cloning(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with self.assertRaisesRegex(ValueError, 'no-project'):
                self.run_fixture(root, 'local-project')
            self.assertFalse((root / 'result').exists())
            self.assertEqual((root / 'poisoned-live-project/tasks/.config.toml').read_text(),
                             'must never parse this live config')

    def test_canonical_answers_changed_during_replay_fail_before_trial(self):
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaisesRegex(ValueError, 'frozen source/dependency changed'):
                self.run_fixture(Path(name), 'answers-after-prepare')

    def test_changed_rows_and_trial_statuses_prevent_certification(self):
        for mutation in ('derived', 'presence', 'descriptor', 'digest', 'producer_status', 'hash_status'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as name:
                result = self.run_fixture(Path(name), mutation)
                self.assertFalse(result['ok'])
                self.assertFalse(result['certifies_outcomes_or_trial'])
                self.assertEqual(result['wait_for_readout'], mutation == 'digest')
                if mutation in ('producer_status', 'hash_status'):
                    self.assertEqual(result['trial_status'], 'execution_failure')

    def test_archive_mark_missing_and_supersession_are_symmetric(self):
        with tempfile.TemporaryDirectory() as name:
            result = self.run_fixture(Path(name), 'archive-restart')
            self.assertTrue(result['ok'], result)
            # Each shrink reparses the prefix; the final append repeats its EOF flush.
            self.assertFalse(result['replays']['restart']['old_full_equal'])
            self.assertFalse(result['replays']['restart']['new_full_equal'])
            self.assertEqual(result['replays']['restart']['expected_flushes'], 1)
            self.assertTrue(result['replays']['restart']['historical_explanation_matches'])
            self.assertTrue(all(row['result']['postprocessing_runs'] == 2
                for side in result['runs'].values() for steps in side.values() for row in steps))

    def test_normalized_claude_archive_full_and_append_reach_verdict(self):
        with tempfile.TemporaryDirectory() as name:
            result = self.run_fixture(Path(name), 'claude-archive', archive_harness='claude-code')
            self.assertTrue(result['ok'], result)
            self.assertTrue(result['comparisons']['full']['equal'])
            self.assertTrue(result['comparisons']['append']['equal'])
            self.assertTrue(result['replays']['append']['historical_explanation_matches'])
            self.assertGreater(result['replays']['append']['expected_flushes'], 0)
            self.assertTrue(all(row['result']['postprocessing_runs'] == 2
                for side in result['runs'].values() for steps in side.values() for row in steps))

    def test_source_and_dependency_fail_before_any_writable_database(self):
        for mutation in ('source', 'dependency'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.run_fixture(root, mutation)
                self.assertFalse((root / 'result').exists())


class CodexReplayTests(unittest.TestCase):
    def databases(self, root, harness):
        from obs.index import db
        paths = []
        for side in ('old-full', 'old-replay', 'new-full', 'new-replay'):
            conn = db.open_index(root / side)
            with closing(conn):
                conn.execute("INSERT INTO files(harness,path,inode,size,mtime_ms,indexed_at_ms) VALUES(?,'/logical',1,0,0,1)", (harness,))
                conn.execute("INSERT INTO field_presence VALUES(1,?,'s','2026-01-01','applied:usage','input:x',?,1)",
                             (harness, 2 if side.endswith('replay') else 1))
            paths.append(root / side / 'index.sqlite')
        return paths

    def test_only_claude_can_use_traced_eof_vector(self):
        for harness, allowed in [('codex', False), ('claude-code', True)]:
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as name:
                diagnostic = _index_compare.historical(*self.databases(Path(name), harness))
                self.assertEqual(diagnostic['allowed'], allowed)

    def test_codex_replay_requires_full_equality(self):
        def compare(*paths):
            return _index_compare.harness_replay('codex', *paths)
        with tempfile.TemporaryDirectory() as name:
            paths = self.databases(Path(name), 'codex')
            result = compare(*paths)
            self.assertEqual(result, {'old_equal': False, 'new_equal': False})
        with tempfile.TemporaryDirectory() as name:
            paths = self.databases(Path(name), 'claude-code')
            self.assertEqual(compare(*paths), {'old_equal': True, 'new_equal': True})


class PopulationTests(unittest.TestCase):
    def test_real_codex_capture_is_required_for_codex_cutover(self):
        from obs.pilots import index_cutover
        validate = getattr(index_cutover, '_populations', None)
        self.assertTrue(callable(validate), 'missing captured population gate')
        harnesses = ('claude-code', 'codex', 'agy')
        roots = [{'harness': harness, 'path': '/' + harness} for harness in harnesses]
        captures = [{'roots': roots, 'side_inputs': [{'path': '/agy-facts'}], 'files': [
            {'path': '/' + harness + '/session', 'status': 'captured', 'size': 10}
            for harness in harnesses]}]
        manifest = {'changed_harness': 'codex', 'populations': {
            harness: {'provenance': 'real-capture', 'paths': ['/' + harness + '/session']}
            for harness in harnesses}}
        manifest['populations']['agy']['side_inputs'] = ['/agy-facts']
        self.assertEqual(validate(manifest, captures), manifest['populations'])
        captures[0]['files'].pop(1)
        with self.assertRaisesRegex(ValueError, 'real captured'):
            validate(manifest, captures)
        captures[0]['files'].append({'path': '/codex/session', 'status': 'captured', 'size': 10,
                                     'provenance': 'synthetic-control'})
        with self.assertRaisesRegex(ValueError, 'real captured'):
            validate(manifest, captures)


class ResumeTests(unittest.TestCase):
    def fixture(self, root, *, with_source=False):
        from obs.pilots import index_cutover, _index_inputs
        worker = root / 'tiny-worker.py'
        worker.write_text('''import json, pathlib, sys
job = json.loads(pathlib.Path(sys.argv[1]).read_text())
state = pathlib.Path(job['state'])
(state / 'index.sqlite').write_bytes(b'opaque completed database')
(state / 'flushes.json').write_text('{}')
pathlib.Path(job['receipt']).write_text(json.dumps({'status': 0, 'result': {'complete': True}}))
''')
        frozen = root / 'frozen'
        frozen.mkdir()
        initial, judgments = frozen / 'initial', frozen / 'judgments'
        initial.write_bytes(b'opaque initial database')
        judgments.write_bytes(b'')
        def descriptor(path):
            return {'path': str(path), 'sha256': _index_inputs.digest(path)}
        dependencies = {'judgments': descriptor(judgments)}
        manifest = {'fixed': {'source_home': '/original', 'now_ms': 1, 'hostname': 'test'},
                    'builds': {'old': {'route': 'decoder'}, 'new': {'route': 'decoder'}},
                    'starting_index': descriptor(initial), 'archive_roots': [],
                    'schedules': [{'name': 'full', 'steps': [{'capture': 0}]},
                                  {'name': 'append', 'steps': [{'capture': 0}, {'capture': 0}]}]}
        captures = [{'roots': [], 'files': []}]
        if with_source:
            source = frozen / 'source'
            source.write_bytes(b'first\nsecond\n')
            captures = [{'roots': [{'harness': 'codex', 'path': '/original/data'}], 'files': [{
                'path': '/original/data/session', 'blob': str(source), 'sha256': descriptor(source)['sha256'],
                'identity': {'device': 1, 'inode': 2}, 'size': 13, 'mtime_ns': 1000,
                'status': 'captured'}]}]
            manifest['schedules'] = [manifest['schedules'][0], *[
                {'name': name, 'steps': [{'capture': 0, 'cuts': {'/original/data/session': cut}},
                                        {'capture': 0}]}
                for name, cut in [('replay-a', 6), ('replay-b', 8)]]]
        identities = {'old': {'tree': 'old'}, 'new': {'tree': 'new'},
                      'decoder_sha256': 'decoder', 'inputs_sha256': 'inputs',
                      'dependencies_sha256': 'dependencies'}
        def validated(*args, **kwargs):
            return manifest, captures, dependencies, identities, Path(args[1])
        def environment(output, layout, deps):
            env = _index_inputs.environment(layout['home'])
            env['FROZEN_REFUSALS'] = str(output / 'refusals')
            return env, deps
        self.enterContext(patch.object(index_cutover, '_validate', side_effect=validated))
        self.enterContext(patch.object(index_cutover, '_environment', side_effect=environment))
        self.enterContext(patch.object(index_cutover, 'WORKER', worker))
        def run(**kwargs):
            return index_cutover.run(frozen / 'inputs', root / 'output', old_checkout=root / 'old',
                new_checkout=root / 'new', decoder_revision='d' * 40, now_ms=1, hostname='test', **kwargs)
        return run, identities, worker

    def test_completed_job_resume_requires_exact_inputs_and_output_hash(self):
        from obs.pilots import index_cutover
        import inspect
        self.assertIn('resume', inspect.signature(index_cutover.run).parameters)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            run, identities, _ = self.fixture(root)
            first = run(jobs=['old/full'])
            self.assertEqual(first['status'], 'incomplete')
            self.assertFalse(first['ok'])
            receipts = list((root / 'output/receipts').rglob('*.json'))
            self.assertEqual(len(receipts), 1)
            original = receipts[0].read_bytes()
            with patch.object(index_cutover, '_job', side_effect=AssertionError('completed worker rerun')):
                self.assertEqual(run(resume=True, jobs=['old/full'])['status'], 'incomplete')
            self.assertEqual(receipts[0].read_bytes(), original)
            with self.assertRaisesRegex(ValueError, 'declaration'):
                run(resume=True, jobs=['old/full'], worker_timeout=17999)
            with self.assertRaisesRegex(ValueError, 'required.*receipt'):
                run(resume=True, jobs=['verify'])
            identities['dependencies_sha256'] = 'changed'
            with self.assertRaisesRegex(ValueError, 'binding|inputs'):
                run(resume=True, jobs=['old/full'])
            identities['dependencies_sha256'] = 'dependencies'
            database = next((root / 'output/attempts').rglob('index.sqlite'))
            database.write_bytes(b'changed opaque database')
            with self.assertRaisesRegex(ValueError, 'receipt|output'):
                run(resume=True, jobs=['old/full'])
            self.assertEqual(receipts[0].read_bytes(), original)

    def test_receipt_summary_must_match_worker_evidence(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            run, _, _ = self.fixture(root)
            run(jobs=['old/full'])
            path = root / 'output/receipts/old/full.json'
            receipt = json.loads(path.read_text())
            receipt['results'][0]['result']['complete'] = False
            path.chmod(0o600)
            path.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError, 'worker evidence'):
                run(resume=True, jobs=['old/full'])

    def test_receipt_cannot_relabel_same_side_schedule_with_different_cuts(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            run, _, _ = self.fixture(root, with_source=True)
            run(jobs=['old/replay-a'])
            path = root / 'output/receipts/old/replay-a.json'
            receipt = json.loads(path.read_text())
            receipt['declaration']['schedule'] = next(row for row in
                receipt['declaration']['binding']['schedules'] if row['name'] == 'replay-b')
            (path.parent / 'replay-b.json').write_text(json.dumps(receipt))
            for jobs in (['old/replay-b'], ['new/full'], ['verify']):
                with self.subTest(jobs=jobs), self.assertRaisesRegex(ValueError, 'schedule|worker declaration'):
                    run(resume=True, jobs=jobs)

    def test_saved_worker_files_must_match_frozen_capture_and_cuts(self):
        from obs.pilots import index_cutover
        for field, value in [('size', 5), ('sha256', '0' * 64), ('path', '/other'),
                             ('captured_identity', {'device': 1, 'inode': 3}),
                             ('job_id', 'old/replay-b'), ('step_number', 1),
                             ('input_step', {'capture': 0, 'cuts': {'/original/data/session': 8}})]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                run, _, _ = self.fixture(root, with_source=True)
                run(jobs=['old/replay-a'])
                path = root / 'output/receipts/old/replay-a.json'
                receipt = json.loads(path.read_text())
                job_path = Path(receipt['steps'][0]['job']['path'])
                job = json.loads(job_path.read_text())
                self.assertEqual(job['files'][0]['size'], 6)
                if field in ('job_id', 'step_number', 'input_step'):
                    job[field] = value
                else:
                    job['files'][0][field] = value
                job_path.write_text(json.dumps(job))
                receipt['steps'][0]['job'] = index_cutover._descriptor(job_path)
                path.chmod(0o600)
                path.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(ValueError, 'inputs|worker declaration'):
                    run(resume=True, jobs=['old/replay-a'])

    def test_failed_and_partial_attempts_are_preserved_and_never_reused(self):
        from obs.pilots import index_cutover
        import inspect
        self.assertIn('resume', inspect.signature(index_cutover.run).parameters)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            run, _, worker = self.fixture(root)
            real_job = index_cutover._job
            def failed(job, path, **kwargs):
                Path(job['state'], 'partial').write_bytes(b'partial output')
                raise ValueError('injected worker failure')
            with patch.object(index_cutover, '_job', side_effect=failed):
                with self.assertRaisesRegex(ValueError, 'injected'):
                    run(jobs=['old/full'])
            self.assertEqual(list((root / 'output/receipts').rglob('*.json')), [])
            partial = next((root / 'output/attempts').rglob('partial'))
            self.assertEqual(run(resume=True, jobs=['old/full'])['status'], 'incomplete')
            self.assertEqual(partial.read_bytes(), b'partial output')
            self.assertEqual(len(list((root / 'output/attempts').rglob('index.sqlite'))), 2)

    def test_invalid_selection_or_timeout_does_not_launch_worker(self):
        from obs.pilots import index_cutover
        import inspect
        self.assertIn('jobs', inspect.signature(index_cutover.run).parameters)
        with tempfile.TemporaryDirectory() as name:
            run, _, _ = self.fixture(Path(name))
            for kwargs in ({'jobs': ['unknown']}, {'jobs': []}, {'worker_timeout': 0},
                           {'worker_timeout': 18001}, {'worker_timeout': True}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    run(**kwargs)
            self.assertFalse((Path(name) / 'output').exists())


class WorkerAdmissionTests(unittest.TestCase):
    def test_partial_cli_job_is_successful_without_qualification(self):
        import contextlib
        import runpy
        from obs.pilots import index_cutover
        entry = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/index_cutover_check.py'))
        def run(**kwargs):
            self.assertEqual(kwargs['jobs'], ['old/full', 'old/append'])
            self.assertTrue(kwargs['resume'])
            self.assertEqual(kwargs['worker_timeout'], 3)
            return {'status': 'incomplete', 'ok': False, 'certifies_outcomes_or_trial': False}
        arguments = ['index_cutover_check.py', '--inputs', 'input', '--output', 'output',
                     '--old-checkout', 'old', '--new-checkout', 'new', '--decoder-revision', 'd' * 40,
                     '--now-ms', '1', '--hostname', 'test', '--resume', '--worker-timeout', '3',
                     '--job', 'old/full', '--job', 'old/append']
        output = io.StringIO()
        with patch.object(sys, 'argv', arguments), patch.object(index_cutover, 'run', side_effect=run), \
             contextlib.redirect_stdout(output):
            self.assertEqual(entry['main'](), 0)
        self.assertFalse(json.loads(output.getvalue())['ok'])

    def test_cli_verify_and_worker_failures_are_nonzero(self):
        from obs.pilots import _index_inputs
        script = Path(__file__).resolve().parents[2] / 'scripts/index_cutover_check.py'
        base = ['--inputs', 'input', '--output', 'output', '--old-checkout', 'old',
                '--new-checkout', 'new', '--decoder-revision', 'd' * 40,
                '--now-ms', '1', '--hostname', 'test']
        cases = [(['--job', 'old/full'], 'incomplete', None, 0),
                 (['--job', 'verify'], 'incomplete', None, 1),
                 (['--job', 'verify'], 'qualified', None, 0),
                 ([], 'incomplete', None, 1),
                 ([], 'qualified', None, 0),
                 (['--job', 'verify'], 'failed', 'missing required receipt', 1),
                 (['--job', 'old/full'], 'failed', 'worker failed', 1)]
        with tempfile.TemporaryDirectory() as name:
            env = _index_inputs.environment(name)
            for selected, status, error, expected in cases:
                result = {'status': status, 'ok': status == 'qualified',
                          'certifies_outcomes_or_trial': status == 'qualified'}
                code = ('import runpy,sys\nentry=runpy.run_path(' + repr(str(script)) + ')\n'
                        'from obs.pilots import index_cutover\n'
                        'def run(**kwargs):\n ' + ('raise ValueError(' + repr(error) + ')' if error else
                                                   'return ' + repr(result)) + '\n'
                        'index_cutover.run=run\nsys.argv=' + repr([str(script), *base, *selected]) + '\n'
                        'raise SystemExit(entry["main"]())\n')
                with self.subTest(selected=selected, status=status, error=error):
                    done = subprocess.run([sys.executable, '-B', '-S', '-c', code], env=env,
                                          capture_output=True, text=True, timeout=10)
                    self.assertEqual(done.returncode, expected, done.stderr)
                    if not error:
                        self.assertEqual(json.loads(done.stdout), result)

    def test_worker_timeout_reaps_the_owned_process_without_a_receipt(self):
        from obs.pilots import index_cutover, _index_inputs
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            worker = root / 'worker.py'
            worker.write_text('import os,time,pathlib; pathlib.Path("pid").write_text(str(os.getpid())); time.sleep(60)')
            env = _index_inputs.environment(root)
            env['FROZEN_REFUSALS'] = str(root / 'refusals')
            job = {'env': env, 'mode': 'pipeline', 'receipt': str(root / 'receipt')}
            with patch.object(index_cutover, 'WORKER', worker), self.assertRaises(subprocess.TimeoutExpired):
                index_cutover._job(job, root / 'job.json', timeout=0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(int((root / 'pid').read_text()), 0)
            self.assertFalse((root / 'receipt').exists())

    def test_noninteger_success_is_not_a_completed_worker(self):
        from obs.pilots import index_cutover, _index_inputs
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            worker = root / 'worker.py'
            worker.write_text('import json,pathlib,sys; job=json.loads(pathlib.Path(sys.argv[1]).read_text()); '
                              'pathlib.Path(job["receipt"]).write_text(json.dumps({"status":False,"result":{"complete":True}}))')
            env = _index_inputs.environment(root)
            env['FROZEN_REFUSALS'] = str(root / 'refusals')
            with patch.object(index_cutover, 'WORKER', worker), self.assertRaisesRegex(ValueError, 'incomplete'):
                index_cutover._job({'env': env, 'mode': 'pipeline', 'receipt': str(root / 'receipt')}, root / 'job.json')

    def test_completed_receipt_cannot_relabel_another_worker(self):
        from obs.pilots import index_cutover
        from copy import deepcopy
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env = {'PATH': os.defpath, 'HOME': str(root), 'FROZEN_REFUSALS': str(root / 'refused')}
            state = root / 'attempts/new/full/1'
            state.mkdir(parents=True)
            database = state / 'index.sqlite'
            database.write_bytes(b'opaque')
            trace = state / 'flushes.json'
            trace.write_text('{}')
            common = {'env': env, 'now_ms': 1, 'hostname': 'test', 'roots': [],
                      'archives': [], 'decoder_revision': 'd' * 40, 'dependencies': {}}
            declaration = {'binding': {'checkouts': {'old': '/old', 'new': '/new'}},
                           'common': common, 'side': 'new', 'route': 'decoder',
                           'schedule': {'name': 'full', 'steps': [{'capture': 0}]}}
            jobfile, resultfile = state / 'step-0.job.json', state / 'step-0.receipt.json'
            result = {'status': 0, 'result': {'complete': True}}
            resultfile.write_text(json.dumps(result))
            jobfile.write_text(json.dumps({**common, 'side': 'old', 'route': 'decoder', 'checkout': '/old',
                'env': {**env, 'FROZEN_REFUSALS': str(state / 'provider-refusals.status')},
                'job_id': 'new/full', 'step_number': 0, 'input_step': {'capture': 0},
                'mode': 'pipeline', 'state': str(state), 'full': True, 'files': [],
                'trace': str(trace), 'receipt': str(resultfile)}))
            receipt = {'schema': 'obs-index-cutover-job/1', 'declaration': declaration,
                       'exit_status': 0, 'database': index_cutover._descriptor(database),
                       'trace': index_cutover._descriptor(trace), 'results': [result],
                       'steps': [{'job': index_cutover._descriptor(jobfile),
                                  'receipt': index_cutover._descriptor(resultfile)}]}
            path = root / 'receipts/new/full.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(receipt))
            with self.assertRaisesRegex(ValueError, 'worker declaration'):
                index_cutover._completed(path, deepcopy(declaration), [{'files': []}], {})


class ThreeHarnessControls(unittest.TestCase):
    def databases(self, root, harness, *, side_inputs=None):
        path = root / (harness + '.sqlite')
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("CREATE TABLE files(file_id INTEGER, path TEXT, harness TEXT, indexed_at_ms INTEGER,"
                               " extractors TEXT, parser_state TEXT, side_inputs TEXT);")
            conn.execute("INSERT INTO files VALUES(1,'logical',?,1,'pin','{}',?)", (harness, side_inputs))
        return path

    def test_codex_files_must_have_null_side_inputs_like_claude(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            _index_compare.snapshot(self.databases(root, 'agy', side_inputs='{"summaries":"x"}'))
            for harness in ('claude-code', 'codex'):
                with self.subTest(harness=harness):
                    path = self.databases(root, harness, side_inputs='{"summaries":"x"}')
                    with self.assertRaisesRegex(ValueError, 'Codex files.side_inputs must be NULL'):
                        _index_compare.snapshot(path)

    def test_agy_replay_requires_full_equality_on_both_sides(self):
        with tempfile.TemporaryDirectory() as name:
            paths = CodexReplayTests().databases(Path(name), 'agy')
            self.assertEqual(_index_compare.harness_replay('agy', *paths), {'old_equal': False, 'new_equal': False})
            with self.assertRaisesRegex(ValueError, 'Codex and agy'):
                _index_compare.harness_replay('claude-code', *paths)

    def test_three_declared_real_capture_populations_with_agy_side_inputs(self):
        from obs.pilots import index_cutover
        harnesses = ('claude-code', 'codex', 'agy')
        roots = [{'harness': harness, 'path': '/' + harness} for harness in harnesses]
        captures = [{'roots': roots, 'side_inputs': [{'path': '/agy-facts'}], 'files': [
            {'path': '/' + harness + '/session', 'status': 'captured', 'size': 10} for harness in harnesses]}]
        populations = {harness: {'provenance': 'real-capture', 'paths': ['/' + harness + '/session']}
                       for harness in harnesses}
        populations['agy']['side_inputs'] = ['/agy-facts']
        manifest = {'changed_harness': 'codex', 'populations': populations}
        self.assertEqual(index_cutover._populations(manifest, captures), populations)
        for change, message in [
                (lambda m, c: m['populations'].pop('agy'), 'unexpected captured harness population'),
                (lambda m, c: c[0]['files'].pop(), 'real captured population required for agy'),
                (lambda m, c: c[0].update(side_inputs=[]), 'agy side inputs'),
                (lambda m, c: m['populations']['agy'].update(side_inputs=['/other']), 'agy side inputs')]:
            with self.subTest(message=message):
                changed, copied = copy.deepcopy(manifest), copy.deepcopy(captures)
                change(changed, copied)
                with self.assertRaisesRegex(ValueError, message):
                    index_cutover._populations(changed, copied)

    def test_no_whole_index_preserved_fallback_for_decoder_old_routes(self):
        from obs.pilots import index_cutover
        exact = {'codex': {'old_equal': True, 'new_equal': True}, 'agy': {'old_equal': True, 'new_equal': True}}
        comparisons = {'full': {'equal': True}, 'append': {'equal': True}}
        replays = {'full': {**exact, 'historical_explanation_matches': True},
                   'append': {**exact, 'historical_explanation_matches': True}}
        self.assertTrue(index_cutover._certifies(comparisons, replays, {'census': True, 'outcomes': True}))
        for name, change in [
                ('preserved', lambda r: r['append'].update(historical_explanation_matches=False, preserved=True)),
                ('agy', lambda r: r['append']['agy'].update(new_equal=False)),
                ('codex', lambda r: r['append']['codex'].update(old_equal=False))]:
            with self.subTest(name=name):
                changed = copy.deepcopy(replays)
                change(changed)
                self.assertFalse(index_cutover._certifies(comparisons, changed, {'census': True, 'outcomes': True}))
        with self.assertRaisesRegex(ValueError, 'decoder route'):
            with patch.object(index_cutover, '_build_state', return_value={}):
                index_cutover._validate(*self.manifest_without_old_route())

    def manifest_without_old_route(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'inputs.json'
        path.write_text(json.dumps({'schema': 'obs-index-cutover/1', 'fixed': {'now_ms': 1, 'hostname': 'h'},
                                    'decoder': {'revision': 'a' * 40},
                                    'builds': {'old': {}, 'new': {'route': 'decoder'}},
                                    'trial': {'checkout': directory.name}}))
        return path, Path(directory.name) / 'out', directory.name, directory.name, 'a' * 40, 1, 'h'

    def test_index_window_keeps_its_cutover_api(self):
        import inspect
        from obs.pilots import index_cutover, index_window
        source = inspect.getsource(index_window)
        for name in ('_build_state', '_trial_source', '_blind', '_job', '_trial_verdict'):
            self.assertIn('cutover.' + name + '(', source)
            self.assertTrue(callable(getattr(index_cutover, name)), name)
