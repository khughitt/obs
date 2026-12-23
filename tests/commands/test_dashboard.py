from support.harness_metadata import DECLARATIONS
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs import cli
from obs.dashboard import snapshot
from obs.index import db
from support.dashboard_fixtures import NOW, mixed, open_fixture, empty_resolve


class Dashboard(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.state=self.root/'obs';self.out=self.root/'page'
        self.env={'PATH':os.environ['PATH'],'HOME':str(self.root),
                  'XDG_CONFIG_HOME':str(self.root/'config'),'TZ':'America/New_York'}
        conn=open_fixture(self.state)
        try:
            mixed(conn);conn.commit()
        finally:
            conn.close()
        result=snapshot.build(self.state,self.out,NOW,30,self.env,'fixture',run_names=empty_resolve, declarations=DECLARATIONS)
        self.assertEqual(result['errors'],{})

    def run_obs(self, *args):
        out,err=io.StringIO(),io.StringIO()
        argv=['obs','--state-dir',str(self.state),'dashboard',*args,'--out',str(self.out)]
        with patch.dict(os.environ,self.env,clear=True),patch('sys.argv',argv), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            try:
                status=cli.main()
            except SystemExit as e:
                status=e.code
        return status,out.getvalue(),err.getvalue()

    def test_each_view_runs_through_the_cli(self):
        for command, first in (('summary','╭─ obs · STALE · index age unknown · last 24h'),('tasks','recurrences:'),
                               ('attention','drift:'),('changes','changes:')):
            with self.subTest(command=command):
                status,out,err=self.run_obs(command,'--pretty')
                self.assertEqual(status,0,err)
                self.assertTrue(out.splitlines()[0].startswith(first),out)
                self.assertNotIn('\x1b',out)

    def test_each_view_emits_one_json_object(self):
        for command,key in (('summary','health'),('tasks','recurrences'),
                             ('attention','drift'),('changes','markers')):
            with self.subTest(command=command):
                status,out,err=self.run_obs(command,'--json')
                self.assertEqual(status,0,err)
                result=json.loads(out)
                self.assertIsInstance(result,dict)
                self.assertIn(key,result)

    def test_summary_windows_and_changes_default(self):
        for window in ('24h','7d','30d'):
            status,out,err=self.run_obs('summary','--window',window,'--json')
            self.assertEqual(status,0,err)
            h=json.loads(out)['health']
            self.assertEqual((h['window'],h['end_ms']),(window,NOW))
        status,out,err=self.run_obs('changes','--json')
        self.assertEqual(status,0,err)
        self.assertEqual(json.loads(out)['window'],'7d')

    def test_invalid_windows_exit_two(self):
        for command,window in (('summary','1d'),('changes','24h')):
            status,out,err=self.run_obs(command,'--window',window)
            self.assertEqual((status,out),(2,''))
            self.assertIn('invalid choice',err)

    def test_review_reads_published_views_without_a_service_manager(self):
        self.env['PATH'] = str(self.root)   # neither systemctl nor journalctl
        status, out, err = self.run_obs('review', '--since', '2026-09-20', '--json')
        self.assertEqual((status, err), (0, ''))
        result = json.loads(out)
        self.assertEqual((result['since'], result['index']['status'], result['timers']), ('2026-09-20', 'ok', None))
        self.assertEqual(result['runs'], {'failed': None, 'longest_streak': None,
                                          'unknown': 'journalctl: FileNotFoundError'})
        status, out, err = self.run_obs('review', '--since', '2026-09-20', '--pretty')
        self.assertEqual((status, err), (0, ''))
        self.assertTrue(out.startswith('review: '), out)
        self.assertIn('drift: missing, incomplete, stale, open ?', out)

    def test_review_requires_a_date(self):
        for args in ((), ('--since', 'yesterday')):
            status, out, err = self.run_obs('review', *args)
            self.assertEqual((status, out), (2, ''))
            self.assertIn('--since', err)

    def test_attention_all_is_accepted(self):
        status,out,err=self.run_obs('attention','--all')
        self.assertEqual(status,0,err)
        self.assertIn('drift:',out)

    def test_read_views_never_open_the_index(self):
        with patch.object(db,'open_index_readonly',side_effect=AssertionError('unexpected index read')):
            for command in ('summary','tasks','attention','changes'):
                status,out,err=self.run_obs(command,'--json')
                self.assertEqual(status,0,err)
                json.loads(out)

    def test_old_and_missing_snapshots_name_the_rebuild(self):
        snap=snapshot.read_snapshot(self.out)
        snap['tables']={k:v for k,v in snap['tables'].items() if not k.startswith('health_')}
        (self.out/'snapshot.js').write_text(snapshot.encode(snap))
        for command in ('summary','changes'):
            status,out,err=self.run_obs(command)
            self.assertEqual(status,0,err)
            self.assertIn('obs dashboard build',out)
        (self.out/'snapshot.js').unlink()
        for command in ('summary','changes','tasks'):
            status,out,err=self.run_obs(command)
            self.assertEqual(status,0,err)
            self.assertIn('obs dashboard build',out)
