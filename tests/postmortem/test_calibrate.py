from support.index_samples import index_harness
import contextlib
import copy
from datetime import datetime,timezone
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from obs.index import db
from obs.work import join
from obs.postmortem import filing as client
from support.postmortem_fixtures import (A,B,P,HOUR,FOREIGN,OWN,REGISTRY,client_environment,completed,register,
                                 resolver_env,session,task,window)
from support.postmortem_fixtures import candidate as call_candidate
from obs.views import apply
from obs.postmortem import eligibility
from obs.work import activity

ROOT=Path(__file__).resolve().parents[2]
SPEC=importlib.util.spec_from_file_location('postmortem_calibrate',ROOT/'scripts/postmortem_calibrate.py')
calibration=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(calibration)
DAY=24*HOUR


def candidate(n, *, project='demo', harness='codex', kind='leaf', opened=0):
    key=f'{project}-{n:06x}'
    return {'candidate_key':f'{key}@{n*HOUR}', 'task_id':key,'as_of_ms':n*HOUR,
            'project':project,'harnesses':[harness],'kind':kind,'longest_still_open_ms':opened,
            'size':'s','complexity':'mid','source_anchors':[
                {'file_id':n+1,'start_offset':0,'end_offset':50}]}


def audit_record(row, attribution='confirmed', investigation='normal'):
    return {k:row[k] for k in ('candidate_key','task_id','as_of_ms','source_anchors')} | {
        'attribution':attribution,'investigation':investigation,'evidence':'Fixture evidence, not a semantic classifier.'}


def stamp(ms):
    return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat().replace('+00:00','Z')


def native(conn, root, harness, key, sid, day, hours, asof, calls=()):
    """A native file of user turns every five minutes for `hours` from `day`, indexed, with
    a start window for `key`; `calls` adds Codex shell calls as (offset from the day ms,
    command)."""
    path=root/(sid+'.jsonl')
    lines=[]
    if harness=='codex':
        lines.append({'timestamp':stamp(day*DAY),'type':'session_meta',
                      'payload':{'id':sid,'cwd':str(root)}})
    for n,at in enumerate(range(day*DAY,day*DAY+hours*HOUR+1,5*60000)):
        if harness=='codex':
            lines.append({'timestamp':stamp(at),'type':'response_item','payload':{
                'type':'message','role':'user','content':[{'type':'input_text','text':'private prompt sentinel'}]}})
        else:
            lines.append({'timestamp':stamp(at),'type':'user','sessionId':sid,'cwd':str(root),
                          'uuid':f'u{n}','message':{'role':'user','content':[
                              {'type':'text','text':'private prompt sentinel'}]}})
        for offset,command in calls:
            if at==day*DAY+offset:
                lines.append({'timestamp':stamp(at),'type':'response_item','payload':{
                    'type':'function_call','name':'exec_command','call_id':f'call{offset}',
                    'arguments':json.dumps({'cmd':command})}})
    path.write_text(''.join(json.dumps(row)+'\n' for row in lines))
    index_harness(conn, harness, path, asof)
    window(conn,key,harness+':'+sid,start=day*DAY)
    return path


def add_agy_pilot_input(conn, root, env, asof):
    from obs import decoder
    from obs.decoder.index import IndexClient
    from obs.harness.index import IndexAdapter
    from support.agy_store import SESSION, build_timed
    from support.harness_metadata import DECLARATIONS
    brain, path = build_timed(root / 'agy-store', decoder.capabilities(env, ROOT), root,
                              start_ms=13 * DAY, hours=2)
    env['OBS_AGY_BRAIN'] = str(brain)
    with IndexClient(env, ROOT, decoder.pinned_revision(ROOT),
                     roots=[{'harness': 'agy', 'path': str(brain)}], harnesses=('claude-code', 'agy')) as idx:
        db.index_file(conn, 'agy', path, None, asof,
                      adapter_factory=lambda src: IndexAdapter(idx, src, declaration=DECLARATIONS['agy'], harness='agy'))
    task(conn, 'demo-00000c')
    window(conn, 'demo-00000c', 'agy:' + SESSION, start=13 * DAY)
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return path


def empty_baseline():
    """Revision 1's results in the shape the frozen study kept: its method window, the five
    comparisons' would-file rows and the audited sample."""
    return {'schema':1,'method':{'window':{'cutoff_ms':10*DAY,'until_ms':70*DAY}},
            'comparisons':[{'threshold_hours':h,'would_file':[]} for h in calibration.HOURS],
            'sample':{'selected':[]}}


def write_baseline(path, data):
    with gzip.open(path,'wt') as handle:
        json.dump(data,handle)
    return path,hashlib.sha256(path.read_bytes()).hexdigest()


class SamplingAndVerdict(unittest.TestCase):
    def test_utc_window_is_sixty_complete_calendar_days(self):
        self.assertEqual(calibration.study_window(70*DAY+11*HOUR),(10*DAY,70*DAY))
        self.assertEqual(calibration.study_window(70*DAY),(10*DAY,70*DAY))
        self.assertEqual(calibration.HOURS,(2,4,8,12,16))

    def test_at_most_twenty_means_all_and_no_unsampled_population(self):
        rows=[candidate(n) for n in range(20)]
        result=calibration.select_sample(rows)
        self.assertEqual(result['selected'],rows)
        self.assertEqual(result['unsampled_count'],0)
        self.assertEqual(result['unrepresented_strata'],[])

    def test_candidate_open_windows_are_evaluated_at_simulated_filing_time(self):
        snapshot={'as_of_ms':20*HOUR,'tasks':{A:{'parent':None,'lane':False,
            'process':'direct','size':'m','complexity':'mid'}},'windows':[
                {'task_id':A,'basis':'window','open_ms':HOUR,'close_ms':12*HOUR},
                {'task_id':A,'basis':'window','open_ms':15*HOUR,'close_ms':None}]}
        row={'task_id':A,'task_ids':[A],'threshold_hours':2,'per_session':[]}
        for filing_hour,expected_hours in ((10,9),(12,0),(16,1)):
            with self.subTest(filing_hour=filing_hour):
                result=calibration._candidate({**row,'as_of_ms':filing_hour*HOUR},snapshot)
                self.assertEqual(result['longest_still_open_ms'],expected_hours*HOUR)

    def test_larger_sample_is_reproducible_includes_longest_open_and_available_strata(self):
        rows=[candidate(n,project=('demo','other','third')[n%3],
                        harness=('codex','claude-code')[n%2],
                        kind=('leaf','planned_parent')[n%2],opened=n*HOUR) for n in range(40)]
        chosen=calibration.select_sample(rows)
        self.assertGreaterEqual(len(chosen['selected']),20)
        self.assertLess(len(chosen['selected']),len(rows))
        self.assertEqual(chosen,calibration.select_sample(list(reversed(rows))))
        self.assertTrue({r['candidate_key'] for r in sorted(rows,key=lambda r:-r['longest_still_open_ms'])[:3]}
                        <= {r['candidate_key'] for r in chosen['selected']})
        self.assertEqual(chosen['unrepresented_strata'],[])
        self.assertEqual(chosen['unsampled_count'],len(rows)-len(chosen['selected']))

    def test_adversarial_visibility_is_separate_from_the_real_sample_gate(self):
        row=candidate(1)
        profile={'source_anchors':{'total':1},'windows':[{
            'open_ms':0,'close_ms':10*HOUR,'evaluation_bound_ms':10*HOUR,
            'last_task_event':{'at_ms':0,'kind':'start','session_key':'codex:s'},
            'hours_since_last_task_event':10,'missing_event_evidence':False,
            'attributed_hours':10,'longest_gap':{'duration_ms':10*HOUR,'attributed_hours':10},
            'off_task_hours':0,'longest_without_own_call_hours':10,'unknown_target_share':None,
            'empty':False,'source_anchors':{'total':1}}]}
        self.assertTrue(calibration.diagnostic_visible(profile))
        synthetic={'name':'stale_interactive_window','basis':'synthetic',
                   'expected_attribution':'leakage','diagnostic_visible':True}
        verdict=calibration.assess([row],[audit_record(row)],named_checks=[synthetic])
        self.assertEqual(verdict['state'],'ready_for_human_review')
        self.assertEqual(verdict['confirmed_attribution_count'],1)
        verdict=calibration.assess([row],[audit_record(row,'leakage')],named_checks=[synthetic])
        self.assertEqual(verdict['state'],'blocked_attribution')
        self.assertEqual(verdict['false_positive_attribution_count'],1)
        self.assertEqual(verdict['expected_normal_duration_count'],1)

    def test_invalid_analyst_record_type_fails_explicitly(self):
        with self.assertRaises(ValueError):
            calibration.assess([candidate(1)],[None])

    def test_missing_or_rebound_source_evidence_is_unresolved_not_confirmed(self):
        row=candidate(1)
        self.assertEqual(calibration.assess([row],[])['state'],'blocked_attribution')
        wrong=audit_record(row)
        wrong['source_anchors'][0]['file_id']=999
        refused=calibration.assess([candidate(1)],[wrong])
        self.assertEqual(refused['unresolved_attribution_count'],1)
        self.assertEqual(refused['cases'][0]['attribution'],'unresolved')
        self.assertEqual(refused['cases'][0]['binding'],'unresolved')
        self.assertEqual(calibration.assess([],[])['state'],'unvalidated')
        missing={**row,'anchors_available':False}
        self.assertEqual(calibration.assess([missing],[audit_record(missing)])['state'],'blocked_attribution')


class Visibility(unittest.TestCase):
    """Required source anchors and window diagnostics for revision 2."""
    def window(self, **changes):
        return {'open_ms':0,'close_ms':10*HOUR,'evaluation_bound_ms':10*HOUR,
                'last_task_event':{'at_ms':0,'kind':'start','session_key':'codex:s'},
                'missing_event_evidence':False,'attributed_hours':10,
                'longest_gap':{'duration_ms':10*HOUR,'attributed_hours':10},'off_task_hours':0,
                'longest_without_own_call_hours':10,'unknown_target_share':None,'empty':False,
                'source_anchors':{'total':1},**changes}

    def visible(self, *windows):
        return calibration.diagnostic_visible({'source_anchors':{'total':1},'windows':list(windows)})

    def test_attributed_window_without_anchors_fails(self):
        empty=self.window(attributed_hours=0,empty=True,source_anchors={'total':0},
                          longest_without_own_call_hours=0,longest_gap={'duration_ms':10*HOUR,'attributed_hours':0})
        self.assertTrue(self.visible(self.window(),empty))
        self.assertFalse(self.visible(self.window(),self.window(source_anchors={'total':0})))
        # The marker cannot excuse a window that attributes hours.
        self.assertFalse(self.visible(self.window(),self.window(source_anchors={'total':0},empty=True)))
        self.assertFalse(self.visible(self.window(attributed_hours=0,source_anchors={'total':0})))

    def test_revision_two_fields_must_be_shown(self):
        for field in ('off_task_hours','longest_without_own_call_hours','unknown_target_share'):
            with self.subTest(field=field):
                shown=self.window()
                del shown[field]
                self.assertFalse(self.visible(shown))


class Study(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.env=client_environment(self.root)
        self.source=self.root/'source'
        self.conn=db.open_index(self.source)
        self.addCleanup(self.conn.close)
        self.asof=70*DAY+10*HOUR
        completed(self.conn,self.asof)
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        self.inputs=[native(self.conn,self.root,'codex',A,'d',11,10,self.asof),
                     native(self.conn,self.root,'claude-code',B,'c',12,4,self.asof)]
        self.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.baseline=write_baseline(self.root/'baseline.json.gz',empty_baseline())

    def calibrate(self, out, env=None):
        return calibration.calibrate(self.source,out,env or self.env,*self.baseline)

    def source_hashes(self):
        return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in [self.source/'index.sqlite',*self.inputs]}

    def test_small_pilot_exercises_backup_reparse_parity_clock_and_report_without_source_writes(self):
        # Missing one indexed harness in the source leaves pilot completeness false.
        incomplete=calibration.pilot(self.source,self.root/'incomplete-pilot',self.env)
        self.assertFalse(incomplete['complete'])
        self.inputs.append(add_agy_pilot_input(self.conn,self.root,self.env,self.asof))
        before=self.source_hashes()
        result=calibration.pilot(self.source,self.root/'pilot',self.env)
        self.assertTrue(result['complete'],result)
        self.assertEqual({r['harness'] for r in result['migration']['files']},{'codex','claude-code','agy'})
        self.assertTrue(result['migration']['scalar_parity'])
        self.assertTrue(all(r['eligible_ticks']>r['compact_rows'] for r in result['migration']['files']))
        self.assertGreater(result['migration']['activity_table_bytes'],0)
        self.assertGreaterEqual(result['migration']['parse_seconds'],0)
        self.assertGreaterEqual(result['migration']['report_seconds'],0)
        self.assertEqual(before,self.source_hashes())
        self.assertEqual(result['method']['index_run']['finished_ms'],self.asof)
        self.assertTrue((self.root/'pilot/source/index.sqlite').is_file())
        self.assertTrue((self.root/'pilot/state/index.sqlite').is_file())

    def test_codex_input_outside_current_roots_decodes_as_codex(self):
        # The fixture's Codex file lies outside every configured Codex root; the native
        # reader read it as Codex regardless, and the decoder must too (Ruling 27).
        from obs.harness import stores
        self.assertFalse(any(self.inputs[0].is_relative_to(root)
                             for root in stores.store_roots(self.env, harnesses=('codex',))['codex']))
        self.inputs.append(add_agy_pilot_input(self.conn,self.root,self.env,self.asof))
        result=calibration.pilot(self.source,self.root/'pilot',self.env)
        codex=next(f for f in result['migration']['files'] if f['harness']=='codex')
        self.assertGreater(codex['parse']['rows'],0)
        self.assertGreater(codex['tick_records'],0)
        self.assertIs(codex['old_scalar_parity'],True)
        self.assertTrue(result['complete'],result['migration']['unknown_sources'])

    def test_method_pins_code_bytes_and_creation_revision_for_reproduction(self):
        result=calibration.pilot(self.source,self.root/'pilot',self.env)
        code=result['method']['code']
        self.assertRegex(code['commit'],r'^[0-9a-f]{40}$')
        self.assertEqual(code['files']['src/obs/postmortem/investigate.py'],
                         hashlib.sha256((ROOT/'src/obs/postmortem/investigate.py').read_bytes()).hexdigest())
        self.assertEqual(code['files']['src/obs/views/sql/task_windows.sql'],
                         hashlib.sha256((ROOT/'src/obs/views/sql/task_windows.sql').read_bytes()).hexdigest())
        self.assertEqual(code['files']['scripts/postmortem_calibrate.py'],
                         hashlib.sha256((ROOT/'scripts/postmortem_calibrate.py').read_bytes()).hexdigest())

    def test_current_schema_inputs_reparse_preserving_unknown_availability_and_frozen_topology(self):
        # Revision 2 rebuilds every input with its own extractor; it never reuses activity.
        self.conn.execute('UPDATE task_records SET evidence_version=5 WHERE task_id=?',(A,))
        self.conn.execute('UPDATE files SET missing_since_ms=1,partial_tail=1 WHERE file_id=2')
        self.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        before=self.source_hashes()
        records=self.conn.execute('SELECT * FROM task_records ORDER BY task_id').fetchall()
        events=self.conn.execute('SELECT * FROM task_events ORDER BY task_id,note_index').fetchall()
        with patch.object(db,'index_file',wraps=db.index_file) as parse,\
             patch.object(client,'collect',side_effect=AssertionError('topology must stay frozen')):
            result=self.calibrate(self.root/'reparsed')
        self.assertEqual(parse.call_count,2)
        self.assertEqual(result['migration']['reused_activity_files'],0)
        self.assertEqual(result['migration']['reparsed_files'],2)
        self.assertEqual(result['migration']['input_population'],2)
        self.assertEqual({r['extraction'] for r in result['migration']['files']},{'reparsed'})
        copied=db.open_index_readonly(self.root/'reparsed/state')
        self.addCleanup(copied.close)
        self.assertEqual(copied.execute('SELECT * FROM task_records ORDER BY task_id').fetchall(),records)
        self.assertEqual(copied.execute('SELECT * FROM task_events ORDER BY task_id,note_index').fetchall(),events)
        self.assertEqual(copied.execute('SELECT missing_since_ms,partial_tail FROM files WHERE file_id=2').fetchone(),(1,1))
        self.assertIn(A,result['population']['coverage']['blocked_task_ids'])
        self.assertIn(B,result['population']['coverage']['blocked_task_ids'])
        self.assertEqual(before,self.source_hashes())

    def test_migration_refuses_reused_activity(self):
        # obs-78769a M3: no pre-merge activity is reused; every selected input is reparsed or unknown.
        out=self.root/'study'
        self.calibrate(out)
        path=out/'migration.json'
        honest=json.loads(path.read_text())
        self.assertEqual((honest['reparsed_files'],honest['unknown_inputs'],honest['input_population']),(2,[],2))
        for change in ({'reused_activity_files':1,'reparsed_files':1},{'reparsed_files':1},
                       {'input_population':3},{'unknown_input_count':1}):
            with self.subTest(change=change):
                path.write_text(json.dumps({**honest,**change}))
                with patch.object(calibration.activity,'attribute',side_effect=AssertionError('attribution ran')),\
                     self.assertRaisesRegex(ValueError,'migration must reparse every input'):
                    self.calibrate(out)
        path.write_text(json.dumps(honest))
        self.assertTrue(self.calibrate(out)['complete'])

    def test_selected_input_whose_freeze_raises_becomes_unknown_and_the_study_completes(self):
        data=self.inputs[0].read_bytes()
        self.inputs[0].write_bytes(data.replace(b'private prompt sentinel',b'changed prompt sentinel',1))
        with patch.object(db,'index_file',wraps=db.index_file) as parse:
            result=self.calibrate(self.root/'changed')
        self.assertEqual(parse.call_count,1)
        migration=result['migration']
        self.assertEqual(migration['unknown_inputs'],[{'file_id':1,'harness':'codex','reason':'indexed_prefix_mismatch'}])
        self.assertEqual((migration['reparsed_files'],migration['unknown_input_count'],migration['input_population']),(1,1,2))
        self.assertIn(migration['unknown_inputs'][0],migration['unknown_sources'])
        self.assertIn(A,result['population']['coverage']['blocked_task_ids'])
        self.assertEqual(len(result['comparisons']),len(calibration.HOURS))

    def test_current_scalar_mismatch_stays_unknown_after_reparse(self):
        self.conn.execute('UPDATE sessions SET active_seconds=active_seconds+1 WHERE file_id=1')
        bad=self.calibrate(self.root/'bad-scalar')
        self.assertIn(A,bad['population']['coverage']['blocked_task_ids'])
        codex=next(f for f in bad['migration']['files'] if f['harness']=='codex')
        self.assertIs(codex['old_scalar_parity'],False)
        self.assertTrue(any(r['reason']=='input_or_clock_unproven' for r in bad['migration']['unknown_sources']))

    def test_completed_migration_refuses_changed_or_replaced_frozen_inputs(self):
        out=self.root/'pilot'
        result=calibration.pilot(self.source,out,self.env)
        path=Path(result['migration']['files'][0]['input_path'])
        original=path.read_bytes()
        path.write_bytes(original.replace(b'private prompt sentinel',b'changed prompt sentinel',1))
        self.assertEqual(path.stat().st_size,len(original))
        with self.assertRaisesRegex(ValueError,'frozen_input_changed'):
            calibration.pilot(self.source,out,self.env)
        path.write_bytes(original)
        saved=path.with_suffix('.saved')
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises((ValueError,OSError)):
            calibration.pilot(self.source,out,self.env)
        path.unlink()
        os.link(saved,path)
        with self.assertRaisesRegex(ValueError,'frozen_input_changed'):
            calibration.pilot(self.source,out,self.env)
        path.unlink()
        saved.rename(path)
        path.chmod(0o644)
        with self.assertRaises((ValueError,OSError)):
            calibration.pilot(self.source,out,self.env)

    def test_recognized_output_cannot_hardlink_working_state_to_immutable_backup(self):
        out=self.root/'pilot'
        calibration.pilot(self.source,out,self.env)
        (out/'migration.json').unlink()
        (out/'state/index.sqlite').unlink()
        os.link(out/'source/index.sqlite',out/'state/index.sqlite')
        digest=hashlib.sha256((out/'source/index.sqlite').read_bytes()).hexdigest()
        with self.assertRaises((ValueError,OSError)):
            calibration.pilot(self.source,out,self.env)
        self.assertEqual(hashlib.sha256((out/'source/index.sqlite').read_bytes()).hexdigest(),digest)

    def test_source_output_aliases_and_nonempty_unknown_directories_refuse_before_migration(self):
        before=self.source_hashes()
        alias=self.root/'alias'
        alias.symlink_to(self.source,target_is_directory=True)
        for target in (self.source,alias,self.source/'inside',self.root):
            with self.subTest(target=target),self.assertRaises(ValueError):
                calibration.pilot(self.source,target,self.env)
        unknown=self.root/'unknown'
        unknown.mkdir()
        (unknown/'keep.txt').write_text('unfinished work')
        with self.assertRaises(ValueError):
            self.calibrate(unknown)
        self.assertEqual((unknown/'keep.txt').read_text(),'unfinished work')
        self.assertEqual(before,self.source_hashes())

    def test_hourly_comparison_has_full_population_and_suppression_lists_and_frozen_labels(self):
        result=self.calibrate(self.root/'study')
        self.assertEqual(result['method']['window'],{'cutoff_ms':10*DAY,'until_ms':70*DAY})
        self.assertTrue(result['method']['retrospective'])
        self.assertEqual(result['method']['topology'],'frozen_snapshot')
        self.assertEqual([r['threshold_hours'] for r in result['comparisons']],list(calibration.HOURS))
        for row in result['comparisons']:
            self.assertEqual(row['first_run_volume'],0)
            self.assertEqual(row['total_qualifying_tasks'],len(row['would_file']))
            self.assertEqual(len(row['volume_series']),60*24+1)
            self.assertEqual(sum(r['count'] for r in row['per_project_week']),len(row['would_file']))
            self.assertEqual(row['distinct_effort_trees'],int(bool(row['would_file'])))
            self.assertIn('size',row['coverage'])
            self.assertIn('complexity',row['coverage'])
        eight=next(r for r in result['comparisons'] if r['threshold_hours']==8)
        self.assertEqual([r['task_id'] for r in eight['would_file']],[A])
        self.assertIn(P,[r['task_id'] for r in eight['suppressed']])
        self.assertEqual(result['verdict']['state'],'awaiting_analyst_threshold')
        self.assertEqual(result['population']['tasks'],3)

    def test_unchanged_clock_reproduces_revision_one_under_its_coverage(self):
        # A parent files only after its child's filing masks the child's earlier hours; the
        # revision-2 decision at each filing hour must apply the same coverage.
        first=self.calibrate(self.root/'first')
        self.assertIn(P,[r['task_id'] for c in first['comparisons'] for r in c['would_file']])
        baseline=write_baseline(self.root/'same.json.gz',{'schema':1,'method':first['method'],
            'comparisons':first['comparisons'],'sample':{'selected':[]}})
        result=calibration.calibrate(self.source,self.root/'second',self.env,*baseline)
        for row in result['revision_comparison']['rows']:
            with self.subTest(hours=row['threshold_hours']):
                self.assertEqual((row['dropped'],row['added']),([],[]))
                self.assertEqual(row['revision1_filings'],row['revision2_filings'])
                self.assertEqual(row['retained_eligible_share'],1 if row['revision1_filings'] else None)

    def test_audit_resume_reuses_the_same_verified_five_threshold_sweeps(self):
        out=self.root/'study'
        first=self.calibrate(out)
        (out/'audit.json').write_text(json.dumps({'schema':1,'study_sha256':first['study_sha256'],
            'threshold_hours':8,'records':[],'named_checks':[]}))
        timings=[]
        with patch.object(eligibility,'simulate',wraps=eligibility.simulate) as simulate:
            for _ in range(3):
                started=time.perf_counter()
                resumed=self.calibrate(out)
                timings.append(time.perf_counter()-started)
                self.assertEqual(resumed['study_sha256'],first['study_sha256'])
                self.assertEqual(resumed['verdict']['state'],'blocked_attribution')
        measured={'warm_audit_seconds':timings,'repeated_sweep_calls':simulate.call_count}
        print(json.dumps(measured,sort_keys=True))
        self.assertEqual(simulate.call_count,0,measured)

    def test_completed_thresholds_resume_and_corrupt_cached_results_refuse(self):
        out=self.root/'study'
        first=self.calibrate(out)
        path=out/'comparisons.json'
        saved=json.loads(path.read_text())
        saved['comparisons']=saved['comparisons'][:2]
        saved['comparisons_sha256']=calibration._digest(saved['comparisons'])
        path.write_text(json.dumps(saved))
        with patch.object(eligibility,'simulate',wraps=eligibility.simulate) as simulate:
            resumed=self.calibrate(out)
        self.assertEqual([call.args[2] for call in simulate.call_args_list],[8,12,16])
        self.assertEqual(resumed['comparisons'],first['comparisons'])
        saved=json.loads(path.read_text())
        saved['comparisons'][0]['total_qualifying_tasks']=999
        path.write_text(json.dumps(saved))
        with self.assertRaises(ValueError):
            self.calibrate(out)

    def test_audit_binds_to_exact_study_and_candidate_sources_and_preserves_backup_on_resume(self):
        out=self.root/'study'
        first=self.calibrate(out)
        backup=hashlib.sha256((out/'source/index.sqlite').read_bytes()).hexdigest()
        audit={'schema':1,'study_sha256':first['study_sha256'],'threshold_hours':8,
               'records':[],'named_checks':[],'recommendation':'Fixture threshold selection.'}
        (out/'audit.json').write_text(json.dumps(audit))
        pending=self.calibrate(out)
        self.assertEqual(pending['verdict']['state'],'blocked_attribution')
        self.assertEqual(len(pending['sample']['selected']),1)
        audit['records']=[audit_record(pending['sample']['selected'][0])]
        (out/'audit.json').write_text(json.dumps(audit))
        final=self.calibrate(out)
        self.assertEqual(final['verdict']['state'],'ready_for_human_review')
        self.assertFalse(final['activation_approved'])
        self.assertEqual(hashlib.sha256((out/'source/index.sqlite').read_bytes()).hexdigest(),backup)
        audit['study_sha256']='0'*64
        (out/'audit.json').write_text(json.dumps(audit))
        with self.assertRaises(ValueError):
            self.calibrate(out)

    def test_late_closed_window_keeps_its_long_gap_in_the_selected_trigger_profile(self):
        from support.dashboard_fixtures import add_event
        add_event(self.conn,A,1,11*DAY+10*HOUR-60000,'note')
        add_event(self.conn,A,2,11*DAY+10*HOUR,'close','codex:d',state='done')
        out=self.root/'study'
        first=self.calibrate(out)
        (out/'audit.json').write_text(json.dumps({'schema':1,'study_sha256':first['study_sha256'],
            'threshold_hours':8,'records':[],'named_checks':[]}))
        selected=self.calibrate(out)['sample']['selected'][0]
        diagnosed=selected['profile']['windows'][0]
        self.assertEqual(diagnosed['close_ms'],11*DAY+10*HOUR)
        self.assertEqual(diagnosed['longest_gap']['duration_ms'],9*HOUR)
        self.assertEqual(diagnosed['longest_gap']['attributed_hours'],9)
        self.assertTrue(selected['diagnostic_visible'])

    def test_old_schema_and_task_projection_upgrade_only_the_owned_copy(self):
        from support.postmortem_fixtures import FakeTasks,live_task
        fake=FakeTasks(self.root)
        fake.tasks={P:live_task(P,process='planned',lane=True),
                    A:live_task(A,parent=P,source='fixture:source'), B:live_task(B,parent=P)}
        self.conn.execute('DROP TABLE activity_intervals')
        self.conn.execute('ALTER TABLE task_records DROP COLUMN source')
        self.conn.execute('ALTER TABLE task_records DROP COLUMN lane')
        self.conn.execute('UPDATE task_records SET evidence_version=5')
        self.conn.execute('UPDATE files SET indexed_schema=15')
        self.conn.execute('PRAGMA user_version=15')
        self.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        before=self.source_hashes()
        original_collect=client.collect
        original_resolve=calibration.names.resolve
        def collect(env,project):
            return original_collect(env,project,run=fake)
        def resolve(inputs,env,*args,**kwargs):
            return original_resolve(inputs,env,run=fake)
        with patch.object(calibration.client,'collect',side_effect=collect),             patch.object(calibration.names,'resolve',side_effect=resolve):
            result=self.calibrate(self.root/'study')
        self.assertEqual(result['migration']['task_projection']['refreshed_projects'],['demo'])
        self.assertEqual(result['migration']['database_bytes_before'],(self.source/'index.sqlite').stat().st_size)
        self.assertEqual(before,self.source_hashes())
        copied=db.open_index_readonly(self.root/'study/state')
        self.addCleanup(copied.close)
        row=copied.execute('SELECT lane,evidence_version FROM task_records WHERE task_id=?',(P,)).fetchone()
        self.assertEqual(row,(1,join.EVIDENCE_VERSION))
        self.assertEqual(copied.execute('SELECT source FROM task_records WHERE task_id=?',(A,)).fetchone()[0],
                         'fixture:source')

    def test_input_changing_during_capture_cannot_leave_a_confirmed_clock(self):
        original=calibration._sha
        calls=[]
        def changed(path):
            value=original(path)
            if Path(path).name=='1.jsonl' and Path(path).parent.name=='inputs':
                calls.append(True)
                if len(calls)>1:
                    return '0'*64
            return value
        with patch.object(calibration,'_sha',side_effect=changed):
            result=self.calibrate(self.root/'study')
        self.assertIn(A,result['population']['coverage']['blocked_task_ids'])
        self.assertTrue(result['migration']['unknown_sources'])

    def test_input_disappearing_after_parse_is_unknown_without_losing_other_sources(self):
        original=calibration._sha
        calls=[]
        def vanished(path):
            if Path(path).name=='1.jsonl' and Path(path).parent.name=='inputs':
                calls.append(True)
                if len(calls)>1:
                    raise FileNotFoundError('fixture input disappeared')
            return original(path)
        with patch.object(calibration,'_sha',side_effect=vanished):
            result=self.calibrate(self.root/'study')
        self.assertIn(A,result['population']['coverage']['blocked_task_ids'])
        self.assertEqual([r['harness'] for r in result['migration']['files']],['claude-code'])
        self.assertEqual(result['migration']['unknown_inputs'],
                         [{'file_id':1,'harness':'codex','reason':'input_missing_after_parse'}])
        self.assertEqual(len(result['comparisons']),len(calibration.HOURS))

    def test_raw_inputs_are_frozen_at_the_indexed_span_before_later_growth(self):
        from datetime import datetime,timezone
        recorded=self.conn.execute("SELECT span_sha256,byte_offset FROM files WHERE harness='codex'").fetchone()
        with self.inputs[0].open('a') as handle:
            for at in range(11*DAY+10*HOUR+5*60000,11*DAY+11*HOUR+1,5*60000):
                handle.write(json.dumps({'type':'response_item','timestamp':
                    datetime.fromtimestamp(at/1000,timezone.utc).isoformat().replace('+00:00','Z'),
                    'payload':{'type':'message','role':'user','content':[{'type':'input_text','text':'later growth'}]}})+'\n')
        before=self.source_hashes()
        out=self.root/'pilot'
        result=calibration.pilot(self.source,out,self.env)
        codex=next(f for f in result['migration']['files'] if f['harness']=='codex')
        self.assertEqual(codex['input_sha256'],recorded[0])
        self.assertTrue(Path(codex['input_path']).is_relative_to(out))
        self.assertEqual(Path(codex['input_path']).stat().st_size,recorded[1])
        self.assertTrue(codex['old_scalar_parity'])
        self.assertEqual(before,self.source_hashes())

    def test_interrupted_replay_restores_original_availability_when_resumed(self):
        self.inputs.append(add_agy_pilot_input(self.conn,self.root,self.env,self.asof))
        out=self.root/'pilot'
        original=db.index_file
        interrupted=[]
        def stop_after_replay(*args,**kwargs):
            result=original(*args,**kwargs)
            if not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt()
            return result
        with patch.object(db,'index_file',side_effect=stop_after_replay),self.assertRaises(KeyboardInterrupt):
            calibration.pilot(self.source,out,self.env)
        resumed=calibration.pilot(self.source,out,self.env)
        self.assertTrue(resumed['complete'])
        copied=db.open_index_readonly(out/'state')
        self.addCleanup(copied.close)
        self.assertEqual(copied.execute('SELECT COUNT(*) FROM files WHERE missing_since_ms IS NOT NULL').fetchone()[0],0)
        self.assertTrue(all(f['old_scalar_parity'] for f in resumed['migration']['files']))

    def test_missing_raw_input_remains_unknown_in_population_and_anchor_coverage(self):
        self.inputs[0].unlink()
        result=self.calibrate(self.root/'study')
        self.assertTrue(result['migration']['unknown_sources'])
        self.assertGreater(len(result['population']['coverage']['blocked_task_ids']),0)

    def test_tool_imports_its_own_checkout_when_launched_from_another_directory(self):
        self.inputs.append(add_agy_pilot_input(self.conn,self.root,self.env,self.asof))
        other=self.root/'other-cwd'
        other.mkdir()
        (other/'obs').mkdir()
        (other/'obs/__init__.py').write_text('raise RuntimeError("wrong checkout")\n')
        done=subprocess.run([sys.executable,str(ROOT/'scripts/postmortem_calibrate.py'),
            '--source-state',str(self.source),'--output',str(self.root/'pilot'), '--pilot'],
            cwd=other,env=self.env,capture_output=True,text=True)
        self.assertEqual(done.returncode,0,done.stderr)
        self.assertTrue(json.loads(done.stdout)['complete'])
        self.assertNotIn('private prompt sentinel',done.stdout)


class ReAudit(unittest.TestCase):
    """Two independent tasks; A's codex session reads
    another project's file two hours in and its own plan three hours later."""
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.env={**client_environment(self.root),**resolver_env(self.root)}
        self.source=self.root/'source'
        conn=db.open_index(self.source)
        self.addCleanup(conn.close)
        self.asof=70*DAY+10*HOUR
        completed(conn,self.asof)
        task(conn,A)
        task(conn,B)
        self.inputs=[native(conn,self.root,'codex',A,'d',11,10,self.asof,
                            calls=[(2*HOUR,'cat '+FOREIGN),(5*HOUR,'cat '+OWN)]),
                     native(conn,self.root,'claude-code',B,'c',12,4,self.asof)]
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.baseline=write_baseline(self.root/'empty.json.gz',empty_baseline())

    def calibrate(self, out, baseline=None):
        return calibration.calibrate(self.source,out,self.env,*(baseline or self.baseline))

    @staticmethod
    def filed(result, hours):
        return next(c for c in result['comparisons'] if c['threshold_hours']==hours)['would_file']

    def test_frozen_resolver_map_survives_a_registry_change(self):
        out=self.root/'study'
        first=self.calibrate(out)
        # The triage stretch (2 h to 5 h) leaves A seven hours: it files at H4, not at H8.
        self.assertEqual(self.filed(first,8),[])
        self.assertEqual([(r['task_id'],r['off_task_hours']) for r in self.filed(first,4)],[(A,3)])
        saved=json.loads((out/'resolver-map.json').read_text())
        self.assertEqual(set(saved),{'schema','registry_fingerprint','home','results','warnings'})
        self.assertEqual(saved['warnings'],[])
        self.assertEqual(saved['results'][FOREIGN]['prefix'],'ops')
        self.assertEqual(first['resolver_map']['sha256'],
                         hashlib.sha256((out/'resolver-map.json').read_bytes()).hexdigest())
        register(self.root,{'demo':REGISTRY['demo']})
        self.assertNotEqual(calibration.names.fingerprint(self.env),saved['registry_fingerprint'])
        (out/'comparisons.json').unlink()
        (out/'revision-comparison.json').unlink()
        with patch.object(calibration.names,'resolve',side_effect=AssertionError('live resolver read')):
            second=self.calibrate(out)
        self.assertEqual(second['study_sha256'],first['study_sha256'])
        self.assertEqual(second['comparisons'],first['comparisons'])
        # Control: a new study under the changed registry no longer sees the stretch.
        fresh=self.calibrate(self.root/'fresh')
        self.assertEqual([r['task_id'] for r in self.filed(fresh,8)],[A])
        self.assertNotEqual(fresh['study_sha256'],first['study_sha256'])

    def test_missing_or_mismatched_map_refuses(self):
        conn=db.open_index(self.source)
        try:
            add_agy_pilot_input(conn,self.root,self.env,self.asof)
        finally:
            conn.close()
        out=self.root/'study'
        calibration.pilot(self.source,out,self.env)
        path=out/'resolver-map.json'
        marker=out/calibration.MARKER
        honest,recorded=path.read_bytes(),marker.read_bytes()
        data=json.loads(honest)
        data['results'][FOREIGN]['status']='unregistered'
        forged=json.dumps(data).encode()
        def rewritten(saved):
            path.write_text(json.dumps(saved))
            marker.write_text(json.dumps({**json.loads(recorded),
                'resolver_map_sha256':hashlib.sha256(path.read_bytes()).hexdigest()}))
        for name,write in (('missing',lambda: path.unlink()),
                           ('changed',lambda: path.write_bytes(forged)),
                           ('malformed',lambda: rewritten({**data,'results':[]})),
                           ('without warnings',lambda: rewritten({k:v for k,v in data.items() if k!='warnings'})),
                           ('malformed warnings',lambda: rewritten({**data,'warnings':[3]})),
                           ('unrecorded',lambda: marker.write_text(json.dumps(
                               {k:v for k,v in json.loads(recorded).items() if k!='resolver_map_sha256'})))):
            with self.subTest(name=name):
                write()
                with patch.object(calibration.names,'resolve',side_effect=AssertionError('live resolver read')),\
                     self.assertRaisesRegex(ValueError,'frozen resolver map missing or mismatched'):
                    calibration.pilot(self.source,out,self.env)
                path.write_bytes(honest)
                marker.write_bytes(recorded)
        self.assertTrue(calibration.pilot(self.source,out,self.env)['complete'])

    def test_resolver_warnings_are_kept_in_the_frozen_map(self):
        out=self.root/'study'
        warning='root /w/ops: directory missing'
        result=calibration.pilot(self.source,out,{**self.env,'FAKE_RESOLVE_WARNINGS':json.dumps([warning])})
        saved=json.loads((out/'resolver-map.json').read_text())
        self.assertEqual(saved['warnings'],[warning])
        self.assertEqual(result['resolver_map']['warnings'],[warning])

    def test_baseline_hash_mismatch_refuses(self):
        path,digest=self.baseline
        out=self.root/'study'
        with patch.object(calibration,'_prepare',side_effect=AssertionError('work began')),\
             self.assertRaisesRegex(ValueError,'baseline sha256 mismatch'):
            calibration.calibrate(self.source,out,self.env,path,'0'*64)
        self.assertFalse(out.exists())
        broken=self.root/'broken.json.gz'
        bad,bad_digest=write_baseline(broken,{**empty_baseline(),'comparisons':[]})
        with self.assertRaisesRegex(ValueError,'baseline malformed'):
            calibration.calibrate(self.source,out,self.env,bad,bad_digest)
        other=write_baseline(self.root/'other.json.gz',{**empty_baseline(),'method':{'window':{'cutoff_ms':0,'until_ms':60*DAY}}})
        with self.assertRaisesRegex(ValueError,'baseline window'):
            calibration.calibrate(self.source,out,self.env,*other)

    def test_revision_comparison_counts_dropped_and_added(self):
        # Revision 1's clock: without ops registered the triage read is no target.
        register(self.root,{'demo':REGISTRY['demo']})
        revision1=self.calibrate(self.root/'revision1')
        eight=self.filed(revision1,8)
        self.assertEqual([(r['task_id'],r['as_of_ms'],r['eligible_activity_hours']) for r in eight],
                         [(A,11*DAY+9*HOUR,9)])
        baseline=write_baseline(self.root/'baseline.json.gz',{'schema':1,'method':revision1['method'],
            'comparisons':revision1['comparisons'],'sample':{'selected':eight}})
        register(self.root,REGISTRY)
        out=self.root/'revision2'
        result=self.calibrate(out,baseline)
        rows={r['threshold_hours']:r for r in result['revision_comparison']['rows']}
        self.assertEqual(list(rows),list(calibration.HOURS))
        self.assertEqual(rows[8],{'threshold_hours':8,'revision1_filings':1,'revision2_filings':0,
            'dropped':[A],'added':[],'unknown_tasks':[],'retained_eligible_share':6/9,'off_task_hours':3,
            'unknown_target_share':0})
        self.assertEqual(set(rows[16]),set(rows[8]))
        self.assertIsNone(rows[16]['retained_eligible_share'])
        self.assertEqual((rows[2]['dropped'],rows[2]['added']),([],[]))
        [case]=result['revision_comparison']['cases']
        self.assertEqual(case['candidate_key'],eight[0]['candidate_key'])
        self.assertEqual((case['revision1_eligible_hours'],case['eligible_activity_hours'],
                          case['state'],case['threshold_crossed_ms']),(9,6,'below_limit',None))
        self.assertEqual(case['off_task_stretches']['count'],1)
        self.assertEqual(result['revision_comparison']['baseline_sha256'],baseline[1])
        # A rerun reads the verified cached comparison; a different baseline refuses it.
        with patch.object(calibration.eligibility,'decide_prepared',side_effect=AssertionError('recomputed')):
            self.assertEqual(self.calibrate(out,baseline)['revision_comparison'],result['revision_comparison'])
        with self.assertRaisesRegex(ValueError,'invalid frozen revision comparison cache'):
            self.calibrate(out)

    def test_blocked_revision_one_filing_is_listed_and_excluded_from_the_figures(self):
        register(self.root,{'demo':REGISTRY['demo']})
        revision1=self.calibrate(self.root/'revision1')
        self.assertEqual(sorted(r['task_id'] for r in self.filed(revision1,2)),[A,B])
        baseline=write_baseline(self.root/'baseline.json.gz',{'schema':1,'method':revision1['method'],
            'comparisons':revision1['comparisons'],'sample':{'selected':[]}})
        register(self.root,REGISTRY)
        # B's input no longer matches its indexed prefix: unknown under revision 2.
        data=self.inputs[1].read_bytes()
        self.inputs[1].write_bytes(data.replace(b'private prompt sentinel',b'changed prompt sentinel',1))
        result=self.calibrate(self.root/'revision2',baseline)
        self.assertIn(B,result['population']['coverage']['blocked_task_ids'])
        two=next(r for r in result['revision_comparison']['rows'] if r['threshold_hours']==2)
        # Over A alone, at its revision-1 filing hour (3 h): 2 h retained, 1 h off task, one known call.
        self.assertEqual((two['dropped'],two['unknown_tasks']),([B],[B]))
        self.assertEqual((two['retained_eligible_share'],two['off_task_hours'],two['unknown_target_share']),
                         (2/3,1,0))

    def test_calibrate_requires_a_baseline_and_pilot_takes_none(self):
        path,digest=self.baseline
        common=['--source-state',str(self.source),'--output',str(self.root/'cli')]
        for argv in ([*common,'--calibrate'],[*common,'--calibrate','--baseline',str(path)],
                     [*common,'--pilot','--baseline',str(path),'--baseline-sha256',digest]):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit) as raised,contextlib.redirect_stderr(io.StringIO()):
                    calibration.main(argv)
                self.assertEqual(raised.exception.code,2)
        self.assertFalse((self.root/'cli').exists())


class RevisionFigures(unittest.TestCase):
    """A planned parent P and its step A both filed under revision 1 at one hour (10 h).
    A's session s reads another project's file at 2 h and its own plan at 5 h; P's own
    session q does the same at 1 h and 2 h. Revision 2 leaves A 7 h and P, under A's
    same-hour mask, 9 h of q."""
    WINDOW={'cutoff_ms':0,'until_ms':10*HOUR}

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.env=resolver_env(root)
        conn=db.open_index(root/'state')
        self.addCleanup(conn.close)
        completed(conn,48*HOUR)
        task(conn,P,process='planned')
        task(conn,A,parent=P)
        session(conn,1,'s',((0,10*HOUR),))
        session(conn,2,'q',((0,10*HOUR),))
        window(conn,A,'codex:s')
        window(conn,P,'codex:q')
        call_candidate(conn,20,2*HOUR,paths=[FOREIGN])
        call_candidate(conn,50,5*HOUR,paths=[OWN])
        call_candidate(conn,10,HOUR,file_id=2,sid='q',paths=[FOREIGN])
        call_candidate(conn,20,2*HOUR,file_id=2,sid='q',paths=[OWN])
        apply.apply_views(conn)
        self.snapshot=activity.load(conn)
        activity.resolve_calls(self.snapshot,conn,self.env)
        self.attributed=activity.attribute(self.snapshot)

    def revise(self, a_as_of=10*HOUR, p_as_of=10*HOUR):
        def filed(key, as_of, eligible):
            return {'task_id':key,'candidate_key':f'{key}@{as_of}:H8','as_of_ms':as_of,
                    'activation_cutoff_ms':0,'task_ids':sorted(activity.descendants(self.snapshot['tasks'],key)),
                    'threshold_hours':8,'eligible_activity_hours':eligible}
        baseline={'method':{'window':self.WINDOW},'comparisons':[{'threshold_hours':8,
            'would_file':[filed(A,a_as_of,10),filed(P,p_as_of,10)]}]}
        rows,decided=calibration._revise(self.snapshot,self.attributed,baseline,
                                         [{'threshold_hours':8,'would_file':[]}],self.WINDOW)
        return rows[0],{r['task_id']:row for r,row in decided.values()}

    def test_nested_filings_count_off_task_time_once_on_the_eligible_basis(self):
        figures,rows=self.revise()
        # Each row's own figure unions every off-task fragment before masks: P's spans A's 2-5 h too.
        self.assertEqual((rows[A]['off_task_hours'],rows[P]['off_task_hours']),(3,4))
        # The clock lost 3 h of A and 1 h of P's residual: 4 h, beside 16 of 20 eligible hours kept.
        self.assertEqual((rows[A]['eligible_off_task_hours'],rows[P]['eligible_off_task_hours']),(3,1))
        self.assertEqual((figures['retained_eligible_share'],figures['off_task_hours']),(16/20,4))

    def test_same_hour_descendant_filing_masks_the_parent_residual(self):
        _,rows=self.revise()
        # A stays below H under revision 2, so no planned mask: only revision 1's same-hour
        # filing of the descendant takes A's time out of P's clock.
        self.assertEqual(rows[A]['state'],'below_limit')
        self.assertEqual((rows[P]['state'],rows[P]['eligible_activity_hours']),('would_file',9))
        self.assertEqual([d['source_task_id'] for d in rows[P]['coverage_deductions']],[A])
        # The ancestor's same-hour filing never masks the descendant.
        self.assertEqual((rows[A]['eligible_activity_hours'],rows[A]['coverage_deductions']),(7,[]))
        # Control: a descendant filed at a later hour leaves the parent's clock whole.
        _,later=self.revise(a_as_of=11*HOUR)
        self.assertEqual((later[P]['eligible_activity_hours'],later[P]['coverage_deductions']),(10,[]))
