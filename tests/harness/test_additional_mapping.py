"""Measurement rules on normalized additional-harness facts, independent of native stores."""
import copy
import unittest

from obs.decoder import DecoderError
from obs.harness import index
from support.harness_metadata import DECLARATIONS
from support.index_facts import frames, source, wire_client


def event(*, response=None, calls=(), results=(), role=False, compaction=None, offset=0):
    value = copy.deepcopy(next(r for r in frames() if r.get('object') == 'index_event'))
    value.update(response=response, calls=list(calls), results=list(results), compaction=compaction,
                 notifications=[], injections=[], interruption=None, fork_boundary=None,
                 turn_end=None, flush_response=True, at_ms=1000+offset, offset=offset)
    value['identity'].update(subagent=role, entrypoint=None, parent=None)
    value['message'] = {'channel': 'assistant' if response else 'user', 'text': '',
                        'assistant_output_bytes': 0, 'blocks': [], 'joined_bytes': 0,
                        'joined_nonempty': False, 'origin': {'native_kind': None, 'markers': [],
                        'flags': [], 'unrecognized_tag': {'lead': False, 'joined': False}}}
    return value


def response(name):
    value = copy.deepcopy(next(r['response'] for r in frames() if r.get('response')))
    value['id'] = name
    return value


def call(kind, **changes):
    value = copy.deepcopy(next(r['calls'][0] for r in frames() if r.get('calls')))
    value.update(id='call', kind=kind, native_name='opaque', command=None, prompt=None,
                 skill=None, background=False, questions=[], paths=[], paths_complete=False,
                 raw_path=None)
    value.update(changes)
    return value


def result(**changes):
    value = copy.deepcopy(next(r['results'][0] for r in frames() if r.get('results')))
    value.update(call_id='call', error=False, exit_code=0, interrupted=False, truncation=None,
                 background_id=None, agent=None, child_session=None)
    value.update(changes)
    return value


class AdditionalMappingTests(unittest.TestCase):
    def mapped(self, *events, declaration=None):
        declaration = DECLARATIONS['agy'] if declaration is None else declaration
        state = {}; rows = []
        for value in events:
            rows.extend(index._map(value, state, harness='agy', declaration=declaration))
        rows.extend(index._finish(state))
        adapter = index.IndexAdapter(None, None, declaration=declaration)
        adapter.harness = 'agy'
        return rows, adapter.session_rows({'consumer': state}), state

    def test_agy_files_record_their_usage_source_like_claude_files(self):
        # Only Codex publishes its own usage source; every other decoded file is recorded.
        from support.index_facts import source, wire_client
        values = frames()
        for value in values:
            if 'file' in value:
                value['harness'] = 'agy'
        client = wire_client([values])
        client.harnesses = ('claude-code', 'agy')
        state = {}
        list(index.IndexAdapter(client, source(), declaration=DECLARATIONS['agy']).parse([], state))
        self.assertEqual(state['usage_source'], 'record')

    def test_checkpoint_keeps_usage_without_assistant_count_and_marks_next_turn(self):
        checkpoint = event(response=response('checkpoint'), offset=0,
                           compaction={'summary': True, 'basis': 'native', 'rule': 'agy_checkpoint'})
        checkpoint['message'] = None
        rows, sessions, _ = self.mapped(checkpoint, event(response=response('after'), offset=1))
        turns = [r for r in rows if r['table'] == 'turns']
        self.assertEqual([r['response_id'] for r in turns], ['checkpoint', 'after'])
        self.assertEqual([r['after_compaction'] for r in turns], [False, True])
        self.assertEqual((sessions[0]['compactions'], sessions[0]['assistant_msgs']), (1, 1))
        # No idle or pressure proxy is calibrated for a checkpoint.
        self.assertEqual([(r['record_offset'], r['class']) for r in rows if r['table'] == 'compaction_events'],
                         [(0, 'unknown')])

    def test_checkpoint_turn_leaves_pending_prompt_bytes_for_answering_turn(self):
        declaration = copy.deepcopy(DECLARATIONS['agy'])
        declaration['origin_kinds'] = {'typed': {'class': 'user_typed', 'basis': 'native'}}
        prompt = event(offset=0)
        prompt['message'].update(text='hello', joined_bytes=5, joined_nonempty=True)
        prompt['message']['origin']['native_kind'] = 'typed'
        checkpoint = event(response=response('checkpoint'), offset=1,
                           compaction={'summary': True, 'basis': 'native', 'rule': 'checkpoint'})
        checkpoint['message'] = None
        rows, _, _ = self.mapped(prompt, checkpoint, event(response=response('after'), offset=2),
                                 declaration=declaration)
        turns = {r['response_id']: r for r in rows if r['table'] == 'turns'}
        self.assertEqual(turns['checkpoint']['prompt_bytes'], 0)
        self.assertEqual(turns['after']['prompt_bytes'], 5)
        self.assertTrue(turns['after']['after_compaction'])

    def test_index_adapter_refuses_file_start_harness_mismatch(self):
        values = frames()
        values[0]['harness'] = 'agy'
        values[0]['side_inputs'] = {'summary': 'a' * 64}
        values[0]['path_facts'] = {'basis': 'native', 'rule': 'summary',
                                   'ref': values[0]['path_facts']['ref'], 'reason': None}
        client = wire_client([values])
        client.harnesses = ('claude-code', 'agy')
        client.capabilities = {'agy': {'side_inputs': {'summary': {}},
                                       'index': {'features': {'question_option_labels': False}}}}
        adapter = index.IndexAdapter(client, source(), declaration=DECLARATIONS['claude-code'],
                                     harness='claude-code')
        with self.assertRaises(DecoderError):
            list(adapter.parse([], {}))

    def test_nonzero_exit_is_failed_call_run_and_unknown_lifecycle(self):
        shell = call('shell', command='tasks done demo-000001')
        rows, _, _ = self.mapped(event(response=response('r'), calls=[shell]),
                                 event(results=[result(exit_code=7)], offset=1))
        tool = next(r for r in rows if r['table'] == 'tool_calls')
        run = next(r for r in rows if r['table'] == 'tool_runs')
        lifecycle = next(r for r in rows if r['table'] == 'task_commands')
        self.assertEqual((tool['is_error'], run['status'], run['exit_code'], lifecycle['status']),
                         (True, 'failed', 7, 'unknown'))

    def test_null_and_preview_truncation_stay_distinct(self):
        for cut, kind in ((None, None), ({'kind': 'tool_preview', 'original_tokens': None, 'original_bytes': None}, 'tool_preview')):
            rows, _, _ = self.mapped(event(response=response('r'), calls=[call('other')]),
                                     event(results=[result(truncation=cut)], offset=1))
            tool = next(r for r in rows if r['table'] == 'tool_calls')
            self.assertEqual((tool['truncation'], tool['original_tokens'], tool['original_bytes']), (kind, None, None))

    def test_question_options_are_opaque_when_recommendation_feature_is_off(self):
        question = call('question', questions=[{'question': 'Choose', 'options': ['Yes', 'No']}])
        rows, sessions, _ = self.mapped(event(response=response('r'), calls=[question]),
                                         event(results=[result(answers={'A1': 'Yes'})], offset=1))
        self.assertEqual((sessions[0]['questions'], sessions[0]['questions_with_rec'],
                          sessions[0]['rec_accepted'], sessions[0]['rec_free_text']), (1, 0, 0, 0))

    def test_nonresponse_skill_is_inferred_and_not_a_tool_call(self):
        rows, sessions, state = self.mapped(event(calls=[call('skill', skill='tasks')]))
        skills = [r for r in rows if r['table'] == 'skill_calls']
        self.assertEqual([(r['skill'], r['kind'], r['response_id']) for r in skills], [('tasks', 'inferred', None)])
        self.assertEqual([r for r in rows if r['table'] == 'tool_calls'], [])
        self.assertEqual(sessions[0]['tool_calls'], 0)
        self.assertFalse(state.get('pending_tools'))

    def test_nonresponse_unexpected_call_is_a_protocol_error(self):
        with self.assertRaises(DecoderError):
            self.mapped(event(calls=[call('shell', command='pwd')]))

    def test_unknown_role_stays_null_then_resolves_to_first_known_role(self):
        _, unknown, _ = self.mapped(event(role=None))
        self.assertEqual((unknown[0]['subagent'], unknown[0]['interactive']), (None, None))
        for role in (False, True):
            _, known, _ = self.mapped(event(role=None), event(role=role, offset=1))
            self.assertEqual((known[0]['subagent'], known[0]['interactive']), (role, not role))
        with self.assertRaises(DecoderError):
            self.mapped(event(role=False), event(role=True, offset=1))

    def test_nonzero_exit_drives_call_run_and_lifecycle_failure(self):
        for error, code, failed in ((False, 3, True), (True, 0, True), (False, 0, False), (False, None, False)):
            with self.subTest(error=error, code=code):
                rows, _, _ = self.mapped(
                    event(response=response('r'), calls=[call('shell', command='tasks done demo-000001')]),
                    event(results=[result(error=error, exit_code=code)], offset=10))
                tool = next(r for r in rows if r['table'] == 'tool_calls')
                run = next(r for r in rows if r['table'] == 'tool_runs')
                life = next(r for r in rows if r['table'] == 'task_commands')
                self.assertEqual(tool['is_error'], failed)
                self.assertIsNone(tool['truncation'])
                self.assertEqual((run['status'], run['exit_code']), ('failed' if failed else 'completed', code))
                self.assertEqual(life['status'], 'unknown' if failed else 'ok')

    def test_tool_preview_keeps_nullable_original_sizes(self):
        preview = {'kind': 'tool_preview', 'original_tokens': None, 'original_bytes': None}
        rows, _, _ = self.mapped(event(response=response('r'), calls=[call('shell', command='pwd')]),
                                  event(results=[result(truncation=preview)], offset=10))
        tool = next(r for r in rows if r['table'] == 'tool_calls')
        self.assertEqual((tool['truncation'], tool['original_tokens'], tool['original_bytes']),
                         ('tool_preview', None, None))

    def test_nonresponse_skill_kind_follows_native_feature(self):
        declaration = copy.deepcopy(DECLARATIONS['agy'])
        declaration['features']['native_skill_events'] = True
        rows, _, _ = self.mapped(event(calls=[call('skill', skill='tasks')]), declaration=declaration)
        self.assertEqual(next(r['kind'] for r in rows if r['table'] == 'skill_calls'), 'native')

    def test_disagreeing_known_roles_are_rejected(self):
        with self.assertRaises(DecoderError):
            self.mapped(event(role=False), event(role=True, offset=10))
