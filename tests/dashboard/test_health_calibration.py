import hashlib
import importlib.util
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from support.dashboard_fixtures import NOW, add_file, add_session, add_turn, open_fixture
from support.health_render import payload

SCRIPT=Path(__file__).resolve().parents[2]/'scripts/health_calibration.py'
spec=importlib.util.spec_from_file_location('health_calibration',SCRIPT)
calibration=importlib.util.module_from_spec(spec)
spec.loader.exec_module(calibration)


class Calibration(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.state=self.root/'state'
        self.env={'PATH':os.environ['PATH'],'HOME':str(self.root),
                  'XDG_CONFIG_HOME':str(self.root/'config'),'TZ':'America/New_York'}
        conn=open_fixture(self.state)
        try:
            for i in range(1,9):
                add_file(conn,i,'claude-code')
                add_session(conn,i,'claude-code',f's{i}','demo',NOW-3600000,
                            NOW+1000 if i==7 else NOW-1000,
                            parent='s6' if i==7 else None,subagent=int(i==7),
                            interactive=0 if i in (7,8) else 1,
                            entrypoint='sdk-cli' if i==8 else 'cli')
                if i<7:
                    add_turn(conn,i,'claude-code',f's{i}',f'r{i}',1,NOW-1800000)
            conn.commit()
        finally:
            conn.close()

    def test_one_day_build_reports_colours_and_unsettled_roots_without_writing_the_index(self):
        path=self.state/'index.sqlite'
        before=hashlib.sha256(path.read_bytes()).hexdigest()
        report=calibration.calibrate(self.state,self.root/'out',NOW,1,self.env)
        self.assertTrue(report['complete'])
        self.assertEqual(report['index_sha256'],before)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)
        self.assertEqual(len(report['days']),1)
        day=report['days'][0]
        self.assertEqual((day['day'],day['rows'],day['sessions'],day['unsettled_roots']),
                         ('2026-09-26',1,5,1))
        self.assertEqual(sum(day['coloured'].values()),0)
        counts={(r['harness'],r['entrypoint'],r['interactive']):r['roots'] for r in day['root_counts']}
        self.assertEqual(counts,{('claude-code','cli',1):6,('claude-code','sdk-cli',0):1})
        saved=json.loads((self.root/'out/calibration.json').read_text())
        self.assertEqual(saved,report)

    def test_colour_counts_include_rows_and_hooks(self):
        health=payload()['health']
        health['rows'][0]['cells']['turns']['state']='high'
        health['hooks'][0]['hook_ms']['state']='low'
        self.assertEqual(calibration.colour_counts(health),
                         {'high':1,'low':1,'far_high':0,'far_low':0})

    def test_rows_count_small_current_cohorts_but_not_historical_only_models(self):
        conn=sqlite3.connect(self.state/'index.sqlite')
        try:
            for number,model,start in ((9,'small',NOW-3600000),
                                       (10,'history-only',NOW-3*86400000)):
                add_file(conn,number,'claude-code')
                add_session(conn,number,'claude-code',f's{number}','demo',start,start+1000,
                            model=model)
                add_turn(conn,number,'claude-code',f's{number}',f'r{number}',1,start+500,
                         model=model)
            conn.commit()
        finally:
            conn.close()
        before=hashlib.sha256((self.state/'index.sqlite').read_bytes()).hexdigest()
        report=calibration.calibrate(self.state,self.root/'small',NOW,1,self.env)
        day=report['days'][0]
        self.assertEqual((day['rows'],day['sessions']),(2,6))
        self.assertIn('nonempty harness/model cohorts',report['method'])
        self.assertEqual(sum(day['coloured'].values()),0)
        self.assertEqual(hashlib.sha256((self.state/'index.sqlite').read_bytes()).hexdigest(),before)

    def test_output_inside_the_input_state_is_refused(self):
        with self.assertRaisesRegex(ValueError,'outside'):
            calibration.calibrate(self.state,self.state/'dashboard',NOW,1,self.env)
        self.assertFalse((self.state/'dashboard').exists())

    def test_an_existing_output_is_preserved(self):
        out=self.root/'out';out.mkdir();(out/'keep').write_text('evidence')
        with self.assertRaises(FileExistsError):
            calibration.calibrate(self.state,out,NOW,1,self.env)
        self.assertEqual((out/'keep').read_text(),'evidence')

    def test_an_input_changed_during_the_run_is_not_accepted(self):
        real=calibration.snapshot.health_tables
        def changed(*args,**kwargs):
            result=real(*args,**kwargs)
            conn=sqlite3.connect(self.state/'index.sqlite')
            try:
                conn.execute('INSERT INTO index_runs (started_ms,finished_ms,complete) VALUES (1,2,1)')
                conn.commit()
            finally:
                conn.close()
            return result
        with patch.object(calibration.snapshot,'health_tables',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'input index changed'):
                calibration.calibrate(self.state,self.root/'changed',NOW,1,self.env)
        self.assertFalse(json.loads((self.root/'changed/calibration.json').read_text())['complete'])
