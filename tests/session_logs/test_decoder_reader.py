"""The reader projects evidence before it derives turns."""
from pathlib import Path
from contextlib import closing
import tempfile
import unittest

from obs.decoder import Client
from obs.session_logs import _read
from support.hq_homes import hq_path
from support.session_logs_harness import FIXTURES, OBS


class DecoderReader(unittest.TestCase):
    def test_turn_triggers_use_published_roles(self):
        path = FIXTURES / 'origin/claude-code-plain-typed.jsonl'
        with tempfile.TemporaryDirectory() as home, Client({'HOME': home, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
            entry = _read.explicit_entry(str(path), client)
            loaded = _read.load([entry], [], client)[id(entry)]
        self.assertEqual(loaded.turns[0]['trigger']['role'], 'human')

    def test_projection_preserves_public_order_and_drops_provenance(self):
        path = FIXTURES / 'origin/claude-code-plain-typed.jsonl'
        with tempfile.TemporaryDirectory() as home, Client({'HOME': home, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
            entry = _read.explicit_entry(str(path), client)
            loaded = _read.load([entry], [], client)[id(entry)]
            record = _read.shaped(loaded.read.records[0], 2000, False, 16384, {})
        self.assertEqual(list(record)[:12], ['type', 'ref', 'sha256', 'line', 'harness', 'home',
                                          'profile', 'store', 'session', 'at', 'role', 'role_basis'])
        self.assertEqual(record['role'], 'human')
        for key in ('origin', 'flags', 'rule', 'basis', 'turn_id', 'readable_text', 'decoder', 'schema'):
            self.assertNotIn(key, record)

    def test_projection_keeps_nested_record_named_source_data(self):
        import json
        source = {'type': 'record', 'basis': 'kept', 'origin': {'kind': 'source'},
                  'flags': ['source'], 'request': 7, '_private': 'hidden',
                  'child': {'_private': 'hidden', 'value': 'kept'}}
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / 's.jsonl'
            path.write_text(json.dumps({'type': 'user', 'sessionId': 's', 'origin': {'kind': 'human'},
                                        'promptSource': source, 'message': {'content': 'hello'}}) + '\n')
            with Client({'HOME': home, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
                entry = _read.explicit_entry(str(path), client)
                loaded = _read.load([entry], [], client)[id(entry)]
                self.assertIn('prompt', loaded.read.records[0]['flags'])
                published = _read.shaped(loaded.read.records[0], 2000, False, 16384, {})
        self.assertEqual(published['prompt_source'],
                         {'type': 'record', 'basis': 'kept', 'origin': {'kind': 'source'},
                          'flags': ['source'], 'request': 7, 'child': {'value': 'kept'}})
        for key in ('origin', 'flags', 'rule', 'basis', 'request', 'decoder', 'schema'):
            self.assertNotIn(key, published)


class DiscoveryRoots(unittest.TestCase):
    ROOTS = (
        ('claude-code', '.claude/projects'),
        ('claude-code', '.claude-work/projects'),
        ('codex', '.codex/sessions'),
        ('codex', '.codex/archived_sessions'),
        ('codex', '.codex-work/sessions'),
        ('codex', '.codex-work/archived_sessions'),
        ('agy', '.gemini/antigravity-cli/brain'),
        ('pi', '.pi/agent/sessions'),
    )
    AGY_ID = '00000000-0000-4000-8000-000000000001'
    OVERRIDE_AGY_ID = '00000000-0000-4000-8000-000000000002'

    def setUp(self):
        import shutil
        from support.session_logs_harness import cli_env, path_of

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / 'home'
        self.state = self.root / 'state'
        self.env = cli_env(self.home, self.state, None)
        self.transcripts = []
        for fixture in ('CA', 'XP'):
            source = FIXTURES / path_of(fixture)
            target = self.home / source.relative_to(FIXTURES / 'home')
            target.parent.mkdir(parents=True)
            shutil.copyfile(source, target)
            self.transcripts.append(target)
        pi = self.home / '.pi/agent/sessions/project/session.jsonl'
        pi.parent.mkdir(parents=True)
        pi.write_text('{"type":"session","version":3,"id":"pi-session","cwd":"/w/pi"}\n')
        self.env.update(OBS_CLAUDE_PROJECTS=str(self.root / 'outside/projects'),
                        OBS_CODEX_SESSIONS=str(self.root / 'outside/sessions'),
                        OBS_AGY_BRAIN=str(self.root / 'outside/brain'))
        for brain, session in ((self.home / '.gemini/antigravity-cli/brain', self.AGY_ID),
                               (Path(self.env['OBS_AGY_BRAIN']), self.OVERRIDE_AGY_ID)):
            agy = brain / session / '.system_generated/logs/transcript_full.jsonl'
            agy.parent.mkdir(parents=True)
            agy.write_text('{}\n')

    def test_reader_lists_hq_roots_with_one_decoder_discovery_process(self):
        from unittest.mock import patch
        from obs import decoder
        from obs.session_logs import _place

        pin = decoder.pinned_revision(OBS)
        self.assertTrue((OBS / '.cache/harness-evidence' / pin / 'harness_evidence/REVISION').is_file())
        with patch.object(decoder.subprocess, 'run', wraps=decoder.subprocess.run) as run:
            roots = _place.roots(self.env)
        expected = ['discover']
        for harness, path in self.ROOTS:
            expected.extend(['--root', f'{harness}={self.home / path}'])
        registry_command, decoder_command = [call.args[0] for call in run.call_args_list]
        self.assertEqual(registry_command, ['hq', 'homes', '--json'])
        self.assertEqual(decoder_command[4:], expected)
        self.assertEqual([(root.harness, root.path) for root in roots],
                         [(harness, self.home / path) for harness, path in self.ROOTS[:-2]])
        self.assertCountEqual(_place.list_files(roots, None, fresh=False).files, self.transcripts)

    def test_show_and_search_refuse_unindexed_agy_from_reader_home_only(self):
        import json
        from support.session_logs_harness import run_cli

        self.assertFalse((self.state / 'obs/index.sqlite').exists())
        for argv in (['show', self.AGY_ID], ['search', '--session', self.AGY_ID, '--all-time']):
            with self.subTest(argv=argv):
                code, objects, stderr = run_cli(argv, self.env, self.root)
                self.assertEqual((code, objects), (1, []))
                self.assertEqual(json.loads(stderr)['error'], {
                    'kind': 'unsupported_harness',
                    'detail': 'Antigravity session-logs needs reader support: obs-b09712',
                })

    def test_show_and_search_refuse_indexed_pi_sessions_naming_their_task(self):
        import json
        from support.dashboard_fixtures import add_file, add_session, open_fixture
        from support.session_logs_harness import run_cli

        conn = open_fixture(self.state / 'obs')
        add_file(conn, 1, 'pi')
        add_session(conn, 1, 'pi', 'pi-session', 'p', 1794441500000, 1794441550000)
        conn.execute('INSERT INTO index_runs (started_ms, finished_ms, complete) VALUES (?, ?, 1)',
                     (1794441500000, 1794441590000))
        conn.commit(); conn.close()
        for argv in (['show', 'pi-session'], ['search', '--session', 'pi-session', '--all-time']):
            with self.subTest(argv=argv):
                code, objects, stderr = run_cli(argv, self.env, self.root)
                self.assertEqual((code, objects), (1, []), stderr)
                self.assertEqual(json.loads(stderr)['error'], {
                    'kind': 'unsupported_harness',
                    'detail': 'Pi session-logs needs reader support: obs-cf54d7',
                })

    def test_harness_stamps_and_selectors_refuse_every_harness_without_a_reader(self):
        from support.session_logs_harness import run_cli

        for argv, task in ((['show', 'pi:pi-session'], 'obs-cf54d7'),
                           (['search', '--harness', 'pi', 'x'], 'obs-cf54d7'),
                           (['search', '--home', 'pi', 'x'], 'obs-cf54d7'),
                           (['show', f'agy:{self.AGY_ID}'], 'obs-b09712')):
            with self.subTest(argv=argv):
                code, objects, stderr = run_cli(argv, self.env, self.root)
                self.assertEqual((code, objects), (2, []), stderr)
                self.assertIn(task, stderr)

    def test_unsupported_session_check_ignores_override_only_agy(self):
        from obs.session_logs import _place

        root = _place.Root('claude-code', 'claude', 'personal', 'live', self.home / '.claude/projects',
                           self.home / '.claude', env=self.env,
                           observed={'unsupported_sessions': {self.AGY_ID: 'agy'}})
        facts = _place.read_index(self.state / 'obs', 1794441600000, [root], [])
        self.assertEqual(facts.state, 'absent')
        self.assertIsNone(_place.unreadable_session(self.OVERRIDE_AGY_ID, [root], facts))


class LookupRegressions(unittest.TestCase):
    def codex_data(self, session):
        import json
        from support.session_logs_harness import meta, started, complete
        rows = [meta(session), started('turn'),
                {'timestamp': '2026-10-12T10:00:01.000Z', 'type': 'response_item',
                 'payload': {'type': 'message', 'role': 'user',
                             'content': [{'type': 'input_text', 'text': 'hello'}]}},
                {'timestamp': '2026-10-12T10:00:02.000Z', 'type': 'response_item',
                 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                             'content': [{'type': 'output_text', 'text': 'done'}]}},
                complete('turn')]
        return ''.join(json.dumps(row) + '\n' for row in rows)

    def test_replayed_codex_copy_groups_by_its_logical_filename(self):
        import sqlite3
        from obs.session_logs import _query
        from support.session_logs_harness import build_index, cli_env, run_cli
        session = '01900000-0000-7000-8000-0000000000f1'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, state = root / 'home', root / 'state'
            live = home / f'.codex/sessions/rollout-t-{session}.jsonl'
            archive = home / f'.codex/archived_sessions/{live.name}'
            for path in (live, archive):
                path.parent.mkdir(parents=True)
                path.write_text(self.codex_data(session))
            now = 1794441600000
            build_index(self, home, state, now)
            replay = root / 'replay.jsonl'
            replay.write_bytes(live.read_bytes())
            with closing(sqlite3.connect(state / 'obs/index.sqlite')) as conn:
                conn.execute('UPDATE files SET read_path=?,missing_since_ms=? WHERE path=?',
                             (str(replay), now, str(live)))
                conn.commit()
            live.unlink()
            env = cli_env(home, state, None)
            with Client(env, OBS, harnesses=('claude-code', 'codex')) as client:
                run = _query._Run(_query.Query(all_time=True), env, now, client)
                entries = run._store_files(None)
                groups = _read.components(entries, 'store', run.roots_all)
                self.assertEqual([len(group) for group in groups], [2])
                loaded = _read.load(groups[0], run.roots_all, client, run.facts)
                self.assertEqual(sum(len(item.turns) for item in loaded.values()), 1)
                self.assertEqual(sum(record.get('copy') == 'duplicate_file' for item in loaded.values()
                                     for record in item.read.records), 5)
            code, objects, stderr = run_cli(['search', '--all-time', '--no-limit'], env, root)
            self.assertEqual((code, stderr), (0, ''))
            records = [item for item in objects if item['type'] == 'record']
            self.assertEqual(len(records), 5)
            self.assertEqual([record.get('text') for record in records if record['role'] == 'human'], ['hello'])
            self.assertEqual({record['store'] for record in records}, {'replayed'})
            self.assertEqual(objects[-1]['copies']['by_kind']['duplicate_file'], 5)

    def test_non_uuid_lookup_preserves_candidates_show_and_search_without_usable_index(self):
        import sqlite3
        from obs.session_logs import _place
        from support.session_logs_harness import cli_env, run_cli
        for session in ('T', 'friendly-session'):
            with self.subTest(session=session), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                home, state = root / 'home', root / 'state'
                folder = home / '.codex/sessions'
                folder.mkdir(parents=True)
                path = folder / f'rollout-t-{session}.jsonl'
                path.write_text(self.codex_data(session))
                (folder / f'rollout-{session}.jsonl').write_text(self.codex_data(session))
                alias = folder / f'rollout-alias-{session}.jsonl'
                alias.symlink_to(path.name)
                mismatch = folder / f'rollout-other-{session}.jsonl'
                mismatch.write_text(self.codex_data('other'))
                env = cli_env(home, state, None)
                for index_state in ('absent', 'unsupported_schema'):
                    if index_state == 'unsupported_schema':
                        (state / 'obs').mkdir()
                        with closing(sqlite3.connect(state / 'obs/index.sqlite')) as conn:
                            conn.execute('PRAGMA user_version=999')
                            conn.commit()
                    with self.subTest(index_state=index_state), Client(env, OBS, harnesses=('claude-code', 'codex')) as client:
                        roots = _place.roots(env, client)
                        facts = _place.read_index(state / 'obs', 1794441600000, roots, [])
                        found = _place.candidates(session, roots, facts)
                        self.assertEqual([(item.place.path, item.relation) for item in found],
                                         [(path, 'own'), (alias, 'alias'), (mismatch, 'mismatch')])
                        self.assertEqual(found[-1].identity, 'other')
                    for argv in (['show', session, '--turn'], ['search', '--session', session, '--all-time', '--no-limit']):
                        code, objects, stderr = run_cli(argv, env, root)
                        self.assertEqual((code, stderr), (0, ''))
                        prompts = [item for item in objects if item.get('role') == 'human']
                        self.assertEqual([item['text'] for item in prompts], ['hello'])
                        self.assertEqual({item['session'] for item in prompts}, {session})
                        self.assertEqual(objects[-1]['index']['state'], index_state)


class ClaudePathFacts(unittest.TestCase):
    def fixture(self, root):
        import json
        home, state = root / 'home', root / 'state'
        folder = home / '.claude/projects/p'
        paths = {'P.jsonl': ('P', 'main', None),
                 'P/subagents/agent-A.jsonl': ('P', 'child', 'A'),
                 'P/subagents/agent-agent-A.jsonl': ('P', 'nested-agent', 'agent-A'),
                 'P/subagents/notes.jsonl': ('notes', 'bad-child', None),
                 'P/subagents/P.jsonl': ('P', 'bad-own', None),
                 '[L].jsonl': ('[L]', 'literal', None)}
        for name, (session, text, agent) in paths.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {'type': 'user', 'sessionId': session, 'timestamp': '2026-11-11T12:00:00.000Z',
                   'message': {'content': text}}
            if agent is not None:
                row.update(agentId=agent, isSidechain=True)
            path.write_text(json.dumps(row) + '\n')
        (folder / 'P/subagents/agent-B.jsonl').symlink_to('agent-A.jsonl')
        from support.session_logs_harness import cli_env
        return home, state, cli_env(home, state, None)

    def test_public_queries_exclude_auxiliary_children_and_keep_exact_aliases(self):
        from support.session_logs_harness import run_cli
        from obs.session_logs import _place
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, state, env = self.fixture(root)
            code, objects, stderr = run_cli(['search', '--session', 'P', '--all-time', '--no-limit'], env, root)
            self.assertEqual((code, stderr), (0, ''))
            self.assertEqual([item['text'] for item in objects if item['type'] == 'record'], ['main'])
            with Client(env, OBS, harnesses=('claude-code', 'codex')) as client:
                roots = _place.roots(env, client)
                facts = _place.read_index(state / 'obs', 1794441600000, roots, [])
                candidates = _place.candidates('P', roots, facts)
                self.assertEqual([(item.identity, item.relation) for item in candidates],
                                 [('P', 'own'), ('agent-A', 'child'), ('agent-agent-A', 'child'), ('agent-B', 'alias')])
            self.assertEqual(objects[-1]['sessions']['items'][0]['candidates'], 4)
            code, objects, stderr = run_cli(['show', 'P'], env, root)
            self.assertEqual((code, stderr), (0, ''))
            sessions = [item for item in objects if item['type'] == 'session']
            self.assertEqual({item['session'] for item in sessions}, {'P', 'agent-A', 'agent-agent-A', 'agent-B'})
            alias = next(item for item in sessions if item['session'] == 'agent-B')
            self.assertEqual((alias['relation'], alias['state'], alias['agent']), ('alias', 'readable', 'B'))
            for query, expected in [('A', ['child']), ('agent-A', ['child']),
                                    ('agent-agent-A', ['nested-agent']), ('[L]', ['literal'])]:
                code, objects, stderr = run_cli(['search', '--session', query, '--all-time', '--no-limit'], env, root)
                self.assertEqual((code, stderr), (0, ''))
                self.assertEqual([item['text'] for item in objects if item['type'] == 'record'], expected, query)

    def test_missing_logical_path_facts_keep_replay_and_filename_agent_distinct_from_claim(self):
        import sqlite3
        from obs.session_logs import _place, _sessions
        from support.session_logs_harness import build_index
        class NoPrefix(str):
            def startswith(self, *args):
                raise AssertionError('filename agent publication must use normalized facts')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, state, env = self.fixture(root)
            build_index(self, home, state, 1794441600000)
            logical = home / '.claude/projects/p/P/subagents/agent-A.jsonl'
            replay = root / 'external-copy.jsonl'
            replay.write_bytes(logical.read_bytes())
            with closing(sqlite3.connect(state / 'obs/index.sqlite')) as conn:
                conn.execute('UPDATE files SET read_path=?,missing_since_ms=1 WHERE path=?', (str(replay), str(logical)))
                conn.commit()
            logical.unlink()
            with Client(env, OBS, harnesses=('claude-code', 'codex')) as client:
                roots = _place.roots(env, client)
                facts = _place.read_index(state / 'obs', 1794441600000, roots, [])
                candidate = next(item for item in _place.candidates('P', roots, facts) if item.place.path == replay)
                self.assertEqual(candidate.relation, 'child')
                self.assertEqual(candidate.path_facts['ref'], 'claude:projects/p/P/subagents/agent-A.jsonl')
                self.assertEqual((candidate.path_facts['parent'], candidate.path_facts['resume_group']), ('P', None))
                self.assertEqual(candidate.place.path, replay)
                candidate.identity = NoPrefix('agent-A')
                self.assertEqual(_sessions.session_object(None, candidate, facts, roots)['agent'], 'A')
                candidate.identity = 'agent-index-claim'
                self.assertEqual(_sessions.session_object(None, candidate, facts, roots)['agent'], 'index-claim')


class SnapshotConsistency(unittest.TestCase):
    def test_unparsed_retry_refreshes_records_after_source_rewrite(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'source.jsonl'
            before = '{"type":"user","sessionId":"s","message":{"content":"before"}}\nbad-old\n'
            after = before.replace('before', 'after').replace('bad-old', 'bad-new')
            path.write_text(before)
            with Client({'HOME': temporary, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
                entry = _read.explicit_entry(str(path), client)
                request = client.request
                rewritten = False
                def rewrite(*args, **kwargs):
                    nonlocal rewritten
                    output = request(*args, **kwargs)
                    if not rewritten:
                        path.write_text(after)
                        rewritten = True
                    return output
                with mock.patch.object(client, 'request', side_effect=rewrite):
                    read = _read.load([entry], [], client)[id(entry)].read
            self.assertEqual(read.records[0]['text'], 'after')
            self.assertEqual(read.unparsed[0]['_raw'], 'bad-new\n')

    def test_replayed_copy_keeps_logical_store(self):
        from obs.session_logs import _place
        from obs.session_logs._lines import Place
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'copy.jsonl'
            path.write_text('{"type":"user","sessionId":"s","message":{"content":"hello"}}\n')
            with Client({'HOME': temporary, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
                roots = _place.roots({'HOME': temporary, 'PATH': hq_path()}, client)
                place = Place('claude-code', 'claude', 'personal', 'replayed', 'projects/p/s.jsonl', path)
                entry = _read.store_entry(place, path, None, False, roots)
                read = _read.load([entry], roots, client)[id(entry)].read
            self.assertEqual(read.records[0]['store'], 'replayed')
            self.assertEqual(read.records[0]['ref'], 'claude:projects/p/s.jsonl#L1')

    def test_raw_publication_uses_the_decoded_snapshot_after_rewrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'source.jsonl'
            before = b'{"type":"user","sessionId":"s","message":{"content":"before"}}\n'
            path.write_bytes(before)
            with Client({'HOME': temporary, 'PATH': '/usr/bin:/bin'}, OBS, harnesses=('claude-code', 'codex')) as client:
                entry = _read.explicit_entry(str(path), client)
                loaded = _read.load([entry], [], client, raw=True)[id(entry)]
                path.write_bytes(before.replace(b'before', b'after'))
                raw = _read.raw_lines(path, loaded.size, loaded.read)
                shown = _read.shaped(loaded.read.records[0], 2000, True, 16384, raw)
            self.assertEqual(shown['text'], 'before')
            self.assertEqual(shown['raw'], before.decode())

    def test_fork_context_and_unparsed_text_share_one_group_retry(self):
        import json
        from unittest import mock
        from obs.session_logs import _place
        from support.session_logs_harness import meta, started, complete
        parent_id = '00000000-0000-4000-8000-000000000001'
        child_id = '00000000-0000-4000-8000-000000000002'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / '.codex/sessions'
            root.mkdir(parents=True)
            parent = root / f'rollout-t-{parent_id}.jsonl'
            child = root / f'rollout-t-{child_id}.jsonl'
            def write(path, rows, tail=''):
                path.write_text(''.join(json.dumps(row) + '\n' for row in rows) + tail)
            write(parent, [meta(parent_id), started('inherited'), complete('inherited')])
            write(child, [meta(child_id, parent=parent_id), meta(parent_id),
                          started('inherited'), complete('inherited')], 'bad\n')
            env = {'HOME': temporary, 'PATH': hq_path()}
            with Client(env, OBS, harnesses=('claude-code', 'codex')) as client:
                roots = _place.roots(env, client)
                place = _place.place_of(child, roots)
                entry = _read.store_entry(place, child, None, False, roots)
                facts = _place.IndexFacts('absent', '', None, None)
                request = client.request
                groups = []
                def observe(files, **kwargs):
                    if files[0]['path'] == str(child):
                        groups.append(kwargs)
                    return request(files, **kwargs)
                with mock.patch.object(client, 'request', side_effect=observe):
                    loaded = _read.load([entry], roots, client, facts)[id(entry)]
            self.assertEqual(len(groups), 2)
            self.assertEqual(groups[1]['context'], [str(parent)])
            self.assertTrue(groups[1]['raw'])
            self.assertEqual(loaded.read.records[2]['copy'], 'fork_history')
            self.assertEqual(loaded.read.unparsed[0]['_raw'], 'bad\n')
