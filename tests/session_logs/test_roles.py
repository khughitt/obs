"""Reader policy over normalized evidence, independently pinned by the origin corpus."""
from pathlib import Path
import tempfile
import tomllib
import unittest

from obs.decoder import Client
from obs.session_logs import _roles
from support.session_logs_harness import FIXTURES, OBS

CASES = [case for case in tomllib.loads((FIXTURES / 'CATALOGUE.toml').read_text())['sample']
         if 'expected' in case]


class PublishedRoles(unittest.TestCase):
    def test_policy_reproduces_reader_roles_on_corpus(self):
        with tempfile.TemporaryDirectory() as home, Client({'HOME': home, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
            for case in CASES:
                path = FIXTURES / case['path']
                output = client.request([{'path': str(path), 'size': path.stat().st_size}], roots=[])[0]
                header = output.objects['session']['header']
                line = 1 if case['harness'] == 'claude-code' else 3
                prompts = [r for r in output.objects.values() if r.get('object') == 'record' and r['line'] == line]
                self.assertTrue(prompts, case['path'])
                for record in prompts:
                    expected = case['expected']
                    self.assertEqual(_roles.published(record, header),
                                     (expected['reader_role'], expected['reader_basis']), case['path'])

    def test_conflict_case_publishes_todays_role(self):
        record = {'role': 'unknown', 'rule': 'conflict', 'harness': 'claude-code', 'flags': ['prompt'],
                  'origin': {'native_kind': 'human', 'flags': [],
                             'markers': [{'name': 'system_reminder', 'lead': 'start', 'joined': 'start'}],
                             'unrecognized_tag': {'lead': False, 'joined': False}}}
        self.assertEqual(_roles.published(record, {}), ('human', 'origin'))

    def test_unknown_native_kind_is_passed_through(self):
        self.assertEqual(_roles.published({'role': 'unknown', 'rule': 'kind', 'harness': 'claude-code'}, {}), ('unknown', 'kind'))

    def test_non_prompt_origin_keeps_its_role_when_text_begins_with_interrupt(self):
        record = {'role': 'human', 'rule': 'origin', 'harness': 'claude-code', 'flags': ['queued'],
                  'origin': {'native_kind': 'human', 'flags': [],
                             'markers': [{'name': 'interrupt', 'lead': 'start', 'joined': 'start'}],
                             'unrecognized_tag': {'lead': False, 'joined': False}}}
        self.assertEqual(_roles.published(record, {}), ('human', 'origin'))
