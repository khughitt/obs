import json
from pathlib import Path
import tempfile
import unittest

from obs.environment import declarations
from obs.evidence import outcome_notes
from obs.evidence import call_targets
from obs.index import db
from obs.views import apply
from obs.work import activity
from support.dashboard_fixtures import add_event
from support.postmortem_fixtures import A, B, FOREIGN, HOUR, OWN, candidate, completed, session, task, window

C = 'demo-00000c'
# Frozen resolver answers for the fixture's own and foreign paths: no resolver runs.
ANSWERS = {path: {'input': path, 'kind': 'path', 'status': 'resolved', 'prefix': prefix,
                  'root': root, 'via': 'root', 'location': root, 'relpath': path[len(root)+1:]}
           for path, prefix, root in ((OWN, 'demo', '/w/demo'), (FOREIGN, 'ops', '/w/ops'))}


def note(conn, task_id, at, text, key=None):
    """A task note as join indexes it: `tools:` notes through the parser, others as plain notes."""
    n = conn.execute('SELECT COALESCE(MAX(note_index), -1)+1 FROM task_events '
                     'WHERE task_id = ?', (task_id,)).fetchone()[0]
    parsed = outcome_notes.parse_tools(text)
    if parsed is None:
        add_event(conn, task_id, n, at, 'note', key)
    elif 'malformed' in parsed:
        add_event(conn, task_id, n, at, 'tools', key, state='tools_malformed')
    else:
        add_event(conn, task_id, n, at, 'tools', key, state='declared', detail=json.dumps(parsed['names']))


def park(conn, task_id, at, key='codex:s'):
    n = conn.execute('SELECT COALESCE(MAX(note_index), -1)+1 FROM task_events '
                     'WHERE task_id = ?', (task_id,)).fetchone()[0]
    add_event(conn, task_id, n, at, 'park', key)


class Declarations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # No `tasks` on PATH: a resolver run would fail; the snapshots use frozen answers.
        self.env = {'PATH': '/nonexistent', 'HOME': str(Path(tmp.name)/'h')}
        self.conn = db.open_index(Path(tmp.name)/'state')
        self.addCleanup(self.conn.close)
        completed(self.conn)

    def snapshot(self, resolved=True):
        apply.apply_views(self.conn)
        snapshot = activity.load(self.conn)
        if resolved:
            activity.resolve_calls(snapshot, self.conn, self.env, frozen=ANSWERS, fingerprint='f'*64)
        return snapshot

    def slices(self, result):
        return [(s['task_id'], s['start_ms'], s['end_ms'], s['names'], s['note_at_ms'])
                for s in result['slices']]

    def test_declared_names_excludes_done_tasks(self):
        task(self.conn, A)
        task(self.conn, B, status='done')
        task(self.conn, C, status='todo')
        task(self.conn, 'demo-00000d', status='dropped')
        task(self.conn, 'demo-00000e', status='blocked')
        note(self.conn, A, 0, 'tools: jq, rg')
        note(self.conn, A, HOUR, 'tools: fd')
        note(self.conn, A, 2*HOUR, 'tools: fd;rm')   # malformed: fd stays in effect
        note(self.conn, B, 0, 'tools: curl')
        note(self.conn, C, 0, 'tools: jq')
        note(self.conn, 'demo-00000d', 0, 'tools: wget')
        note(self.conn, 'demo-00000e', 0, 'tools: sqlite3')
        note(self.conn, 'demo-00000e', HOUR, 'tools: none')
        self.assertEqual(declarations.declared_names(self.conn), ['fd', 'jq'])

    def test_declaration_changed_mid_interval_gives_two_slices(self):
        task(self.conn)
        session(self.conn, spans=((0, 3*HOUR),))
        window(self.conn)
        note(self.conn, A, 0, 'tools: jq')
        note(self.conn, A, HOUR, 'tools: jq, rg', 'codex:s')
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual(result['outcome'], 'declared')
        self.assertEqual(self.slices(result), [(A, 0, HOUR, ['jq'], 0),
                                               (A, HOUR, 3*HOUR, ['jq', 'rg'], HOUR)])
        self.assertEqual(result['diagnostics'], [])

    def test_task_started_after_session_start_gets_declaration(self):
        task(self.conn)
        session(self.conn, spans=((0, 3*HOUR),))
        note(self.conn, A, 0, 'tools: jq')       # declared before this session picked A up
        window(self.conn, start=HOUR)
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual(result['outcome'], 'declared')
        self.assertEqual(self.slices(result), [(A, HOUR, 3*HOUR, ['jq'], 0)])

    def test_post_park_note_is_not_in_any_slice(self):
        task(self.conn)
        session(self.conn, spans=((0, 3*HOUR),))
        window(self.conn)
        note(self.conn, A, HOUR//2, 'tools: jq', 'codex:s')
        park(self.conn, A, HOUR)
        note(self.conn, A, 3*HOUR//2, 'tools: rg', 'codex:s')
        note(self.conn, A, 2*HOUR, 'still looking', 'codex:s')
        snapshot = self.snapshot()
        # The session kept working on A after the park: a continuation, not a window.
        continued = [(f['start_ms'], f['end_ms'], f['candidate_ids'], f['basis'])
                     for f in activity.attribute(snapshot)['fragments']]
        self.assertIn((HOUR, 2*HOUR, [A], 'continuation'), continued)
        result = declarations.for_session(snapshot, self.conn, 'codex:s')
        self.assertEqual(result['outcome'], 'declared')
        self.assertEqual(self.slices(result), [(A, HOUR//2, HOUR, ['jq'], HOUR//2)])

    def test_off_task_stretch_excluded_from_slice(self):
        task(self.conn)
        session(self.conn, spans=((0, 2*HOUR),))
        window(self.conn)
        note(self.conn, A, 0, 'tools: jq')
        candidate(self.conn, 10, HOUR//2, paths=[FOREIGN])   # opens an off-task stretch
        candidate(self.conn, 20, HOUR, paths=[OWN])          # closes it
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual(result['outcome'], 'declared')
        self.assertEqual(self.slices(result), [(A, 0, HOUR//2, ['jq'], 0),
                                               (A, HOUR, 2*HOUR, ['jq'], 0)])

    def test_unresolved_snapshot_fails_early(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        with self.assertRaisesRegex(ValueError, 'call targets unresolved'):
            declarations.for_session(self.snapshot(resolved=False), self.conn, 'codex:s')

    def test_blocked_task_is_association_unknown(self):
        task(self.conn, missing_since_ms=1)
        session(self.conn)
        window(self.conn)
        note(self.conn, A, 0, 'tools: jq')
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual((result['outcome'], result['slices']), ('association_unknown', []))
        self.assertEqual(result['diagnostics'], [{'kind': 'task_blocked', 'task_id': A}])

    def test_unavailable_or_unindexed_session_is_association_unknown(self):
        task(self.conn)
        session(self.conn)
        window(self.conn)
        note(self.conn, A, 0, 'tools: jq')
        stale = ','.join(v for v in db.extractor_stamp('codex').split(',') if v != call_targets.VERSION)
        self.conn.execute('UPDATE files SET extractors = ?', (stale,))
        snapshot = self.snapshot()
        result = declarations.for_session(snapshot, self.conn, 'codex:s')
        self.assertEqual((result['outcome'], result['slices']), ('association_unknown', []))
        [diagnostic] = result['diagnostics']
        self.assertEqual(diagnostic['kind'], 'session_unavailable')
        self.assertIn('call_targets_unavailable', diagnostic['reasons'])
        self.assertEqual(declarations.for_session(snapshot, self.conn, 'codex:other'),
                         {'outcome': 'association_unknown', 'slices': [],
                          'diagnostics': [{'kind': 'session_not_indexed', 'session_key': 'codex:other'}]})

    def test_shared_unrelated_windows_are_ambiguous(self):
        task(self.conn, A)
        task(self.conn, B)
        session(self.conn)
        window(self.conn, A)
        window(self.conn, B)
        note(self.conn, A, 0, 'tools: jq')
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual((result['outcome'], result['slices']), ('association_ambiguous', []))
        self.assertEqual(result['diagnostics'], [{'kind': 'association_ambiguous', 'candidate_ids': [A, B],
                                                  'start_ms': 0, 'end_ms': HOUR}])

    def test_session_without_a_window_has_no_association(self):
        task(self.conn)
        session(self.conn)
        note(self.conn, A, 0, 'tools: jq')
        result = declarations.for_session(self.snapshot(), self.conn, 'codex:s')
        self.assertEqual(result, {'outcome': 'no_association', 'slices': [], 'diagnostics': []})


if __name__ == '__main__':
    unittest.main()
