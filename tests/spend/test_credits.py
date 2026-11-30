import unittest

from obs.spend import credits, replay

M = 60_000


def sample(at_ms, balance, weekly=None):
    return {"at_ms": at_ms, "balance": balance, "weekly_used_percent": weekly}


def point(at_ms, lo, hi=None):
    hi = lo if hi is None else hi
    return {"at_ms": at_ms, "lo": lo, "hi": hi, "conflict": lo != hi}


class MergeTests(unittest.TestCase):
    def test_merge_dedups_collapses_conflicts_and_drops_nulls(self):
        points = credits.merge([sample(30, 80.0), sample(10, 100.0), sample(10, 100.0),
                                sample(20, 90.0), sample(20, 100.0), sample(25, None)])
        self.assertEqual(points, [point(10, 100.0), point(20, 90.0, 100.0), point(30, 80.0)])

    def test_decrease_across_file_boundary(self):
        file_a = [sample(1 * M, 100.0), sample(2 * M, 100.0)]
        file_b = [sample(3 * M, 90.0), sample(4 * M, 90.0)]
        points = credits.merge([*file_a, *file_b])
        self.assertEqual(credits.first_decrease(points, 0 * M + 1 * M), 3 * M)
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": 10.0, "ambiguous": False})

    def test_out_of_order_files_merged_chronologically(self):
        file_a = [sample(1 * M, 100.0), sample(2 * M, 95.0)]
        file_b = [sample(3 * M, 90.0), sample(4 * M, 85.0)]
        points = credits.merge([*file_b, *file_a])
        self.assertEqual([p["at_ms"] for p in points], [1 * M, 2 * M, 3 * M, 4 * M])
        self.assertEqual(credits.first_decrease(points, 1 * M), 2 * M)
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": 15.0, "ambiguous": False})


class DrawnTests(unittest.TestCase):
    def test_equal_time_conflict_takes_the_low_reading_and_is_ambiguous(self):
        points = credits.merge([sample(1 * M, 100.0), sample(2 * M, 90.0), sample(2 * M, 100.0)])
        # The running minimum takes the conflict point's low reading; `ambiguous` says it is unsettled.
        self.assertEqual(credits.drawn(points, 2 * M, 3 * M), {"value": 10.0, "ambiguous": True})
        self.assertEqual(credits.first_decrease(points, 1 * M), "unknown")

    def test_equal_time_topup_compatible_pair(self):
        points = credits.merge([sample(1 * M, 90.0), sample(2 * M, 90.0), sample(2 * M, 100.0)])
        self.assertEqual(credits.drawn(points, 2 * M, 3 * M), {"value": 0.0, "ambiguous": True})
        self.assertEqual(credits.first_decrease(points, 1 * M), "unknown")

    def test_topup_hides_a_later_draw_above_the_earlier_minimum(self):
        points = credits.merge([sample(1 * M, 100.0), sample(2 * M, 120.0), sample(3 * M, 120.0),
                                sample(4 * M, 110.0)])
        # 120 -> 110 never falls below the 100 before the window: the running minimum did not move.
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": 0.0, "ambiguous": False})
        self.assertEqual(credits.first_decrease(points, 1 * M), 4 * M)

    def test_drawn_counts_a_lagging_reading_once(self):
        points = credits.merge([sample(1 * M, 100.0), sample(2 * M, 90.0), sample(3 * M, 95.0),
                                sample(4 * M, 80.0)])
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": 20.0, "ambiguous": False})

    def test_drawn_running_minimum_ignores_rises(self):
        points = credits.merge([sample(1 * M, 100.0), sample(2 * M, 90.0), sample(3 * M, 120.0),
                                sample(4 * M, 110.0)])
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": 10.0, "ambiguous": False})

    def test_drawn_needs_a_prior_balance_and_counts_only_the_window(self):
        points = credits.merge([sample(2 * M, 100.0), sample(3 * M, 90.0), sample(9 * M, 50.0)])
        self.assertEqual(credits.drawn(points, 2 * M, 5 * M), {"value": None, "ambiguous": False})
        self.assertEqual(credits.drawn(points, 3 * M, 5 * M), {"value": 10.0, "ambiguous": False})
        self.assertEqual(credits.drawn(points, 4 * M, 9 * M), {"value": 0.0, "ambiguous": False})

    def test_drawn_ambiguous_on_any_prior_conflict(self):
        points = [point(1 * M, 100.0, 105.0), point(2 * M, 100.0), point(3 * M, 90.0)]
        self.assertTrue(credits.drawn(points, 3 * M, 5 * M)["ambiguous"])

    def test_weekly_change_latest_minus_last_prior(self):
        points = [point(10, 40.0), point(30, 55.0)]
        self.assertEqual(credits.weekly_change(points, 20), {"value": 15.0, "ambiguous": False})

    def test_weekly_change_negative_after_reset(self):
        points = [point(10, 90.0), point(30, 5.0)]
        self.assertEqual(credits.weekly_change(points, 20)["value"], -85.0)

    def test_weekly_change_none_without_prior(self):
        self.assertIsNone(credits.weekly_change([point(30, 5.0)], 20)["value"])
        self.assertEqual(credits.weekly_change([], 20), {"value": None, "ambiguous": False})

    def test_weekly_change_none_and_flag_without_prior(self):
        self.assertEqual(credits.weekly_change([point(30, 5.0, 6.0)], 20), {"value": None, "ambiguous": True})

    def test_weekly_change_ambiguous_only_on_used_points(self):
        middle = [point(10, 40.0), point(25, 50.0, 52.0), point(30, 55.0)]
        self.assertEqual(credits.weekly_change(middle, 20), {"value": 15.0, "ambiguous": False})
        latest = [point(10, 40.0), point(30, 55.0, 56.0)]
        self.assertEqual(credits.weekly_change(latest, 20), {"value": 16.0, "ambiguous": True})
        prior = [point(10, 40.0, 41.0), point(30, 55.0)]
        self.assertEqual(credits.weekly_change(prior, 20), {"value": 14.0, "ambiguous": True})


class FirstDecreaseTests(unittest.TestCase):
    def test_first_decrease_unknown_without_prior_sample(self):
        points = credits.merge([sample(2 * M, 100.0), sample(3 * M, 90.0)])
        self.assertEqual(credits.first_decrease(points, 1 * M), "unknown")
        self.assertEqual(credits.first_decrease([], 1 * M), "unknown")
        self.assertEqual(credits.first_decrease(points, 2 * M), 3 * M)

    def test_no_decrease_is_none(self):
        points = credits.merge([sample(1 * M, 100.0), sample(2 * M, 100.0), sample(3 * M, 130.0)])
        self.assertIsNone(credits.first_decrease(points, 1 * M))

    def test_conflict_inside_point_hides_later_established_debit(self):
        t0, t1, warning, t2 = 1 * M, 2 * M, 3 * M, 4 * M
        points = credits.merge([sample(t0, 100.0), sample(t1, 90.0), sample(t1, 100.0), sample(t2, 80.0)])
        decrease = credits.first_decrease(points, t0)
        self.assertEqual(decrease, "unknown")
        self.assertEqual(replay.lead({"crossed_at": warning, "detect_by": warning}, decrease), "unknown")

    def test_possible_debit_between_conflicting_neighbours_is_unknown(self):
        # {90, 100} then 95: the debit may be 5 (100 -> 95) or a top-up (90 -> 95).
        points = credits.merge([sample(1 * M, 90.0), sample(1 * M, 100.0), sample(2 * M, 95.0),
                                sample(3 * M, 50.0)])
        self.assertEqual(credits.first_decrease(points, 1 * M), "unknown")


class WeeklyTests(unittest.TestCase):
    def test_first_at_or_above(self):
        samples = [sample(1 * M, None, 98.0), sample(2 * M, None, 99.0), sample(3 * M, None, 99.0),
                   sample(3 * M, None, 100.0), sample(4 * M, None, 100.0), sample(5 * M, None, None)]
        self.assertEqual(credits.first_at_or_above(samples, "weekly_used_percent", 100), 3 * M)
        self.assertIsNone(credits.first_at_or_above(samples[:2], "weekly_used_percent", 100))
        self.assertEqual(credits.first_at_or_above(samples, "weekly_used_percent", 98.5), 2 * M)


if __name__ == "__main__":
    unittest.main()
