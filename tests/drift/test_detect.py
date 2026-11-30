import datetime
import unittest

from obs.drift import _detect
from obs.drift._series import Cell

START = datetime.date(2026, 6, 1)
KEY = ("sessions.questions/human_turns", "codex", None, None)
BASE = [8, 9, 10] * 10          # 30 days, range [8, 10]


def day(offset):
    return START + offset * _detect.DAY


def run(values, breaks=(), expects=(), baseline=True):
    tracker = _detect.Tracker(KEY, [day(offset) for offset in breaks], expects, baseline=baseline)
    for offset, value in enumerate(values):
        tracker.step(day(offset), None if value is None else Cell(value, 1.0, value, True))
    return tracker


class BaselineTests(unittest.TestCase):
    def test_the_range_freezes_at_the_first_candidate(self):
        [episode] = run(BASE + [20, 20, 20]).episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day, episode.movement),
                         ("baseline", day(30), day(32), "up"))
        self.assertEqual((episode.baseline["min"], episode.baseline["max"]), (8, 10))
        self.assertTrue(episode.open)

    def test_a_day_back_inside_drops_the_candidate_and_it_rejoins_windows(self):
        self.assertEqual(run(BASE + [20, 9, 20, 20, 20]).episodes, [])

    def test_the_opposite_side_starts_a_new_candidate(self):
        [episode] = run(BASE + [20, 1, 1, 1]).episodes
        self.assertEqual((episode.first_day, episode.movement), (day(31), "down"))

    def test_windows_are_calendar_bounded(self):
        self.assertEqual(run([9] * 14 + [None] * 30 + [100, 100, 100]).episodes, [])
        sparse = [9 if offset % 3 == 0 else None for offset in range(60)]
        self.assertEqual(run(sparse + [100, 100, 100]).episodes, [])

    def test_an_unconfirmed_candidate_expires_after_seven_days(self):
        self.assertEqual(run(BASE + [20] + [None] * 7 + [20, 20]).episodes, [])

    def test_confirmation_on_the_sixth_day_still_confirms(self):
        # candidate day 30; the second same-side day lands on 30+6 = 36, inside the window.
        [episode] = run(BASE + [20] + [None] * 4 + [20, 20]).episodes
        self.assertEqual((episode.first_day, episode.detected_day), (day(30), day(36)))

    def test_a_third_same_side_day_on_the_expiry_boundary_is_too_late(self):
        # candidate day 30; the would-be third same-side day lands on 30+7 = 37, which
        # expires the candidate before that day is evaluated against it (its own value
        # then rejoins the window and widens the range, so no replacement opens either).
        self.assertEqual(run(BASE + [20] + [None] * 5 + [20, 20]).episodes, [])

    def test_a_non_evaluable_cell_is_skipped_even_with_a_value(self):
        tracker = _detect.Tracker(KEY)
        for offset, value in enumerate(BASE):
            tracker.step(day(offset), Cell(value, 1.0, value, True))
        tracker.step(day(30), Cell(20, 1.0, 20, False))
        for offset, value in enumerate([9, 9, 9], start=31):
            tracker.step(day(offset), Cell(value, 1.0, value, True))
        self.assertEqual(tracker.episodes, [])


class ZeroCollapseTests(unittest.TestCase):
    def test_zero_after_seven_nonzero_days_opens_one_episode(self):
        [episode] = run([5] * 10 + [0, 0, 0]).episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day),
                         ("zero-collapse", day(10), day(10)))

    def test_too_little_history_opens_nothing(self):
        self.assertEqual(run([5] * 5 + [0]).episodes, [])

    def test_recovery_needs_two_consecutive_days(self):
        [episode] = run([5] * 10 + [0, 5, 0, 5, 5]).episodes
        self.assertEqual((episode.resolution, episode.resolved_day), ("recovered", day(14)))

    def test_recovery_tolerates_an_inevaluable_day_between_recovering_days(self):
        tracker = _detect.Tracker(KEY)
        for offset, value in enumerate([5] * 10 + [0]):
            tracker.step(day(offset), Cell(value, 1.0, value, True))
        tracker.step(day(11), Cell(5, 1.0, 5, True))
        tracker.step(day(12), Cell(999, 1.0, 999, False))
        tracker.step(day(13), Cell(5, 1.0, 5, True))
        [episode] = tracker.episodes
        self.assertEqual((episode.resolution, episode.resolved_day), ("recovered", day(13)))

    def test_a_zero_collapse_opening_drops_a_pending_baseline_candidate(self):
        [episode] = run(BASE + [20, 0, 0]).episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day),
                         ("zero-collapse", day(31), day(31)))

    def test_a_zero_collapse_that_drops_an_acknowledged_candidate_is_recorded_against_the_admitting_window(self):
        # The break makes day 29's candidate acknowledged; the zero-collapse on day 31
        # drops it. The episode's baseline is judged and recorded against the window
        # that admitted the zero-collapse (candidate day rejoined, pre-reset), not the
        # post-reset window for day 30, which would otherwise be empty and crash.
        tracker = run(BASE[:29] + [20, None, 0], breaks=[30])
        [episode] = tracker.episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day),
                         ("zero-collapse", day(31), day(31)))
        self.assertEqual((episode.baseline["min"], episode.baseline["max"]), (8, 20))
        self.assertEqual(tracker.reset_day, day(30))

    def test_an_intermittent_series_does_not_zero_collapse(self):
        # A zero inside the window (offset 1) makes a zero day on offset 10 ordinary for
        # this series. Counting seven nonzero days anywhere in the window would miss that zero.
        self.assertEqual(run([5, 0] + [5] * 8 + [0]).episodes, [])

    def test_a_window_non_zero_on_every_evaluable_day_at_the_seven_day_floor_collapses(self):
        [episode] = run([5] * 7 + [0]).episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day),
                         ("zero-collapse", day(7), day(7)))

    def test_a_zero_collapse_that_drops_an_acknowledged_candidate_on_the_break_day_itself(self):
        tracker = run(BASE + [20, 0], breaks=[30])
        [episode] = tracker.episodes
        self.assertEqual((episode.detector, episode.first_day, episode.detected_day),
                         ("zero-collapse", day(31), day(31)))
        self.assertEqual((episode.baseline["min"], episode.baseline["max"]), (8, 20))
        self.assertEqual(tracker.reset_day, day(30))

    def test_a_periodic_zero_opens_exactly_one_zero_collapse(self):
        # This synthetic series stays
        # at 5 for 30 days, then zero every 4th day. The non-zero test must read the
        # *plain* window -- including days this tracker's own earlier zero-collapse
        # excludes from `_window` -- or each later zero looks non-zero again (the
        # earlier zero day having been swallowed into "busy" exclusion) and opens a
        # fresh episode; the old rule opened three here.
        cycle = [0, 5, 5, 5]
        tracker = run([5] * 30 + cycle * 8)
        collapses = [e for e in tracker.episodes if e.detector == "zero-collapse"]
        self.assertEqual(len(collapses), 1)
        self.assertEqual(collapses[0].first_day, day(30))

    def test_a_steady_series_still_collapses_under_the_plain_window(self):
        [episode] = run([5] * 20 + [0, 0]).episodes
        self.assertEqual((episode.detector, episode.first_day), ("zero-collapse", day(20)))

    def test_a_zero_collapse_with_no_range_window_uses_the_plain_window(self):
        # A confirmed "up" baseline episode that never recovers keeps accumulating
        # excluded days. Once it has stayed open longer than the 28-day window, the plain
        # window can pass (constant non-zero throughout) while the busy-aware
        # window -- which the episode's range would normally come from -- is
        # completely empty, with no pending candidate left to release days back
        # into it. Skipping the collapse here would be wrong: an "up" episode never
        # comes back down on its own, so a zero-collapse may be the only finding
        # that will ever say this series went to zero. The plain window -- which
        # just passed the non-zero test -- stands in for the range instead.
        tracker = run([10] * 30 + [20] * 40 + [0] * 5)
        baseline_episodes = [e for e in tracker.episodes if e.detector == "baseline"]
        collapses = [e for e in tracker.episodes if e.detector == "zero-collapse"]
        self.assertEqual(len(baseline_episodes), 1)
        self.assertEqual(baseline_episodes[0].movement, "up")
        self.assertTrue(baseline_episodes[0].open)
        [collapse] = collapses
        self.assertEqual((collapse.first_day, collapse.detected_day), (day(70), day(70)))
        self.assertEqual(collapse.baseline,
                         {"from": day(42), "to": day(69), "days": 28, "min": 20, "max": 20})
        self.assertTrue(collapse.open)


class BaselineDisabledTests(unittest.TestCase):
    def test_a_baseline_false_family_opens_no_baseline_episode(self):
        # A level step that would confirm a baseline episode opens nothing when the
        # family carries baseline = false in metrics.toml: its level
        # follows what the person chooses to do, not a behaviour shift.
        self.assertEqual(run(BASE + [20, 20, 20], baseline=False).episodes, [])

    def test_a_baseline_false_family_still_zero_collapses(self):
        [episode] = run([5] * 10 + [0, 0, 0], baseline=False).episodes
        self.assertEqual(episode.detector, "zero-collapse")

    def test_a_baseline_false_family_still_honors_expectations(self):
        [episode] = run([0.5, 0], expects=[{"min": 0.01, "reason": "x"}], baseline=False).episodes
        self.assertEqual(episode.detector, "expectation")


class ExpectationTests(unittest.TestCase):
    def test_one_day_below_the_floor(self):
        [episode] = run([0.5, 0], expects=[{"min": 0.01, "reason": "x"}]).episodes
        self.assertEqual((episode.detector, episode.first_day, episode.movement),
                         ("expectation", day(1), "down"))


class BreakTests(unittest.TestCase):
    def test_a_break_on_the_zero_day_detects_then_acknowledges(self):
        [episode] = run([5] * 10 + [0, 0], breaks=[10]).episodes
        self.assertEqual((episode.first_day, episode.resolution, episode.resolved_day),
                         (day(10), "acknowledged", day(10)))

    def test_a_break_on_a_candidate_day_waits_for_confirmation(self):
        tracker = _detect.Tracker(KEY, [day(30)])
        for offset, value in enumerate(BASE + [20, 20]):
            tracker.step(day(offset), Cell(value, 1.0, value, True))
        self.assertIsNone(tracker.reset_day)
        tracker.step(day(32), Cell(20, 1.0, 20, True))
        [episode] = tracker.episodes
        self.assertEqual((episode.first_day, episode.detected_day, episode.resolution,
                          episode.resolved_day), (day(30), day(32), "acknowledged", day(32)))
        self.assertEqual(tracker.reset_day, day(30))

    def test_a_break_after_recovery_leaves_it_recovered(self):
        tracker = run([5] * 10 + [0, 5, 5, 5], breaks=[13])
        [episode] = tracker.episodes
        self.assertEqual(episode.resolution, "recovered")
        self.assertEqual(tracker.reset_day, day(13))

    def test_a_break_on_a_dropped_candidate_resets_at_the_drop(self):
        tracker = run(BASE + [20, 9], breaks=[30])
        self.assertEqual(tracker.episodes, [])
        self.assertEqual(tracker.reset_day, day(30))

    def test_after_a_reset_the_baseline_needs_fourteen_new_days(self):
        tracker = run(BASE + [20, 20, 20] + [20] * 5 + [100, 100, 100], breaks=[30])
        self.assertEqual(len(tracker.episodes), 1)

    def test_an_acknowledged_candidate_expiring_resets_before_that_days_evaluation(self):
        # candidate day 30, acknowledged by the break on 30; it goes unconfirmed and
        # expires on day 37 (30+7). The reset must apply before day 37 is evaluated, so
        # its window is post-break (only day 30 so far, well under 14) and opens nothing
        # -- unlike an identical run with no break, which does confirm a new episode.
        tracker = run(BASE + [20] + [None] * 6 + [30, 30, 30], breaks=[30])
        self.assertEqual(tracker.episodes, [])
        self.assertEqual(tracker.reset_day, day(30))
        control = run(BASE + [20] + [None] * 6 + [30, 30, 30])
        self.assertEqual(len(control.episodes), 1)

    def test_an_acknowledged_candidate_dropped_by_the_opposite_side_resets_first(self):
        # candidate day 30 (up), acknowledged by the break on 30; day 31 is inside the
        # frozen range's opposite side and drops it. The reset must apply before day 31
        # tries to open a replacement candidate, so the replacement is checked against
        # the (tiny) post-break window rather than the pre-break 28-day BASE window.
        tracker = run(BASE + [20, 1, 1, 1], breaks=[30])
        self.assertEqual(tracker.episodes, [])
        self.assertEqual(tracker.reset_day, day(30))


class IdentityTests(unittest.TestCase):
    def test_derived_ids_are_deterministic_and_depend_on_the_first_day(self):
        first = run(BASE + [20, 20, 20]).episodes[0]
        again = run(BASE + [20, 20, 20]).episodes[0]
        later = run([9] + BASE + [20, 20, 20]).episodes[0]
        self.assertEqual(first.derived_id, again.derived_id)
        self.assertNotEqual(first.derived_id, later.derived_id)


import random

from obs.drift._catalog import Catalog, Family

KINDS = Family("record_counts.record_kind", "record_counts", "record_kind", "kind_share",
               "records", True, True, False)
EFFORT = Family("turns.effort", "turns", "effort", "share", "turns", True, True, True)
QUESTIONS = Family("sessions.questions/human_turns", "sessions", "questions", "rate",
                   "human_turns", False, False, True)
COMMANDS = Family("sessions.tasks_cmds/human_turns", "sessions", "tasks_cmds", "transform",
                  "human_turns", True, True, True, "command_rates", ())
NO_BASELINE = Family("sessions.tool_calls/human_turns", "sessions", "tool_calls", "rate",
                     "human_turns", False, False, True, baseline=False)


def make_catalog(breaks=(), expects=(), min_share_rows=20):
    return Catalog((KINDS, EFFORT, QUESTIONS, COMMANDS), START, {}, min_share_rows,
                   tuple(expects), tuple(breaks))


def shares(counts_by_category, total_days, family="record_counts.record_kind",
          harness="codex", model=None, cells=None):
    """{category: [numerator per day]} over a shared denominator -> cells for detect.derive."""
    cells = {} if cells is None else cells
    for offset in range(total_days):
        denominator = sum(values[offset] for values in counts_by_category.values())
        for category, values in counts_by_category.items():
            value = values[offset] / denominator if denominator else None
            cells.setdefault((family, harness, model, category), {})[day(offset)] = \
                Cell(values[offset], denominator, value, denominator > 0)
    return cells


class DeriveTests(unittest.TestCase):
    def test_a_vanished_category_stays_tracked_past_the_window(self):
        vanished = [30] * 35 + [0] * 45 + [30, 30]
        cells = shares({"A": [100] * 82, "B": vanished}, 82)
        episodes = [e for e in _detect.derive(cells, make_catalog(), day(0), day(81))
                    if e.key[3] == "B"]
        [episode] = episodes
        self.assertEqual((episode.detector, episode.first_day, episode.resolution, episode.resolved_day),
                         ("zero-collapse", day(35), "recovered", day(81)))

    def test_other_freezes_its_member_set_and_never_pools_always_own(self):
        small = [2] * 30 + [10] * 5
        cells = shares({"A": [5000] * 35, "C": small, "D": small, "NULL": [1] * 35}, 35)
        episodes = _detect.derive(cells, make_catalog(min_share_rows=1000), day(0), day(34))
        [other] = [e for e in episodes if e.key[3] == "(other)"]
        self.assertEqual(other.members, frozenset({"C", "D"}))

    def test_a_category_crossing_the_pooling_threshold_is_not_drift(self):
        # C crosses min_share_rows on day 20 and leaves the pool; the pool is then D alone.
        # Compared with a history pooled under {C, D}, day 20 would read as a zero-collapse.
        cells = shares({"A": [100] * 60, "C": [3] * 60, "D": [1] + [0] * 59}, 60)
        self.assertEqual(_detect.derive(cells, make_catalog(min_share_rows=60), day(0), day(59)), [])

    def test_breaks_match_family_or_category(self):
        breaks = [{"series": "turns.effort[NULL]", "harness": "codex", "day": day(3), "reason": "x"},
                  {"series": "turns.effort", "harness": "codex", "day": day(5), "reason": "y"}]
        loaded = make_catalog(breaks=breaks)
        self.assertEqual(_detect.tracker_for(loaded, "turns.effort", "codex", None, "NULL").breaks,
                         frozenset({day(3), day(5)}))
        self.assertEqual(_detect.tracker_for(loaded, "turns.effort", "codex", None, "high").breaks,
                         frozenset({day(5)}))
        self.assertEqual(_detect.tracker_for(loaded, "turns.effort", "claude-code", None, "NULL").breaks,
                         frozenset())

    def test_expectations_apply_to_the_harness_level_cell_only(self):
        expects = [{"series": "sessions.questions/human_turns", "harness": "codex", "min": 0.01,
                    "reason": "x"}]
        loaded = make_catalog(expects=expects)
        self.assertEqual(len(_detect.tracker_for(loaded, QUESTIONS.name, "codex", None, None).expects), 1)
        self.assertEqual(_detect.tracker_for(loaded, QUESTIONS.name, "codex", "m1", None).expects, ())

    def test_non_categorical_families_run_one_tracker_per_cell(self):
        cells = {(QUESTIONS.name, "codex", None, None):
                 {day(offset): Cell(v, 1.0, v, True) for offset, v in enumerate([5] * 10 + [0])}}
        [episode] = _detect.derive(cells, make_catalog(), day(0), day(10))
        self.assertEqual(episode.key, (QUESTIONS.name, "codex", None, None))

    def test_transform_categories_are_not_pooled(self):
        # COMMANDS is a shared-denominator transform family (rule "transform"), not "share"
        # or "kind_share"; a rare command must not be swallowed into (other) -- it runs its
        # own tracker and detects on its own, like any non-pooled category.
        cells = shares({"build": [100] * 30, "rare": [5] * 10 + [0] * 20}, 30,
                       family=COMMANDS.name)
        episodes = _detect.derive(cells, make_catalog(min_share_rows=1000), day(0), day(29))
        self.assertFalse(any(e.key[3] == "(other)" for e in episodes))
        [rare] = [e for e in episodes if e.key[3] == "rare"]
        self.assertEqual((rare.detector, rare.first_day), ("zero-collapse", day(10)))

    def test_the_other_member_set_stays_frozen_through_recovery(self):
        # Probe P1b: C spikes to 200 for 10 days (crossing min_share_rows) then falls back
        # to 2. A naive idle-pool recompute would, once C's volume drops back under the
        # threshold, silently fold C back into a *recomputed* (other) pool and never
        # register the frozen-baseline recovery. The frozen member set must stay {C, D}
        # for the life of the open (other) episode.
        cells = shares({"A": [5000] * 70, "C": [2] * 30 + [200] * 10 + [2] * 30,
                        "D": [2] * 70}, 70)
        episodes = _detect.derive(cells, make_catalog(min_share_rows=300), day(0), day(69))
        [other] = [e for e in episodes if e.key[3] == "(other)"]
        self.assertEqual((other.detector, other.first_day, other.detected_day, other.movement),
                         ("baseline", day(30), day(32), "up"))
        self.assertEqual(other.members, frozenset({"C", "D"}))
        self.assertEqual((other.resolution, other.resolved_day), ("recovered", day(41)))

    def test_an_expected_category_is_never_pooled(self):
        # A category named by an [[expect]] must always be "own" -- and therefore
        # checked -- even when its volume never crosses min_share_rows. Pooled, its
        # tracker would never run _evaluate and the expectation would silently never fire.
        expects = [{"series": "turns.effort[C]", "harness": "codex", "min": 0.05, "reason": "x"}]
        cells = shares({"A": [100] * 20, "C": [1] * 20}, 20, family="turns.effort")
        episodes = _detect.derive(cells, make_catalog(expects=expects, min_share_rows=60),
                                 day(0), day(19))
        [expectation] = episodes
        self.assertEqual((expectation.key, expectation.detector),
                         (("turns.effort", "codex", None, "C"), "expectation"))

    def test_other_zero_collapses_when_every_pooled_category_vanishes(self):
        # Probe P7: both pooled categories fall to zero at once.
        cells = shares({"A": [5000] * 50, "C": [2] * 30 + [0] * 20,
                        "D": [2] * 30 + [0] * 20}, 50)
        episodes = _detect.derive(cells, make_catalog(min_share_rows=300), day(0), day(49))
        [other] = [e for e in episodes if e.key[3] == "(other)"]
        self.assertEqual((other.detector, other.first_day, other.members),
                         ("zero-collapse", day(30), frozenset({"C", "D"})))
        self.assertTrue(other.open)

    def test_episodes_are_deterministic_under_shuffled_insertion_order(self):
        cells = shares({"A": [100] * 60, "B": [30] * 35 + [0] * 25, "C": [3] * 60,
                        "D": [1] + [0] * 59, "NULL": [1] * 60}, 60)
        cells = shares({"A": [100] * 60, "B": [30] * 20 + [60] * 40}, 60,
                       family="turns.effort", model="m1", cells=cells)
        catalog = make_catalog(min_share_rows=60)

        def signature(episodes):
            return sorted((e.derived_id, e.detected_day, e.resolution, e.members)
                          for e in episodes)

        base = signature(_detect.derive(cells, catalog, day(0), day(59)))
        for seed in range(20):
            items = list(cells.items())
            random.Random(seed).shuffle(items)
            got = signature(_detect.derive(dict(items), catalog, day(0), day(59)))
            self.assertEqual(got, base)

    def test_model_level_cells_run_independent_trackers_without_expectations(self):
        # QUESTIONS is non-categorical, but harness- and model-level cells are still
        # distinct groups: the model cell gets its own baseline episode, and (because
        # tracker_for only attaches expects when model is None) an expectation that would
        # fire against its low values never runs there.
        expects = [{"series": QUESTIONS.name, "harness": "codex", "min": 15, "reason": "x"}]
        harness_values = [20] * 33
        model_values = [8, 9, 10] * 10 + [20, 20, 20]
        cells = {(QUESTIONS.name, "codex", None, None):
                 {day(o): Cell(v, 1.0, v, True) for o, v in enumerate(harness_values)},
                 (QUESTIONS.name, "codex", "m1", None):
                 {day(o): Cell(v, 1.0, v, True) for o, v in enumerate(model_values)}}
        episodes = _detect.derive(cells, make_catalog(expects=expects), day(0), day(32))
        self.assertEqual([(e.key, e.detector) for e in episodes],
                         [((QUESTIONS.name, "codex", "m1", None), "baseline")])

    def test_a_baseline_false_family_is_wired_through_tracker_for(self):
        loaded = Catalog((KINDS, EFFORT, QUESTIONS, COMMANDS, NO_BASELINE), START, {}, 20, (), ())
        disabled = _detect.tracker_for(loaded, NO_BASELINE.name, "codex", None, None)
        self.assertFalse(disabled.baseline_enabled)
        enabled = _detect.tracker_for(loaded, QUESTIONS.name, "codex", None, None)
        self.assertTrue(enabled.baseline_enabled)
        cells = {(NO_BASELINE.name, "codex", None, None):
                 {day(o): Cell(v, 1.0, v, True) for o, v in enumerate(BASE + [20, 20, 20])}}
        self.assertEqual(_detect.derive(cells, loaded, day(0), day(32)), [])
