"""The real-window guards bind contents, blindness, reaping, and effective SQLite side facts."""
from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from obs import decoder
from obs.commands import _index_cutover_worker as worker_module
from obs.harness import stores
from obs.index import db
from obs.pilots import _index_inputs as inputs
from obs.pilots import _window_support as support
from obs.pilots import index_window as window
from obs.work import task_records
from support.agy_store import build
from support.git_fixture import GitFixture

ROOT = Path(__file__).resolve().parents[2]


class WindowGuards(unittest.TestCase):
    def test_window_copies_satisfy_the_index_writers_private_permissions(self):
        from obs.state import private
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            live = root / 'live'; live.mkdir(mode=0o700)
            with sqlite3.connect(live / 'index.sqlite') as conn:
                conn.execute('CREATE TABLE outcome_derivations (derived_at_ms INTEGER)')
                conn.execute('INSERT INTO outcome_derivations VALUES (1234)')
                conn.execute(f'PRAGMA user_version = {db.CURRENT_SCHEMA}')
            conn.close()
            (live / 'index.sqlite').chmod(0o600)
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'storage_root': str(root), 'hostname': 'fixture',
                'builds': {side: {'checkout': str(ROOT)} for side in ('old', 'new')},
                'trial': {'checkout': str(ROOT)}}))
            evidence = {'producer_status': 0, 'hash_status': 0, 'provider_status': 0,
                        'digest': 'a' * 64}
            def job(value, path, **kwargs):
                state = Path(value['state'])
                private(state.stat(), 0o700)
                private((state / 'index.sqlite').stat(), 0o600)
                return evidence
            with patch.object(support, '_build_state', return_value={}), \
                 patch.object(support, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                 patch.object(support, '_blind', return_value=evidence), \
                 patch.object(support, '_job', side_effect=job), \
                 patch.object(window, 'observe_stores', return_value={'sha256': 'S', 'newest_mtime_ns': 0}), \
                 patch.object(window, 'observe_inputs', return_value={'sha256': 'R'}), \
                 patch.object(window, 'regular_index_ready', return_value=True):
                result = window.run(manifest, root / 'output', live, {}, wait_minutes=0)
            self.assertEqual(result['status'], 'equal')
            for removed in ('B.sqlite', 'B.sqlite-wal', 'B.sqlite-shm', 'baseline', 'null', 'new'):
                self.assertFalse((root / 'output' / removed).exists(), removed)
            self.assertTrue((root / 'output' / 'result.json').is_file())

    def test_window_retains_side_copies_only_on_unequal_or_when_requested(self):
        good = {'producer_status': 0, 'hash_status': 0, 'provider_status': 0, 'digest': 'a' * 64}
        other = {**good, 'digest': 'b' * 64}
        for label, differs, keep, expect_copies in (('unequal', 'new-cli.job.json', False, True),
                                                    ('equal_keep', None, True, True)):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                live = root / 'live'; live.mkdir(mode=0o700)
                with sqlite3.connect(live / 'index.sqlite') as conn:
                    conn.execute('CREATE TABLE outcome_derivations (derived_at_ms INTEGER)')
                    conn.execute('INSERT INTO outcome_derivations VALUES (1234)')
                    conn.execute(f'PRAGMA user_version = {db.CURRENT_SCHEMA}')
                conn.close()
                manifest = root / 'manifest.json'
                manifest.write_text(json.dumps({'storage_root': str(root), 'hostname': 'fixture',
                    'builds': {side: {'checkout': str(ROOT)} for side in ('old', 'new')},
                    'trial': {'checkout': str(ROOT)}}))
                def job(value, path, **kwargs):
                    if Path(path).name.endswith('-update.job.json'):
                        return {'status': 0}
                    return other if Path(path).name == differs else good
                with patch.object(support, '_build_state', return_value={}), \
                     patch.object(support, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(support, '_blind', return_value=good), \
                     patch.object(support, '_job', side_effect=job), \
                     patch.object(window, 'observe_stores', return_value={'sha256': 'S', 'newest_mtime_ns': 0}), \
                     patch.object(window, 'observe_inputs', return_value={'sha256': 'R'}), \
                     patch.object(window, 'regular_index_ready', return_value=True):
                    window.run(manifest, root / 'output', live, {}, wait_minutes=0, keep_copies=keep)
                self.assertFalse((root / 'output' / 'B.sqlite').exists())
                for side in ('baseline', 'null', 'new'):
                    self.assertEqual((root / 'output' / side / 'index.sqlite').is_file(), expect_copies)

    def test_already_modified_record_changes_identity_without_status_change(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); checkout = root / 'checkout'
            git = GitFixture(checkout)
            records = checkout / 'tasks'; records.mkdir()
            record = records / 'a-000001.md'; record.write_text('first')
            git.commit('test: initial record', '2026-11-17T00:00:00Z')
            record.write_text('modified once')
            status = git.run('status', '--porcelain')
            cfg = root / 'cfg/tasks'; cfg.mkdir(parents=True)
            (cfg / 'projects.toml').write_text('[projects]\na = ' + json.dumps(str(checkout)))
            env = {'PATH': os.defpath, 'HOME': str(root), 'XDG_CONFIG_HOME': str(root / 'cfg'),
                   'TT_LOG': str(root / 'tt')}
            with patch.object(task_records, 'layouts', return_value={'a': (checkout, 'in-tree')}), \
                 patch.object(stores, 'worktrees', return_value={'a': [checkout]}):
                before = window.observe_inputs(env, root / 'state')
                record.write_text('modified twice')
                after = window.observe_inputs(env, root / 'state')
            self.assertEqual(git.run('status', '--porcelain'), status)
            self.assertNotEqual(before['sha256'], after['sha256'])
            self.assertFalse(window.window_equal({'sha256': 'same'}, before, {'sha256': 'same'}, after))

    def test_summary_fact_in_wal_changes_store_identity_without_transcript_change(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env = {'PATH': os.defpath, 'HOME': str(root),
                   'OBS_CLAUDE_PROJECTS': str(root / 'absent'),
                   'OBS_CODEX_SESSIONS': str(root / 'absent'),
                   'OBS_AGY_BRAIN': str(root / 'additional/brain')}
            brain, paths, side = build(root / 'additional', decoder.capabilities(env, ROOT), root)
            with sqlite3.connect(brain.parent / side['path']) as conn:
                conn.execute('PRAGMA journal_mode=WAL'); conn.execute('PRAGMA wal_autocheckpoint=0')
                before = window.observe_stores(env, ROOT)
                conn.execute(f'UPDATE "{side["table"]}" SET "{side["columns"][1]}" = ?', ('parent',))
                conn.commit()
                self.assertTrue(Path(str(brain.parent / side['path']) + '-wal').exists())
                after = window.observe_stores(env, ROOT)
                self.assertEqual(before['transcripts'], after['transcripts'])
                self.assertNotEqual(before['side_inputs'], after['side_inputs'])
                self.assertFalse(window.window_equal(before, {'sha256': 'same'}, after, {'sha256': 'same'}))
            conn.close()

    def test_old_build_must_read_the_index_before_the_wait_and_after_the_backup(self):
        evidence = {'producer_status': 0, 'hash_status': 0, 'provider_status': 0, 'digest': 'a' * 64}
        for version, refusal, observed in ((db.CURRENT_SCHEMA + 1, 'live index is at schema', False),
                                           (db.CURRENT_SCHEMA - 1, 'baseline copy is at schema', True)):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                live = root / 'live'; live.mkdir(mode=0o700)
                with sqlite3.connect(live / 'index.sqlite') as conn:
                    conn.execute('CREATE TABLE outcome_derivations (derived_at_ms INTEGER)')
                    conn.execute('INSERT INTO outcome_derivations VALUES (1234)')
                    conn.execute(f'PRAGMA user_version = {version}')
                conn.close()
                manifest = root / 'manifest.json'
                manifest.write_text(json.dumps({'storage_root': str(root), 'hostname': 'fixture',
                    'builds': {side: {'checkout': str(ROOT)} for side in ('old', 'new')},
                    'trial': {'checkout': str(ROOT)}}))
                with patch.object(support, '_build_state', return_value={}), \
                     patch.object(support, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(support, '_blind', return_value=evidence) as blind, \
                     patch.object(support, '_job', return_value=evidence) as job, \
                     patch.object(window, 'observe_stores', return_value={'sha256': 'S', 'newest_mtime_ns': 0}) as stores_seen, \
                     patch.object(window, 'observe_inputs', return_value={'sha256': 'R'}), \
                     patch.object(window, 'regular_index_ready', return_value=True) as waited:
                    with self.assertRaisesRegex(ValueError, refusal):
                        window.run(manifest, root / 'output', live, {}, wait_minutes=0)
                # A newer live index is refused before S and the wait; no producer ever runs.
                self.assertEqual((stores_seen.called, waited.called), (observed, observed))
                self.assertFalse(blind.called or job.called)
                self.assertFalse((root / 'output' / 'baseline').exists())

    def test_null_and_void_outcomes_through_the_whole_window(self):
        good = {'producer_status': 0, 'hash_status': 0, 'provider_status': 0, 'digest': 'a' * 64}
        other = {**good, 'digest': 'b' * 64}
        cases = (('null_unequal', False, 'null-cli.job.json', False),
                 ('null_equal', True, None, False),
                 ('void_inputs_changed', False, None, True))
        for status, null_only, differs, moved in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                live = root / 'live'; live.mkdir(mode=0o700)
                with sqlite3.connect(live / 'index.sqlite') as conn:
                    conn.execute('CREATE TABLE outcome_derivations (derived_at_ms INTEGER)')
                    conn.execute('INSERT INTO outcome_derivations VALUES (1234)')
                    conn.execute(f'PRAGMA user_version = {db.CURRENT_SCHEMA}')
                conn.close()
                manifest = root / 'manifest.json'
                manifest.write_text(json.dumps({'storage_root': str(root), 'hostname': 'fixture',
                    'builds': {side: {'checkout': str(ROOT)} for side in ('old', 'new')},
                    'trial': {'checkout': str(ROOT)}}))
                jobs = []
                def job(value, path, **kwargs):
                    jobs.append(Path(path).name)
                    if Path(path).name.endswith('-update.job.json'):
                        return {'status': 0}  # an index run's receipt carries no digest
                    return other if Path(path).name == differs else good
                seen = iter([{'sha256': 'S', 'newest_mtime_ns': 0},
                             {'sha256': 'S2' if moved else 'S', 'newest_mtime_ns': 0}])
                with patch.object(support, '_build_state', return_value={}), \
                     patch.object(support, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(support, '_blind', return_value=good), \
                     patch.object(support, '_job', side_effect=job), \
                     patch.object(window, 'observe_stores', side_effect=lambda *a: next(seen)), \
                     patch.object(window, 'observe_inputs', return_value={'sha256': 'R'}), \
                     patch.object(window, 'regular_index_ready', return_value=True):
                    result = window.run(manifest, root / 'output', live, {}, wait_minutes=0,
                                        null_only=null_only)
                self.assertEqual(result['status'], status)
                # The candidate runs only after an equal null check that was not the last step.
                self.assertEqual('new-update.job.json' in jobs, status == 'void_inputs_changed')
                saved = (root / 'output' / 'result.json').read_text()
                self.assertEqual(json.loads(saved)['status'], status)
                if moved:
                    # A changed window voids the run: no digest of it is kept.
                    self.assertFalse({'baseline', 'null', 'candidate'} & set(result))
                    self.assertNotIn('a' * 64, saved)

    def test_a_regular_run_covers_the_stores_only_when_it_started_after_their_newest_write(self):
        with tempfile.TemporaryDirectory() as name:
            state = Path(name)
            with sqlite3.connect(state / 'index.sqlite') as conn:
                conn.execute('CREATE TABLE index_runs (started_ms INTEGER, finished_ms INTEGER, complete INTEGER)')
                conn.executemany('INSERT INTO index_runs VALUES (?, ?, ?)',
                                 [(100, 200, 1), (500, 2000, 1), (2500, 3000, 0)])
            conn.close()
            self.assertEqual(window._last_run(state), 500)
            quiet = 'ActiveState=inactive\nResult=success\nExecMainStatus=0\n'
            with patch.object(subprocess, 'run',
                              return_value=subprocess.CompletedProcess([], 0, quiet, '')):
                # The run finished at 2000 but had started before a write at 1000.
                self.assertFalse(window.regular_index_ready(state, 1000 * 1_000_000, {}))
                self.assertTrue(window.regular_index_ready(state, 499 * 1_000_000, {}))

    def test_service_wait_refuses_unbounded_values_before_reading_inputs(self):
        for minutes in (float('nan'), float('inf'), -1):
            with self.subTest(minutes=minutes), self.assertRaisesRegex(ValueError, 'finite and nonnegative'):
                window.run(None, None, None, {}, wait_minutes=minutes)

    def test_regular_service_must_finish_before_a_covering_database_counts(self):
        env = {'PATH': os.defpath, 'HOME': '/fixture', 'XDG_RUNTIME_DIR': '/fixture/runtime'}
        with patch.object(window, '_last_run', return_value=2000), \
             patch.object(subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0,
                'ActiveState=activating\nResult=success\nExecMainStatus=0\n', '')
            self.assertFalse(window.regular_index_ready(Path('/fixture/state'), 1000000000, env))
            run.return_value.stdout = 'ActiveState=inactive\nResult=success\nExecMainStatus=0\n'
            self.assertTrue(window.regular_index_ready(Path('/fixture/state'), 1000000000, env))
            run.return_value.stdout = 'ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n'
            with self.assertRaisesRegex(ValueError, 'regular main index service failed'):
                window.regular_index_ready(Path('/fixture/state'), 1000000000, env)
            self.assertEqual(run.call_args.kwargs['env'], env)

    def test_fixed_clock_worker_updates_only_the_selected_scratch_index(self):
        from support.tasks_stubs import tasks_stub
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            fake = tasks_stub(root)
            env = {key: fake[key] for key in ('PATH', 'HOME', 'XDG_CONFIG_HOME', 'OBS_CLAUDE_PROJECTS',
                                              'OBS_CODEX_SESSIONS', 'OBS_AGY_BRAIN')}
            state = root / 'state'
            job = root / 'job.json'
            fixed = 1794910000000
            job.write_text(json.dumps({'checkout': str(ROOT), 'env': env, 'mode': 'live-index',
                'route': 'decoder', 'now_ms': fixed, 'hostname': 'frozen-host', 'state': str(state),
                'receipt': str(root / 'receipt.json')}))
            result = subprocess.run([sys.executable, '-B', '-S',
                str(support.WORKER), str(job)],
                env={'PATH': os.defpath, 'HOME': str(root)}, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with sqlite3.connect(state / 'index.sqlite') as conn:
                self.assertEqual(conn.execute('SELECT started_ms,finished_ms,complete FROM index_runs').fetchall(),
                                 [(fixed, fixed, 0)])  # The window pilot's harness population excludes Pi.
                self.assertEqual(conn.execute('SELECT derived_at_ms FROM outcome_derivations').fetchall(), [(fixed,)])
            conn.close()


class BlindPipeTests(unittest.TestCase):
    def test_trial_output_only_reaches_hasher(self):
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
                result = support._blind(command, env=env, cwd=root)
            self.assertEqual(result['digest'], hashlib.sha256(secret).hexdigest())
            self.assertEqual((result['producer_status'], result['hash_status']), (0, 0))
            self.assertEqual(list(root.iterdir()), [])
            self.assertNotIn('outcome values', json.dumps(result))
            failed = support._blind([sys.executable, '-c', 'raise SystemExit(7)'], env=env, cwd=root)
            self.assertEqual(failed['producer_status'], 7)
            self.assertFalse(support._trial_equal(result, failed))
            self.assertFalse(support._trial_equal(result, {**result, 'hash_status': 2}))
            self.assertFalse(support._trial_equal(result, {**result, 'digest': '0' * 64}))
            self.assertFalse(support._trial_equal(result, {**result, 'provider_status': 64}))

    def test_two_failed_empty_producers_are_execution_failure(self):
        with tempfile.TemporaryDirectory() as name:
            env = {'PATH': os.defpath, 'HOME': name}
            failed = [support._blind([sys.executable, '-c', 'raise SystemExit(7)'],
                                     env=env, cwd=name) for _ in range(2)]
            self.assertFalse(support._trial_equal(*failed))
            self.assertEqual(support._trial_verdict({'outcomes': dict(zip(('old', 'new'), failed))})['status'],
                             'execution_failure')

    def test_changed_frozen_dependency_and_source_fail(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'frozen'
            path.write_bytes(b'exact frozen bytes')
            descriptor = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            self.assertEqual(support._checked_file(descriptor), path)
            path.write_bytes(b'changed dependency')
            with self.assertRaisesRegex(ValueError, 'changed'):
                support._checked_file(descriptor)
            with self.assertRaises(ValueError):
                support._checked_file({**descriptor, 'sha256': 'not-a-digest'})

    def test_cli_job_exercises_real_launcher_and_streams_only_to_hasher(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            state = root / 'state'
            conn = db.open_index(state)
            conn.close()
            env = inputs.environment(root)
            direct = subprocess.run(
                [sys.executable, '-B', '-S', str(ROOT / 'bin/obs'),
                 '--json', '--state-dir', str(state),
                 'outcomes', 'report', '--since', '2026-11-01', '--until', '2026-11-30',
                 '--cohort', '--units'],
                env=env, capture_output=True, check=True, timeout=30)
            self.assertIn(b'"comparisons"', direct.stdout)
            receipt_path = root / 'cli.receipt.json'
            job = {'checkout': str(ROOT), 'env': env, 'mode': 'cli', 'route': 'decoder',
                   'state': str(state), 'now_ms': 1794910000000, 'hostname': 'frozen-host',
                   'since': '2026-11-01', 'until': '2026-11-30', 'receipt': str(receipt_path)}
            real_popen, real_read = subprocess.Popen, os.read
            producer_fds = set()
            def popen(argv, **kwargs):
                process = real_popen(argv, **kwargs)
                if len(argv) >= 4 and Path(argv[3]) == support.WORKER:
                    producer_fds.add(process.stdout.fileno())
                    process.stdout.read = lambda *args: self.fail('parent read cli launcher stdout')
                return process
            def read(fd, size):
                self.assertNotIn(fd, producer_fds, 'parent read cli launcher pipe')
                return real_read(fd, size)
            with patch.object(subprocess, 'Popen', side_effect=popen), \
                 patch.object(os, 'read', side_effect=read):
                result = support._job(job, root / 'cli.job.json', blind=True)
            self.assertEqual(len(producer_fds), 1)
            self.assertEqual(result['producer_status'], 0)
            self.assertEqual(result['hash_status'], 0)
            self.assertEqual(result['provider_status'], 0)
            self.assertEqual(result['digest'], hashlib.sha256(direct.stdout).hexdigest())
            self.assertNotIn('comparisons', json.dumps(result))
            receipt = json.loads(receipt_path.read_text())
            self.assertEqual(receipt['status'], 0)
            self.assertEqual(receipt['result']['entrypoint'], str(ROOT / 'bin/obs'))
            self.assertNotIn('comparisons', receipt_path.read_text())


class BuildSelectionTests(unittest.TestCase):
    def test_decoder_route_binds_each_checkout_to_its_own_pin(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            manifest = {'builds': {side: {'route': 'decoder', 'decoder': {'revision': pin}}
                        for side, pin in (('old', 'a' * 40), ('new', 'b' * 40))}}
            with patch.object(support, '_build_identity', return_value={'source': 'bound'}), \
                 patch.object(support, '_decoder_source', side_effect=lambda checkout, spec: spec['revision']) as decoded:
                for side in ('old', 'new'):
                    checkout = root / side; checkout.mkdir()
                    pin = manifest['builds'][side]['decoder']['revision']
                    (checkout / 'harness-evidence.toml').write_text('commit = ' + json.dumps(pin))
                    identity = support._build_state(checkout, manifest, side)
                    self.assertEqual(identity['decoder_sha256'], pin)
                    decoded.assert_called_with(checkout, manifest['builds'][side]['decoder'])
                (root / 'old/harness-evidence.toml').write_text('commit = ' + json.dumps('b' * 40))
                with self.assertRaisesRegex(ValueError, 'old pin'):
                    support._build_state(root / 'old', manifest, 'old')
            with self.assertRaisesRegex(ValueError, 'unknown build route'):
                support._build_route({'builds': {'old': {'route': 'guess'}}}, 'old')

    def test_source_binding_detects_modified_or_extra_files(self):
        with tempfile.TemporaryDirectory() as name:
            checkout = Path(name) / 'repo'
            git = GitFixture(checkout)
            (checkout / 'src').mkdir()
            (checkout / 'src/mod.py').write_text('x = 1\n')
            (checkout / 'harness-evidence.toml').write_text('commit = "0"\n')
            git.commit('test: minimal checkout', '2026-12-01T00:00:00Z')
            rev = git.run('rev-parse', 'HEAD').strip()
            spec = {'repository': str(checkout), 'revision': rev}
            bound = support._build_identity(checkout, spec)
            self.assertEqual(bound['revision'], rev)
            # Modified tracked file is refused.
            (checkout / 'src/mod.py').write_text('x = 2\n')
            with self.assertRaisesRegex(ValueError, 'changed'):
                support._build_identity(checkout, spec)
            (checkout / 'src/mod.py').write_text('x = 1\n')
            # Untracked file under bound prefix is refused.
            (checkout / 'src/extra.py').write_text('y = 1\n')
            with self.assertRaisesRegex(ValueError, 'inventory differs'):
                support._build_identity(checkout, spec)
            (checkout / 'src/extra.py').unlink()
            # Short revision is refused.
            with self.assertRaisesRegex(ValueError, 'full source revision'):
                support._source(checkout, {'repository': str(checkout), 'revision': rev[:12]}, ['src'])
            # Committed symlink (mode 120000) is refused as an unsupported frozen source entry.
            (checkout / 'src/link.py').symlink_to('mod.py')
            git.commit('test: add symlink', '2026-12-01T00:01:00Z')
            sym_rev = git.run('rev-parse', 'HEAD').strip()
            with self.assertRaisesRegex(ValueError, 'unsupported frozen source entry'):
                support._source(checkout, {'repository': str(checkout), 'revision': sym_rev}, ['src'])

    def test_decoder_source_verifies_hydrated_blobs_and_revision(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            hq = root / 'hq'
            git = GitFixture(hq)
            (hq / 'tools/harness_evidence').mkdir(parents=True)
            (hq / 'tools/harness_evidence/__init__.py').write_text('VERSION = 1\n')
            git.commit('test: minimal decoder', '2026-12-01T00:00:00Z')
            rev = git.run('rev-parse', 'HEAD').strip()
            checkout = root / 'obs'
            cached = checkout / '.cache/harness-evidence' / rev / 'harness_evidence'
            cached.mkdir(parents=True)
            (cached / '__init__.py').write_text('VERSION = 1\n')
            (cached / 'REVISION').write_text(rev + '\n')
            spec = {'repository': str(hq), 'revision': rev}
            digest = support._decoder_source(checkout, spec)
            self.assertEqual(len(digest), 64)
            # Modified hydrated file is refused.
            (cached / '__init__.py').write_text('VERSION = 2\n')
            with self.assertRaisesRegex(ValueError, 'changed'):
                support._decoder_source(checkout, spec)
            (cached / '__init__.py').write_text('VERSION = 1\n')
            # Wrong REVISION marker is refused.
            (cached / 'REVISION').write_text('0' * 40 + '\n')
            with self.assertRaisesRegex(ValueError, 'revision differs'):
                support._decoder_source(checkout, spec)
            (cached / 'REVISION').write_text(rev + '\n')
            # Unexpected extra file in cache is refused.
            (cached / 'extra.py').write_text('x = 1\n')
            with self.assertRaisesRegex(ValueError, 'inventory differs'):
                support._decoder_source(checkout, spec)

    def test_trial_source_validates_config_path_and_bounds(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            flows = root / 'flows'
            git = GitFixture(flows)
            (flows / 'bin').mkdir()
            (flows / 'evals/trials').mkdir(parents=True)
            (flows / 'bin/trial-arm').write_text(
                'import datetime as dt\n'
                'from types import SimpleNamespace\n'
                'def load_trials(directory): return [SimpleNamespace(id="flow-trial-1", '
                'enroll=(dt.date(2026, 11, 1),), close_by=dt.date(2026, 12, 1), '
                'read_on=dt.date(2027, 2, 6))]\n'
                'def find_trial(trials, name): return next(t for t in trials if t.id == name)\n')
            config = flows / 'evals/trials/flow-trial-1.md'
            config.write_text('id = "flow-trial-1"\n')
            git.commit('test: minimal trial source', '2026-12-01T00:00:00Z')
            rev = git.run('rev-parse', 'HEAD').strip()
            config_sha = inputs.digest(config)
            spec = {'checkout': str(flows), 'repository': str(flows), 'revision': rev,
                    'config': {'path': str(config), 'sha256': config_sha},
                    'since': '2026-11-01', 'until': '2026-12-01', 'read_on': '2027-02-06'}
            bound = support._trial_source(spec)
            self.assertEqual(bound['config_sha256'], config_sha)
            self.assertEqual((bound['since'], bound['until'], bound['read_on']),
                             ('2026-11-01', '2026-12-01', '2027-02-06'))
            # Config outside the selected checkout is refused.
            outside = root / 'outside.md'
            outside.write_text('id = "flow-trial-1"\n')
            with self.assertRaisesRegex(ValueError, 'outside selected source'):
                support._trial_source({**spec, 'config': {'path': str(outside), 'sha256': inputs.digest(outside)}})
            # Mismatched trial bounds are refused.
            with self.assertRaisesRegex(ValueError, 'bounds changed'):
                support._trial_source({**spec, 'read_on': '2027-03-01'})


class WindowSupportTests(unittest.TestCase):
    def wait_for(self, predicate, label):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.01)
        self.fail('timed out waiting for ' + label)

    def test_fixed_clock_reset_changes_only_matching_operational_row(self):
        loaded = runpy.run_path(str(support.WORKER))
        with tempfile.TemporaryDirectory() as name:
            state = Path(name) / 'state'
            conn = db.open_index(state)
            try:
                conn.execute('INSERT INTO index_runs VALUES (1,2,1)')
                conn.execute('INSERT INTO index_runs VALUES (3,NULL,0)')
                conn.execute("INSERT INTO outcome_derivations VALUES (999, '{}', '{}')")
                conn.commit()
                tables = [row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'index_runs' ORDER BY name")]
                before = {table: conn.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}
            finally:
                conn.close()
            self.assertEqual(loaded['_reset_run_log'](state, 3), [[3, None, 0]])
            with closing(sqlite3.connect(state / 'index.sqlite')) as conn:
                after = {table: conn.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}
                self.assertEqual(before, after)
                self.assertEqual(conn.execute('SELECT * FROM index_runs').fetchall(), [(1, 2, 1)])

    def test_blind_pipe_timeout_reaps_both_process_groups(self):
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
                support._blind(command, env=env, cwd=root, timeout=0.2)
            self.assertEqual(len(processes), 2)
            self.assertTrue(all(process.poll() is not None for process in processes))
            self.assertTrue(all(process.stdout.closed for process in processes))
            pid = int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_hasher_failure_and_late_spawn_fault_reap_the_producer(self):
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
                            support._blind(command, env=env, cwd=root)
                    else:
                        result = support._blind(command, env=env, cwd=root)
                        self.assertEqual(result['hash_status'], 9)
                        self.assertIsNone(result['digest'])
                        self.assertFalse(support._trial_equal(result, result))
                self.assertTrue(all(process.poll() is not None for process in processes))

    def test_output_path_cannot_open_live_or_source_database(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            storage = root / 'persistent'
            storage.mkdir()
            with self.assertRaisesRegex(ValueError, 'overlaps'):
                inputs.output_path(root / 'source', root, [root / 'source'])
            with self.assertRaisesRegex(ValueError, 'storage'):
                inputs.output_path(root / 'output' / 'db', storage, [])
            with self.assertRaisesRegex(ValueError, 'storage'):
                inputs.output_path(storage, storage, [])
            self.assertFalse((root / 'output').exists())

    def test_sqlite_snapshot_includes_committed_wal(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with sqlite3.connect(root / 'facts') as conn:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('CREATE TABLE fact(value)')
                conn.execute('INSERT INTO fact VALUES(1)')
                conn.commit()
                captured = inputs.capture_sqlite(root / 'facts', root / 'copy')
                self.assertEqual(captured['sha256'], inputs.digest(root / 'copy'))
                with sqlite3.connect(root / 'copy') as copied:
                    self.assertEqual(copied.execute('SELECT * FROM fact').fetchall(), [(1,)])
                copied.close()
                with self.assertRaisesRegex(ValueError, 'already exists'):
                    inputs.capture_sqlite(root / 'facts', root / 'copy')
            conn.close()

    def _assert_blind_interrupted(self, mode, signum):
        worker_script = '''import os,pathlib,signal,subprocess,sys,time
root = pathlib.Path(__file__).parent
def stopped(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    (root / 'stopping').write_text(str(signum))
    deadline = time.monotonic() + 5
    while not (root / 'release').exists() and time.monotonic() < deadline:
        time.sleep(.01)
    raise SystemExit(128 + signum)
signal.signal(signal.SIGTERM, stopped)
signal.signal(signal.SIGINT, stopped)
children = []
try:
    for separate in (False, True):
        child = subprocess.Popen([sys.executable,'-B','-S','-c','import time; time.sleep(60)'],
            env={'PATH':os.defpath,'HOME':str(root)},
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            start_new_session=separate)
        children.append(child)
        (root / ('descendant-' + str(int(separate)))).write_text(str(child.pid))
    (root / 'started').write_text(str(os.getpid()))
    time.sleep(60)
finally:
    for child in children:
        child.terminate()
        child.wait(timeout=5)
'''
        owner_script = '''import os,pathlib,signal,subprocess,sys,time
from obs.pilots import _window_support as support, _index_inputs as inputs
root, mode, signum = pathlib.Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
def stopped(num, frame):
    raise SystemExit(128 + num)
signal.signal(signal.SIGTERM, stopped)
signal.signal(signal.SIGINT, stopped)
original_popen = subprocess.Popen
def popen(*args, **kwargs):
    process = original_popen(*args, **kwargs)
    with (root / 'spawned').open('a') as handle:
        handle.write(str(process.pid) + '\\n')
    hasher = args[0] == ['/usr/bin/sha256sum']
    inject = ((mode == 'launch-producer' and not hasher)
              or (mode == 'launch-hasher' and hasher))
    if inject:
        os.kill(os.getpid(), signum)
    if inject or (mode == 'launch-hasher' and not hasher):
        deadline = time.monotonic() + 5
        while not (root / 'started').exists() and time.monotonic() < deadline:
            time.sleep(.01)
    blocked = next(line.split()[1] for line in pathlib.Path('/proc/' + str(process.pid) + '/status').read_text().splitlines()
                   if line.startswith('SigBlk:'))
    with (root / 'child-masks').open('a') as handle:
        handle.write(blocked + '\\n')
    return process
subprocess.Popen = popen
support._blind([sys.executable, '-B', '-S', str(root / 'worker.py')],
               env=inputs.environment(root), cwd=root)
'''
        expected_children = 1 if mode == 'launch-producer' else 2
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / 'worker.py').write_text(worker_script)
            (root / 'owner.py').write_text(owner_script)
            env = inputs.environment(root)
            env['PYTHONPATH'] = str(ROOT / 'src')
            # Adopt only our orphaned descendants on failure so even a broken owner is reaped.
            libc = ctypes.CDLL(None, use_errno=True)
            previous = ctypes.c_int()
            self.assertEqual(libc.prctl(37, ctypes.byref(previous), 0, 0, 0), 0)
            self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
            parent = subprocess.Popen(
                [sys.executable, '-B', '-S', str(root / 'owner.py'), str(root), mode, str(signum)],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
            pids = []
            try:
                self.wait_for(lambda: (root / 'started').exists(), 'worker and descendants')
                pids = [int(path.read_text()) for path in root.glob('descendant-*')]
                self.wait_for(lambda: (root / 'spawned').exists()
                              and len((root / 'spawned').read_text().splitlines()) == expected_children,
                              'owned child ids')
                pids += [int(value) for value in (root / 'spawned').read_text().splitlines()]
                if not mode.startswith('launch-'):
                    parent.send_signal(signum)
                self.wait_for(lambda: (root / 'stopping').exists() or parent.poll() is not None,
                              'termination handler')
                self.assertTrue((root / 'stopping').exists(), 'parent exited without stopping its worker')
                with self.assertRaises(subprocess.TimeoutExpired):
                    parent.wait(timeout=.1)
                # A second catchable stop must not interrupt cleanup while _cleanup blocks TERM/INT.
                parent.send_signal(signum)
                with self.assertRaises(subprocess.TimeoutExpired):
                    parent.wait(timeout=.1)
                (root / 'release').touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 128 + signum, stderr)
                self.assertEqual(stdout, b'')
                for pid in pids:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                masks = (root / 'child-masks').read_text().splitlines()
                self.assertEqual(len(masks), expected_children)
                for mask in masks:
                    self.assertEqual(
                        int(mask, 16) & ((1 << (signal.SIGTERM - 1)) | (1 << (signal.SIGINT - 1))),
                        0, 'launched child inherited blocked TERM/INT')
            finally:
                (root / 'release').touch()
                if (root / 'spawned').exists():
                    pids += [int(value) for value in (root / 'spawned').read_text().splitlines()]
                pids += [int(path.read_text()) for path in root.glob('descendant-*')]
                for pid in set([parent.pid, *pids]):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                parent.communicate(timeout=5)
                for pid in set(pids):
                    try:
                        os.waitpid(pid, 0)
                    except ChildProcessError:
                        pass
                self.assertEqual(libc.prctl(36, previous.value, 0, 0, 0), 0)

    def test_parent_term_reaps_blind_producer_hasher_and_descendants(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self._assert_blind_interrupted('blind', signum)

    def test_stop_during_blind_launch_reaps_producer_and_hasher(self):
        for mode in ('launch-producer', 'launch-hasher'):
            for signum in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(mode=mode, signum=signum):
                    self._assert_blind_interrupted(mode, signum)

    def test_worker_and_window_pilot_share_the_frozen_population(self):
        from obs.collect import pipeline
        from obs.harness import metadata
        self.assertEqual(worker_module.WINDOW_HARNESSES, ('claude-code', 'codex', 'agy'))
        self.assertEqual(worker_module.WINDOW_HARNESSES, window.WINDOW_HARNESSES)
        self.assertNotIn('pi', worker_module.WINDOW_HARNESSES)
        seen = {}
        def fake_run(state, env, harnesses, project, full, now_ms, **kwargs):
            seen['harnesses'] = tuple(harnesses)
            return {'tasks': {'failed': 0}, 'names': {'status': 'ok'}, 'outcomes': {}}
        with tempfile.TemporaryDirectory() as name:
            job = {'state': name, 'checkout': str(ROOT), 'now_ms': 1}
            with patch.object(metadata, 'declarations', return_value={}), \
                 patch.object(pipeline, 'run', side_effect=fake_run):
                result = worker_module._live_pipeline(job)
        self.assertTrue(result['complete'])
        self.assertEqual(seen['harnesses'], ('claude-code', 'codex', 'agy'))

    def test_job_rejects_retired_modes_and_unblind_cli(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            base = {'checkout': str(ROOT), 'env': inputs.environment(root),
                    'state': str(root / 'state'), 'receipt': str(root / 'receipt.json')}
            with self.assertRaisesRegex(ValueError, 'unknown'):
                support._job({**base, 'mode': 'pipeline'}, root / 'p.job.json')
            # Direct worker invocation also refuses retired pipeline mode.
            worker_job = root / 'worker-pipeline.job.json'
            worker_job.write_text(json.dumps({**base, 'mode': 'pipeline', 'now_ms': 1, 'hostname': 'h'}))
            direct = subprocess.run([sys.executable, '-B', '-S', str(support.WORKER), str(worker_job)],
                                    env=inputs.environment(root), capture_output=True, text=True, timeout=15)
            self.assertNotEqual(direct.returncode, 0)
            self.assertIn('unknown trial-window worker mode', direct.stderr)
            with self.assertRaisesRegex(ValueError, 'blind'):
                support._job({**base, 'mode': 'cli'}, root / 'c.job.json', blind=False)
            with self.assertRaisesRegex(ValueError, 'blind'):
                support._job({**base, 'mode': 'live-index'}, root / 'l.job.json', blind=True)
            # Worker failure and incomplete receipt both raise cleanly without frozen-provider lookups.
            failing = root / 'fail_worker.py'
            failing.write_text('raise SystemExit(3)\n')
            with patch.object(support, 'WORKER', failing), \
                 self.assertRaisesRegex(ValueError, 'status 3'):
                support._job({**base, 'mode': 'live-index'}, root / 'f.job.json')
            incomplete = root / 'incomplete_worker.py'
            incomplete.write_text(
                'import json, pathlib, sys\n'
                'job = json.loads(pathlib.Path(sys.argv[1]).read_text())\n'
                'pathlib.Path(job["receipt"]).write_text(json.dumps({"status": 0, "result": {"complete": False}}))\n')
            with patch.object(support, 'WORKER', incomplete), \
                 self.assertRaisesRegex(ValueError, 'incomplete'):
                support._job({**base, 'mode': 'live-index'}, root / 'i.job.json')


if __name__ == '__main__':
    unittest.main()
