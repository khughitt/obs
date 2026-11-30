"""Declared missing counters stay unmeasured without hiding recorded counters."""
import os
from pathlib import Path
import tempfile
import unittest

from obs.harness import metadata, usage
from support.harness_metadata import DECLARATIONS

ROOT = Path(__file__).resolve().parents[2]


class DeclaredAbsenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.root)}

    def test_declared_absence_names_the_harness_and_its_columns(self):
        absent = usage.absent(DECLARATIONS)
        self.assertEqual({column for harness, column in absent if harness == 'agy'},
                         {'cache_write_tokens', 'thinking_tokens'})
        self.assertFalse({harness for harness, _ in absent} & {'claude-code', 'codex'})

    def test_pinned_presence_distinguishes_absent_from_partial_and_present(self):
        declarations = metadata.declarations(self.env, ROOT)
        counts = {'input:input_tokens': (1, 1), 'input:cache_read_tokens': (1, 1),
                  'input:output_tokens': (1, 1)}
        states = usage.presence('agy', counts, declarations=declarations)
        self.assertEqual(states, {'context_tokens': True, 'cached_tokens': True,
                                  'cache_write_tokens': 'absent', 'uncached_tokens': True,
                                  'output_tokens': True, 'thinking_tokens': 'absent'})
        counts['input:output_tokens'] = (2, 1)
        self.assertIs(usage.presence('agy', counts, declarations=declarations)['output_tokens'], False)

    def test_no_coverage_without_declared_absence_is_an_error(self):
        declarations = metadata.declarations(self.env, ROOT)
        declarations['agy']['absent'].pop('response.usage.thinking')
        with self.assertRaises(ValueError):
            usage.presence('agy', {}, declarations=declarations)
