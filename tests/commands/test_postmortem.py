from support.index_samples import index_harness
from support.harness_metadata import DECLARATIONS
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs import cli
from obs.postmortem import investigate
from obs.postmortem import filing as client
from obs.views import apply
from obs.postmortem import metadata
from support.postmortem_fixtures import (A,B,P,HOUR,FakeTasks,client_environment,completed,
                                 live_task,session,task,window)

OTHER='other-00000a'


class Fleet:
    def __init__(self,root):
        self.fakes={}
        for prefix in ('demo','other'):
            directory=root/prefix
            directory.mkdir()
            self.fakes[prefix]=FakeTasks(directory,prefix)
        self.fail=set()
        self.calls=[]
        self.on_call=None

    def __call__(self,args,**kwargs):
        self.calls.append(args)
        if self.on_call:
            self.on_call(args)
        if args[:3]==['tasks','resolve','--stdin']:
            results=[]
            for value in kwargs['input'].splitlines():
                prefix=value.rsplit('-',1)[0] if '-' in value else value
                if prefix=='alias':
                    prefix='demo'
                fake=self.fakes.get(prefix)
                if fake is None:
                    results.append({'input':value,'kind':'prefix','status':'unregistered'})
                else:
                    fake.aliases['alias']='demo'
                    result=fake(args,**{**kwargs,'input':value+'\n'})
                    results.extend(json.loads(result.stdout)['results'])
            return subprocess.CompletedProcess(args,0,json.dumps({'results':results,'warnings':[]}), '')
        if args[:2]==['tasks','projects']:
            rows=[{'prefix':prefix,'root':str(fake.root),'records':str(fake.records),
                   'kind':fake.kind,'reachable':True} for prefix,fake in self.fakes.items()]
            return subprocess.CompletedProcess(args,0,json.dumps({'projects':rows,'warnings':[]}), '')
        checkout=args[args.index('-C')+1]
        matches=[(prefix,f) for prefix,f in self.fakes.items()
                 if checkout in (str(f.root),str(f.records)) or Path(checkout) in f.copies]
        if len(matches)!=1:
            raise AssertionError(args)
        prefix,fake=matches[0]
        if prefix in self.fail:
            return subprocess.CompletedProcess(args,1,'','private/path credential sentinel')
        return fake(args,**kwargs)


class Commands(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.env=client_environment(self.root)
        self.env['OBS_FORMAT']='json'
        self.fleet=Fleet(self.root)
        self.state=self.root/'state'
        self.conn=db.open_index(self.state)
        self.addCleanup(self.conn.close)
        completed(self.conn,10*HOUR)
        self.conn.execute("UPDATE index_runs SET started_ms=?",(10*HOUR,))
        for n,(key,prefix) in enumerate(((A,'demo'),(OTHER,'other')),1):
            task(self.conn,key)
            session(self.conn,n,prefix,((0,10*HOUR),))
            window(self.conn,key,'codex:'+prefix)
            self.fleet.fakes[prefix].tasks[key]['notes']=[{
                'at':'1970-01-01T00:00:00Z','by':'fixture','text':'started',
                'harness_session':'codex:'+prefix,'harness_session_source':'CODEX_THREAD_ID'}]
        self.config=Path(self.env['XDG_CONFIG_HOME'])/'obs/postmortem.toml'
        self.config.parent.mkdir()
        self.write_config()

    def write_config(self,projects=None,host=None,hours=8):
        rows=projects if projects is not None else {'demo':'1970-01-01T00:00:00Z',
                                                   'other':'1970-01-01T00:00:00Z'}
        self.config.write_text('schema=1\nfiling_host='+json.dumps(host or socket.gethostname())+
            '\nhours='+str(hours)+'\n'+''.join('[projects.'+p+']\nactivation_cutoff='+json.dumps(c)+'\n'
                                              for p,c in rows.items()))

    def evaluate(self,*,file=True,projects=None,hours=None,now=10*HOUR):
        return investigate.run(self.state,self.env,hours=hours,
            projects=projects if projects is not None else ['demo','other'],file=file,
            now_ms=now,run=self.fleet, declarations=DECLARATIONS)

    def invoke(self,*args):
        original=getattr(investigate,'run',None)
        def injected(*pos,**kw):
            return original(*pos,**kw,run=self.fleet)
        stdout,stderr=io.StringIO(),io.StringIO()
        with patch.dict(os.environ,self.env,clear=True), patch.object(sys,'argv',[
                'obs','--state-dir',str(self.state),*args]), patch('time.time_ns',return_value=10*HOUR*1000000),\
                patch.object(investigate,'run',side_effect=injected,create=True),\
                contextlib.redirect_stdout(stdout),contextlib.redirect_stderr(stderr):
            try:
                rc=cli.main()
            except SystemExit as exc:
                rc=exc.code
        return rc,stdout.getvalue(),stderr.getvalue()

    def test_read_only_hours_and_all_indexed_projects_create_no_files(self):
        before={p.relative_to(self.root) for p in self.root.rglob('*')}
        digest=hashlib.sha256((self.state/'index.sqlite').read_bytes()).hexdigest()
        result=self.evaluate(file=False,projects=[],hours=8)
        self.assertTrue(result['complete'])
        self.assertEqual([p['project'] for p in result['projects']],['demo','other'])
        self.assertEqual([f.adds for f in self.fleet.fakes.values()],[0,0])
        self.assertEqual(before,{p.relative_to(self.root) for p in self.root.rglob('*')})
        self.assertEqual(hashlib.sha256((self.state/'index.sqlite').read_bytes()).hexdigest(),digest)

    def test_parser_errors_precede_all_task_calls_and_state_writes(self):
        for args in [('postmortem',),('postmortem','--file'),
                     ('postmortem','--file','--project','demo','--hours','8'),
                     ('postmortem','--hours','nan'),('postmortem','--hours','0'),
                     ('postmortem','--hours','8','--json','--pretty')]:
            before=set(self.state.iterdir())
            rc,out,err=self.invoke(*args)
            self.assertEqual((rc,out),(2,''),(args,err))
            self.assertEqual(set(self.state.iterdir()),before)
        self.assertEqual(self.fleet.calls,[])

    def test_failed_first_project_does_not_starve_second(self):
        self.fleet.fail.add('demo')
        rc,out,err=self.invoke('postmortem','--file','--project','demo','--project','other','--json')
        self.assertEqual((rc,err),(1,''))
        result=json.loads(out)
        self.assertFalse(result['complete'])
        self.assertEqual([p['project'] for p in result['projects']],['demo','other'])
        self.assertFalse(result['projects'][0]['complete'])
        self.assertEqual(result['projects'][1]['effects'][0]['outcome'],'created')
        self.assertNotIn('credential sentinel',out)
        self.assertNotIn(str(self.root),out)

    def test_project_config_and_divergence_and_unknown_outcome_are_isolated(self):
        for failure in ('cutoff','unallowlisted','future','divergent','unknown'):
            with self.subTest(failure=failure):
                self.fleet.fakes['other'].tasks={OTHER:self.fleet.fakes['other'].tasks[OTHER]}
                self.fleet.fakes['demo'].tasks={A:self.fleet.fakes['demo'].tasks[A]}
                projects={'demo':'not UTC' if failure=='cutoff' else
                    '9999-01-01T00:00:00Z' if failure=='future' else '1970-01-01T00:00:00Z',
                    'other':'1970-01-01T00:00:00Z'}
                if failure=='unallowlisted':
                    projects.pop('demo')
                self.write_config(projects)
                fake=self.fleet.fakes['demo']
                fake.kind='in-tree' if failure=='divergent' else 'detached'
                fake.copies={}
                if failure=='divergent':
                    other=self.root/'conflicting'
                    other.mkdir(exist_ok=True)
                    fake.copies[other]={A:live_task(A,parent=P)}
                fake.timeout_after_add=failure=='unknown'
                result=self.evaluate()
                self.assertFalse(result['projects'][0]['complete'])
                self.assertTrue(result['projects'][1]['complete'])
                self.assertEqual(result['projects'][1]['effects'][0]['outcome'],'created')

    def test_unknown_child_outcome_does_not_claim_parent_was_covered(self):
        task(self.conn,P,process='planned')
        self.conn.execute('UPDATE task_records SET parent=? WHERE task_id=?',(P,A))
        self.conn.execute('UPDATE task_records SET child_count=1 WHERE task_id=?',(P,))
        fake=self.fleet.fakes['demo']
        fake.tasks[P]=live_task(P,process='planned')
        fake.tasks[A]['parent']=P
        fake.timeout_after_add=True
        result=self.evaluate()
        rows={r['task_id']:r for r in result['projects'][0]['decisions']}
        self.assertEqual(rows[P]['state'],'unknown')
        self.assertIsNone(rows[P]['eligible_activity_hours'])
        self.assertEqual(rows[P]['coverage_deductions'],[])
        self.assertTrue(result['projects'][1]['complete'])

    def test_fresh_graph_change_after_initial_collection_stops_only_its_project(self):
        reads=[]
        def mutate(args):
            if 'show' in args and args[args.index('show')+1]==A:
                reads.append(True)
                if len(reads)==2:
                    self.fleet.fakes['demo'].tasks[A]['parent']=P
        self.fleet.on_call=mutate
        result=self.evaluate()
        self.assertEqual(result['projects'][0]['effects'][0]['error'],'task_structure_changed')
        self.assertEqual(self.fleet.fakes['demo'].adds,0)
        self.assertTrue(result['projects'][1]['complete'])

    def test_later_failure_preserves_earlier_success(self):
        self.fleet.fail.add('other')
        result=self.evaluate()
        self.assertEqual(result['projects'][0]['effects'][0]['outcome'],'created')
        self.assertFalse(result['projects'][1]['complete'])
        self.assertFalse(result['complete'])

    def test_canonical_equivalent_project_selections_deduplicate_in_first_seen_order(self):
        result=self.evaluate(projects=['other','alias','demo','other'])
        self.assertEqual([p['project'] for p in result['projects']],['other','demo'])
        self.assertEqual([f.adds for f in self.fleet.fakes.values()],[1,1])

    def test_fatal_preflight_has_no_stdout_effects_or_task_calls(self):
        for failure in ('disabled','host','global','incomplete','busy'):
            with self.subTest(failure=failure):
                self.write_config()
                self.conn.execute('UPDATE index_runs SET complete=1')
                context=contextlib.nullcontext()
                if failure=='disabled': self.config.unlink()
                if failure=='host': self.write_config(host='wrong-host')
                if failure=='global': self.config.write_text('malformed TOML')
                if failure=='incomplete': self.conn.execute('UPDATE index_runs SET complete=0')
                if failure=='busy': context=investigate.filing_lock(self.state)
                self.fleet.calls.clear()
                with context:
                    rc,out,err=self.invoke('postmortem','--file','--project','demo','--json')
                self.assertEqual((rc,out),(1,''),err)
                self.assertIn('error',json.loads(err))
                self.assertEqual(self.fleet.calls,[])
        self.assertEqual([f.adds for f in self.fleet.fakes.values()],[0,0])

    def test_in_tree_layout_cannot_point_at_another_records_directory(self):
        self.fleet.fakes['demo'].kind='in-tree'
        def wrong(args,**kwargs):
            done=self.fleet(args,**kwargs)
            if 'where' in args and args[args.index('-C')+1]==str(self.fleet.fakes['demo'].root):
                body=json.loads(done.stdout)
                body['project']['records']=str(self.root/'unrelated-records')
                done.stdout=json.dumps(body)
            return done
        result=investigate.run(self.state,self.env,hours=None,projects=['demo','other'],
                              file=True,now_ms=10*HOUR,run=wrong, declarations=DECLARATIONS)
        self.assertFalse(result['projects'][0]['complete'])
        self.assertEqual(self.fleet.fakes['demo'].adds,0)
        self.assertTrue(result['projects'][1]['complete'])

    def test_stale_canonical_snapshot_identity_is_unknown_until_reindex(self):
        self.fleet.fakes['demo'].aliases[A]='demo-0000ff'
        result=self.evaluate(file=False,hours=8,projects=['demo'])
        self.assertFalse(result['complete'])
        self.assertEqual(result['projects'][0]['decisions'][0]['state'],'unknown')
        self.assertTrue(any(d['kind']=='snapshot_task_identity_changed'
                            for d in result['projects'][0]['diagnostics']))

    def test_explicit_project_without_indexed_tasks_is_not_silent_success(self):
        self.conn.execute('DELETE FROM task_events WHERE task_id=?',(A,))
        self.conn.execute('DELETE FROM task_records WHERE task_id=?',(A,))
        result=self.evaluate(projects=['demo','other'])
        self.assertFalse(result['projects'][0]['complete'])
        self.assertTrue(result['projects'][1]['complete'])

    def test_invalid_project_input_is_categorical_and_does_not_echo_private_text(self):
        result=self.evaluate(projects=['/private/path credential sentinel','other'])
        self.assertFalse(result['complete'])
        self.assertTrue(result['projects'][1]['complete'])
        text=json.dumps(result)
        self.assertNotIn('credential sentinel',text)
        self.assertNotIn('/private/path',text)

    def test_fatal_error_names_the_actual_host_precondition(self):
        self.write_config(host='wrong-host')
        rc,out,err=self.invoke('postmortem','--file','--project','demo','--json')
        self.assertEqual((rc,out),(1,''))
        self.assertIn('wrong designated filing host',json.loads(err)['error']['detail'])

    def test_missing_index_read_only_never_creates_state(self):
        missing=self.root/'missing'
        with self.assertRaises((ValueError,sqlite3.Error)):
            investigate.run(missing,self.env,hours=8,projects=None,file=False,now_ms=10*HOUR,run=self.fleet, declarations=DECLARATIONS)
        self.assertFalse(missing.exists())

    def test_missing_config_read_only_uses_explicitly_labelled_simulated_cutoff(self):
        self.config.unlink()
        result=self.evaluate(file=False,hours=8)
        self.assertFalse(result['filing_enabled'])
        self.assertTrue(all(p['simulated_cutoff'] for p in result['projects']))
        self.assertEqual(result['projects'][0]['activation_cutoff_ms'],-60*24*HOUR)

    def test_json_and_pretty_and_all_success_exit_zero(self):
        rc,out,err=self.invoke('postmortem','--hours','8','--json')
        self.assertEqual((rc,err),(0,''),err)
        self.assertTrue(json.loads(out)['complete'])
        rc,out,err=self.invoke('postmortem','--hours','8','--pretty')
        self.assertEqual((rc,err),(0,''))
        self.assertIn('demo',out)
        self.assertIn('would_file',out)
        self.assertIn('inferred recorded activity',out)
        rc,out,err=self.invoke('postmortem','--file','--project','demo','--project','other','--json')
        self.assertEqual((rc,err),(0,''))
        self.assertTrue(json.loads(out)['complete'])

    def test_wal_writer_proceeds_while_all_projects_keep_one_snapshot_and_owner_resolution(self):
        wrote=[]
        def update(args):
            if not wrote and args[0]=='tasks':
                writer=db.open_index(self.state)
                try:
                    completed(writer,11*HOUR)
                finally:
                    writer.close()
                wrote.append(True)
        self.fleet.on_call=update
        with patch('obs.index.lock.hold',side_effect=AssertionError('index writer lock')),\
             patch('obs.views.apply.freeze_turn_owners',wraps=apply.freeze_turn_owners) as freeze:
            result=self.evaluate()
        self.assertEqual(wrote,[True])
        self.assertEqual(freeze.call_count,1)
        self.assertTrue(result['complete'])
        self.assertTrue(all(p['index_run']['finished_ms']==10*HOUR for p in result['projects']))
        for fake in self.fleet.fakes.values():
            created=next(r for r in fake.tasks.values() if r.get('source'))
            self.assertEqual(metadata.metadata(created['body'])['as_of_ms'],10*HOUR)

    def test_valid_but_changed_coverage_cannot_override_preserved_original(self):
        self.evaluate(projects=['demo'])
        fake=self.fleet.fakes['demo']
        created=next(r for r in fake.tasks.values() if r.get('source'))
        created['body']=created['body'].replace('"as_of_ms": 36000000','"as_of_ms": 32400000',1)
        self.assertEqual(metadata.metadata(created['body'])['as_of_ms'],9*HOUR)
        result=self.evaluate(projects=['demo'])
        self.assertFalse(result['complete'])
        self.assertEqual(result['projects'][0]['effects'],[])
        self.assertTrue(any(d['kind']=='investigation_original_conflict'
                            for d in result['projects'][0]['diagnostics']))
        self.assertEqual(fake.adds,1)

    def test_delayed_hour_catch_up_files_once_without_pre_cutoff_activity(self):
        self.conn.execute('UPDATE activity_intervals SET start_ms=? WHERE file_id=1',(-20*HOUR,))
        self.conn.execute('UPDATE sessions SET active_seconds=? WHERE file_id=1',(30*3600,))
        self.write_config(hours=1,projects={'demo':'1970-01-01T07:00:00Z'})
        result=self.evaluate(projects=['demo'])
        row=next(r for r in result['projects'][0]['decisions'] if r['task_id']==A)
        self.assertEqual(row['eligible_activity_hours'],3)
        self.assertEqual(row['first_eligible_hour_ms'],9*HOUR)
        self.assertTrue(row['catch_up_candidate'])
        self.assertEqual(self.evaluate(projects=['demo'])['projects'][0]['effects'],[])
        fake=self.fleet.fakes['demo']
        self.assertEqual(fake.adds,1)
        created=next(r for r in fake.tasks.values() if r.get('source'))
        self.assertIn('"catch_up_candidate": true',created['body'])
        self.assertEqual(metadata.metadata(created['body'])['activation_cutoff_ms'],7*HOUR)


class EndToEnd(unittest.TestCase):
    def test_isolated_harnesses_profile_dry_run_file_retry_recovery_and_later_child_verdict(self):
        from obs.postmortem import task_profile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            env=client_environment(root)
            fake=FakeTasks(root)
            state=root/'state'
            conn=db.open_index(state)
            self.addCleanup(conn.close)
            config=Path(env['XDG_CONFIG_HOME'])/'obs/postmortem.toml'
            config.parent.mkdir()
            config.write_text('schema=1\nfiling_host='+json.dumps(socket.gethostname())+
                              '\nhours=0.01\n[projects.demo]\nactivation_cutoff="1970-01-01T00:00:00Z"\n')
            fake.tasks={P:live_task(P,process='planned'), A:live_task(A,parent=P), B:live_task(B,parent=P)}
            for key,parent in ((P,None),(A,P),(B,P)):
                task(conn,key,parent=parent,process='planned' if key==P else 'direct')
            codex_log=root/'codex.jsonl'
            def codex_row(kind,payload,at):
                return json.dumps({'timestamp':at,'type':kind,'payload':payload})+'\n'
            codex_log.write_text(codex_row('session_meta',{'id':'d','cwd':str(fake.root)},'1970-01-01T00:00:00Z')+
                codex_row('response_item',{'type':'message','role':'user','content':[
                    {'type':'input_text','text':'private prompt sentinel'}]},'1970-01-01T00:00:00Z')+
                codex_row('response_item',{'type':'message','role':'assistant','content':[
                    {'type':'output_text','text':'private response sentinel'}]},'1970-01-01T00:00:30Z'))
            claude_log=root/'claude.jsonl'
            def claude_row(at,uid):
                return json.dumps({'type':'user','timestamp':at,'sessionId':'c','cwd':str(fake.root),
                    'uuid':uid,'message':{'role':'user','content':[{'type':'text','text':'private prompt sentinel'}]}})+'\n'
            claude_log.write_text(claude_row('1970-01-01T00:00:30Z','u1')+
                              claude_row('1970-01-01T00:01:00Z','u2'))
            for harness,path,key,native in [('codex',codex_log,A,'d'),
                                                   ('claude-code',claude_log,B,'c')]:
                index_harness(conn, harness, path, HOUR)
                window(conn,key,harness+':'+native)
                fake.tasks[key]['notes']=[{'at':'1970-01-01T00:00:00Z','by':'fixture','text':'started',
                    'harness_session':harness+':'+native,
                    'harness_session_source':'CODEX_THREAD_ID' if harness=='codex' else 'CLAUDE_CODE_SESSION_ID'}]
            completed(conn,HOUR)
            conn.execute('UPDATE index_runs SET started_ms=?',(HOUR,))
            apply.apply_views(conn)
            with apply.frozen_turn_owners(conn, declarations=DECLARATIONS):
                from obs.work import activity
                snapshot=activity.load(conn)
                activity.resolve_calls(snapshot,conn,env)
                profile=task_profile.assemble(conn,P,snapshot=snapshot, declarations=DECLARATIONS)
            self.assertAlmostEqual(profile['metrics']['activity_estimate_hours'],1/60)
            self.assertTrue(profile['coverage']['complete'])
            def evaluate(file=True):
                return investigate.run(state,env,hours=None if file else .01,projects=['demo'],
                                      file=file,now_ms=2*HOUR,run=fake, declarations=DECLARATIONS)
            dry=evaluate(False)
            self.assertEqual([r['task_id'] for r in dry['projects'][0]['decisions'] if r['state']=='would_file'],[P],dry)
            filed=evaluate()
            self.assertTrue(filed['complete'],filed)
            created=filed['projects'][0]['effects'][0]['investigation_id']
            self.assertEqual(fake.tasks[created]['source'],'obs:postmortem:'+P)
            self.assertEqual(fake.adds,1)
            self.assertEqual(evaluate()['projects'][0]['effects'],[])
            original=fake.tasks[created]['body']
            self.assertNotIn('private prompt sentinel',original)
            fake.tasks[created]['body']='metadata accidentally removed'
            blocked=evaluate()
            self.assertFalse(blocked['complete'])
            self.assertTrue(any(d.get('recovery',{}).get('state')=='recoverable'
                                for d in blocked['projects'][0]['diagnostics']))
            fake.tasks[created]['body']=original
            self.assertTrue(evaluate()['complete'])
            with codex_log.open('a') as out:
                for at in ('1970-01-01T01:00:00Z','1970-01-01T01:01:00Z'):
                    out.write(codex_row('response_item',{'type':'message','role':'assistant','content':[
                        {'type':'output_text','text':'continued'}]},at))
            index_harness(conn, 'codex', codex_log, 2*HOUR)
            completed(conn,2*HOUR)
            later=evaluate()
            self.assertTrue(later['complete'],later)
            self.assertEqual([e['task_id'] for e in later['projects'][0]['effects']],[A])
            self.assertEqual(fake.adds,2)
            self.assertEqual(evaluate()['projects'][0]['effects'],[])
            self.assertTrue(all(args[0] in ('tasks','git') for args in fake.calls))
