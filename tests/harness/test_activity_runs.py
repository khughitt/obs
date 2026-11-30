"""Compact runs keep the old clock, source order and append identity."""
import json
import unittest

from obs.harness import activity_runs


def kept_runs(times, split_at=None):
    state, rows = {}, {}
    for offset, at in enumerate(times):
        if offset == split_at:
            state = json.loads(json.dumps(state))
        row = activity_runs.tick(state, 's', at, offset)
        if row is not None:
            rows[row['start_offset']] = row
    return list(rows.values())


class ActivityRuns(unittest.TestCase):
    def test_zero_gap_keeps_run_open_and_advances_source_end(self):
        rows = kept_runs([0, 300000, 300000, 600000, 1200000, 1100000, 1150000])
        self.assertEqual([(r['start_ms'], r['end_ms']) for r in rows],
                         [(0, 600000), (1100000, 1150000)])
        self.assertEqual(rows[0]['end_offset'], 3)
        self.assertEqual(sum(r['end_ms'] - r['start_ms'] for r in rows), 650000)

    def test_backward_runs_remain_overlapping_and_survive_all_append_splits(self):
        times = [0, 300000, 200000, 400000, 400000]
        whole = kept_runs(times)
        self.assertEqual([(r['start_ms'], r['end_ms']) for r in whole],
                         [(0, 300000), (200000, 400000)])
        for split in range(len(times) + 1):
            self.assertEqual(kept_runs(times, split), whole)

    def test_first_zero_gap_does_not_create_a_run(self):
        self.assertEqual(kept_runs([1, 1]), [])
        self.assertEqual(kept_runs([1, 1, 2])[0]['start_offset'], 1)

    def test_session_clocks_are_independent_and_returned_rows_are_snapshots(self):
        state = {}
        self.assertIsNone(activity_runs.tick(state, 'a', 0, 0))
        self.assertIsNone(activity_runs.tick(state, 'b', 400000, 10))
        row = activity_runs.tick(state, 'a', 100000, 20)
        self.assertIsNone(activity_runs.tick(state, 'b', 1000000, 30))
        activity_runs.tick(state, 'a', 200000, 40)
        self.assertEqual(row, {'table': 'activity_intervals', 'session_id': 'a',
                              'start_offset': 0, 'end_offset': 20,
                              'start_ms': 0, 'end_ms': 100000})


def parser_runs(case, adapter, lines):
    offsets, at = [], 0
    for line in lines:
        offsets.append((at, line))
        at += len(line.encode('utf-8'))
    whole = None
    for split in range(len(lines) + 1):
        state = {}
        rows = list(adapter.parse(offsets[:split], state))
        state = json.loads(json.dumps(state))
        rows += list(adapter.parse(offsets[split:], state))
        runs = {}
        for row in rows:
            if row['table'] == 'activity_intervals':
                runs[(row['session_id'], row['start_offset'])] = row
        sessions = adapter.session_rows(state)
        for session in sessions:
            total = sum(r['end_ms'] - r['start_ms'] for r in runs.values()
                        if r['session_id'] == session['session_id'])
            case.assertAlmostEqual(total, session['active_seconds'] * 1000)
        result = sorted(runs.values(), key=lambda r: (r['session_id'], r['start_offset']))
        if whole is None:
            whole = result
        case.assertEqual(result, whole, split)
    return whole
