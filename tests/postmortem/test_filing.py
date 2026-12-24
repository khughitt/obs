import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.postmortem import investigate
from obs.postmortem import metadata
from obs.postmortem import filing as client
from support.postmortem_fixtures import A, B, P, HOUR, FakeTasks, client_environment, live_task
from postmortem.test_investigate import metadata_block


class Settings(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.env=client_environment(self.root)
        self.path=Path(self.env['XDG_CONFIG_HOME'])/'obs/postmortem.toml'
        self.path.parent.mkdir()

    def write(self,extra='',hours='8.0',host='fixture'):
        self.path.write_text('schema = 1\nfiling_host = "'+host+'"\nhours = '+hours+'\n'+extra)

    def test_missing_config_is_disabled_and_writes_nothing(self):
        self.assertFalse(investigate.settings(self.env)['enabled'])
        self.assertFalse(self.path.exists())

    def test_global_validation_and_project_local_diagnostics(self):
        self.write('[projects.demo]\nactivation_cutoff = "1970-01-01T00:00:00Z"\n'
                   '[projects.other]\nactivation_cutoff = "not UTC"\n')
        config=investigate.settings(self.env)
        self.assertEqual(config['projects']['demo']['activation_cutoff_ms'],0)
        self.assertEqual(config['projects']['other']['error'],'invalid_project_config')
        for suffix in ('unexpected = 1\n','schema = true\n','hours = nan\n','filing_host = ""\n'):
            self.path.write_text('schema=1\nhours=8\nfiling_host="fixture"\n'+suffix)
            with self.subTest(suffix=suffix),self.assertRaises(ValueError):
                investigate.settings(self.env)
        self.write('[projects.demo]\nactivation_cutoff = "1970-01-01T00:00:00Z"\n',hours='12')
        self.assertEqual(investigate.settings(self.env)['projects']['demo']['activation_cutoff_ms'],0)

    def test_host_snapshot_age_and_future_cutoff_preflight(self):
        self.write('[projects.demo]\nactivation_cutoff = "1970-01-01T00:00:00Z"\n',host=socket.gethostname())
        config=investigate.settings(self.env)
        run={'started_ms':0,'finished_ms':HOUR}
        investigate.filing_preflight(config,run,4*HOUR)
        for now in (4*HOUR+1,HOUR-1):
            with self.subTest(now=now),self.assertRaises(ValueError):
                investigate.filing_preflight(config,run,now)
        with patch('socket.gethostname',return_value='wrong'),self.assertRaises(ValueError):
            investigate.filing_preflight(config,run,HOUR)

    def test_private_nonblocking_lock(self):
        state=self.root/'state'
        with investigate.filing_lock(state):
            with self.assertRaises(client.Busy):
                with investigate.filing_lock(state):
                    self.fail('overlapping filer')
        lock=state/'postmortem.lock'
        self.assertEqual(lock.stat().st_mode & 0o777,0o600)
        lock.unlink()
        lock.symlink_to(self.path)
        with self.assertRaises(OSError):
            with investigate.filing_lock(state):
                self.fail('followed lock symlink')
        lock.unlink()
        lock.touch(mode=0o600)
        lock.chmod(0o644)
        with self.assertRaises(PermissionError):
            with investigate.filing_lock(state):
                self.fail('accepted wrong-mode lock')


class Client(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.env=client_environment(self.root)
        self.fake=FakeTasks(self.root)
        self.state=self.root/'state'
        self.config={'enabled':True,'hours':8,'filing_host':socket.gethostname(),
                     'projects':{'demo':{'activation_cutoff_ms':0}}}
        indexed={'task_id':A,'parent':None,'process':'direct','lane':0,'every':None,
                 'source':None,'child_count':0,'status':'doing'}
        self.candidate={'task_id':A,'project':'demo','task_ids':[A],
            'as_of_ms':10*HOUR,'activation_cutoff_ms':0,'threshold_hours':8,'method_version':2,
            'state':'would_file','eligible_activity_hours':10,'threshold_crossed_ms':8*HOUR+1,
            'first_eligible_hour_ms':9*HOUR,'observation_hour_ms':10*HOUR,'catch_up_candidate':True,
            'existing_investigation_ids':[], 'coverage_deductions':[],
            'index_run':{'started_ms':10*HOUR,'finished_ms':10*HOUR},
            '_snapshot':{'tasks':{A:indexed},'events':[]}}
        self.profile={'schema':1,'task':{'id':A},'task_ids':[A], 'as_of_ms':10*HOUR,
                      'index_run':self.candidate['index_run'], 'metrics':{'eligible_activity_hours':10},
                      'method':{'measure':'inferred recorded activity'},
                      'source_anchors':{'rows':[],'total':0,'shown':0,'truncated':False}}

    def file(self,**kwargs):
        return client.file_one(self.candidate,self.profile,self.config,self.state,self.env,run=self.fake,**kwargs)

    def test_create_then_timeout_reconciles_source_once_even_after_title_edit_and_close(self):
        self.fake.timeout_after_add=True
        first=self.file()
        self.assertEqual(first['outcome'],'unknown')
        created=[r for r in self.fake.tasks.values() if r.get('source')][0]
        created.update(title='renamed',status='dropped')
        second=self.file()
        self.assertEqual((second['outcome'],self.fake.adds),('reused',1))
        self.assertEqual(second['investigation_id'],created['id'])
        listed=[c for c in self.fake.calls if 'list' in c]
        self.assertTrue(all('--status' in c and 'done' in c and 'dropped' in c and 'moved' in c for c in listed))

    def test_commit_warning_is_error_with_landed_id_and_never_creates_replacement(self):
        self.fake.add_warning=True
        result=self.file()
        self.assertEqual(result['outcome'],'error')
        self.assertTrue(result['investigation_id'])
        self.assertEqual(self.file()['outcome'],'reused')
        self.assertEqual(self.fake.adds,1)

    def test_files_concise_title_and_confirms_the_id_returned_by_tasks_add(self):
        result=self.file()
        self.assertEqual(result['outcome'],'created',result)
        [command]=[args for args in self.fake.calls if 'add' in args]
        self.assertEqual(command[command.index('add')+1],f'Investigate activity for {A}')
        self.assertEqual(command[command.index('--long-title')+1],f'Investigate excessive activity for {A}')
        self.assertIn('--tldr',command)

    def test_duplicates_warning_and_nonobject_results_refuse_writes(self):
        for field in ('warning','nonobject'):
            setattr(self.fake,field,True)
            result=self.file()
            self.assertEqual(result['outcome'],'error')
            setattr(self.fake,field,False)
        for key in (B,P):
            self.fake.tasks[key]=live_task(key,source='obs:postmortem:'+A,body=metadata_block())
        self.assertEqual(self.file()['outcome'],'error')
        self.assertEqual(self.fake.adds,0)

    def test_layout_and_renamed_source_ids_are_resolved(self):
        old='older-00000a'
        self.fake.aliases[old]=A
        self.fake.tasks[B]=live_task(B,source='obs:postmortem:'+old,body=metadata_block(old,[old]))
        for kind in ('detached','linked'):
            self.fake.kind=kind
            observed=client.collect(self.env,'demo',run=self.fake)
            inv=observed['investigations'][0]
            self.assertEqual(inv['canonical_metadata']['source_task_id'],A)
            self.assertEqual(self.file()['outcome'],'reused')
        self.assertEqual(self.fake.adds,0)

    def test_conflicting_source_in_another_worktree_blocks_add(self):
        self.fake.kind='in-tree'
        other=self.root/'other'
        other.mkdir()
        self.fake.copies[other]={A:live_task(A,parent=P,updated='1970-01-02T00:00:00Z')}
        self.assertEqual(self.file()['outcome'],'error')
        self.assertEqual(self.fake.adds,0)

    def test_same_text_with_conflicting_native_stamps_is_a_divergent_copy(self):
        self.fake.kind='in-tree'
        other=self.root/'other'
        other.mkdir()
        note={'at':'1970-01-01T00:00:00Z','by':'fixture','text':'started',
              'harness_session':'codex:original','harness_session_source':'CODEX_THREAD_ID'}
        self.fake.tasks[A]['notes']=[note]
        self.fake.copies[other]={A:live_task(notes=[{**note,'harness_session':'codex:conflict'}])}
        observed=client.collect(self.env,'demo',run=self.fake)
        self.assertIn(A,observed['divergent_task_ids'])

    def test_structural_changes_block_but_later_notes_and_eligible_status_change_do_not(self):
        for field,value in [('parent',P),('lane',True),('every','1w'),('status','dropped')]:
            self.fake.tasks[A]=live_task(**{field:value})
            result=self.file()
            self.assertEqual(result['outcome'],'error',field)
        self.assertEqual(self.fake.adds,0)
        self.fake.tasks[A]=live_task(status='done',updated='1970-01-02T00:00:00Z',
            notes=[{'at':'1970-01-02T00:00:00Z','text':'private note credential sentinel','by':'fixture'}])
        result=self.file()
        self.assertEqual(result['outcome'],'created',result)
        self.assertEqual(result['fresh_updated'][A],'1970-01-02T00:00:00Z')

    def test_changed_ancestor_or_pre_asof_lifecycle_blocks_the_frozen_crossing(self):
        self.candidate['_snapshot']['tasks'][P]={**self.candidate['_snapshot']['tasks'][A],
            'task_id':P,'process':'planned','child_count':1}
        self.candidate['_snapshot']['tasks'][A]['parent']=P
        self.fake.tasks[A]['parent']=P
        self.fake.tasks[P]=live_task(P,process='direct')
        self.assertEqual(self.file()['outcome'],'error')
        self.fake.tasks[P]['process']='planned'
        self.fake.tasks[A]['notes']=[{'at':'1970-01-01T01:00:00Z','text':'started','by':'fixture',
                                      'harness_session':'codex:s','harness_session_source':'CODEX_THREAD_ID'}]
        self.assertEqual(self.file()['outcome'],'error')
        self.assertEqual(self.fake.adds,0)

    def test_changed_resume_stamp_time_and_order_refuse_filing(self):
        notes=[{'at':'1970-01-01T01:00:00Z','text':'resumed','by':'fixture',
                'harness_session':'codex:old','harness_session_source':'CODEX_THREAD_ID'}]
        self.fake.tasks[A]['notes']=copy.deepcopy(notes)
        _,events,_=client.join.task_index_rows({'task':self.fake.tasks[A]},0,'')
        self.candidate['_snapshot']['events']=events
        for field,value in [('harness_session','codex:new'),('at','1970-01-01T02:00:00Z')]:
            self.fake.tasks[A]['notes']=copy.deepcopy(notes)
            self.fake.tasks[A]['notes'][0][field]=value
            result=self.file()
            self.assertEqual(result['error'],'task_lifecycle_changed',result)
        self.fake.tasks[A]['notes']=[{'at':'1970-01-01T01:00:00Z','text':'context','by':'fixture'},*notes]
        self.assertEqual(self.file()['error'],'task_lifecycle_changed')
        self.assertEqual(self.fake.adds,0)
        self.fake.tasks[A]['notes']=[*notes,{'at':'1970-01-02T00:00:00Z','text':'later note','by':'fixture'}]
        self.assertEqual(self.file()['outcome'],'created')

    def test_later_note_that_extends_a_park_back_into_the_clock_refuses(self):
        def note(hour,text,sid=None):
            return {'at':f'1970-01-01T{hour:02d}:00:00Z','text':text,'by':'fixture',
                    **({'harness_session':'codex:'+sid,'harness_session_source':'CODEX_THREAD_ID'} if sid else {})}
        parent=live_task(P,process='planned',notes=[note(0,'started','root')])
        child=live_task(A,parent=P,notes=[note(0,'started','child'),
            note(1,'parked (waiting on agent): continue','child')])
        self.fake.tasks={P:parent,A:child}
        self.candidate.update(task_id=P,task_ids=[P,A])
        frozen=self.candidate['_snapshot']
        frozen['tasks']={P:{**frozen['tasks'][A],'task_id':P,'process':'planned'},
                         A:{**frozen['tasks'][A],'parent':P}}
        def events():
            return [e for row in self.fake.tasks.values()
                    for e in client.join.task_index_rows({'task':row},0,'')[1]]
        frozen['events']=events()
        child['notes'].append(note(11,'later context'))
        observed=client.collect(self.env,'demo',run=self.fake)
        with self.assertRaisesRegex(client.Invalid,'task_lifecycle_changed'):
            client._fresh(self.candidate,observed)
        # Both endpoints already cover through A; the later note changes no earlier window.
        child['notes'][-1]=note(10,'context at A')
        frozen['events']=events()
        child['notes'].append(note(12,'later context'))
        client._fresh(self.candidate,client.collect(self.env,'demo',run=self.fake))
        # A later close and note on uninterrupted ordinary windows are harmless too.
        child['notes']=[note(0,'started','child')]
        frozen['events']=events()
        child['status']='done'
        child['notes'] += [note(11,'done','child'),note(12,'later context')]
        client._fresh(self.candidate,client.collect(self.env,'demo',run=self.fake))

    def test_body_and_private_original_are_complete_and_immutable_across_retry(self):
        self.candidate['prompt']='credential sentinel'
        self.profile['command']='credential sentinel'
        result=self.file()
        self.assertEqual(result['outcome'],'created',result)
        created=self.fake.tasks[result['investigation_id']]
        block=metadata.metadata(created['body'])
        self.assertEqual(block['covered_task_ids'],[A])
        self.assertIn('catch_up_candidate',created['body'])
        self.assertIn('Do not automatically dispatch or implement',created['body'])
        self.assertNotIn('credential sentinel',created['body'])
        path=self.state/'postmortem-results'/f'{A}.json'
        saved=json.loads(path.read_text())
        self.assertEqual(saved['initial_body_sha256'],hashlib.sha256(created['body'].encode()).hexdigest())
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.candidate['as_of_ms']+=HOUR
        self.file()
        self.assertEqual(json.loads(path.read_text())['initial_body'],saved['initial_body'])
        args=next(c for c in self.fake.calls if 'add' in c)
        self.assertTrue(all(flag in args for flag in ('--priority','--size','--complexity','--process','--origin')))
        self.assertTrue(all(flag not in args for flag in ('--tag','--parent','--depends')))

    def test_large_unrelated_coverage_keeps_counts_and_bounded_body_delivery(self):
        self.profile['coverage']={'available_sessions':3,'unavailable_sessions':[
            {'session_key':f'codex:unrelated-{n:06d}','reason':'missing_native_history'} for n in range(2000)],
            'blocked_task_ids':[f'demo-{n:06x}' for n in range(2000)]}
        self.profile['diagnostics']=[{'kind':'native_history_missing','session_key':f'codex:unrelated-{n:06d}'}
                                     for n in range(2000)]
        def limited(args,**kwargs):
            self.assertTrue(all(len(a.encode())<128*1024 for a in args))
            return self.fake(args,**kwargs)
        result=client.file_one(self.candidate,self.profile,self.config,self.state,self.env,run=limited)
        self.assertEqual(result['outcome'],'created',result)
        body=self.fake.tasks[result['investigation_id']]['body']
        saved=json.loads(body.split('Trigger profile\n```json\n')[1].split('\n```')[0])
        self.assertEqual(saved['task_ids'],[A])
        self.assertEqual(saved['coverage']['unavailable_sessions']['total'],2000)
        self.assertEqual(saved['coverage']['unavailable_sessions']['shown'],20)
        self.assertEqual(saved['diagnostics']['counts'],{'native_history_missing':2000})
        self.assertEqual(saved['diagnostics']['examples']['total'],2000)
        self.assertIsInstance(self.profile['coverage']['unavailable_sessions'],list)

    def test_large_required_membership_refuses_before_add_with_known_outcome(self):
        self.profile['session_tree']={'sessions':[{'session_key':f'codex:{n:08d}'} for n in range(5000)]}
        result=self.file()
        self.assertEqual(result['outcome'],'error')
        self.assertEqual(result['error'],'trigger_body_exceeds_tasks_argument_limit')
        self.assertEqual(self.fake.adds,0)

    def test_nested_unrelated_diagnostic_membership_is_bounded_before_delivery(self):
        self.profile['session_tree']={'sessions':[{'session_key':'codex:own'}]}
        self.profile['diagnostics']=[{'kind':'copied_response_id','harness':'codex','source_id':f'r{n}',
            'session_keys':[f'codex:00000000-0000-0000-0000-{k:012d}' for k in range(200)]}
            for n in range(20)]
        result=self.file()
        self.assertEqual(result['outcome'],'created',result)
        body=self.fake.tasks[result['investigation_id']]['body']
        self.assertLess(len(body.encode()),128*1024)
        saved=json.loads(body.split('Trigger profile\n```json\n')[1].split('\n```')[0])
        self.assertEqual(saved['session_tree'],self.profile['session_tree'])
        self.assertEqual(saved['task_ids'],[A])
        members=saved['diagnostics']['examples']['rows'][0]['session_keys']
        self.assertEqual((members['shown'],members['total'],members['truncated']),(20,200,True))
        self.assertEqual(len(self.profile['diagnostics'][0]['session_keys']),200)

    def test_threshold_mismatch_and_malformed_id_cannot_write_cache_or_add(self):
        self.candidate['threshold_hours']=4
        self.assertEqual(self.file()['outcome'],'error')
        self.candidate['threshold_hours']=8
        self.candidate['task_id']='../../escape'
        self.assertEqual(self.file()['outcome'],'error')
        self.assertFalse(self.state.exists())
        self.assertEqual(self.fake.adds,0)

    def test_wrong_metadata_after_add_is_unknown_and_keeps_landed_id(self):
        def changed(args, **kwargs):
            result=self.fake(args,**kwargs)
            if 'show' in args and args[args.index('show')+1] != A:
                body=json.loads(result.stdout)
                body['task']['body']=metadata_block(B,[B])
                result.stdout=json.dumps(body)
            return result
        result=client.file_one(self.candidate,self.profile,self.config,self.state,self.env,run=changed)
        self.assertEqual(result['outcome'],'unknown')
        self.assertTrue(result['investigation_id'])
        self.assertEqual(self.fake.adds,1)

    def test_outcome_persistence_failure_still_reports_landed_id(self):
        write=client._write_result
        def fail_update(path,data):
            if data['add_result'] is not None:
                raise OSError('fixture disk failure')
            write(path,data)
        with patch.object(client,'_write_result',side_effect=fail_update):
            result=self.file()
        self.assertEqual(result['outcome'],'error')
        self.assertTrue(result['investigation_id'])
        self.assertEqual(self.file()['outcome'],'reused')
        self.assertEqual(self.fake.adds,1)

    def test_retry_preserves_original_but_refuses_changed_approved_threshold(self):
        self.fake.timeout_after_add=True
        self.file()
        self.fake.tasks={A:live_task()}
        self.candidate['threshold_hours']=12
        self.config['hours']=12
        result=self.file()
        self.assertEqual(result['outcome'],'error')
        self.assertEqual(self.fake.adds,1)

    def test_creation_identity_conflict_cannot_fall_back_to_result_evidence(self):
        created=self.file()['investigation_id']
        row=self.fake.tasks[created]
        project=client.collect(self.env,'demo',run=self.fake)['project']
        with patch.object(client,'_git_original',side_effect=client.Invalid('creation_identity_mismatch')):
            recovered=client.recovery(row,project,self.state,self.env,run=self.fake)
        self.assertEqual(recovered['state'],'conflict')

    def test_corrupt_result_types_or_public_directory_never_supply_recovery(self):
        created=self.file()['investigation_id']
        row=self.fake.tasks[created]
        project=client.collect(self.env,'demo',run=self.fake)['project']
        path=self.state/'postmortem-results'/f'{A}.json'
        original=json.loads(path.read_text())
        path.write_text(json.dumps({**original,'add_result':[]}))
        self.assertEqual(client.recovery(row,project,self.state,self.env,run=self.fake)['state'],'conflict')
        path.write_text(json.dumps(original))
        path.parent.chmod(0o755)
        self.assertEqual(client.recovery(row,project,self.state,self.env,run=self.fake)['state'],'conflict')
        path.parent.chmod(0o700)

    def test_private_result_recovery_and_conflicting_or_missing_original_remain_explicit(self):
        created=self.file()['investigation_id']
        row=self.fake.tasks[created]
        original=row['body']
        row['body']='corrupt current body'
        project=client.collect(self.env,'demo',run=self.fake)['project']
        evidence=client.recovery(row,project,self.state,self.env,run=self.fake)
        self.assertEqual(evidence['state'],'recoverable')
        self.assertEqual(evidence['original_metadata'],metadata.metadata(original))
        self.assertEqual(row['body'],'corrupt current body')
        row['body']=original
        self.assertEqual(client.collect(self.env,'demo',run=self.fake)['investigations'][0]['canonical_metadata'],
                         metadata.metadata(original))
        (self.state/'postmortem-results'/f'{A}.json').unlink()
        self.assertEqual(client.recovery(row,project,self.state,self.env,run=self.fake)['state'],'unrecoverable')


class GitRecovery(unittest.TestCase):
    def test_creation_commit_survives_record_rename_and_corrupt_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            env=client_environment(root)
            repo=root/'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.run(['git','-C',str(repo),*args],env=env,check=True,
                                      capture_output=True,text=True).stdout.strip()
            git('init','-q')
            # Both assertions precede the first fixture write/commit.
            self.assertEqual(Path(git('rev-parse','--show-toplevel')),repo)
            self.assertTrue(Path(git('rev-parse','--absolute-git-dir')).is_relative_to(repo))
            (repo/'tasks').mkdir()
            old=repo/'tasks/old.md'
            body='Creation body\n'+metadata_block()
            old.write_text('---\nid: demo-abcdef\nsource: obs:postmortem:'+A+'\n---\n'+body+'\n')
            git('add','tasks/old.md')
            git('commit','-qm','feat: add fixture investigation')
            creation=git('rev-parse','HEAD')
            new=repo/'tasks/demo-abcdef.md'
            git('mv','tasks/old.md','tasks/demo-abcdef.md')
            git('commit','-qm','refactor: rename fixture record')
            new.write_text('---\nid: demo-abcdef\nsource: obs:postmortem:'+A+'\n---\ncorrupted\n')
            row=live_task('demo-abcdef',source='obs:postmortem:'+A,body='corrupted')
            project={'prefix':'demo','root':str(repo),'records':str(repo),'kind':'detached'}
            recovered=client.recovery(row,project,root/'state',env)
            self.assertEqual(recovered['state'],'recoverable')
            self.assertEqual(recovered['creation_sha'],creation)
            self.assertEqual(recovered['record_path_at_creation'],'tasks/old.md')
            self.assertEqual(recovered['original_metadata'],metadata.metadata(body))
            self.assertIn('tasks edit demo-abcdef --body',recovered['repair'])
            path=root/'state/postmortem-results'/f'{A}.json'
            original=client._original({'task_id':A,'task_ids':[A],'activation_cutoff_ms':0,
                'as_of_ms':10*HOUR,'threshold_hours':8,'method_version':2},
                {'index_run':{'started_ms':10*HOUR-1,'finished_ms':10*HOUR}})
            original['add_result']={'id':'demo-abcdef','source':row['source']}
            client._write_result(path,original)
            path.write_text('{broken')
            recovered=client.recovery(row,project,root/'state',env)
            self.assertEqual(recovered['state'],'recoverable')
            self.assertEqual(recovered['creation_sha'],creation)
            self.assertIn('invalid_original_result',recovered['diagnostics'])
            original=client._original({'task_id':A,'task_ids':[A],'activation_cutoff_ms':0,
                'as_of_ms':9*HOUR,'threshold_hours':8,'method_version':2},
                {'index_run':{'started_ms':9*HOUR-1,'finished_ms':9*HOUR}})
            original['add_result']={'id':'demo-abcdef','source':row['source']}
            client._write_result(path,original)
            recovered=client.recovery(row,project,root/'state',env)
            self.assertEqual(recovered['state'],'conflict')
            self.assertEqual(recovered['creation_sha'],creation)
            self.assertEqual(recovered['original_metadata'],metadata.metadata(body))
            self.assertEqual(recovered['fallback_metadata'],original['metadata'])
            self.assertIn('preserve',recovered['instruction'].lower())
            self.assertEqual(git('status','--porcelain'),'M tasks/demo-abcdef.md')
