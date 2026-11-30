"""Consumer boundary checks for additional decoded harnesses, without native records."""
import copy
import unittest
from unittest.mock import patch

from obs import decoder
from obs.decoder import index
from support.index_facts import ROOT, frames, source, wire_client


EMPTY_EXECUTION = {'runs': [], 'commands': [], 'call_updates': [], 'writes': [], 'operations': [],
                   'diagnostics': {}}


def decoded_frames():
    values = frames()
    start = values[0]
    start['side_inputs'] = {'summary': 'a' * 64}
    start['path_facts'] = {'basis': 'native', 'rule': 'summary',
                           'ref': start['path_facts']['ref'], 'reason': None}
    for item in values:
        if 'file' in item:
            item['harness'] = 'agy'
        for result in item.get('results', []):
            result['exit_code'] = 3
            result['truncation'] = None
        for call in item.get('calls', []):
            if call['questions']:
                call['questions'][0]['options'] = ['Yes', 'No']
    return values


def client(values):
    result = wire_client([values])
    result.harnesses = ('claude-code', 'agy')
    result.capabilities = {'agy': {'side_inputs': {'summary': {}},
                                  'index': {'features': {'question_option_labels': False}}}}
    return result


class ConsumerWireTests(unittest.TestCase):
    def test_accepts_decoded_side_input_facts_and_unknown_truncation(self):
        rows = list(client(decoded_frames()).events(source()))
        self.assertEqual(rows[0]['side_inputs'], {'summary': 'a' * 64})
        self.assertEqual(next(r for r in rows if r.get('results'))['results'][0]['exit_code'], 3)

    def test_accepts_preview_and_opaque_question_options(self):
        values = decoded_frames()
        result = next(r for r in values if r.get('results'))['results'][0]
        result['truncation'] = {'kind': 'tool_preview', 'original_tokens': None, 'original_bytes': None}
        call = next(r for r in values if r.get('calls'))['calls'][0]
        call['questions'] = [{'question': 'Pick', 'options': ['Yes', 'No']}]
        self.assertTrue(list(client(values).events(source())))

    def test_labelled_question_capability_requires_label_objects(self):
        values = frames()
        call = next(r for r in values if r.get('calls'))['calls'][0]
        call['questions'] = [{'question': 'Pick', 'options': [{'description': 'no label'}, {'label': 'Yes'}]}]
        self.assertTrue(list(client(values).events(source())))
        for bad in (['Yes'], [{'label': None}], [{'label': 1}]):
            values = frames()
            call = next(r for r in values if r.get('calls'))['calls'][0]
            call['questions'] = [{'question': 'Pick', 'options': bad}]
            with self.subTest(bad=bad), self.assertRaises(decoder.DecoderError):
                list(client(values).events(source()))

    def test_path_facts_refuses_malformed_normalized_proof(self):
        for field, bad in (('basis', 'guess'), ('rule', 1), ('ref', None), ('reason', 1)):
            values = decoded_frames()
            values[0]['path_facts'][field] = bad
            with self.subTest(field=field), self.assertRaises(decoder.DecoderError):
                list(client(values).events(source()))

    def test_refuses_undeclared_or_malformed_side_inputs(self):
        for inputs in ({'other': 'a' * 64}, {'summary': 'bad'}, {'summary': True}, []):
            values = decoded_frames()
            values[0]['side_inputs'] = inputs
            with self.subTest(inputs=inputs), self.assertRaises(decoder.DecoderError):
                list(client(values).events(source()))

    def test_refuses_missing_or_noninteger_exit_status(self):
        for exit_code in ('3', True, 'missing'):
            values = decoded_frames()
            result = next(r for r in values if r.get('results'))['results'][0]
            if exit_code == 'missing':
                del result['exit_code']
            else:
                result['exit_code'] = exit_code
            with self.subTest(exit_code=exit_code), self.assertRaises(decoder.DecoderError):
                list(client(values).events(source()))

    def test_refuses_missing_or_malformed_failure_facts(self):
        for field, bad in (('empty', 'x'), ('diagnostic', 1), ('harness_text', 'x')):
            for value in (bad, 'missing'):
                values = decoded_frames()
                result = next(r for r in values if r.get('results'))['results'][0]
                if value == 'missing':
                    del result[field]
                else:
                    result[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(decoder.DecoderError):
                    list(client(values).events(source()))

    def test_refuses_malformed_command_and_update_failure_facts(self):
        command = {'session_id': 's', 'command_id': 'c', 'call_id': None, 'start_ms': 1, 'end_ms': 2,
                   'timing': 'exact', 'exit_code': 0, 'source': 'item', 'attribution': 'none',
                   'operation_seq': 0, 'command': 'ls', 'empty': False, 'diagnostic': None}
        update = {'session_id': 's', 'call_id': 'c', 'error': True, 'interrupted': False,
                  'duration_ms': None, 'diagnostic': 'boom'}
        index._execution({**EMPTY_EXECUTION, 'commands': [command], 'call_updates': [update]})
        for group, fact, changes in (
                ('commands', command, {'operation_seq': -1}), ('commands', command, {'operation_seq': True}),
                ('commands', command, {'command': 1}), ('commands', command, {'empty': 'x'}),
                ('commands', command, {'diagnostic': 1}), ('call_updates', update, {'diagnostic': 1})):
            with self.subTest(changes=changes), self.assertRaises(decoder.DecoderError):
                index._execution({**EMPTY_EXECUTION, group: [{**fact, **changes}]})
        for group, fact, field in (('commands', command, 'command'), ('commands', command, 'operation_seq'),
                                   ('call_updates', update, 'diagnostic')):
            with self.subTest(missing=field), self.assertRaises(decoder.DecoderError):
                index._execution({**EMPTY_EXECUTION, group: [{k: v for k, v in fact.items() if k != field}]})

    def test_refuses_harness_outside_callers_set(self):
        value = client(decoded_frames())
        value.harnesses = ('claude-code',)
        with self.assertRaises(decoder.DecoderError):
            list(value.events(source()))

    def test_refuses_mismatched_expected_harness_at_file_start(self):
        for kwargs, extra in (({'harness': 'claude-code'}, {}), ({}, {'harness': 'claude-code'})):
            value = client(decoded_frames())
            with self.subTest(kwargs=kwargs, extra=extra), self.assertRaises(decoder.DecoderError):
                list(value.events({**source(), **extra}, **kwargs))
        value = client(decoded_frames())
        self.assertTrue(list(value.events({**source(), 'harness': 'agy'}, harness='agy')))
        self.assertNotIn('harness', value.requests[-1]['files'][0])

    def test_claude_path_facts_remain_exact(self):
        values = frames()
        del values[0]['path_facts']['resume_group']
        with self.assertRaises(decoder.DecoderError):
            list(client(values).events(source()))

    def test_discovery_validates_copy_and_callers_harnesses(self):
        row = {'object': 'file', 'harness': 'agy', 'filename_lookup': None,
               'path_facts': {'basis': 'native', 'rule': 'summary', 'ref': 'home:file'},
               'side_inputs': {'agy_conversation_summaries': 'a' * 64},
               'copy': {'label': 'truncated_mirror', 'basis': 'convention', 'full': None}}
        terminal = {'object': 'discover_end', 'roots': 0, 'files': 1}
        def listing(item):
            return patch.object(decoder, '_once', return_value=[item, terminal])
        with listing(row):
            self.assertEqual(len(decoder.discover({}, ROOT, harnesses=('agy',))), 1)
        for change in ({'copy': {'label': 1}},
                       {'side_inputs': {'agy_conversation_summaries': 'bad'}},
                       {'side_inputs': {'summary': 'a' * 64}},
                       {'harness': 'codex'}):
            with self.subTest(change=change), listing({**row, **change}):
                with self.assertRaises(decoder.DecoderError):
                    decoder.discover({}, ROOT, harnesses=('agy',))

    def test_side_input_header_proof_must_name_its_own_file(self):
        fields = {'session': 'S', 'cwd': '/workspace', 'start_ms': None,
                  'parent': None, 'subagent': False}
        proof = {'native_paths': ['opaque'], 'basis': 'native', 'rule': 'summary',
                 'revision': 'a' * 40, 'ref': 'home:brain/S/source', 'reason': None}
        row = {'schema': 'harness-evidence/1', 'decoder': {'revision': 'a' * 40},
               'request': 1, 'object': 'header', 'file': 0,
               'path': '/home/brain/S/source', 'harness': 'agy', 'harness_version': None,
               'status': 'ok', 'error': None, 'header': fields,
               'provenance': {name: dict(proof) for name, value in fields.items() if value is not None}}
        terminal = {'schema': 'harness-evidence/1', 'decoder': row['decoder'],
                    'request': 1, 'object': 'request_end', 'files': 1}
        roots = [{'harness': 'agy', 'home': 'home', 'path': '/home/brain'}]
        sources = [{'path': row['path'], 'size': 100}]
        with patch.object(decoder, '_once', return_value=[row, terminal]):
            self.assertEqual(decoder.header({}, '.', sources, roots=roots, harnesses=('agy',))[0]['header'], fields)
        for field, value in (('ref', 'other:file'), ('revision', 'b' * 40), ('basis', 'guess'), ('native_paths', 'bad')):
            changed = copy.deepcopy(row)
            changed['provenance']['cwd'][field] = value
            with self.subTest(field=field), patch.object(decoder, '_once', return_value=[changed, terminal]):
                with self.assertRaises(decoder.DecoderError):
                    decoder.header({}, '.', sources, roots=roots, harnesses=('agy',))

    def test_header_refuses_out_of_set_and_mismatched_harness(self):
        fields = {'session': 'S', 'cwd': None, 'start_ms': None, 'parent': None, 'subagent': False}
        proof = {'native_paths': ['opaque'], 'basis': 'native', 'rule': 'summary',
                 'revision': 'a' * 40, 'ref': 'home:brain/S/source', 'reason': None}
        row = {'schema': 'harness-evidence/1', 'decoder': {'revision': 'a' * 40},
               'request': 1, 'object': 'header', 'file': 0,
               'path': '/home/brain/S/source', 'harness': 'agy', 'harness_version': None,
               'status': 'ok', 'error': None, 'header': fields,
               'provenance': {name: dict(proof) for name, value in fields.items() if value is not None}}
        terminal = {'schema': 'harness-evidence/1', 'decoder': row['decoder'],
                    'request': 1, 'object': 'request_end', 'files': 1}
        roots = [{'harness': 'agy', 'home': 'home', 'path': '/home/brain'}]
        sources = [{'path': row['path'], 'size': 100}]
        with patch.object(decoder, '_once', return_value=[row, terminal]), self.assertRaises(decoder.DecoderError):
            decoder.header({}, '.', sources, roots=roots, harnesses=('claude-code',))
        with patch.object(decoder, '_once', return_value=[row, terminal]), self.assertRaises(decoder.DecoderError):
            decoder.header({}, '.', [{'path': row['path'], 'size': 100, 'harness': 'claude-code'}],
                           roots=roots, harnesses=('claude-code', 'agy'))
        wrong_roots = [{'harness': 'claude-code', 'home': 'home', 'path': '/home/brain'}]
        with patch.object(decoder, '_once', return_value=[row, terminal]), self.assertRaises(decoder.DecoderError):
            decoder.header({}, '.', sources, roots=wrong_roots, harnesses=('claude-code', 'agy'))
        captured = {}
        def fake_once(env, checkout, args, *, request=None):
            captured['request'] = request
            return [row, terminal]
        with patch.object(decoder, '_once', side_effect=fake_once):
            decoder.header({}, '.', [{'path': row['path'], 'size': 100, 'harness': 'agy'}],
                           roots=roots, harnesses=('claude-code', 'agy'))
        self.assertNotIn('harness', captured['request']['files'][0])


class OriginDeclarationTests(unittest.TestCase):
    def test_accepts_optional_and_explicit_classifications(self):
        from obs.decoder.index import origin_kinds
        self.assertIsNone(origin_kinds(None))
        self.assertEqual(origin_kinds({}), {})
        value = {'typed': {'class': 'user_typed', 'basis': 'native'},
                 'system': {'class': 'injected', 'basis': 'convention'}}
        self.assertEqual(origin_kinds(value), value)

    def test_rejects_malformed_classification_instead_of_guessing(self):
        from obs.decoder.index import origin_kinds
        for value in ([], 'typed', {1: {'class': 'user_typed', 'basis': 'native'}},
                      {'typed': None}, {'typed': {'class': 'human', 'basis': 'native'}},
                      {'typed': {'class': 'user_typed', 'basis': 'unknown'}},
                      {'typed': {'class': 'user_typed'}},
                      {'typed': {'class': 'user_typed', 'basis': 'native', 'extra': True}}):
            with self.subTest(value=value), self.assertRaises(decoder.DecoderError):
                origin_kinds(value)


DELIVERY_CASE = 'fix1-attachment-ignored-message.jsonl'


def delivery_frames(**facts):
    values = frames(DELIVERY_CASE)
    piece = next(item for item in values if item.get('injections'))['injections'][0]
    piece.update({'record': 'a1', 'event': 'SessionStart', 'segments': None, 'segment_reason': None, **facts})
    return values


def segment(part, role, size):
    return {'part': part, 'role': role, 'utf8_bytes': size, 'sha256': 'b' * 64}


class DeliveryFactTests(unittest.TestCase):
    """Decoder 27's delivery/1 facts are optional as a set: absent on older pins, whole when present."""

    def events(self, values):
        return [piece for row in wire_client([values]).events(source()) for piece in row.get('injections', [])]

    def test_accepts_absent_and_complete_delivery_facts(self):
        self.assertNotIn('record', self.events(frames(DELIVERY_CASE))[0])
        piece, = self.events(delivery_frames())
        self.assertEqual((piece['record'], piece['event']), ('a1', 'SessionStart'))

    def test_accepts_segments_covering_each_part(self):
        values = delivery_frames(segments=[segment(0, 'wrapper', 1), segment(0, 'user_instructions', 1)])
        piece = next(item for item in values if item.get('injections'))['injections'][0]
        piece['text_parts'] = [{'sha256': 'a' * 64, 'utf8_bytes': 2}]
        self.assertEqual(self.events(values)[0]['segments'][1]['role'], 'user_instructions')

    def test_refuses_partial_or_malformed_delivery_facts(self):
        bad_values = []
        values = delivery_frames()
        del next(item for item in values if item.get('injections'))['injections'][0]['event']
        bad_values.append(values)
        bad_values.append(delivery_frames(record=1))
        bad_values.append(delivery_frames(segment_reason='guess'))
        bad_values.append(delivery_frames(segments=[segment(0, 'lore', 2)]))
        bad_values.append(delivery_frames(segments=[], segment_reason='no_separator'))
        mismatched = delivery_frames(segments=[segment(0, 'wrapper', 5)])
        next(item for item in mismatched if item.get('injections'))['injections'][0]['text_parts'] = [
            {'sha256': 'a' * 64, 'utf8_bytes': 2}]
        bad_values.append(mismatched)
        for number, values in enumerate(bad_values):
            with self.subTest(number=number), self.assertRaises(decoder.DecoderError):
                self.events(values)
