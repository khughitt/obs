import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs.views import apply
from obs.postmortem import eligibility
from obs.postmortem import metadata
from obs.work import activity
from support.postmortem_fixtures import (A, B, P, HOUR, FOREIGN, OWN, candidate, completed, resolver_env,
                                 session, task, window)


def metadata_block(source=A, covered=None, cutoff=0, as_of=10*HOUR, hours=8, **changes):
    data={'source_task_id':source,'covered_task_ids':covered if covered is not None else [source],
          'activation_cutoff_ms':cutoff,'as_of_ms':as_of,'threshold_hours':hours,'method_version':2}
    data.update(changes)
    return '```obs-postmortem/1\n'+json.dumps(data)+'\n```'


def investigation(source=A, covered=None, cutoff=0, as_of=10*HOUR, hours=8, **changes):
    row={'id':'demo-abcdef','source':'obs:postmortem:'+source,'status':'done',
         'title':'A title the investigator edited',
         'body':metadata_block(source,covered,cutoff,as_of,hours)}
    row.update(changes)
    return row


def unrelated_investigations(count):
    return [investigation(f'other-{n:06x}',id=f'other-{n+0x100000:06x}') for n in range(count)]


class Metadata(unittest.TestCase):
    def test_one_exact_versioned_block_has_unique_canonical_members(self):
        result=metadata.metadata('Context\n'+metadata_block(covered=[B,A]))
        self.assertEqual(set(result['covered_task_ids']),{A,B})
        for changes in [{'covered_task_ids':[A,A]},{'covered_task_ids':[B]},
                        {'source_task_id':'not-an-id'},{'method_version':True},
                        {'method_version':1},{'activation_cutoff_ms':True},
                        {'activation_cutoff_ms':10*HOUR},{'as_of_ms':-1},
                        {'threshold_hours':True},{'threshold_hours':0},
                        {'threshold_hours':float('nan')},{'threshold_hours':float('inf')},
                        {'unexpected':1}]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                metadata.metadata(metadata_block(**changes))

    def test_missing_multiple_unknown_and_duplicate_key_blocks_refuse(self):
        block=metadata_block()
        duplicate=block.replace('"source_task_id":', '"source_task_id":"demo-00000b", "source_task_id":')
        for body in ['',block+'\n'+block,block.replace('/1','/2'),
                     block+'\n```obs-postmortem/2\n',duplicate]:
            with self.subTest(body=body),self.assertRaises(ValueError):
                metadata.metadata(body)


class Decisions(unittest.TestCase):
    """Revision 2: off-task stretches leave the threshold clock; masks keep their contract."""
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn=db.open_index(Path(tmp.name)/'state')
        self.addCleanup(self.conn.close)
        self.env=resolver_env(Path(tmp.name))
        completed(self.conn,48*HOUR)

    def decide(self,hours):
        apply.apply_views(self.conn)
        snap=activity.load(self.conn)
        activity.resolve_calls(snap,self.conn,self.env)
        result=eligibility.decide(snap,activity.attribute(snap),hours=hours,cutoffs={'demo':0},
                                 investigations=[])
        return result,{r['task_id']:r for r in result['decisions']}

    def test_relay_shape_no_longer_crosses_on_its_triage(self):
        task(self.conn)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn)
        # The synthetic triage includes a link-reached home read (neutral), another
        # project's tool by path twice (foreign), an unreadable loop (unknown), an own plan path.
        candidate(self.conn,10,HOUR,paths=['~/.agents/skills/tdd/SKILL.md'])
        candidate(self.conn,20,2*HOUR,paths=['/w/ops/identity-mirror.toml',FOREIGN])
        candidate(self.conn,30,3*HOUR,paths=[FOREIGN])
        candidate(self.conn,35,3*HOUR+HOUR//2,parsed=False)
        candidate(self.conn,40,4*HOUR,paths=[OWN])
        _,rows=self.decide(9.5)
        row=rows[A]
        self.assertEqual(row['state'],'below_limit')
        self.assertEqual((row['activity_estimate_hours'],row['initial_eligible_activity_hours'],
                          row['eligible_activity_hours'],row['off_task_hours']),(10,8,8,2))
        self.assertEqual(row['method_version'],2)

    def test_filed_step_mask_hides_its_off_task_time_from_parent(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn,A)
        # Naming only the sibling is foreign to the step and own work for the planned parent.
        candidate(self.conn,10,HOUR,tasks=[B])
        candidate(self.conn,20,2*HOUR,tasks=[A])
        result,rows=self.decide(8.5)
        self.assertEqual((rows[A]['state'],rows[A]['eligible_activity_hours'],rows[A]['off_task_hours']),
                         ('would_file',9,1))
        self.assertEqual((rows[P]['initial_eligible_activity_hours'],rows[P]['off_task_hours']),(10,0))
        # Once the step files, its mask covers its whole candidate time, the stretch included.
        self.assertEqual((rows[P]['state'],rows[P]['eligible_activity_hours']),('covered',0))
        self.assertEqual([d['deducted_activity_hours'] for d in rows[P]['coverage_deductions']],[10])
        mask=result['planned_coverage'][0]
        self.assertEqual(set(mask),metadata.FIELDS)
        self.assertEqual(mask['method_version'],2)
        self.assertEqual(metadata.metadata('```obs-postmortem/1\n'+json.dumps(mask)+'\n```'),mask)

    def test_one_project_decision_classifies_only_that_projects_tasks(self):
        # `obs postmortem` decides each project in turn, as `_project` does: every task's
        # sessions are classified once across the run, not once per evaluated project.
        other='ops-00000c'
        task(self.conn)
        task(self.conn,other)
        session(self.conn,1,'s',((0,4*HOUR),))
        session(self.conn,2,'q',((0,4*HOUR),))
        window(self.conn)
        window(self.conn,other,'codex:q')
        apply.apply_views(self.conn)
        snap=activity.load(self.conn)
        activity.resolve_calls(snap,self.conn,self.env)
        attributed=activity.attribute(snap)
        seen=[]
        real=activity.scope_fragments
        def counted(snapshot,fragments,task_id):
            seen.append(task_id)
            return real(snapshot,fragments,task_id)
        with patch.object(activity,'scope_fragments',side_effect=counted):
            for project in ('demo','ops'):
                result=eligibility.decide(snap,attributed,hours=1,cutoffs={project:0},investigations=[])
                self.assertEqual([r['task_id'] for r in result['decisions']],[A if project=='demo' else other])
        self.assertEqual(sorted(seen),[A,other])


class Policy(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn=db.open_index(Path(tmp.name)/'state')
        self.addCleanup(self.conn.close)
        self.env=resolver_env(Path(tmp.name))
        completed(self.conn,48*HOUR)

    def evidence(self):
        apply.apply_views(self.conn)
        snap=activity.load(self.conn)
        activity.resolve_calls(snap,self.conn,self.env)
        return snap,activity.attribute(snap)

    def decide(self,hours=8,cutoff=0,investigations=None,**kwargs):
        snap,attr=self.evidence()
        return eligibility.decide(snap,attr,hours=hours,cutoffs={'demo':cutoff},
                                 investigations=investigations or [],**kwargs)

    def states(self,result):
        return {r['task_id']:r for r in result['decisions']}

    def two_children(self,a_hours,b_hours,concurrent=False):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        session(self.conn,1,'a',((0,a_hours*HOUR),))
        start=0 if concurrent else a_hours*HOUR
        session(self.conn,2,'b',((start,start+b_hours*HOUR),))
        window(self.conn,A,'codex:a')
        window(self.conn,B,'codex:b')

    def test_ten_and_four_files_the_deep_child_then_leaves_parent_residual_four(self):
        self.two_children(10,4)
        result=self.decide()
        rows=self.states(result)
        self.assertEqual([r['task_id'] for r in result['decisions'] if r['state']=='would_file'],[A])
        self.assertEqual(rows[P]['eligible_activity_hours'],4)
        self.assertEqual(rows[P]['initial_eligible_activity_hours'],14)
        self.assertEqual(result['planned_coverage'][0]['covered_task_ids'],[A])
        self.assertLess(result['decisions'].index(rows[A]),result['decisions'].index(rows[P]))

    def test_sequential_six_and_six_files_planned_parent(self):
        self.two_children(6,6)
        rows=self.states(self.decide())
        self.assertEqual(rows[P]['state'],'would_file')
        self.assertEqual(rows[P]['eligible_activity_hours'],12)
        self.assertEqual(rows[A]['state'],'below_limit')
        self.assertEqual(rows[B]['state'],'below_limit')

    def test_parent_coverage_ends_at_A_so_an_uninvestigated_child_can_later_file(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        session(self.conn,spans=((0,20*HOUR),))
        window(self.conn,A)
        prior=investigation(P,[P,A],as_of=10*HOUR)
        rows=self.states(self.decide(investigations=[prior]))
        self.assertEqual(rows[A]['state'],'would_file')
        self.assertEqual(rows[A]['eligible_activity_hours'],10)
        self.assertEqual(rows[P]['state'],'already_investigated')

    def test_twenty_before_cutoff_and_one_after_is_one_eligible_hour(self):
        task(self.conn)
        session(self.conn,spans=((0,21*HOUR),))
        window(self.conn)
        row=self.states(self.decide(cutoff=20*HOUR))[A]
        self.assertEqual((row['ordinary_activity_hours'],row['eligible_activity_hours']), (21,1))
        self.assertEqual(row['state'],'below_limit')

    def test_trigger_anchors_exclude_pre_cutoff_and_covered_sources_before_bounding(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        for n in range(1,22):
            session(self.conn,n,str(n),(((n-1)*HOUR,n*HOUR),))
            window(self.conn,A,'codex:'+str(n))
        for cutoff,prior in [(20*HOUR,[]),(0,[investigation(P,[P,A],as_of=20*HOUR)])]:
            with self.subTest(cutoff=cutoff):
                row=self.states(self.decide(hours=.5,cutoff=cutoff,investigations=prior))[A]
                self.assertEqual(row['state'],'would_file')
                self.assertEqual(row['eligible_activity_hours'],1)
                anchors=row['eligible_source_anchors']
                self.assertEqual(anchors['total'],1)
                self.assertEqual(anchors['rows'][0]['file_id'],21)
                self.assertEqual(anchors['rows'][0]['start_ms'],20*HOUR)
                self.assertEqual(anchors['rows'][0]['end_ms'],21*HOUR)

    def test_exactly_H_is_not_a_crossing(self):
        task(self.conn)
        session(self.conn,spans=((0,8*HOUR),))
        window(self.conn)
        self.assertEqual(self.states(self.decide())[A]['state'],'below_limit')

    def test_direct_and_unassessed_parents_own_exclusive_work_stays_report_only(self):
        task(self.conn,P,process='direct')
        task(self.conn,A,parent=P)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn,P)
        for process in ('direct',None):
            self.conn.execute('UPDATE task_records SET process=? WHERE task_id=?',(process,P))
            row=self.states(self.decide())[P]
            self.assertEqual(row['state'],'ineligible')
            self.assertEqual(row['ineligible_reason'],'non_planned_parent')
            self.assertEqual(row['eligible_activity_hours'],10)

    def test_lanes_dropped_moved_generated_and_recurring_tasks_are_excluded(self):
        cases=[('demo-000001',{'lane':True,'process':'planned'},'lane'),
               ('demo-000002',{'status':'dropped'},'dropped'),
               ('demo-000003',{'status':'moved'},'moved'),
               ('demo-000004',{'source':'obs:postmortem:'+A},'generated_investigation'),
               ('demo-000005',{'every':'1w'},'recurring'),
               ('demo-000006',{'status':'dropped','decayed':1},'decayed')]
        for n,(key,fields,reason) in enumerate(cases,1):
            task(self.conn,key,**fields)
            session(self.conn,n,key,((0,10*HOUR),))
            window(self.conn,key,'codex:'+key)
        rows=self.states(self.decide())
        for key,fields,reason in cases:
            self.assertEqual((rows[key]['state'],rows[key]['ineligible_reason']),('ineligible',reason))

    def test_concurrent_sibling_survives_coverage_of_childs_same_wall_time(self):
        self.two_children(10,10,concurrent=True)
        rows=self.states(self.decide(investigations=[investigation(A,[A],as_of=48*HOUR)]))
        self.assertEqual(rows[B]['state'],'would_file')
        self.assertEqual(rows[B]['eligible_activity_hours'],10)

    def test_partial_membership_cannot_mask_shared_sibling_work(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn,A)
        window(self.conn,B)
        rows=self.states(self.decide(investigations=[investigation(A,[A],as_of=48*HOUR)]))
        self.assertEqual(rows[P]['state'],'would_file')
        self.assertEqual(rows[P]['eligible_activity_hours'],10)

    def test_unrelated_masks_have_bounded_work_and_preserve_the_entire_payload(self):
        task(self.conn,A)
        task(self.conn,B)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn,A)
        baseline=self.decide()
        original=activity.eligible_intervals
        work=0
        def budgeted(*args,**kwargs):
            nonlocal work
            work+=len(kwargs.get('coverages') or [])
            self.assertLessEqual(work,2000,'unrelated masks must not cause squared prefix work')
            return original(*args,**kwargs)
        with patch.object(activity,'eligible_intervals',side_effect=budgeted):
            actual=self.decide(investigations=unrelated_investigations(200))
        self.assertEqual(actual,baseline)

    def test_scoped_masks_preserve_overlap_order_and_new_child_deductions(self):
        self.two_children(10,10,concurrent=True)
        relevant=[investigation(P,[P,A],as_of=4*HOUR),
                  investigation('other-abcdef',['other-abcdef',A],as_of=6*HOUR,id='other-fedcba')]
        noise=unrelated_investigations(30)
        for ordered in (relevant,list(reversed(relevant))):
            baseline=self.decide(investigations=ordered)
            actual=self.decide(investigations=[*noise[:15],*ordered,*noise[15:]])
            self.assertEqual(actual,baseline)
            rows=self.states(actual)
            self.assertEqual(rows[B]['state'],'would_file')
            self.assertEqual(rows[B]['eligible_source_anchors']['rows'][0]['file_id'],2)
            self.assertEqual(rows[P]['eligible_activity_hours'],4)
            self.assertIn('planned:'+B,[d['investigation_id'] for d in rows[P]['coverage_deductions']])

    def test_scoped_masks_preserve_partial_shared_membership(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn,A)
        window(self.conn,B)
        prior=investigation('other-abcdef',['other-abcdef',A],as_of=48*HOUR)
        baseline=self.decide(investigations=[prior])
        actual=self.decide(investigations=[*unrelated_investigations(30),prior])
        self.assertEqual(actual,baseline)
        self.assertEqual(self.states(actual)[P]['state'],'would_file')

    def test_covered_membership_does_not_expand_after_reparenting_or_new_children(self):
        task(self.conn,P,process='planned')
        task(self.conn,A,parent=P)
        task(self.conn,B,parent=P)
        session(self.conn,1,'a',((0,10*HOUR),))
        session(self.conn,2,'b',((0,10*HOUR),))
        window(self.conn,A,'codex:a')
        window(self.conn,B,'codex:b')
        # B was added after this recorded coverage snapshot; only P/A were covered.
        rows=self.states(self.decide(investigations=[investigation(P,[P,A],as_of=48*HOUR)]))
        self.assertEqual(rows[B]['state'],'would_file')
        self.assertEqual(rows[B]['eligible_activity_hours'],10)
        self.conn.execute('UPDATE task_records SET parent=NULL WHERE task_id=?',(A,))
        rows=self.states(self.decide(investigations=[investigation(P,[P,A],as_of=48*HOUR)]))
        self.assertEqual(rows[A]['eligible_activity_hours'],0)

    def test_closed_dropped_and_renamed_investigations_prevent_a_second_source_task(self):
        task(self.conn)
        session(self.conn,spans=((0,20*HOUR),))
        window(self.conn)
        for status in ('done','dropped','todo'):
            row=self.states(self.decide(investigations=[investigation(A,as_of=HOUR,status=status)]))[A]
            self.assertEqual(row['state'],'already_investigated')
            self.assertEqual(row['eligible_activity_hours'],19)
            self.assertEqual(row['existing_investigation_ids'],['demo-abcdef'])

    def test_already_investigated_childs_new_activity_can_push_its_ancestor_over_H(self):
        self.two_children(20,1)
        prior=investigation(A,[A],as_of=10*HOUR)
        rows=self.states(self.decide(investigations=[prior]))
        self.assertEqual(rows[A]['state'],'already_investigated')
        self.assertEqual(rows[P]['state'],'would_file')
        self.assertEqual(rows[P]['eligible_activity_hours'],11)

    def test_bad_or_conflicting_metadata_blocks_only_affected_components(self):
        task(self.conn,A)
        task(self.conn,B)
        session(self.conn,1,'a',((0,10*HOUR),))
        session(self.conn,2,'b',((0,10*HOUR),))
        window(self.conn,A,'codex:a')
        window(self.conn,B,'codex:b')
        for body in ('missing',metadata_block().replace('/1','/2'),metadata_block()+ '\n'+metadata_block()):
            result=self.decide(investigations=[investigation(A,body=body)])
            rows=self.states(result)
            self.assertEqual(rows[A]['state'],'unknown')
            self.assertEqual(rows[B]['state'],'would_file')
            self.assertTrue(result['diagnostics'])
            self.assertFalse(result['complete'])
        rows=self.states(self.decide(investigations=[investigation(),investigation(id='demo-fedcba')]))
        self.assertEqual(rows[A]['state'],'unknown')

    def test_matching_source_is_required_and_inputs_are_not_mutated(self):
        task(self.conn)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn)
        snap,attr=self.evidence()
        inv=[investigation(A,body=metadata_block(B,[B]))]
        before=copy.deepcopy((snap,attr,inv))
        result=eligibility.decide(snap,attr,hours=8,cutoffs={'demo':0},investigations=inv)
        self.assertEqual(self.states(result)[A]['state'],'unknown')
        self.assertEqual((snap,attr,inv),before)

    def test_unknown_interval_coverage_cannot_become_a_zero_below_limit(self):
        task(self.conn)
        session(self.conn,spans=((0,10*HOUR),))
        window(self.conn)
        self.conn.execute('UPDATE files SET indexed_schema=15')
        row=self.states(self.decide())[A]
        self.assertEqual(row['state'],'unknown')
        self.assertIsNone(row['eligible_activity_hours'])

    def test_continuation_only_activity_does_not_qualify(self):
        from support.dashboard_fixtures import add_event
        task(self.conn)
        session(self.conn,spans=((0,20*HOUR),))
        window(self.conn)
        add_event(self.conn,A,1,0,'park','codex:s')
        add_event(self.conn,A,2,20*HOUR,'note')
        row=self.states(self.decide())[A]
        self.assertEqual(row['state'],'below_limit')
        self.assertEqual(row['eligible_activity_hours'],0)
        self.assertEqual(row['continuation_only_hours'],20)

    def test_large_finite_integer_limit_is_valid_and_does_not_cross(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        self.assertEqual(self.states(self.decide(hours=10**400))[A]['state'],'below_limit')

    def test_invalid_hours_are_rejected_without_defaulting(self):
        for hours in (True,False,0,-1,float('nan'),float('inf'),'8'):
            with self.subTest(hours=hours),self.assertRaises(ValueError):
                self.decide(hours=hours)

    def test_delayed_run_counts_and_labels_post_cutoff_catch_up(self):
        task(self.conn)
        session(self.conn,spans=((-20*HOUR,3*HOUR),))
        window(self.conn,start=-20*HOUR)
        self.conn.execute('DELETE FROM index_runs')
        self.conn.execute('INSERT INTO index_runs VALUES (?, ?, 1)',(3*HOUR,3*HOUR+60000))
        row=self.states(self.decide(hours=1))[A]
        self.assertEqual(row['state'],'would_file')
        self.assertEqual(row['eligible_activity_hours'],3)
        self.assertEqual(row['threshold_crossed_ms'],HOUR+1)
        self.assertEqual(row['first_eligible_hour_ms'],2*HOUR)
        self.assertEqual(row['observation_hour_ms'],3*HOUR)
        self.assertTrue(row['catch_up_candidate'])
        self.conn.execute('DELETE FROM index_runs')
        self.conn.execute('INSERT INTO index_runs VALUES (?, ?, 1)',(2*HOUR,2*HOUR+60000))
        row=self.states(self.decide(hours=1))[A]
        self.assertFalse(row['catch_up_candidate'])
        prior=investigation(A,[A],as_of=2*HOUR+60000,hours=1)
        self.assertNotEqual(self.states(self.decide(hours=1,investigations=[prior]))[A]['state'],'would_file')

    def test_simulation_counts_hourly_first_crossing_and_fixed_snapshot_topology(self):
        task(self.conn)
        session(self.conn,spans=((0,4*HOUR),))
        window(self.conn)
        snap,attr=self.evidence()
        result=eligibility.simulate(snap,attr,1,0,4*HOUR)
        self.assertTrue(result['retrospective'])
        self.assertEqual(result['index_run'],snap['index_run'])
        self.assertEqual([(r['task_id'],r['as_of_ms']) for r in result['would_file']],[(A,2*HOUR)])
        self.assertEqual([r['count'] for r in result['volume_series']],[0,0,1,0,0])
        self.assertEqual(result['first_run_volume'],0)

    def test_simulation_starts_without_future_real_coverage_and_marks_left_censoring(self):
        task(self.conn)
        session(self.conn,spans=((0,12*HOUR),))
        window(self.conn)
        snap,attr=self.evidence()
        result=eligibility.simulate(snap,attr,1,10*HOUR,12*HOUR)
        self.assertEqual([(r['task_id'],r['as_of_ms']) for r in result['would_file']],[(A,12*HOUR)])
        self.assertIn(A,result['left_censored_task_ids'])
