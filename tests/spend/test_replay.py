import unittest
from datetime import date, datetime, timedelta, timezone

from obs.spend import replay
from obs.spend.config import DEFAULTS
from support.spend_index import index_conn

S = 1000
M = 60 * S
H = 60 * M
DAY = 24 * H
START = date(2026, 10, 10)
# A two-day history keeps the fixture small; three trees per harness make a threshold.
# The fixtures predate Amendment 1: one K of 2 and a 24 h trip window keep their numbers.
CFG = {**DEFAULTS, "history_days": 2, "min_trees": 3, "k_claude_code": 2.0, "k_codex": 2.0,
       "window_hours": 24, "info_window_hours": 6}


def day(offset):
    return START + timedelta(days=offset)


def ms(offset, hour=0, minute=0, second=0):
    midnight = datetime.combine(day(offset), datetime.min.time(), tzinfo=timezone.utc)
    return int(midnight.timestamp() * 1000) + hour * H + minute * M + second * S


class ReplayRunTests(unittest.TestCase):
    def setUp(self):
        self.conn, self.session, self.turn = index_conn(self)
        self.serial = 0

    def tree(self, name, turns, harness="codex"):
        self.session(harness, name)
        for at_ms, tokens in turns:
            self.serial += 1
            self.turn(harness, name, f"r{self.serial}", at_ms, tokens, 0)

    def background(self, first, last, tokens=50, per_day=3, harness="codex"):
        """`per_day` single-turn trees of `tokens` at 06:00 on each day offset in [first, last]."""
        for offset in range(first, last + 1):
            for n in range(per_day):
                self.tree(f"bg-{harness}{offset}-{n}-{tokens}", [(ms(offset, 6), tokens)], harness)

    def run_replay(self, last=2, cfg=CFG):
        return replay.run(self.conn, START, day(last), cfg)

    def by_day(self, result):
        return {entry["day"]: entry for entry in result["days"]}

    def roots(self, rows):
        return [row["root"] for row in rows]

    def test_day_baseline_uses_only_prior_data(self):
        self.background(-5, 3)
        self.tree("big", [(ms(1, 10), 10_000)])
        result = self.run_replay()
        days = self.by_day(result)
        self.assertEqual(days[day(1).isoformat()]["harnesses"]["codex"]["threshold"], 100.0)
        self.assertEqual(days[day(2).isoformat()]["harnesses"]["codex"]["threshold"], 100.0)
        self.assertEqual(days[day(2).isoformat()]["excluded"], ["codex:big"])
        [crossing] = result["crossings"]
        self.assertEqual(crossing["root"], "codex:big")
        self.assertEqual(crossing["crossed_at"], ms(1, 10))
        self.assertEqual((crossing["value"], crossing["threshold"]), (10_000, 100.0))
        self.assertEqual(crossing["baseline_id"], days[day(1).isoformat()]["baseline_id"])
        self.assertEqual(result["episodes"], [{"root": "codex:big", "harness": "codex",
                                               "episode": f"codex:big@{ms(1, 10)}",
                                               "opened_at": ms(1, 10), "closed_at": ms(2, 10)}])

    def test_added_index_harness_never_opens_or_shifts_replay_episodes(self):
        self.background(-5, 3)
        self.tree("agy-big", [(ms(-2, 10), 1_000_000), (ms(1, 10), 1_000_000)], harness="agy")
        result = self.run_replay()
        self.assertEqual(result["crossings"], [])
        self.assertEqual(result["episodes"], [])
        self.assertEqual(self.by_day(result)[day(1).isoformat()]["harnesses"]["codex"]["threshold"], 100.0)

    def test_exclusion_shared_rule_ages_out(self):
        self.background(-5, 5)
        self.tree("old", [(ms(0, 10), 10_000), (ms(2, 12), 50)])
        result = self.run_replay(last=4)
        days = self.by_day(result)
        self.assertEqual(result["episodes"][0]["closed_at"], ms(1, 10))
        excluded_day = days[day(3).isoformat()]
        self.assertEqual(excluded_day["excluded"], ["codex:old"])
        self.assertEqual(excluded_day["harnesses"]["codex"]["trees"], 6)
        included_day = days[day(4).isoformat()]
        self.assertEqual(included_day["excluded"], [])
        self.assertEqual(included_day["harnesses"]["codex"]["trees"], 7)

    def test_ongoing_episode_stays_excluded(self):
        self.background(-5, 6)
        self.tree("steady", [(ms(0) + n * H, 10) for n in range(7 * 24)])
        result = self.run_replay(last=5)
        self.assertEqual(result["episodes"], [{"root": "codex:steady", "harness": "codex",
                                               "episode": f"codex:steady@{ms(0, 10)}",
                                               "opened_at": ms(0, 10), "closed_at": None}])
        last = self.by_day(result)[day(5).isoformat()]
        self.assertEqual(last["excluded"], ["codex:steady"])
        self.assertEqual(last["harnesses"]["codex"]["threshold"], 100.0)

    def test_slow_burn_trips_on_72h_only(self):
        cfg = {**CFG, "window_hours": 72, "info_window_hours": 24}
        self.background(-5, 4, per_day=100)
        # 40 every 12 h: any 24 h holds at most 80 (under the 100 threshold), 72 h reaches 120.
        slow = [(ms(0, 6) + n * 12 * H, 40) for n in range(8)]
        self.tree("slow", slow)
        result = self.run_replay(last=3, cfg=cfg)
        [crossing] = result["crossings"]
        self.assertEqual(crossing["root"], "codex:slow")
        # The 72 h sum first exceeds 100 at the third response, 24 h after the first: 40 + 40 + 40 = 120.
        self.assertEqual((crossing["crossed_at"], crossing["value"]), (slow[2][0], 120))
        self.assertEqual(result["transient"], [])
        self.assertEqual(result["params"]["window_hours"], 72)
        self.assertEqual(result["params"]["info_window_hours"], 24)
        self.assertEqual(result["params"]["k"], {"claude-code": 2.0, "codex": 2.0})

    def test_72h_window_boundary(self):
        cfg = {**CFG, "window_hours": 72, "info_window_hours": 24}
        self.background(-5, 4, per_day=100)
        t = ms(1, 12)
        # At t, the response exactly 72 h earlier is out; one millisecond newer is in.
        self.tree("out", [(t - 259_200_000, 60), (t, 60)])
        self.tree("in", [(t - 259_199_999, 60), (t, 60)])
        result = self.run_replay(last=2, cfg=cfg)
        # "in" crosses at t, then its first response leaves the window 1 ms later (transient).
        self.assertEqual(self.roots(result["crossings"]), [])
        self.assertEqual(self.roots(result["transient"]), ["codex:in"])

    def test_hysteresis_close_below_point_eight(self):
        self.background(-5, 3)
        t0 = ms(0, 1)
        self.tree("hyst", [(t0, 21), (t0 + H, 11), (t0 + 2 * H, 79)])
        result = self.run_replay()
        [crossing] = result["crossings"]
        self.assertEqual((crossing["crossed_at"], crossing["value"]), (t0 + 2 * H, 111))
        # At t0 + 24 h the sum is 90 (0.9x) and the episode stays open; at t0 + 25 h it is 79.
        [episode] = result["episodes"]
        self.assertEqual(episode["closed_at"], t0 + 25 * H)

    def test_warmup_days_not_in_verdict(self):
        self.background(-5, 3)
        self.tree("early", [(ms(-1, 10), 10_000)])
        self.tree("early-extra", [(ms(-2, 10), 10_000)])
        result = self.run_replay()
        self.assertEqual(result["warmup_from"], day(-2).isoformat())
        self.assertEqual([(entry["day"], entry["warmup"]) for entry in result["days"]],
                         [(day(n).isoformat(), n < 0) for n in range(-2, 3)])
        self.assertEqual(sorted(self.roots(result["crossings"])), ["codex:early", "codex:early-extra"])
        self.assertTrue(all(row["warmup"] for row in result["crossings"]))
        self.assertEqual(replay.verdict(result, {"codex:early"}),
                         {"pass": False, "missing": ["codex:early"], "extra": [], "claude_trips": []})

    def test_insufficient_days_reported_not_filled(self):
        self.background(-5, 3)
        self.tree("one-more", [(ms(-1, 12), 50)])
        self.tree("big", [(ms(2, 10), 10_000)])
        result = self.run_replay(cfg={**CFG, "min_trees": 7})
        days = self.by_day(result)
        self.assertEqual(days[day(0).isoformat()]["harnesses"]["codex"]["threshold"], 100.0)
        self.assertEqual(days[day(2).isoformat()]["harnesses"]["codex"],
                         {"state": "insufficient", "threshold": None, "p99": None, "k": 2.0,
                          "trees": 6, "p99_info": None})
        self.assertEqual(result["insufficient_days"],
                         {"claude-code": [day(n).isoformat() for n in range(-2, 3)],
                          "codex": [day(-2).isoformat(), day(-1).isoformat(), day(2).isoformat()]})
        self.assertEqual(result["crossings"], [])
        self.assertEqual(result["transient"], [])

    def test_days_before_thirty_days_of_history_insufficient(self):
        # Enough trees from day 0 on, but the harness's first turn is day -2 06:00: day 0's
        # window [day -2, day 0) starts before it; day 1's [day -1, day 1) does not.
        self.background(-2, 3)
        self.tree("early-big", [(ms(0, 10), 10_000)])
        self.tree("late-big", [(ms(1, 10), 50_000)])
        result = self.run_replay()
        days = self.by_day(result)
        self.assertEqual(days[day(0).isoformat()]["harnesses"]["codex"],
                         {"state": "insufficient", "threshold": None, "p99": None, "k": 2.0,
                          "trees": 6, "p99_info": None, "reason": "history"})
        # No episode opened on day 0, so early-big's spend is in day 1's baseline: 2 x 10_000.
        self.assertEqual(days[day(1).isoformat()]["harnesses"]["codex"],
                         {"state": "ok", "threshold": 20_000.0, "p99": 10_000, "k": 2.0, "trees": 7,
                          "p99_info": 10_000})
        self.assertEqual(result["insufficient_days"]["codex"],
                         [day(-2).isoformat(), day(-1).isoformat(), day(0).isoformat()])
        self.assertEqual(self.roots(result["crossings"]), ["codex:late-big"])
        self.assertEqual(result["transient"], [])

    def test_previous_day_boundary_response_counted(self):
        self.background(-5, 3)
        # Neither response alone exceeds 100; at 12:05 the window still holds yesterday's 12:30.
        self.tree("edge", [(ms(0, 12, 30), 30), (ms(1, 12, 5), 80)])
        result = self.run_replay()
        [crossing] = result["crossings"]
        self.assertEqual((crossing["root"], crossing["crossed_at"], crossing["value"]),
                         ("codex:edge", ms(1, 12, 5), 110))

    def test_within_hour_crossing_vs_credit_decrease(self):
        self.background(-5, 3)
        self.tree("early-warning", [(ms(1, 9, 10), 500)])
        self.tree("late-warning", [(ms(1, 9, 55), 500)])
        result = self.run_replay()
        crossings = {row["root"]: row for row in result["crossings"]}
        self.assertEqual((result["params"]["poll_max_ms"], result["params"]["cycle_seconds"]), (135_000, 20.0))
        self.assertEqual(crossings["codex:early-warning"]["detect_by"], ms(1, 9, 12, 35))
        first_decrease = ms(1, 9, 30)
        self.assertIs(replay.lead(crossings["codex:late-warning"], first_decrease), False)
        self.assertIs(replay.lead(crossings["codex:early-warning"], first_decrease), True)

    def test_decrease_within_timer_margin_not_certified(self):
        crossing = {"crossed_at": ms(0, 9, 10), "detect_by": ms(0, 9, 12, 35)}
        self.assertIs(replay.lead(crossing, ms(0, 9, 12, 25)), False)
        self.assertIs(replay.lead(crossing, ms(0, 9, 12, 35)), False)
        self.assertIs(replay.lead(crossing, ms(0, 9, 12, 36)), True)
        self.assertEqual(replay.lead(crossing, "unknown"), "unknown")
        self.assertEqual(replay.lead(crossing, None), "unknown")

    def test_transient_crossing_never_certifies(self):
        self.background(-5, 3)
        # The 40-token response expires 60 s after the 70-token one lands.
        self.tree("blip", [(ms(0, 9, 1), 40), (ms(1, 9), 70)])
        result = self.run_replay()
        self.assertEqual(result["crossings"], [])
        self.assertEqual(result["episodes"], [])
        [row] = result["transient"]
        self.assertEqual({key: row[key] for key in ("root", "harness", "crossed_at", "fell_at")},
                         {"root": "codex:blip", "harness": "codex", "crossed_at": ms(1, 9),
                          "fell_at": ms(1, 9, 1)})
        self.assertNotIn("detect_by", row)
        with self.assertRaises(ValueError):
            replay.lead(row, ms(1, 10))
        self.assertEqual(replay.verdict(result, set())["extra"], ["codex:blip"])

    def test_fall_at_poll_boundary_is_transient(self):
        self.background(-5, 3)
        self.tree("boundary", [(ms(0, 9, 2, 15), 40), (ms(1, 9), 70)])
        self.tree("past", [(ms(0, 9, 2, 15) + 1, 40), (ms(1, 9), 70)])
        result = self.run_replay()
        self.assertEqual(self.roots(result["transient"]), ["codex:boundary"])
        self.assertEqual(self.roots(result["crossings"]), ["codex:past"])

    def test_threshold_drop_at_midnight_crosses_at_day_start(self):
        cfg = {**CFG, "history_days": 1, "min_trees": 200}
        self.tree("first", [(ms(-2, 6), 1)])  # history starts before day -1
        self.background(-1, -1, tokens=60, per_day=200)
        self.background(0, 0, tokens=40, per_day=200)
        self.tree("flat", [(ms(0, 20), 90)])
        result = self.run_replay(last=1, cfg=cfg)
        days = self.by_day(result)
        self.assertEqual(days[day(0).isoformat()]["harnesses"]["codex"]["threshold"], 120.0)
        self.assertEqual(days[day(1).isoformat()]["harnesses"]["codex"]["threshold"], 80.0)
        [crossing] = result["crossings"]
        self.assertEqual((crossing["root"], crossing["crossed_at"], crossing["value"]),
                         ("codex:flat", ms(1), 90))

    def test_claude_code_tree_trips_and_is_reported(self):
        self.background(-5, 3)
        self.background(-5, 3, harness="claude-code")
        self.tree("cc", [(ms(1, 10), 10_000)], harness="claude-code")
        result = self.run_replay()
        self.assertEqual(replay.verdict(result, set()),
                         {"pass": False, "missing": [], "extra": ["claude-code:cc"],
                          "claude_trips": ["claude-code:cc"]})

    def test_end_before_start_refused(self):
        with self.assertRaises(ValueError):
            replay.run(self.conn, START, day(-1), CFG)


def row(root, warmup=False):
    return {"root": root, "harness": root.partition(":")[0], "warmup": warmup}


class VerdictTests(unittest.TestCase):
    def test_verdict_pass_and_extra(self):
        result = {"crossings": [row("codex:a"), row("codex:b"), row("codex:x"), row("codex:w", True)],
                  "transient": [row("codex:t"), row("codex:a"), row("codex:v", True)]}
        self.assertEqual(replay.verdict(result, {"codex:a", "codex:b"}),
                         {"pass": True, "missing": [], "extra": ["codex:t", "codex:x"],
                          "claude_trips": []})
        self.assertEqual(replay.verdict({"crossings": [row("codex:a")], "transient": []}, {"codex:a"}),
                         {"pass": True, "missing": [], "extra": [], "claude_trips": []})
        # A transient crossing is not a trip of an expected root.
        self.assertEqual(replay.verdict({"crossings": [], "transient": [row("codex:a")]}, {"codex:a"}),
                         {"pass": False, "missing": ["codex:a"], "extra": [], "claude_trips": []})
        claude = {"crossings": [row("codex:a")], "transient": [row("claude-code:c")]}
        self.assertEqual(replay.verdict(claude, {"codex:a"}),
                         {"pass": False, "missing": [], "extra": ["claude-code:c"],
                          "claude_trips": ["claude-code:c"]})


OCT = "codex:01b50000-0000-7000-8000-000000000001"
NOV = "codex:01b50000-0000-7000-8000-000000000002"


def accepted_shape(**changes):
    def lead(precedes):
        return {"crossed_at": 1, "detect_by": 2, "first_decrease_at": 3, "first_weekly_100_at": None,
                "precedes_credit": precedes}
    rows = [{"root": root, "harness": "codex", "warmup": False} for root in (OCT, NOV)]
    result = {"crossings": rows, "transient": [],
              "verdict": {"pass": True, "missing": [], "extra": [], "claude_trips": []},
              "lead": {OCT: lead("unknown"), NOV: lead(True)},
              "acceptance_contract": {"expected": [OCT, NOV], "lead_roots": [NOV]}}
    for key, value in changes.items():
        result[key] = value
    return result


class AcceptTests(unittest.TestCase):
    def test_accept_lead_root_only(self):
        self.assertEqual(replay.accept(accepted_shape()), {"accepted": True, "reasons": []})

    def test_accept_rejects_unknown_lead_root_extra_or_empty_lead_roots(self):
        base = accepted_shape()
        cases = {
            "unknown lead root": {"acceptance_contract": {"expected": [OCT, NOV], "lead_roots": [OCT]}},
            "false lead root": {"lead": {**base["lead"], NOV: {**base["lead"][NOV], "precedes_credit": False}}},
            "lead root without lead": {"lead": {OCT: base["lead"][OCT]}},
            "empty lead roots": {"acceptance_contract": {"expected": [OCT, NOV], "lead_roots": []}},
            "lead root not expected": {"acceptance_contract": {"expected": [OCT], "lead_roots": [NOV]}},
            "extra": {"verdict": {"pass": True, "missing": [], "extra": ["codex:x"], "claude_trips": []}},
            "claude trip": {"verdict": {"pass": True, "missing": [], "extra": [],
                                        "claude_trips": ["claude-code:c"]}},
            "not pass": {"verdict": {"pass": False, "missing": [NOV], "extra": [], "claude_trips": []}},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                verdict = replay.accept(accepted_shape(**changes))
                self.assertIs(verdict["accepted"], False)
                self.assertTrue(verdict["reasons"])

    def test_accept_refuses_wrong_typed_contract_lead_or_verdict(self):
        base = accepted_shape()
        cases = {
            "lead_roots not a list": {"acceptance_contract": {"expected": [OCT, NOV], "lead_roots": 5}},
            "expected not a list": {"acceptance_contract": {"expected": OCT, "lead_roots": [NOV]}},
            "lead root not a string": {"acceptance_contract": {"expected": [OCT, NOV], "lead_roots": [[NOV]]}},
            "lead not an object": {"lead": [NOV]},
            "lead entry not an object": {"lead": {**base["lead"], NOV: True}},
            "extra not a list": {"verdict": {**base["verdict"], "extra": 1}},
            "claude_trips not a list": {"verdict": {**base["verdict"], "claude_trips": "c"}},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, "not a replay result with an acceptance contract"):
                    replay.accept(accepted_shape(**changes))

    def test_accept_refuses_a_verdict_that_does_not_follow(self):
        rows = [{"root": OCT, "harness": "codex", "warmup": False}]
        result = accepted_shape(crossings=rows)  # NOV is expected but never crossed
        verdict = replay.accept(result)
        self.assertIs(verdict["accepted"], False)
        reason = " ".join(verdict["reasons"])
        self.assertIn(str(result["verdict"]), reason)
        self.assertIn(str(replay.verdict(result, {OCT, NOV})), reason)

    def test_accept_rejects_wrong_typed_crossings(self):
        row = {"root": OCT, "harness": "codex", "warmup": False}
        cases = {
            "crossings a dict": {"crossings": {"root": OCT}},
            "transient a dict": {"transient": {"root": OCT}},
            "row without warmup": {"crossings": [{"root": OCT, "harness": "codex"}]},
            "row warmup not a bool": {"crossings": [{**row, "warmup": 0}]},
            "row root not a string": {"crossings": [{**row, "root": 1}]},
            "row harness not a string": {"transient": [{**row, "harness": None}]},
            "row not an object": {"transient": ["x"]},
            "crossings absent": {"crossings": None},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    replay.accept(accepted_shape(**changes))

    def test_accept_refuses_a_result_without_its_contract(self):
        result = accepted_shape()
        del result["acceptance_contract"]
        with self.assertRaises(ValueError):
            replay.accept(result)


if __name__ == "__main__":
    unittest.main()
