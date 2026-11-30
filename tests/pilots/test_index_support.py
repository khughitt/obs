"""Retained transaction, exact-comparison and held-source guards from Stage 2."""
from support.harness_metadata import DECLARATIONS
import copy
import hashlib
import sqlite3
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
from contextlib import contextmanager
from obs.decoder import DecoderError
from obs.index import db
from obs.harness.index import IndexAdapter
from obs.pilots import _index_inputs, _index_compare
from support.index_facts import frames, source, wire_client


class RouteTests(unittest.TestCase):
    def test_output_path_cannot_open_live_or_source_database(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            with self.assertRaises(ValueError):
                _index_inputs.output_path(root / 'source', root, [root / 'source'])

    def test_protocol_failure_rolls_back_only_incomplete_file(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);a=root/'a';b=root/'b';a.write_text('not native JSON\n');b.write_text('also opaque\n')
            conn=db.open_index(root/'state');self.addCleanup(conn.close)
            bad=frames();bad[-2]['count']+=1
            client=wire_client([frames(),bad])
            self.assertTrue(db.index_file(conn,'claude-code',a,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),10)['rows'])
            with self.assertRaises(DecoderError):db.index_file(conn,'claude-code',b,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),10)
            self.assertEqual(conn.execute('select path from files').fetchall(),[(str(a),)])


    def test_original_sqlite_storage_limits_are_not_silently_serialized(self):
        import sqlite3
        for case,error in [('fix1-stop-equality.jsonl',sqlite3.ProgrammingError),
                           ('fix2-usage-surviving-large-integer.jsonl',OverflowError)]:
            with self.subTest(case=case),tempfile.TemporaryDirectory() as name:
                root=Path(name);physical=root/'source';physical.write_text('opaque\n')
                conn=db.open_index(root/'state')
                try:
                    with self.assertRaises(error):
                        db.index_file(conn,'claude-code',physical,IndexAdapter(wire_client([frames(case)]),source(), declaration=DECLARATIONS['claude-code']),0)
                    self.assertEqual(conn.execute('select count(*) from files').fetchone()[0],0)
                finally:conn.close()

    def test_incomplete_append_retains_previous_rows_checkpoint_and_completed_file(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);a=root/'a';b=root/'b';a.write_text('a\n');b.write_text('b\n')
            conn=db.open_index(root/'state');self.addCleanup(conn.close)
            bad=frames();bad[-2]['count']+=1
            client=wire_client([frames(),frames(),bad])
            db.index_file(conn,'claude-code',a,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
            db.index_file(conn,'claude-code',b,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
            previous=conn.execute('select * from files order by path').fetchall()
            rows=conn.execute('select * from turns order by file_id').fetchall()
            b.write_text('b\nappended\n')
            with self.assertRaises(DecoderError):db.index_file(conn,'claude-code',b,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),2)
            self.assertEqual(conn.execute('select * from files order by path').fetchall(),previous)
            self.assertEqual(conn.execute('select * from turns order by file_id').fetchall(),rows)

    def test_opaque_counter_scalar_binding_and_container_rollback(self):
        import sqlite3
        for key in ('output','thinking'):
            with self.subTest(key=key),tempfile.TemporaryDirectory() as name:
                root=Path(name);physical=root/'source';physical.write_text('opaque\n')
                values=frames('sizes.jsonl')
                next(x['response'] for x in values if x.get('response'))['usage'][key]='kept verbatim'
                next(x['response'] for x in values if x.get('response'))['usage_present'][key]=True
                conn=db.open_index(root/'state')
                try:
                    db.index_file(conn,'claude-code',physical,IndexAdapter(wire_client([values]),source(), declaration=DECLARATIONS['claude-code']),0)
                    column='output_tokens' if key=='output' else 'thinking_tokens'
                    self.assertEqual(conn.execute('select '+column+' from turns').fetchone()[0],'kept verbatim')
                    old=conn.execute('select * from files').fetchall()
                    bad=frames('sizes.jsonl')
                    next(x['response'] for x in bad if x.get('response'))['usage'][key]={'unsupported':[]}
                    next(x['response'] for x in bad if x.get('response'))['usage_present'][key]=True
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.index_file(conn,'claude-code',physical,IndexAdapter(wire_client([bad]),source(), declaration=DECLARATIONS['claude-code']),1,full=True)
                    self.assertEqual(conn.execute('select * from files').fetchall(),old)
                finally:conn.close()

    def test_actual_storage_binding_null_containers_and_completed_file_survive(self):
        import sqlite3
        from support.index_facts import CORPUS, storage_case
        controls=CORPUS['cases']['task2-usage-storage.jsonl']['control']
        expected={row['response_id']:row for row in controls['rows'] if row['table']=='turns'}
        for response_id,row in expected.items():
            with self.subTest(response_id=response_id),tempfile.TemporaryDirectory() as name:
                root=Path(name);first=root/'first';current=root/'current'
                first.write_text('first\n');current.write_text('current\n')
                conn=db.open_index(root/'state')
                try:
                    client=wire_client([storage_case('absent'),storage_case(response_id)])
                    db.index_file(conn,'claude-code',first,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),0)
                    before=conn.execute('select * from files').fetchall()
                    counters=(row['output_tokens'],row['thinking_tokens'])
                    if any(value is None for value in counters):
                        error=sqlite3.IntegrityError
                    elif any(isinstance(value,(dict,list)) for value in counters):
                        error=sqlite3.ProgrammingError
                    else:error=None
                    if error is not None:
                        with self.assertRaises(error):
                            db.index_file(conn,'claude-code',current,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
                        self.assertEqual(conn.execute('select * from files').fetchall(),before)
                        self.assertEqual(conn.execute('select count(*) from turns').fetchone()[0],1)
                    else:
                        db.index_file(conn,'claude-code',current,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
                        # SQLite INTEGER affinity preserves the original binder's scalar rules.
                        values=conn.execute('select output_tokens,thinking_tokens from turns where file_id=(select file_id from files where path=?)',(str(current),)).fetchone()
                        self.assertEqual(values,tuple(int(value) if isinstance(value,bool) else value for value in counters))
                finally:conn.close()

    def test_policy_controls_preserve_sqlite_outcomes_and_earlier_completed_file(self):
        from support.index_facts import CORPUS
        for name,case in CORPUS['cases'].items():
            if not name.startswith('task2-policy-'):continue
            with self.subTest(name=name),tempfile.TemporaryDirectory() as directory:
                root=Path(directory);first=root/'first';current=root/'current'
                first.write_text('first\n');current.write_text('current\n')
                conn=db.open_index(root/'state')
                try:
                    client=wire_client([frames(),frames(name)])
                    db.index_file(conn,'claude-code',first,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),0)
                    before=conn.execute('select * from files').fetchall()
                    if case['control']['outcome']['consumer']=='error':
                        self.assertEqual(case['control']['error_category'],'consumer_policy')
                        with self.assertRaisesRegex(AttributeError,'items'):
                            db.index_file(conn,'claude-code',current,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
                        self.assertEqual(conn.execute('select * from files').fetchall(),before)
                    else:
                        db.index_file(conn,'claude-code',current,IndexAdapter(client,source(), declaration=DECLARATIONS['claude-code']),1)
                        self.assertEqual(conn.execute('select duration_ms from tool_calls where file_id=(select file_id from files where path=?)',(str(current),)).fetchone()[0],2000)
                        self.assertEqual(conn.execute('select count(*) from files').fetchone()[0],2)
                finally:conn.close()


class HarnessTests(unittest.TestCase):
    def test_output_path_cannot_open_live_or_source_database(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            storage = root / 'persistent'
            storage.mkdir()
            with self.assertRaisesRegex(ValueError, 'storage'):
                _index_inputs.output_path(root / 'output' / 'db', storage, [])
            self.assertFalse((root / 'output').exists())

    def test_root_remap_preserves_live_rewrite_and_archive_divergence(self):
        from support.index_samples import index_sample
        for archive in (False, True):
            with self.subTest(archive=archive), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                a, b = root / 'a', root / 'b'
                a.write_bytes(b'opaque old\n')
                b.write_bytes(b'opaque rewritten\nextra\n')
                def phase(blob):
                    return {'roots': [{'harness': 'claude-code', 'path': '/declared/root'}], 'files': [{
                        'path': '/declared/root/project/source.jsonl', 'blob': str(blob), 'status': 'captured',
                        'size': blob.stat().st_size, 'sha256': _index_inputs.digest(blob),
                        'mtime_ns': blob.stat().st_mtime_ns, 'identity': {'device': 1, 'inode': 1},
                        'path_facts': {'subagent': False, 'parent': None}, 'archive_control': archive}]}
                phases = [phase(a), phase(b)]
                layout = _index_inputs.prepare(phases, root / 'materialized')
                self.assertEqual(layout['scratch_to_original'][layout['paths']['/declared/root/project/source.jsonl']],
                                 '/declared/root/project/source.jsonl')
                conn = db.open_index(root / 'databases')
                try:
                    for number, item in enumerate(phases):
                        materialized = _index_inputs.materialize(item, layout, database_output=root / 'databases', storage_root=root)
                        entry = materialized['files'][0]
                        result = index_sample(conn, entry['path'], number + 1, read_path=entry['read_path'])
                        if number == 1:
                            if archive:
                                self.assertEqual(result['replay'], 'diverged')
                            else:
                                self.assertTrue(result['prefix_changed'])
                finally:
                    conn.close()

    def test_comparison_fails_on_each_non_operational_column(self):
        self.assertTrue(callable(getattr(_index_compare,'compare',None)), 'row comparison is not implemented')
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); a=db.open_index(root/'a'); b=db.open_index(root/'b')
            try:
                for connection in (a,b):
                    connection.execute("insert into files (harness,path,inode,size,mtime_ms,indexed_at_ms) values ('claude-code','/logical',1,0,0,1)")
                    connection.commit()
                self.assertTrue(_index_compare.compare(root/'a/index.sqlite',root/'b/index.sqlite')['equal'])
                columns=[row for row in a.execute('pragma table_info(files)') if row[1] not in ('file_id','indexed_at_ms','extractors','parser_state')]
                for _,column,kind,_,_,_ in columns:
                    with self.subTest(column=column):
                        original=b.execute('select "'+column+'" from files').fetchone()[0]
                        changed='changed' if kind=='TEXT' else 99
                        b.execute('update files set "'+column+'"=?',(changed,));b.commit()
                        if column == 'side_inputs':
                            with self.assertRaisesRegex(ValueError, 'Claude.*side_inputs'):
                                _index_compare.compare(root/'a/index.sqlite',root/'b/index.sqlite')
                        else:
                            self.assertFalse(_index_compare.compare(root/'a/index.sqlite',root/'b/index.sqlite')['equal'])
                        b.execute('update files set "'+column+'"=?',(original,));b.commit()
            finally:a.close();b.close()

    def test_parent_self_rss_is_not_outer_waited_child_peak(self):
        import subprocess,sys
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            env={'PATH':'/usr/bin:/bin','HOME':str(root),'LC_ALL':'C','PYTHONDONTWRITEBYTECODE':'1'}
            program="import resource,subprocess,sys,json; subprocess.run([sys.executable,'-c','x=bytearray(96*1024*1024)'],check=True); print(json.dumps({'self':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,'child':resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss}))"
            result=subprocess.run(['/usr/bin/time','-f','%M','-o',str(root/'outer'),sys.executable,'-B','-S','-c',program],env=env,capture_output=True,text=True,timeout=20,check=True)
            metrics=json.loads(result.stdout)
            self.assertGreater(metrics['child'],metrics['self']*2)
            self.assertGreaterEqual(int((root/'outer').read_text()),metrics['child'])

    def test_import_route_uses_same_public_validator(self):
        from obs.decoder.index import IndexClient
        from support.index_facts import ROOT
        from obs.decoder import pinned_revision
        revision = pinned_revision(ROOT)
        with tempfile.TemporaryDirectory() as name:
            with IndexClient({'PATH':'/usr/bin:/bin','HOME':name},ROOT,revision,roots=[],route='import',harnesses=('claude-code', 'codex')) as client:
                self.assertEqual(client.commit,revision)
                with self.assertRaises(DecoderError):list(client.events({'path':'/missing','size':0,'identity':{'device':0,'inode':0}}))

    def test_materialization_shares_identity_and_preserves_replacement_and_tail(self):
        from obs.pilots import _index_inputs
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);blob0=root/'t0';blob1=root/'t1';blob0.write_bytes(b'a\npart');blob1.write_bytes(b'a\npartial\n')
            def phase(blob,inode):
                return {'roots':[{'harness':'claude-code','path':'/logical'}],'files':[{'path':'/logical/child','blob':str(blob),'size':blob.stat().st_size,'sha256':_index_inputs.digest(blob),
                    'mtime_ns':123456789,'identity':{'device':1,'inode':inode},'status':'captured'}]}
            a,b=phase(blob0,1),phase(blob1,1);c=phase(blob1,2)
            layout=_index_inputs.prepare([a,b,c],root/'materialized')
            values=[]
            for item in (a,b,a,b,c,c):
                materialized=_index_inputs.materialize(item,layout,database_output=root/'dbs',storage_root=root)
                entry=materialized['files'][0];values.append(entry['identity'])
                self.assertEqual(Path(entry.get('read_path') or entry['path']).read_bytes(),Path(item['files'][0]['blob']).read_bytes())
                self.assertEqual(Path(entry.get('read_path') or entry['path']).stat().st_mtime_ns,123456789)
            self.assertEqual(values[0:4],[values[0]]*4)
            self.assertNotEqual(values[3],values[4]);self.assertEqual(values[4],values[5])

    def test_exact_flush_explanation_rejects_wrong_day_and_extra_nonusage(self):
        from obs.pilots import _index_compare
        event={'path':'/logical','session_id':'s','response_id':'r','at_ms':1,'day':'2026-01-01','inputs':{'a':True,'b':False}}
        explanation=_index_compare.explain_flushes({'/logical':[event]},{'/logical':[event,event]})
        self.assertEqual(len(explanation['extra_flushes']),1)
        self.assertEqual(sorted((row['seen_delta'],row['present_delta']) for row in explanation['vectors']),[(1,0),(1,1)])
        diagnostic={'allowed':True,'old_oracle_vectors':explanation['vectors']}
        self.assertTrue(_index_compare.matches_explanation(diagnostic,explanation))
        import copy
        bad=copy.deepcopy(diagnostic);bad['old_oracle_vectors'][0]['key']['day']='2026-01-02'
        self.assertFalse(_index_compare.matches_explanation(bad,explanation))
        with self.assertRaisesRegex(ValueError,'absent'):
            _index_compare.explain_flushes({'/logical':[event]},{'/logical':[]})

    def test_all_session_derived_columns_and_file_ids_compare_by_path(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);connections=[db.open_index(root/side) for side in ('a','b')]
            try:
                tables=[]
                # Columns under a CHECK constraint take two of their allowed values.
                checked={('compaction_events','class'):('unknown','idle_observed')}
                for table, in connections[0].execute("select name from sqlite_master where type='table'"):
                    columns=list(connections[0].execute('pragma table_info("'+table+'")'))
                    if table!='files' and any(row[1]=='file_id' for row in columns):tables.append((table,columns))
                for conn,ident in zip(connections,(1,77)):
                    conn.execute("insert into files (file_id,harness,path,inode,size,mtime_ms,indexed_at_ms) values (?,'claude-code','/logical',1,0,0,1)",(ident,))
                    for table,columns in tables:
                        values=[ident if row[1]=='file_id' else checked[table,row[1]][0] if (table,row[1]) in checked
                                else 'original' if row[2]=='TEXT' else 1 for row in columns]
                        conn.execute('insert into "'+table+'" values ('+','.join('?' for _ in values)+')',values)
                    conn.commit()
                self.assertTrue(_index_compare.compare(root/'a/index.sqlite',root/'b/index.sqlite')['equal'])
                for table,columns in tables:
                    for _,column,kind,_,_,_ in columns:
                        if column=='file_id':continue
                        with self.subTest(table=table,column=column):
                            original='original' if kind=='TEXT' else 1
                            changed='changed' if kind=='TEXT' else 9
                            original,changed=checked.get((table,column),(original,changed))
                            connections[1].execute('update "'+table+'" set "'+column+'"=?',(changed,));connections[1].commit()
                            self.assertFalse(_index_compare.compare(root/'a/index.sqlite',root/'b/index.sqlite')['equal'])
                            connections[1].execute('update "'+table+'" set "'+column+'"=?',(original,));connections[1].commit()
            finally:
                for conn in connections:conn.close()

    def test_import_rejects_child_rss_and_bad_typed_facts(self):
        from obs.decoder.index import IndexClient
        from support.index_facts import ROOT
        from obs.decoder import pinned_revision
        PRODUCER = pinned_revision(ROOT)
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaisesRegex(DecoderError,'separate child'):
                IndexClient({'PATH':'/usr/bin:/bin','HOME':name},ROOT,PRODUCER,roots=[],route='import',child_rss_out=Path(name)/'rss', harnesses=('claude-code', 'codex'))
            values=frames();next(value for value in values if value.get('object')=='index_event')['eligible']='wrong'
            client=wire_client([values]);client.route='import'
            with self.assertRaisesRegex(DecoderError,'typed facts'):list(client.events(source()))

    def test_comparison_never_creates_missing_database(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);existing=db.open_index(root/'old');existing.close()
            with self.assertRaises(FileNotFoundError):_index_compare.compare(root/'old/index.sqlite',root/'missing.sqlite')
            self.assertFalse((root/'missing.sqlite').exists())

    def test_historical_flush_can_introduce_original_day_presence_keys(self):
        from obs.pilots import _index_compare
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            for side in ('old-full','old-replay','new-full','new-replay'):
                conn=db.open_index(root/side)
                try:
                    conn.execute("insert into files (file_id,harness,path,inode,size,mtime_ms,indexed_at_ms) values (1,'claude-code','/logical',1,0,0,1)")
                    conn.execute("insert into field_presence values (1,'claude-code','s','2026-01-02','applied:usage','input:x',1,1)")
                    if side.endswith('replay'):
                        conn.execute("insert into field_presence values (1,'claude-code','s','2026-01-01','applied:usage','input:x',1,0)")
                    conn.commit()
                finally:conn.close()
            result=_index_compare.historical(*(root/side/'index.sqlite' for side in ('old-full','old-replay','new-full','new-replay')))
            self.assertTrue(result['allowed'])
            self.assertEqual(result['stage3_prerequisite'],'FAILED')
            self.assertEqual(result['old_oracle_vectors'][0]['key']['day'],'2026-01-01')
            self.assertEqual(result['old_oracle_vectors'][0]['present_delta'],0)
            event={'path':'/logical','session_id':'s','response_id':'r','at_ms':1,'day':'2026-01-01','inputs':{'x':False}}
            final={**event,'day':'2026-01-02','inputs':{'x':True}}
            explanation=_index_compare.explain_flushes({'/logical':[final]},{'/logical':[event,final]})
            self.assertTrue(_index_compare.matches_explanation(result,explanation))

    def test_read_only_sources_survive_repeated_materialization_and_t1_only_resets(self):
        import os,stat
        from obs.pilots import _index_inputs
        for mode in (0o444,0o400):
            for t1_only in (False,True):
                with self.subTest(mode=oct(mode),t1_only=t1_only),tempfile.TemporaryDirectory() as name:
                    root=Path(name);originals=root/'originals';originals.mkdir();blobs=root/'blobs';blobs.mkdir()
                    immutable={};entries=[]
                    for number,data in enumerate((b'complete\npartial',b'complete\npartial completed\n')):
                        for parent in (originals,blobs):
                            path=parent/str(number);path.write_bytes(data);os.chmod(path,mode)
                            os.utime(path,ns=(123456780+number,123456780+number))
                            immutable[path]=(data,stat.S_IMODE(path.stat().st_mode),path.stat().st_mtime_ns)
                        entries.append({'path':'/original/projects/p/source.jsonl','blob':str(blobs/str(number)),
                            'size':len(data),'sha256':_index_inputs.digest(blobs/str(number)),'mtime_ns':123456780+number,
                            'identity':{'device':1,'inode':2 if t1_only else 1},'mode':mode,'status':'captured'})
                    before={'roots':[{'harness':'claude-code','path':'/original/projects'}],'files':[] if t1_only else [entries[0]]}
                    after={**before,'files':[entries[1]]};layout=_index_inputs.prepare([before,after],root/'shared')
                    identities={}
                    try:
                        for phase in (before,after,before,after,after,before,after):
                            materialized=_index_inputs.materialize(phase,layout,database_output=root/'dbs',storage_root=root)
                            for entry in materialized['files']:
                                physical=Path(entry.get('read_path') or entry['path']);info=physical.stat()
                                self.assertEqual(physical.read_bytes(),Path(entry['blob']).read_bytes())
                                self.assertEqual(stat.S_IMODE(info.st_mode),mode)
                                self.assertEqual(info.st_mtime_ns,entry['mtime_ns'])
                                self.assertEqual(identities.setdefault(entry['original_path'],info.st_ino),info.st_ino)
                    finally:
                        for path,(data,original_mode,mtime_ns) in immutable.items():
                            self.assertEqual(path.read_bytes(),data)
                            self.assertEqual(stat.S_IMODE(path.stat().st_mode),original_mode)
                            self.assertEqual(path.stat().st_mtime_ns,mtime_ns)


class InputGuards(unittest.TestCase):
    def test_loaded_manifest_preserves_path_and_source_hash_guards(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root / 'source'
            source.write_bytes(b'opaque\n')
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'schema': 'obs-index-pilot/1', 'complete': True,
                'files': [{'status': 'captured', 'blob': str(source), 'size': source.stat().st_size,
                           'sha256': '0' * 64}]}))
            with self.assertRaisesRegex(ValueError, 'bytes changed'):
                _index_inputs.load(manifest)
            for output in (root, source, source / 'inside'):
                with self.subTest(output=output), self.assertRaises(ValueError):
                    _index_inputs.output_path(output, root, [source])


class FlushTraceTests(unittest.TestCase):
    def declaration(self):
        return {'fields': {'response.usage.' + name: {'coverage_keys': ['applied:usage/input:' + native]}
            for name, native in [('input_uncached', 'input_tokens'), ('cache_write', 'cache_creation_input_tokens'),
                ('cache_read', 'cache_read_input_tokens'), ('output', 'output_tokens'), ('thinking', 'thinking_tokens')]},
            'applied': {'usage': ['input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens',
                                  'output_tokens', 'thinking_tokens']}}

    @contextmanager
    def observed(self, inputs=None, *, corrupt=None):
        """Normalized public counting facts; no native record interpretation."""
        from obs.commands import _index_cutover_worker as worker
        from obs.decoder.index import IndexClient
        complete = {}
        original = IndexClient.events
        inputs = inputs or {name: False for name in self.declaration()['applied']['usage']}
        def events(client, source):
            yield from original(client, source)
            complete[client] = {'path': source['path'], 'usage': [dict(
                session_id='control', day='2026-11-11', inputs=dict(inputs))]}
            if corrupt:
                corrupt(complete[client])
        @contextmanager
        def observer(directory):
            with patch.object(IndexClient, 'events', events):
                yield complete
        with patch.object(worker, '_presence_observer', observer):
            yield

    def test_trace_uses_actual_presence_when_normalization_loses_it(self):
        from obs.commands._index_cutover_worker import _flush_trace
        inputs = {name: name in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
                  for name in self.declaration()['applied']['usage']}
        values = frames()
        for value in values:
            if value['object'] == 'coverage':
                for row in value['fields']:
                    if row['record_kind'] == 'applied:usage':
                        row['present'] = int(inputs[row['field'].removeprefix('input:')])
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); physical=root/'opaque'; physical.write_text('opaque\n')
            trace=root/'trace.json'; conn=db.open_index(root/'state')
            try:
                with self.observed(inputs), _flush_trace(trace, self.declaration()):
                    db.index_file(conn, 'claude-code', physical,
                                  IndexAdapter(wire_client([values]), {**source(), 'path':str(physical)}, declaration=DECLARATIONS['claude-code']), 1)
                self.assertEqual(json.loads(trace.read_text())[str(physical)][0]['inputs'], inputs)
                self.assertEqual(conn.execute('SELECT context_tokens FROM turns').fetchone(), (0,))
            finally:
                conn.close()

    def test_trace_passes_agy_files_through_the_same_old_client(self):
        """An old decoder build decodes Claude and agy through one client; only Claude is traced."""
        from obs.commands._index_cutover_worker import _flush_trace
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); claude = root / 'claude'; agy = root / 'agy'
            claude.write_text('opaque\n'); agy.write_text('opaque\n')
            trace = root / 'trace.json'; conn = db.open_index(root / 'state')
            try:
                additional = frames()  # Normalized facts relabelled as the other decoded harness.
                for value in additional:
                    if 'harness' in value:
                        value['harness'] = 'agy'
                    if value['object'] == 'file_start':
                        value['place']['harness'] = 'agy'
                client = wire_client([additional, frames()])
                client.harnesses = ('claude-code', 'agy')
                with self.observed(), _flush_trace(trace, self.declaration()):
                    db.index_file(conn, 'agy', agy, IndexAdapter(client, {**source(), 'path': str(agy)},
                                                                  declaration=DECLARATIONS['agy']), 1)
                    db.index_file(conn, 'claude-code', claude, IndexAdapter(client, {**source(), 'path': str(claude)},
                                                                            declaration=DECLARATIONS['claude-code']), 1)
                self.assertEqual(set(json.loads(trace.read_text())), {str(claude)})
                self.assertEqual(conn.execute('SELECT harness FROM files ORDER BY harness').fetchall(),
                                 [('agy',), ('claude-code',)])
            finally:
                conn.close()

    def test_trace_counts_successful_normalized_flush_once_after_restart(self):
        from obs.commands._index_cutover_worker import _flush_trace
        original = IndexAdapter.parse
        attempts = []
        def parse(adapter, lines, state):
            attempts.append(1)
            adapter.client = wire_client([frames()])
            yield from original(adapter, lines, state)
            if len(attempts) == 1:
                raise db.Restart('discard this completed parse attempt', {})
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); physical = root / 'opaque'; physical.write_text('opaque\n')
            trace = root / 'trace.json'
            conn = db.open_index(root / 'state')
            try:
                with self.observed(), patch.object(IndexAdapter, 'parse', parse), _flush_trace(trace, self.declaration()):
                    db.index_file(conn, 'claude-code', physical, IndexAdapter(None, {**source(), 'path':str(physical)}, declaration=DECLARATIONS['claude-code']), 1)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(json.loads(trace.read_text()), {str(physical): [{
                    'path': str(physical), 'session_id': 'control', 'response_id': 'size',
                    'at_ms': 1794441540000, 'day': '2026-11-11', 'inputs': {
                        'input_tokens': False, 'cache_creation_input_tokens': False,
                        'cache_read_input_tokens': False, 'output_tokens': False, 'thinking_tokens': False}}]})
            finally:
                conn.close()

    def test_trace_rejects_coverage_not_explained_by_observed_flushes(self):
        from obs.commands._index_cutover_worker import _flush_trace
        for mode in ('extra-count', 'wrong-presence', 'failed-parse'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                root = Path(name); physical = root / 'opaque'; physical.write_text('opaque\n')
                trace = root / 'trace.json'
                values = frames()
                usage = next(row for value in values if value['object'] == 'coverage'
                             for row in value['fields'] if row['record_kind'] == 'applied:usage')
                if mode == 'extra-count': usage['seen'] += 1
                if mode == 'wrong-presence': usage['present'] += 1
                if mode == 'failed-parse': values[-2]['count'] += 1
                conn = db.open_index(root / 'state')
                try:
                    with self.assertRaises((ValueError, DecoderError)):
                        with self.observed(), _flush_trace(trace, self.declaration()):
                            db.index_file(conn, 'claude-code', physical,
                                          IndexAdapter(wire_client([values]), {**source(), 'path':str(physical)}, declaration=DECLARATIONS['claude-code']), 1)
                    self.assertFalse(trace.exists(), 'unsuccessful attempt published a trace')
                finally:
                    conn.close()

    def test_trace_rejects_missing_mixed_or_unordered_presence_and_failed_insertion(self):
        import sqlite3
        from obs.commands._index_cutover_worker import _flush_trace
        for mode in ('missing', 'path', 'session', 'day', 'inputs', 'duplicate', 'insertion'):
            def corrupt(facts):
                if mode == 'missing': facts['usage'].clear()
                if mode == 'path': facts['path'] = '/other'
                if mode == 'session': facts['usage'][0]['session_id'] = 'other'
                if mode == 'day': facts['usage'][0]['day'] = '2026-11-12'
                if mode == 'inputs': facts['usage'][0]['inputs']['unknown'] = True
                if mode == 'duplicate': facts['usage'].append(facts['usage'][0])
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                root=Path(name); physical=root/'opaque'; physical.write_text('opaque\n')
                trace=root/'trace.json'; conn=db.open_index(root/'state')
                if mode == 'insertion':
                    conn.execute("CREATE TRIGGER refuse_turn BEFORE INSERT ON turns BEGIN SELECT RAISE(ABORT,'refuse test insertion'); END")
                try:
                    with self.assertRaises((ValueError,sqlite3.IntegrityError)):
                        with self.observed(corrupt=corrupt), _flush_trace(trace, self.declaration()):
                            db.index_file(conn,'claude-code',physical,
                                          IndexAdapter(wire_client([frames()]),{**source(),'path':str(physical)},declaration=DECLARATIONS['claude-code']),1)
                    self.assertFalse(trace.exists(), 'rejected facts published a trace')
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM files').fetchone(),(0,))
                finally:
                    conn.close()

    def test_trace_requires_complete_unique_declared_usage_bindings(self):
        from obs.commands._index_cutover_worker import _flush_trace
        for mode in ('missing', 'duplicate', 'extra'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as name:
                declaration = self.declaration()
                if mode == 'missing': del declaration['fields']['response.usage.output']
                if mode == 'duplicate':
                    declaration['fields']['response.usage.output']['coverage_keys'] = ['applied:usage/input:input_tokens']
                if mode == 'extra': declaration['applied']['usage'].append('unobserved')
                with self.assertRaisesRegex(ValueError, 'usage.*binding'):
                    with _flush_trace(Path(name) / 'trace.json', declaration):
                        self.fail('invalid coverage declaration accepted')


class PresenceRequestTests(unittest.TestCase):
    def test_complete_public_facts_bind_source_request_and_declared_booleans(self):
        import hashlib
        from types import SimpleNamespace
        from obs.commands._index_cutover_worker import _presence_request
        client=SimpleNamespace(root=Path('/producer'), commit='revision', version='18', roots=[])
        entry={'path':'/source', 'size':7, 'identity':{'device':1,'inode':2}}
        request={'id':1,'files':[entry],'roots':[],'extract':'index','cross_file':False,'raw':False,'text':True}
        prefix={'request':1,'file':0,'path':'/source'}
        facts=[{'object':'request','request':1,'root':'/producer',
                'decoder':{'revision':'revision','version':'18'},
                'sha256':hashlib.sha256(json.dumps(request,sort_keys=True).encode()).hexdigest()},
               {**prefix,'object':'file_start'},
               {**prefix,'object':'applied','session_id':'session','day':'2026-11-11','site':'usage','inputs':{'counter':True}},
               {**prefix,'object':'file_end','status':'ok','restart':False},
               {'object':'request_end','request':1,'files':1}]
        expected={'path':'/source','usage':[{'session_id':'session','day':'2026-11-11','inputs':{'counter':True}}]}
        self.assertEqual(_presence_request(facts, client, entry, 1, [dict(entry)]), expected)
        # The client strips its own keys (the expected harness) from the caller's source.
        self.assertEqual(_presence_request(facts, client, {**entry,'harness':'claude-code'}, 1, [dict(entry)]),
                         expected)
        for label, sent in [
            ('added',[{**entry,'state':{}}]),
            ('changed',[{**entry,'size':8}]),
            ('path',[{**entry,'path':'/other'}]),
            ('files',[dict(entry),dict(entry)]),
        ]:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError,'old presence request/source framing'):
                    _presence_request(facts,client,entry,1,sent)
        for label, change in [
            ('revision',lambda x:x[0]['decoder'].update(revision='other')),
            ('root',lambda x:x[0].update(root='/other')),
            ('request',lambda x:x[0].update(request=2)),
            ('source',lambda x:x[0].update(sha256='wrong')),
            ('file',lambda x:x[2].update(file=1)),
            ('path',lambda x:x[2].update(path='/other')),
            ('site',lambda x:x[2].update(site='other')),
            ('not-bool',lambda x:x[2]['inputs'].update(counter=1)),
            ('no-start',lambda x:x.pop(1)),
            ('no-end',lambda x:x.pop(-2)),
            ('fault',lambda x:x[-2].update(status='error')),
            ('extra',lambda x:x.append(x[-1])),
        ]:
            with self.subTest(label=label):
                changed=copy.deepcopy(facts);change(changed)
                with self.assertRaisesRegex(ValueError,'old presence'):
                    _presence_request(changed,client,entry,1,[dict(entry)])


class CaptureTests(unittest.TestCase):
    def test_held_source_capture_and_sqlite_snapshot_include_wal(self):
        from obs.pilots import _index_inputs as inputs
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            source = root / 'source'; source.write_bytes(b'one\ntwo\npartial')
            row = inputs.capture_file(source, root / 'blob')
            self.assertEqual((row['size'], row['complete_records']), (15, 2))
            self.assertEqual((root / 'blob').read_bytes(), source.read_bytes())
            with sqlite3.connect(root / 'facts') as conn:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('CREATE TABLE fact(value)')
                conn.execute('INSERT INTO fact VALUES(1)'); conn.commit()
                captured = inputs.capture_sqlite(root / 'facts', root / 'copy')
                self.assertEqual(captured['sha256'], inputs.digest(root / 'copy'))
                with sqlite3.connect(root / 'copy') as copied:
                    self.assertEqual(copied.execute('SELECT * FROM fact').fetchall(), [(1,)])
                copied.close()
            conn.close()

    def test_side_input_materialization_uses_only_declared_paths_and_checked_bytes(self):
        from obs.pilots import index_cutover as cutover
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); blob = root / 'facts'; blob.write_bytes(b'facts')
            capture = {'roots': [{'harness': 'agy', 'path': '/source/additional/brain'}],
                       'files': [], 'side_inputs': [{'path': '/source/additional/facts',
                       'blob': str(blob), 'sha256': hashlib.sha256(b'facts').hexdigest()}]}
            layout = cutover._layout([capture], root / 'out', '/source', [])
            cutover._materialize(capture, {}, layout, root / 'out', 0)
            target = Path(layout['side_paths']['/source/additional/facts'])
            self.assertEqual(target.read_bytes(), b'facts')
            blob.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                cutover._materialize(capture, {}, layout, root / 'out', 0)
