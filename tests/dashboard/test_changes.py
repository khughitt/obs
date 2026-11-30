from support.harness_metadata import DECLARATIONS
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.dashboard import _changes, snapshot
from support.dashboard_fixtures import NOW, TZ, open_fixture
from support.git_fixture import GitFixture
from support.tasks_stubs import scratch

FIRST = dt.date(2026,9,20)


class Changes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.git = GitFixture(self.repo)
        (self.repo / 'change').write_text('initial')
        self.git.commit('docs: initial','2026-09-19T12:00:00-04:00')
        _, registry, _ = scratch(self, {'lore': self.repo})
        self.env = {**self.git.env, 'PATH': registry['PATH'],
                    'XDG_CONFIG_HOME': registry['XDG_CONFIG_HOME'], 'TZ': str(TZ)}
        self.config = Path(self.env['XDG_CONFIG_HOME']) / 'ops' / 'obs.toml'
        self.config.parent.mkdir()
        self.config.write_text('tz="America/New_York"\n[dashboard]\n'
                               'commit_projects=["lore"]\nmarker_projects=["lore"]\n')
        self.state = self.root / 'obs'
        self.conn = open_fixture(self.state)
        self.addCleanup(self.conn.close)

    def commit(self, subject, at):
        (self.repo / 'change').write_text(subject + at)
        return self.git.commit(subject, at)

    def merge(self, branch, at):
        self.git.run('checkout','-q','main')
        env = {**self.git.env,'GIT_AUTHOR_DATE':at,'GIT_COMMITTER_DATE':at}
        self.git.run('merge','--no-ff','-qm',f"Merge branch '{branch}'",branch,env=env)

    def rows(self, run=subprocess.run):
        return _changes.health_commits(self.env,TZ,FIRST,NOW,run,subprocess.run)

    def linked_records(self, checkout='../repo'):
        records=GitFixture(self.root/'records')
        (records.root/'tasks').mkdir()
        config=records.root/'tasks'/'.config.toml'
        config.write_text(f'prefix="lore"\n[checkout]\npath={json.dumps(checkout)}\n')
        records.commit('feat: records bookkeeping','2026-09-24T12:00:00-04:00')
        registry=Path(self.env['XDG_CONFIG_HOME'])/'tasks'/'projects.toml'
        registry.write_text(f'[projects]\nlore={json.dumps(str(records.root))}\n')
        return config

    def test_a_linked_project_counts_only_code_commits_on_their_integration_day(self):
        self.git.run('checkout','-qb','feature')
        self.commit('feat: code change','2026-09-20T12:00:00-04:00')
        self.merge('feature','2026-09-22T12:00:00-04:00')
        self.linked_records()
        t=self.rows()
        self.assertEqual(t['diagnostics'],[])
        self.assertEqual([(r[0],r[3]) for r in t['rows']],
                         [('2026-09-22','feat: code change')])

    def test_a_missing_linked_checkout_diagnoses_without_using_records_history(self):
        self.linked_records('../missing')
        t=self.rows()
        self.assertEqual(t['rows'],[])
        self.assertEqual([d['project'] for d in t['diagnostics']],['lore'])

    def test_invalid_linked_checkout_configuration_never_uses_records_history(self):
        config=self.linked_records()
        for content in ('[checkout]\npath=42\n','[checkout]\npath=""\n','[checkout\n'):
            with self.subTest(content=content):
                config.write_text(content)
                t=self.rows()
                self.assertEqual(t['rows'],[])
                self.assertEqual([d['project'] for d in t['diagnostics']],['lore'])

    def test_merged_feature_commits_count_on_the_merge_day(self):
        self.git.run('checkout','-qb','feature')
        commit = self.commit('feat: a','2026-09-20T12:00:00-04:00')
        self.commit('docs: b','2026-09-21T12:00:00-04:00')
        self.merge('feature','2026-09-22T12:00:00-04:00')
        t = self.rows()
        self.assertEqual(t['diagnostics'],[])
        self.assertEqual(len(t['rows']),1)
        day, project, short, subject = t['rows'][0]
        self.assertEqual((day,project,subject),('2026-09-22','lore','feat: a'))
        self.assertTrue(commit.startswith(short))

    def test_direct_commits_count_themselves(self):
        self.commit('fix(cli): c','2026-09-23T12:00:00-04:00')
        self.assertEqual([(r[0],r[3]) for r in self.rows()['rows']],
                         [('2026-09-23','fix(cli): c')])

    def test_commit_bounds_are_local(self):
        for n, at in enumerate(('2026-09-19T23:50:00-04:00','2026-09-20T00:10:00-04:00',
                                '2026-09-27T00:10:00-04:00')):
            branch = f'b{n}'
            self.git.run('checkout','-qb',branch)
            self.commit(f'feat: {n}','2026-09-19T20:00:00-04:00')
            self.merge(branch,at)
        self.assertEqual([(r[0],r[3]) for r in self.rows()['rows']],
                         [('2026-09-20','feat: 1')])

    def test_scoped_and_breaking_subjects_match(self):
        self.commit('feat(x)!: d','2026-09-23T12:00:00-04:00')
        self.commit('feature: e','2026-09-24T12:00:00-04:00')
        self.assertEqual([r[3] for r in self.rows()['rows']],['feat(x)!: d'])

    def test_a_missing_branch_is_a_diagnostic(self):
        self.git.run('branch','-m','trunk')
        t = self.rows()
        self.assertEqual(t['rows'],[])
        self.assertEqual([d['project'] for d in t['diagnostics']],['lore'])

    def test_a_git_failure_drops_the_projects_partial_results(self):
        self.commit('feat: a','2026-09-23T12:00:00-04:00')
        def run(argv, **kwargs):
            if 'show' in argv:
                return subprocess.CompletedProcess(argv,1,'','unavailable')
            return subprocess.run(argv,**kwargs)
        t=self.rows(run)
        self.assertEqual(t['rows'],[])
        self.assertEqual(t['diagnostics'][0]['project'],'lore')

    def test_an_unresolved_project_is_a_diagnostic_and_the_build_succeeds(self):
        self.config.write_text('tz="America/New_York"\n[dashboard]\ncommit_projects=["absent"]\n'
                               'marker_projects=[]\n')
        self.conn.commit()
        result = snapshot.build(self.state,self.root/'page',NOW,30,self.env,'fixture', declarations=DECLARATIONS)
        self.assertEqual(result['errors'],{})
        t = snapshot.read_snapshot(self.root/'page')['tables']['health_commits']
        self.assertEqual(t['rows'],[])
        self.assertEqual([d['project'] for d in t['diagnostics']],['absent'])

    def test_markers_use_the_configured_projects_and_dashboard_zone(self):
        event={'day':'2026-09-20','kind':'harness_version','harness':'codex','text':'codex v2'}
        with patch.object(_changes.context_events,'instruction_roots',return_value=({},[])) as roots, \
             patch.object(_changes.context_events,'collect',return_value=([event],[])) as collect:
            t = _changes.health_markers(self.conn,self.env,TZ,FIRST,dt.date(2026,9,26),
                                        subprocess.run,subprocess.run)
        self.assertEqual(t['rows'],[['2026-09-20','harness_version','codex','codex v2']])
        self.assertEqual(roots.call_args.kwargs['projects'],('lore',))
        self.assertEqual(collect.call_args.kwargs['tz'],TZ)

    def test_a_malformed_config_value_names_the_key(self):
        for key in ('marker_projects','commit_projects'):
            for value in ('"lore"','[1]'):
                self.config.write_text(f'[dashboard]\n{key}={value}\n')
                with self.assertRaisesRegex(ValueError,key):
                    _changes.dashboard_config(self.env)

    def test_a_dashboard_only_config_uses_the_timezone_fallback(self):
        self.config.write_text('[dashboard]\nmarker_projects=[]\ncommit_projects=[]\n')
        self.conn.commit()
        result=snapshot.build(self.state,self.root/'dashboard-only',NOW,30,self.env,'fixture', declarations=DECLARATIONS)
        self.assertEqual(result['errors'],{})
        self.assertEqual(snapshot.read_snapshot(self.root/'dashboard-only')['tz'],str(TZ))
