"""Fresh snapshot collection must preserve data and fail visibly at each boundary."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.cleanup import _sources
from support.cleanup_fixtures import fixture, git, feature, show, note, retained, fingerprint, START


class Sources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); self.f = fixture(self.root)

    def collect(self, project='demo', **kwargs):
        return _sources.collect(self.f['env'], project, run=kwargs.get('run', self.f['run']),
                               clock=lambda: 10_000_000)

    def test_git_facts_deadlines_and_read_only_preservation(self):
        f = self.f; work, witness, carrier = feature(f)
        git(f, 'branch', 'branch-only')
        f['write_tasks']({'demo-000001': show(notes=[note('started'), note('landed on main (merge ' + carrier + ')')])})
        for name in ('timing.log', 'harness.jsonl', 'state/index.sqlite'):
            (self.root / name).write_text('unchanged fixture input')
        before = fingerprint(self.root)
        snap = self.collect()
        self.assertEqual(before, fingerprint(self.root))
        self.assertEqual((snap['started_at_ms'], snap['finished_at_ms']), (10, 10))
        row = next(x for x in snap['resources'] if x['path'] == str(work))
        self.assertEqual(row['status'], dict(state='known', tracked=[], untracked=[], ignored=['.cache/']))
        self.assertTrue(row['reachable'])
        branch = next(x for x in snap['resources'] if x['ref'] == 'refs/heads/branch-only')
        self.assertEqual(branch['status']['state'], 'not_applicable')
        proof = next(p for p in snap['proofs'] if p['kind'] == 'integration' and p['resource'] == str(work))
        self.assertEqual(proof['carrier_sha'], carrier)
        self.assertEqual(proof['witnesses'], [witness])
        self.assertEqual(proof['implementation_files'], ['app.py'])
        self.assertTrue(proof['witness_time_valid'][witness])
        self.assertEqual(proof['witness_start_ms'], 1790899200000)
        for argv, timeout in f['calls']:
            if argv[0] == 'tasks':
                self.assertEqual(timeout, 30)
            else:
                self.assertEqual(timeout, 5 if 'status' in argv else 10)
                self.assertIn('--no-optional-locks', argv)
                self.assertIn('core.fsmonitor=false', argv)
        self.assertFalse(any(d['kind'] == 'coverage' for d in snap['diagnostics']), snap['diagnostics'])

    def test_checkpoint_bases_never_reach_git_resolution(self):
        feature(self.f)
        cases = json.loads((Path(__file__).parents[1] / 'fixtures/cleanup_cases.json').read_text())
        for case in cases[4:]:
            self.f['write_tasks']({'demo-000001': show(notes=[note(case['text'])])})
            self.f['calls'].clear()
            snap = self.collect()
            self.assertEqual(snap['proofs'], [], case['name'])
            self.assertEqual(len(snap['tasks']['demo-000001']['evidence'].get('checkpoints', [])), 1)
            self.assertFalse(any(any(sha in arg for arg in argv) for argv, _ in self.f['calls']
                                 for sha in ('a'*40, 'b'*40, 'c'*40)))

    def test_every_record_read_once_even_closed_without_resource(self):
        f = self.f
        anchor = json.loads((Path(__file__).parents[1] / 'fixtures/cleanup_cases.json').read_text())[2]['task']
        anchor = {**anchor, 'id': 'demo-000001', 'updated': '2026-10-04T00:00:00Z'}
        f['write_tasks']({'demo-000001': {'task': anchor, 'warnings': []},
                          'demo-000002': show('demo-000002', 'main', notes=[note(retained('$WORK_ROOT/report', kind='evidence', sha256='a'*64))]),
                          'demo-000003': show('demo-000003', 'other', 'todo')})
        snap = self.collect(); c = snap['projects'][0]['collection']
        self.assertEqual((c['task_ids'], c['task_copies'], c['full_reads'], c['failed_full_reads']), (3, 3, 3, 0))
        self.assertGreaterEqual(c['full_read_ms'], 0); self.assertGreaterEqual(c['elapsed_ms'], 0)
        self.assertEqual(len([a for a, _ in f['calls'] if 'show' in a]), 3)
        self.assertEqual(snap['tasks']['demo-000001']['evidence']['cleanup'][1]['kind'], 'blocker_resolved')
        self.assertEqual(len(snap['tasks']['demo-000002']['evidence']['retained']), 1)

    def test_status_failure_is_row_local_and_claims_failure_global(self):
        work, _, _ = feature(self.f)
        def run(argv, **kwargs):
            if 'status' in argv and str(work) in argv:
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            return self.f['run'](argv, **kwargs)
        snap = self.collect(run=run)
        affected = next(x for x in snap['resources'] if x['path'] == str(work))
        root = next(x for x in snap['resources'] if x['flags']['comparison'])
        self.assertEqual(affected['status']['state'], 'unknown')
        self.assertIsNone(affected['status']['tracked'])
        self.assertEqual(root['status']['state'], 'known')
        self.assertTrue(snap['projects'][0]['coverage']['git'])
        self.assertEqual(snap['diagnostics'][0]['resource'], str(work))
        self.f['data']['responses']['claims'] = {'error': {'kind': 'fixture_failure'}}; self.f['save']()
        snap = self.collect()
        self.assertIsNone(snap['claims'])
        self.assertFalse(snap['projects'][0]['coverage']['claims'])

    def test_claim_liveness_is_preserved_not_recomputed(self):
        claims = [dict(id='demo-000001', prefix='demo', live=live, owner='feature',
                       session='fixture', host=socket.gethostname(), worktree=str(self.f['code_root']), **extra)
                  for live, extra in [(True, {}), (True, {'unverified': 'PID unavailable'}), (False, {})]]
        self.f['data']['claims'] = claims; self.f['save']()
        self.assertEqual(self.collect()['claims'], claims)

    def test_alias_filter_invalid_filter_and_other_project_not_read(self):
        override = self.root / 'resolve.json'
        override.write_text(json.dumps({'old': dict(kind='prefix', status='resolved', prefix='demo', root=str(self.f['code_root']))}))
        self.f['env']['FAKE_RESOLVE'] = str(override)
        self.assertEqual([p['prefix'] for p in self.collect('old')['projects']], ['demo'])
        with self.assertRaises(_sources.InvalidProject): self.collect('bad')
        registry = Path(self.f['env']['XDG_CONFIG_HOME']) / 'tasks/projects.toml'
        registry.write_text(registry.read_text() + 'other = ' + json.dumps(str(self.root / 'unreachable')) + '\n')
        self.f['calls'].clear(); self.collect()
        self.assertFalse(any(str(self.root / 'unreachable') in a for a, _ in self.f['calls']))

    def test_newest_copy_tie_divergence_and_identical_copy_skip(self):
        work, _, _ = feature(self.f)
        old = show(owner='main', notes=[note('started')])
        new = show(notes=[note('started'), note('Cleanup retained for review')])
        new['task']['updated'] = '2026-10-05T00:00:00Z'
        self.f['data']['shows'][str(work)] = {'demo-000001': new}
        self.f['write_tasks']({'demo-000001': old})
        snap = self.collect(); t = snap['tasks']['demo-000001']
        self.assertEqual(t['checkout'], str(work)); self.assertFalse(t['divergent'])
        self.assertEqual(snap['projects'][0]['collection']['full_reads'], 2)
        old['task']['notes'].append(note('Cleanup blocked by fixture'))
        self.f['write_tasks']({'demo-000001': old})
        self.assertTrue(self.collect()['tasks']['demo-000001']['divergent'])
        self.f['data']['shows'][str(work)] = {'demo-000001': old}
        self.f['write_tasks']({'demo-000001': old})
        snap = self.collect()
        self.assertEqual(snap['tasks']['demo-000001']['checkout'], str(self.f['code_root']))
        self.assertEqual(snap['projects'][0]['collection']['full_reads'], 1)

    def test_checkpoint_stamp_divergence_and_unhashable_stamp_preservation(self):
        from obs.cleanup import inventory
        work, _, _ = feature(self.f)
        text = 'retention checkpoint: incomplete; observed 2026-10-30T12:00:00Z on host-a; Next: check.'
        base_stamp = dict(harness_session='codex:a', harness_session_source='CODEX_THREAD_ID')

        def check_pair(chosen_notes, alt_notes):
            chosen_env = show(owner='feature', notes=chosen_notes)
            chosen_env['task']['updated'] = '2026-10-05T00:00:00Z'
            alt_env = show(owner='main', notes=alt_notes)
            self.f['data']['shows'][str(work)] = {'demo-000001': chosen_env}
            self.f['write_tasks']({'demo-000001': alt_env})
            snap = self.collect()
            built = inventory.build(snap)
            return snap['tasks']['demo-000001'], built['retention_checkpoints']

        # Matching checkpoint stamps (and absent vs explicit null) do not diverge even when
        # task metadata/by differs so raw bytes are distinct.
        for chosen_extra, alt_extra in [
            (base_stamp, dict(base_stamp)),
            ({}, dict(harness_session=None, harness_session_source=None)),
            (dict(harness_session=['raw', {'k': 1}], harness_session_source={'s': [2]}),
             dict(harness_session=['raw', {'k': 1}], harness_session_source={'s': [2]})),
        ]:
            with self.subTest(matching=(chosen_extra, alt_extra)):
                alt_note = note(text, **alt_extra)
                alt_note['by'] = 'other-author'
                entry, checkpoints = check_pair([note(text, **chosen_extra)], [alt_note])
                self.assertEqual(entry['checkout'], str(work))
                self.assertEqual(entry['divergent'], [])
                self.assertEqual(checkpoints[0]['unknowns'], [])
                self.assertEqual(checkpoints[0]['harness_session'], chosen_extra.get('harness_session'))
                self.assertEqual(checkpoints[0]['harness_session_source'], chosen_extra.get('harness_session_source'))

        # Ordinary notes ignore stamp differences when (at, text) match.
        entry, checkpoints = check_pair(
            [note('Cleanup retained for review', **base_stamp)],
            [note('Cleanup retained for review', harness_session='codex:b',
                  harness_session_source='CLAUDE_CODE_SESSION_ID')])
        self.assertEqual(entry['divergent'], [])
        self.assertEqual(checkpoints, [])

        # Varying either checkpoint stamp field (including present vs absent/null and unhashable JSON)
        # flags task_copy_divergence while keeping the selected copy's raw stamp values.
        for alt_extra in [
            dict(harness_session='codex:b', harness_session_source='CODEX_THREAD_ID'),
            dict(harness_session=None, harness_session_source='CODEX_THREAD_ID'),
            dict(harness_session_source='CODEX_THREAD_ID'),
            dict(harness_session='codex:a', harness_session_source='CLAUDE_CODE_SESSION_ID'),
            dict(harness_session='codex:a', harness_session_source=None),
            dict(harness_session='codex:a'),
            {},
            dict(harness_session=['other'], harness_session_source='CODEX_THREAD_ID'),
            dict(harness_session='codex:a', harness_session_source={'other': 1}),
        ]:
            with self.subTest(divergent=alt_extra):
                entry, checkpoints = check_pair([note(text, **base_stamp)], [note(text, **alt_extra)])
                self.assertEqual(entry['checkout'], str(work))
                self.assertEqual(entry['divergent'], [str(self.f['code_root'])])
                self.assertEqual(checkpoints[0]['unknowns'], ['task_copy_divergence'])
                self.assertEqual(checkpoints[0]['harness_session'], 'codex:a')
                self.assertEqual(checkpoints[0]['harness_session_source'], 'CODEX_THREAD_ID')

        # Reverse direction: chosen copy has absent/null attribution while alternate copy has a stamp.
        for chosen_extra, alt_extra in [
            ({}, dict(harness_session='codex:a')),
            (dict(harness_session=None), dict(harness_session='codex:a')),
            ({}, dict(harness_session_source='CODEX_THREAD_ID')),
            (dict(harness_session_source=None), dict(harness_session_source='CODEX_THREAD_ID')),
        ]:
            with self.subTest(reverse=(chosen_extra, alt_extra)):
                entry, checkpoints = check_pair([note(text, **chosen_extra)], [note(text, **alt_extra)])
                self.assertEqual(entry['divergent'], [str(self.f['code_root'])])
                self.assertEqual(checkpoints[0]['unknowns'], ['task_copy_divergence'])

    def test_single_record_layouts_read_record_home_once(self):
        feature(self.f)
        records = self.root / 'records'; records.mkdir()
        self.f['records_root'] = records
        self.f['write_tasks']({'demo-000001': show()})
        override = self.root / 'projects.json'; self.f['env']['FAKE_PROJECTS'] = str(override)
        for kind in ('detached', 'linked'):
            override.write_text(json.dumps({'demo': {'records': str(records), 'root': str(records),
                                                       'checkout': str(self.f['code_root']), 'kind': kind}}))
            self.f['calls'].clear(); snap = self.collect()
            self.assertEqual(snap['projects'][0]['collection']['full_reads'], 1)
            lists = [a for a, _ in self.f['calls'] if 'list' in a and a[0] == 'tasks']
            self.assertEqual(len(lists), 1); self.assertIn(str(records), lists[0])

    def test_malformed_or_warning_sources_fail_visibly(self):
        f = self.f; f['write_tasks']({'demo-000001': show()})
        for response in [[], {'tasks': [], 'warnings': ['fixture warning']}, {'tasks': 'wrong'}]:
            f['data']['responses'][str(f['code_root']) + ':list'] = response; f['save']()
            snap = self.collect()
            self.assertFalse(snap['projects'][0]['coverage']['tasks'])
            self.assertTrue(any(d['kind'] == 'coverage' for d in snap['diagnostics']))
        del f['data']['responses'][str(f['code_root']) + ':list']
        f['data']['shows'][str(f['code_root'])]['demo-000001']['warnings'] = ['fixture show warning']; f['save']()
        snap = self.collect()
        self.assertEqual(snap['projects'][0]['collection']['failed_full_reads'], 1)
        self.assertEqual(snap['tasks']['demo-000001']['evidence'],
                         dict(retained=[], cleanup=[], commits=[], notes=[], checkpoints=[]))
        self.assertFalse(snap['projects'][0]['coverage']['tasks'])

    def retire(self, retired, warning):
        """Mark demo retired in the catalog and have its list and show carry `warning`."""
        f = self.f; override = self.root / 'projects.json'; f['env']['FAKE_PROJECTS'] = str(override)
        override.write_text(json.dumps({'demo': {'retired': retired}}))
        shown = show(notes=[note('started'), note(retained('$WORK_ROOT/report', kind='evidence', sha256='a' * 64))])
        shown['warnings'] = list(warning)
        f['write_tasks']({'demo-000001': shown})
        f['data']['list_warnings'] = {str(f['code_root']): list(warning)}; f['save']()

    def test_retired_project_records_are_read_and_the_retirement_stays_visible(self):
        for retired, notice in [
                ({'date': '2026-10-04', 'successor': 'demo2', 'reason': 'superseded'},
                 'demo is retired (2026-10-04); successor demo2'),
                ({'date': '2026-10-04'}, 'demo is retired (2026-10-04)')]:
            for project in ('demo', None):
                with self.subTest(notice=notice, project=project):
                    self.retire(retired, [notice])
                    snap = self.collect(project)
                    p = snap['projects'][0]
                    self.assertEqual((p['coverage']['tasks'], p['collection']['full_reads'],
                                      p['collection']['failed_full_reads']), (True, 1, 0))
                    self.assertEqual(len(snap['tasks']['demo-000001']['evidence']['retained']), 1)
                    self.assertFalse(any(d['kind'] == 'coverage' for d in snap['diagnostics']), snap['diagnostics'])
                    self.assertEqual([(d['kind'], d['code'], d['project'], d['detail'])
                                      for d in snap['diagnostics']],
                                     [('info', 'project_retired', 'demo', notice)])

    def test_a_retired_project_without_the_advisory_still_reads_and_notes_retirement(self):
        self.retire({'date': '2026-10-04'}, [])
        snap = self.collect()
        self.assertTrue(snap['projects'][0]['coverage']['tasks'])
        self.assertEqual([d['code'] for d in snap['diagnostics']], ['project_retired'])

    def test_other_warnings_on_a_retired_or_active_project_still_fail_closed(self):
        retired = {'date': '2026-10-04', 'successor': 'demo2'}
        notice = 'demo is retired (2026-10-04); successor demo2'
        for name, metadata, list_warnings, show_warnings in [
                ('mixed', retired, [notice, 'unrelated'], [notice]),
                ('repeated', retired, [notice, notice], [notice]),
                ('another project', retired, ['other is retired (2026-10-04); successor demo2'], [notice]),
                ('wrong date', retired, ['demo is retired (2026-10-05); successor demo2'], [notice]),
                ('wrong successor', retired, ['demo is retired (2026-10-04); successor demo3'], [notice]),
                ('missing successor', retired, ['demo is retired (2026-10-04)'], [notice]),
                ('active project', None, [notice], [notice]),
                ('show only', retired, [notice], [notice, 'unrelated'])]:
            with self.subTest(name):
                if metadata is None:
                    self.f['env'].pop('FAKE_PROJECTS', None)
                    self.retire(retired, [])
                    self.f['env'].pop('FAKE_PROJECTS')
                    self.f['data']['list_warnings'] = {str(self.f['code_root']): list_warnings}
                    self.f['data']['shows'][str(self.f['code_root'])]['demo-000001']['warnings'] = show_warnings
                    self.f['save']()
                else:
                    self.retire(metadata, list_warnings)
                    self.f['data']['shows'][str(self.f['code_root'])]['demo-000001']['warnings'] = show_warnings
                    self.f['save']()
                snap = self.collect()
                self.assertFalse(snap['projects'][0]['coverage']['tasks'])
                self.assertTrue(any(d['kind'] == 'coverage' for d in snap['diagnostics']), snap['diagnostics'])

    def test_malformed_retirement_metadata_fails_the_project_closed(self):
        for metadata in [{'date': 5}, {'successor': 'demo2'}, 'retired', {'date': '2026-10-04', 'successor': 7}]:
            with self.subTest(metadata=metadata):
                self.retire(metadata, ['demo is retired (2026-10-04)'])
                snap = self.collect()
                self.assertFalse(snap['projects'][0]['coverage']['tasks'])
                self.assertIn('tasks_retirement_unreadable', [d['code'] for d in snap['diagnostics']
                                                              if d['kind'] == 'coverage'])

    def test_path_anchors_absent_leaf_dangling_foreign_and_retarget(self):
        f = self.f; code = f['code_root']; storage = self.root / 'storage'; storage.mkdir()
        (code / '.worktrees').symlink_to(storage)
        f['write_tasks']({'demo-000001': show(notes=[note(retained('.worktrees/missing')),
                                                    note(retained('.worktrees/foreign', host='foreign-host'))])})
        snap = self.collect()
        paths = {p['path']: p for p in snap['paths']}
        self.assertEqual(paths['.worktrees/missing']['presence'], 'absent')
        self.assertEqual(paths['.worktrees/foreign']['presence'], 'unknown')
        (code / '.worktrees').unlink(); (code / '.worktrees').symlink_to(self.root / 'dangling')
        self.assertEqual(next(p for p in self.collect()['paths'] if p['path'] == '.worktrees/missing')['presence'], 'unknown')
        (code / '.worktrees').unlink(); (code / '.worktrees').symlink_to(storage)
        count = []
        def retarget(argv):
            if 'for-each-ref' in argv:
                count.append(1)
                if len(count) == 2:
                    other = self.root / 'other'; other.mkdir()
                    (code / '.worktrees').unlink(); (code / '.worktrees').symlink_to(other)
        f['before'].append(retarget)
        self.assertFalse(next(p for p in self.collect()['paths'] if p['path'] == '.worktrees/missing')['stable'])

    def test_changed_ref_catalog_and_task_summary_are_not_silent(self):
        f = self.f; work, _, _ = feature(f)
        f['write_tasks']({'demo-000001': show()})
        count = []
        def change(argv):
            if 'for-each-ref' in argv:
                count.append(1)
                if len(count) == 2: git(f, 'branch', 'new-mid-read')
            if 'show' in argv and argv[0] == 'tasks':
                f['data']['shows'][str(f['code_root'])]['demo-000001']['task']['updated'] = '2026-10-05T00:00:00Z'; f['save']()
        f['before'].append(change)
        snap = self.collect()
        self.assertTrue(snap['tasks']['demo-000001'].get('unstable'))
        self.assertTrue(any(d['code'] == 'git_changed' for d in snap['diagnostics']))
        self.assertTrue(next(r for r in snap['resources'] if r['path'] == str(work))['errors'])

    def test_scrubbed_inherited_git_context_cannot_read_another_repository(self):
        other = fixture(self.root / 'unrelated')
        work, witness, carrier = feature(self.f)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + carrier)])})
        before = fingerprint(other['code_root'])
        with patch.dict(os.environ, {'GIT_DIR': str(other['code_root'] / '.git'), 'GIT_WORK_TREE': str(other['code_root'])}):
            self.f['env']['GIT_DIR'] = str(other['code_root'] / '.git')
            snap = self.collect()
        self.assertEqual(before, fingerprint(other['code_root']))
        self.assertEqual(next(r for r in snap['resources'] if r['path'] == str(work))['head'], witness)

    def test_witness_temporal_guard_is_inclusive_and_uses_first_start(self):
        work, witness, _ = feature(self.f)
        for started, expected in [('2026-10-02T00:00:00Z', True), ('2026-10-03T00:00:00Z', True),
                                  ('2026-10-03T00:00:00.001Z', False), ('2026-10-04T00:00:00Z', False)]:
            self.f['write_tasks']({'demo-000001': show(notes=[note('started', started), note('resumed', '2026-10-05T00:00:00Z'),
                                                            note('Implementation commit ' + witness), note('merged as ' + witness)])})
            proofs = [p for p in self.collect()['proofs'] if p['resource'] == str(work)]
            self.assertTrue(proofs)
            self.assertEqual(proofs[0]['witness_time_valid'][witness], expected)
        for notes in [[], [note('started', 'invalid')], [note('done'), note('started')]]:
            self.f['write_tasks']({'demo-000001': show(notes=notes + [note('Implemented at ' + witness)])})
            p = next(p for p in self.collect()['proofs'] if p['resource'] == str(work))
            self.assertIsNone(p['witness_start_ms']); self.assertEqual(p['witnesses'], [])

    def test_detached_prunable_and_multiline_lock_are_observations(self):
        import shutil
        work, _, _ = feature(self.f)
        reason = 'storage host-a\nkeep metadata'
        git(self.f, 'worktree', 'lock', '--reason', reason, str(work))
        detached = self.root / 'detached\ncheckout'
        git(self.f, 'worktree', 'add', '--detach', str(detached))
        snap = self.collect()
        self.assertEqual(next(r for r in snap['resources'] if r['path'] == str(work))['flags']['lock_reason'], reason)
        d = next(r for r in snap['resources'] if r['path'] == str(detached))
        self.assertTrue(d['flags']['detached']); self.assertIsNone(d['ref'])
        shutil.rmtree(detached)
        d = next(r for r in self.collect()['resources'] if r['path'] == str(detached))
        self.assertIsNotNone(d['flags']['prunable'])

    def test_committer_date_and_failed_date_read_are_distinct(self):
        work, witness, _ = feature(self.f)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + witness)])})
        def run(argv, **kwargs):
            if '--format=%ct' in argv:
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            return self.f['run'](argv, **kwargs)
        snap = self.collect(run=run)
        self.assertTrue(any(d['code'] == 'commit_proof_unavailable' for d in snap['diagnostics']))
        self.assertEqual(snap['proofs'][0]['witnesses'], [])
        # Committer time is after start even though author time predates it.
        env = {k: self.f['env'][k] for k in ('PATH', 'HOME', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM',
               'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL')}
        env['GIT_AUTHOR_DATE'] = '2026-10-01T00:00:00Z'
        env['GIT_COMMITTER_DATE'] = '2026-10-03T00:00:00Z'
        subprocess.run(['git', '-C', str(work), 'commit', '--amend', '--no-edit', '--date', env['GIT_AUTHOR_DATE']],
                       env=env, check=True, capture_output=True)
        amended = git(self.f, 'rev-parse', 'HEAD', cwd=work)
        git(self.f, 'merge', '--no-ff', 'feature', '-qm', 'feat: amended')
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + amended)])})
        p = next(p for p in self.collect()['proofs'] if p['resource'] == str(work))
        self.assertTrue(p['witness_time_valid'][amended])
        self.assertEqual(p['witness_commit_ms'][amended], 1790985600000)

    def test_unavailable_root_and_unresolvable_commit_stay_unknown(self):
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as deadbee')])})
        work, _, _ = feature(self.f)
        snap = self.collect()
        self.assertEqual(snap['proofs'][0]['witnesses'], [])
        self.assertIsNone(snap['proofs'][0]['resolved_sha'])
        self.assertFalse(snap['diagnostics'])
        override = self.root / 'projects.json'
        override.write_text(json.dumps({'demo': {'checkout': str(self.root / 'missing-root')}}))
        self.f['env']['FAKE_PROJECTS'] = str(override)
        snap = self.collect()
        self.assertFalse(snap['projects'][0]['coverage']['git'])
        self.assertTrue(snap['diagnostics'])

    def test_submodule_contents_are_not_executed_or_silently_called_clean(self):
        work, witness, _ = feature(self.f)
        git(self.f, 'update-index', '--add', '--cacheinfo', '160000,' + witness + ',nested', cwd=work)
        git(self.f, 'commit', '-qm', 'feat: gitlink', cwd=work)
        snap = self.collect()
        r = next(r for r in snap['resources'] if r['path'] == str(work))
        self.assertEqual(r['status']['state'], 'unknown')
        self.assertIn('submodule_status_uninspected', r['errors'])
        self.assertFalse(any('submodule' in a for a, _ in self.f['calls']))

    def test_move_observes_destination_and_unknown_local_anchor_is_coverage_gap(self):
        destination = self.f['code_root'] / '.worktrees/new'
        destination.mkdir(parents=True)
        self.f['write_tasks']({'demo-000001': show(notes=[note(retained('.worktrees/old', state='released',
            next_owner='none', cleanup_trigger='none', purpose='Moved to ".worktrees/new"'))])})
        snap = self.collect()
        self.assertEqual(next(p for p in snap['paths'] if p['path'] == '.worktrees/new')['presence'], 'present')
        (self.f['code_root'] / '.worktrees/dangling').symlink_to(self.root / 'missing-storage')
        self.f['write_tasks']({'demo-000001': show(notes=[note(retained('.worktrees/dangling/feature'))])})
        snap = self.collect()
        self.assertTrue(any(d['code'] == 'path_unavailable' for d in snap['diagnostics']))

    def test_malformed_claim_location_is_a_coverage_error_not_a_crash(self):
        self.f['data']['claims'] = [dict(id='demo-000001', prefix='demo', live=True,
                                        worktree=str(self.f['code_root']), host=['wrong type'])]
        self.f['save']()
        snap = self.collect()
        self.assertIsNone(snap['claims'])
        self.assertFalse(snap['projects'][0]['coverage']['claims'])

    def test_review_same_commit_branch_or_detached_switch_invalidates_worktree(self):
        from obs.cleanup import inventory
        work, witness, carrier = feature(self.f)
        git(self.f, 'branch', 'open-work', witness)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + carrier)]),
                              'demo-000002': show('demo-000002', 'open-work', 'todo')})
        for detached in (False, True):
            git(self.f, 'switch', 'feature', cwd=work)
            switched = []
            def change(argv):
                if str(work) in argv and 'rev-parse' in argv and not switched:
                    switched.append(True)
                    git(self.f, 'switch', *(['--detach', witness] if detached else ['open-work']), cwd=work)
            self.f['before'] = [change]
            payload = inventory.build(self.collect())
            row = next(r for r in payload['rows'] if r['resource']['path'] == str(work))
            with self.subTest(detached=detached):
                self.assertEqual(row['assessment'], 'ambiguous', detached)
                self.assertFalse(payload['complete'])
        self.f['before'] = []

    def test_review_changed_git_marker_suppresses_row_or_project_inference(self):
        from obs.cleanup import inventory
        import shutil
        work, _, carrier = feature(self.f)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + carrier)])})
        rewritten = []
        def rewrite(argv):
            if str(work) in argv and 'rev-parse' in argv and not rewritten:
                rewritten.append(True)
                marker = work / '.git'; marker.write_text(marker.read_text())
        self.f['before'] = [rewrite]
        payload = inventory.build(self.collect())
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(work))
        with self.subTest(marker='worktree'):
            self.assertFalse(payload['complete']); self.assertEqual(row['assessment'], 'ambiguous')
        swapped = []
        def replace(argv):
            if str(work) in argv and 'rev-parse' in argv and not swapped:
                swapped.append(True)
                code = self.f['code_root']
                shutil.copytree(code / '.git', code / '.git-new')
                (code / '.git').rename(code / '.git-old'); (code / '.git-new').rename(code / '.git')
        self.f['before'] = [replace]
        payload = inventory.build(self.collect())
        self.assertFalse(payload['projects'][0]['coverage']['git'])
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(work))
        self.assertEqual(row['assessment'], 'ambiguous')

    def test_malformed_project_prefix_returns_partial_snapshot(self):
        override = self.root / 'projects.json'
        override.write_text(json.dumps({'demo': {'prefix': []}}))
        self.f['env']['FAKE_PROJECTS'] = str(override)
        snapshot = self.collect()
        self.assertEqual(snapshot['projects'], [])
        self.assertEqual(snapshot['diagnostics'][0]['code'], 'projects_unavailable')
        self.assertEqual(snapshot['diagnostics'][0]['kind'], 'coverage')

    def test_malformed_consumed_task_fields_return_source_diagnostics(self):
        for field, value in [('park', ['bad']), ('owner', []), ('plan', {}), ('spec', []),
                             ('park', {'host': [], 'worktree': str(self.f['code_root'])})]:
            envelope = show()
            if field == 'park': envelope[field] = value
            else: envelope['task'][field] = value
            self.f['write_tasks']({'demo-000001': envelope})
            with self.subTest(field=field, value=value):
                snapshot = self.collect()
                self.assertFalse(snapshot['projects'][0]['coverage']['tasks'])
                self.assertIsNone(snapshot['tasks']['demo-000001']['show'])
                self.assertEqual(snapshot['projects'][0]['collection']['failed_full_reads'], 1)

    def test_review_comparison_alias_instability_suppresses_dependent_omission(self):
        from obs.cleanup import inventory
        work, _, carrier = feature(self.f)
        self.f['write_tasks']({'demo-000001': show(notes=[note('started'), note('merged as ' + carrier)])})
        alias = self.root / 'repo-alias'; alias.symlink_to(self.f['code_root'], target_is_directory=True)
        override = self.root / 'projects.json'
        override.write_text(json.dumps({'demo': dict(prefix='demo', root=str(alias),
                                                     checkout=str(alias), records=str(self.f['records_root']))}))
        self.f['env']['FAKE_PROJECTS'] = str(override)
        stable = inventory.build(self.collect())
        row = next(r for r in stable['rows'] if r['resource']['path'] == str(work))
        self.assertEqual(row['assessment'], 'suspected_omission')
        changed = []
        def replace(argv):
            if str(work) in argv and 'rev-parse' in argv and not changed:
                changed.append(True)
                replacement = self.root / 'new-alias'
                replacement.symlink_to(self.f['code_root'], target_is_directory=True)
                replacement.replace(alias)
        self.f['before'] = [replace]
        payload = inventory.build(self.collect())
        self.assertFalse(payload['complete'])
        self.assertFalse(payload['projects'][0]['coverage']['git'])
        row = next(r for r in payload['rows'] if r['resource']['path'] == str(work))
        self.assertEqual(row['assessment'], 'ambiguous')

    def test_remote_tracking_comparison_and_unlinked_commit_ancestry(self):
        base = git(self.f, 'rev-parse', 'HEAD')
        early_work = self.f['code_root'] / '.worktrees' / 'early'
        git(self.f, 'worktree', 'add', '-q', '-b', 'early', str(early_work), 'HEAD')
        (early_work / 'early.py').write_text('x = 0\n')
        git(self.f, 'add', 'early.py', cwd=early_work)
        git(self.f, 'commit', '-qm', 'early impl', cwd=early_work, date='2026-10-02T01:00:00+00:00')
        early_witness = git(self.f, 'rev-parse', 'HEAD', cwd=early_work)
        git(self.f, 'merge', '--no-ff', 'early', '-qm', 'Merge pull request #0', date='2026-10-02T06:00:00+00:00')
        git(self.f, 'worktree', 'remove', '--force', str(early_work))
        git(self.f, 'branch', '-D', 'early')
        work, witness, _ = feature(self.f, merge=False, date='2026-10-03T00:00:00+00:00')
        git(self.f, 'merge', '--no-ff', 'feature', '-qm', 'Merge pull request #1', date='2026-10-04T00:00:00+00:00')
        carrier = git(self.f, 'rev-parse', 'HEAD')
        git(self.f, 'update-ref', 'refs/remotes/origin/main', carrier)
        git(self.f, 'reset', '--hard', base)
        early_env = show('demo-000000', 'main', 'doing', notes=[
            note('started', '2026-10-02T00:00:00Z'),
            note('Opened PR at ' + early_witness, '2026-10-02T02:00:00Z'),
            note('parked (waiting on user, review): wait for PR 0', '2026-10-02T03:00:00Z'),
        ])
        envelope = show('demo-000001', 'main', 'doing', notes=[
            note('started', '2026-10-02T00:00:00Z'),
            note('Opened PR at ' + witness, '2026-10-03T11:00:00Z'),
            note('parked (waiting on user, review): wait for PR', '2026-10-03T12:00:00Z'),
        ])
        envelope['park'] = dict(host=socket.gethostname(), owner='main', worktree=str(self.f['code_root']),
                                waiting_on='user', reason='review', next_step='wait for PR')
        dropped_env = show('demo-000002', 'main', 'dropped', notes=[
            note('started', '2026-10-02T00:00:00Z'),
            note('Opened PR at ' + witness, '2026-10-03T11:00:00Z'),
        ])
        self.f['write_tasks']({'demo-000000': early_env, 'demo-000001': envelope, 'demo-000002': dropped_env})
        snap = self.collect()
        proj = snap['projects'][0]
        self.assertEqual(proj['comparison_head'], carrier)
        self.assertIn(carrier, proj['first_parent_heads'])
        self.assertNotIn(witness, proj['first_parent_heads'])
        res = next(r for r in snap['resources'] if r['path'] == str(work))
        self.assertTrue(res['reachable'])
        self.assertEqual(snap['tasks']['demo-000001']['last_lifecycle_ms'], 1791028800000)
        self.assertEqual(list(snap['tasks']['demo-000000']['commit_associations']), [])
        self.assertEqual(list(snap['tasks']['demo-000001']['commit_associations']), [str(work)])
        proof = next(p for p in snap['proofs'] if p['task_id'] == 'demo-000001' and p['resource'] == str(work))
        self.assertEqual(proof['witnesses'], [witness])
        self.assertEqual(proof['witness_integration_ms'][witness], 1791072000000)
        early_proof = next(p for p in snap['proofs'] if p['task_id'] == 'demo-000000' and p['resource'] is None)
        self.assertEqual(early_proof['witnesses'], [early_witness])
        git(self.f, 'worktree', 'remove', '--force', str(work))
        git(self.f, 'branch', '-D', 'feature')
        snap_removed = self.collect()
        task_proof = next(p for p in snap_removed['proofs'] if p['task_id'] == 'demo-000001' and p['resource'] is None)
        self.assertEqual(task_proof['witnesses'], [witness])
        self.assertEqual(task_proof['witness_integration_ms'][witness], 1791072000000)
