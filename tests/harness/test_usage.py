"""Presence eligibility distinguishes measured zero from missing usage inputs."""
import copy
import unittest
from support.harness_metadata import DECLARATIONS
from obs.harness import usage

class Presence(unittest.TestCase):
    def test_complete_applications_can_exceed_unique_response_rows(self):
        # Fixture has three applications for two stored response identities.
        counts = {f'input:{name}':(3,3) for name in
                  ('input_tokens','cache_creation_input_tokens','cache_read_input_tokens','output_tokens')}
        result = usage.presence('claude-code', counts, declarations=DECLARATIONS)
        self.assertTrue(result['context_tokens'])
        self.assertTrue(result['output_tokens'])
        self.assertIsNone(result['thinking_tokens'])

    def test_partial_addend_invalidates_only_dependent_metrics(self):
        counts = {'input:input_tokens':(3,3),'input:cache_creation_input_tokens':(3,2),
                  'input:cache_read_input_tokens':(3,3),'input:output_tokens':(3,3)}
        result = usage.presence('claude-code', counts, declarations=DECLARATIONS)
        self.assertFalse(result['context_tokens'])
        self.assertFalse(result['uncached_tokens'])
        self.assertTrue(result['cached_tokens'])
        self.assertTrue(result['output_tokens'])

    def test_missing_input_and_no_population_are_unknown(self):
        result = usage.presence('codex', {'input:input_tokens':(0,0)}, declarations=DECLARATIONS)
        self.assertIsNone(result['context_tokens'])
        self.assertIsNone(result['cache_write_tokens'])

    def test_present_codex_cache_write_is_eligible_even_when_values_are_zero(self):
        result = usage.presence('codex', {'input:cache_write_input_tokens':(2,2),
                                        'input:input_tokens':(2,2)}, declarations=DECLARATIONS)
        self.assertTrue(result['cache_write_tokens'])
        self.assertTrue(result['context_tokens'])
        self.assertIsNone(result['uncached_tokens'])

    def test_unknown_harness_fails_explicitly(self):
        with self.assertRaises(ValueError):
            usage.presence('unimplemented', {}, declarations=DECLARATIONS)

    def test_claude_dependencies_follow_declared_provenance(self):
        data = copy.deepcopy(DECLARATIONS)
        data['claude-code']['fields']['response.usage.output']['coverage_keys'] = ['applied:usage/input:replacement']
        self.assertTrue(usage.presence('claude-code', {'input:replacement': (1, 1)}, declarations=data)['output_tokens'])

    def test_codex_dependencies_follow_declared_provenance(self):
        data = copy.deepcopy(DECLARATIONS)
        data['codex']['fields']['response.usage.output'] = {'coverage_keys':['applied:usage/input:replacement']}
        self.assertTrue(usage.presence('codex', {'input:replacement':(1,1)},declarations=data)['output_tokens'])
