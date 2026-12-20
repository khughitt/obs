"""Usage-trend CLI validation, clock semantics and read-only output paths."""
from support.harness_metadata import DECLARATIONS
import contextlib
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.decoder import DecoderError
from obs import cli
from obs.index import db
from obs.reports import runner, usage_trend
from support.dashboard_fixtures import open_fixture
from support.usage_trend_fixture import TZ,START,NOW,session

SGR=re.compile(r'\x1b\[[0-9;]*m')


def tasks_projects(rows,returncode=0):
    def run(argv,**kwargs):
        return subprocess.CompletedProcess(argv,returncode,json.dumps({'projects':rows,'warnings':[]}),'boom')
    return run


class UsageCli(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name);self.state=self.root/'obs';home=self.root/'home';home.mkdir()
        self.conn=open_fixture(self.state);self.addCleanup(self.conn.close)
        session(self.conn,1,'root')
        declaration_view = patch('obs.commands.report.metadata.declarations', return_value=DECLARATIONS)
        declaration_view.start()
        self.addCleanup(declaration_view.stop)
        self.env={'PATH':os.environ['PATH'],'HOME':str(home),'USER':'fixture',
                  'XDG_CONFIG_HOME':str(self.root/'config'),'TZ':str(TZ),'COLUMNS':'80'}

    def test_bad_declarations_fail_report_visibly(self):
        with patch('obs.commands.report.metadata.declarations', side_effect=DecoderError('broken declaration')):
            rc, out, err = self.invoke('report', 'usage-trend', '--days', '14', '--json')
        self.assertEqual((rc, out), (1, ''))
        self.assertEqual(json.loads(err)['error']['kind'], 'report_failed')
        self.assertIn('broken declaration', err)

    def test_unaffected_report_does_not_load_declarations(self):
        with patch('obs.commands.report.metadata.declarations', side_effect=AssertionError('loaded declarations')):
            rc, out, err = self.invoke('report', 'skills', '--json')
        self.assertEqual((rc, err), (0, ''))
        self.assertIsInstance(json.loads(out), list)

    def test_named_pretty_report_passes_width_without_changing_json(self):
        rows = [{'id': 'demo-000001', 'worktree': 'long named workspace for a report', 'sessions': 3}]
        self.env['COLUMNS'] = '24'
        with patch('obs.commands.report.runner.run_view', return_value=rows):
            rc, pretty, err = self.invoke('report', 'skills', '--pretty')
            self.assertEqual((rc, err), (0, ''))
            self.assertIn('demo-000001', pretty)
            self.assertIn('sessions: 3', pretty)
            self.assertTrue(all(len(line)<=24 for line in pretty.splitlines()))
            rc, encoded, err = self.invoke('report', 'skills', '--json')
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(json.loads(encoded), rows)

    def test_dashboard_tasks_wraps_titles_but_keeps_json(self):
        from obs.commands.dashboard import render

        payload = {'recurrences': {'stale_records': 0, 'rows': [{
            'task_id': 'demo-000001', 'days_overdue': 4, 'every': 'weekly',
            'due': '2026-11-26', 'title': 'Long task title with several words to wrap',
        }]}, 'revisits': None, 'doc_findings': None, 'long_doing': None}
        with patch('obs.commands.dashboard.snapshot.task_records', return_value=payload), \
                patch.object(render, 'terminal_size', return_value=(33, None)):
            rc, pretty, err = self.invoke('dashboard', 'tasks', '--pretty')
            self.assertEqual((rc, err), (0, ''))
            self.assertIn('demo-000001', pretty)
            self.assertIn(payload['recurrences']['rows'][0]['title'], ' '.join(pretty.split()))
            self.assertTrue(all(len(line)<=33 for line in pretty.splitlines()))
            rc, encoded, err = self.invoke('dashboard', 'tasks', '--json')
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(json.loads(encoded), payload)

    def invoke(self,*args,state=None,tty=False):
        out=io.StringIO();err=io.StringIO()
        out.isatty = lambda: tty
        argv=['obs','--state-dir',str(state or self.state),*args]
        with patch.dict(os.environ,self.env,clear=True),patch.object(sys,'argv',argv),\
             patch('obs.commands.report.time.time_ns',return_value=NOW*1_000_000),\
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            try:rc=cli.main()
            except SystemExit as e:rc=e.code
        return rc,out.getvalue(),err.getvalue()

    def test_json_agrees_with_report_at_resolved_local_day_window(self):
        rc,out,err=self.invoke('report','usage-trend','--days','14','--harness','claude-code','--json')
        self.assertEqual(rc,0,err)
        payload=json.loads(out)
        midnight=int(dt.datetime(2026,11,1,tzinfo=TZ).timestamp()*1000)
        expected=usage_trend.report(self.conn,start_ms=midnight,now_ms=NOW,tz=TZ,harness='claude-code', declarations=DECLARATIONS)
        self.assertEqual(payload,expected)
        self.assertEqual(payload['window']['tz'],'America/New_York')

    def test_pretty_output_includes_all_components(self):
        rc,out,err=self.invoke('report','usage-trend','--days','14','--pretty')
        self.assertEqual(rc,0,err)
        for title in ('Changes','Usage','Composition','Skill summary','Skills','Versions','Diagnostics'):
            self.assertIn(title,out)
        self.assertIn('scoping included',out)

    def test_since_retains_utc_boundary_while_days_uses_local_boundary(self):
        rc,out,err=self.invoke('report','usage-trend','--since','2026-11-02','--json')
        self.assertEqual(rc,0,err)
        p=json.loads(out)
        self.assertEqual(p['window']['start_ms'],int(dt.datetime(2026,11,2,tzinfo=dt.timezone.utc).timestamp()*1000))
        first=next(r for r in p['rows'] if r['harness']=='claude-code')
        self.assertEqual((first['day'],first['partial']),('2026-11-01',True))
        parsed=cli.build_parser().parse_args(['report','usage-trend','--since','14d'])
        self.assertEqual(parsed.since,dt.date.today()-dt.timedelta(days=14))

    def test_week_bucket_is_dispatched(self):
        rc,out,err=self.invoke('report','usage-trend','--days','14','--bucket','week','--json')
        self.assertEqual(rc,0,err)
        self.assertEqual(json.loads(out)['window']['bucket'],'week')

    def test_invalid_options_fail_before_index_open(self):
        invalid=[[],['--days','0'],['--days','-1'],['--days','bad'],
                 ['--days','14','--since','2026-11-01'],['--days','14','--bucket','month'],
                 ['--since','bad'],['--days','14','--task','demo-000001'],
                 ['--days','14','--until','2026-11-13'],['--days','14','--by','actor']]
        for options in invalid:
            with self.subTest(options=options),patch('obs.commands.report.db.open_index_readonly',side_effect=AssertionError('invalid input opened index')):
                rc,out,err=self.invoke('report','usage-trend',*options,'--json')
                self.assertEqual((rc,out),(2,''),err)

    def test_usage_only_options_are_rejected_by_other_views(self):
        for view in ('context','cost','hooks','profile','tests','long_doing'):
            for flags in (['--days','14'],['--bucket','day']):
                with self.subTest(view=view,flags=flags):
                    rc,out,err=self.invoke('report',view,*flags,'--json')
                    self.assertEqual((rc,out),(2,''),err)

    def test_no_write_open_and_no_main_index_mutation(self):
        before=list(self.conn.iterdump())
        with patch('obs.commands.report.db.open_index',side_effect=AssertionError('writable open')):
            rc,out,err=self.invoke('report','usage-trend','--days','14','--json')
        self.assertEqual(rc,0,err)
        self.assertEqual(before,list(self.conn.iterdump()))

    def test_missing_index_fails_on_stderr_without_creating_it(self):
        missing=self.root/'absent'
        rc,out,err=self.invoke('report','usage-trend','--days','7','--json',state=missing)
        self.assertEqual((rc,out),(1,''))
        self.assertEqual(json.loads(err)['error']['kind'],'report_failed')
        self.assertFalse(missing.exists())

    def test_direct_runner_requires_command_assembly(self):
        with self.assertRaisesRegex(ValueError,'assembled'):
            runner.run_view(self.conn,'usage-trend')

    def test_compact_mode_resolution_before_index_open(self):
        for env_format in (None,'json'):
            if env_format:self.env['OBS_FORMAT']=env_format
            else:self.env.pop('OBS_FORMAT',None)
            for flags in (['--json'],[] if env_format else ['--json']):
                with self.subTest(env_format=env_format,flags=flags),patch(
                        'obs.commands.report.db.open_index_readonly',side_effect=AssertionError('opened index')):
                    rc,out,err=self.invoke('report','usage-trend','--days','14','--compact',*flags)
                    self.assertEqual((rc,out),(2,''),err)
                    self.assertIn('--compact requires pretty output',err)
        self.env.pop('OBS_FORMAT',None)
        for flags in ([],['--pretty']):
            rc,out,err=self.invoke('report','usage-trend','--days','14','--compact',*flags)
            self.assertEqual(rc,0,err)
            self.assertIn('Usage overview',out)
            self.assertNotIn('Composition',out)
        self.env['OBS_FORMAT']='json'
        rc,out,err=self.invoke('report','usage-trend','--days','14','--compact','--pretty')
        self.assertEqual(rc,0,err)
        self.assertIn('Usage overview',out)

    def test_compact_other_views_fail_before_dispatch(self):
        for view in runner.PUBLIC_VIEWS:
            if view=='usage-trend':continue
            def unexpected_dispatch(*args):self.fail('dispatched')
            options=(['--task','demo-000001'] if view in ('profile','trace')
                     else ['--receipt','receipt.json'] if view=='lore-context' else [])
            with self.subTest(view=view),patch.dict(cli.HANDLERS,{'report':unexpected_dispatch}):
                rc,out,err=self.invoke('report',view,'--compact',*options)
                self.assertEqual((rc,out),(2,''),err)
                self.assertIn('--compact is only valid for report usage-trend',err)

    def test_compact_uses_one_filtered_readonly_report(self):
        session(self.conn,2,'codex-root',project='b',harness='codex')
        midnight=int(dt.datetime(2026,11,1,tzinfo=TZ).timestamp()*1000)
        before=list(self.conn.iterdump())
        for project,harness in (('a','claude-code'),('b','codex'),('empty','codex')):
            expected=usage_trend.report(self.conn,start_ms=midnight,now_ms=NOW,tz=TZ,
                                        project=project,harness=harness, declarations=DECLARATIONS)
            for width in (60,80,120):
                self.env['COLUMNS']=str(width)
                with self.subTest(project=project,harness=harness,width=width),patch(
                        'obs.commands.report.usage_trend.report',wraps=usage_trend.report) as calculate,patch(
                        'obs.commands.report.db.open_index',side_effect=AssertionError('writable open')):
                    rc,out,err=self.invoke('report','usage-trend','--days','14','--compact',
                                           '--project',project,'--harness',harness)
                    self.assertEqual(rc,0,err)
                    self.assertEqual(out,usage_trend.render(expected,compact=True,width=width)+'\n')
                    self.assertEqual(calculate.call_count,1)
                    self.assertIn('project '+project,out)
                    self.assertIn('sessions 0' if project=='empty' else 'sessions 1',out)
        self.assertEqual(before,list(self.conn.iterdump()))

    def test_compact_missing_index_does_not_create_it(self):
        missing=self.root/'missing-compact-index'
        rc,out,err=self.invoke('report','usage-trend','--days','14','--compact',state=missing)
        self.assertEqual((rc,out),(1,''),err)
        self.assertIn('no index in',err)
        self.assertFalse(missing.exists())

    def test_empty_project_diagnostics_keep_unknown_root_scope(self):
        session(self.conn,2,'orphan',parent='missing',qualified=False)
        session(self.conn,3,'loop',parent='loop',qualified=False,harness='codex')
        for harness,reason in (('claude-code','orphan_child'),('codex','cycle_child')):
            for width in (60,80):
                self.env['COLUMNS']=str(width)
                rc,out,err=self.invoke('report','usage-trend','--days','14','--compact',
                                       '--project','empty','--harness',harness)
                self.assertEqual(rc,0,err)
                self.assertIn('project empty',out)
                self.assertIn('sessions 0 | rated 0',out)
                self.assertIn(reason,out)
                self.assertIn('root project unknown',' '.join(out.split()))
                self.assertLessEqual(len(out.splitlines()),36 if width==60 else 24)


class UsageColor(unittest.TestCase):
    invoke=UsageCli.invoke

    def setUp(self):
        UsageCli.setUp(self)
        session(self.conn,2,'codex-root',harness='codex')

    def test_color_policy_for_full_and_compact(self):
        cases = [
            ([], {}, (False, False)),
            ([], {"OBS_COLOR": "always", "NO_COLOR": ""}, (True, True)),
            ([], {"OBS_COLOR": "always", "NO_COLOR": "0"}, (False, False)),
            ([], {"OBS_COLOR": "auto"}, (False, True)),
            (["--color", "always"], {"OBS_COLOR": "never", "NO_COLOR": "0"}, (True, True)),
            (["--color", "never"], {"OBS_COLOR": "always"}, (False, False)),
            (["--color", "auto"], {"OBS_COLOR": "always"}, (False, True)),
            (["--color", "auto"], {"OBS_COLOR": "never", "NO_COLOR": ""}, (False, True)),
            (["--color", "auto"], {"OBS_COLOR": "always", "NO_COLOR": "0"}, (False, False)),
            (["--color", "auto"], {"OBS_COLOR": "always", "NO_COLOR": "1"}, (False, False)),
        ]
        for layout in ([], ["--compact"]):
            rc, plain, err = self.invoke("report", "usage-trend", "--days", "14", *layout)
            self.assertEqual(rc, 0, err)
            for flags, env, expected in cases:
                for tty, colored in zip((False, True), expected, strict=True):
                    with self.subTest(layout=layout, flags=flags, env=env, tty=tty), patch.dict(self.env, env):
                        rc, out, err = self.invoke("report", "usage-trend", "--days", "14", *layout, *flags, tty=tty)
                        self.assertEqual(rc, 0, err)
                        self.assertEqual("\x1b[" in out, colored)
                        self.assertEqual(SGR.sub("", out), plain)
                        self.assertNotIn("\x1b", err)

    def test_json_never_carries_ansi(self):
        rc,plain,err=self.invoke('report','usage-trend','--days','14','--json')
        self.assertEqual(rc,0,err)
        with patch.dict(self.env,{'OBS_COLOR':'always'}):
            rc,out,err=self.invoke('report','usage-trend','--days','14','--json','--color','always')
        self.assertEqual(rc,0,err)
        self.assertEqual(out,plain)
        self.assertNotIn('\x1b',out)
        json.loads(out)

    def test_curation_color_policy(self):
        report = dict(warnings=[], as_of="2026-02-10T12:00:00+00:00", projects=[
            dict(project=p, retired=False, history="unavailable", detail="offline") for p in ("a", "b")])
        palette = {"a": ("#112233", 23)}
        with patch("obs.commands.report.curation.collect", return_value=report), \
             patch("obs.commands.report.project_colors", return_value=palette) as colors:
            for flags, env, expected in [
                ([], {}, (False, True)),
                ([], {"OBS_COLOR": "never"}, (False, False)),
                ([], {"OBS_COLOR": "always", "NO_COLOR": ""}, (True, True)),
                ([], {"OBS_COLOR": "always", "NO_COLOR": "0"}, (False, False)),
                (["--color", "auto"], {"OBS_COLOR": "always"}, (False, True)),
                (["--color", "auto"], {"NO_COLOR": "1"}, (False, False)),
                (["--color", "always"], {"NO_COLOR": "1", "COLORTERM": "truecolor"}, (True, True)),
                (["--color", "never"], {"OBS_COLOR": "always"}, (False, False)),
            ]:
                for tty, enabled in zip((False, True), expected):
                    with self.subTest(flags=flags, env=env, tty=tty), patch.dict(self.env, env):
                        colors.reset_mock()
                        rc, out, err = self.invoke("report", "curation", "--pretty", *flags, tty=tty)
                        self.assertEqual((rc, err), (0, ""))
                        self.assertEqual(colors.call_count, int(enabled))
                        sgr = "38;2;17;34;51" if "COLORTERM" in env else "38;5;23"
                        self.assertEqual(f"\x1b[{sgr}ma\x1b[0m" in out, enabled)
                        self.assertNotIn("mb\x1b", out)
            colors.reset_mock()
            rc, out, err = self.invoke("report", "curation", "--color", "always", "--json", tty=True)
            self.assertEqual((rc, err), (0, ""))
            self.assertEqual(json.loads(out), report)
            colors.assert_not_called()

    def test_color_other_views_fail_before_dispatch(self):
        for view in runner.PUBLIC_VIEWS:
            if view in ('usage-trend', 'curation'): continue
            def unexpected_dispatch(*args):self.fail('dispatched')
            options=(['--task','demo-000001'] if view in ('profile','trace')
                     else ['--receipt','receipt.json'] if view=='lore-context' else [])
            with self.subTest(view=view),patch.dict(cli.HANDLERS,{'report':unexpected_dispatch}):
                rc,out,err=self.invoke('report',view,'--color','always',*options)
                self.assertEqual((rc,out),(2,''),err)
                self.assertIn('--color is only valid for report usage-trend',err)

    def test_invalid_obs_color_is_a_usage_error_before_index_open(self):
        with patch.dict(self.env,{'OBS_COLOR':'typo'}),patch(
                'obs.commands.report.db.open_index_readonly',side_effect=AssertionError('opened index')):
            rc,out,err=self.invoke('report','usage-trend','--days','14','--color','never')
        self.assertEqual((rc,out),(2,''),err)
        self.assertIn('OBS_COLOR',err)

    def test_project_identity_color_comes_from_tasks_json(self):
        rows=[{'prefix':'a','color':'#112233','color_256':23},{'prefix':'b','color':None}]
        for layout in ([],['--compact']):
            with self.subTest(layout=layout),patch('obs.commands.report.subprocess.run',
                                                    side_effect=tasks_projects(rows)) as run:
                rc,out,err=self.invoke('report','usage-trend','--days','14','--project','a',
                                       '--color','always',*layout)
                self.assertEqual(rc,0,err)
                self.assertIn('\x1b[38;5;23ma\x1b[0m',out)
                self.assertEqual(run.call_args.args[0],['tasks','projects','--json'])
        with patch('obs.commands.report.subprocess.run',side_effect=AssertionError('ran tasks')):
            for flags in (['--color','always'],['--project','a']):
                rc,out,err=self.invoke('report','usage-trend','--days','14',*flags)
                self.assertEqual(rc,0,err)

    def test_tasks_failure_fails_report_without_ansi(self):
        def malformed(argv,**kwargs):
            return subprocess.CompletedProcess(argv,0,'not json','')
        failures=(tasks_projects([],returncode=1),OSError('no tasks'),malformed)
        for failure in failures:
            with self.subTest(failure=failure),patch('obs.commands.report.subprocess.run',side_effect=failure):
                rc,out,err=self.invoke('report','usage-trend','--days','14','--project','a',
                                       '--color','always')
                self.assertEqual((rc,out),(1,''),err)
                self.assertIn('tasks projects',err)
                self.assertNotIn('\x1b',err)
        with patch('obs.commands.report.subprocess.run',side_effect=tasks_projects([],returncode=1)):
            rc,out,err=self.invoke('report','usage-trend','--days','14','--project','a','--color','always')
        self.assertIn('boom',err)
