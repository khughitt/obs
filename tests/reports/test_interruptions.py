"""Public handoff cases and regressions for source-aware interruption reporting."""

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.reports import interruptions
from obs.index import db

FIXTURE = Path(__file__).parents[1] / 'fixtures' / 'turn_pause_handoff_cases.json'


def cases():
    return json.loads(FIXTURE.read_text())


def history(events=(), **extra):
    return dict(version=1, observed_at=1793900000.0, host='host-alpha',
                coverage=dict(status='available', scope='local_store', observation='per_root_atomic',
                              store_exists=True, roots_observed=1, dropped_events=0,
                              unobserved_roots=0, disappeared_files=0),
                events=list(events), truncated=False, retention={}, cleanup_debt=0,
                diagnostics=[], **extra)


class CollectionAndSegmentationTests(unittest.TestCase):
    def test_canonical_fixture_sha256(self):
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
                         '2f5e852c72c73348e55de29a4addde85b2af5001bc01689398aa1b9f61d43deb')

    def test_rejects_malformed_external_evidence(self):
        for bad in ('not an evidence object', {'at': float('nan')},
                    {'range_stop': 'true'}, {'source_locator': ''}):
            payload = cases()
            item = payload['cases'][2]['session_evidence'][0]
            payload['cases'][2]['session_evidence'][0] = (
                dict(item, **bad) if isinstance(bad, dict) else bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                interruptions.validate_handoff(payload)

    def test_rejects_private_fields_and_bad_versions(self):
        for payload in [dict(version=2, events=[]), dict(version=True, events=[]),
                        dict(version=1, events=[{}]), dict(version=1, events='bad')]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                interruptions.validate_handoff(payload)
        for key in ('prompt_guards', 'cwd', 'schedules', 'raw_schedule'):
            for payload in [dict(version=1, events=[], **{key: 'private'}),
                            dict(version=1, events=[], nested=[{key: 'private'}])]:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    interruptions.validate_handoff(payload)
        with self.assertRaises(ValueError):
            interruptions.collect_handoff({'OBS_HQ_PAUSE_FILE': 'relative.json'})

    def test_collect_handoff_unwindowed_and_failure_fallback(self):
        seen = []
        def run(argv, **kwargs):
            seen.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, json.dumps(history()), '')
        found = interruptions.collect_handoff({'PATH': os.defpath, 'GIT_DIR': '/fake'},
                                             harness='codex', since_ms=1, until_ms=2, run=run)
        self.assertEqual(found['coverage']['status'], 'available')
        self.assertEqual(seen[0][0], ['hq', 'pause', 'history', '--json', '-n', '1000',
                                     '--harness', 'codex'])
        self.assertNotIn('GIT_DIR', seen[0][1]['env'])
        self.assertEqual(seen[0][1]['timeout'], 10)
        for error in (FileNotFoundError(), subprocess.TimeoutExpired('hq', 10)):
            def fail(*args, **kwargs):
                raise error
            self.assertEqual(interruptions.collect_handoff({}, run=fail)['diagnostics'][0]['reason'],
                             'hq_unavailable')
        for rc, output, want in [(1, '', 'hq_unavailable'), (0, '{', 'invalid_handoff')]:
            def fail(*args, **kwargs):
                return subprocess.CompletedProcess(args, rc, output, '')
            self.assertEqual(interruptions.collect_handoff({}, run=fail)['diagnostics'][0]['reason'], want)

    def test_overflow_recovery_retains_open_and_truncated_turns(self):
        event = cases()['cases'][2]['hook_events'][0]
        root = event['root']
        initial = history(); initial['truncated'] = True
        summaries = history(); summaries.pop('events')
        summaries['summaries'] = [dict(root=root, harness='codex', started_at=100.0,
                                       ended_at=None, root_ended_at=None, last_event_at=200.0),
                                 dict(root='closed', harness='codex', started_at=100.0,
                                      ended_at=200.0, root_ended_at=200.0),
                                 dict(root='truncated', harness='codex', started_at=None,
                                      ended_at=None, root_ended_at=None)]
        seen = []
        def run(argv, **kwargs):
            seen.append(argv)
            payload = initial if len(seen) == 1 else summaries if argv[2] == 'list' else history([event])
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')
        found = interruptions.collect_handoff({}, since_ms=300_000, until_ms=400_000, run=run)
        self.assertEqual(len(found['events']), 1)
        selected = [args[args.index('--session') + 1] for args in seen if '--session' in args]
        self.assertEqual(set(selected), {root, 'truncated'})
        self.assertEqual(len(seen), 4)

    def test_segment_flat_events_folds_genuine_resume_and_splits_reset(self):
        fixture = {c['id']: c for c in cases()['cases']}
        payload = history(fixture['D']['hook_events'] + fixture['E']['hook_events'])
        episodes = interruptions.segment_episodes(payload)
        self.assertEqual([e['turn'] for e in episodes], [1, 2])
        self.assertEqual(episodes[0]['ended_at'], 1793742648.0)
        resumed = interruptions.segment_episodes(history(fixture['control_genuine_resume']['hook_events']))
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]['resumed_turn'], 2)
        missing = interruptions.segment_episodes(history(fixture['G']['hook_events'][1:]))[0]
        self.assertIsNone(missing['started_at'])
        self.assertFalse(missing['boundary_complete'])


class CorrelationAndClassificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / 'index')
        self.addCleanup(self.conn.close)
        self.fixture = {c['id']: c for c in cases()['cases']}

    def sql_case(self, key):
        case = copy.deepcopy(self.fixture[key])
        self.session(case['root'], case['harness'], 1)
        return case

    def session(self, root, harness, file_id, parent=None):
        self.conn.execute('INSERT INTO files (file_id,harness,path,inode,size,mtime_ms,indexed_at_ms) '
                          'VALUES (?,?,?,1,1,1,1)', (file_id, harness, f'/fixture-{file_id}'))
        fields = dict(file_id=file_id, harness=harness, session_id=root, project='demo',
                      parent_session=parent, subagent=int(parent is not None), interactive=1,
                      human_turns=0, assistant_msgs=0, tool_calls=0, compactions=0, interruptions=0,
                      active_seconds=0, questions=0, questions_with_rec=0, rec_accepted=0,
                      rec_free_text=0, tasks_cmds='{}', commits=0, test_runs=0, waits='[]')
        self.conn.execute(f'INSERT INTO sessions ({",".join(fields)}) '
                          f'VALUES ({",".join("?" for _ in fields)})', tuple(fields.values()))

    def calls(self, case, number, *, child=False, interrupted=False):
        sid = 'child' if child else case['root']
        file_id = 2 if child else 1
        if child:
            self.session(sid, case['harness'], file_id, case['root'])
        at = case['hook_events'][-1]['at'] * 1000 + 1
        self.conn.executemany('INSERT INTO tool_calls '
                             '(file_id,harness,session_id,call_id,at_ms,tool,input_bytes,is_error,interrupted) '
                             'VALUES (?,?,?,?,?,\'fixture\',0,0,?)',
                             [(file_id, case['harness'], sid, f'{sid}-{n}', at + n, int(interrupted))
                              for n in range(number)])

    def task_event(self, case, kind='park', *, reason='decision', stamp=True, note=1):
        item = case['task_evidence'][0]
        task_id = item['task_id']
        self.conn.execute('INSERT OR IGNORE INTO task_records '
                          '(task_id,project,status,title,child_count,indexed_at_ms) '
                          'VALUES (?,\'demo\',\'doing\',\'fixture\',0,1)', (task_id,))
        self.conn.execute('INSERT INTO task_events VALUES (?,?,?,?,?,?,?,?)',
                          (task_id, note, item['at'] * 1000, kind,
                           item['qualified_session'] if stamp else None,
                           'done' if kind == 'close' else None,
                           json.dumps(dict(waiting_on='user', reason=reason)), 'observed'))
        self.conn.execute('INSERT OR IGNORE INTO task_commands '
                          'VALUES (1,?,?,?,0,?,\'start\',?,\'ok\')',
                          (case['harness'], case['root'], 'touch', case['created_at'] * 1000, task_id))

    def found(self, case, **kwargs):
        return interruptions.report(self.conn, handoff=history(case['hook_events']), **kwargs)['rows'][0]

    def test_canonical_11_cases_exact_parity(self):
        found = interruptions.report(handoff=cases())
        rows = {row['case_id']: row for row in found['rows']}
        self.assertEqual(found['counts']['episodes'], 11)
        self.assertEqual(found['counts']['interruptions'], 8)
        for key, case in self.fixture.items():
            with self.subTest(case=key):
                row = rows[key]
                for field in ('category', 'subcategory', 'interruption', 'continuation', 'reason'):
                    self.assertEqual(row[field], case['expected'][field])
                self.assertEqual(row['provenance']['hook_evidence_class'], 'observed')
                if key in ('A', 'B', 'control_warning_continued'):
                    self.assertIsNotNone(row['terminal_counters'])
                elif key != 'control_genuine_resume':
                    self.assertIsNone(row['terminal_counters'])
        self.assertEqual(rows['C']['last_snapshot']['counters']['active'], 0.0)
        self.assertEqual(rows['F']['last_snapshot']['counters']['spawns'], 23)
        self.assertEqual(rows['E']['provenance']['session_evidence_class'], 'inferred')

    def test_review_round_controls_and_no_counter_or_note_inference(self):
        case = self.sql_case('D')
        self.calls(case, 400)
        self.calls(case, 120, child=True)
        self.task_event(case)
        row = self.found(case)
        self.assertEqual(row['category'], 'unknown')
        self.assertEqual(row['reconstructed_activity']['indexed_root_calls'], 400)
        self.assertEqual(row['reconstructed_activity']['indexed_child_calls'], 120)
        # An earlier accepted implementation review does not explain a later park.
        self.conn.execute("INSERT INTO task_events VALUES (?,2,?,'review',?,'accept','{}','claimed')",
                          (case['task_evidence'][0]['task_id'], case['created_at'] * 1000 + 1,
                           case['task_evidence'][0]['qualified_session']))
        self.assertEqual(self.found(case)['category'], 'unknown')
        ordinary = copy.deepcopy(case)
        for item in ordinary['task_evidence'] + ordinary['session_evidence']:
            item.update(range_stop=False, range_reason=None)
        ordinary['session_evidence'][0]['evidence_type'] = 'spec_review_handoff'
        self.assertEqual(interruptions.report(handoff=dict(version=1, cases=[ordinary]))['rows'][0]['category'],
                         'ordinary_human_gate')
        no_warning = copy.deepcopy(self.fixture['C'])
        self.session(no_warning['root'], no_warning['harness'], 4)
        no_warning['task_evidence'][0]['at'] = no_warning['created_at'] + 960
        self.conn.execute('DELETE FROM task_events')
        self.task_event(no_warning)
        self.assertEqual(self.found(no_warning)['category'], 'unknown')
        self.task_event(no_warning, reason='review', note=3)
        self.assertEqual(self.found(no_warning)['category'], 'unknown')

    def test_no_synthetic_refusal_or_session_end_continuation(self):
        case = self.sql_case('A')
        self.calls(case, 1, interrupted=True)
        self.conn.execute('INSERT INTO turn_ends VALUES (1,?,?,?, ?,1,1,1)',
                          (case['harness'], case['root'], 'stop-block', case['hook_events'][-1]['at'] * 1000 + 2))
        row = self.found(case)
        self.assertEqual(row['category'], 'enforced_pause')
        self.assertFalse(row['provenance']['session_corroborated'])
        self.assertEqual(row['provenance']['session_evidence_class'], 'unknown')
        continued = copy.deepcopy(self.fixture['control_warning_continued'])
        self.assertEqual(self.found(continued)['category'], 'unknown')
        self.session(continued['root'], continued['harness'], 3)
        self.conn.execute('INSERT INTO tool_calls '
                          '(file_id,harness,session_id,call_id,at_ms,tool,input_bytes,is_error,interrupted) '
                          'VALUES (3,?,?,\'continued\',?,\'Read\',0,0,0)',
                          (continued['harness'], continued['root'], continued['task_evidence'][0]['at'] * 1000 - 10))
        self.task_event(continued, kind='close')
        self.assertEqual(self.found(continued)['category'], 'continued_after_warning')

    def test_sqlite_resume_and_ambiguous_task_join(self):
        case = self.sql_case('control_genuine_resume')
        self.calls(case, 1)
        row = self.found(case)
        self.assertEqual(row['category'], 'genuine_user_resume')
        self.assertTrue(row['provenance']['session_corroborated'])
        other = copy.deepcopy(self.fixture['G'])
        self.task_event(other, stamp=False)
        self.assertEqual(self.found(other)['category'], 'unknown')

    def test_window_crossing_and_incomplete_boundary_episodes(self):
        case = self.sql_case('G')
        self.task_event(case)
        park_at = case['task_evidence'][0]['at'] * 1000
        row = self.found(case, since_ms=park_at, until_ms=park_at + 1)
        self.assertTrue(row['provenance']['boundary_complete'])
        self.assertEqual(row['category'], 'unknown')
        missing = copy.deepcopy(case)
        missing['hook_events'] = missing['hook_events'][1:]
        row = self.found(missing)
        self.assertEqual(row['category'], 'unknown')
        self.assertIsNone(row['reconstructed_activity'])
        self.assertFalse(row['provenance']['boundary_complete'])
        # Explicit turn-bound external evidence still settles a missing opening.
        row = interruptions.report(handoff=dict(version=1, cases=[missing]))['rows'][0]
        self.assertEqual(row['category'], 'pre_enforcement_self_stop')

    def test_coverage_zero_events_and_pretty_render(self):
        for changes in ({'status': 'partial'}, {'dropped_events': 1}, {'disappeared_files': 1}):
            payload = history()
            payload['coverage'].update(changes)
            found = interruptions.report(self.conn, handoff=payload)
            self.assertFalse(found['coverage']['zero_events_proves_none'])
        payload = history(); payload['cleanup_debt'] = 1
        self.assertFalse(interruptions.report(self.conn, handoff=payload)['coverage']['zero_events_proves_none'])
        found = interruptions.report(handoff=cases())
        self.assertFalse(found['freshness']['index_available'])
        self.assertFalse(found['coverage']['zero_events_proves_none'])
        rendered = interruptions.render(found)
        for text in ('host-alpha', 'unknown', 'last_snapshot', 'terminal_counters', 'zero'):
            self.assertIn(text, rendered)

    def test_unqualified_transcript_cannot_confirm_resume_or_stop(self):
        for key, want in [('control_genuine_resume', 'enforced_pause'), ('D', 'unknown')]:
            case = copy.deepcopy(self.fixture[key])
            case['session_evidence'][0]['qualified_session'] = None
            with self.subTest(case=key):
                row = interruptions.report(handoff=dict(version=1, cases=[case]))['rows'][0]
                self.assertEqual(row['category'], want)
                self.assertFalse(row['provenance']['session_corroborated'])
        first = copy.deepcopy(self.fixture['D'])
        second = copy.deepcopy(first)
        second['root'] = '11111111-0000-4000-8000-000000000000'
        second['generation'] = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        for event in second['hook_events']:
            event.update(root=second['root'], generation=second['generation'])
        second['task_evidence'][0].update(qualified_session=f"codex:{second['root']}", enclosing_turn=None)
        proof = copy.deepcopy(first['session_evidence'][0])
        proof.update(qualified_session=None, enclosing_turn=None)
        payload = history(first['hook_events'] + second['hook_events'],
                          task_evidence=first['task_evidence'] + second['task_evidence'], session_evidence=[proof])
        rows = interruptions.report(handoff=payload)['rows']
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r['category'] == 'unknown' and not r['provenance']['session_corroborated'] for r in rows))

    def test_nullable_enforcement_snapshot_keeps_unknown_terminal_counters(self):
        case = copy.deepcopy(self.fixture['A'])
        case['hook_events'][2]['snapshot'] = None
        row = interruptions.report(handoff=dict(version=1, cases=[case]))['rows'][0]
        self.assertEqual(row['category'], 'enforced_pause')
        self.assertIsNone(row['terminal_counters'])
        self.assertEqual(row['last_snapshot']['counters']['spawns'], 31)
        for event in case['hook_events']:
            event['snapshot'] = None
        row = interruptions.report(handoff=dict(version=1, cases=[case]))['rows'][0]
        self.assertEqual(row['category'], 'enforced_pause')
        self.assertIsNone(row['last_snapshot'])
        self.assertIsNone(row['terminal_counters'])

    def test_renamed_live_transcript_uses_only_current_deduplicated_activity(self):
        case = self.sql_case('control_genuine_resume')
        self.calls(case, 1)
        self.conn.execute('UPDATE files SET missing_since_ms=1 WHERE file_id=1')
        self.session(case['root'], case['harness'], 2)
        self.session(case['root'], case['harness'], 3)
        at = case['hook_events'][-1]['at'] * 1000 + 1
        call_id = f"{case['root']}-0"
        for file_id in (2, 3):
            self.conn.execute('INSERT INTO tool_calls '
                              '(file_id,harness,session_id,call_id,at_ms,tool,input_bytes,is_error,interrupted) '
                              "VALUES (?,?,?,?,?,'Read',0,0,0)",
                              (file_id, case['harness'], case['root'], call_id, at))
        self.conn.execute('INSERT INTO tool_calls '
                          '(file_id,harness,session_id,call_id,at_ms,tool,input_bytes,is_error,interrupted) '
                          "VALUES (1,?,?,'stale-only',?,'Read',0,0,0)", (case['harness'], case['root'], at + 1))
        row = self.found(case)
        self.assertEqual(row['category'], 'genuine_user_resume')
        self.assertTrue(row['provenance']['session_corroborated'])
        self.assertEqual(row['reconstructed_activity']['indexed_root_calls'], 1)
        # Historical activity cannot establish resumption when live files have none.
        self.conn.execute('DELETE FROM tool_calls WHERE file_id IN (2,3)')
        row = self.found(case)
        self.assertNotEqual(row['category'], 'genuine_user_resume')
        self.assertEqual(row['reconstructed_activity']['indexed_root_calls'], 0)
        self.conn.execute('UPDATE files SET missing_since_ms=1')
        row = self.found(case)
        self.assertEqual(row['category'], 'enforced_pause')
        self.assertIsNone(row['reconstructed_activity'])
        self.assertFalse(row['provenance']['session_corroborated'])

    def test_contradictory_evidence_is_not_corroboration(self):
        case = copy.deepcopy(self.fixture['D'])
        case['session_evidence'][0].update(range_stop=False, range_reason=None)
        row = interruptions.report(handoff=dict(version=1, cases=[case]))['rows'][0]
        self.assertEqual(row['category'], 'unknown')
        self.assertFalse(row['provenance']['session_corroborated'])

    def test_warning_stop_preserves_observed_warning_reason(self):
        for reason in ('active', 'spawns', 'compactions'):
            case = copy.deepcopy(self.fixture['D'])
            case['hook_events'][-1]['reason'] = reason
            with self.subTest(reason=reason):
                row = interruptions.report(handoff=dict(version=1, cases=[case]))['rows'][0]
                self.assertEqual(row['subcategory'], 'warning_stop')
                self.assertEqual(row['reason'], reason)
