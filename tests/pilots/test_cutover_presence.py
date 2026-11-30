"""Command observation controls using normalized frames only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.commands._index_cutover_worker import _presence_observer
from obs.decoder import DecoderError
from obs.decoder.index import IndexClient
from obs.harness.index import IndexAdapter
from support.harness_metadata import DECLARATIONS
from support.index_facts import frames, source


class PresenceCommandTests(unittest.TestCase):
    def producer(self, root):
        values = frames()
        revision = values[0]['decoder']['revision']
        package = root / '.cache/harness-evidence' / revision / 'harness_evidence'
        package.mkdir(parents=True)
        (package / 'REVISION').write_text(revision)
        (package / 'capabilities.json').write_text(json.dumps({
            'decoder_version': values[0]['decoder']['version']}))
        (package / '__init__.py').write_text('def revision(): return ' + repr(revision) + '\n')
        (package / 'frames.json').write_text(json.dumps(values))
        (package / 'index_events.py').write_text('''def applied(state, session, day, site, inputs):
    state.append((session, day, site, inputs))
    return 'forwarded'
''')
        (package / 'index_stream.py').write_text('''import json, time
from pathlib import Path
from . import index_events
def objects(request, envelope):
    if request['files'][0]['path'].endswith('/hang'):
        time.sleep(60)
    for value in json.loads(Path(__file__).with_name('frames.json').read_text()):
        value['request'] = request['id']
        if value['object'] == 'file_start':
            value['path'] = request['files'][0]['path']
        if value['object'] == 'coverage':
            state = []
            result = index_events.applied(state, 'control', '2026-11-11', 'usage', {'counter': True})
            assert result == 'forwarded' and state == [('control', '2026-11-11', 'usage', {'counter': True})]
        yield value
''')
        (package / '__main__.py').write_text('''import json, sys
from . import index_stream
for line in sys.stdin:
    for value in index_stream.objects(json.loads(line), ENVELOPE):
        print(json.dumps(value), flush=True)
'''.replace('ENVELOPE', repr({'decoder': values[0]['decoder']})))
        home = root / 'home'
        home.mkdir()
        env = {'PATH': os.defpath, 'HOME': str(home), 'XDG_CONFIG_HOME': str(home / 'config'),
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
        return env, revision

    def test_channels_bind_each_client_and_forward_stock_launch_ownership(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env, revision = self.producer(root)
            with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as launched:
                with _presence_observer(root) as observed:
                    with IndexClient(env, root, revision, roots=[], harnesses=('claude-code',)) as first, \
                         IndexClient(env, root, revision, roots=[], harnesses=('claude-code',), child_rss_out=root / 'rss') as second:
                        for client, logical in ((first, '/first'), (second, '/second'), (first, '/third')):
                            values = list(client.events({**source(), 'path': logical}))
                            self.assertEqual(values[0]['path'], logical)
                            self.assertEqual(observed.pop(client), {'path': logical, 'usage': [
                                {'session_id': 'control', 'day': '2026-11-11', 'inputs': {'counter': True}}]})
                            self.assertFalse(observed, 'another client inherited these facts')
                        self.assertEqual(launched.call_count, 2)
                        for call, client in zip(launched.call_args_list, (first, second)):
                            self.assertEqual(call.kwargs, dict(cwd=client.root, env=client.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=client._stderr, start_new_session=True))
                    self.assertIsNotNone(first.process.poll())
                    self.assertIsNotNone(second.process.poll())
            self.assertFalse(list(root.glob('.old-presence-*')))

    def test_presence_binds_the_request_the_client_sends_for_an_expected_harness(self):
        # IndexAdapter(..., harness=h).parse adds `harness` to its source; events strips it
        # from the wire file, so presence must bind the sent request, not the caller's dict.
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env, revision = self.producer(root)
            with _presence_observer(root) as observed, \
                 IndexClient(env, root, revision, roots=[], harnesses=('claude-code',)) as client:
                caller = {**source(), 'path': '/first'}
                adapter = IndexAdapter(client, caller, declaration=DECLARATIONS['claude-code'],
                                       harness='claude-code')
                list(adapter.parse([], {}))
                self.assertEqual(adapter.harness, 'claude-code')
                self.assertNotIn('harness', caller)
                self.assertEqual(observed.pop(client), {'path': '/first', 'usage': [
                    {'session_id': 'control', 'day': '2026-11-11', 'inputs': {'counter': True}}]})
            self.assertFalse(list(root.glob('.old-presence-*')))

    def test_timeout_reaps_observed_command_and_removes_channel(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            env, revision = self.producer(root)
            with self.assertRaisesRegex(DecoderError, 'timed out'):
                with _presence_observer(root) as observed, IndexClient(env, root, revision, roots=[], harnesses=('claude-code',)) as client:
                    client.timeout = 0.1
                    list(client.events({**source(), 'path': '/hang'}))
            self.assertIsNotNone(client.process.poll())
            self.assertFalse(observed)
            self.assertFalse(list(root.glob('.old-presence-*')))
