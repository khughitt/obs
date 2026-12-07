"""Additional decoded stores use the complete index pipeline without native parsing."""
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from obs import cli, decoder
from obs.collect import pipeline
from obs.harness import metadata, stores
from obs.index import db
from obs.reports import _usage_cohort, runner
from support.dashboard_fixtures import add_task, add_event
from obs.session_logs import cli as logs, _read, _roles, _sessions
from obs.session_logs._lines import Place
from obs.spend import baseline
from support.agy_store import build, SESSION, UNKNOWN
from support.tasks_stubs import tasks_stub

ROOT = Path(__file__).resolve().parents[2]


class AgyPipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Build an allowlist environment before any subprocess, including RED.
        fake = tasks_stub(self.root)
        self.env = {key: fake[key] for key in ('PATH', 'HOME', 'XDG_CONFIG_HOME',
                                             'OBS_CLAUDE_PROJECTS', 'OBS_CODEX_SESSIONS')}
        self.env['OBS_AGY_BRAIN'] = str(self.root / 'additional/brain')
        self.declarations = metadata.declarations(self.env, ROOT)
        capabilities = decoder.capabilities(self.env, ROOT)
        self.cwd = self.root / 'project'; self.cwd.mkdir()
        cfg = self.root / 'cfg/tasks'; cfg.mkdir(parents=True)
        (cfg / 'projects.toml').write_text('[projects]\na = ' + json.dumps(str(self.cwd)) + '\n')
        self.brain, self.paths, self.side = build(self.root / 'additional', capabilities, self.cwd)
        self.state = self.root / 'state'
        self.now = 1793719000000

    def run_index(self, project=None, harnesses=None):
        self.now += 1000
        return pipeline.run(self.state, self.env, harnesses or ['agy'], project, False, self.now,
                            declarations=self.declarations)

    def test_index_counts_mirrors_unknown_roles_origins_and_side_input_redecode(self):
        report = self.run_index()
        counts = report['files']['agy']
        self.assertEqual(counts['indexed'], 2)
        self.assertEqual(counts['mirrors_skipped'], 1)
        self.assertEqual(counts['role_unknown'], 1)
        self.assertEqual(counts['nonhuman_user_events'], {'unclassified': 2})
        self.assertEqual(counts['side_input_redecodes'], 0)
        conn = db.open_index(self.state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute('SELECT session_id, subagent, interactive, human_turns FROM sessions ORDER BY session_id').fetchall(),
                         [(SESSION, 0, 1, 1), (UNKNOWN, None, None, 1)])
        self.assertEqual(self.run_index()['files']['agy']['unchanged'], 2)
        with sqlite3.connect(self.brain.parent / self.side['path']) as summary:
            summary.execute(f'UPDATE "{self.side["table"]}" SET "{self.side["columns"][1]}" = ?', ('parent',))
        summary.close()
        changed = self.run_index()['files']['agy']
        self.assertEqual(changed['side_input_redecodes'], 1)
        self.assertEqual(changed['indexed'], 1)

    def assert_role_consumers(self, target, unknown_turns, known):
        conn = db.open_index(self.state)
        try:
            add_task(conn, 'a-000001', 'a')
            start = 1793718000000
            add_event(conn, 'a-000001', 0, start-1000, 'gate', state='implementing')
            starts = conn.execute('SELECT session_id,start_ms FROM sessions ORDER BY start_ms').fetchall()
            for note, (session, at_ms) in enumerate(starts, 1):
                add_event(conn, 'a-000001', note, at_ms, 'start', 'agy:' + session)
            role = conn.execute('SELECT subagent,interactive FROM sessions WHERE session_id=?', (target,)).fetchone()
            self.assertEqual(role, (0, 1) if known else (None, None))
            facts = _usage_cohort.load(conn, start-1000, self.now, declarations=self.declarations)
            self.assertEqual('agy:' + target in {s['session'] for s in facts['sessions']}, known)
            costs = runner.run_view(conn, 'cost', task_id='a-000001', now_ms=self.now,
                                    declarations=self.declarations)['rows']
            own = next(row for row in costs if row['stage'] == '*' and row['scope'] == 'own')
            self.assertEqual(own['role_unknown_turns'], unknown_turns)
            if unknown_turns == 2:
                self.assertIsNone(own['subagent_share'])
        finally:
            conn.execute("DELETE FROM task_events WHERE task_id='a-000001'")
            conn.execute("DELETE FROM task_records WHERE task_id='a-000001'")
            conn.close()

    def test_missing_summary_recovers_role_and_cohort_eligibility(self):
        before = self.run_index()['files']['agy']
        self.assertEqual(before['role_unknown'], 1)
        self.assert_role_consumers(UNKNOWN, 1, False)
        with sqlite3.connect(self.brain.parent / self.side['path']) as summary:
            summary.execute(f'INSERT INTO "{self.side["table"]}" VALUES ({",".join("?" for _ in self.side["columns"])})',
                            [UNKNOWN, '', json.dumps([self.cwd.as_uri()]), ''])
        summary.close()
        after = self.run_index()['files']['agy']
        self.assertEqual((after['side_input_redecodes'], after['role_unknown']), (1, 0))
        self.assert_role_consumers(UNKNOWN, 0, True)

    def test_unreadable_summary_recovers_without_a_transcript_change(self):
        path = self.brain.parent / self.side['path']
        saved = path.with_suffix('.saved'); path.rename(saved)
        path.write_bytes(b'not a SQLite database')
        unchanged = [(p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ino) for p in self.paths]
        before = self.run_index()['files']['agy']
        self.assertEqual(before['role_unknown'], 2)
        self.assert_role_consumers(SESSION, 2, False)
        saved.replace(path)
        after = self.run_index()['files']['agy']
        self.assertEqual((after['side_input_redecodes'], after['role_unknown']), (2, 1))
        self.assert_role_consumers(SESSION, 1, True)
        self.assertEqual([(p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ino) for p in self.paths], unchanged)

    def test_project_selection_uses_decoder_header_and_excludes_unknown_cwd(self):
        report = self.run_index(project='a')
        self.assertEqual(report['files']['agy']['indexed'], 1)
        conn = db.open_index(self.state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute('SELECT session_id FROM sessions').fetchall(), [(SESSION,)])

    def test_default_population_is_complete_and_keeps_each_harness_separate(self):
        report = self.run_index(harnesses=list(stores.HARNESSES))
        self.assertEqual(report['files']['agy']['indexed'], 2)
        self.assertEqual(report['files']['claude-code']['indexed'], 0)
        self.assertIsNone(report['files']['claude-code']['nonhuman_user_events'])
        self.assertEqual(report['files']['agy']['nonhuman_user_events'], {'unclassified': 2})
        self.assertEqual(report['files']['codex']['indexed'], 0)
        conn = db.open_index(self.state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute('SELECT complete FROM index_runs').fetchall(), [(1,)])

    def test_agy_archive_replay_stays_unchanged_and_redecodes_when_live_side_input_changes(self):
        import shutil
        from unittest.mock import patch
        self.run_index()
        wrong = self.root / 'archive-wrong'
        wrong.mkdir()
        with self.assertRaisesRegex(pipeline.ReplayInvalid, 'brain'):
            pipeline.run(self.state, self.env, ['agy'], None, False, self.now + 1500,
                         replay=[(wrong, self.brain)], declarations=self.declarations)
        archive = self.root / 'archive/brain'
        shutil.copytree(self.brain / SESSION, archive / SESSION)
        shutil.rmtree(self.brain / SESSION)
        self.run_index()
        decoder.resolve(self.env, ROOT)
        with patch('obs.decoder.subprocess.run', side_effect=AssertionError('subprocess spawned')):
            side = decoder.logical_side_inputs(
                self.env, ROOT, self.paths[0], harness='agy', root=self.brain)
        self.assertIsNotNone(side)
        first = pipeline.run(self.state, self.env, ['agy'], None, False, self.now + 2000,
                             replay=[(archive, self.brain)], declarations=self.declarations)['replay'][0]
        self.assertEqual((first['scanned'], first['reparsed'], first['unchanged'], first['refused']),
                         (1, 1, 0, []))
        second = pipeline.run(self.state, self.env, ['agy'], None, False, self.now + 3000,
                              replay=[(archive, self.brain)], declarations=self.declarations)['replay'][0]
        self.assertEqual((second['reparsed'], second['unchanged'], second['bytes']), (0, 1, 0))
        with sqlite3.connect(self.brain.parent / self.side['path']) as summary:
            summary.execute(f'UPDATE "{self.side["table"]}" SET "{self.side["columns"][1]}" = ?', ('parent',))
        summary.close()
        third = pipeline.run(self.state, self.env, ['agy'], None, False, self.now + 4000,
                             replay=[(archive, self.brain)], declarations=self.declarations)['replay'][0]
        self.assertEqual((third['reparsed'], third['unchanged']), (1, 0))
        conn = db.open_index(self.state); self.addCleanup(conn.close)
        self.assertEqual(conn.execute('SELECT subagent FROM sessions WHERE session_id = ?',
                                      (SESSION,)).fetchone(), (1,))

    def test_cli_accepts_every_public_harness_for_index_and_report(self):
        for harness in stores.HARNESSES:
            for verb in ('index', 'report'):
                args = cli.build_parser().parse_args([verb, *(['usage-trend'] if verb == 'report' else []), '--harness', harness])
                self.assertEqual(args.harness, harness)

    def test_spend_population_remains_qualified_two_harnesses(self):
        self.assertEqual(baseline.SPEND_HARNESSES, ('claude-code', 'codex'))

    def test_session_logs_refuses_pi_at_record_boundaries(self):
        with self.assertRaisesRegex(ValueError, 'Pi session-logs needs reader support: obs-cf54d7'):
            _roles.published({'harness': 'pi'}, {})
        with self.assertRaisesRegex(ValueError, 'obs-cf54d7'):
            _sessions.session_object(None, SimpleNamespace(place=Place('pi', 'file', None, 'explicit', 'x', self.paths[0])), None)
        with self.assertRaisesRegex(ValueError, 'obs-cf54d7'):
            _read.decoded(None, Place('pi', 'file', None, 'explicit', 'x', self.paths[0]))

    def test_session_logs_refuses_added_harness_at_all_boundaries(self):
        out = io.StringIO(); err = io.StringIO()
        self.assertEqual(logs.main(['search', '--harness', 'agy', 'x'], self.env, out, err), 2)
        self.assertIn('obs-b09712', err.getvalue())
        with self.assertRaisesRegex(ValueError, 'obs-b09712'):
            _roles.published({'harness': 'agy'}, {})
        with self.assertRaisesRegex(ValueError, 'obs-b09712'):
            _sessions.session_object(None, SimpleNamespace(place=Place('agy', 'file', None, 'explicit', 'x', self.paths[0])), None)
        with self.assertRaisesRegex(ValueError, 'obs-b09712'):
            _read.decoded(None, Place('agy', 'file', None, 'explicit', 'x', self.paths[0]))
