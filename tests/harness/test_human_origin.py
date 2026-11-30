"""Human turn attribution follows capability classifications, including split wrappers."""
import copy
import os
from pathlib import Path
import tempfile
import unittest

from obs.decoder import DecoderError
from obs.harness import metadata, index
from harness.test_additional_mapping import event, response

ROOT = Path(__file__).resolve().parents[2]


class HumanOriginTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.env = {'PATH': os.environ['PATH'], 'HOME': home.name}
        self.declaration = metadata.declarations(self.env, ROOT)['agy']

    def mapped(self, origin, *, text='approved', declaration=None, wrappers=True):
        declaration = self.declaration if declaration is None else declaration
        before = event(response=response('before'))
        before['message']['blocks'] = [{'text': 'Please review the plan before execution.'}]
        prompt = event(offset=10)
        prompt['message'].update(text=text, joined_nonempty=bool(text), joined_bytes=len(text))
        prompt['message']['origin']['native_kind'] = origin
        prompt['injections'] = [{'piece': 0, 'native_kind': 'opaque-wrapper', 'source': 'wrapper', 'bytes': 3,
                                'text_parts': None}]
        if not wrappers:
            prompt['injections'] = []
        after = event(response=response('after'), offset=20)
        state = {}; rows = []
        for value in (before, prompt, after):
            rows.extend(index._map(value, state, harness='agy', declaration=declaration))
        rows.extend(index._finish(state))
        return rows, state

    def test_pinned_typed_origin_counts_body_and_review_despite_wrappers(self):
        kinds = self.declaration['origin_kinds']
        typed = next(kind for kind, fact in kinds.items() if fact['class'] == 'user_typed')
        rows, state = self.mapped(typed)
        session = next(iter(state['sessions'].values()))
        self.assertEqual(session['human_turns'], 1)
        self.assertEqual(next(r['prompt_bytes'] for r in rows if r.get('response_id') == 'after' and r['table'] == 'turns'), 8)
        self.assertEqual([r['verdict'] for r in rows if r['table'] == 'review_candidates'], ['accept'])
        self.assertFalse(state.get('nonhuman_user_events'))

    def test_unclassified_origin_has_no_prompt_or_review_credit(self):
        rows, state = self.mapped('synthetic-unclassified')
        session = next(iter(state['sessions'].values()))
        self.assertEqual(session['human_turns'], 0)
        self.assertEqual(next(r['prompt_bytes'] for r in rows if r.get('response_id') == 'after' and r['table'] == 'turns'), 0)
        self.assertEqual([r for r in rows if r['table'] == 'review_candidates'], [])
        self.assertEqual(state['nonhuman_user_events'], {'unclassified': 1})

    def test_declared_injected_origin_is_counted_as_injected(self):
        declaration = copy.deepcopy(self.declaration)
        declaration['origin_kinds']['synthetic-injected'] = {'class': 'injected', 'basis': 'native'}
        _, state = self.mapped('synthetic-injected', declaration=declaration)
        self.assertEqual(state['nonhuman_user_events'], {'injected': 1})
        self.assertEqual(next(iter(state['sessions'].values()))['human_turns'], 0)

    def test_typed_origin_with_empty_body_gets_no_human_credit(self):
        kinds = self.declaration['origin_kinds']
        typed = next(kind for kind, fact in kinds.items() if fact['class'] == 'user_typed')
        rows, state = self.mapped(typed, text='')
        self.assertEqual(next(iter(state['sessions'].values()))['human_turns'], 0)
        self.assertEqual([r for r in rows if r['table'] == 'review_candidates'], [])

    def test_empty_classification_map_does_not_fall_back_to_marker_policy(self):
        declaration = copy.deepcopy(self.declaration)
        declaration['origin_kinds'] = {}
        _, state = self.mapped('unlisted', declaration=declaration, wrappers=False)
        self.assertEqual(next(iter(state['sessions'].values()))['human_turns'], 0)
        self.assertEqual(state['nonhuman_user_events'], {'unclassified': 1})

    def test_absent_classification_map_does_not_accumulate_nonhuman_counts(self):
        declaration = copy.deepcopy(self.declaration)
        declaration['origin_kinds'] = None
        _, state = self.mapped(None, declaration=declaration, wrappers=True)
        self.assertEqual(next(iter(state['sessions'].values()))['human_turns'], 0)
        self.assertNotIn('nonhuman_user_events', state)
