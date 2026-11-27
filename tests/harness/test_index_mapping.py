"""Consumer policy from decoded facts, pinned to independently exported old rows."""
from support.harness_metadata import DECLARATIONS
import copy
import json
import unittest
from unittest.mock import patch
from obs.decoder import DecoderError
from obs.evidence import coverage
from obs.index import db
from obs.harness.index import IndexAdapter
from support.index_facts import (CORPUS, frames, original_index_rows, original_session_rows, restore,
                                 source, wire_client)


class MappingTests(unittest.TestCase):
    maxDiff = None

    def mapped(self, values, state=None):
        state = {} if state is None else state
        client = wire_client([values])
        adapter = IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code'])
        rows = list(adapter.parse(iter([(0, 'this is deliberately not JSON')]),state))
        return rows,adapter.session_rows(state),state,client

    def equal_case(self,name):
        case=CORPUS['cases'][name]
        control=restore(case['control'])
        if control.get('error_category')=='consumer_policy':
            self.assertEqual(control['outcome'],{'native':'success','consumer':'error'})
            self.assertTrue(control['partial_old_state'])
            self.assertEqual(control['error_site'],'_score_answers')
            client=wire_client([case['full']])
            self.assertTrue(list(client.events(source())))
            state={};rows=[];adapter=IndexAdapter(wire_client([case['full']]),source(), declaration=DECLARATIONS['claude-code'])
            with self.assertRaisesRegex(AttributeError,'items'):
                for row in adapter.parse([],state):rows.append(row)
            self.assertEqual(original_index_rows(rows),control['rows'])
            self.assertEqual(original_session_rows(adapter.session_rows(state)),control['sessions'])
            # The old coverage is partial-use-site evidence; no new checkpoint is accepted.
            self.assertNotIn('decoder',state)
            return
        rows,sessions,state,_=self.mapped(case['full'])
        self.assertEqual(original_index_rows(rows),control['rows'],name)
        self.assertEqual(original_session_rows(sessions),control['sessions'],name)
        self.assertEqual(coverage.rows(state),(control['records'],control['fields']),name)

    def test_null_components_reproduce_old_zero_arithmetic(self):
        self.equal_case('fragments.jsonl')
        values=frames();event=next(x for x in values if x.get('response'))
        event['response']['usage']={k:None for k in event['response']['usage']}
        rows,_,_,_=self.mapped(values)
        turn=next(r for r in rows if r['table']=='turns')
        self.assertEqual([turn[k] for k in ('context_tokens','uncached_tokens','thinking_tokens')],[0,0,0])

    def test_origin_evidence_reproduces_old_human_policy(self):
        for name in CORPUS['cases']:
            if name.startswith('original-'):self.equal_case(name)

    def test_pending_rows_replace_stable_keys(self):
        case=CORPUS['cases']['native-tools.jsonl'];state={}
        for values,control in zip(case['replay'],case['control']['replay'],strict=True):
            rows,sessions,state,_=self.mapped(values,state)
            self.assertEqual(original_index_rows(rows),restore(control['rows']))
            self.assertEqual(original_session_rows(sessions),control['sessions'])
            self.assertEqual(coverage.rows(state),(control['records'],control['fields']))

    def test_questions_review_active_time_and_commands_remain_consumer_rules(self):
        self.equal_case('native-tools.jsonl')
        self.equal_case('ownership.jsonl')

    def test_delayed_idle_notice_updates_the_matching_summary_once(self):
        values = frames()
        sample = next(event for event in values if event.get('response'))
        boundary, summary, notice = [copy.deepcopy(sample) for _ in range(3)]
        for event, offset, (rule, is_summary, trigger, reason) in zip(
            (boundary, summary, notice), (10, 20, 30),
            (('compact_boundary', False, 'auto', None),
             ('compact_summary', True, None, None),
             ('idle_compaction_notice', False, None, 'idle')),
        ):
            event.update(offset=offset, at_ms=sample['at_ms'] + offset, response=None, message=None,
                         calls=[], results=[], injections=[], notifications=[],
                         compaction={'id':'compaction-a', 'summary':is_summary, 'trigger':trigger,
                                     'reason':reason, 'basis':'native', 'rule':rule})
        from obs.harness.index import _map
        state = {}
        for event in (boundary, summary):
            rows = list(_map(event, state, harness='claude-code', declaration=DECLARATIONS['claude-code']))
            session = next(iter(state['sessions'].values()))
            key = '_compact_boundary' if event is boundary else '_pending_compaction'
            with self.subTest(checkpoint=key):
                self.assertEqual(json.loads(json.dumps(session[key])), session[key])
        self.assertEqual([(r['record_offset'], r['class']) for r in rows
                          if r['table'] == 'compaction_events'], [(20, 'unknown')])
        rows = list(_map(notice, json.loads(json.dumps(state)), harness='claude-code',
                         declaration=DECLARATIONS['claude-code']))
        self.assertEqual([(r['record_offset'], r['class']) for r in rows
                          if r['table'] == 'compaction_events'], [(20, 'idle_observed')])
        self.assertEqual(next(iter(state['sessions'].values()))['compactions'], 1)

    def test_gap_proxy_is_only_calibrated_for_claude_summaries(self):
        from obs.harness.index import _map
        events = [event for event in frames() if event.get('response')]
        before, after = copy.deepcopy(events[0]), copy.deepcopy(events[-1])
        after['at_ms'] = before['at_ms'] + 31 * 60 * 1000
        summary = copy.deepcopy(before)
        summary.update(at_ms=before['at_ms'] + 5 * 60 * 1000, offset=99, response=None,
                       message=None, calls=[], results=[], injections=[], notifications=[])
        for rule, expected in (('agy_checkpoint', ['unknown']),
                               ('compact_summary', ['unknown', 'idle_inferred'])):
            with self.subTest(rule=rule):
                summary['compaction'] = {'summary':True, 'basis':'native', 'rule':rule}
                state = {}
                rows = [row for event in (before, summary, after) for row in _map(event, state, harness='claude-code', declaration=DECLARATIONS['claude-code'])]
                self.assertEqual([row['class'] for row in rows if row['table'] == 'compaction_events'],
                                 expected)

    def injection_rows(self, text_parts):
        values = frames('native-tools.jsonl')
        for event in values:
            for piece in event.get('injections') or []:
                piece['text_parts'] = text_parts
        rows, _, _, _ = self.mapped(values)
        injections = [row for row in rows if row['table'] == 'injections']
        self.assertTrue(injections)
        return injections

    def test_injection_rows_keep_text_parts(self):
        parts = [{'sha256': 'a' * 64, 'utf8_bytes': 3}, {'sha256': '0' * 64, 'utf8_bytes': 0}]
        for value, stored in ((parts, '[{"sha256":"' + 'a' * 64 + '","utf8_bytes":3},'
                                      '{"sha256":"' + '0' * 64 + '","utf8_bytes":0}]'),
                              ([], '[]')):
            with self.subTest(stored=stored):
                self.assertEqual({row['text_parts'] for row in self.injection_rows(value)}, {stored})

    def test_null_text_parts_is_null(self):
        self.assertEqual({row['text_parts'] for row in self.injection_rows(None)}, {None})

    def test_mapping_does_not_parse_native_lines(self):
        with patch('json.loads',side_effect=AssertionError('native JSON parsed')):
            rows,_,_,_=self.mapped(frames())
        self.assertTrue(rows)

    def test_raw_write_paths_preserve_file_writes_and_unlocated_relative_outcomes(self):
        self.equal_case('write-paths.jsonl')
        rows,_,_,_=self.mapped(frames('write-paths.jsonl'))
        paths={r['call_id']:r['path'] for r in rows if r['table']=='file_writes'}
        self.assertEqual(paths['0-Write'],'src/a.py')
        self.assertIsNone(paths['absent-Write'])
        self.assertNotIn('read',paths)

    def test_per_record_sizes_duration_origin_and_child_keys(self):
        for name in ('sizes.jsonl','identities.jsonl','fix1-entrypoint-cli-sdk.jsonl',
                     'fix1-entrypoint-sdk-cli.jsonl','fix1-entrypoint-empty-sdk.jsonl',
                     'fix1-entrypoint-sidechain.jsonl','fix1-stop-matching.jsonl','fix1-stop-equality.jsonl'):
            self.equal_case(name)

    def test_all_independent_old_controls(self):
        for name in CORPUS['cases']:
            with self.subTest(name=name):self.equal_case(name)

    def test_restart_drains_request_before_retry_and_next_file(self):
        first=frames();end=first[-2];end['restart']={'reason':'injected-neutral','seed':{'opaque':7}};end['state']=None
        client=wire_client([first,frames(),frames()]);adapter=IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']);state={}
        with self.assertRaises(db.Restart) as got:list(adapter.parse([],state))
        self.assertEqual(client.drained,[1])
        self.assertEqual(got.exception.state,{'decoder':{'opaque':7}})
        state={'restarted':True,**got.exception.state}
        self.assertTrue(list(adapter.parse([],state)))
        self.assertNotIn('restarted',state)
        self.assertEqual(client.requests[-1]['files'][0]['state'],{'opaque':7})
        self.assertTrue(list(IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']).parse([],{})))

    def test_incremental_all_replacement_discards_then_rerequests_without_state(self):
        client=wire_client([frames(),frames()]);adapter=IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code'])
        seen=[]
        with self.assertRaises(db.Restart) as got:
            for row in adapter.parse([],{'decoder':{'old':'opaque'}}):seen.append(row)
        self.assertEqual(seen,[])
        self.assertEqual(client.drained,[1])
        self.assertEqual(got.exception.state,{})
        self.assertTrue(list(adapter.parse([],{'restarted':True})))
        self.assertNotIn('state',client.requests[-1]['files'][0])

    def test_seeded_from_zero_retry_accepts_all_and_next_append_resumes(self):
        case=CORPUS['cases']['fragments.jsonl'];values=copy.deepcopy(case['replay'])
        client=wire_client(values);adapter=IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']);state={'restarted':True,'decoder':{'seed':1}}
        self.assertTrue(list(adapter.parse([],state)))
        self.assertNotIn('restarted',state)
        self.assertTrue(list(adapter.parse([],state)))
        self.assertIsInstance(client.requests[-1]['files'][0]['state'],dict)
        repeated=frames();repeated[-2].update(state=None,restart={'reason':'again','seed':{}})
        client=wire_client([repeated])
        with self.assertRaises(DecoderError):list(IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']).parse([],{'restarted':True,'decoder':{}}))

    def test_every_replay_schedule_keeps_independent_coverage_and_rows(self):
        for name,case in CORPUS['cases'].items():
            if 'replay' not in case:continue
            state={}
            for values,control in zip(case['replay'],case['control']['replay'],strict=True):
                with self.subTest(name=name,through_line=control['through_line']):
                    rows,sessions,state,_=self.mapped(values,state)
                    self.assertEqual(original_index_rows(rows),restore(control['rows']))
                    self.assertEqual(original_session_rows(sessions),control['sessions'])
                    self.assertEqual(coverage.rows(state),(control['records'],control['fields']))

    def test_wire_unavailable_totals_keep_finite_components_and_exact_huge_integer(self):
        self.equal_case('fix2-usage-surviving-finite-overflow.jsonl')
        self.equal_case('fix2-usage-surviving-large-integer.jsonl')
        rows,_,_,_=self.mapped(frames('fix2-usage-surviving-large-integer.jsonl'))
        self.assertEqual(next(r['context_tokens'] for r in rows if r['table']=='turns'),10**400+1)

    def test_relative_write_remains_unlocated_after_result_replacement(self):
        from obs.outcomes import derive
        values=frames('write-paths.jsonl')
        rows,_,_,_=self.mapped(values)
        write=next(r for r in rows if r['table']=='file_writes' and r['call_id']=='0-Write')
        self.assertEqual(derive._placed_writes([{**write,'session':'claude-code:control'}],lambda path: self.fail(path)),
                         [{'session':'claude-code:control','at_ms':write['at_ms'],'checkout':None,'rel':None,'status':'unknown'}])
        # A normalized result closes the exact pending raw write under its existing key.
        event=next(x for x in frames('native-tools.jsonl') if x.get('results'))
        result=copy.deepcopy(event['results'][0]);result['call_id']='0-Write'
        stream=[copy.deepcopy(values[0]),{**copy.deepcopy(event),'key':'E0','line':1,'offset':0,'end':1,'results':[result]},
                copy.deepcopy(values[-3]),copy.deepcopy(values[-2]),copy.deepcopy(values[-1])]
        stream[-2].update(count=2)
        stream[1]['ref']=f"{stream[0]['place']['home']}:{stream[0]['place']['relpath']}#L1"
        _,_,state,_=self.mapped(values)
        # This stream is an append; source bytes/positions are synthetic decoded evidence.
        stream[0]['replaces']={'from_line':1}
        closed,_,_,_=self.mapped(stream,state)
        replaced=next(r for r in closed if r['table']=='file_writes' and r['call_id']=='0-Write')
        self.assertEqual((replaced['path'],replaced['seq'],replaced['status']),('src/a.py',0,'ok'))

    def test_overwritten_output_and_thinking_storage_remain_deferred(self):
        values=frames('fragments.jsonl')
        response=next(x['response'] for x in values if x.get('response'))
        response['usage'].update(output='transient',thinking={'transient':[1]})
        response['usage_present'].update(output=True,thinking=True)
        rows,_,_,_=self.mapped(values)
        turn=next(row for row in rows if row['table']=='turns' and row['response_id']=='r1')
        self.assertEqual((turn['output_tokens'],turn['thinking_tokens']),(2,0))
        # The opaque native value deliberately disagrees with the normalized storage fact.
        self.assertNotEqual(response['native'].get('output_tokens'),'transient')

    def test_surviving_output_and_thinking_scalars_are_storage_values(self):
        values=frames('sizes.jsonl')
        response=next(x['response'] for x in values if x.get('response'))
        response['usage'].update(output='kept verbatim',thinking=2.5)
        response['usage_present'].update(output=True,thinking=True)
        rows,_,_,_=self.mapped(values)
        turn=next(row for row in rows if row['table']=='turns')
        self.assertEqual((turn['output_tokens'],turn['thinking_tokens']),('kept verbatim',2.5))

    def test_storage_presence_preserves_absent_zero_explicit_null_and_falsy_values(self):
        from support.index_facts import storage_case
        controls=CORPUS['cases']['task2-usage-storage.jsonl']['control']
        expected={row['response_id']:row for row in controls['rows'] if row['table']=='turns'}
        for response_id,control in expected.items():
            with self.subTest(response_id=response_id):
                rows,_,_,_=self.mapped(storage_case(response_id))
                turn=next(row for row in rows if row['table']=='turns')
                self.assertEqual(turn,{**control,'seq':1})
                if response_id=='boolean':
                    self.assertIs(turn['output_tokens'],False)
                    self.assertIs(turn['thinking_tokens'],True)
                if response_id=='empty-string':
                    self.assertEqual((turn['output_tokens'],turn['thinking_tokens']),('',''))

    def test_question_null_integer_and_json_values_reach_old_hash_policy(self):
        for label in ('null','integer','boolean','object','list'):
            with self.subTest(label=label):self.equal_case('task2-policy-question-'+label+'.jsonl')

    def test_falsy_pending_and_unused_truthy_answers_reach_old_use_site(self):
        for label in ('pending-empty-list','pending-empty-string','pending-zero','pending-false',
                      'unused-answers-string','unused-answers-integer','unused-answers-list','unused-answers-boolean'):
            with self.subTest(label=label):self.equal_case('task2-policy-'+label+'.jsonl')

    def test_fractional_duration_is_presence_evidence_not_metric_input(self):
        name='task2-policy-duration-fractional.jsonl'
        self.equal_case(name)
        rows,_,_,_=self.mapped(frames(name))
        self.assertEqual(next(r['duration_ms'] for r in rows if r['table']=='tool_calls'),2000)
        result=next(e['results'][0] for e in frames(name) if e.get('results'))
        self.assertEqual(result['native_duration_ms'],1.5)

    def test_truthy_nonmapping_pending_answers_keep_consumer_policy_error(self):
        for label in ('string','integer','list','boolean'):
            with self.subTest(label=label):self.equal_case('task2-policy-pending-truthy-'+label+'.jsonl')


    def test_index_mapper_does_not_expand_provenance(self):
        from obs.decoder import index
        self.assertTrue(callable(getattr(index,'expand_provenance',None)), 'explicit expansion helper missing')
        with patch.object(index,'expand_provenance',side_effect=AssertionError('normal path expanded proofs')):
            client=wire_client([frames()]);values=list(client.events(source()))
            event=next(e for e in values if e['object']=='index_event')
            self.assertLess(len(event['provenance']),len(values[0]['provenance_defaults']))
            self.assertTrue(all('revision' not in proof for proof in event['provenance'].values()))
            rows,_,_,_=self.mapped(frames())
            self.assertTrue(rows)
