"""The producer's immutable envelopes remain dated assertions, never byte inspection."""
import json
from pathlib import Path
import unittest
import tempfile
import copy

from obs.cleanup import _assertions
from obs.cleanup import _sources
from obs.cleanup import inventory
from obs.cleanup import _retained
from support.cleanup_fixtures import fixture, git, note, show

FIXTURES = Path(__file__).parents[2] / 'tests/fixtures/retained-synthetic'


class Envelopes(unittest.TestCase):
    def test_frozen_structural_vectors_and_full_string_patterns(self):
        cases = json.loads((Path(__file__).parents[1] / 'fixtures/retention-v1.json').read_text())
        for case in cases:
            with self.subTest(case=case['name']):
                try:
                    raw = json.loads(case['raw'], object_pairs_hook=_retained._unique)
                    ref = '../tests/fixtures/retention/' + case['kind'] + '.schema.json'
                    valid = _retained._matches(raw, {'$ref': ref})
                except ValueError:
                    valid = False
                self.assertEqual(valid, case['structural_valid'])

    def test_synthetic_operation_notes_are_explicit_closed_envelopes(self):
        fixture = json.loads((FIXTURES / 'transfer.json').read_text())
        parsed = _assertions.parse_notes(fixture['sender'])
        self.assertIn('operations', parsed)
        self.assertEqual([r['note']['phase'] for r in parsed['operations']],
                         ['intent', 'items_published', 'completed', 'intent', 'sender_released', 'completed'])
        self.assertTrue(all(r['valid'] for r in parsed['operations']))
        self.assertTrue(all(r['basis_status'] == 'unvalidated' for r in parsed['operations']))
        self.assertFalse(any(r.get('bytes_inspected') for r in parsed['operations']))

    def test_unknown_versions_duplicate_keys_and_nested_shapes_stay_unknown(self):
        fixture = json.loads((FIXTURES / 'transfer.json').read_text())
        text = next(n['text'] for n in fixture['receiver']['notes']
                    if n['text'].startswith('retention operation: ') and 'receiver_published' in n['text'])
        original = json.loads(text.split(': ', 1)[1])
        bad = []
        for version in (2, True, '1'):
            bad.append(json.dumps(dict(original, version=version)))
        bad.append(json.dumps(original)[:-1] + ',"version":1}')
        changed = json.loads(json.dumps(original))
        changed['outputs']['mapping'][0]['sender']['host'] = ''
        bad.append(json.dumps(changed))
        for raw in bad:
            with self.subTest(raw=raw[:100]):
                task = dict(fixture['receiver'], notes=[dict(text='retention operation: ' + raw)])
                parsed = _assertions.parse_notes(task)
                self.assertIn('operations', parsed)
                self.assertFalse(parsed['operations'][0]['valid'])
                self.assertEqual(parsed['operations'][0]['basis_status'], 'unvalidated')

    def test_reconciliation_is_explicit_and_preserves_unknown_custody(self):
        fixture = json.loads((FIXTURES / 'reconcile.json').read_text())
        sender = fixture['sender']
        parsed = _assertions.parse_notes(sender)
        self.assertIn('operations', parsed)
        self.assertEqual(parsed['operations'][-1]['note']['phase'], 'reconciled')
        kept = [r for r in parsed['retained'] if r['record']['state'] == 'kept']
        self.assertTrue(kept)
        self.assertEqual(kept[-1]['record']['verification'], 'unknown')


class PinnedSources(unittest.TestCase):
    def test_exact_query_binds_note_ordinal_and_preserves_unknown_on_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = fixture(Path(tmp))
            basis = dict(project='demo', layout='in-tree', records_subdir='.',
                         commit=git(f, 'rev-parse', 'HEAD'), task_path='tasks/demo-000001.md',
                         retained_ref='refs/heads/main')
            op = dict(version=1, key=dict(coordinator='demo-000001', operation_id='a' * 32),
                      phase='intent', request=dict(type='git', basis=basis, path='request.json', sha256='a' * 64),
                      input_bases=[dict(task='demo-000001', basis=basis)], host='fixture',
                      at='2026-11-03T00:00:00Z', observer=None, outputs={}, diagnostics=[])
            state = dict(version=1, contract='retention-1', task='demo-000001', basis=basis,
                         host_filter=None, complete=True, items=[], checkpoints=[], diagnostics=[], warnings=[],
                         operations=[dict(source=dict(basis=basis, ordinal=1), note=op)])
            f['write_tasks']({'demo-000001': show(notes=[note('retention operation: ' + json.dumps(op))])})
            f['data']['responses'][str(f['code_root']) + ':retained'] = state
            f['save']()
            snap = _sources.collect(f['env'], 'demo', run=f['run'])
            row = snap['tasks']['demo-000001']['evidence']['operations'][0]
            self.assertEqual(row['basis_status'], 'validated')
            self.assertFalse(row['bytes_inspected'])
            self.assertEqual(row['proof_basis'], basis)
            op['input_bases'][0]['basis'] = dict(basis, retained_ref='refs/heads/main^{commit}')
            f['write_tasks']({'demo-000001': show(notes=[note('retention operation: ' + json.dumps(op))])})
            snap = _sources.collect(f['env'], 'demo', run=f['run'])
            row = snap['tasks']['demo-000001']['evidence']['operations'][0]
            self.assertEqual(row['basis_status'], 'unvalidated')
            op['input_bases'][0]['basis'] = basis
            f['write_tasks']({'demo-000001': show(notes=[note('retention operation: ' + json.dumps(op))])})
            state['operations'][0]['source']['ordinal'] = 2
            f['save']()
            snap = _sources.collect(f['env'], 'demo', run=f['run'])
            row = snap['tasks']['demo-000001']['evidence']['operations'][0]
            self.assertEqual(row['basis_status'], 'unvalidated')
            self.assertIn('lifecycle_source_unvalidated', row['errors'])


    def test_retained_state_warnings_fail_closed_except_the_projects_own_retirement(self):
        notice = 'demo is retired (2026-10-04); successor demo2'
        for name, retired, warnings, expected in [
                ('clean', None, [], 'validated'),
                ('unrelated warning', None, ['fixture warning'], 'unvalidated'),
                ('retirement notice on an active project', None, [notice], 'unvalidated'),
                ('retired project, its notice', {'date': '2026-10-04', 'successor': 'demo2'}, [notice], 'validated'),
                ('retired project, notice and more', {'date': '2026-10-04', 'successor': 'demo2'},
                 [notice, 'fixture warning'], 'unvalidated'),
                ('retired project, another date', {'date': '2026-10-05', 'successor': 'demo2'}, [notice], 'unvalidated')]:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                f = fixture(Path(tmp))
                if retired is not None:
                    override = Path(tmp) / 'projects.json'; f['env']['FAKE_PROJECTS'] = str(override)
                    override.write_text(json.dumps({'demo': {'retired': retired}}))
                basis = dict(project='demo', layout='in-tree', records_subdir='.',
                             commit=git(f, 'rev-parse', 'HEAD'), task_path='tasks/demo-000001.md',
                             retained_ref='refs/heads/main')
                op = dict(version=1, key=dict(coordinator='demo-000001', operation_id='a' * 32),
                          phase='intent', request=dict(type='git', basis=basis, path='request.json', sha256='a' * 64),
                          input_bases=[dict(task='demo-000001', basis=basis)], host='fixture',
                          at='2026-11-03T00:00:00Z', observer=None, outputs={}, diagnostics=[])
                state = dict(version=1, contract='retention-1', task='demo-000001', basis=basis,
                             host_filter=None, complete=True, items=[], checkpoints=[], diagnostics=[],
                             warnings=warnings, operations=[dict(source=dict(basis=basis, ordinal=1), note=op)])
                shown = show(notes=[note('retention operation: ' + json.dumps(op))])
                # list and show carry the project's own advisory, so only the retained read differs
                shown['warnings'] = [notice] if retired == {'date': '2026-10-04', 'successor': 'demo2'} else []
                f['write_tasks']({'demo-000001': shown})
                f['data']['list_warnings'] = {str(f['code_root']): shown['warnings']}
                f['data']['responses'][str(f['code_root']) + ':retained'] = state
                f['save']()
                snap = _sources.collect(f['env'], 'demo', run=f['run'])
                row = snap['tasks']['demo-000001']['evidence']['operations'][0]
                self.assertEqual(row['basis_status'], expected)

class RecordedTransfers(unittest.TestCase):
    def report(self, data):
        tasks = {t['id']: dict(show={'task': t}, checkout='/fixture', divergent=[], unstable=False,
                              evidence=_assertions.parse_notes(t)) for t in (data['sender'], data['receiver'])}
        observed_host = next(r['record']['host'] for t in tasks.values() for r in t['evidence']['retained'])
        snapshot = dict(host=observed_host, started_at_ms=0, finished_at_ms=1, resources=[], claims=[], paths=[],
                        proofs=[], diagnostics=[], tasks=tasks, projects=[dict(prefix='demo', root='/fixture',
                        records='/fixture', comparison_ref='refs/heads/main', coverage=dict(git=True, tasks=True, claims=True))])
        return inventory.build(snapshot)

    def test_synthetic_transfer_and_future_floor_match_without_byte_claim(self):
        for name in ('transfer.json', 'transfer-future.json'):
            with self.subTest(name=name):
                data = json.loads((FIXTURES / name).read_text())
                payload = self.report(data)
                released = [r for row in payload['rows'] for r in row['retention']
                            if r['record']['state'] == 'released']
                self.assertEqual(len(released), 1)
                self.assertEqual((released[0]['release_kind'], released[0]['target']),
                                 ('transfer', data['receiver']['id']))
                self.assertIsNotNone(released[0]['successor'])
                reasons = {r for row in payload['rows'] for r in row['reasons']}
                self.assertFalse(reasons & {'release_disposition_unknown', 'identity_release_unestablished'})
                self.assertTrue(all(row['resource']['presence'] == 'unknown' for row in payload['rows']))

    def test_same_timestamp_does_not_establish_receiver_first_transfer(self):
        data = copy.deepcopy(json.loads((FIXTURES / 'transfer.json').read_text()))
        kept = next(n for n in data['receiver']['notes'] if n['text'].startswith('retained: '))
        released = next(n for n in data['sender']['notes'] if n['text'].startswith('retained: ') and
                        json.loads(n['text'][10:])['state'] == 'released')
        released['at'] = kept['at']
        payload = self.report(data)
        self.assertTrue(any('identity_release_unestablished' in row['reasons'] for row in payload['rows']))

    def test_malformed_receiver_history_cannot_prove_continuity_after_refresh(self):
        for raw in ('{broken', 'null', '{"version":1}'):
            with self.subTest(raw=raw):
                data = json.loads((FIXTURES / 'transfer.json').read_text())
                kept = next(n for n in data['receiver']['notes'] if n['text'].startswith('retained: '))
                data['receiver']['notes'].extend([
                    dict(kept, text='retained: ' + raw, at='2099-01-01T00:00:00Z'),
                    dict(kept, at='2099-01-02T00:00:00Z'),
                ])
                payload = self.report(data)
                reasons = {reason for row in payload['rows'] for reason in row['reasons']}
                self.assertIn('unplaced_invalid_retention', reasons)
                self.assertIn('identity_release_unestablished', reasons)
                released = [r for row in payload['rows'] for r in row['retention']
                            if r['record']['state'] == 'released']
                self.assertTrue(all(r['successor'] is None for r in released))
