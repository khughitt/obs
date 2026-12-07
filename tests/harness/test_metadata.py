"""Pinned declarations expose native facts without an OBS metric catalogue."""

import copy
import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from obs import decoder
from obs.harness import metadata
from support.hq_homes import hq_path
from support.harness_metadata import DECLARATIONS
from support.dashboard_fixtures import NOW, TZ, empty_resolve, open_fixture
from obs.dashboard import snapshot
from obs.views import apply


class Declarations(unittest.TestCase):
    def test_checked_pin_matches_normalized_fixture(self):
        with tempfile.TemporaryDirectory() as home:
            env = {'PATH': os.environ['PATH'], 'HOME': home,
                   'XDG_CONFIG_HOME': str(Path(home) / 'config'),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            found = metadata.declarations(env, Path(__file__).resolve().parents[2])
        self.assertEqual(json.loads(json.dumps(found)), DECLARATIONS)

    def test_missing_and_malformed_features_fail_visibly(self):
        claude = DECLARATIONS['claude-code']
        view = {'harnesses': {name: {'fields': entry['fields'], 'index': entry}
                              for name, entry in {**DECLARATIONS, 'claude-code': claude}.items() if name != 'codex'}}
        for value in (None, 'unknown'):
            data = copy.deepcopy(view)
            if value is None:
                del data['harnesses']['claude-code']['index']['features']['native_skill_events']
            else:
                data['harnesses']['claude-code']['index']['features']['native_skill_events'] = value
            with patch.object(decoder, 'capabilities', return_value=data):
                with self.assertRaises((KeyError, ValueError)):
                    metadata.declarations({}, Path('.'))

    def test_skill_basis_follows_each_snapshot_declaration(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / 'state'
            conn = open_fixture(state)
            try:
                env = {'HOME': home, 'XDG_CONFIG_HOME': str(Path(home) / 'config')}
                def build(data):
                    return snapshot.snapshot(conn, state, NOW, 30, TZ, env, 'fixture',
                        run_names=empty_resolve, declarations=data)['sections']['skills']['evidence']
                baseline = {'claude-code': 'observed', 'codex': 'inferred', 'agy': 'inferred', 'pi': 'inferred'}
                self.assertEqual(build(DECLARATIONS), baseline)
                changed = copy.deepcopy(DECLARATIONS)
                changed['claude-code']['features']['native_skill_events'] = False
                self.assertEqual(build(changed), {**baseline, 'claude-code': 'inferred'})
                self.assertEqual(build(DECLARATIONS), baseline)
            finally:
                conn.close()

    def test_malformed_prompt_provenance_fails_through_loader_and_consumer(self):
        with tempfile.TemporaryDirectory() as home:
            conn = open_fixture(Path(home) / 'state')
            try:
                apply.apply_views(conn)
                for value in (None, False, {}, 'native.path', {'path': 'native.path'}, [None], [False], [1]):
                    with self.subTest(provenance=value):
                        claude = copy.deepcopy(DECLARATIONS['claude-code'])
                        claude['fields']['calls[].prompt']['provenance'] = value
                        view = {'harnesses': {name: {'fields': entry['fields'], 'index': entry}
                              for name, entry in {**DECLARATIONS, 'claude-code': claude}.items() if name != 'codex'}}
                        with patch.object(decoder, 'capabilities', return_value=view):
                            with self.assertRaisesRegex(ValueError, r'calls\[\]\.prompt.*provenance'):
                                checked = metadata.declarations({}, Path('.'))
                                with apply.frozen_turn_owners(conn, declarations=checked):
                                    conn.execute("SELECT obs_dispatch_prompts('claude-code')").fetchone()
            finally:
                conn.close()

    def test_missing_or_malformed_prompt_field_is_a_declaration_error(self):
        for field in (None, False, [], 'native.path', {}, {'coverage_keys': []}):
            with self.subTest(field=field):
                claude = copy.deepcopy(DECLARATIONS['claude-code'])
                if field is None:
                    del claude['fields']['calls[].prompt']
                else:
                    claude['fields']['calls[].prompt'] = field
                view = {'harnesses': {name: {'fields': entry['fields'], 'index': entry}
                              for name, entry in {**DECLARATIONS, 'claude-code': claude}.items() if name != 'codex'}}
                with patch.object(decoder, 'capabilities', return_value=view):
                    with self.assertRaisesRegex(ValueError, r'calls\[\]\.prompt'):
                        metadata.declarations({}, Path('.'))

    def test_explicit_empty_prompt_provenance_remains_unavailable(self):
        claude = copy.deepcopy(DECLARATIONS['claude-code'])
        claude['fields']['calls[].prompt']['provenance'] = []
        view = {'harnesses': {name: {'fields': entry['fields'], 'index': entry}
                              for name, entry in {**DECLARATIONS, 'claude-code': claude}.items()}}
        with patch.object(decoder, 'capabilities', return_value=view):
            checked = metadata.declarations({}, Path('.'))
        with tempfile.TemporaryDirectory() as home:
            conn = open_fixture(Path(home) / 'state')
            try:
                apply.apply_views(conn)
                with apply.frozen_turn_owners(conn, declarations=checked):
                    self.assertEqual(conn.execute("SELECT obs_dispatch_prompts('claude-code'), obs_dispatch_prompts('codex')").fetchone(), (0, 0))
            finally:
                conn.close()

    def test_direct_consumer_rejects_malformed_prompt_provenance(self):
        changed = copy.deepcopy(DECLARATIONS)
        changed['codex']['fields']['calls[].prompt']['provenance'] = None
        with tempfile.TemporaryDirectory() as home:
            conn = open_fixture(Path(home) / 'state')
            try:
                apply.apply_views(conn)
                with self.assertRaisesRegex(ValueError, r'calls\[\]\.prompt.*provenance'):
                    apply.freeze_turn_owners(conn, declarations=changed)
            finally:
                conn.close()

    def test_every_decoded_harness_declaration_comes_from_pin(self):
        with tempfile.TemporaryDirectory() as home:
            env = {'PATH':os.environ['PATH'], 'HOME':home, 'XDG_CONFIG_HOME':home+'/config',
                   'GIT_CONFIG_GLOBAL':'/dev/null', 'GIT_CONFIG_NOSYSTEM':'1'}
            checkout = Path(__file__).resolve().parents[2]
            view = decoder.capabilities(env, checkout)['harnesses']
            declarations = metadata.declarations(env, checkout)
        self.assertEqual(set(declarations), {'claude-code','codex','agy','pi'})
        for harness in ('claude-code','codex','agy'):
            self.assertEqual(declarations[harness]['fields'], view[harness]['fields'])
            for key in ('watched','applied','tool_kinds','features'):
                self.assertEqual(declarations[harness][key], view[harness]['index'][key])
        self.assertEqual(declarations['codex']['execution_origin_tools'],
                         view['codex']['index']['execution_origin_tools'])
        self.assertTrue(declarations['codex']['fields']['calls[].prompt']['provenance'])
        # Prompt evidence feeds candidates; OBS still measures dispatch rows only for Claude.
        self.assertEqual(metadata.dispatch_availability(declarations),
                         {'claude-code':True,'codex':False,'agy':True,'pi':False})
        with tempfile.TemporaryDirectory() as home:
            conn = open_fixture(Path(home)/'state')
            try:
                apply.apply_views(conn)
                with apply.frozen_turn_owners(conn,declarations=declarations):
                    self.assertEqual(conn.execute("SELECT obs_dispatch_prompts('claude-code'), obs_dispatch_prompts('codex')").fetchone(),(1,0))
            finally:
                conn.close()

    def test_default_override_archive_population_matches_original(self):
        from obs.harness import stores
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            paths = ['.codex/sessions/day/a.jsonl','.codex/archived_sessions/b.jsonl',
                     '.codex-work/sessions/c.jsonl','.codex-work/archived_sessions/d.jsonl',
                     '.claude/projects/project/e.jsonl','override/f.jsonl']
            for rel in paths:
                path = root/rel
                path.parent.mkdir(parents=True,exist_ok=True)
                path.touch()  # Population tests need no native records.
            (root/'.codex/sessions/alias.jsonl').symlink_to(root/paths[0])
            env = {'PATH':hq_path(os.environ['PATH']),'HOME':home,'XDG_CONFIG_HOME':home+'/config',
                   'GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}
            checkout = Path(__file__).resolve().parents[2]
            for overrides, want in [({},paths[:5]),
                ({'OBS_CODEX_SESSIONS':str(root/'override')},[paths[4],paths[5]]),
                ({'OBS_CLAUDE_PROJECTS':str(root/'absent')},paths[:4]),
                ({'OBS_CLAUDE_PROJECTS':str(root/'absent'),
                  'OBS_CODEX_SESSIONS':str(root/'override')+os.pathsep+str(root/'missing')},[paths[5]])]:
                with self.subTest(overrides=overrides):
                    rows = stores.discover({**env,**overrides},checkout)
                    found = stores.discovered_files(rows)
                    self.assertEqual(set(found),{root/p for p in want})
                    declared = decoder.capabilities(env,checkout)['harnesses']
                    self.assertIn('discovery',declared['codex'])
            # An overridden inaccessible default must never be enumerated.
            (root/'.codex/sessions').chmod(0)
            try:
                rows = stores.discover({**env,'OBS_CODEX_SESSIONS':str(root/'override')},checkout)
                self.assertEqual(set(stores.discovered_files(rows)),{root/paths[4],root/paths[5]})
            finally:
                (root/'.codex/sessions').chmod(0o700)

    def test_stateful_execution_requires_valid_origin_declaration(self):
        for value in (None, False, 'shell', ['origin','origin'], [None], [1]):
            with self.subTest(value=value):
                view = {'harnesses':{h:{'fields':d['fields'],'index':copy.deepcopy(d)}
                                    for h,d in DECLARATIONS.items()}}
                index = view['harnesses']['codex']['index']
                if value is None:
                    index.pop('execution_origin_tools',None)
                else:
                    index['execution_origin_tools'] = value
                with patch.object(decoder,'capabilities',return_value=view):
                    with self.assertRaisesRegex(ValueError,'execution_origin_tools'):
                        metadata.declarations({},Path('.'))

    def test_original_watched_applied_and_feeds_declarations_are_preserved(self):
        original = json.loads((Path(__file__).resolve().parents[1] /
            'fixtures/original-coverage-declarations.json').read_text())
        for harness, declaration in original.items():
            for key in ('watched', 'applied'):
                declared = copy.deepcopy(DECLARATIONS[harness][key])
                if (harness, key) == ('codex', 'applied'):
                    # Decoder 24 also reads a command item's own text.
                    self.assertEqual(declared['command_item'][-2:], ['command', 'output'])
                    del declared['command_item'][-2:]
                self.assertEqual(declared, declaration[key], (harness, key))

    def test_all_five_state_readers_use_declared_metadata(self):
        from obs.index import db, readiness
        from obs.work import activity
        from obs.reports import runner
        from obs.session_logs import _place
        from support.postmortem_fixtures import session, completed
        with tempfile.TemporaryDirectory() as home:
            state_dir = Path(home)/'state'
            conn = db.open_index(state_dir)
            try:
                session(conn)
                completed(conn)
                public = {'identity':{'thread_id':'s','ancestors':['parent'],'conflicts':[]},
                          'run_diagnostics':{'unmatched_poll':2},
                          'command_diagnostics':{'commands_ambiguous':3}}
                poisoned = {'identity':{'thread_id':'wrong','ancestors':[],'conflicts':['s']},
                            'run_diagnostics':{'unmatched_poll':999},
                            'command_diagnostics':{'commands_ambiguous':999}}
                for declared in (public, {}, {'identity':None,'run_diagnostics':None,'command_diagnostics':None}):
                    with self.subTest(declared=declared):
                        conn.execute('UPDATE files SET parser_state=?',
                                     (json.dumps({**declared,'decoder':poisoned}),))
                        apply.apply_views(conn)
                        loaded = activity.load(conn)
                        self.assertEqual(bool(loaded['runs']),bool(declared.get('identity')))
                        quiet = runner.run_view(conn,'quiet')['diagnostics']['index_wide']
                        self.assertEqual(quiet['unmatched_poll'],2 if declared.get('run_diagnostics') else 0)
                        self.assertEqual(db.command_coverage(conn,'codex')['commands_ambiguous'],
                                         3 if declared.get('command_diagnostics') else 0)
                        row = readiness.read(conn)[0]
                        record = readiness.evaluate(row,FileNotFoundError(2,'gone'),filename_claim={'index_thread':'s'})
                        self.assertEqual(record['identity']['thread_id'],'s' if declared.get('identity') else None)
                        facts = _place.read_index(state_dir,0,[],[])
                        self.assertEqual(next(iter(facts.files.values()))['thread_id'],
                                         's' if declared.get('identity') else None)
            finally:
                conn.close()
