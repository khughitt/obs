"""Explicit release gate: just test-one cleanup.test_retained_live with a producer binary."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.cleanup import _sources
from obs.cleanup import inventory

from support.retained_producer_fixtures import transfer_fixture, reconciled_fixture
PRODUCER = os.environ.get('TASKS_RETAINED_PRODUCER')


@unittest.skipUnless(PRODUCER, 'explicit producer binary required for release acceptance')
class ProducerAcceptance(unittest.TestCase):
    def collect(self, name):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fixture = (transfer_fixture if name == 'transfer' else reconciled_fixture)(root, Path(PRODUCER))
        env, repo = fixture['env'], fixture['checkout']
        before = subprocess.check_output(['git', '-C', str(repo), 'status', '--porcelain'], env=env)
        snapshot = _sources.collect(env, None, run=fixture['run'])
        self.assertEqual(subprocess.check_output(['git', '-C', str(repo), 'status', '--porcelain'], env=env), before)
        return snapshot, fixture['sender'], fixture['receiver']

    def test_actual_transfer_envelopes_and_checkpoint_have_exact_sources(self):
        snap, _, _ = self.collect('transfer')
        self.assertTrue(snap['tasks'], snap['diagnostics'])
        operations = [o for t in snap['tasks'].values() for o in t['evidence'].get('operations', [])]
        self.assertTrue(operations)
        self.assertTrue(all(o['basis_status'] == 'validated' for o in operations), operations)
        checkpoints = [c for t in snap['tasks'].values() for c in t['evidence']['checkpoints']]
        self.assertTrue(checkpoints)
        self.assertTrue(all(c.get('accounting_complete') for c in checkpoints), checkpoints)
        payload = inventory.build(snap)
        reasons = {r for row in payload['rows'] for r in row['reasons']}
        self.assertFalse(reasons & {'release_disposition_unknown', 'identity_release_unestablished'})

    def test_actual_reconciliation_preserves_unknown_custody_and_ends_reservation(self):
        snap, sender, receiver = self.collect('reconcile')
        self.assertEqual(set(snap['tasks']), {sender, receiver}, snap['diagnostics'])
        operations = [o for t in snap['tasks'].values() for o in t['evidence'].get('operations', [])]
        self.assertTrue(all(o['basis_status'] == 'validated' for o in operations), operations)
        terminal = [o for o in snap['tasks'][sender]['evidence']['operations']
                    if o['note']['phase'] == 'reconciled']
        self.assertEqual(len(terminal), 1, terminal)
        terminal, = terminal
        ready_bases = terminal['note']['outputs']['ready_bases']
        self.assertCountEqual([p['task'] for p in ready_bases], (sender, receiver))
        terminal_source = {
            'basis': terminal['proof_basis'],
            'ordinal': int(terminal['source'].rsplit(':', 1)[1]) + 1,
        }
        for task in (sender, receiver):
            with self.subTest(task=task):
                evidence = snap['tasks'][task]['evidence']
                ready = [o for o in evidence['operations'] if o['note']['phase'] == 'reconcile_ready']
                self.assertEqual(len(ready), 1, ready)
                self.assertEqual(ready[0]['reservation_status'], 'reconciled')
                self.assertEqual(ready[0]['reconciliation_proof'], terminal_source)
                state = {}
                for entry in evidence['retained']:
                    record = entry['record']
                    state[record['host'], record['kind'], record['path']] = record
                self.assertTrue(state)
                self.assertTrue(all(r['state'] == 'kept' and r['verification'] == 'unknown'
                                    for r in state.values()))
