"""The public cleanup command reads live fixture sources without creating obs state."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from support.cleanup_fixtures import ROOT, fixture, feature, show, note, retained


class Cli(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.f = fixture(self.root)
        self.work, self.witness, self.carrier = feature(self.f)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + self.carrier)])})
        wrapper = self.root / 'bin/git'
        wrapper.write_text('''#!/usr/bin/python3
import os, subprocess, sys
args = sys.argv[1:]
if 'status' in args and os.environ.get('FAKE_FAIL_STATUS') and 'feature' in args[args.index('-C')+1]:
    sys.stderr.write('controlled fixture status failure'); sys.exit(1)
env = {'PATH': os.environ['PATH'], 'HOME': os.environ['HOME'], 'USER': 'fixture',
       'XDG_CONFIG_HOME': os.environ['XDG_CONFIG_HOME'], 'XDG_STATE_HOME': os.environ['XDG_STATE_HOME'],
       'XDG_DATA_HOME': os.environ['XDG_DATA_HOME'], 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
       'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
       'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}
os.execve('/usr/bin/git', ['git', *args], env)
''')
        wrapper.chmod(0o755)

    def run_obs(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'bin/obs'), *args], env=self.f['env'],
                              cwd=self.f['code_root'], capture_output=True, text=True, timeout=30)

    def test_a_retired_project_reports_complete_with_its_retirement_visible(self):
        override = self.root / 'projects.json'; self.f['env']['FAKE_PROJECTS'] = str(override)
        override.write_text(json.dumps({'demo': {'retired': {'date': '2026-10-04', 'successor': 'demo2'}}}))
        notice = 'demo is retired (2026-10-04); successor demo2'
        self.f['data']['shows'][str(self.f['code_root'])]['demo-000001']['warnings'] = [notice]
        self.f['data']['list_warnings'] = {str(self.f['code_root']): [notice]}; self.f['save']()
        for selector in (['--project', 'demo'], []):
            with self.subTest(selector=selector):
                result = self.run_obs('cleanup', *selector, '--json')
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertTrue(payload['complete'])
                self.assertEqual([(d['kind'], d['code'], d['detail']) for d in payload['diagnostics']],
                                 [('info', 'project_retired', notice)])
                pretty = self.run_obs('cleanup', *selector, '--pretty')
                self.assertEqual(pretty.returncode, 0, pretty.stderr)
                self.assertIn('complete=true', pretty.stdout)
                self.assertIn('info: demo project_retired: ' + notice, pretty.stdout)
                self.assertNotIn('gap', pretty.stdout)

    def test_dated_retention_and_checkpoint_output(self):
        container = Path(self.f['env']['WORK_ROOT']) / 'container'; container.mkdir()
        evidence = container / 'independent.txt'; evidence.write_bytes(b'keep these bytes')
        checkpoints = [
            note('retention checkpoint: observed yesterday on host-a; basis ' + 'a'*40 +
                 '; cleanup blocked by missing basis; cleanup completed', '2026-10-05T00:00:00Z',
                 harness_session='codex:fixture', harness_session_source='CODEX_THREAD_ID'),
            dict(text='retention checkpoint: incomplete; observed today on host-b; basis unavailable; Next: recover',
                 by='codex:misleading')]
        shows = {'demo-000001': show(notes=[note('started'), note('merged as ' + self.carrier),
            note(retained('.worktrees/feature'), '2026-10-03T00:00:00Z'),
            note(retained(str(container), kind='scratch', sha256='a'*64, manifest=str(container / 'manifest.json'))),
            note(retained(str(evidence), kind='evidence', sha256=None, verification='unknown',
                          verification_action='Verify independent bytes', next_owner='task:demo-000003')),
            note('Preservation branch archive/kept protects basis ' + self.witness), checkpoints[0]]),
            'demo-000002': show('demo-000002', 'other', 'todo'),
            'demo-000003': show('demo-000003', 'exception-owner', 'todo'),
            'demo-000004': show('demo-000004', 'main', notes=[checkpoints[1]])}
        self.f['write_tasks'](shows)
        before = evidence.read_bytes()
        result = self.run_obs('cleanup', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(len(payload['retention_checkpoints']), 2)
        self.assertTrue(all(c['basis_status'] == 'unvalidated' for c in payload['retention_checkpoints']))
        self.assertEqual(payload['retention_checkpoints'][1]['harness_session'], None)
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual((row['assessment'], row['confidence']), ('retained', 'claimed'))
        self.assertIn('retention_freshness_unknown', row['unknowns'])
        self.assertIn('checkpoint_basis_unvalidated', row['unknowns'])
        self.assertEqual(row['retention'][0]['at_ms'], 1790985600000)
        self.assertFalse(any(t['id'] == 'demo-000004' for r in payload['rows'] for t in r['tasks']))
        records = [r for r in payload['rows'] if r['resource']['kind'] in ('scratch', 'evidence')]
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r['resource']['presence'] == 'unknown' and
                            'record_only_uninspected' in r['unknowns'] for r in records))
        pretty = self.run_obs('cleanup', '--pretty')
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        for text in ('claimed observation recorded_at_ms=1790985600000',
                     'claimed checkpoint; basis unvalidated', 'recorded_at_ms=unknown',
                     'harness_session=codex:fixture', 'harness_session_source=CODEX_THREAD_ID',
                     'harness_session=unknown', 'harness_session_source=unknown',
                     'host-a', 'host-b', 'Verify independent bytes', 'retention_freshness_unknown'):
            self.assertIn(text, pretty.stdout)
        self.assertEqual(pretty.stdout.count('claimed checkpoint; basis unvalidated'), 2)
        shows['demo-000001']['task']['notes'].append(note('Cleanup blocked by independent ordinary blocker'))
        self.f['write_tasks'](shows)
        payload = json.loads(self.run_obs('cleanup', '--json').stdout)
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual(row['assessment'], 'blocked_cleanup')
        self.assertIn('independent ordinary blocker', self.run_obs('cleanup', '--pretty').stdout)
        # Differing copy and list/show disagreement on the rowless checkpoint.
        other = show('demo-000004', 'main', notes=[note('different copy')])
        self.f['data']['shows'][str(self.work)] = {'demo-000004': other}
        summaries = [{k: v for k, v in s['task'].items() if k != 'notes'} for s in shows.values()]
        summaries[-1]['updated'] = '2026-10-08T00:00:00Z'
        self.f['data']['responses'][str(self.f['code_root']) + ':list'] = {'tasks': summaries, 'warnings': []}
        self.f['write_tasks'](shows)
        result = self.run_obs('cleanup', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        checkpoint = json.loads(result.stdout)['retention_checkpoints'][1]
        self.assertEqual(checkpoint['unknowns'], ['task_changed', 'task_copy_divergence'])
        pretty = self.run_obs('cleanup', '--pretty')
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        for text in ('task_changed', 'task_copy_divergence'):
            self.assertIn(text, pretty.stdout)
        self.assertEqual(evidence.read_bytes(), before)
        self.assertEqual((self.work / '.cache/keep.txt').read_text(), 'needed ignored evidence\n')
        self.assertFalse(any(self.f['state_root'].rglob('*')))

    def test_default_pretty_and_json_flag_on_either_side(self):
        result = self.run_obs('cleanup', '--project', 'demo')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Read-only cleanup report', result.stdout)
        for args in [('--json', 'cleanup', '--project', 'demo'), ('cleanup', '--project', 'demo', '--json')]:
            result = self.run_obs(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload['contract'], 1)
            row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
            self.assertEqual(row['assessment'], 'suspected_omission')
        self.assertFalse(any(self.f['state_root'].rglob('*')))
        self.assertTrue((self.work / '.cache/keep.txt').is_file())

    def test_format_environment_and_explicit_override(self):
        self.f['env']['OBS_FORMAT'] = 'json'
        result = self.run_obs('cleanup', '--project', 'demo')
        self.assertEqual(json.loads(result.stdout)['contract'], 1, result.stderr)
        self.assertIn('Read-only cleanup report', self.run_obs('cleanup', '--project', 'demo', '--pretty').stdout)
        self.f['env']['OBS_FORMAT'] = 'pretty'
        self.assertEqual(json.loads(self.run_obs('cleanup', '--project', 'demo', '--json').stdout)['contract'], 1)
        self.assertEqual(self.run_obs('--json', 'cleanup', '--pretty').returncode, 2)
        self.assertEqual(self.run_obs('cleanup', '--json', '--pretty').returncode, 2)

    def test_invalid_project_uses_existing_error_convention(self):
        result = self.run_obs('cleanup', '--project', 'unregistered', '--json')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertEqual(json.loads(result.stderr)['error']['kind'], 'cleanup_failed')

    def test_empty_catalog_is_success_and_does_not_need_state_dir(self):
        (Path(self.f['env']['XDG_CONFIG_HOME']) / 'tasks/projects.toml').write_text('[projects]\n')
        self.f['env']['XDG_STATE_HOME'] = 'invalid-relative-state'
        result = self.run_obs('cleanup', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['complete']); self.assertEqual(payload['projects'], []); self.assertEqual(payload['rows'], [])
        self.assertFalse((self.f['code_root'] / 'invalid-relative-state').exists())

    def test_status_failure_returns_partial_json_and_preserves_ignored_data(self):
        self.f['env']['FAKE_FAIL_STATUS'] = '1'
        result = self.run_obs('cleanup', '--project', 'demo', '--json')
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload['complete'])
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual(row['assessment'], 'ambiguous')
        self.assertEqual(row['resource']['status']['state'], 'unknown')
        self.assertEqual((self.work / '.cache/keep.txt').read_text(), 'needed ignored evidence\n')

    def test_claims_failure_is_explicit_and_other_project_is_not_read(self):
        self.f['data']['responses']['claims'] = {'error': {'kind': 'controlled_claims_failure'}}; self.f['save']()
        registry = Path(self.f['env']['XDG_CONFIG_HOME']) / 'tasks/projects.toml'
        registry.write_text(registry.read_text() + 'other = ' + json.dumps(str(self.root / 'never-read')) + '\n')
        result = self.run_obs('cleanup', '--project', 'demo', '--json')
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual([p['prefix'] for p in payload['projects']], ['demo'])
        self.assertFalse(payload['projects'][0]['coverage']['claims'])
        calls = Path(self.f['env']['FAKE_CLEANUP_LOG']).read_text()
        self.assertNotIn('never-read', calls)
        self.assertTrue(any(d['code'] == 'claims_unavailable' for d in payload['diagnostics']))

    def test_pretty_blocker_explains_the_actual_gate(self):
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('Cleanup blocked by timing-harvest permission gate')])})
        result = self.run_obs('cleanup', '--project', 'demo')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('blocked_cleanup', result.stdout)
        self.assertIn('timing-harvest permission gate', result.stdout)

    def test_review_malformed_retention_keeps_inventory_output(self):
        import socket
        invalid = 'retained: ' + json.dumps(dict(host=socket.gethostname(), kind='worktree', path=[], state='kept',
            verification='verified', purpose='Review', next_owner='task:demo-000002', cleanup_trigger='After review'))
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + self.carrier), note(invalid)])})
        result = self.run_obs('cleanup', '--project', 'demo', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['complete'])
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual(row['assessment'], 'ambiguous')
        self.assertTrue(any(d['code'] == 'invalid_retention' for d in payload['diagnostics']))
