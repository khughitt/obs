"""`obs env show`, `diff` and `components`: every value carries its class, basis and, when
unknown, a reason; the host baseline never merges with a session's own stamps."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from obs.collect import pipeline
from obs.commands import env as env_command
from obs.environment import _ledger as ledger
from obs.environment import _resolver as resolver
from obs.environment import sample
from obs.index import db
from obs.views import environment
from support.codex_records import CTX, META, count, rec as codex_rec
from support.dashboard_fixtures import _insert, add_event, add_file, add_session, add_turn
from support.index_samples import index_harness, index_sample
from support.harness_metadata import DECLARATIONS
from support.tasks_stubs import INGEST_STUB, scratch
from support.postmortem_fixtures import A, HOUR, completed, session as worked_session, task, window

HOST = socket.gethostname()
OLD_DECODER = 'decoder:' + '0' * 40


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def parts(*texts):
    return json.dumps([{'sha256': sha(t), 'utf8_bytes': len(t.encode())} for t in texts])


def checkout(head, dirty=False, diff=None, untracked_only=False):
    return {'kind': 'checkout', 'realpath': '~/w/obs/bin/obs', 'project': 'obs', 'location': 'main',
            'head': head * 40, 'dirty': dirty, 'diff_sha256': diff, 'untracked_only': untracked_only,
            'dir': '~/.local/bin'}


def copy(digest):
    return {'kind': 'file', 'realpath': '/usr/bin/jq', 'sha256': digest * 64, 'size': 1,
            'mtime_ns': 1, 'inode': 1, 'dir': '/usr/bin'}


def unconfigured_wrapper():
    return {**copy('a'), 'runtime': {'kind': 'unknown', 'realpath': None,
                                     'reason': 'wrapper_runtime_not_configured'}}


def resolved(name, winner):
    return {'name': name, 'status': 'not_found' if winner is None else 'found', 'winner': winner,
            'skipped': [], 'shadowed': []}


def record(kind, at, *, host=HOST, key=None, tools=(), declared=(), skills=(), reflog=()):
    """One ledger record in the shape `obs env sample`/`stamp` writes."""
    body = {'schema': ledger.SCHEMA, 'kind': kind, 'host': host, 'observed_at_ms': at,
            'sampler': {'revision': 'a' * 40, 'dirty': False}, 'config_sha256': 'c' * 64,
            'declarations': 'indexed',
            'results': {'tools': [resolved(n, w) for n, w in tools],
                        'declared': [resolved(n, w) for n, w in declared],
                        'skills': [{'namespace': 'skill', 'dir': '~/.agents/skills', 'name': name,
                                    'identity': {'kind': 'dir', 'realpath': f'~/.agents/skills/{name}',
                                                 'content': 'unfingerprinted'}} for name in skills]}}
    if kind == 'host_sample':
        body['reflog'] = list(reflog)
    else:
        body.update(session_key=key, path=['~/.local/bin', '/usr/bin'], cwd='~/w/obs')
    return body


def origin(conn, value, *file_ids):
    """Record the store origin `obs index` writes, for hand-built file rows."""
    marks = ', '.join('?' for _ in file_ids)
    conn.execute('UPDATE files SET store_origin = ?, index_host = ?'
                 + (f' WHERE file_id IN ({marks})' if file_ids else ''), (value, HOST, *file_ids))


def piece(conn, file_id, sid, offset, kind, *, source=None, response=None, at=0, text_parts=None,
          harness='claude-code', index=0):
    _insert(conn, 'injections', file_id=file_id, harness=harness, session_id=sid, record_offset=offset,
            piece_index=index, response_id=response, at_ms=at, kind=kind, source=source, bytes=1,
            text_parts=text_parts)


class Fixture(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'h'
        self.home.mkdir()
        self.env = {'PATH': '/nonexistent', 'HOME': str(self.home)}
        self.state = self.root / 'state'
        self.conn = db.open_index(self.state)
        self.addCleanup(lambda: self.conn.close())

    def ledger(self, *records):
        for body in records:
            ledger.append(self.state, body)
        sample.load(self.conn, self.state)

    def claude(self, file_id, sid, start=1000, end=5000, **fields):
        if self.conn.execute('SELECT 1 FROM files WHERE file_id = ?', (file_id,)).fetchone() is None:
            add_file(self.conn, file_id, 'claude-code')
        add_session(self.conn, file_id, 'claude-code', sid, 'obs', start, end, **fields)

    def show(self, key):
        with db.read_snapshot(self.conn):
            return environment.show(self.conn, key, env=self.env)

    def diff(self, component, **kwargs):
        with db.read_snapshot(self.conn):
            return environment.diff(self.conn, component, env=self.env, **kwargs)


class Sessions(Fixture):
    def test_session_includes_subagent_and_stamped_worker(self):
        self.claude(1, 'sub', subagent=1, parent='main')
        self.claude(2, 'worker', interactive=0)
        self.conn.execute("UPDATE sessions SET subagent = NULL WHERE session_id = 'worker'")
        self.ledger(record('session_stamp', 2000, key='claude-code:worker', tools=[('obs', checkout('a'))]))
        sub = environment.session(self.conn, 'claude-code:sub')
        self.assertEqual((sub['file_id'], sub['subagent'], sub['replayed']), (1, True, False))
        worker = environment.session(self.conn, 'claude-code:worker')
        self.assertEqual((worker['file_id'], worker['subagent'], worker['start_ms'], worker['end_ms']),
                         (2, None, 1000, 5000))
        stamps = self.show('claude-code:worker')['tools']['stamps']
        self.assertEqual([(s['at_ms'], s['distance_ms'], s['host']) for s in stamps], [(2000, 1000, HOST)])
        tool = stamps[0]['tools']['obs']
        self.assertEqual((tool['class'], tool['basis'], tool['at_ms'], tool['reason']),
                         ('observed', 'session_stamp', 2000, None))
        self.assertEqual(tool['value']['head'], 'a' * 40)

    def test_ambiguous_session_rows_error(self):
        self.claude(1, 'dup')
        self.claude(2, 'dup')
        with self.assertRaises(environment.SessionError) as caught:
            environment.session(self.conn, 'claude-code:dup')
        self.assertEqual(caught.exception.kind, 'ambiguous_session')
        self.assertEqual(caught.exception.file_ids, [1, 2])
        self.conn.execute("UPDATE sessions SET superseded_by = 'other' WHERE file_id = 2")
        self.assertEqual(environment.session(self.conn, 'claude-code:dup')['file_id'], 1)
        with self.assertRaises(environment.SessionError) as missing:
            environment.session(self.conn, 'codex:dup')
        self.assertEqual(missing.exception.kind, 'not_indexed')

    def test_models_count_each_response_once_in_its_first_file(self):
        self.claude(1, 'orig')
        self.claude(2, 'cont')
        add_turn(self.conn, 1, 'claude-code', 'orig', 'r1', 1, 1100, model='m-a', effort='high')
        add_turn(self.conn, 2, 'claude-code', 'cont', 'r1', 1, 1100, model='m-a', effort='high')
        add_turn(self.conn, 2, 'claude-code', 'cont', 'r2', 2, 1200, model='m-b')
        self.assertEqual(self.show('claude-code:cont')['harness']['models']['value'],
                         [{'model': 'm-b', 'effort': None, 'responses': 1}])
        self.assertEqual(self.show('claude-code:orig')['harness']['models']['value'],
                         [{'model': 'm-a', 'effort': 'high', 'responses': 1}])
        efforts = self.diff('effort', ref='claude-code:orig')
        self.assertEqual([d['session'] for d in efforts['differs']], ['claude-code:cont'])

    def test_two_session_ids_in_one_file_are_separated(self):
        self.claude(1, 'a')
        self.claude(1, 'b')
        add_turn(self.conn, 1, 'claude-code', 'a', 'ra', 1, 1100, model='m-a', effort='high')
        add_turn(self.conn, 1, 'claude-code', 'b', 'rb', 2, 1200, model='m-b')
        piece(self.conn, 1, 'a', 10, 'skill_listing', response='ra', text_parts=parts('A'))
        piece(self.conn, 1, 'b', 20, 'skill_listing', response='rb', text_parts=parts('B'))
        shown = self.show('claude-code:a')
        self.assertEqual(shown['harness']['models']['value'], [{'model': 'm-a', 'effort': 'high', 'responses': 1}])
        self.assertEqual(shown['instructions']['anchor'], {'response_id': 'ra', 'seq': 1, 'at_ms': 1100})
        self.assertEqual(shown['instructions']['values']['skill_listing:#1']['value'], [[sha('A')]])
        self.assertEqual(shown['instructions']['changes'], [])
        other = self.show('claude-code:b')['instructions']
        self.assertEqual(other['values']['skill_listing:#1']['value'], [[sha('B')]])


class PipelineBinding(unittest.TestCase):
    """The host binding comes from the store origin `obs index` recorded, never from the
    querying process's environment."""

    def setUp(self):
        self.root, self.env, _ = scratch(self, {})
        (self.root / 'bin' / 'tasks').write_text(INGEST_STUB)
        data = self.root / 'tasks.json'
        data.write_text(json.dumps({'list': [], 'show': {}, 'fail': []}))
        self.home = self.root / 'home'
        self.home.mkdir()
        self.env.update(HOME=str(self.home), XDG_STATE_HOME=str(self.root / 'xdg-state'), USER='fixture',
                        TASK_FIXTURE=str(data), TASK_LOG=str(self.root / 'calls.jsonl'))
        self.state = self.root / 'state'

    def transcript(self, path, sid):
        path.parent.mkdir(parents=True, exist_ok=True)
        usage = {'input_tokens': 2, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
                 'output_tokens': 5}
        base = {'sessionId': sid, 'cwd': '/checkout', 'entrypoint': 'cli', 'isSidechain': False}
        path.write_text(json.dumps({**base, 'type': 'user', 'uuid': f'{sid}-u', 'timestamp': '2026-09-18T10:00:00.000Z',
                                    'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]}}) + '\n'
                        + json.dumps({**base, 'type': 'assistant', 'uuid': f'{sid}-a', 'requestId': f'req-{sid}',
                                      'timestamp': '2026-09-18T10:00:05.000Z',
                                      'message': {'role': 'assistant', 'model': 'm', 'usage': usage,
                                                  'content': [{'type': 'text', 'text': 'ok'}]}}) + '\n')

    def index(self, env, now):
        with contextlib.redirect_stderr(io.StringIO()):
            pipeline.run(self.state, env, ['claude-code'], None, False, now, declarations=DECLARATIONS)

    def test_host_binding_uses_index_source_context_not_query_env(self):
        copies = self.root / 'copies'
        self.transcript(copies / '-w' / 'over.jsonl', 'over')
        self.index({**self.env, 'OBS_CLAUDE_PROJECTS': str(copies)}, 1_000)
        self.transcript(self.home / '.claude' / 'projects' / '-w' / 'def.jsonl', 'def')
        self.index(self.env, 2_000)
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        self.assertEqual(dict(conn.execute('SELECT path, store_origin FROM files')),
                         {str(copies / '-w' / 'over.jsonl'): 'override',
                          str(self.home / '.claude' / 'projects' / '-w' / 'def.jsonl'): 'default'})
        # Queried with the override unset, and with HOME pointing at the copies' parent: the
        # recorded origin decides.
        for query_env in ({'HOME': str(self.home)}, {'HOME': str(self.root)}):
            with patch.dict(os.environ, query_env, clear=True):
                over = environment.session(conn, 'claude-code:over')['host_binding']
                default = environment.session(conn, 'claude-code:def')['host_binding']
            self.assertEqual((over['value'], over['class'], over['reason']), ('unbound', 'unknown', 'root_override'))
            self.assertEqual((default['value'], default['class'], default['basis'], default['reason']),
                             ('default_store', 'claimed', 'store_location_claim', None))
        # A re-index rewrites the origin from that run's context, unchanged file included.
        with patch('socket.gethostname', return_value='indexing-elsewhere'):
            self.index({**self.env, 'OBS_CLAUDE_PROJECTS': str(self.home / '.claude' / 'projects')}, 3_000)
        self.assertEqual(conn.execute("SELECT store_origin, index_host FROM files "
                                      "WHERE path LIKE '%def.jsonl'").fetchone(),
                         ('override', 'indexing-elsewhere'))
        conn.execute("UPDATE files SET store_origin = NULL WHERE path LIKE '%def.jsonl'")
        self.assertEqual(environment.session(conn, 'claude-code:def')['host_binding']['reason'],
                         'root_context_unrecorded')

    def test_default_store_session_gets_its_host_baseline(self):
        self.transcript(self.home / '.claude' / 'projects' / '-w' / 'def.jsonl', 'def')
        self.index(self.env, 1_000)
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        start = conn.execute("SELECT start_ms FROM sessions WHERE session_id = 'def'").fetchone()[0]
        for body in (record('host_sample', start - 60_000, tools=[('obs', checkout('a'))]),
                     record('host_sample', start + 60_000, tools=[('obs', checkout('a'))])):
            ledger.append(self.state, body)
        sample.load(conn, self.state)
        env = {'PATH': '/nonexistent', 'HOME': str(self.home)}
        with patch('socket.gethostname', return_value='querying-elsewhere'), db.read_snapshot(conn):
            tools = environment.show(conn, 'claude-code:def', env=env)['tools']
        baseline = tools['host_baseline']
        self.assertIsNone(baseline['reason'])
        self.assertEqual((baseline['before']['at_ms'], baseline['after']['at_ms']), (start - 60_000, start + 60_000))
        self.assertEqual((baseline['before']['host'], baseline['endpoints_equal']), (HOST, True))
        leaf = baseline['before']['tools']['obs']
        self.assertEqual((leaf['class'], leaf['basis'], leaf['value']['head']), ('observed', 'host_baseline', 'a' * 40))
        self.assertEqual(tools['stamps'], [])
        with patch('socket.gethostname', return_value='querying-elsewhere'), db.read_snapshot(conn):
            grouped = environment.diff(conn, 'tool:obs', env=env, baseline=True)
        self.assertEqual(grouped['unstamped'], ['claude-code:def'])
        self.assertEqual([(g['basis'], g['sessions']) for g in grouped['baseline']],
                         [('host_baseline', ['claude-code:def'])])
        conn.execute("UPDATE files SET index_host = NULL")
        with db.read_snapshot(conn):
            older = environment.show(conn, 'claude-code:def', env=env)['tools']
        self.assertEqual(older['host_baseline']['reason'], 'index_host_unrecorded')


class InstructionBoundary(Fixture):
    def write(self, name, lines):
        path = self.root / 'store' / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(''.join(lines))
        return path

    def claude_rec(self, kind, uuid, ts, **fields):
        return json.dumps({'type': kind, 'timestamp': ts, 'sessionId': fields.pop('sid', 's1'),
                           'cwd': '/checkout', 'entrypoint': 'cli', 'isSidechain': False,
                           'uuid': uuid, **fields}) + '\n'

    def claude_assistant(self, uuid, req, ts):
        usage = {'input_tokens': 2, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
                 'output_tokens': 5}
        return self.claude_rec('assistant', uuid, ts, requestId=req, message={
            'role': 'assistant', 'model': 'claude-fable-5-1', 'content': [{'type': 'text', 'text': 'hi'}],
            'usage': usage})

    def test_initial_boundary_claude_from_decoded_records(self):
        claude_md = str(self.home / '.claude' / 'CLAUDE.md')
        lines = [
            self.claude_rec('attachment', 'u1', '2026-09-18T10:00:00.000Z', attachment={
                'type': 'instructions', 'files': [{'path': claude_md, 'type': 'User', 'content': 'rules'}]}),
            self.claude_rec('attachment', 'u2', '2026-09-18T10:00:00.100Z',
                            attachment={'type': 'skill_listing', 'content': 'skills v1'}),
            self.claude_rec('user', 'u3', '2026-09-18T10:00:01.000Z',
                            message={'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}]}),
            self.claude_assistant('u4', 'req_1', '2026-09-18T10:00:02.000Z'),
            self.claude_rec('attachment', 'u5', '2026-09-18T10:00:03.000Z',
                            attachment={'type': 'hook_additional_context', 'content': ['late', 'context']}),
            self.claude_assistant('u6', 'req_2', '2026-09-18T10:00:04.000Z'),
        ]
        index_sample(self.conn, self.write('a.jsonl', lines), 1)
        shown = self.show('claude-code:s1')['instructions']
        self.assertEqual(shown['basis'], 'first_response_anchor:assistant_record')
        self.assertEqual((shown['reason'], shown['anchor']['response_id']), (None, 'req_1'))
        self.assertEqual({key: leaf['value'] for key, leaf in shown['values'].items()},
                         {'instructions:~/.claude/CLAUDE.md': [[sha('rules')]],
                          'skill_listing:#1': [[sha('skills v1')]]})
        leaf = shown['values']['instructions:~/.claude/CLAUDE.md']
        self.assertEqual((leaf['class'], leaf['basis']), ('observed', 'first_response_anchor:assistant_record'))
        self.assertEqual([(c['key'], c['response_id'], c['value']['value']) for c in shown['changes']],
                         [('hook_additional_context:#1', 'req_2', [sha('late'), sha('context')])])
        self.assertEqual({kind: (leaf['value'], leaf['reason']) for kind, leaf in shown['not_observed'].items()},
                         {'hook_additional_context': ('not_observed', 'no_initial_piece')})

        # A session with no response: every qualifying piece is initial.
        quiet = [self.claude_rec('attachment', 'q1', '2026-09-18T11:00:00.000Z', sid='s2',
                                 attachment={'type': 'skill_listing', 'content': 'skills v2'}),
                 self.claude_rec('user', 'q2', '2026-09-18T11:00:01.000Z', sid='s2',
                                 message={'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]}),
                 self.claude_rec('attachment', 'q3', '2026-09-18T11:00:02.000Z', sid='s2',
                                 attachment={'type': 'hook_additional_context', 'content': ['ctx']})]
        index_sample(self.conn, self.write('b.jsonl', quiet), 2)
        none = self.show('claude-code:s2')['instructions']
        self.assertEqual((none['anchor'], none['no_response'], none['changes']), (None, True, []))
        self.assertEqual({key: leaf['value'] for key, leaf in none['values'].items()},
                         {'skill_listing:#1': [[sha('skills v2')]], 'hook_additional_context:#1': [[sha('ctx')]]})
        self.assertEqual({kind: leaf['reason'] for kind, leaf in none['not_observed'].items()},
                         {'instructions': 'kind_absent'})

    def test_initial_boundary_codex_between_message_and_terminal_usage(self):
        agents = ['# AGENTS.md instructions for /checkout\n', '<INSTRUCTIONS>\nbe kind\n</INSTRUCTIONS>']
        def injection(*blocks):
            return codex_rec('response_item', {'type': 'message', 'role': 'user',
                                               'content': [{'type': 'input_text', 'text': t} for t in blocks]})
        assistant = codex_rec('response_item', {'type': 'message', 'role': 'assistant',
                                                'content': [{'type': 'output_text', 'text': 'ok'}]})
        late = ['# AGENTS.md instructions for /checkout\n', 'second']
        later = ['# AGENTS.md instructions for /checkout\n', 'third']
        lines = [META, CTX, injection(*agents), assistant, injection(*late), count(100),
                 injection(*later), count(200, ts='2026-09-04T09:39:45.000Z')]
        index_harness(self.conn, 'codex', self.write('c.jsonl', lines), 1)
        shown = self.show('codex:c1')['instructions']
        self.assertEqual(shown['basis'], 'first_response_anchor:terminal_usage')
        key = 'user_injection:# AGENTS.md:# AGENTS.md'
        self.assertEqual(shown['values'][key]['value'], [[sha(t) for t in agents], [sha(t) for t in late]])
        self.assertEqual(shown['values'][key]['basis'], 'first_response_anchor:terminal_usage')
        self.assertEqual(shown['values']['base_instructions:session_meta']['value'], [[sha('B' * 50)]])
        self.assertEqual([(c['key'], c['value']['value']) for c in shown['changes']],
                         [(key, [sha(t) for t in later])])

    def test_boundary_unknown_on_duplicate_first_seq(self):
        self.claude(1, 's')
        add_turn(self.conn, 1, 'claude-code', 's', 'r1', 1, 1100)
        add_turn(self.conn, 1, 'claude-code', 's', 'r2', 1, 1200)
        piece(self.conn, 1, 's', 10, 'skill_listing', response='r1', text_parts=parts('x'))
        shown = self.show('claude-code:s')
        self.assertEqual((shown['instructions']['reason'], shown['instructions']['detail'],
                          shown['instructions']['values']), ('boundary_unknown', 'duplicate_first_seq', None))
        self.assertEqual(shown['harness']['harness']['value'], 'claude-code')
        self.conn.execute("UPDATE turns SET seq = 2 WHERE response_id = 'r2'")
        piece(self.conn, 1, 's', 20, 'skill_listing', response='elsewhere', text_parts=parts('y'))
        self.assertEqual(self.show('claude-code:s')['instructions']['detail'], 'response_not_in_session')

    def test_show_null_parts_unknown_reasons(self):
        self.claude(1, 'old')
        self.conn.execute('UPDATE files SET extractors = ? WHERE file_id = 1', (OLD_DECODER,))
        piece(self.conn, 1, 'old', 10, 'skill_listing')
        add_file(self.conn, 2, 'claude-code')
        self.conn.execute('UPDATE files SET extractors = ? WHERE file_id = 2', (db.extractor_stamp("claude-code"),))
        self.claude(2, 'new')
        piece(self.conn, 2, 'new', 10, 'skill_listing')
        piece(self.conn, 2, 'new', 20, 'hook_additional_context', text_parts='[]')
        old = self.show('claude-code:old')['instructions']['values']['skill_listing:#1']
        self.assertEqual((old['value'], old['class'], old['reason']), ('unknown', 'unknown', 'not_backfilled'))
        new = self.show('claude-code:new')['instructions']
        self.assertEqual(new['values']['skill_listing:#1']['reason'], 'non_text')
        self.assertEqual(new['values']['hook_additional_context:#1']['value'], [[]])
        self.assertEqual(new['not_observed']['instructions']['value'], 'not_observed')


class Tools(Fixture):
    def test_unknown_runtime_leaves_baseline_endpoint_equality_unset(self):
        self.claude(1, 's')
        origin(self.conn, 'default')
        wrapper = unconfigured_wrapper()
        self.ledger(record('host_sample', 500, tools=[('relay', wrapper)]),
                    record('host_sample', 1500, tools=[('relay', wrapper)]))
        baseline = self.show('claude-code:s')['tools']['host_baseline']
        self.assertEqual(baseline['before']['tools']['relay']['reason'], 'wrapper_runtime_not_configured')
        self.assertIsNone(baseline['endpoints_equal'])

    def test_show_baseline_abstains_for_replay_override_and_other_host(self):
        add_file(self.conn, 1, 'claude-code', path=str(self.root / 'override' / 's.jsonl'))
        add_session(self.conn, 1, 'claude-code', 'override', 'obs', 10_000, 20_000)
        origin(self.conn, 'override', 1)
        add_file(self.conn, 2, 'claude-code')
        self.conn.execute("UPDATE files SET read_path = '/archive/r.jsonl', store_origin = 'replay' WHERE file_id = 2")
        add_session(self.conn, 2, 'claude-code', 'replayed', 'obs', 10_000, 20_000)
        add_file(self.conn, 5, 'claude-code')
        add_session(self.conn, 5, 'claude-code', 'unrecorded', 'obs', 10_000, 20_000)
        add_file(self.conn, 6, 'claude-code')
        add_session(self.conn, 6, 'claude-code', 'default', 'obs', 10_000, 20_000)
        origin(self.conn, 'default', 6)
        self.ledger(record('host_sample', 5_000, tools=[('obs', checkout('a'))]),
                    record('host_sample', 15_000, tools=[('obs', checkout('b'))],
                           reflog=[{'checkout': 'obs:main', 'new': 'b' * 40, 'at_s': 12, 'message': 'pull'}]))
        override = self.show('claude-code:override')['tools']
        self.assertEqual((override['host_baseline']['reason'], override['host_baseline']['before']),
                         ('root_override', None))
        self.assertEqual((override['events']['reason'], override['events']['items']), ('root_override', None))
        self.assertEqual(self.show('claude-code:replayed')['tools']['host_baseline']['reason'], 'replayed')
        self.assertEqual(self.show('claude-code:unrecorded')['tools']['host_baseline']['reason'],
                         'root_context_unrecorded')

        admitted = self.show('claude-code:default')['tools']
        self.assertIsNone(admitted['host_baseline']['reason'])
        before, after = admitted['host_baseline']['before'], admitted['host_baseline']['after']
        self.assertEqual((before['at_ms'], after['at_ms']), (5_000, 15_000))
        leaf = before['tools']['obs']
        self.assertEqual((leaf['class'], leaf['basis'], leaf['value']['head']),
                         ('observed', 'host_baseline', 'a' * 40))
        self.assertFalse(admitted['host_baseline']['endpoints_equal'])
        self.assertEqual([(e['kind'], e['at_ms']) for e in admitted['events']['items']],
                         [('reflog', 12_000), ('host_sample', 15_000)])
        add_file(self.conn, 3, 'claude-code')
        add_session(self.conn, 3, 'claude-code', 'early', 'obs', 1_000, 2_000)
        origin(self.conn, 'default', 3)
        self.assertEqual(self.show('claude-code:early')['tools']['host_baseline']['reason'],
                         'no_sample_before_start')
        self.ledger(record('host_sample', 30_000, host='elsewhere', tools=[('obs', checkout('c'))]))
        add_file(self.conn, 4, 'claude-code')
        add_session(self.conn, 4, 'claude-code', 'later', 'obs', 40_000, 50_000)
        origin(self.conn, 'default', 4)
        self.assertEqual(self.show('claude-code:later')['tools']['host_baseline']['reason'], 'other_host')

    def test_show_on_an_index_older_than_the_environment_columns(self):
        # An index last written before the environment tables and injections.text_parts.
        self.claude(1, 's')
        self.conn.execute('UPDATE files SET extractors = ?', (db.extractor_stamp("claude-code"),))
        piece(self.conn, 1, 's', 10, 'skill_listing', text_parts=parts('x'))
        for table in sample.TABLES:
            self.conn.execute(f'DROP TABLE {table}')
        self.conn.execute('ALTER TABLE injections DROP COLUMN text_parts')
        shown = self.show('claude-code:s')
        tools = shown['tools']
        self.assertEqual((tools['reason'], tools['stamps'], tools['host_baseline']), ('not_loaded', None, None))
        self.assertEqual(shown['instructions']['values']['skill_listing:#1']['reason'], 'not_backfilled')
        self.assertEqual(self.diff('tool:obs')['groups'][0]['reason'], 'not_loaded')

    def test_diff_tool_groups_stamped_unstamped_and_baseline_separately(self):
        for file_id, sid in ((1, 'one'), (2, 'two'), (3, 'three'), (4, 'four')):
            self.claude(file_id, sid, start=10_000 * file_id, end=10_000 * file_id + 5_000)
        self.ledger(record('host_sample', 1_000, tools=[('obs', checkout('a'))]),
                    record('session_stamp', 10_500, key='claude-code:one', tools=[('obs', checkout('a'))]),
                    record('session_stamp', 11_000, key='claude-code:one', tools=[('obs', checkout('b'))]),
                    record('session_stamp', 20_500, key='claude-code:two', tools=[('obs', checkout('b'))]),
                    record('session_stamp', 30_500, key='claude-code:three',
                           tools=[('obs', checkout('a', dirty=True, untracked_only=True))]))
        result = self.diff('tool:obs')
        groups = {json.dumps(g['value'], sort_keys=True): g for g in result['groups']}
        a = json.dumps(json.loads(resolver.identity_key(checkout('a'))), sort_keys=True)
        self.assertEqual(groups[a]['sessions'], ['claude-code:one'])
        self.assertEqual([(d['at_ms'], d['value']['head']) for d in groups[a]['later_differing']['claude-code:one']],
                         [(11_000, 'b' * 40)])
        self.assertEqual(sorted(len(g['sessions']) for g in result['groups']), [1, 1, 1])
        self.assertTrue(any(g.get('untracked_unfingerprinted') for g in result['groups']))
        self.assertEqual(result['unstamped'], ['claude-code:four'])
        self.assertNotIn('baseline', result)
        self.assertTrue(all(g['basis'] == 'session_stamp' for g in result['groups']))

        unbound = self.diff('tool:obs', baseline=True)['baseline']
        self.assertEqual([(g['value'], g['reason'], g['sessions']) for g in unbound],
                         [('unknown', 'root_context_unrecorded', ['claude-code:four'])])
        origin(self.conn, 'default')
        result = self.diff('tool:obs', baseline=True)
        self.assertEqual([(g['basis'], g['sessions']) for g in result['baseline']],
                         [('host_baseline', ['claude-code:four'])])
        self.assertEqual(result['baseline'][0]['value'], json.loads(a))
        # The baseline never joins a stamped group with the same identity.
        admitted = {json.dumps(g['value'], sort_keys=True): g for g in result['groups']}
        self.assertEqual(admitted[a]['sessions'], ['claude-code:one'])
        self.assertEqual(result['unstamped'], ['claude-code:four'])

    def test_diff_from_reference_lists_differences(self):
        for file_id, sid in ((1, 'ref'), (2, 'same'), (3, 'other'), (4, 'bare')):
            self.claude(file_id, sid, start=10_000 * file_id, end=10_000 * file_id + 5_000)
        self.ledger(record('session_stamp', 10_500, key='claude-code:ref', tools=[('obs', checkout('a'))]),
                    record('session_stamp', 20_500, key='claude-code:same', tools=[('obs', checkout('a'))]),
                    record('session_stamp', 30_500, key='claude-code:other', tools=[('obs', checkout('b'))]))
        result = self.diff('tool:obs', ref='claude-code:ref')
        self.assertEqual(result['ref']['session'], 'claude-code:ref')
        self.assertEqual([d['session'] for d in result['differs']], ['claude-code:other'])
        self.assertEqual(result['same'], ['claude-code:same'])
        self.assertEqual([(n['session'], n['reason']) for n in result['not_comparable']],
                         [('claude-code:bare', 'unstamped')])
        add_turn(self.conn, 1, 'claude-code', 'ref', 'r1', 1, 10_100, model='m1')
        add_turn(self.conn, 2, 'claude-code', 'same', 'r2', 1, 20_100, model='m2')
        models = self.diff('model', ref='claude-code:ref')
        self.assertEqual([d['session'] for d in models['differs']], ['claude-code:same'])
        self.assertEqual(sorted(n['session'] for n in models['not_comparable']),
                         ['claude-code:bare', 'claude-code:other'])

    def test_skills_never_appear_in_tool_diff(self):
        self.claude(1, 's')
        self.ledger(record('session_stamp', 1_500, key='claude-code:s', tools=[('obs', checkout('a'))],
                           skills=['tasks']))
        result = self.diff('tool:tasks')
        self.assertEqual([(g['value'], g['reason'], g['sessions']) for g in result['groups']],
                         [('unknown', 'name_not_stamped', ['claude-code:s'])])
        skills = self.show('claude-code:s')['tools']['skills']
        self.assertEqual([(s['basis'], sorted(s['skills'])) for s in skills],
                         [('session_stamp', ['~/.agents/skills/tasks'])])
        components = environment.components(self.conn, None, None, env=self.env)
        self.assertIn('tool:obs', components)
        self.assertFalse(any('tasks' in c for c in components))


class Instructions(Fixture):
    def test_diff_instruction_groups_by_hash_sequence(self):
        for file_id, sid, deliveries in ((1, 'a', [parts('x'), parts('y')]), (2, 'b', [parts('x'), parts('y')]),
                                         (3, 'c', [parts('y'), parts('x')]), (4, 'd', [None]), (5, 'e', [])):
            self.claude(file_id, sid)
            add_turn(self.conn, file_id, 'claude-code', sid, f'r{file_id}', 1, 1100)
            for n, text_parts in enumerate(deliveries):
                piece(self.conn, file_id, sid, 10 + n, 'instructions', source=str(self.home / 'CLAUDE.md'),
                      response=f'r{file_id}', text_parts=text_parts)
        result = self.diff('instruction:instructions:~/CLAUDE.md')
        groups = [(g['value'], g['reason'], g['sessions']) for g in result['groups']]
        self.assertIn(([[sha('x')], [sha('y')]], None, ['claude-code:a', 'claude-code:b']), groups)
        self.assertIn(([[sha('y')], [sha('x')]], None, ['claude-code:c']), groups)
        self.assertIn(('unknown', 'not_backfilled', ['claude-code:d']), groups)
        self.assertIn(('not_observed', 'kind_absent', ['claude-code:e']), groups)
        self.assertEqual(len(groups), 4)
        self.assertIn('instruction:instructions:~/CLAUDE.md',
                      environment.components(self.conn, None, None, env=self.env))


class Declared(Fixture):
    """Each worked session holds its own task, so their windows never share one."""

    def setUp(self):
        super().setUp()
        completed(self.conn)

    def declare(self, at, *names, task_id=A):
        n = self.conn.execute('SELECT COALESCE(MAX(note_index), -1)+1 FROM task_events WHERE task_id = ?',
                              (task_id,)).fetchone()[0]
        add_event(self.conn, task_id, n, at, 'tools', None, state='declared', detail=json.dumps(sorted(names)))

    def worked(self, file_id, sid, *names):
        task_id = f'demo-0000{file_id:02x}'
        task(self.conn, task_id)
        worked_session(self.conn, file_id=file_id, sid=sid, spans=((0, 3 * HOUR),))
        window(self.conn, task_id, key=f'codex:{sid}')
        if names:
            self.declare(0, *names, task_id=task_id)

    def test_declared_diff_values(self):
        self.worked(1, 'stamped', 'jq')
        self.worked(2, 'unseen', 'jq')
        worked_session(self.conn, file_id=3, sid='idle', spans=((0, HOUR),))
        self.ledger(record('session_stamp', HOUR, key='codex:stamped', declared=[('jq', copy('a'))]),
                    record('session_stamp', HOUR, key='codex:idle', declared=[('jq', copy('a'))]))
        shown = self.show('codex:stamped')['declared']
        self.assertEqual((shown['outcome'], shown['class']), ('declared', 'claimed'))
        jq = shown['names']['jq']
        self.assertEqual(jq['status'], 'observed')
        self.assertEqual([(o['basis'], o['at_ms'], o['value']['sha256']) for o in jq['stamped']],
                         [('session_stamp', HOUR, 'a' * 64)])
        self.assertEqual((jq['host_baseline']['reason'], jq['host_baseline']['items']),
                         ('root_context_unrecorded', None))
        self.assertEqual(self.show('codex:unseen')['declared']['names']['jq']['status'], 'declared_unobserved')

        result = self.diff('declared:jq')
        groups = {g['sessions'][0]: g for g in result['groups']}
        key = resolver.identity_key(copy('a'))
        self.assertEqual(groups['codex:stamped']['value'], {'stamped': [key], 'baseline': None})
        self.assertEqual((groups['codex:unseen']['value'], groups['codex:unseen']['class']),
                         ('declared_unobserved', 'unknown'))
        self.assertEqual(groups['codex:idle']['value'], 'no_association')
        self.assertEqual(self.diff('declared:rg')['groups'][0]['value'], 'not_declared')
        self.assertEqual(self.diff('declared:rg')['groups'][0]['class'], 'claimed')

    def test_declared_stamped_vs_baseline_only_not_comparable(self):
        self.worked(1, 'ref', 'jq')
        self.worked(2, 'base', 'jq')
        self.ledger(record('session_stamp', HOUR, key='codex:ref', declared=[('jq', copy('a'))]),
                    record('host_sample', 2 * HOUR, declared=[('jq', copy('b'))]))
        # Indexed before obs recorded store origins, the baseline abstains: nothing was observed.
        unbound = self.diff('declared:jq', baseline=True)
        self.assertEqual(unbound['declared_unstamped'], [])
        self.assertEqual(sorted((g['value'], g['sessions'][0]) for g in unbound['groups']
                                if g['class'] == 'unknown'), [('declared_unobserved', 'codex:base')])
        self.assertEqual([(g['value'], g['reason'], g['sessions']) for g in unbound['baseline']],
                         [('unknown', 'root_context_unrecorded', ['codex:base'])])
        origin(self.conn, 'default')
        result = self.diff('declared:jq', ref='codex:ref', baseline=True)
        shown = self.show('codex:base')['declared']['names']['jq']
        grouped = self.diff('declared:jq', baseline=True)
        self.assertEqual(result['differs'], [])
        self.assertEqual([(n['session'], n['reason']) for n in result['not_comparable']],
                         [('codex:base', 'baseline_only')])
        self.assertEqual([o['basis'] for o in shown['host_baseline']['items']], ['host_baseline'])
        self.assertEqual((shown['stamped'], shown['status']), ([], 'observed'))
        self.assertEqual(grouped['declared_unstamped'], ['codex:base'])
        self.assertEqual([g['sessions'] for g in grouped['groups']], [['codex:ref']])
        b = resolver.identity_key(copy('b'))
        self.assertEqual([(g['value'], g['basis'], g['sessions']) for g in grouped['baseline']],
                         [([b], 'host_baseline', ['codex:base'])])

    def test_declared_unknown_wrapper_runtime_is_not_comparable(self):
        self.worked(1, 'ref', 'relay')
        self.worked(2, 'candidate', 'relay')
        wrapper = unconfigured_wrapper()
        self.ledger(record('session_stamp', HOUR, key='codex:ref', declared=[('relay', wrapper)]),
                    record('session_stamp', HOUR, key='codex:candidate', declared=[('relay', wrapper)]))
        grouped = self.diff('declared:relay')
        self.assertEqual([(g['class'], g['reason']) for g in grouped['groups']],
                         [('unknown', 'wrapper_runtime_not_configured')])
        compared = self.diff('declared:relay', ref='codex:ref')
        self.assertEqual(compared['same'], [])
        self.assertEqual(compared['differs'], [])
        self.assertEqual([(row['session'], row['reason']) for row in compared['not_comparable']],
                         [('codex:candidate', 'reference_wrapper_runtime_not_configured')])

    def test_declared_query_reads_only_observations_inside_slices(self):
        self.worked(1, 's', 'jq')
        self.ledger(record('host_sample', HOUR, declared=[('jq', copy('a'))]),
                    record('host_sample', 3 * HOUR, declared=[('jq', copy('b'))]))
        origin(self.conn, 'default')
        outside = self.conn.execute("SELECT offset FROM env_records WHERE observed_at_ms = ?",
                                    (3 * HOUR,)).fetchone()[0]
        queries = []
        self.conn.set_trace_callback(queries.append)
        try:
            result = self.diff('declared:jq', baseline=True)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(result['baseline'][0]['value'], [resolver.identity_key(copy('a'))])
        self.assertFalse(any(f'offset = {outside} ' in query for query in queries
                             if 'FROM env_entries' in query))

    def test_show_on_replay_index_keeps_harness_and_instructions(self):
        self.worked(1, 's', 'jq')
        self.conn.execute("UPDATE files SET read_path = '/archive/s.jsonl'")
        self.conn.execute('INSERT INTO index_runs VALUES (?, ?, 0)', (5 * HOUR, 5 * HOUR + 10))
        piece(self.conn, 1, 's', 10, 'base_instructions', source='session_meta', harness='codex',
              text_parts=parts('base'))
        shown = self.show('codex:s')
        self.assertEqual((shown['declared']['outcome'], shown['declared']['reason']),
                         ('association_unknown', 'activity_snapshot_unavailable'))
        self.assertEqual(shown['harness']['harness']['value'], 'codex')
        self.assertEqual(shown['instructions']['values']['base_instructions:session_meta']['value'],
                         [[sha('base')]])
        self.assertEqual(shown['tools']['host_baseline']['reason'], 'replayed')

    def test_show_on_partial_index_same(self):
        self.worked(1, 's', 'jq')
        # `obs index --harness codex` finishes its run incomplete.
        self.conn.execute('INSERT INTO index_runs VALUES (?, ?, 0)', (5 * HOUR, 5 * HOUR + 10))
        shown = self.show('codex:s')
        self.assertEqual((shown['declared']['outcome'], shown['declared']['reason']),
                         ('association_unknown', 'activity_snapshot_unavailable'))
        self.assertEqual(shown['harness']['harness']['value'], 'codex')
        self.assertEqual(shown['instructions']['reason'], None)


class Command(Fixture):
    def run_env(self, *argv):
        from obs import cli
        args = cli.build_parser().parse_args(['env', *argv, '--state-dir', str(self.state)])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = env_command.run(args, 'json', environ=self.env)
        return code, out.getvalue(), err.getvalue()

    def test_cli_show_diff_and_components(self):
        self.claude(1, 's')
        code, out, _ = self.run_env('show', 'claude-code:s')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['session']['session_id'], 's')
        code, out, _ = self.run_env('diff', 'harness', '--since', '1970-01-01', '--harness', 'claude-code')
        self.assertEqual((code, json.loads(out)['groups'][0]['value']), (0, 'claude-code'))
        code, out, _ = self.run_env('components')
        self.assertIn('harness', json.loads(out))
        code, _, err = self.run_env('show', 'claude-code:missing')
        self.assertEqual((code, json.loads(err)['error']['kind']), (1, 'not_indexed'))
        for result in (environment.render_show(environment.show(self.conn, 'claude-code:s', env=self.env)),
                       environment.render_diff(environment.diff(self.conn, 'harness', env=self.env)),
                       environment.render_components(['harness'])):
            self.assertIsInstance(result, str)


if __name__ == '__main__':
    unittest.main()
