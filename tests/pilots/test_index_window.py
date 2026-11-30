"""The real-window guards bind contents and effective SQLite side facts."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from obs import decoder
from obs.index import db
from obs.pilots import index_window as window
from obs.work import task_records
from obs.harness import stores
from support.agy_store import build
from support.git_fixture import GitFixture

ROOT = Path(__file__).resolve().parents[2]


class WindowGuards(unittest.TestCase):
    def test_window_copies_satisfy_the_index_writers_private_permissions(self):
        from obs.pilots import index_cutover as cutover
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
            with patch.object(cutover, '_build_state', return_value={}), \
                 patch.object(cutover, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                 patch.object(cutover, '_blind', return_value=evidence), \
                 patch.object(cutover, '_job', side_effect=job), \
                 patch.object(window, 'observe_stores', return_value={'sha256': 'S', 'newest_mtime_ns': 0}), \
                 patch.object(window, 'observe_inputs', return_value={'sha256': 'R'}), \
                 patch.object(window, 'regular_index_ready', return_value=True):
                result = window.run(manifest, root / 'output', live, {}, wait_minutes=0)
            self.assertEqual(result['status'], 'equal')
            for removed in ('B.sqlite', 'B.sqlite-wal', 'B.sqlite-shm', 'baseline', 'null', 'new'):
                self.assertFalse((root / 'output' / removed).exists(), removed)
            self.assertTrue((root / 'output' / 'result.json').is_file())

    def test_window_retains_side_copies_only_on_unequal_or_when_requested(self):
        from obs.pilots import index_cutover as cutover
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
                with patch.object(cutover, '_build_state', return_value={}), \
                     patch.object(cutover, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(cutover, '_blind', return_value=good), \
                     patch.object(cutover, '_job', side_effect=job), \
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
        from obs.pilots import index_cutover as cutover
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
                with patch.object(cutover, '_build_state', return_value={}), \
                     patch.object(cutover, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(cutover, '_blind', return_value=evidence) as blind, \
                     patch.object(cutover, '_job', return_value=evidence) as job, \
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
        from obs.pilots import index_cutover as cutover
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
                with patch.object(cutover, '_build_state', return_value={}), \
                     patch.object(cutover, '_trial_source', return_value={'since': 'a', 'until': 'b'}), \
                     patch.object(cutover, '_blind', return_value=good), \
                     patch.object(cutover, '_job', side_effect=job), \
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
            import subprocess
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
        import subprocess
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
        import subprocess
        import sys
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
                str(ROOT / 'src/obs/commands/_index_cutover_worker.py'), str(job)],
                env={'PATH': os.defpath, 'HOME': str(root)}, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with sqlite3.connect(state / 'index.sqlite') as conn:
                self.assertEqual(conn.execute('SELECT started_ms,finished_ms,complete FROM index_runs').fetchall(),
                                 [(fixed, fixed, 0)])  # The frozen pilot's harness population excludes Pi.
                self.assertEqual(conn.execute('SELECT derived_at_ms FROM outcome_derivations').fetchall(), [(fixed,)])
            conn.close()
