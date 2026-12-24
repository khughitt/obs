"""obs's parser surface equals its rows in tools/cli.toml; the binary follows the CLI vocabulary.
Fixture: an empty --state-dir; a command that needs an index gets an empty one."""
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from support.hq_homes import hq_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin/obs"
spec = importlib.util.spec_from_file_location("cli_surface", ROOT / "tools" / "cli_surface.py")
cli_surface = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli_surface)
sys.path.insert(0, str(ROOT / "src"))
from obs import cli  # noqa: E402
from obs.index import db  # noqa: E402

TABLE = ROOT / "tools" / "cli.toml"
# `obs index`'s environment step on a host without an `[environment]` table.
UNCONFIGURED = "obs index: environment not_configured: "
COMMANDS = sorted(row[1] for row in cli_surface.table_rows(TABLE, "obs") if row[0] == "command")


class Surface(unittest.TestCase):
    def test_long_doing_report_formats_and_filters(self):
        out = self.run_obs('report', 'long_doing', '--project', 'demo', '--json')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [])
        pretty = self.run_obs('report', 'long_doing', '--pretty')
        self.assertEqual((pretty.returncode, pretty.stdout), (0, '\n'), pretty.stderr)
        for option in (('--harness', 'codex'), ('--since', '7d'), ('--task', 'demo-000001')):
            refused = self.run_obs('report', 'long_doing', *option)
            self.assertEqual((refused.returncode, refused.stdout), (2, ''), refused.stderr)
        conn = db.open_index(Path(self.state))
        try:
            conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                         "indexed_at_ms, created_ms, started_ms) "
                         "VALUES ('demo', 'demo-000001', 'doing', 'Stale task', 0, 0, 0, 0)")
        finally:
            conn.close()
        populated = self.run_obs('report', 'long_doing', '--json')
        self.assertEqual(populated.returncode, 0, populated.stderr)
        row, = json.loads(populated.stdout)
        self.assertEqual((row['task_id'], row['inferred_shape']), ('demo-000001', 'silent'))
        pretty = self.run_obs('report', 'long_doing', '--pretty')
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn('demo-000001', pretty.stdout)
        self.assertIn('observed_age_days', pretty.stdout)

    def test_tests_report_accepts_task_filter_and_formats(self):
        out = self.run_obs('report', 'tests', '--task', 'demo-000001', '--json')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)['rows'], [])
        pretty = self.run_obs('report', 'tests', '--pretty')
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn('inferred', pretty.stdout)
        self.assertEqual(self.run_obs('report', 'tests', '--until', '2026-10-06').returncode, 2)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = tmp.name

    def run_obs(self, *args, env=None, state=True):
        prefix = ["--state-dir", self.state] if state else []
        fixture_env = {'PATH': os.environ['PATH'], 'HOME': self.state, 'USER': 'fixture',
                       'XDG_CONFIG_HOME': str(Path(self.state) / 'cfg'),
                       'XDG_STATE_HOME': str(Path(self.state) / 'local-state'),
                       'XDG_DATA_HOME': self.state, 'GIT_CONFIG_GLOBAL': '/dev/null',
                       'GIT_CONFIG_NOSYSTEM': '1'}
        fixture_env.update(env or {})
        fixture_env['PATH'] = hq_path(fixture_env['PATH'])
        return subprocess.run([sys.executable, str(SCRIPT), *prefix, *args], capture_output=True, text=True,
                              env=fixture_env)

    def profile_fixture(self):
        from support.postmortem_fixtures import completed, session, task, window
        conn = db.open_index(Path(self.state))
        try:
            completed(conn)
            task(conn)
            session(conn)
            window(conn)
        finally:
            conn.close()

    def test_postmortem_projects_repeat_while_report_and_index_remain_single_selectors(self):
        parser=cli.build_parser()
        parsed=parser.parse_args(['postmortem','--hours','8','--project','demo','--project','other'])
        self.assertEqual(parsed.project,['demo','other'])
        for command in (['index'],['report','context']):
            parsed=parser.parse_args([*command,'--project','demo','--project','other'])
            self.assertEqual(parsed.project,'other')
        for args in (['postmortem'],['postmortem','--file'],
                     ['postmortem','--file','--hours','8','--project','demo']):
            out=self.run_obs(*args)
            self.assertEqual((out.returncode,out.stdout),(2,''))

    def test_profile_json_and_pretty_use_the_same_frozen_task_activity(self):
        self.profile_fixture()
        out = self.run_obs('report','profile','--task','demo-00000a','--json')
        self.assertEqual(out.returncode,0,out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual((payload['schema'],payload['method_version'],
                          payload['metrics']['activity_estimate_hours']), (1,2,1))
        pretty = self.run_obs('report','profile','--task','demo-00000a','--pretty')
        self.assertEqual(pretty.returncode,0,pretty.stderr)
        self.assertIn('demo-00000a',pretty.stdout)
        self.assertIn('activity_estimate_hours',pretty.stdout)
        self.assertIn('1.00',pretty.stdout)

    def test_profile_requires_task_and_rejects_other_scope_filters(self):
        for extra in [[], ['--task','demo-00000a','--since','7d'],
                      ['--task','demo-00000a','--until','2026-10-27'],
                      ['--task','demo-00000a','--harness','codex'],
                      ['--task','demo-00000a','--project','demo']]:
            out = self.run_obs('report','profile',*extra)
            self.assertEqual((out.returncode,out.stdout),(2,''),out.stderr)

    def test_profile_missing_index_is_read_only(self):
        out = self.run_obs('report','profile','--task','demo-00000a','--json')
        self.assertEqual((out.returncode,out.stdout),(1,''),out.stderr)
        self.assertEqual(json.loads(out.stderr)['error']['kind'],'report_failed')
        self.assertEqual(list(Path(self.state).iterdir()),[])

    def test_profile_missing_or_noncanonical_id_fails_without_live_task_lookup(self):
        self.profile_fixture()
        for task_id in ['demo-ffffff', "demo-00000a' OR 1=1 --"]:
            out = self.run_obs('report','profile','--task',task_id,'--json')
            self.assertEqual((out.returncode,out.stdout),(1,''),out.stderr)
            self.assertEqual(json.loads(out.stderr)['error']['kind'],'report_failed')

    def replay_store(self):
        """A one-file Claude store indexed, archived, pruned and indexed again."""
        root = Path(self.state)
        live, archive, empty = root / "live", root / "archive", root / "empty"
        (live / "-p").mkdir(parents=True)
        empty.mkdir()
        transcript = live / "-p" / "s1.jsonl"
        transcript.write_text(json.dumps({
            "type": "user", "timestamp": "2026-09-18T10:00:00.000Z", "sessionId": "s1",
            "cwd": "/checkout", "entrypoint": "cli", "isSidechain": False, "uuid": "u1",
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}) + "\n")
        env = {"OBS_CLAUDE_PROJECTS": str(live), "OBS_CODEX_SESSIONS": str(empty)}
        self.assertEqual(self.run_obs("index", env=env).returncode, 0)
        shutil.copytree(live, archive)
        transcript.unlink()
        self.assertEqual(self.run_obs("index", env=env).returncode, 0)
        return live, archive, env

    def test_index_replay_with_project_is_replay_invalid_before_any_index(self):
        out = self.run_obs("index", "--json", "--replay", self.state, self.state,
                           "--project", "demo")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "replay_invalid")
        self.assertFalse((Path(self.state) / "index.sqlite").exists())

    def test_index_replay_with_harness_is_replay_invalid_before_any_index(self):
        out = self.run_obs("index", "--json", "--replay", self.state, self.state,
                           "--harness", "codex")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "replay_invalid")
        self.assertFalse((Path(self.state) / "index.sqlite").exists())

    def test_index_replay_of_an_unknown_root_is_replay_invalid(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(empty))
        out = self.run_obs("index", "--json", "--replay", empty, "/nowhere",
                           env={"OBS_CLAUDE_PROJECTS": empty, "OBS_CODEX_SESSIONS": empty})
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "replay_invalid")

    def test_index_replay_reports_each_pair_and_exits_zero(self):
        live, archive, env = self.replay_store()
        out = self.run_obs("index", "--json", "--replay", str(archive), str(live), env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        entry = json.loads(out.stdout)["replay"][0]
        self.assertEqual((entry["harness"], entry["reparsed"], entry["refused"]),
                         ("claude-code", 1, []))
        pretty = self.run_obs("index", "--replay", str(archive), str(live), env=env)
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn(f"replay claude-code {archive} -> {live}: scanned=1 live=0 adopted=0 "
                      f"unchanged=1 reparsed=0 appended=0 refused=0", pretty.stdout)

    def test_index_replay_diverged_prints_the_report_and_exits_one(self):
        live, archive, env = self.replay_store()
        copy = archive / "-p" / "s1.jsonl"
        copy.write_text(copy.read_text().replace('"hi"', '"ho"'))
        out = self.run_obs("index", "--json", "--replay", str(archive), str(live), env=env)
        self.assertEqual(out.returncode, 1)
        refused = json.loads(out.stdout)["replay"][0]["refused"]
        self.assertEqual(refused, [{"path": str(live / "-p" / "s1.jsonl"), "reason": "diverged"}])
        # The unconfigured environment step reports on stderr first; the failure is the last line.
        self.assertTrue(out.stderr.startswith(UNCONFIGURED), out.stderr)
        self.assertEqual(json.loads(out.stderr.splitlines()[-1])["error"]["kind"], "replay_diverged")
        pretty = self.run_obs("index", "--replay", str(archive), str(live), env=env)
        self.assertEqual(pretty.returncode, 1)
        self.assertIn(f"  refused diverged {live / '-p' / 's1.jsonl'}", pretty.stdout)
        self.assertNotIn("Traceback", pretty.stderr)

    def test_index_replay_unverified_only_exits_zero(self):
        live, archive, env = self.replay_store()
        conn = db.open_index(Path(self.state))
        try:
            conn.execute("UPDATE files SET span_sha256 = NULL")
            conn.commit()
        finally:
            conn.close()
        out = self.run_obs("index", "--json", "--replay", str(archive), str(live), env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        refused = json.loads(out.stdout)["replay"][0]["refused"]
        self.assertEqual(refused, [{"path": str(live / "-p" / "s1.jsonl"), "reason": "unverified"}])
        self.assertEqual([line for line in out.stderr.splitlines() if not line.startswith(UNCONFIGURED)], [])

    def test_index_replay_empty_project_and_pretty_replay_invalid(self):
        empty_proj = self.run_obs("index", "--json", "--replay", self.state, self.state, "--project", "")
        self.assertEqual((empty_proj.returncode, empty_proj.stdout), (1, ""))
        err = json.loads(empty_proj.stderr)["error"]
        self.assertEqual(err["kind"], "replay_invalid")
        self.assertIn("--replay excludes --project and --harness", err["detail"])
        pretty = self.run_obs("index", "--pretty", "--replay", self.state, self.state, "--project", "demo")
        self.assertEqual((pretty.returncode, pretty.stdout), (1, ""))
        self.assertTrue(pretty.stderr.startswith("obs: "), pretty.stderr)
        self.assertIn("--replay excludes --project and --harness", pretty.stderr)
        self.assertNotIn("Traceback", pretty.stderr)

    def test_index_replay_names_error_reports_refusals_and_bounds_stderr_paths(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        from obs.commands import index as index_cmd
        refused = [{"path": f"/store/f{i:02d}.jsonl", "reason": "diverged"} for i in range(25)]
        fake_report = {
            "names": {"status": "error", "error": "tasks resolve boom"},
            "replay": [{"archive": "/a", "as": "/store", "harness": "claude-code",
                        "scanned": 25, "live": 0, "adopted": 0, "unchanged": 0,
                        "reparsed": 0, "appended": 0, "rows": 0, "bytes": 0, "refused": refused}],
            "sessions": {"resolved": 0, "unresolved": 0},
            "superseded": 0,
        }
        args = cli.build_parser().parse_args(["--state-dir", self.state, "index", "--replay", "/a", "/store"])
        with patch("obs.commands.index.metadata.declarations", return_value={}), \
                patch("obs.commands.index.pipeline.run", return_value=fake_report):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = index_cmd.run(args, "json")
            self.assertEqual(code, 1)
            self.assertEqual(len(json.loads(out.getvalue())["replay"][0]["refused"]), 25)
            error = json.loads(err.getvalue())["error"]
            self.assertEqual(error["kind"], "replay_diverged")
            self.assertIn("(+5 more)", error["detail"])
            self.assertNotIn("/store/f20.jsonl", error["detail"])

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = index_cmd.run(args, "pretty")
            self.assertEqual(code, 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("(+5 more)", err.getvalue())
            self.assertIn("tasks resolve boom", err.getvalue())

    def test_surface_equals_table(self):
        live = cli_surface.argparse_rows(cli.build_parser(),tier='automation')
        # obs-5cff80 adopted ops cli.toml while obs-7d7b2a (index --restamp-budget) is unmerged;
        # obs-37e32c adopted ops cli.toml after ops e81f966 while obs-0b5ab8 (retire join) is unmerged.
        # Remove each pending row when its task lands so the diff returns to [].
        pending = [
            "parser only: ('arg', ('join',), 0, 'task-id', 'string', (), True, False)",
            'parser only: (\'command\', (\'join\',), "print one task\'s normalized session join")',
            "parser only: ('option', ('join',), ('--claims',), 'path', (), None, '1', False, False)",
            "parser only: ('option', ('join',), ('--worktree',), 'path', (), None, '1', False, False)",
            "table only:  ('option', ('index',), ('--restamp-budget',), 'string', (), None, '1', False, False)",
        ]
        self.assertEqual(cli_surface.diff(live, cli_surface.table_rows(TABLE, "obs")), pending)

    def test_summary_options_keep_parser_defaults_unset(self):
        args=cli.build_parser().parse_args(['dashboard','summary'])
        self.assertIsNone(args.color)
        self.assertIsNone(args.graph_height)
        args=cli.build_parser().parse_args(['report','usage-trend','--days','7'])
        self.assertIsNone(args.color)

    def test_graph_height_json_error_precedes_reading_a_bad_snapshot(self):
        bad=Path(self.state)/'broken';bad.mkdir()
        (bad/'snapshot.js').write_text('not a snapshot')
        for extra,env in ((['--json'],{}),([] ,{'OBS_FORMAT':'json'})):
            out=self.run_obs('dashboard','summary','--out',str(bad),'--graph-height','2',*extra,env=env)
            self.assertEqual((out.returncode,out.stdout),(2,''),out.stderr)
            self.assertEqual(json.loads(out.stderr),{'error':{'kind':'invalid_usage',
                             'detail':'--graph-height is only valid with pretty output'}})

    def test_summary_mode_precedence_and_implicit_graph_default(self):
        for flags,env in ((['--json'],{}),([] ,{'OBS_FORMAT':'json'}),
                          (['--json','--color','always'],{'OBS_COLOR':'never'})):
            out=self.run_obs('dashboard','summary',*flags,env=env)
            self.assertEqual(out.returncode,0,out.stderr)
            self.assertEqual(json.loads(out.stdout)['snapshot'],{'status':'missing'})
            self.assertNotIn('\x1b',out.stdout)
        out=self.run_obs('dashboard','--pretty','summary','--graph-height','3',
                         env={'OBS_FORMAT':'json'})
        self.assertEqual(out.returncode,0,out.stderr)
        self.assertIn('run obs dashboard build',out.stdout)

    def test_invalid_summary_color_matches_format_argparse_errors(self):
        for key in ('OBS_COLOR','OBS_FORMAT'):
            out=self.run_obs('dashboard','summary','--json',env={key:'bad'})
            self.assertEqual((out.returncode,out.stdout),(2,''),out.stderr)
            self.assertIn('usage:',out.stderr)
            self.assertIn(key,out.stderr)
        for bad in ('','bad'):
            out=self.run_obs('dashboard','summary','--color','always',
                             env={'OBS_COLOR':bad,'NO_COLOR':'1'})
            self.assertEqual(out.returncode,2,out.stderr)
            self.assertIn('OBS_COLOR',out.stderr)

    def test_invalid_color_is_ignored_by_commands_without_color_options(self):
        for command in (('index-state',),('index','--json')):
            out=self.run_obs(*command,env={'OBS_COLOR':'bad'})
            self.assertNotEqual(out.returncode,2,out.stderr)
            self.assertNotIn('OBS_COLOR',out.stderr)
            if command[0]=='index':self.assertEqual(out.returncode,0,out.stderr)

    def test_help_on_every_command(self):
        for path in [()] + COMMANDS:
            for flag in ("--help", "-h"):
                out = self.run_obs(*path, flag, state=False)
                self.assertEqual((out.returncode, out.stderr), (0, ""), (path, flag))
                self.assertTrue(out.stdout)
            if path:
                self.assertEqual(self.run_obs("help", *path, state=False).stdout, self.run_obs(*path, "--help", state=False).stdout)
        for flag in ("--version", "-V"):
            self.assertTrue(self.run_obs(flag, state=False).stdout.startswith("obs "))

    def test_index_state_without_an_index_is_unavailable(self):
        out = self.run_obs("--json", "index-state")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "index_unavailable")

    def test_index_state_prints_contract_two_json_by_default(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(empty))
        env = {"OBS_CLAUDE_PROJECTS": empty, "OBS_CODEX_SESSIONS": empty}
        self.assertEqual(self.run_obs("index", env=env).returncode, 0)
        out = self.run_obs("index-state")
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual((payload["contract"], payload["schema"], payload["files"]),
                         (2, db.FILE_SCHEMA, []))
        pretty = self.run_obs("index-state", "--pretty")
        self.assertEqual((pretty.returncode, pretty.stdout.splitlines()[-1]), (0, "ready 0/0"))

    def test_index_state_on_an_older_schema_is_unavailable(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(empty))
        self.run_obs("index", env={"OBS_CLAUDE_PROJECTS": empty, "OBS_CODEX_SESSIONS": empty})
        conn = db.open_index(Path(self.state))
        conn.execute("PRAGMA user_version = 13")
        conn.close()
        out = self.run_obs("--json", "index-state")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "index_unavailable")

    def test_index_state_on_a_corrupt_database_is_the_error_object(self):
        database = Path(self.state) / "index.sqlite"
        database.write_bytes(b"not a database " * 512)
        database.chmod(0o600)
        out = self.run_obs("--json", "index-state")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "index_state_failed")
        self.assertNotIn("Traceback", out.stderr)

    def test_index_state_populated_rows_pretty_lines_and_unreadable_state_dir(self):
        root = Path(self.state)
        claude_dir = root / "claude" / "-p"
        codex_dir = root / "codex"
        claude_dir.mkdir(parents=True)
        codex_dir.mkdir()
        claude_file = claude_dir / "s1.jsonl"
        claude_file.write_text(json.dumps({
            "type": "user", "timestamp": "2026-09-18T10:00:00.000Z", "sessionId": "s1",
            "cwd": "/checkout", "entrypoint": "cli", "isSidechain": False, "uuid": "u1",
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}) + "\n")
        codex_file = codex_dir / "rollout-bad.jsonl"
        codex_file.write_text(json.dumps({
            "timestamp": "2026-09-18T10:00:00.000Z", "type": "session_meta",
            "payload": {"id": "11111111-1111-4111-8111-111111111111", "cwd": "/checkout"}}) + "\n")
        env = {"OBS_CLAUDE_PROJECTS": str(root / "claude"), "OBS_CODEX_SESSIONS": str(codex_dir)}
        self.assertEqual(self.run_obs("index", env=env).returncode, 0)
        out = self.run_obs("index-state")
        self.assertEqual(out.returncode, 0, out.stderr)
        files = {row["path"]: row for row in json.loads(out.stdout)["files"]}
        self.assertEqual((files[str(claude_file)]["ready"], files[str(claude_file)]["not_ready"]),
                         (True, []))
        self.assertEqual((files[str(codex_file)]["ready"], files[str(codex_file)]["not_ready"]),
                         (False, ["identity_mismatch"]))
        pretty = self.run_obs("index-state", "--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertEqual(pretty.stdout.splitlines(), [
            "ready  harness      reasons  path",
            f"ready  claude-code  -  {claude_file}",
            f"-      codex        identity_mismatch  {codex_file}",
            "ready 1/2",
        ])
        unreadable = root / "unreadable"
        unreadable.mkdir()
        unreadable.chmod(0o000)
        self.addCleanup(unreadable.chmod, 0o700)
        denied = self.run_obs("--state-dir", str(unreadable), "--json", "index-state")
        self.assertEqual((denied.returncode, denied.stdout), (1, ""))
        self.assertEqual(json.loads(denied.stderr)["error"]["kind"], "index_unavailable")
        database = root / "index.sqlite"
        database.chmod(0o000)
        self.addCleanup(database.chmod, 0o600)
        unreadable_db = self.run_obs("--json", "index-state")
        self.assertEqual((unreadable_db.returncode, unreadable_db.stdout), (1, ""))
        self.assertEqual(json.loads(unreadable_db.stderr)["error"]["kind"], "index_state_failed")

    def test_usage_errors_exit_two(self):
        for args in (["bogus"], ["report", "--bogus"], ["report"], ["help", "bogus"]):
            out = self.run_obs(*args)
            self.assertEqual((out.returncode, out.stdout), (2, ""), args)
            self.assertTrue(out.stderr.strip() and len(out.stderr.strip().splitlines()) <= 2)

    def test_enum_baselines_cover_every_enum_row(self):
        db.open_index(Path(self.state)).close()  # usage-trend requires an existing index
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree,empty)
        env = {"OBS_CLAUDE_PROJECTS": empty, "OBS_CODEX_SESSIONS": empty, "TZ": "UTC"}  # index scans nothing
        baselines = {
            (("report",), "view"): ["report", "context"],
            (("report",), "--harness"): ["report", "context", "--harness", "codex"],
            (("report",), "--bucket"): ["report", "usage-trend", "--days", "7", "--bucket", "day"],
            (("report",), "--color"): ["report", "usage-trend", "--days", "7", "--color", "auto"],
            # --help stops after parsing, so this needs no registered projects.
            (("report",), "--sort"): ["report", "curation", "--sort", "need", "--help"],
            (("index",), "--harness"): ["index", "--harness", "codex"],
            (("dashboard","summary"), "--window"): ["dashboard","summary","--window","24h"],
            (("dashboard","summary"), "--graph-height"): ["dashboard","summary","--graph-height","2"],
            (("dashboard","summary"), "--color"): ["dashboard","summary","--color","auto"],
            (("dashboard","changes"), "--window"): ["dashboard","changes","--window","7d"],
            (("env","diff"), "--harness"): ["env","diff","harness","--harness","codex"],
        }
        table = {(row[1], row[2][0] if row[0] == "option" else row[3]) for row in cli_surface.table_rows(TABLE, "obs")
                 if row[0] in ("option", "arg") and "enum" in row}
        self.assertEqual(set(baselines), table, "every enum row needs a baseline")
        for (path, binding), argv in baselines.items():
            ok = self.run_obs(*argv, env=env)
            self.assertEqual(ok.returncode, 0, (argv, ok.stderr))
            bad = list(argv)
            bad[bad.index(binding) + 1 if binding.startswith("-") else len(path)] = "__not_in_set__"
            out = self.run_obs(*bad, env=env)
            self.assertEqual(out.returncode, 2, bad)
            self.assertIn("__not_in_set__", out.stderr); self.assertIn(binding, out.stderr)

    def test_global_routing(self):
        attention = ("dashboard", "attention")
        self.assertIsInstance(json.loads(self.run_obs("--json", *attention).stdout), dict)
        self.assertIsInstance(json.loads(self.run_obs(*attention, "--json").stdout), dict)
        self.assertEqual(self.run_obs(*attention, "--pretty").stdout, self.run_obs("--pretty", *attention).stdout)
        self.assertEqual(self.run_obs("--json", *attention, "--pretty").returncode, 2)

    def test_output_default_and_precedence(self):
        # dashboard: no output row → pretty by default, OBS_FORMAT=json flips it, --pretty wins
        attention = ("dashboard", "attention")
        text = self.run_obs(*attention)
        self.assertEqual((text.returncode, text.stdout), (0, "drift: missing, 0 open, stale\n"))
        self.assertIsInstance(json.loads(self.run_obs(*attention, env={"OBS_FORMAT": "json"}).stdout), dict)
        self.assertEqual(self.run_obs("--pretty", *attention, env={"OBS_FORMAT": "json"}).stdout, text.stdout)
        # index-state: output = "json" → JSON unflagged, OBS_FORMAT=pretty gives text, --json under it JSON
        db.open_index(Path(self.state)).close()
        self.assertIsInstance(json.loads(self.run_obs("index-state").stdout), dict)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(self.run_obs("index-state", env={"OBS_FORMAT": "pretty"}).stdout)
        self.assertIsInstance(json.loads(self.run_obs("--json", "index-state", env={"OBS_FORMAT": "pretty"}).stdout), dict)

    def test_json_failure_is_error_object(self):
        out = self.run_obs("--json", "baseline", "--input", str(Path(self.state) / "missing.jsonl"))
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        error = json.loads(out.stderr)["error"]
        self.assertIsInstance(error["kind"], str); self.assertIsInstance(error["detail"], str)

    def test_busy_index_names_the_holder(self):
        # Stale metadata must not be mistaken for the process actually holding the lock.
        lock = os.open(os.path.join(self.state, "index.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        os.write(lock, b"pid 999 obs index")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = self.run_obs("--json", "index")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        error = json.loads(out.stderr)["error"]
        self.assertEqual(error["kind"], "busy")
        self.assertIn(f"pid {os.getpid()}", error["detail"])
        self.assertNotIn("pid 999 obs index", error["detail"])
        out = self.run_obs("index")  # index defaults to pretty output
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertIn(f"pid {os.getpid()}", out.stderr)
        self.assertNotIn("Traceback", out.stderr)

    def index_names_failure(self, mode):
        root = Path(self.state)
        cfg = root / "cfg" / "tasks"; cfg.mkdir(parents=True)
        (cfg / "projects.toml").write_text('[projects]\na = "/checkout"\n')
        store = root / "codex"; store.mkdir()
        (store / "s1.jsonl").write_text(json.dumps({
            "type": "session_meta", "payload": {"id": "s1", "cwd": "/checkout"}}) + "\n")
        bin_dir = root / "bin"; bin_dir.mkdir()
        failing = bin_dir / "tasks"
        failing.write_text("#!/bin/sh\necho boom >&2\nexit 1\n"); failing.chmod(0o755)
        return self.run_obs("index", "--project", "a", mode, env={
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "HOME": self.state,
            "OBS_CLAUDE_PROJECTS": str(root / "claude-missing"), "OBS_CODEX_SESSIONS": str(store)})

    def test_index_names_failure_json_keeps_the_run_report_and_exits_one(self):
        out = self.index_names_failure("--json")
        self.assertEqual(out.returncode, 1)
        self.assertEqual([line for line in out.stderr.splitlines() if not line.startswith(UNCONFIGURED)], [])
        report = json.loads(out.stdout)
        self.assertEqual(report["environment"]["status"], "not_configured")
        self.assertEqual(report["names"]["status"], "error")
        self.assertIn("boom", report["names"]["error"])
        self.assertEqual(report["outcomes"], {"skipped": "names unavailable"})
        self.assertEqual(report["files"], {})
        self.assertEqual(report["sessions"], {"resolved": 0, "unresolved": 0})
        self.assertEqual(report["skills"]["coverage"],
                         {"claude-code": "native", "codex": "inferred", "agy": "inferred", "pi": "inferred"})

    def test_index_names_failure_pretty_exits_one_without_rendering_or_traceback(self):
        out = self.index_names_failure("--pretty")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertIn("boom", out.stderr)
        self.assertTrue(out.stderr.startswith(UNCONFIGURED), out.stderr)
        self.assertTrue(out.stderr.splitlines()[-1].startswith("obs: "))
        self.assertNotIn("Traceback", out.stderr)

    def test_since_accepts_dates_and_ages(self):
        for value in ("7d", "2w", "2026-09-13"):
            self.assertEqual(self.run_obs("report", "context", "--since", value).returncode, 0, value)
        out = self.run_obs("report", "context", "--since", "7")
        self.assertEqual(out.returncode, 2); self.assertIn("--since", out.stderr)

    def test_cost_task_json_and_pretty_diagnostics(self):
        out = self.run_obs("report", "cost", "--task", "demo-000001", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(set(json.loads(out.stdout)), {"rows", "diagnostics"})
        pretty = self.run_obs("report", "cost", "--task", "demo-000001")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        lines = pretty.stdout.splitlines()
        self.assertTrue(lines[0].startswith("diagnostics"))
        self.assertEqual(json.loads("".join(lines[1:-1])), json.loads(out.stdout)["diagnostics"])
        self.assertTrue(lines[-1].startswith("concurrency: prompt "))
        rejected = self.run_obs("report", "context", "--task", "demo-000001")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("--task is only valid for report cost", rejected.stderr)

    def test_drift_reports_missing_index_and_runs_without_eligible_days(self):
        out = self.run_obs("--json", "drift")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stderr)["error"]["kind"], "drift_failed")
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree,empty)
        env = {"OBS_CLAUDE_PROJECTS": empty, "OBS_CODEX_SESSIONS": empty}
        self.assertEqual(self.run_obs("index", env=env).returncode, 0)
        out = self.run_obs("--json", "drift")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["episodes"], 0)
        replay = self.run_obs("--json", "drift", "replay", "--since", "7d")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["episodes"], [])

    def test_quiet_report_on_an_empty_index(self):
        out = self.run_obs("report", "quiet", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["rows"], [])
        self.assertEqual(self.run_obs("report", "quiet", "--task", "demo-000001", "--json").returncode, 0)


    def trace_fixture(self):
        from support import trace_fixture as fx
        conn = db.open_index(Path(self.state))
        try:
            fx.index(conn)
            fx.source(conn, 1, "claude-code", "rep", tasks_cmds={"feedback": 1})
            fx.task(conn, "demo-0000f0")
            fx.task(conn, "demo-0000f1", parent="demo-0000f0")
            fx.task(conn, "demo-0000f2", parent="demo-0000f0")
            for task_id in ("demo-0000f1", "demo-0000f2"):
                fx.lifecycle(conn, task_id, 0, 0, "start", "claude-code:rep")
            fx.gate(conn, "demo-0000f1", 1, 10, "implementing")
            fx.turn(conn, 1, "claude-code", "rep", "r1", 1, 50, prompt=10)
            fx.call(conn, 1, "claude-code", "rep", "r1", "c1", 50, tool="TOOL-MARKER")
            fx.occurrence(conn, 0, 55, "created", "claude-code:rep", {"origin": "agent"})
            fx.occurrence(conn, 2, 70, "recurrence", None)
            conn.execute("UPDATE task_records SET divergent = ? WHERE task_id = 'demo-00000a'",
                         (json.dumps(["/PATH-MARKER/other-checkout"]),))
            conn.commit()
        finally:
            conn.close()

    def test_trace_requires_task_and_rejects_every_other_option(self):
        for extra in [[], *(['--task', 'demo-00000a', *option] for option in (
                ['--project', 'demo'], ['--harness', 'codex'], ['--since', '7d'], ['--until', '2026-10-27'],
                ['--days', '3'], ['--bucket', 'day'], ['--compact'], ['--color', 'never']))]:
            with self.subTest(extra=extra):
                out = self.run_obs('report', 'trace', *extra)
                self.assertEqual((out.returncode, out.stdout), (2, ''), out.stderr)

    def test_trace_bad_ids_fail_as_report_failed(self):
        self.trace_fixture()
        for task_id in ['demo-ffffff', "demo-00000a' OR 1=1 --"]:
            out = self.run_obs('report', 'trace', '--task', task_id, '--json')
            self.assertEqual((out.returncode, out.stdout), (1, ''), out.stderr)
            self.assertEqual(json.loads(out.stderr)['error']['kind'], 'report_failed')

    def test_trace_missing_index_is_read_only(self):
        out = self.run_obs('report', 'trace', '--task', 'demo-00000a', '--json')
        self.assertEqual((out.returncode, out.stdout), (1, ''), out.stderr)
        self.assertEqual(json.loads(out.stderr)['error']['kind'], 'report_failed')
        self.assertEqual(list(Path(self.state).iterdir()), [])

    def test_trace_json_and_pretty_agree(self):
        self.trace_fixture()
        out = self.run_obs('report', 'trace', '--task', 'demo-00000a', '--json')
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual(payload['view'], 'trace')
        pretty = self.run_obs('report', 'trace', '--task', 'demo-00000a', '--pretty')
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        statuses = set()
        def walk(value):
            if isinstance(value, dict):
                if value.get('status') in ('observed', 'claimed', 'inferred', 'ambiguous', 'unavailable'):
                    statuses.add(value['status'])
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(payload)
        for status in statuses:
            self.assertIn(status, pretty.stdout)
        for occurrence in payload['occurrences']:
            self.assertIn(f"note {occurrence['note']['note_index']}", pretty.stdout)
            found = occurrence['candidates']
            self.assertIn(f"{found['count']} candidates, {found['omitted']} omitted", pretty.stdout)
        for name in ('demo-0000f1', 'demo-0000f2'):
            self.assertIn(name, pretty.stdout)

    def test_trace_leaves_index_and_stores_unchanged(self):
        import hashlib
        self.trace_fixture()
        index = Path(self.state) / 'index.sqlite'
        before = hashlib.sha256(index.read_bytes()).hexdigest()
        for mode in ('--json', '--pretty'):
            self.assertEqual(self.run_obs('report', 'trace', '--task', 'demo-00000a', mode).returncode, 0)
        self.assertEqual(hashlib.sha256(index.read_bytes()).hexdigest(), before)
        # A WAL reader may create SQLite's -shm/-wal sidecars; the log must hold no write.
        wal = index.with_name('index.sqlite-wal')
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
        self.assertEqual(sorted(p.name for p in Path(self.state).iterdir() if not p.name.startswith('index.sqlite')),
                         [])

    def test_trace_prints_no_raw_content(self):
        self.trace_fixture()
        for mode in ('--json', '--pretty'):
            out = self.run_obs('report', 'trace', '--task', 'demo-00000a', mode)
            self.assertEqual(out.returncode, 0, out.stderr)
            for marker in ('PATH-MARKER', 'TITLE-MARKER', 'BODY-MARKER', 'TOOL-MARKER'):
                self.assertNotIn(marker, out.stdout)

    def test_trace_decoder_error_fails_as_report_failed(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        from obs.commands import report
        from obs.decoder import DecoderError
        self.trace_fixture()
        args = cli.build_parser().parse_args(['--state-dir', self.state, 'report', 'trace', '--task', 'demo-00000a'])
        err = io.StringIO()
        with patch('obs.commands.report.metadata.declarations', side_effect=DecoderError('pin missing')), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(report.run(args, 'json'), 1)
        self.assertEqual(json.loads(err.getvalue())['error']['kind'], 'report_failed')

if __name__ == "__main__":
    unittest.main()
