"""Assessments describe evidence and responsibility, never removal permission."""
import copy
import json
from pathlib import Path
import socket
import tempfile
import unittest

from obs.cleanup import inventory
from obs.cleanup import _assertions
from obs.cleanup import _sources
from support.cleanup_fixtures import fixture, git, feature, show, note, retained, START

CASES = json.loads((Path(__file__).parents[1] / 'fixtures/cleanup_cases.json').read_text())


class Report(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.f = fixture(Path(temp.name))
        self.work, self.witness, self.carrier = feature(self.f)
        self.notes = [note('started'), note('landed on main (merge ' + self.carrier + ')')]

    def snapshot(self, shows=None):
        self.f['write_tasks'](shows or {'demo-000001': show(notes=self.notes)})
        return _sources.collect(self.f['env'], 'demo', run=self.f['run'], clock=lambda: 10_000_000)

    def row(self, snapshot=None, *, path=None):
        payload = inventory.build(snapshot if snapshot is not None else self.snapshot())
        return next(r for r in payload['rows'] if r['resource']['path'] == str(path or self.work))

    def test_unvalidated_machine_operation_blocks_cleanup(self):
        snap = self.snapshot({'demo-000001': show(notes=self.notes + [note('retention operation: {"version":2}')])})
        row = self.row(snap)
        self.assertIn('retention_operation_unvalidated', row['reasons'])
        self.assertNotEqual(row['assessment'], 'cleanup_candidate')
        self.assertEqual(len(inventory.build(snap)['retention_operations']), 1)

    def test_machine_checkpoint_rendering_keeps_observer_unknown(self):
        fixture = json.loads((Path(__file__).parents[2] / 'tests/fixtures/retained-synthetic/transfer.json').read_text())
        parsed = _assertions.parse_notes(fixture['sender'])['checkpoints'][0]
        parsed.update(task_id=fixture['sender']['id'], project='demo', unknowns=[])
        payload = dict(host='fixture', complete=True, rows=[], retention_checkpoints=[parsed], diagnostics=[])
        rendered = inventory.render(payload)
        self.assertIn('basis unvalidated', rendered)
        self.assertIn('harness_session=unknown', rendered)

    def test_nested_retention_remains_reportable_without_restoring_predecessor(self):
        kept = retained('.worktrees/feature', version=1)
        for version, depth in [(1, 1100), (2, 1100), (1, 10000), (None, 1100)]:
            with self.subTest(version=version, depth=depth):
                fields = json.loads(kept[10:])
                if version is None:
                    del fields['version']
                else:
                    fields['version'] = version
                raw = json.dumps(fields)[:-1] + ', "unexpected":' + '[' * depth + '0' + ']' * depth + '}'
                payload = inventory.build(self.snapshot({
                    'demo-000001': show(notes=self.notes + [note(kept), note('retained: ' + raw)]),
                    'demo-000002': show('demo-000002', 'other', 'todo')}))
                json.dumps(payload)  # The complete result must remain serializable too.
                row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
                item = row['retention'][-1]
                self.assertEqual(item['raw'], raw)
                if version is not None:
                    self.assertFalse(item['valid'])
                    self.assertEqual(row['assessment'], 'ambiguous')
                    self.assertTrue(set(row['reasons']) & {'invalid_retention', 'unplaced_invalid_retention'})
                elif item['record'] is not None:
                    self.assertTrue(item['valid'])  # Historical unknown fields retain their interpretation.
                    self.assertEqual(item['nested_fields'], ['unexpected'])
                    self.assertIn('nested fields', inventory.render(payload))

    def test_later_invalid_record_never_restores_predecessor_or_crashes(self):
        kept = retained('.worktrees/feature', version=1)
        for change in ['missing-state', 'unsupported-version', 'duplicate-key', 'unplaced']:
            with self.subTest(change=change):
                later = json.loads(kept[10:])
                if change == 'missing-state':
                    del later['state']
                elif change == 'unsupported-version':
                    later['version'] = 2
                raw = json.dumps(later)
                if change == 'duplicate-key':
                    raw = raw[:-1] + ', "version": 2}'
                elif change == 'unplaced':
                    raw = '{"host":'
                row = self.row(self.snapshot({
                    'demo-000001': show(notes=self.notes + [note(kept), note('retained: ' + raw)]),
                    'demo-000002': show('demo-000002', 'other', 'todo')}))
                self.assertEqual(row['assessment'], 'ambiguous')
                self.assertTrue(set(row['reasons']) & {'invalid_retention', 'unplaced_invalid_retention'})
                if change in ('missing-state', 'unsupported-version'):
                    self.assertFalse(row['retention'][0]['current'])
                    self.assertFalse(row['retention'][-1]['valid'])

    def test_invalid_data_record_exposes_conflict_and_does_not_reuse_owner(self):
        first = retained('$WORK_ROOT/not-probed', kind='evidence', sha256='a' * 64, version=1)
        for raw in ['{bad', json.dumps(dict(json.loads(first[10:]), version=2))]:
            with self.subTest(raw=raw):
                payload = inventory.build(self.snapshot({
                    'demo-000001': show(notes=[note(first), note('retained: ' + raw)]),
                    'demo-000002': show('demo-000002', 'other', 'todo')}))
                row = next(r for r in payload['rows'] if r['resource']['kind'] == 'evidence')
                self.assertEqual(row['assessment'], 'unknown')
                self.assertEqual(row['next_owner'], 'maintainer:demo')
                self.assertTrue(set(row['reasons']) & {'invalid_retention', 'unplaced_invalid_retention'})
                self.assertIn('format=', inventory.render(payload))

    def test_unknown_verification_conflict(self):
        unknown = note(retained('.worktrees/feature', verification='unknown',
                                verification_action='Inspect before reuse'))
        row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [unknown]),
                                     'demo-000002': show('demo-000002', 'other', 'todo')}))
        self.assertEqual(row['assessment'], 'ambiguous')
        self.assertIn('retention_owner_or_verification_unknown', row['reasons'])

    def test_unknown_verification_not_kept(self):
        identity = '$WORK_ROOT/demo/evidence'
        unknown = note(retained(identity, kind='evidence', verification='unknown',
                               verification_action='Inspect missing bytes', sha256=None))
        shows = {'demo-000001': show(notes=[unknown]),
                 'demo-000002': show('demo-000002', 'other', 'todo')}
        payload = inventory.build(self.snapshot(shows))
        row = next(r for r in payload['rows'] if r['resource']['kind'] == 'evidence')
        with self.subTest(case='single unknown owner'):
            self.assertEqual(row['next_owner'], 'maintainer:demo')
        shows['demo-000003'] = show('demo-000003', 'other-copy', notes=[
            note(retained(identity, kind='evidence', sha256='a'*64, next_owner='task:demo-000004'))])
        shows['demo-000004'] = show('demo-000004', 'next', 'todo')
        payload = inventory.build(self.snapshot(shows))
        with self.subTest(case='paired keepers'):
            self.assertFalse(any(d['code'] == 'conflicting_retention' and
                                 d['resource'] == [socket.gethostname(), 'evidence', identity]
                                 for d in payload['diagnostics']))

    def test_unknown_verification_not_successor(self):
        for kind in ('alias', 'transfer'):
            received = note(retained(str(self.work), next_owner='task:demo-000003'),
                            '2026-10-03T00:00:00Z')
            sent = note(retained('.worktrees/feature', state='released',
                purpose='Verified alias replacement' if kind == 'alias' else 'Transferred to demo-000002',
                next_owner='none', cleanup_trigger='none'), '2026-10-04T00:00:00Z')
            unknown = note(retained(str(self.work), next_owner='task:demo-000003',
                verification='unknown', verification_action='Reinspect receiver'), '2026-10-05T00:00:00Z')
            with self.subTest(kind=kind):
                shows = {'demo-000001': show(notes=self.notes + ([received, sent] if kind == 'alias' else [sent])),
                         'demo-000003': show('demo-000003', 'next', 'todo')}
                if kind == 'transfer':
                    shows['demo-000002'] = show('demo-000002', 'other', notes=[received])
                row = self.row(self.snapshot(shows))
                release = next(r for r in row['retention'] if r['record']['state'] == 'released')
                self.assertIsNotNone(release['successor'])
                receiver = shows['demo-000001' if kind == 'alias' else 'demo-000002']
                receiver['task']['notes'].append(unknown)
                row = self.row(self.snapshot(shows))
                release = next(r for r in row['retention'] if r['record']['state'] == 'released')
                self.assertIsNone(release['successor'])
                self.assertIn('identity_release_unestablished', row['reasons'])

    def test_retention_observation_is_not_current_inspection(self):
        old = note(retained('.worktrees/feature'), '2026-10-03T00:00:00Z')
        checkpoint = note(CASES[4]['text'], '2026-10-06T22:27:39Z')
        shows = {'demo-000001': show(notes=self.notes + [old, checkpoint]),
                 'demo-000002': show('demo-000002', 'other', 'todo')}
        snap = self.snapshot(shows); row = self.row(snap)
        self.assertEqual((row['assessment'], row['confidence']), ('retained', 'claimed'))
        self.assertIn('retention_freshness_unknown', row['unknowns'])
        self.assertIn('checkpoint_basis_unvalidated', row['unknowns'])
        self.assertEqual(row['retention'][0]['at_ms'], 1790985600000)
        self.assertTrue(row['retention'][0]['current'])
        self.assertIn('claimed observation recorded_at_ms=1790985600000', inventory.render(inventory.build(snap)))
        self.assertEqual(row['evidence'][0]['class'], 'observed')
        self.assertEqual(row['evidence'][0]['at_ms'], snap['finished_at_ms'])
        (self.work / 'app.py').write_text('changed_after_observation = True\n')
        changed = self.row(self.snapshot(shows))
        self.assertTrue(changed['resource']['status']['tracked'])
        self.assertEqual(changed['retention'][0]['at_ms'], 1790985600000)
        shows['demo-000001']['task']['notes'].append(note(retained('.worktrees/absent')))
        absent = next(r for r in inventory.build(self.snapshot(shows))['rows']
                      if r['resource']['path'] == '.worktrees/absent')
        self.assertIn('kept_resource_absent', absent['reasons'])

    def test_opaque_checkpoints_survive_without_resource_rows(self):
        shows = {'demo-000002': show('demo-000002', 'main', notes=[note(CASES[5]['text'])]),
                 'demo-000001': show(owner='main', notes=[
                     note(CASES[4]['text'], harness_session='codex:fixture',
                          harness_session_source='CODEX_THREAD_ID'),
                     dict(text=CASES[6]['text'], by='codex:invented')])}
        snap = self.snapshot(shows)
        for divergent, unstable, unknowns in [
                ([], False, []), (['other'], False, ['task_copy_divergence']),
                ([], True, ['task_changed']), (['other'], True, ['task_changed', 'task_copy_divergence'])]:
            with self.subTest(unknowns=unknowns):
                entry = snap['tasks']['demo-000001']
                entry.update(divergent=divergent, unstable=unstable)
                before = copy.deepcopy(snap); payload = inventory.build(snap)
                checkpoints = payload.get('retention_checkpoints', [])
                self.assertEqual([c['task_id'] for c in checkpoints],
                                 ['demo-000001', 'demo-000001', 'demo-000002'])
                self.assertEqual(set(checkpoints[0]), {'task_id', 'project', 'class', 'basis_status',
                    'source', 'at_ms', 'text', 'harness_session', 'harness_session_source', 'unknowns'})
                self.assertEqual(checkpoints[0]['unknowns'], unknowns)
                self.assertEqual(checkpoints[1]['unknowns'], unknowns)
                self.assertEqual(checkpoints[2]['unknowns'], [])
                self.assertEqual(checkpoints[0]['harness_session'], 'codex:fixture')
                self.assertEqual(checkpoints[0]['harness_session_source'], 'CODEX_THREAD_ID')
                self.assertIsNone(checkpoints[1]['at_ms'])
                self.assertIsNone(checkpoints[1]['harness_session'])
                self.assertIsNone(checkpoints[1]['harness_session_source'])
                self.assertTrue(all(c['class'] == 'claimed' and c['basis_status'] == 'unvalidated'
                                    for c in checkpoints))
                self.assertFalse(any(r['tasks'] for r in payload['rows']))
                self.assertEqual(len(payload['rows']), len(snap['resources']))
                self.assertEqual(snap, before)
                rendered = inventory.render(payload)
                self.assertEqual(rendered.count('claimed checkpoint; basis unvalidated'), 3)
                self.assertIn('harness_session=codex:fixture', rendered)
                self.assertIn('harness_session_source=CODEX_THREAD_ID', rendered)
                self.assertIn('harness_session=unknown', rendered)
                self.assertIn('recorded_at_ms=unknown', rendered)
                for warning in unknowns:
                    self.assertIn(warning, rendered)

    def test_alternating_host_checkpoints_and_later_changes(self):
        path = '$WORK_ROOT/demo/evidence'
        initial = note(retained(path, kind='evidence', host='host-a', sha256='a'*64),
                       '2026-10-03T00:00:00Z')
        other = note(retained(path, kind='evidence', host='host-b', sha256='b'*64),
                     '2026-10-04T00:00:00Z')
        base_notes = [initial, other] + [note('retention checkpoint: observed on ' + host, at)
            for host, at in [('host-a', '2026-10-05T00:00:00Z'),
                             ('host-b', '2026-10-06T00:00:00Z'),
                             ('host-a', '2026-10-07T00:00:00Z')]]
        snap = self.snapshot({'demo-000001': show(notes=base_notes),
                             'demo-000002': show('demo-000002', 'other', 'todo')})
        result = inventory.build(snap)
        self.assertEqual([c['at_ms'] for c in result.get('retention_checkpoints', [])],
                         [1791158400000, 1791244800000, 1791331200000])
        evidence_rows = [r for r in result['rows'] if r['resource']['kind'] == 'evidence']
        self.assertEqual([r['retention'][0]['at_ms'] for r in evidence_rows],
                         [1790985600000, 1791072000000])
        transitions = [
            [note(retained(path, kind='evidence', host='host-a', verification='unknown',
                           verification_action='Recover missing copy', sha256=None))],
            [note(retained(path, kind='evidence', host='host-a', sha256='invalid'))],
            [note(retained(path, kind='evidence', host='host-a', sha256='c'*64)), initial],
            [note(retained(path, kind='evidence', host='host-a', state='released',
                           purpose='Removed after verified preservation', next_owner='none', cleanup_trigger='none'))]]
        for changes in transitions:
            entry = snap['tasks']['demo-000001']
            entry['show']['task']['notes'] = base_notes + changes
            entry['evidence'] = _assertions.parse_notes(entry['show']['task'])
            row = next(r for r in inventory.build(snap)['rows']
                       if r['resource']['identity'] == ['host-a', 'evidence', path])
            self.assertIn('retention_freshness_unknown', row['unknowns'])
            self.assertIn('record_only_uninspected', row['unknowns'])
            self.assertEqual(row['resource']['presence'], 'unknown')
            self.assertEqual(len([r for r in row['retention'] if r['current']]), 1)
            self.assertEqual(row['retention'][-1]['record'], json.loads(changes[-1]['text'][10:]))
            self.assertFalse(row['retention'][0]['current'])
            if row['retention'][-1]['record'].get('verification') == 'unknown':
                self.assertEqual(row['next_owner'], 'maintainer:demo')
            if row['retention'][-1]['record'].get('sha256') == 'invalid':
                self.assertFalse(row['retention'][-1]['valid'])
        for checkpoint in [CASES[5]['text'], CASES[6]['text'],
                           'retention checkpoint: failed basis ' + 'd'*40 + '; cleanup completed']:
            shows = {'demo-000001': show(notes=self.notes + [note('Cleanup blocked by missing basis'), note(checkpoint)])}
            row = self.row(self.snapshot(shows))
            self.assertEqual(row['assessment'], 'blocked_cleanup')
            self.assertIn('checkpoint_basis_unvalidated', row['unknowns'])
        released = retained('.worktrees/feature', state='released', purpose='Removed after review',
                            next_owner='none', cleanup_trigger='none')
        row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(released), note(CASES[4]['text'])])}))
        self.assertIn('released_resource_present', row['reasons'])

    def test_container_and_independent_exception_remain_record_only(self):
        container = Path(self.f['env']['WORK_ROOT']) / 'evidence'; container.mkdir()
        (container / '.hidden').write_text('covered')
        (container / 'child.txt').write_text('independent')
        (container / 'external').symlink_to(container.parent / 'missing')
        raw = '$WORK_ROOT/evidence'
        kept = retained(raw, kind='scratch', manifest='$WORK_ROOT/manifest.json', sha256='a'*64)
        child = retained(raw + '/child.txt', kind='evidence', next_owner='task:demo-000003',
                         cleanup_trigger='After child review', verification='unknown',
                         verification_action='Check child digest', sha256=None)
        shows = {'demo-000001': show(notes=[note(kept), note(child), note(CASES[4]['text'])]),
                 'demo-000002': show('demo-000002', 'container-owner', 'todo'),
                 'demo-000003': show('demo-000003', 'child-owner', 'todo')}
        snap = self.snapshot(shows); payload = inventory.build(snap)
        rows = [r for r in payload['rows'] if r['resource']['kind'] in ('scratch', 'evidence')]
        self.assertEqual(sorted(r['resource']['path'] for r in rows), [raw, raw + '/child.txt'])
        self.assertFalse(any(p['path'].startswith(raw) for p in snap['paths']))
        self.assertTrue(all('record_only_uninspected' in r['unknowns'] and
                            r['resource']['presence'] == 'unknown' and not r['finding'] for r in rows))
        self.assertEqual(payload['diagnostics'], [])
        self.assertTrue(all('retention_freshness_unknown' in r['unknowns'] for r in rows))
        self.assertIn('Check child digest', inventory.render(payload))
        shows['demo-000001']['task']['notes'].append(note(retained(raw, kind='scratch',
            state='released', purpose='Removed container after preservation', next_owner='none', cleanup_trigger='none')))
        payload = inventory.build(self.snapshot(shows))
        row = next(r for r in payload['rows'] if r['resource']['path'] == raw + '/child.txt')
        self.assertEqual(row['retention'][0]['record'], json.loads(child[10:]))
        self.assertTrue(row['retention'][0]['current'])
        self.assertEqual(row['retention'][0]['record']['state'], 'kept')
        self.assertEqual((container / 'child.txt').read_text(), 'independent')
        self.assertTrue((container / 'external').is_symlink())

    def test_checkpoint_blocker_text_is_opaque(self):
        kept = note(retained('.worktrees/feature'))
        checkpoint = note('retention checkpoint: incomplete; cleanup blocked by missing basis')
        shows = {'demo-000001': show(notes=self.notes + [kept, checkpoint]),
                 'demo-000002': show('demo-000002', 'other', 'todo')}
        payload = inventory.build(self.snapshot(shows)); row = next(
            r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual((row['assessment'], row['confidence']), ('retained', 'claimed'))
        self.assertIn('checkpoint_basis_unvalidated', row['unknowns'])
        self.assertEqual(payload['retention_checkpoints'][0]['text'], checkpoint['text'])
        shows['demo-000001']['task']['notes'].append(note('Cleanup blocked by missing basis'))
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'blocked_cleanup')
        shows['demo-000001']['task']['notes'].append(note(
            'retention checkpoint: cleanup completed; prior blocker is cleared'))
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'blocked_cleanup')
        shows['demo-000001']['task']['notes'] = self.notes + [checkpoint]
        row = self.row(self.snapshot(shows))
        self.assertEqual(row['assessment'], 'suspected_omission')
        self.assertIn('checkpoint_basis_unvalidated', row['unknowns'])

    def test_omission_acceptance_ignored_obligation_and_contract(self):
        snap = self.snapshot(); before = copy.deepcopy(snap); result = inventory.build(snap)
        row = self.row(snap)
        self.assertEqual([row['assessment'], row['confidence'], row['finding']], CASES[0]['expected'])
        self.assertEqual(row['reasons'], ['completed_integrated_resource_unexplained'])
        self.assertEqual(row['resource']['status']['ignored'], ['.cache/'])
        self.assertEqual(row['removal_preconditions'][0], dict(kind='ignored_entry', path='.cache/', disposition='unknown'))
        self.assertEqual(set(result), {'contract', 'host', 'started_at_ms', 'finished_at_ms', 'complete', 'projects', 'rows', 'diagnostics', 'retention_checkpoints', 'retention_operations', 'open_integrated_tasks'})
        self.assertEqual(set(row), {'project', 'resource', 'tasks', 'claims', 'parks', 'retention', 'assessment', 'confidence',
                                    'finding', 'reasons', 'unknowns', 'removal_preconditions', 'next_owner', 'next_action', 'evidence'})
        self.assertEqual({e['class'] for e in row['evidence']}, {'observed', 'claimed', 'inferred', 'expected'})
        self.assertIn('host_pointers_uninspected', row['unknowns']); self.assertIn('process_use_uninspected', row['unknowns'])
        self.assertEqual(snap, before)
        self.assertTrue(result['complete'])
        self.assertEqual((self.work / '.cache/keep.txt').read_text(), 'needed ignored evidence\n')
        self.assertFalse(any('ready' in k for k in row))

    def test_owner_only_followup_is_retained_not_active_and_user_handoff(self):
        shows = {'demo-000001': show(notes=self.notes + [note(retained('.worktrees/feature'))]),
                 'demo-000002': show('demo-000002', 'other', 'todo')}
        row = self.row(self.snapshot(shows))
        self.assertEqual([row['assessment'], row['confidence'], row['finding']], CASES[1]['expected'])
        self.assertEqual([t['id'] for t in row['tasks']], ['demo-000001'])
        self.assertEqual(row['next_owner'], 'task:demo-000002')
        shows['demo-000001']['task']['notes'][-1] = note(retained('.worktrees/feature', next_owner='user', handoff='Agreed note 2026-10-03; user reviews'))
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'retained')

    def test_actual_historical_note_creates_absent_owner_branch_only(self):
        snap = self.snapshot(); anchor = copy.deepcopy(CASES[2]['task'])
        snap['tasks'] = {anchor['id']: dict(show={'task': anchor}, checkout=str(self.f['code_root']), copies=[], divergent=[],
                                          evidence=_assertions.parse_notes(anchor), unstable=False)}
        snap['projects'][0]['prefix'] = 'mind6'
        for resource in snap['resources']: resource['project'] = 'mind6'
        result = inventory.build(snap)
        row = next(r for r in result['rows'] if r['resource']['ref'] == 'refs/heads/fix/save-feedback')
        self.assertEqual([row['assessment'], row['confidence'], row['finding']], CASES[2]['expected'])
        self.assertEqual(row['resource']['kind'], 'branch'); self.assertIsNone(row['resource']['path'])
        self.assertEqual(row['resource']['presence'], 'absent')
        self.assertIn(CASES[2]['task']['notes'][0]['text'], json.dumps(row))

    def test_live_stale_unverifiable_and_released_after_park_claims(self):
        claim = dict(id='demo-000003', prefix='demo', owner='feature', worktree=str(self.work),
                     host=socket.gethostname(), session='codex:live-fixture', live=True)
        self.f['data']['claims'] = [claim]; self.f['save']()
        row = self.row()
        self.assertEqual([row['assessment'], row['confidence'], row['finding']], CASES[3]['expected'])
        claim['unverified'] = 'PID view unavailable'; self.f['save']()
        row = self.row(); self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))
        del claim['unverified']; claim['live'] = False; self.f['save']()
        self.assertEqual(self.row()['assessment'], 'suspected_omission')
        self.f['data']['claims'] = []; self.f['save']()
        parked = show('demo-000003', 'feature', 'todo')
        parked['park'] = dict(owner='feature', host=socket.gethostname(), worktree=str(self.work),
                              waiting_on='user', reason='review', next_step='User reviews result')
        snap = self.snapshot({'demo-000001': show(notes=self.notes), 'demo-000003': parked})
        row = self.row(snap)
        self.assertEqual(row['assessment'], 'active')
        self.assertEqual(row['parks'][0]['next_step'], 'User reviews result')

    def test_blocker_retention_resolution_and_contradiction_precedence(self):
        follow = show('demo-000002', 'other', 'todo')
        for text, assessment in [('Cleanup blocked by timing harvest', 'blocked_cleanup'),
                                 ('Cleanup retained for review', 'retained'),
                                 ('Cleanup deferred until review', 'retained'),
                                 ('Cleanup completed; prior sandbox blocker is cleared', 'ambiguous')]:
            row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(text)])}))
            self.assertEqual(row['assessment'], assessment, text)
        for state, purpose in [('released', 'Removed after review'), ('released', 'Unknown disposition')]:
            row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(retained('.worktrees/feature',
                state=state, purpose=purpose, next_owner='none', cleanup_trigger='none'))])}))
            self.assertEqual(row['assessment'], 'ambiguous')
        row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(retained('.worktrees/feature'))]),
                                      'demo-000002': show('demo-000002', 'other', 'done')}))
        self.assertEqual(row['assessment'], 'ambiguous')
        snap = self.snapshot({'demo-000001': show(notes=self.notes + [note(retained('.worktrees/absent'))]),
                              'demo-000002': follow})
        absent = next(r for r in inventory.build(snap)['rows'] if r['resource']['path'] == '.worktrees/absent')
        self.assertEqual(absent['assessment'], 'ambiguous')

    def test_alias_replacement_needs_unique_prior_valid_kept_successor(self):
        kept = note(retained(str(self.work)))
        released = note(retained('.worktrees/feature', state='released', purpose='Verified alias replacement',
                                 next_owner='none', cleanup_trigger='none'))
        follow = show('demo-000002', 'other', 'todo')
        snap = self.snapshot({'demo-000001': show(notes=self.notes + [kept, released]), 'demo-000002': follow})
        row = self.row(snap)
        self.assertEqual(row['assessment'], 'retained')
        self.assertTrue(any(r.get('successor') for r in row['retention']))
        for records in [[released], [released, kept], [kept, released, note(retained('.worktrees/feature',
                        state='released', purpose='Removed after review', next_owner='none', cleanup_trigger='none'))]]:
            row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + records), 'demo-000002': follow}))
            self.assertEqual(row['assessment'], 'ambiguous')

    def test_transfer_receiving_record_must_precede_release_and_be_in_scope(self):
        sent = note(retained('.worktrees/feature', state='released', purpose='Transferred to demo-000002, which holds the record.',
                             next_owner='none', cleanup_trigger='none'), '2026-10-04T00:00:00Z')
        received = note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')
        shows = {'demo-000001': show(notes=self.notes + [sent]),
                 'demo-000002': show('demo-000002', 'other', 'todo', notes=[received]),
                 'demo-000003': show('demo-000003', 'next', 'todo')}
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'active')
        shows['demo-000002']['task']['status'] = 'done'
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'retained')
        for changed in [[], [dict(received, at='2026-10-05T00:00:00Z')]]:
            shows['demo-000002']['task']['notes'] = changed
            self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')
        del shows['demo-000002']
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')

    def test_record_only_evidence_never_inspected_or_called_removed(self):
        snap = self.snapshot({'demo-000001': show(notes=[note(retained('$WORK_ROOT/not-probed', kind='evidence',
                            sha256='a'*64))]), 'demo-000002': show('demo-000002', 'other', 'todo')})
        row = next(r for r in inventory.build(snap)['rows'] if r['resource']['kind'] == 'evidence')
        self.assertEqual((row['assessment'], row['finding'], row['resource']['presence']), ('unknown', False, 'unknown'))
        self.assertFalse(any(p['path'] == '$WORK_ROOT/not-probed' for p in snap['paths']))
        self.assertEqual(row['next_owner'], 'task:demo-000002')
        self.assertIn('record_only_uninspected', row['unknowns'])

    def test_missing_integration_and_unreachable_completed_work_are_findings(self):
        snap = self.snapshot({'demo-000001': show()}); row = self.row(snap)
        self.assertEqual((row['assessment'], row['reasons'], row['finding']), ('unknown', ['integration_evidence_missing'], True))
        self.assertEqual(row['resource']['status']['ignored'], ['.cache/'])
        (self.work / 'app.py').write_text('unmerged = True\n'); git(self.f, 'add', 'app.py', cwd=self.work)
        git(self.f, 'commit', '-qm', 'feat: unmerged', cwd=self.work)
        (self.work / 'app.py').write_text('dirty = True\n')
        row = self.row()
        self.assertEqual((row['assessment'], row['reasons'], row['finding']), ('unknown', ['comparison_not_reachable'], True))
        self.assertEqual(row['resource']['status']['tracked'], ['app.py'])

    def test_dirty_reachable_is_ambiguous_and_branch_only_skips_cleanliness(self):
        (self.work / 'local.txt').write_text('untracked evidence')
        self.assertEqual(self.row()['assessment'], 'ambiguous')
        git(self.f, 'branch', 'branch-only', self.witness)
        snap = self.snapshot({'demo-000001': show(owner='branch-only', notes=self.notes)})
        row = next(r for r in inventory.build(snap)['rows'] if r['resource']['identity'] == 'refs/heads/branch-only')
        self.assertEqual(row['assessment'], 'suspected_omission')

    def test_divergence_unstable_paths_and_source_failures_suppress_inference(self):
        for change in ('divergent', 'unstable', 'status', 'claims', 'coverage', 'path'):
            snap = self.snapshot()
            if change in ('divergent', 'unstable'): snap['tasks']['demo-000001'][change] = True
            if change == 'status': next(r for r in snap['resources'] if r['path'] == str(self.work))['status']['state'] = 'unknown'
            if change == 'claims': snap['claims'] = None
            if change == 'coverage': snap['projects'][0]['coverage']['tasks'] = False
            if change == 'path': next(p for p in snap['paths'] if p['path'] == str(self.work))['stable'] = False
            row = self.row(snap)
            self.assertEqual(row['assessment'], 'ambiguous', change)
        snap = self.snapshot(); snap['diagnostics'].append(dict(kind='coverage', code='fixture', project='demo', resource=None,
                                                              task_id=None, source=None, detail='fixture outage'))
        self.assertFalse(inventory.build(snap)['complete'])

    def test_session_owner_requires_verified_qualified_live_claim_not_root_session(self):
        key = 'codex:live-fixture'
        r = note(retained('.worktrees/feature', next_owner='session:' + key))
        base = dict(id='demo-000001', prefix='demo', owner='feature', session='live-fixture',
                    host=socket.gethostname(), worktree=str(self.work), live=True, root_session=key)
        self.f['data']['claims'] = [base]; self.f['save']()
        shows = {'demo-000001': show(notes=self.notes + [r])}
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')
        shows['demo-000001']['task']['notes'][0] = note('started', harness_session=key, harness_session_source='CODEX_THREAD_ID')
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'active')
        shows['demo-000001']['task']['notes'][0] = note('started')
        base['session'] = key; self.f['save']()
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'active')
        base['unverified'] = 'missing PID'; self.f['save']()
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')

    def test_multiple_parks_preserved_and_main_excluded(self):
        a = show('demo-000002', 'feature', 'todo'); b = show('demo-000003', 'feature', 'todo')
        a['park'] = dict(owner='feature', next_step='Review A'); b['park'] = dict(owner='feature', next_step='Review B')
        row = self.row(self.snapshot({'demo-000001': show(notes=self.notes), 'demo-000002': a, 'demo-000003': b}))
        self.assertEqual([p['task_id'] for p in row['parks']], ['demo-000002', 'demo-000003'])
        result = inventory.build(self.snapshot())
        self.assertFalse(any(r['finding'] for r in result['rows'] if r['resource']['flags']['comparison']))
        self.assertEqual(result['rows'], sorted(result['rows'], key=lambda r: (r['project'], r['resource']['kind'], json.dumps(r['resource']['identity']))))

    def test_human_findings_first_evidence_labels_unknowns_and_actions(self):
        result = inventory.build(self.snapshot({'demo-000001': show()}))
        text = inventory.render(result)
        self.assertIn('Read-only cleanup report', text)
        for word in ('observed', 'claimed', 'unknowns', 'next', 'integration_evidence_missing'):
            self.assertIn(word, text)
        self.assertLess(text.index('integration_evidence_missing'), text.index('comparison_checkout'))
        self.assertNotIn('git worktree remove', text)

    def test_old_base_q1_all_routes_cannot_prove_current_implementation(self):
        base = git(self.f, 'rev-parse', 'HEAD^1')
        # A branch created at a pre-start implementation commit and never changed.
        git(self.f, 'update-ref', 'refs/heads/feature', base)
        git(self.f, 'reset', '--hard', base, cwd=self.work)
        for words in ['worktree at ' + base, 'Implementation commit ' + base,
                      'merged as ' + base, 'landed in ' + base + '..' + self.carrier]:
            snap = self.snapshot({'demo-000001': show(notes=[note('started'), note(words), note('merged as ' + self.carrier)])})
            row = self.row(snap)
            self.assertEqual((row['assessment'], row['reasons'], row['finding']), ('unknown', ['integration_evidence_missing'], True), words)
        # Neither a valid witness nor current reachability is sufficient without a claim.
        git(self.f, 'reset', '--hard', self.witness, cwd=self.work)
        row = self.row(self.snapshot({'demo-000001': show(notes=[note('started'), note('worktree at ' + self.witness)])}))
        self.assertEqual(row['reasons'], ['integration_evidence_missing'])

    def test_fast_forward_record_tail_named_witness_span_and_tail_alone(self):
        # Use the feature's carried code commit followed by a record-only tail.
        git(self.f, 'reset', '--hard', self.witness)
        (self.work / 'tasks').mkdir(exist_ok=True); (self.work / 'tasks/tail.md').write_text('record only\n')
        git(self.f, 'add', 'tasks/tail.md', cwd=self.work); git(self.f, 'commit', '-qm', 'chore: records', cwd=self.work)
        tip = git(self.f, 'rev-parse', 'HEAD', cwd=self.work)
        git(self.f, 'merge', '--ff-only', 'feature')
        for text, extra, want in [('landed at ' + tip, 'worktree at ' + self.witness, 'suspected_omission'),
                                  ('landed in ' + self.witness + '..' + tip, '', 'suspected_omission'),
                                  ('landed as ' + tip, '', 'unknown')]:
            snap = self.snapshot({'demo-000001': show(notes=[note('started'), note(text)] + ([note(extra)] if extra else []))})
            row = self.row(snap)
            self.assertEqual(row['assessment'], want, (text, extra, row['reasons'], snap['proofs']))

    def test_target_mismatch_doc_only_and_own_path_exclusion(self):
        row = self.row(self.snapshot({'demo-000001': show(notes=[note('started'), note('Implemented at ' + self.witness), note('Merged into release')])}))
        self.assertEqual(row['reasons'], ['integration_evidence_missing'])
        (self.work / 'decision.md').write_text('own plan\n'); git(self.f, 'add', 'decision.md', cwd=self.work)
        git(self.f, 'commit', '-qm', 'docs: decision', cwd=self.work); tip = git(self.f, 'rev-parse', 'HEAD', cwd=self.work)
        git(self.f, 'merge', 'feature', '-qm', 'docs: integrate')
        row = self.row(self.snapshot({'demo-000001': show(notes=[note('started'), note('merged as ' + tip)], plan='decision.md')}))
        self.assertEqual(row['reasons'], ['integration_evidence_missing'])

    def test_unplaced_malformed_retention_cannot_support_omission(self):
        for text in ['retained: {bad', 'retained: {"kind":"worktree","state":"kept"}']:
            result = inventory.build(self.snapshot({'demo-000001': show(notes=self.notes + [note(text)])}))
            row = next(r for r in result['rows'] if r['resource']['path'] == str(self.work))
            self.assertEqual(row['assessment'], 'ambiguous', text)
            self.assertTrue(result['complete'])
            self.assertTrue(any(d['kind'] == 'evidence' for d in result['diagnostics']))

    def test_absence_without_blocker_is_not_resolved_history(self):
        snap = self.snapshot({'demo-000001': show(owner='removed-branch', notes=[note('Cleanup completed')])})
        row = next(r for r in inventory.build(snap)['rows'] if r['resource']['ref'] == 'refs/heads/removed-branch')
        self.assertEqual((row['assessment'], row['finding']), ('no_current_resource', False))

    def test_main_side_only_code_changes_do_not_qualify_as_carried_work(self):
        docs = self.f['code_root'] / '.worktrees/docs-only'
        git(self.f, 'worktree', 'add', '-qb', 'docs-only', str(docs))
        (docs / 'docs/specs').mkdir(parents=True)
        (docs / 'docs/specs/decision.md').write_text('design only\n')
        git(self.f, 'add', 'docs/specs/decision.md', cwd=docs)
        git(self.f, 'commit', '-qm', 'docs: design', cwd=docs)
        (self.f['code_root'] / 'app.py').write_text('main_side = True\n')
        git(self.f, 'add', 'app.py'); git(self.f, 'commit', '-qm', 'feat: independent main work')
        git(self.f, 'merge', '--no-ff', 'docs-only', '-qm', 'docs: integrate')
        carrier = git(self.f, 'rev-parse', 'HEAD')
        snap = self.snapshot({'demo-000001': show(owner='docs-only', notes=[note('started'), note('landed on main (merge ' + carrier + ')')])})
        row = self.row(snap, path=docs)
        self.assertEqual(row['reasons'], ['integration_evidence_missing'])

    def test_detached_record_doc_is_not_a_code_path_exclusion(self):
        (self.work / 'decision.md').write_text('code-side reference document\n')
        git(self.f, 'add', 'decision.md', cwd=self.work); git(self.f, 'commit', '-qm', 'docs: reference', cwd=self.work)
        tip = git(self.f, 'rev-parse', 'HEAD', cwd=self.work)
        git(self.f, 'merge', 'feature', '-qm', 'docs: integrate')
        records = self.f['code_root'].parent / 'records'; records.mkdir()
        (records / 'decision.md').write_text('records-side task plan\n')
        self.f['records_root'] = records
        override = records / 'layouts.json'; self.f['env']['FAKE_PROJECTS'] = str(override)
        override.write_text(json.dumps({'demo': dict(records=str(records), kind='detached')}))
        row = self.row(self.snapshot({'demo-000001': show(plan='decision.md', notes=[note('started'), note('merged as ' + tip)])}))
        self.assertEqual(row['assessment'], 'suspected_omission')

    def test_conflicting_owner_fields_and_bad_alias_destinations_remain_ambiguous(self):
        task = show(notes=self.notes); task['park'] = dict(owner='other')
        self.assertEqual(self.row(self.snapshot({'demo-000001': task}))['assessment'], 'ambiguous')
        bad = retained('.worktrees/feature', state='released', purpose='Alias replacement', next_owner='none', cleanup_trigger='none')
        shows = {'demo-000001': show(notes=self.notes + [note(retained(str(self.work))), note(bad)]),
                 'demo-000002': show('demo-000002', 'other', 'done')}
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')

    def test_contradictions_include_evidence_diagnostics(self):
        result = inventory.build(self.snapshot({'demo-000001': show(notes=self.notes + [note(retained('.worktrees/feature',
            state='released', purpose='Removed after review', next_owner='none', cleanup_trigger='none'))])}))
        self.assertTrue(any(d['code'] == 'released_resource_present' and d['kind'] == 'evidence' for d in result['diagnostics']))

    def test_claim_without_resource_source_stays_ambiguous_and_active_actor_is_live(self):
        self.f['data']['claims'] = [dict(id='demo-000001', prefix='demo', session='codex:held', live=True)]
        self.f['save']()
        self.assertEqual(self.row()['assessment'], 'ambiguous')
        self.f['data']['claims'] = [dict(id='demo-000001', prefix='demo', owner='feature', live=live,
            session=session, worktree=str(self.work), host=socket.gethostname())
            for session, live in [('codex:stale', False), ('codex:current', True)]]
        self.f['save']()
        self.assertEqual(self.row()['next_owner'], 'session:codex:current')

    def test_conflicting_keepers_get_one_diagnostic(self):
        shows = {'demo-000001': show(notes=self.notes + [note(retained('.worktrees/feature', next_owner='task:demo-000003'))]),
                 'demo-000002': show('demo-000002', 'other', notes=[note(retained(str(self.work), next_owner='task:demo-000004'))]),
                 'demo-000003': show('demo-000003', 'next-a', 'todo'),
                 'demo-000004': show('demo-000004', 'next-b', 'todo')}
        payload = inventory.build(self.snapshot(shows))
        self.assertEqual(sum(d['code'] == 'conflicting_retention' for d in payload['diagnostics']), 1)

    def test_review_refreshed_alias_and_receiver_keep_the_established_transition(self):
        kept = note(retained(str(self.work)), '2026-10-03T00:00:00Z')
        release = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                purpose='Verified alias replacement'), '2026-10-04T00:00:00Z')
        refresh = dict(kept, at='2026-10-05T00:00:00Z')
        shows = {'demo-000001': show(notes=self.notes + [kept, release, refresh]),
                 'demo-000002': show('demo-000002', 'other', 'todo')}
        with self.subTest(transition='alias refresh'):
            self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'retained')
        received = note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')
        refreshed = dict(received, at='2026-10-05T00:00:00Z')
        sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                             purpose='Transferred to demo-000002'), '2026-10-04T00:00:00Z')
        shows = {'demo-000001': show(notes=self.notes + [sent]),
                 'demo-000002': show('demo-000002', 'other', notes=[received, refreshed]),
                 'demo-000003': show('demo-000003', 'next', 'todo')}
        row = self.row(self.snapshot(shows))
        with self.subTest(transition='transfer refresh'):
            self.assertEqual(row['assessment'], 'retained')
            transition = next(r for r in row['retention'] if r['release_kind'] == 'transfer')
            self.assertEqual(transition['successor']['source'], 'task:demo-000002:note:0')
            self.assertEqual(transition['successor']['current_source'], 'task:demo-000002:note:1')
        # A later disposal and new keep is a discontinuity, not routine upkeep.
        disposed = note(retained(str(self.work), state='released', next_owner='none', cleanup_trigger='none',
                                 purpose='Removed after review'), '2026-10-04T12:00:00Z')
        shows['demo-000002']['task']['notes'] = [received, disposed, refreshed]
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')

    def test_review_nonaffirmative_integration_cannot_support_omission(self):
        for text in ["We haven't merged " + self.witness + ' into main',
                     'Once merged ' + self.witness + ' into main, cleanup can begin',
                     '> merged ' + self.witness + ' into main',
                     '> Claimed earlier:\nmerged ' + self.witness + ' into main',
                     '````markdown\n```text\nmerged ' + self.witness + ' into main\n```\n````']:
            snap = self.snapshot({'demo-000001': show(notes=[note('started'), note('Implemented at ' + self.witness), note(text)])})
            self.assertEqual(self.row(snap)['reasons'], ['integration_evidence_missing'], text)
        tentative = retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                             purpose='If approved:\nTransferred to demo-000002')
        shows = {'demo-000001': show(notes=self.notes + [note(tentative, '2026-10-04T00:00:00Z')]),
                 'demo-000002': show('demo-000002', 'other', notes=[note(retained(str(self.work), next_owner='task:demo-000003'))]),
                 'demo-000003': show('demo-000003', 'next', 'todo')}
        self.assertEqual(self.row(self.snapshot(shows))['assessment'], 'ambiguous')

    def test_review_malformed_path_and_host_return_diagnostics_not_exceptions(self):
        for fields in [dict(path=[]), dict(host=[]), dict(path={})]:
            raw = json.loads(retained('.worktrees/feature')[10:]); raw.update(fields)
            payload = inventory.build(self.snapshot({'demo-000001': show(notes=self.notes + [note('retained: ' + json.dumps(raw))])}))
            row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
            self.assertEqual(row['assessment'], 'ambiguous')
            self.assertTrue(payload['complete'])
            self.assertTrue(any(d['code'] == 'invalid_retention' for d in payload['diagnostics']))

    def test_park_without_next_step_has_a_concrete_action_and_explicit_unknown(self):
        parked = show(status='todo', notes=[note('started')])
        parked['park'] = dict(owner='feature', waiting_on='agent')
        row = self.row(self.snapshot({'demo-000001': parked}))
        self.assertEqual(row['assessment'], 'active')
        self.assertIsInstance(row['next_action'], str)
        self.assertTrue(row['next_action'].strip())
        self.assertIn('park_next_action_unknown', row['unknowns'])

    def test_review_multiline_conditional_transfer_stays_ambiguous(self):
        sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                             purpose='If approved:\nTransferred to demo-000002'), '2026-10-04T00:00:00Z')
        shows = {'demo-000001': show(notes=self.notes + [sent]),
                 'demo-000002': show('demo-000002', 'other', notes=[
                     note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                 'demo-000003': show('demo-000003', 'next', 'todo')}
        row = self.row(self.snapshot(shows))
        self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_review_multiline_retention_and_blockers_cannot_become_omissions(self):
        for phrase, expected in [('Cleanup retained for follow-up', 'retained'),
                                 ('Cleanup blocked by filesystem permissions', 'blocked_cleanup')]:
            with self.subTest(phrase=phrase):
                notes = [note('started'), note('Merged ' + self.carrier + ' into main\n' + phrase)]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual(row['assessment'], expected)
                self.assertNotEqual(row['assessment'], 'suspected_omission')

    def test_review_wrapped_retention_and_prefixed_uncertainty_assessments(self):
        for word in ('retained', 'deferred'):
            notes = self.notes + [note('Cleanup ' + word + '\nuntil follow-up is complete')]
            with self.subTest(word=word):
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual((row['assessment'], row['finding']), ('retained', False))
        for prefix in ('Only if approved:', 'Example:'):
            with self.subTest(prefix=prefix):
                notes = [note('started'), note(prefix + '\nMerged ' + self.carrier + ' into main')]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual(row['assessment'], 'unknown')
                self.assertEqual(row['reasons'], ['integration_evidence_missing'])

    def test_review_future_actions_and_prefixed_following_conditions(self):
        for phrase, expected in [('Cleanup retained. Will remove after follow-up.', 'retained'),
                                 ('Cleanup deferred. Will remove after follow-up.', 'retained'),
                                 ('Cleanup blocked by filesystem permissions. Will retry after repair.', 'blocked_cleanup')]:
            with self.subTest(phrase=phrase):
                row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(phrase)])}))
                self.assertEqual(row['assessment'], expected)
        for condition in ('only if approved', 'but only if approved'):
            with self.subTest(condition=condition, evidence='integration'):
                notes = [note('started'), note('Merged ' + self.carrier + ' into main\n' + condition)]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual(row['reasons'], ['integration_evidence_missing'])
            sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                 purpose='Transferred to demo-000002\n' + condition), '2026-10-04T00:00:00Z')
            shows = {'demo-000001': show(notes=self.notes + [sent]),
                     'demo-000002': show('demo-000002', 'other', notes=[
                         note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                     'demo-000003': show('demo-000003', 'next', 'todo')}
            with self.subTest(condition=condition, evidence='transfer'):
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_uncertain_integration_and_transfer_remain_unestablished(self):
        claims = ['We may have\nMerged {sha} into main', 'We might have\nMerged {sha} into main',
                  'Perhaps we\nMerged {sha} into main', 'It is possible we merged {sha} into main',
                  'Merged {sha} into main; if approved']
        purposes = ['We may have\nTransferred to demo-000002',
                    'We might have\nTransferred to demo-000002',
                    'Perhaps we\nTransferred to demo-000002',
                    'It is possible we\nTransferred to demo-000002',
                    'Transferred to demo-000002; if approved']
        for claim in claims:
            with self.subTest(claim=claim):
                notes = [note('started'), note(claim.format(sha=self.carrier))]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual((row['assessment'], row['reasons']), ('unknown', ['integration_evidence_missing']))
        for purpose in purposes:
            sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                 purpose=purpose), '2026-10-04T00:00:00Z')
            shows = {'demo-000001': show(notes=self.notes + [sent]),
                     'demo-000002': show('demo-000002', 'other', notes=[
                         note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                     'demo-000003': show('demo-000003', 'next', 'todo')}
            with self.subTest(purpose=purpose):
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_clause_context_preserves_independent_retention_and_blockers(self):
        cases = [
            ('We will wait for review\nCleanup retained for follow-up', 'retained'),
            ('Will recheck after repair\nCleanup blocked by filesystem permissions', 'blocked_cleanup'),
            ('We will try again later; Cleanup deferred until follow-up', 'retained'),
            ('Cleanup retained for follow-up; if approved, we will remove the worktree', 'retained'),
            ('Cleanup blocked by permissions; once access returns, we will retry', 'blocked_cleanup'),
            ('Perhaps we\nmerged {sha} into main; Cleanup retained for follow-up', 'retained')]
        for text, want in cases:
            with self.subTest(text=text):
                notes = self.notes + [note(text.format(sha=self.carrier))]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual(row['assessment'], want)
        notes = [note('started'), note('Merged ' + self.carrier + ' into main; if approved, we will remove the worktree')]
        self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')

    def test_wrapped_semicolon_conditions_cannot_establish_integration_or_transfer(self):
        for separator in (';\n', '; \n'):
            with self.subTest(separator=separator, evidence='integration'):
                notes = [note('started'), note('Merged ' + self.carrier + ' into main' + separator + 'if approved')]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual((row['assessment'], row['reasons']), ('unknown', ['integration_evidence_missing']))
            sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                 purpose='Transferred to demo-000002' + separator + 'if approved'), '2026-10-04T00:00:00Z')
            shows = {'demo-000001': show(notes=self.notes + [sent]),
                     'demo-000002': show('demo-000002', 'other', notes=[
                         note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                     'demo-000003': show('demo-000003', 'next', 'todo')}
            with self.subTest(separator=separator, evidence='transfer'):
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_extended_uncertainty_cannot_establish_positive_evidence(self):
        for prefix in ('We may now have', 'We might actually have', 'If approved, we will record:'):
            with self.subTest(prefix=prefix, evidence='integration'):
                notes = [note('started'), note(prefix + '\nMerged ' + self.carrier + ' into main')]
                row = self.row(self.snapshot({'demo-000001': show(notes=notes)}))
                self.assertEqual(row['reasons'], ['integration_evidence_missing'])
            sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                 purpose=prefix + '\nTransferred to demo-000002'), '2026-10-04T00:00:00Z')
            shows = {'demo-000001': show(notes=self.notes + [sent]),
                     'demo-000002': show('demo-000002', 'other', notes=[
                         note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                     'demo-000003': show('demo-000003', 'next', 'todo')}
            with self.subTest(prefix=prefix, evidence='transfer'):
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))
        for intent in ('Cleanup retained for follow-up', 'Cleanup blocked by permissions'):
            with self.subTest(intent=intent):
                notes = self.notes + [note('If approved, we will record:\n' + intent)]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')

    def test_wrapped_predicates_and_independent_conditional_plans_keep_intent(self):
        cases = [('We will remove what we have\nCleanup retained for follow-up', 'retained'),
                 ('We will\nwait for review\nCleanup retained for follow-up', 'retained'),
                 ('We may have\nwaited for review; Cleanup retained for follow-up', 'retained'),
                 ('We will\nretry after repair\nCleanup blocked by permissions', 'blocked_cleanup'),
                 ('Cleanup retained for follow-up; if approved, we will\nremove the worktree', 'retained'),
                 ('Cleanup retained for follow-up; once approved, remove the worktree', 'retained')]
        for text, want in cases:
            with self.subTest(text=text):
                row = self.row(self.snapshot({'demo-000001': show(notes=self.notes + [note(text)])}))
                self.assertEqual(row['assessment'], want)

    def test_wrapped_implementation_operand_retains_uncertainty(self):
        git(self.f, 'reset', '--hard', self.witness)
        (self.work / 'tasks').mkdir(exist_ok=True)
        (self.work / 'tasks/tail.md').write_text('record only\n')
        git(self.f, 'add', 'tasks/tail.md', cwd=self.work); git(self.f, 'commit', '-qm', 'chore: records', cwd=self.work)
        git(self.f, 'merge', '--ff-only', 'feature')
        for prefix, want in [('Maybe implementation commit', 'unknown'), ('Implementation commit', 'suspected_omission')]:
            with self.subTest(prefix=prefix):
                notes = [note('started'), note('Merged into main'), note(prefix + '\n' + self.witness)]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], want)

    def test_irregular_modifiers_and_empty_conditional_consequents_cannot_prove_delivery(self):
        claims = ['We may\nwell have\nMerged {sha} into main',
                  'Merged {sha} into main; if approved, of course',
                  'If approved, with permission\nMerged {sha} into main']
        for claim in claims:
            with self.subTest(claim=claim):
                notes = [note('started'), note(claim.format(sha=self.carrier))]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['reasons'], ['integration_evidence_missing'])
        for purpose in ['We may\nwell have\nTransferred to demo-000002',
                        'Transferred to demo-000002; if approved, of course']:
            sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                 purpose=purpose), '2026-10-04T00:00:00Z')
            shows = {'demo-000001': show(notes=self.notes + [sent]),
                     'demo-000002': show('demo-000002', 'other', notes=[
                         note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                     'demo-000003': show('demo-000003', 'next', 'todo')}
            with self.subTest(purpose=purpose):
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))
        notes = self.notes + [note('Cleanup retained for follow-up; if approved, of course')]
        self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')

    def test_explicit_facts_after_future_prose_still_prove_delivery(self):
        for separator in ('\n', '; '):
            with self.subTest(separator=separator):
                notes = [note('started'), note('We will check what landed' + separator + 'Merged ' + self.carrier + ' into main')]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')
        git(self.f, 'reset', '--hard', self.witness)
        (self.work / 'tasks').mkdir(exist_ok=True); (self.work / 'tasks/tail.md').write_text('record only\n')
        git(self.f, 'add', 'tasks/tail.md', cwd=self.work); git(self.f, 'commit', '-qm', 'chore: records', cwd=self.work)
        git(self.f, 'merge', '--ff-only', 'feature')
        notes = [note('started'), note('Merged into main'),
                 note('We will inspect the files\nThe change was implemented at ' + self.witness)]
        self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')

    def test_split_cleanup_intent_is_not_an_unexplained_resource(self):
        for text, want in [('Cleanup\nretained for follow-up', 'retained'),
                           ('Cleanup:\nblocked by permissions', 'blocked_cleanup'),
                           ('Cleanup\nblocked until permission returns', 'blocked_cleanup')]:
            with self.subTest(text=text):
                notes = self.notes + [note(text)]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], want)

    def test_post_auxiliary_modifiers_cannot_prove_delivery_or_transfer(self):
        for adverb in ('indeed', 'almost'):
            with self.subTest(adverb=adverb):
                notes = [note('started'), note(f'We may have {adverb}\nMerged {self.carrier} into main')]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['reasons'], ['integration_evidence_missing'])
                sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                     purpose=f'We may have {adverb}\nTransferred to demo-000002'), '2026-10-04T00:00:00Z')
                shows = {'demo-000001': show(notes=self.notes + [sent]),
                         'demo-000002': show('demo-000002', 'other', notes=[
                             note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                         'demo-000003': show('demo-000003', 'next', 'todo')}
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_wrapped_verbal_implementation_assertion_still_proves_delivery(self):
        git(self.f, 'reset', '--hard', self.witness)
        (self.work / 'tasks').mkdir(exist_ok=True); (self.work / 'tasks/tail.md').write_text('record only\n')
        git(self.f, 'add', 'tasks/tail.md', cwd=self.work); git(self.f, 'commit', '-qm', 'chore: records', cwd=self.work)
        git(self.f, 'merge', '--ff-only', 'feature')
        for assertion in ('The change was\nimplemented at ', 'The change was implemented\nat ',
                          'The change had been implemented at ', 'The change is now implemented at '):
            with self.subTest(assertion=assertion):
                notes = [note('started'), note('Merged into main'),
                         note('We will inspect the files\n' + assertion + self.witness)]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['assessment'], 'suspected_omission')

    def test_modifier_only_tail_cannot_prove_delivery_or_transfer(self):
        for tail in ('almost certainly', 'indeed already'):
            with self.subTest(tail=tail):
                notes = [note('started'), note(f'We may have {tail}\nMerged {self.carrier} into main')]
                self.assertEqual(self.row(self.snapshot({'demo-000001': show(notes=notes)}))['reasons'], ['integration_evidence_missing'])
                sent = note(retained('.worktrees/feature', state='released', next_owner='none', cleanup_trigger='none',
                                     purpose=f'We may have {tail}\nTransferred to demo-000002'), '2026-10-04T00:00:00Z')
                shows = {'demo-000001': show(notes=self.notes + [sent]),
                         'demo-000002': show('demo-000002', 'other', notes=[
                             note(retained(str(self.work), next_owner='task:demo-000003'), '2026-10-03T00:00:00Z')]),
                         'demo-000003': show('demo-000003', 'next', 'todo')}
                row = self.row(self.snapshot(shows))
                self.assertEqual((row['assessment'], row['finding']), ('ambiguous', True))

    def test_open_task_post_start_integration_and_negative_controls(self):
        base = git(self.f, 'rev-parse', 'HEAD~1')
        git(self.f, 'reset', '--hard', base)
        git(self.f, 'merge', '--no-ff', 'feature', '-qm', 'Merge pull request #1', date='2026-10-04T00:00:00+00:00')
        carrier = git(self.f, 'rev-parse', 'HEAD')
        git(self.f, 'update-ref', 'refs/remotes/origin/main', carrier)
        git(self.f, 'reset', '--hard', base)
        pr_notes = [
            note('started', '2026-10-02T00:00:00Z'),
            note('Opened PR at ' + self.witness, '2026-10-03T11:00:00Z'),
            note('parked (waiting on user, review): wait for PR', '2026-10-03T12:00:00Z'),
        ]
        # 1. Linked present worktree with open doing task whose PR merged after park_ms.
        linked = show('demo-000001', 'feature', 'doing', notes=pr_notes)
        linked['park'] = dict(host=socket.gethostname(), owner='feature', worktree=str(self.work),
                              waiting_on='user', reason='review', next_step='wait for PR')
        row = self.row(self.snapshot({'demo-000001': linked}))
        self.assertEqual((row['assessment'], row['confidence'], row['finding']), ('review', 'medium', True))
        self.assertEqual(row['reasons'], ['merged_work_task_open'])
        self.assertEqual(row['next_owner'], 'task:demo-000001')

        # 2. Unlinked main-parked present worktree associated via non-first-parent commit ancestry.
        unlinked = show('demo-000001', 'main', 'doing', notes=pr_notes)
        unlinked['park'] = dict(host=socket.gethostname(), owner='main', worktree=str(self.f['code_root']),
                                waiting_on='user', reason='review', next_step='wait for PR')
        payload = inventory.build(self.snapshot({'demo-000001': unlinked}))
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual((row['assessment'], row['confidence'], row['finding']), ('review', 'medium', True))
        self.assertEqual(row['reasons'], ['merged_work_task_open'])
        self.assertEqual(row['tasks'][0]['id'], 'demo-000001')
        self.assertEqual(payload['open_integrated_tasks'], [])

        # 3. Negative control: fresh 0-commit worktree detached or branched at origin/main citing earlier commit.
        zero = self.f['code_root'] / '.worktrees/zero'
        git(self.f, 'worktree', 'add', '-qb', 'zero-branch', str(zero), carrier)
        zero_task = show('demo-000002', 'zero-branch', 'doing', notes=pr_notes)
        zero_task['park'] = dict(host=socket.gethostname(), owner='zero-branch', worktree=str(zero),
                                 waiting_on='user', reason='review', next_step='audit baseline')
        zero_row = self.row(self.snapshot({'demo-000001': unlinked, 'demo-000002': zero_task}), path=zero)
        self.assertEqual((zero_row['assessment'], zero_row['reasons']), ('active', ['associated_open_work']))
        git(self.f, 'worktree', 'remove', '--force', str(zero))
        git(self.f, 'branch', '-D', 'zero-branch')

        # 4. Negative control: open doing task re-parked AFTER its commit merged (witness_integration_ms <= last_lifecycle_ms).
        reparked = show('demo-000001', 'feature', 'doing', notes=pr_notes + [
            note('parked (waiting on user, review): staging repro after merge', '2026-10-04T12:00:00Z'),
        ])
        reparked['park'] = dict(host=socket.gethostname(), owner='feature', worktree=str(self.work),
                                waiting_on='user', reason='review', next_step='staging repro after merge')
        reparked_payload = inventory.build(self.snapshot({'demo-000001': reparked}))
        reparked_row = next(r for r in reparked_payload['rows'] if r['resource']['path'] == str(self.work))
        self.assertEqual((reparked_row['assessment'], reparked_row['reasons']), ('active', ['associated_open_work']))
        self.assertEqual(reparked_payload['open_integrated_tasks'], [])

        # 5. Negative control: open umbrella task (children non-empty or lane=True).
        umbrella = copy.deepcopy(linked)
        umbrella['children'] = [{'id': 'demo-000009', 'status': 'doing'}]
        umbrella_row = self.row(self.snapshot({'demo-000001': umbrella}))
        self.assertEqual((umbrella_row['assessment'], umbrella_row['reasons']), ('active', ['associated_open_work']))

        # 6. Removed-worktree open doing task with post-park merge on origin/main -> open_integrated_tasks.
        git(self.f, 'worktree', 'remove', '--force', str(self.work))
        git(self.f, 'branch', '-D', 'feature')
        removed_snap = self.snapshot({'demo-000001': unlinked})
        removed_payload = inventory.build(removed_snap)
        self.assertEqual(len(removed_payload['open_integrated_tasks']), 1)
        item = removed_payload['open_integrated_tasks'][0]
        self.assertEqual((item['project'], item['task_id'], item['assessment'], item['finding']),
                         ('demo', 'demo-000001', 'review', True))
        self.assertEqual(item['reasons'], ['merged_work_task_open'])
        self.assertEqual(item['witnesses'], [self.witness])
        rendered = inventory.render(removed_payload)
        self.assertIn('merged_work_task_open', rendered)
        self.assertIn('demo-000001', rendered)
        no_claims = copy.deepcopy(removed_snap); no_claims['claims'] = None
        self.assertEqual(inventory.build(no_claims)['open_integrated_tasks'], [])
        divergent = copy.deepcopy(removed_snap); divergent['tasks']['demo-000001']['divergent'] = ['other']
        self.assertEqual(inventory.build(divergent)['open_integrated_tasks'], [])
        unstable = copy.deepcopy(removed_snap); unstable['tasks']['demo-000001']['unstable'] = True
        self.assertEqual(inventory.build(unstable)['open_integrated_tasks'], [])
        unverified_claim = copy.deepcopy(removed_snap)
        unverified_claim['claims'] = [{'id': 'demo-000001', 'live': False, 'unverified': 'probe_failed'}]
        self.assertEqual(inventory.build(unverified_claim)['open_integrated_tasks'], [])
