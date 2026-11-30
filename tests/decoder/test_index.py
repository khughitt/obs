"""Index framing and terminal validation on normalized decoded streams."""
from support.harness_metadata import DECLARATIONS
import unittest
from obs.decoder import DecoderError
from support.index_facts import frames, source, wire_client


class IndexTests(unittest.TestCase):
    def test_streams_current_file_without_held_output(self):
        client=wire_client([frames(),frames()])
        self.assertTrue(list(client.events(source())))
        self.assertIsInstance(client.checkpoint,dict)
        self.assertIsNone(client.restart)
        self.assertFalse(hasattr(client,'held'))
        self.assertTrue(list(client.events(source())))

    def test_protocol_rejects_bad_terminal_counts_duplicate_keys_and_typed_facts(self):
        for mode in ('count','request','schema','duplicate','typed','ref','compaction','interruption','fork','missing_fact','usage','origin','raw_path','checkpoint','boolcount','missing_end','missing_request'):
            values=frames()
            if mode=='count':values[-2]['count']+=1
            if mode=='request':values[-1]['files']=2
            if mode=='schema':values[1]['schema']='invalid'
            if mode=='duplicate':values.insert(2,values[1]);values[-2]['count']+=1
            if mode=='typed':values[1]['eligible']=1
            if mode=='compaction':values[1]['compaction']={'summary':1,'basis':'native','rule':'fixture'}
            if mode=='interruption':values[1]['interruption']={'user_marker':False,'system':'bad','basis':'native','rule':'fixture'}
            if mode=='fork':values[1]['fork_boundary']={'next_response':False,'copied_response':0,'basis':'native','rule':'fixture'}
            if mode=='ref':values[1]['ref']='wrong:source#L1'
            if mode=='missing_fact':values[1].pop('message')
            if mode=='usage':next(v for v in values if v.get('response'))['response']['usage']['input_uncached']='bad'
            if mode=='origin':values[1]['message']['origin']['unrecognized_tag']['joined']='bad'
            if mode=='raw_path':next(v for v in values if v.get('calls'))['calls'][0]['raw_path']=7
            if mode=='checkpoint':values[-2]['state']['digest']='bad'
            if mode=='boolcount':values[-2]['count']=True
            if mode=='missing_end':values.pop(-2)
            if mode=='missing_request':values.pop()
            with self.subTest(mode=mode),self.assertRaises(DecoderError):
                list(wire_client([values]).events(source()))

    def test_invalid_text_parts_rejected(self):
        part = {'sha256': 'a' * 64, 'utf8_bytes': 3}
        for valid in (None, [], [part, {'sha256': '0' * 64, 'utf8_bytes': 0}]):
            values = frames('native-tools.jsonl')
            next(v for v in values if v.get('injections'))['injections'][0]['text_parts'] = valid
            with self.subTest(valid=valid):
                self.assertTrue(list(wire_client([values]).events(source())))
        invalid = {'non-hex sha256': [{**part, 'sha256': 'g' * 64}],
                   'uppercase sha256': [{**part, 'sha256': 'A' * 64}],
                   'short sha256': [{**part, 'sha256': 'a' * 63}],
                   'negative utf8_bytes': [{**part, 'utf8_bytes': -1}],
                   'bool utf8_bytes': [{**part, 'utf8_bytes': True}],
                   'extra key': [{**part, 'text': 'x'}],
                   'not a list': part, 'missing': ...}
        for label, value in invalid.items():
            values = frames('native-tools.jsonl')
            piece = next(v for v in values if v.get('injections'))['injections'][0]
            if value is ...:
                piece.pop('text_parts')
            else:
                piece['text_parts'] = value
            with self.subTest(label), self.assertRaisesRegex(DecoderError, 'text_parts'):
                list(wire_client([values]).events(source()))

    def test_factory_keeps_two_completed_files_before_late_protocol_fault(self):
        import tempfile
        from pathlib import Path
        from obs.harness.index import IndexAdapter
        from obs.index import db
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            paths = [root/label for label in ('current', 'first', 'second')]
            for path in paths:
                path.write_text('opaque ' * 2000 + '\npartial')
            conn = db.open_index(root/'state')
            self.addCleanup(conn.close)
            bad = frames()
            bad[-2]['count'] += 1
            client = wire_client([frames(), frames(), frames(), bad])
            bound = []
            def factory(span):
                bound.append(span)
                return IndexAdapter(client, span, declaration=DECLARATIONS['claude-code'])
            db.index_file(conn, 'claude-code', paths[0], None, 1, adapter_factory=factory)
            current = conn.execute('SELECT * FROM files').fetchall()[0]
            for path in paths[1:]:
                result = db.index_file(conn, 'claude-code', path, None, 2, adapter_factory=factory)
                self.assertTrue(result['partial_tail'])
            before = conn.execute('SELECT * FROM files ORDER BY path').fetchall()
            before_rows = conn.execute('SELECT * FROM turns ORDER BY file_id').fetchall()
            with self.assertRaises(DecoderError):
                db.index_file(conn, 'claude-code', paths[0], None, 3, full=True,
                              adapter_factory=factory)
            self.assertEqual(conn.execute('SELECT * FROM files ORDER BY path').fetchall(), before)
            self.assertEqual(conn.execute('SELECT * FROM turns ORDER BY file_id').fetchall(), before_rows)
            self.assertEqual(conn.execute('SELECT * FROM files WHERE path=?', (str(paths[0]),)).fetchone(), current)
            self.assertEqual(len(bound), 4)
            self.assertEqual([item['path'] for item in bound], [str(path) for path in [*paths, paths[0]]])


# A per-read timeout for a request the fixture child never answers in time: long enough for
# the child to start and write its pid file under heavy host load (a 0.1 s one failed at load
# ~30), short enough to keep each timeout test about two seconds.
SLOW_START_TIMEOUT=2.0


class ProcessTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.home=self.root/'home';self.home.mkdir()

    def env(self,**extra):
        import os
        return {'PATH':os.environ['PATH'],'HOME':str(self.home),
                'XDG_CONFIG_HOME':str(self.home/'config'), 'XDG_STATE_HOME':str(self.home/'state'),
                'GIT_CONFIG_GLOBAL':'/dev/null', 'GIT_CONFIG_NOSYSTEM':'1', **extra}

    def git(self,repo,*args):
        import subprocess
        env=self.env(GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_NOSYSTEM='1',
                     GIT_AUTHOR_NAME='Fixture',GIT_AUTHOR_EMAIL='fixture@example.invalid',
                     GIT_COMMITTER_NAME='Fixture',GIT_COMMITTER_EMAIL='fixture@example.invalid')
        return subprocess.run(['git','-C',str(repo),*args],env=env,capture_output=True,text=True,check=True).stdout.strip()

    def producer(self,mode='normal',values=None):
        import json
        from pathlib import Path
        repo=self.root/'repo';repo.mkdir();self.git(repo,'init','-q')
        self.assertEqual(Path(self.git(repo,'rev-parse','--show-toplevel')),repo)
        self.assertTrue(Path(self.git(repo,'rev-parse','--absolute-git-dir')).is_relative_to(repo))
        package=repo/'tools/harness_evidence';package.mkdir(parents=True)
        (package/'__init__.py').write_text('')
        (package/'capabilities.json').write_text(json.dumps({'decoder_version':(frames() if values is None else values)[0]['decoder']['version']}))
        code='''import json,os,sys,time
from pathlib import Path
REV=Path(__file__).with_name('REVISION').read_text().strip()
MODE=MODE_VALUE
PIDFILE=PIDFILE_VALUE
DATA=DATA_VALUE
Path(PIDFILE).write_text(json.dumps({'pid':os.getpid(),'pgid':os.getpgrp(),'locale':os.environ.get('LC_ALL')}))
def revise(value):
    if isinstance(value,dict):
        return {k:REV if k=='revision' else revise(v) for k,v in value.items()}
    return [revise(v) for v in value] if isinstance(value,list) else value
for line in sys.stdin:
    request=json.loads(line)
    if MODE in ('partial-eof','partial-timeout'):
        sys.stdout.write('{"object":');sys.stdout.flush()
        if MODE=='partial-eof':break
        time.sleep(60)
    if MODE=='timeout':time.sleep(60)
    for item in revise(json.loads(DATA)):
        if MODE=='trickle':time.sleep(.3)
        item['request']=request['id']
        if item.get('object')=='file_start':item['path']=request['files'][0]['path']
        if MODE=='nonzero' and item['object']=='request_end':sys.exit(7)
        if MODE=='nonreading' and item.get('object')=='file_end':
            item['state']['index']['padding']='x'*(1024*1024)
            item['offset']=item['state']['next_offset']=request['files'][0]['size']
        encoded=json.dumps(item)
        if MODE=='duplicate-proof' and request['id']==3 and item.get('object')=='index_event' and item['line']>1:
            encoded=encoded.replace('"provenance": {','"provenance": {}, "provenance": {',1)
        print(encoded,flush=True)
    if MODE=='nonreading' and request['id']==2:time.sleep(60)
'''
        code=code.replace('MODE_VALUE',repr(mode)).replace('PIDFILE_VALUE',repr(str(self.root/'pid.json'))).replace('DATA_VALUE',repr(json.dumps(frames() if values is None else values)))
        (package/'__main__.py').write_text(code)
        (package/'index_stream.py').write_text('import json\nDATA='+repr(json.dumps(frames() if values is None else values))+'''\ndef objects(request,envelope):
    values=json.loads(DATA)
    for value in values:
        value['decoder']=dict(envelope['decoder'])
        value['request']=request['id']
        if value.get('object')=='file_start':value['path']=request['files'][0]['path']
        yield value
''')
        self.git(repo,'add','.');self.git(repo,'commit','-qm','test: normalized producer')
        commit=self.git(repo,'rev-parse','HEAD')
        checkout=self.root/'checkout';checkout.mkdir()
        (checkout/'harness-evidence.toml').write_text('commit = "5724cc3f3a869fe81ddac00bbee882c2cc65edc6"\n')
        return repo,checkout,commit

    def test_header_response_is_complete_and_source_bound(self):
        import copy, json, subprocess
        from unittest.mock import patch
        from support.index_facts import ROOT
        from obs import decoder
        values = json.loads((ROOT/'tests/fixtures/harness-evidence/header.json').read_text())
        repo, checkout, commit = self.producer(values=values)
        (checkout/'harness-evidence.toml').write_text(f'commit = "{commit}"\n')
        sources = [{"path": row["path"], "size": 100,
                    "identity": {"device": 1, "inode": 2}} for row in values[:-1]]
        roots = [{"harness": "claude-code", "path": "/synthetic/projects", "home": "declared-home"}]
        rows = decoder.header(self.env(OBS_HQ_GIT=str(repo)), checkout, sources, roots=roots, harnesses=('claude-code', 'codex'))
        self.assertEqual([row["status"] for row in rows], ["ok", "unreadable"])
        self.assertEqual(rows[0]["header"]["cwd"], ["finite", 1])
        self.assertEqual(rows[1]["error"]["type"], "PermissionError")
        with self.assertRaises(DecoderError):
            decoder.header(self.env(), checkout, sources,
                           roots=[{"harness":"claude-code", "path":"/synthetic/projects"}], harnesses=('claude-code', 'codex'))
        for mode in ("missing", "duplicate", "order", "path", "request", "count", "schema",
                     "revision", "version", "proof_revision", "proof_ref", "offset", "line",
                     "sha256", "error", "header", "extra", "nonfinite", "json"):
            changed = copy.deepcopy(rows + [{**rows[0], "object": "request_end", "files": 2}])
            terminal = {key: changed[-1][key] for key in ("schema", "decoder", "request", "object", "files")}
            changed[-1] = terminal
            if mode == "missing": changed.pop(1)
            if mode == "duplicate": changed[1] = changed[0]
            if mode == "order": changed[:2] = changed[1::-1]
            if mode == "path": changed[0]["path"] = "/wrong"
            if mode == "request": changed[-1]["request"] = True
            if mode == "count": changed[-1]["files"] = True
            if mode == "schema": changed[0]["schema"] = "unknown"
            if mode == "revision": changed[0]["decoder"]["revision"] = "f"*40
            if mode == "version": changed[0]["decoder"]["version"] = "wrong"
            if mode == "proof_revision": changed[0]["provenance"]["cwd"]["revision"] = "f"*40
            if mode == "proof_ref": changed[0]["provenance"]["cwd"]["ref"] = "declared-home:projects/P/b#L1"
            if mode == "offset": changed[0]["provenance"]["cwd"]["offset"] = 100
            if mode == "line": changed[0]["provenance"]["cwd"]["line"] = 0
            if mode == "sha256": changed[0]["provenance"]["cwd"]["sha256"] = "bad"
            if mode == "error": changed[1]["error"] = None
            if mode == "header": changed[0]["header"]["start_ms"] = True
            if mode == "extra": changed.append(terminal)
            if mode == "nonfinite": changed[0]["header"]["cwd"] = float("inf")
            output = "\n".join(json.dumps(value) for value in changed) + "\n"
            if mode == "json": output = output.replace('"status": "ok"', '"status": "ok", "status": "ok"')
            with self.subTest(mode=mode), patch('obs.decoder.subprocess.run', return_value=subprocess.CompletedProcess([], 0, output, "")):
                with self.assertRaises(DecoderError):
                    decoder.header(self.env(), checkout, sources, roots=roots, harnesses=('claude-code', 'codex'))

    def test_producer_defaults_and_explicit_obs_index_selection(self):
        import json
        from obs import decoder
        from obs.harness import stores
        from support.index_facts import ROOT

        agy = (self.home/'.gemini'/'antigravity-cli'/'brain'/
               '00000000-0000-4000-8000-000000000001'/
               '.system_generated'/'logs'/'transcript_full.jsonl')
        agy.parent.mkdir(parents=True)
        agy.write_text('{}\n')
        claude = self.home/'.claude'/'projects'/'P'/'session.jsonl'
        claude.parent.mkdir(parents=True)
        claude.write_text('{}\n')
        env = self.env()
        artifact = decoder.resolve(env, ROOT) / 'harness_evidence/capabilities.json'
        published = json.loads(artifact.read_text())['harnesses']
        self.assertEqual(set(published), {'claude-code', 'codex', 'agy', 'pi'})
        rows = decoder.discover(env, ROOT, home=self.home, harnesses=tuple(published))
        self.assertCountEqual([(row['harness'], row['path']) for row in rows if row['object'] == 'root'],
                              [(harness, str(self.home / path)) for harness, declaration in published.items()
                               for path in declaration['discovery']['default_roots']])
        self.assertEqual(sorted((row['harness'], row['path']) for row in rows if row['object'] == 'file'),
                         [('agy', str(agy)), ('claude-code', str(claude))])
        with self.assertRaisesRegex(DecoderError, 'unsupported discovery harness'):
            decoder.discover(env, ROOT, home=self.home, harnesses=stores.HARNESSES)
        index_rows = stores.discover(env, ROOT, harnesses=stores.INDEX_HARNESSES)
        self.assertEqual({row['harness'] for row in index_rows if row['object'] == 'root'},
                         {'claude-code', 'codex', 'agy', 'pi'})

    def test_pinned_reader_discovery_and_header_use_declared_version(self):
        import json
        import shutil
        from support.index_facts import ROOT
        from obs import decoder
        store = self.root/'.claude/projects'
        path = store/'P/session.jsonl'
        path.parent.mkdir(parents=True)
        original = ROOT/'tests/fixtures/session-logs/home/.claude/projects/-w-alpha/c0000000-0000-4000-8000-00000000000a.jsonl'
        shutil.copyfile(original, path)
        info = path.stat()
        entry = {'path':str(path), 'size':info.st_size,
                 'identity':{'device':info.st_dev, 'inode':info.st_ino}}
        roots = [{'harness':'claude-code', 'path':str(store)}]
        env = self.env()
        artifact = decoder.resolve(env, ROOT) / 'harness_evidence/capabilities.json'
        identity = {'revision': decoder.pinned_revision(ROOT),
                    'version': json.loads(artifact.read_text())['decoder_version']}
        listing = decoder.discover(env, ROOT, roots=roots, harnesses=('claude-code', 'codex', 'agy', 'unknown'))
        self.assertEqual([row['path'] for row in listing if row['object']=='file'], [str(path)])
        self.assertEqual(listing[-1]['decoder'], identity)
        with decoder.Client(env, ROOT, harnesses=('claude-code', 'codex')) as client:
            output = client.request([{key:entry[key] for key in ('path','size')}], roots=roots)[0]
        self.assertEqual(output.status, 'ok')
        self.assertTrue(output.objects['session']['header'])
        declared_roots = [row for row in listing if row['object']=='root']
        rows = decoder.header(env, ROOT, [entry], roots=declared_roots, harnesses=('claude-code', 'codex'))
        self.assertEqual(rows[0]['header']['cwd'], '/w/alpha')
        self.assertEqual(rows[0]['decoder'], identity)
        self.assertEqual(rows[0]['status'], 'ok')
        # Archive reads keep the logical source/ref while binding physical bytes.
        archive = self.root/'archive'
        path.rename(archive)
        entry['read_path'] = str(archive)
        self.assertEqual(decoder.header(env, ROOT, [entry], roots=declared_roots, harnesses=('claude-code', 'codex')), rows)
        for changed in ({**entry, 'identity':{'device':0,'inode':0}},
                        {**entry, 'size':info.st_size+1}):
            with self.subTest(changed=changed), self.assertRaises(DecoderError):
                decoder.header(env, ROOT, [changed], roots=declared_roots, harnesses=('claude-code', 'codex'))
        archive.unlink()
        failed = decoder.header(env, ROOT, [entry], roots=declared_roots, harnesses=('claude-code', 'codex'))
        self.assertEqual(failed[0]['status'], 'vanished')
        self.assertEqual(failed[0]['error']['type'], 'FileNotFoundError')

    def cached_artifact(self, name, artifact):
        import json

        checkout = self.root / name
        revision = 'a' * 40
        package = checkout / '.cache/harness-evidence' / revision / 'harness_evidence'
        package.mkdir(parents=True)
        (checkout / 'harness-evidence.toml').write_text(f'commit = "{revision}"\n')
        (package / 'REVISION').write_text(revision + '\n')
        (package / '__init__.py').touch()
        (package / '__main__.py').touch()
        (package / 'capabilities.json').write_text(json.dumps(artifact))
        return checkout

    def test_discovery_defaults_returns_only_requested_harnesses_in_order(self):
        from obs import decoder

        checkout = self.cached_artifact('selected', {
            'schema': 'harness-evidence/1', 'decoder_version': '23',
            'harnesses': {
                'claude-code': {'discovery': {'default_roots': ['.claude/projects']}},
                'codex': {'discovery': {'default_roots': ['.codex/sessions', '.codex/archived_sessions']}},
                'pi': {},
            },
        })
        result = decoder.discovery_defaults(self.env(), checkout, harnesses=('codex', 'claude-code'))
        self.assertEqual(list(result.items()), [
            ('codex', ('.codex/sessions', '.codex/archived_sessions')),
            ('claude-code', ('.claude/projects',)),
        ])

    def test_discovery_defaults_refuses_invalid_pinned_declarations(self):
        from obs import decoder

        valid = {'schema': 'harness-evidence/1', 'decoder_version': '23',
                 'harnesses': {'codex': {'discovery': {'default_roots': ['.codex/sessions']}}}}
        cases = [
            ({**valid, 'schema': 'harness-evidence/2'}, 'unknown schema'),
            ({**valid, 'decoder_version': 23}, 'invalid decoder capability version'),
            ({**valid, 'decoder_version': ''}, 'invalid decoder capability version'),
            ({**valid, 'harnesses': {}}, 'invalid declared roots for codex'),
            ({**valid, 'harnesses': {'codex': {}}}, 'invalid declared roots for codex'),
        ]
        for roots in ('sessions', [], [''], [7], ['/sessions'], ['.codex/../sessions'], ['sess\0ions']):
            cases.append(({**valid, 'harnesses': {'codex': {'discovery': {'default_roots': roots}}}},
                          'invalid declared roots for codex'))
        for case, (artifact, error) in enumerate(cases):
            with self.subTest(artifact=artifact), self.assertRaisesRegex(DecoderError, error):
                checkout = self.cached_artifact(f'invalid-{case}', artifact)
                decoder.discovery_defaults(self.env(), checkout, harnesses=('codex',))

    def test_resolve_revision_preserves_default_pin_and_fails_closed(self):
        from obs import decoder
        repo,checkout,commit=self.producer()
        env=self.env(OBS_HQ_GIT=str(repo))
        self.assertEqual(decoder.pinned_revision(checkout),'5724cc3f3a869fe81ddac00bbee882c2cc65edc6')
        resolved=decoder.resolve_revision(env,checkout,commit)
        self.assertEqual(resolved.name,commit)
        self.assertEqual(decoder.pinned_revision(checkout),'5724cc3f3a869fe81ddac00bbee882c2cc65edc6')
        for rev in ('HEAD','f'*40):
            with self.assertRaises(DecoderError):decoder.resolve_revision(env,checkout,rev)
        (resolved/'harness_evidence/REVISION').write_text('bad')
        with self.assertRaises(DecoderError):decoder.resolve_revision(env,checkout,commit)

    def test_decoder_rss_wrapper_status_locale_and_reaping(self):
        import json,os
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer()
        rss=self.root/'rss.txt'
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[],child_rss_out=rss, harnesses=('claude-code', 'codex')) as client:
            self.assertTrue(list(client.events(source())))
            first_pid=client.process.pid
            self.assertTrue(list(client.events(source())))
            self.assertEqual(client.process.pid,first_pid)
            child=json.loads((self.root/'pid.json').read_text())
            self.assertEqual(child['locale'],'C')
            self.assertEqual(child['pgid'],client.pgid)
            self.assertNotEqual(client.pgid,os.getpgrp())
            pid=client.process.pid
        self.assertEqual(client.process.returncode,0)
        self.assertGreater(client.child_rss_kib,0)
        for ended in (pid,child['pid']):
            with self.assertRaises(ProcessLookupError):os.kill(ended,0)
        self.assertEqual(os.getpgrp(),os.getpgid(0))

    def test_nonzero_exit_has_no_checkpoint_and_is_reaped(self):
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer('nonzero')
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[], harnesses=('claude-code', 'codex')) as client:
            with self.assertRaises(DecoderError):list(client.events(source()))
            self.assertIsNone(client.checkpoint)
        self.assertIsNotNone(client.process.returncode)

    def test_timeout_group_isolated_from_caller(self):
        import json,os
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer('timeout')
        caller=os.getpgrp()
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[],child_rss_out=self.root/'rss', harnesses=('claude-code', 'codex')) as client:
            client.timeout=SLOW_START_TIMEOUT
            with self.assertRaisesRegex(DecoderError,'timed out'):list(client.events(source()))
            child=json.loads((self.root/'pid.json').read_text())
            self.assertNotEqual(child['pgid'],caller)
        self.assertEqual(os.getpgrp(),caller)
        with self.assertRaises(ProcessLookupError):os.kill(child['pid'],0)


    def test_decoder_whole_request_deadline(self):
        # Each object arrives 0.3 s apart, well inside the per-read timeout, so only the
        # whole-request `until` can end the request before its seven objects (2.1 s) finish.
        import os,time
        from obs.decoder.index import DeadlineExceeded, IndexClient
        repo,checkout,commit=self.producer('trickle')
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[], harnesses=('claude-code', 'codex')) as client:
            client.timeout=1.0
            start=time.monotonic()
            until=start+1.0
            with self.assertRaises(DeadlineExceeded):list(client.events(source(),until=until))
            raised=time.monotonic()
            self.assertGreaterEqual(raised,until)
            self.assertLessEqual(raised-start,1.0+0.3)
            self.assertIsNone(client.checkpoint)
            self.assertIsNone(client.restart)
            self.assertIsNotNone(client.process.returncode)
            with self.assertRaisesRegex(DecoderError,'closed or failed'):list(client.events(source()))
            pid=client.process.pid
        with self.assertRaises(ProcessLookupError):os.kill(pid,0)

    def test_decoder_until_none_unchanged(self):
        import time
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer()
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[], harnesses=('claude-code', 'codex')) as client:
            plain=[dict(value) for value in client.events(source())]
            plain_state=(client.checkpoint,client.restart)
            explicit=[dict(value) for value in client.events(source(),until=None)]
            self.assertEqual((client.checkpoint,client.restart),plain_state)
            ahead=[dict(value) for value in client.events(source(),until=time.monotonic()+60)]
            self.assertEqual((client.checkpoint,client.restart),plain_state)
        strip=lambda values:[{k:v for k,v in value.items() if k!='request'} for value in values]
        self.assertEqual(strip(explicit),strip(plain))
        self.assertEqual(strip(ahead),strip(plain))
        self.assertIsNotNone(plain_state[0])

    def test_import_route_refuses_until(self):
        import time
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer()
        with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[],route='import', harnesses=('claude-code', 'codex')) as client:
            with self.assertRaisesRegex(DecoderError,'until'):
                list(client.events(source(),until=time.monotonic()+60))

    def _nonreading_request_timeout(self, wrapped):
        import json,os,signal,subprocess,sys,time
        from pathlib import Path
        from support.index_facts import ROOT
        repo,checkout,commit=self.producer('nonreading')
        driver=self.root/'driver.py'
        driver.write_text('''import fcntl,json,os,sys,time
from pathlib import Path
sys.path[:0]=[sys.argv[1]+'/src',sys.argv[1]+'/tests']
from support.harness_metadata import DECLARATIONS
from obs.decoder import DecoderError
from obs.decoder.index import IndexClient
from obs.index import db
from obs.harness.index import IndexAdapter
root=Path(sys.argv[2]);wrapped=sys.argv[5]=='yes'
first=root/'earlier';current=root/'current'
first.write_text('a'*10000+'\\n');current.write_text('b'*10000+'\\n')
conn=db.open_index(root/'state')
def adapter(client,path):
    info=path.stat()
    return IndexAdapter(client,{'path':str(path),'size':info.st_size,'identity':{'device':info.st_dev,'inode':info.st_ino}}, declaration=DECLARATIONS['claude-code'])
try:
    with IndexClient(os.environ,Path(sys.argv[3]),sys.argv[4],roots=[],harnesses=('claude-code',),child_rss_out=root/'rss' if wrapped else None) as client:
        db.index_file(conn,'claude-code',current,adapter(client,current),0)
        db.index_file(conn,'claude-code',first,adapter(client,first),0)
        before=conn.execute('select * from files order by path').fetchall()
        before_turns=conn.execute('select * from turns order by file_id').fetchall()
        saved=json.loads(conn.execute('select parser_state from files where path=?',(str(current),)).fetchone()[0])
        assert len(saved['decoder']['index']['padding'])==1024*1024
        assert saved['decoder']['next_offset']==current.stat().st_size
        capacity=fcntl.fcntl(client.process.stdin.fileno(),fcntl.F_GETPIPE_SZ)
        checkpoint_bytes=len(json.dumps(saved['decoder']).encode())
        assert checkpoint_bytes>capacity
        with current.open('a') as handle:handle.write('append\\n')
        client.timeout=.2
        start=time.monotonic();failed=False
        try:db.index_file(conn,'claude-code',current,adapter(client,current),1)
        except DecoderError as error:
            assert 'request timed out' in str(error),str(error)
            failed=True
        elapsed=time.monotonic()-start
        assert failed and elapsed<2,elapsed
        assert conn.execute('select * from files order by path').fetchall()==before
        assert conn.execute('select * from turns order by file_id').fetchall()==before_turns
        child=json.loads((root/'pid.json').read_text())
        assert child['pgid']==client.pgid and client.pgid!=os.getpgrp()
        wrapper_pid=client.process.pid
    assert client.process.returncode is not None
    for pid in (wrapper_pid,child['pid']):
        try:os.kill(pid,0)
        except ProcessLookupError:pass
        else:raise AssertionError('decoder/wrapper survivor '+str(pid))
    print(json.dumps({'elapsed':elapsed,'checkpoint_bytes':checkpoint_bytes,'pipe_capacity':capacity,'caller_pgid':os.getpgrp(),'decoder_pgid':child['pgid'],'rollback':True,'earlier_complete':True,'reaped':True}))
finally:conn.close()
''')
        caller=os.getpgrp()
        try:
            done=subprocess.run([sys.executable,'-I',str(driver),str(ROOT),str(self.root),str(checkout),commit,'yes' if wrapped else 'no'],
                                env=self.env(OBS_HQ_GIT=str(repo)),cwd=self.root,capture_output=True,text=True,
                                timeout=5,start_new_session=True)
            self.assertEqual(done.returncode,0,done.stdout+done.stderr)
            result=json.loads(done.stdout)
            self.assertLess(result['elapsed'],2)
            self.assertTrue(result['rollback'] and result['earlier_complete'] and result['reaped'])
            self.assertNotEqual(result['caller_pgid'],result['decoder_pgid'])
            print(json.dumps({'nonreading_request':{'wrapped':wrapped,**result}}))
        except subprocess.TimeoutExpired:
            self.fail('Outer5s guard expired: blocked stdin bypassed the0.2s decoder request deadline')
        finally:
            # The RED guard can kill its outer Python before IndexClient unwinds.
            # Only the recorded decoder's distinct owned group may remain for this cleanup.
            pidfile=self.root/'pid.json'
            if pidfile.exists():
                child=json.loads(pidfile.read_text());pgid=child['pgid']
                self.assertNotEqual(pgid,caller)
                def alive(pid):
                    try:os.kill(pid,0)
                    except ProcessLookupError:return False
                    return True
                if alive(child['pid']):
                    try:
                        if os.getpgid(child['pid'])==pgid:os.kill(child['pid'],signal.SIGTERM)
                    except ProcessLookupError:pass
                deadline=time.monotonic()+1
                while (alive(child['pid']) or alive(pgid)) and time.monotonic()<deadline:time.sleep(.01)
                if alive(child['pid']) or alive(pgid):
                    try:os.killpg(pgid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    deadline=time.monotonic()+1
                    while (alive(child['pid']) or alive(pgid)) and time.monotonic()<deadline:time.sleep(.01)
                self.assertFalse(alive(child['pid']) or alive(pgid),'RED/timeout cleanup left a survivor')
            self.assertEqual(os.getpgrp(),caller)

    def test_nonreading_child_large_checkpoint_has_bounded_stdin_and_rollback(self):
        self._nonreading_request_timeout(False)

    def test_nonreading_time_wrapper_large_checkpoint_has_bounded_stdin_and_rollback(self):
        self._nonreading_request_timeout(True)

    def test_partial_frame_eof_and_timeout_fail_permanently_and_reap(self):
        import os
        from obs.decoder.index import IndexClient
        for mode in ('partial-eof','partial-timeout'):
            with self.subTest(mode=mode):
                repo,checkout,commit=self.producer(mode)
                with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[], harnesses=('claude-code', 'codex')) as client:
                    client.timeout=SLOW_START_TIMEOUT
                    expected='ended before terminal' if mode=='partial-eof' else 'response timed out'
                    with self.assertRaisesRegex(DecoderError,expected):list(client.events(source()))
                    self.assertIsNone(client.checkpoint)
                    with self.assertRaisesRegex(DecoderError,'closed or failed'):list(client.events(source()))
                    pid=client.process.pid
                self.assertIsNotNone(client.process.returncode)
                with self.assertRaises(ProcessLookupError):os.kill(pid,0)
                # Each producer has its own isolated fixture repository.
                import shutil
                shutil.rmtree(repo)
                shutil.rmtree(checkout)


    def test_codex_metadata_commits_after_both_terminals_on_both_routes(self):
        from obs.decoder.index import IndexClient
        from support.codex_index_facts import frames as codex_frames
        values = codex_frames()
        repo, checkout, commit = self.producer(values=values)
        for route in ('command','import'):
            with self.subTest(route=route), IndexClient(self.env(OBS_HQ_GIT=str(repo)), checkout,
                                                       commit, roots=[], route=route,
                                                       harnesses=('claude-code', 'codex')) as client:
                events = client.events(source())
                for _ in events:
                    self.assertIsNone(client.metadata)
                self.assertEqual(client.metadata, values[-2]['metadata'])
                self.assertTrue(client.checkpoint)

    def test_pinned_codex_command_and_import_preserve_real_offsets_and_metadata(self):
        import json
        from obs.decoder import pinned_revision
        from obs.decoder.index import IndexClient
        from obs.harness.index import IndexAdapter
        from obs.evidence import coverage
        from support.codex_records import META, CTX, USER, CALL, OUT, ASSIST, count
        from harness.test_codex_mapping import unlabelled
        from support.index_facts import ROOT
        path = self.root/'session.jsonl'
        path.write_text(''.join([META, CTX, USER, CALL, OUT, ASSIST, count(100)]))
        position, lines = 0, []
        for raw in path.read_text().splitlines(keepends=True):
            lines.append((position, raw))
            position += len(raw.encode())
        expected = json.loads((ROOT / 'tests/fixtures/codex-byte-offset-rows.json').read_text())
        roots = [{'harness':'codex','path':str(self.root)}]
        info = path.stat()
        entry = {'path':str(path),'size':info.st_size,
                 'identity':{'device':info.st_dev,'inode':info.st_ino}}
        for route in ('command','import'):
            with self.subTest(route=route), IndexClient(self.env(), ROOT, pinned_revision(ROOT),
                                                       roots=roots, route=route,
                                                       harnesses=('claude-code', 'codex')) as client:
                adapter = IndexAdapter(client, entry, declaration=DECLARATIONS['codex']); consumer = {}
                actual = list(adapter.parse(lines, consumer))
                self.assertEqual([unlabelled(row) for row in actual], expected['rows'])
                self.assertEqual(adapter.session_rows(consumer), expected['sessions'])
                self.assertEqual(list(coverage.rows(consumer)), expected['coverage'])
                for key in ('identity','usage_source','run_diagnostics','command_diagnostics'):
                    self.assertEqual(consumer.get(key), expected['state'][key])


class PresenceTests(unittest.TestCase):
    def test_storage_presence_flags_are_required_exact_booleans(self):
        for change in ('missing','missing_output','missing_thinking','integer','null','extra'):
            values=frames('task2-usage-storage.jsonl')
            response=next(value['response'] for value in values if value.get('response'))
            if change=='missing':response.pop('usage_present')
            elif change=='missing_output':response['usage_present'].pop('output')
            elif change=='missing_thinking':response['usage_present'].pop('thinking')
            elif change=='integer':response['usage_present']['output']=1
            elif change=='null':response['usage_present']['thinking']=None
            else:response['usage_present']['unexpected']=False
            with self.subTest(change=change),self.assertRaises(DecoderError):
                list(wire_client([values]).events(source()))


class ProofTests(unittest.TestCase):
    setUp=ProcessTests.setUp
    env=ProcessTests.env
    git=ProcessTests.git
    producer=ProcessTests.producer
    def expected(self):
        import json
        from support.index_facts import ROOT
        return json.loads((ROOT/'tests/fixtures/harness-evidence/index/provenance.json').read_text())['proofs']

    def proof_changes(self, values):
        events=[e for e in values if e['object']=='index_event']
        field=next(iter(values[0]['provenance_defaults']))
        notice=next(k for k,v in values[0]['provenance_defaults'].items() if 'source' in v)
        events[0]['provenance'].update({field:{'ref':'arbitrary:earlier#L1','source':'added',
            'basis':'heuristic','rule':'changed-rule','native_paths':['new','whole'],
            'coverage_keys':['replaced']},notice:{'source':'replacement','ref':'arbitrary:file'}})
        expected=self.expected()
        expected[events[0]['key']][field].update(events[0]['provenance'][field])
        expected[events[0]['key']][notice].update(events[0]['provenance'][notice])
        return expected,field,notice

    def test_index_defaults_expand_exact_full_provenance(self):
        from obs.decoder import index
        self.assertTrue(callable(getattr(index,'expand_provenance',None)), 'explicit expansion helper missing')
        values=frames();expected,field,notice=self.proof_changes(values)
        repo,checkout,commit=self.producer(values=values)
        for route in ('command','import'):
            with self.subTest(route=route),index.IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[],route=route, harnesses=('claude-code', 'codex')) as client:
                yielded=list(client.events(source()))
                defaults=yielded[0]['provenance_defaults']
                for event in yielded:
                    if event['object']!='index_event':continue
                    want={k:{**v,'revision':commit} for k,v in expected[event['key']].items()}
                    self.assertEqual(index.expand_provenance(event,defaults),want)
                    if event['key']!=values[1]['key']:
                        self.assertNotIn('source',index.expand_provenance(event,defaults)[field])
                        self.assertIn('source',index.expand_provenance(event,defaults)[notice])

    def test_returned_header_and_proof_mutations_cannot_change_later_events(self):
        from obs.decoder import index
        self.assertTrue(callable(getattr(index,'expand_provenance',None)), 'explicit expansion helper missing')
        for route in ('command','import'):
            values=frames();expected,field,notice=self.proof_changes(values)
            # Command JSON and in-process producers use the same validation boundary.
            second_values=frames()
            for item in second_values:item['decoder']={'revision':'a'*40,'version':'other'}
            second_values[0]['provenance_defaults'][field]['rule']='file-two'
            second_values[0]['provenance_defaults'][notice].pop('source')
            client=wire_client([values,second_values]);client.route=route
            if route=='import':
                responses=[values,second_values]
                def objects(request):
                    for value in responses.pop(0):
                        value['request']=request['id']
                        if value['object']=='file_start':value['path']=request['files'][0]['path']
                        yield value
                client._objects=objects
            iterator=client.events(source());header=next(iterator);defaults=header['provenance_defaults']
            with self.assertRaises(TypeError):defaults[field]['basis']='changed'
            with self.assertRaises(TypeError):defaults[field]['native_paths'][0]='changed'
            header['provenance_defaults']={};header['replaces']={'from_line':9999}
            header['place']={}
            with self.assertRaises(TypeError):header['decoder']['revision']='caller'
            header['decoder']={}
            if route=='import':
                values[0]['provenance_defaults'][field]['native_paths'].append('producer')
                values[0]['provenance_defaults'][notice]['source']='producer'
            event=next(iterator)
            with self.assertRaises(TypeError):event['provenance'][field]['source']='changed'
            with self.assertRaises(TypeError):event['provenance'][field]['native_paths'][0]='changed'
            expanded=index.expand_provenance(event,defaults)
            expanded[field]['native_paths'].append('caller');expanded[notice]['source']='caller'
            self.assertEqual(index.expand_provenance(event,defaults),expected[event['key']])
            checked=event['provenance']
            with self.assertRaises(TypeError):event['decoder']['revision']='caller'
            event['provenance']={};event['decoder']={}
            if route=='import':
                values[1]['provenance'][field]['native_paths'].append('producer')
                self.assertEqual(checked[field]['native_paths'],('new','whole'))
                values[0]['provenance_defaults']={}
                values[1]['provenance']={}
            later=list(iterator)
            self.assertIsNotNone(client.checkpoint)
            for event in later:
                if event['object']=='index_event':self.assertEqual(index.expand_provenance(event,defaults),expected[event['key']])
            # New request declarations must not reuse the caller's changed header/defaults.
            client.commit,client.version='a'*40,'other'
            second=list(client.events({**source(),'path':'/synthetic/other-file'}))
            want=self.expected()[second[1]['key']]
            for proof in want.values():proof['revision']='a'*40
            want[field]['rule']='file-two';want[notice].pop('source')
            self.assertEqual(index.expand_provenance(second[1],second[0]['provenance_defaults']),want)


    def test_bad_late_provenance_override_preserves_completed_files(self):
        from obs.index import db
        from obs.harness.index import IndexAdapter
        valid=frames();next(e for e in valid if e['object']=='index_event')['provenance']={}
        self.assertTrue(list(wire_client([valid]).events(source())), 'empty sparse delta must be accepted')
        mutations={
            'missing-format':lambda h,e:h.pop('provenance_format'),
            'unknown-format':lambda h,e:h.update(provenance_format='defaults/unknown'),
            'missing-table':lambda h,e:h.pop('provenance_defaults'),
            'empty-table':lambda h,e:h.update(provenance_defaults={}),
            'bad-table':lambda h,e:h.update(provenance_defaults=[]),
            'bad-field':lambda h,e:h['provenance_defaults'].update({'':{}}),
            'missing-default-attribute':lambda h,e:next(iter(h['provenance_defaults'].values())).pop('rule'),
            'extra-default-attribute':lambda h,e:next(iter(h['provenance_defaults'].values())).update(revision='forbidden'),
            'missing-delta':lambda h,e:e.pop('provenance'),
            'unknown-field':lambda h,e:e.update(provenance={'unknown-field':{}}),
            'bad-delta-table':lambda h,e:e.update(provenance=[]),
        }
        for attribute,bad in [('native_paths',[1]),('coverage_keys','bad'),('basis','unknown'),('basis',[]),('rule',''),('rule',1),('ref',''),('ref',1),('source',None),('revision','forbidden'),('unknown','value')]:
            def mutate(h,e,attribute=attribute,bad=bad):
                e['provenance']={next(iter(h['provenance_defaults'])):{attribute:bad}}
            mutations[str((attribute,bad))]=mutate
        for label,mutate in mutations.items():
            with self.subTest(label=label):
                first=self.root/'earlier';current=self.root/'current'
                first.write_text('a'*10000+'\n');current.write_text('b'*10000+'\n')
                conn=db.open_index(self.root/('state-'+str(list(mutations).index(label))))
                try:
                    bad=frames();bad[0]['replaces']={'from_line':1}
                    event=next(e for e in reversed(bad) if e['object']=='index_event')
                    mutate(bad[0],event)
                    client=wire_client([frames(),frames(),bad])
                    def adapter(path):
                        info=path.stat()
                        return IndexAdapter(client,{'path':str(path),'size':info.st_size,'identity':{'device':info.st_dev,'inode':info.st_ino}}, declaration=DECLARATIONS['claude-code'])
                    db.index_file(conn,'claude-code',current,adapter(current),0)
                    db.index_file(conn,'claude-code',first,adapter(first),0)
                    before_files=conn.execute('select * from files order by path').fetchall()
                    before_turns=conn.execute('select * from turns order by file_id').fetchall()
                    with current.open('a') as handle:handle.write('more\n')
                    with self.assertRaises(DecoderError):db.index_file(conn,'claude-code',current,adapter(current),1)
                    self.assertEqual(conn.execute('select * from files order by path').fetchall(),before_files)
                    self.assertEqual(conn.execute('select * from turns order by file_id').fetchall(),before_turns)
                    self.assertIsNone(client.checkpoint)
                finally:conn.close()

    def test_duplicate_late_proof_json_rolls_back_current_file(self):
        from obs.decoder.index import IndexClient
        from obs.index import db
        from obs.harness.index import IndexAdapter
        repo,checkout,commit=self.producer('duplicate-proof')
        paths=[self.root/'earlier',self.root/'current']
        for path in paths:path.write_text('a'*10000+'\n')
        conn=db.open_index(self.root/'duplicate-state')
        try:
            with IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[], harnesses=('claude-code', 'codex')) as client:
                def adapter(path):
                    info=path.stat()
                    return IndexAdapter(client,{'path':str(path),'size':info.st_size,'identity':{'device':info.st_dev,'inode':info.st_ino}}, declaration=DECLARATIONS['claude-code'])
                for path in paths:db.index_file(conn,'claude-code',path,adapter(path),0)
                before_files=conn.execute('select * from files order by path').fetchall()
                before_turns=conn.execute('select * from turns order by file_id').fetchall()
                with paths[-1].open('a') as handle:handle.write('more\n')
                with self.assertRaisesRegex(DecoderError,'duplicate JSON key'):
                    db.index_file(conn,'claude-code',paths[-1],adapter(paths[-1]),1)
                self.assertEqual(conn.execute('select * from files order by path').fetchall(),before_files)
                self.assertEqual(conn.execute('select * from turns order by file_id').fetchall(),before_turns)
                self.assertIsNone(client.checkpoint)
            self.assertIsNotNone(client.process.returncode)
        finally:conn.close()

    def test_duplicate_keys_and_nonfinite_proof_values_reject_before_yield(self):
        from obs.decoder import _json
        for raw in ('{"provenance":{"field":{"rule":"one","rule":"two"}}}',
                    '{"provenance_defaults":{"field":{},"field":{}}}',
                    '{"provenance":{"field":{"source":NaN}}}',
                    '{"provenance":{"field":{"source":1e999}}}'):
            with self.subTest(raw=raw),self.assertRaises(DecoderError):_json(raw)


class ReaderTests(unittest.TestCase):
    def reader(self, chunks, buffered=b''):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        from obs.decoder.index import IndexClient
        read_fd,write_fd=os.pipe()
        self.addCleanup(os.close,write_fd)
        stream=os.fdopen(read_fd,'rb');self.addCleanup(stream.close)
        os.write(write_fd,b'ready')
        client=IndexClient.__new__(IndexClient)
        client.process=SimpleNamespace(stdout=stream,poll=lambda:None)
        client._buffer=buffered
        # Real selector readiness, controlled byte fragments, and the production parser.
        patched=patch('obs.decoder.index.os.read',side_effect=chunks)
        patched.start();self.addCleanup(patched.stop)
        return client

    def test_large_fragmented_frame_has_linear_search_and_copy_work(self):
        import json
        counts={'searched':0,'copied':0}
        class CountedBytes(bytes):
            def __contains__(self, needle):
                counts['searched']+=len(self)
                return super().__contains__(needle)
            def __add__(self, other):
                counts['copied']+=len(self)+len(other)
                return CountedBytes(super().__add__(other))
            def partition(self, separator):
                counts['searched']+=len(self)
                return super().partition(separator)
        value={'text':'x'*(512*1024)}
        wire=(json.dumps(value)+'\n').encode()
        chunks=[CountedBytes(wire[pos:pos+1024]) for pos in range(0,len(wire),1024)]
        client=self.reader(chunks,CountedBytes())
        self.assertEqual(client._read(),value)
        work=counts['searched']+counts['copied']
        self.assertLessEqual(work,4*len(wire),f'repeated full-prefix work: {counts}')

    def test_partial_utf8_and_multiple_buffered_tail_frames_keep_order(self):
        client=self.reader([b'\xbb"}\n{"n":2}\n{"n":',b'3}\n'],b'{"text":"\xce')
        self.assertEqual(client._read(),{'text':'λ'})
        self.assertEqual(client._buffer,b'{"n":2}\n{"n":')
        self.assertEqual(client._read(),{'n':2})
        self.assertEqual(client._buffer,b'{"n":')
        self.assertEqual(client._read(),{'n':3})
        self.assertEqual(client._buffer,b'')

    def test_empty_invalid_utf8_and_strict_json_frames_are_not_skipped(self):
        for wire,error in ((b'\n',DecoderError),(b'{"x":"\xff"}\n',UnicodeError),
                           (b'{"x":1,"x":2}\n',DecoderError),(b'{"x":NaN}\n',DecoderError)):
            with self.subTest(wire=wire),self.assertRaises(error):
                self.reader([wire+b'{"later":true}\n'])._read()


class ImportFiniteTests(unittest.TestCase):
    setUp=ProcessTests.setUp
    env=ProcessTests.env
    git=ProcessTests.git
    producer=ProcessTests.producer

    def imported(self):
        import importlib
        from obs.decoder.index import IndexClient
        repo,checkout,commit=self.producer()
        def client():
            return IndexClient(self.env(OBS_HQ_GIT=str(repo)),checkout,commit,roots=[],route='import', harnesses=('claude-code', 'codex'))
        with client() as bootstrap:list(bootstrap.events(source()))
        return client,importlib.import_module('_obs_index_decoder_'+commit+'.index_stream')

    def test_import_nonfinite_components_roll_back_current_file_and_preserve_completed(self):
        import json
        from unittest.mock import patch
        from obs.index import db
        from obs.harness.index import IndexAdapter
        client_factory,module=self.imported()
        for field in ('input_uncached','cache_read','cache_write','context_total','uncached_total'):
            for invalid in (float('inf'),float('-inf'),float('nan')):
                with self.subTest(field=field,invalid=invalid):
                    first=self.root/'earlier';current=self.root/'current'
                    for path in (first,current):path.write_text('opaque span '*1000+'\n')
                    case=field+str(invalid)
                    conn=db.open_index(self.root/case)
                    try:
                        with client_factory() as client:
                            def adapter(path):
                                info=path.stat()
                                return IndexAdapter(client,{'path':str(path),'size':info.st_size,
                                    'identity':{'device':info.st_dev,'inode':info.st_ino}}, declaration=DECLARATIONS['claude-code'])
                            for path in (first,current):db.index_file(conn,'claude-code',path,adapter(path),0)
                            tables=[name for name, in conn.execute("select name from sqlite_master where type='table'")]
                            def snapshot():
                                return {name:conn.execute('select * from "'+name+'"').fetchall() for name in tables}
                            before=snapshot()
                            bad=frames()
                            next(item['response']['usage'] for item in bad if item.get('response'))[field]=invalid
                            # This normalized producer delivers a later invalid file through real importlib.
                            bad[0]['replaces']={'from_line':1}
                            with current.open('a') as output:output.write('append\n')
                            with patch.object(module,'DATA',json.dumps(bad)),self.assertRaises(DecoderError):
                                db.index_file(conn,'claude-code',current,adapter(current),1)
                            self.assertEqual(snapshot(),before)
                            self.assertIsNone(client.checkpoint)
                            self.assertTrue(client._failed)
                            self.assertIsNone(client.process)
                            with self.assertRaisesRegex(DecoderError,'closed or failed'):list(client.events(source()))
                    finally:conn.close()

    def test_import_preserves_old_controls_including_computed_overflow_and_storage_errors(self):
        import json,math
        from unittest.mock import patch
        from obs.harness.index import IndexAdapter
        from support.index_facts import CORPUS,original_index_rows,restore
        client_factory,module=self.imported()
        for name,case in CORPUS['cases'].items():
            with self.subTest(name=name),patch.object(module,'DATA',json.dumps(case['full'])),client_factory() as client:
                state={};rows=[];adapter=IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']);control=restore(case['control'])
                if control.get('error_category')=='consumer_policy':
                    with self.assertRaisesRegex(AttributeError,'items'):
                        for row in adapter.parse([],state):rows.append(row)
                    self.assertNotIn('decoder',state)
                else:
                    rows=list(adapter.parse([],state))
                    self.assertIsNotNone(client.checkpoint)
                self.assertEqual(original_index_rows(rows),control['rows'])
                self.assertEqual(adapter.session_rows(state),control['sessions'])
                if name=='fix2-usage-surviving-finite-overflow.jsonl':
                    self.assertTrue(any(math.isinf(row['context_tokens']) for row in rows if row['table']=='turns'))
                if name=='fix2-usage-surviving-large-integer.jsonl':
                    self.assertEqual(next(row['context_tokens'] for row in rows if row['table']=='turns'),10**400+1)

    def test_import_preserves_finite_numeric_and_string_subclasses_and_booleans(self):
        from unittest.mock import patch
        class Number(float):pass
        class Text(str):pass
        client_factory,module=self.imported();real=module.objects
        def objects(request,envelope):
            for item in real(request,envelope):
                if item.get('response'):
                    item['response']['usage'].update(input_uncached=Number(1.5),cache_read=True,cache_write=10**400)
                    item['native_kind']=Text(item['native_kind'])
                yield item
        with patch.object(module,'objects',side_effect=objects),client_factory() as client:
            event=next(item for item in list(client.events(source())) if item.get('response'))
            self.assertIsInstance(event['response']['usage']['input_uncached'],Number)
            self.assertIs(event['response']['usage']['cache_read'],True)
            self.assertEqual(event['response']['usage']['cache_write'],10**400)
            self.assertIsInstance(event['native_kind'],Text)


class CodexValidation(unittest.TestCase):
    def test_rejects_invalid_declared_facts_and_late_metadata(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        for mode in ('phase','presence','context','command','operation','write','call_update',
                     'metadata','diagnostics','declarations','late_terminal','missing_terminal'):
            with self.subTest(mode=mode):
                values = codex_frames()
                response = next(e['response'] for e in values if e.get('response'))
                call = next(e['calls'][0] for e in values if e.get('calls'))
                execution = next(e['execution'] for e in values if e.get('calls'))
                if mode == 'phase': response['phase'] = 'fragment'
                if mode == 'presence': response['usage_present'].pop('cache_read')
                if mode == 'context': next(e['context'] for e in values if e.get('context'))['cwd'] = []
                if mode == 'command': call['commands'][0]['command'] = {}
                if mode == 'operation': call['operations'] = [{'op':'launch','command':'x','session_id':False}]
                if mode == 'write': execution['writes'] = [{'session_id':'c1','call_id':'c','at_ms':None,'seq':False,'path':None,'status':'ok'}]
                if mode == 'call_update': execution['call_updates'][0]['error'] = 1
                if mode == 'metadata': values[-2]['metadata']['identity']['ancestors'] = None
                if mode == 'diagnostics': values[-2]['metadata']['run_diagnostics'] = {'invented':0}
                if mode == 'declarations': values[0]['provenance_defaults'].pop('context.context_window')
                if mode == 'late_terminal': values[-1]['files'] = 2
                if mode == 'missing_terminal': values.pop()
                client = client_for([values])
                with self.assertRaises(DecoderError): list(client.events(source()))
                self.assertIsNone(client.metadata)
                self.assertIsNone(client.checkpoint)

    def test_nullable_identity_and_untimed_context_do_not_create_activity(self):
        from support.codex_index_facts import frames as codex_frames, framed, mapped
        events = [e for e in codex_frames() if e['object']=='index_event']
        for event in events:
            event['at_ms'] = None
        response = next(e['response'] for e in events if e['response'])
        response['id'] = None
        rows, sessions, _ = mapped(framed(events))
        self.assertFalse([r for r in rows if r['table']=='activity_intervals'])
        self.assertIsNone(next(r['response_id'] for r in rows if r['table']=='turns'))
        self.assertIsNone(sessions[0]['start_ms'])

    def test_restart_drains_terminals_then_next_file_and_metadata_is_owned(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        from obs.harness.index import IndexAdapter
        from obs.index.db import Restart
        restart = codex_frames()
        restart[-2].update(state=None, metadata=None, restart={'reason':'seeded','seed':{'opaque':True}})
        client = client_for([restart,codex_frames(),codex_frames()])
        with self.assertRaises(Restart): list(IndexAdapter(client,source(),declaration=DECLARATIONS['codex']).parse([],{}))
        self.assertEqual(client.drained, [1])
        self.assertIsNone(client.metadata)
        state = {'restarted':True, 'decoder':{'opaque':True}}
        list(IndexAdapter(client,source(),declaration=DECLARATIONS['codex']).parse([],state))
        self.assertEqual(state['identity']['thread_id'],'c1')
        list(IndexAdapter(client,source(),declaration=DECLARATIONS['codex']).parse([],{}))
        self.assertEqual(client.drained, [1,2,3])

    def test_nullable_run_and_command_ids_remain_storage_values(self):
        from support.codex_index_facts import frames as codex_frames, mapped
        values = codex_frames()
        call_event = next(e for e in values if e.get('calls'))
        call_event['calls'][0]['id'] = None
        for event in values:
            for fact in event.get('results', []):
                fact['call_id'] = None
            for group in ('call_updates','operations'):
                for fact in event.get('execution', {}).get(group, []):
                    fact['call_id'] = None
        execution = next(e['execution'] for e in values if e.get('results'))
        execution['runs'] = [{'session_id':'c1','call_id':None,'run_id':None,
            'start_ms':1,'start_hi_ms':1,'end_lo_ms':2,'end_ms':2,'mode':'foreground',
            'end_basis':'result','status':'exited','exit_code':0,'operation_seq':None}]
        execution['commands'] = [{'session_id':'c1','call_id':None,'command_id':None,
            'start_ms':1,'end_ms':2,'timing':'exact','exit_code':0,'source':'exec_end','attribution':'call_id',
            'operation_seq':None,'command':None,'empty':None,'diagnostic':None}]
        rows, _, _ = mapped(values)
        self.assertIsNone(next(r['run_id'] for r in rows if r['table']=='tool_runs'))
        self.assertIsNone(next(r['command_id'] for r in rows if r['table']=='tool_commands'))

    def test_terminal_arithmetic_and_execution_references_fail_at_the_boundary(self):
        from support.codex_index_facts import frames as codex_frames, mapped
        for mode in ('missing_context','null_arithmetic','negative_operation','unknown_operation'):
            with self.subTest(mode=mode):
                values = codex_frames()
                event = next(e for e in values if e.get('response'))
                if mode == 'missing_context':
                    event['context'] = None
                elif mode == 'null_arithmetic':
                    event['response']['usage']['uncached_total'] = None
                    event['response']['usage_present']['uncached_total'] = True
                else:
                    event = next(e for e in values if e.get('calls'))
                    event['execution']['runs'] = [{'session_id':'c1','call_id':'call_1','run_id':'r',
                        'start_ms':1,'start_hi_ms':1,'end_lo_ms':2,'end_ms':2,'mode':'exec_session',
                        'end_basis':'item','status':'exited','exit_code':0,
                        'operation_seq':-1 if mode=='negative_operation' else 99}]
                with self.assertRaises(DecoderError): mapped(values)

    def test_context_window_source_rejects_unknown_or_missing_declarations(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        for mode in ('default','override','missing'):
            with self.subTest(mode=mode):
                values = codex_frames()
                declaration = values[0]['provenance_defaults']['context.context_window']
                if mode == 'default': declaration['source'] = 'invented'
                elif mode == 'missing': declaration.pop('source')
                else:
                    event = next(e for e in values if e.get('context'))
                    event['provenance']['context.context_window'] = {'source':'invented'}
                with self.assertRaises(DecoderError): list(client_for([values]).events(source()))


class OriginCapabilityTests(unittest.TestCase):
    setUp = ProcessTests.setUp
    env = ProcessTests.env
    git = ProcessTests.git
    producer = ProcessTests.producer

    def test_index_client_refuses_malformed_origin_capability_before_starting(self):
        import json
        from obs.decoder.index import IndexClient
        repo, checkout, _ = self.producer()
        path = repo / 'tools/harness_evidence/capabilities.json'
        data = json.loads(path.read_text())
        data['harnesses'] = {'agy': {'index': {'origin_kinds': {
            'typed': {'class': 'anything', 'basis': 'native'}}}}}
        path.write_text(json.dumps(data))
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'test: malformed origin declaration')
        commit = self.git(repo, 'rev-parse', 'HEAD')
        with self.assertRaises(DecoderError):
            IndexClient(self.env(OBS_HQ_GIT=str(repo)), checkout, commit,
                        roots=[], harnesses=('claude-code', 'agy'))

class SourceFailureTests(unittest.TestCase):
    def test_negative_discovery_cutoff_clamps_to_zero(self):
        from unittest.mock import patch
        from obs import decoder
        terminal = {"object": "discover_end", "roots": 0, "files": 0}
        with patch.object(decoder, "_once", return_value=[terminal]) as call:
            self.assertEqual(decoder.discover({}, ".", harnesses=("codex",), since_ms=-1), [])
        self.assertIn("--since-ms=0", call.call_args.args[2])

    def test_source_terminal_and_typed_fact_drain_and_leave_next_request_reusable(self):
        from obs.decoder.index import SourceParseError
        for terminal in ("fact", "source", "source_with_coverage"):
            bad = frames()
            if terminal != "fact":
                bad[-2].update(status="source_error", error={"type": "ValueError", "message": "bad"},
                               restart=None, state=None, metadata=None)
                if terminal == "source":
                    del bad[-3]
                    bad[-2]["count"] -= 1
            else:
                bad[1]["identity"]["cwd"] = 7
            client = wire_client([bad, frames()])
            with self.subTest(terminal=terminal):
                with self.assertRaises(SourceParseError) as caught:
                    list(client.events(source()))
                self.assertEqual(caught.exception.error_type, "DecoderFactError" if terminal == "fact" else "ValueError")
                self.assertEqual(client.drained, [1])
                self.assertFalse(client._failed)
                self.assertIsNone(client.checkpoint)
                self.assertTrue(list(client.events(source())))

    def test_protocol_fault_wins_while_draining_source_error(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        from obs.decoder.index import SourceParseError
        for mode in ("request", "schema", "harness", "count", "defaults", "provenance", "context", "metadata"):
            wire = codex_frames()
            wire[1]["identity"]["cwd"] = 7
            if mode == "request": wire[-1]["files"] = 2
            if mode == "schema": wire[2]["schema"] = "bad"
            if mode == "harness": wire[2]["harness"] = "claude-code"
            if mode == "count": wire[-2]["count"] += 1
            if mode == "defaults": wire[0]["provenance_defaults"] = {}
            if mode == "provenance": wire[1]["provenance"] = {"undeclared": {}}
            if mode == "context":
                next(v for v in wire if v.get("context"))["provenance"]["context.context_window"] = {"source": "bad"}
            if mode == "metadata": wire[-2]["metadata"]["run_diagnostics"] = {"undeclared": 1}
            client = client_for([wire])
            with self.subTest(mode=mode), self.assertRaises(DecoderError) as caught:
                list(client.events(source()))
            self.assertNotIsInstance(caught.exception, SourceParseError)
            self.assertTrue(client._failed)

    def test_decoder_owned_structure_fails_before_and_during_source_error_drain(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        for case in ("missing", "same_event", "later_event", "response_flag", "terminal_key", "ancestors"):
            with self.subTest(case=case):
                wire = codex_frames()
                if case != "missing":
                    wire[1]["identity"]["cwd"] = 7
                if case in ("missing", "same_event", "later_event"):
                    del wire[2 if case == "later_event" else 1]["calls"]
                elif case == "response_flag":
                    event = next(v for v in wire if v.get("response"))
                    event["response"]["model"] = 5
                    event["response"]["usage_present"]["output"] = 1
                elif case == "terminal_key":
                    del wire[-2]["metadata"]["command_diagnostics"]
                else:
                    wire[-2]["metadata"]["identity"]["ancestors"] = "invalid"
                client = client_for([wire])
                with self.assertRaises(DecoderError) as caught:
                    list(client.events(source()))
                self.assertIs(type(caught.exception), DecoderError)
                self.assertTrue(client._failed)
                self.assertIsNone(client.checkpoint)

    def test_missing_native_fields_and_unrelated_execution_ids_poison_source_error_drain(self):
        from support.codex_index_facts import stream, client_for
        from spend.test_readers import meta, rec, user
        call = rec("response_item", {"type": "function_call", "name": "exec_command",
                                     "call_id": "shell", "arguments": '{"cmd":"pwd"}'})
        result = rec("response_item", {"type": "function_call_output", "call_id": "shell",
                                       "output": "Process exited with code 0\nOutput:\nok"})
        for case in ("channel", "cwd", "run_id", "command_id", "claude_channel"):
            with self.subTest(case=case):
                if case == "claude_channel":
                    wire = frames()
                    next(v for v in wire if v.get("message"))["message"]["channel"] = 5
                    client = wire_client([wire])
                else:
                    wire = stream(enumerate([meta(), user("hello"), call, result]), {})
                    wire[1]["identity"]["cwd"] = 7
                    if case == "channel":
                        del wire[2]["message"]["channel"]
                    elif case == "cwd":
                        del wire[3]["calls"][0]["commands"][0]["cwd"]
                    else:
                        group = "runs" if case == "run_id" else "commands"
                        wire[4]["execution"][group][0][case] = 5
                    client = client_for([wire])
                with self.assertRaises(DecoderError) as caught:
                    list(client.events(source()))
                self.assertIs(type(caught.exception), DecoderError)
                self.assertTrue(client._failed)
                self.assertIsNone(client.checkpoint)

    def test_invalid_frame_kind_is_fatal_in_each_phase_and_while_draining(self):
        from support.codex_index_facts import client_for, stream
        from spend.test_readers import meta, user
        for phase in ("file_start", "index_event", "draining_event", "unparsed", "coverage", "file_end", "request_end"):
            for replacement in (None, [], "unknown"):
                with self.subTest(phase=phase, replacement=replacement):
                    wire = stream(enumerate([meta(), user("hello"), "broken"]), {})
                    frame = wire[2] if phase == "draining_event" else next(v for v in wire if v["object"] == phase)
                    if replacement is None:
                        del frame["object"]
                    else:
                        frame["object"] = replacement
                    if phase in ("draining_event", "unparsed"):
                        wire[1]["identity"]["cwd"] = 7
                    if phase == "unparsed":
                        frame["rate_limits"] = {"status": "malformed", "reason": "bad",
                                                "basis": "native", "rule": "codex_rate_limits"}
                    client = client_for([wire])
                    with self.assertRaises(DecoderError) as caught:
                        list(client.events(source()))
                    self.assertIs(type(caught.exception), DecoderError)
                    self.assertTrue(client._failed)
                    self.assertIsNone(client.checkpoint)
                    self.assertIsNone(client.restart)

    def test_unusable_native_terminal_identity_drains_and_client_recovers(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        from obs.decoder.index import SourceParseError
        wire = codex_frames()
        wire[-2]["metadata"]["identity"]["ancestors"] = [7]
        client = client_for([wire, codex_frames()])
        with self.assertRaises(SourceParseError):
            list(client.events(source()))
        self.assertEqual(client.drained, [1])
        self.assertIsNone(client.checkpoint)
        self.assertTrue(list(client.events(source())))

    def test_meter_contract_comes_from_resolved_pin(self):
        import os
        import tempfile
        from support.codex_index_facts import client_for, stream
        from support.index_facts import ROOT
        from spend.test_readers import count, meta
        from obs.decoder import pinned_revision
        from obs.decoder.index import IndexClient
        for case in ("removed", "different_provenance"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                values = stream(enumerate([meta(), count(100, "9", 6, 1)]), {})
                defaults = values[0]["provenance_defaults"]
                if case == "removed":
                    del defaults["rate_limits"]
                    for event in values:
                        event.pop("rate_limits", None)
                else:
                    defaults["rate_limits"]["native_paths"] = ["different"]
                with IndexClient({"PATH": os.defpath, "HOME": temp}, ROOT, pinned_revision(ROOT),
                                 roots=[], harnesses=("codex",)) as client:
                    client._objects = client_for([values])._objects
                    with self.assertRaisesRegex(DecoderError, "rate_limits"):
                        list(client.events(source(), harness="codex"))
                    self.assertTrue(client._failed)
                    self.assertIsNone(client.checkpoint)

    def test_optional_meter_on_strictly_rejected_lines_preserves_rows_and_coverage(self):
        from copy import deepcopy
        from support.codex_index_facts import stream, client_for
        from obs.harness.index import IndexAdapter
        from obs.index.db import Restart
        from spend.test_readers import count, meta
        lines = [meta(), count(100, "overflow", 5, 1).replace('"overflow"', '1e999'),
                 count(200, "9", 6, 2).replace('"info":', '"unused": NaN, "info":')]
        values = stream(enumerate(lines), {})
        rejected = [v for v in values if v["object"] == "unparsed"]
        self.assertEqual([v["rate_limits"]["status"] for v in rejected], ["malformed", "ok"])
        control = deepcopy(values)
        for v in control:
            if v["object"] == "unparsed":
                v.pop("rate_limits", None)
        def consume(wire, state):
            adapter = IndexAdapter(client_for([wire]), source(), declaration=DECLARATIONS["codex"])
            return list(adapter.parse([], state)), adapter.rate_samples
        state, before = {}, {}
        rows, samples = consume(values, state)
        self.assertEqual(rows, consume(control, before)[0])
        self.assertEqual(state["coverage"], before["coverage"])
        self.assertEqual((state["malformed"], state["rate_malformed"]), (2, 1))
        self.assertEqual(samples, [{"at_ms": 1794562202000, "balance": 9., "weekly_used_percent": 6.}])
        adapter = IndexAdapter(client_for([values]), source(), declaration=DECLARATIONS["codex"])
        stale = {"decoder": state["decoder"]}
        with self.assertRaises(Restart):
            list(adapter.parse([], stale))
        self.assertEqual(adapter.rate_samples, [])
        self.assertNotIn("rate_malformed", stale)

    def test_declared_codex_meter_must_be_present_even_when_null(self):
        from support.codex_index_facts import stream, client_for
        from spend.test_readers import meta
        values = stream(enumerate([meta()]), {})
        del values[1]["rate_limits"]
        client = client_for([values])
        with self.assertRaisesRegex(DecoderError, "missing.*rate_limits"):
            list(client.events(source()))
        self.assertTrue(client._failed)

    def test_rate_fact_only_on_codex_events_or_malformed_unparsed(self):
        from support.codex_index_facts import frames as codex_frames, client_for
        for case in ("claude", "truncated", "shape", "basis"):
            values = frames() if case == "claude" else codex_frames()
            event = values[1]
            event["rate_limits"] = {"status": "malformed", "basis": "native",
                                    "rule": "codex_rate_limits", "reason": "bad"}
            if case == "truncated":
                event.update(object="unparsed", reason="truncated", provisional=True)
            elif case == "shape":
                event["rate_limits"].update(status="ok")
            elif case == "basis":
                event["rate_limits"]["basis"] = "inferred"
            client = (wire_client if case == "claude" else client_for)([values])
            with self.subTest(case=case), self.assertRaises(DecoderError):
                list(client.events(source()))
            self.assertTrue(client._failed)
