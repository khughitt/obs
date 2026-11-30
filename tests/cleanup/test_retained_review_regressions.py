"""Producer-backed cross-project custody and exact-request validation."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.cleanup import inventory, _sources
from support.retained_producer_fixtures import transfer_fixture

BINARY = os.environ.get('TASKS_RETAINED_PRODUCER')


@unittest.skipUnless(BINARY, 'explicit producer binary required for release acceptance')
class ReviewCases(unittest.TestCase):
    def fixture(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return transfer_fixture(Path(tmp.name), Path(BINARY), **kwargs)

    def test_actual_cross_prefix_transfer(self):
        self.cross_prefix_transfer(False)

    def test_actual_cross_prefix_transfer_shared_records(self):
        self.cross_prefix_transfer(True)

    def cross_prefix_transfer(self, shared):
        f = self.fixture(cross_prefix=True, shared_records=shared)
        snap = _sources.collect(f['env'], None, run=f['run'])
        out = inventory.build(snap)
        released = [(row, r) for row in out['rows'] for r in row['retention']
                    if r['record']['state'] == 'released']
        self.assertEqual(len(released), 1)
        row, record = released[0]
        self.assertTrue(all(o['basis_status'] == 'validated'
                            for t in snap['tasks'].values()
                            for o in t['evidence'].get('operations', [])))
        self.assertNotIn('identity_release_unestablished', row['reasons'])
        self.assertEqual(row['resource']['presence'], 'unknown')
        self.assertIsNotNone(record['successor'],
                             'successful cross-prefix transfer must have receiver custody successor')

    def test_wrong_committed_request_digest(self):
        f = self.fixture()
        repo, sender = f['records'][0], f['sender']
        state = f['tasks'](f['checkout'], 'retained', 'state', sender)
        op = next(o['note'] for o in state['operations'] if o['note']['phase'] == 'sender_released')
        raw = repo / 'tasks' / f'{sender}.md'
        raw.write_text(raw.read_text().replace(op['request']['sha256'], '0' * 64))
        f['git'](repo, 'add', str(raw))
        f['git'](repo, 'commit', '-qm', 'test: simulate corrupted request locator')
        changed = subprocess.run([str(Path(BINARY).resolve()), '-C', str(f['checkout']),
                                  'retained', 'state', sender], env=f['env'],
                                 capture_output=True, text=True)
        snap = _sources.collect(f['env'], None, run=f['run'])
        affected = [o for o in snap['tasks'][sender]['evidence']['operations']
                    if o['note']['key'] == op['key']]
        self.assertNotEqual(changed.returncode, 0, 'bogus exact request digest must refuse trusted state')
        self.assertTrue(affected)
        self.assertTrue(all(o['basis_status'] == 'unvalidated' for o in affected))
