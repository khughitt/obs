"""The producer cycle: episodes with hysteresis, home credits, publishing, bounded alerts."""
import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support.codex_records import at
from obs.index import db
from obs.spend.deadline import Deadline
from obs.spend import _measure as measure
from obs.spend import readers, signals, watch
from obs.spend.config import DEFAULTS
from obs.spend.readers import Increment
from obs.state import write_private
from spend.test_measure import Fake, fixed, inc, late, make_index
from spend.test_readers import CHECKOUT, codex_reader, count, rollout, rec, meta, NATIVE, claude_env
from obs import decoder
from support.harness_metadata import DECLARATIONS
from support.hq_homes import hq_path
from support.spend_index import insert_session

H = 3_600_000
DAY = 24 * H
WINDOW = DEFAULTS["window_hours"] * H  # the 72 h trip window
NOW = 1_800_000_000_000
T = 1_000_000  # every ok harness's threshold in these tests
CYCLE = DEFAULTS["cycle_seconds"]
EPISODE_TITLE = "obs: agent spend far outside normal"
STARVED_TITLE = "obs: spend producer cannot read a file in budget"
MALFORMED_TITLE = "obs: spend producer skipped malformed Codex rate limits"
UNPARSED_TITLE = "obs: spend producer cannot parse a Codex file"


def ok(threshold=T):
    return {"state": "ok", "threshold": threshold, "p99": threshold / 2, "k": 2.0, "trees": 300,
            "p99_info": 1}


def insufficient():
    return {"state": "insufficient", "threshold": None, "p99": None, "k": 2.0, "trees": 3,
            "p99_info": None}


def tree(value, complete=True, root="codex:s1", measured_at=NOW, resolved=True):
    harness, session = root.split(":", 1)
    return {"root": root, "harness": harness, "root_session": session, "root_resolved": resolved,
            "value": value, "value_info": value, "window_hours": 72,
            "info_window_hours": 24, "measured_at": measured_at, "observed_at": measured_at,
            "stale": False, "complete": complete, "children": 0, "last_context_tokens": 1,
            "responses_last_hour": 1, "codex_home": ".codex" if harness == "codex" else None}


class Send:
    """An injected `send`: records calls, optionally takes `cost` seconds of the shared clock
    (cut at `timeout_s`, which then fails), and answers with queued errors."""

    def __init__(self, clock=None, cost=0.0, errors=(), signals_path=None):
        self.calls, self.clock, self.cost, self.errors = [], clock, cost, list(errors)
        self.signals_path, self.published_before = signals_path, []

    def __call__(self, title, body, *, timeout_s):
        self.calls.append((title, body, timeout_s))
        if self.signals_path is not None:
            self.published_before.append(self.signals_path.is_file())
        if self.clock is not None:
            self.clock[0] += min(self.cost, timeout_s)
        if self.cost > timeout_s:
            return "notify-send timed out"
        return self.errors.pop(0) if self.errors else None


class Base(unittest.TestCase):
    SESSIONS = []  # `(harness, session, parent)` rows of the index; each has cwd `/c`

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name) / "state"
        self.files = Path(temp.name) / "files"
        self.files.mkdir()
        make_index(self.dir, self.SESSIONS)
        self.send = Send()

    def baseline(self, harnesses=None, computed_at=NOW - H):
        harnesses = {"codex": ok(), "claude-code": ok()} if harnesses is None else harnesses
        write_private(self.dir, signals.BASELINE, {"id": "b1", "computed_at": computed_at,
                                                   "harnesses": harnesses})

    def file(self, name, size=10):
        path = self.files / name
        path.write_bytes(b"x" * size)
        return path

    def cycle(self, found, fake, now=NOW, send=None, dl=None, cfg=None):
        with mock.patch.object(measure, "discover", return_value=found):
            return watch.run_cycle(self.dir, {}, now, cfg or dict(DEFAULTS), readers=fake.readers(),
                                   send=send or self.send,
                                   deadline=dl or Deadline(CYCLE, clock=fixed()[1]), discovered=[])

    def view(self):
        return json.loads((self.dir / signals.SIGNALS).read_bytes())

    def state(self):
        return json.loads((self.dir / signals.STATE).read_bytes())

    def titles(self, send=None):
        return [call[0] for call in (send or self.send).calls]


class EpisodeTests(unittest.TestCase):
    def step(self, open_, sums, now=NOW, held=frozenset()):
        return watch.episodes(open_, sums, {"codex": T}, now, DEFAULTS["close_ratio"],
                              window_ms=DEFAULTS["window_hours"] * H, held=held)

    def test_incomplete_crossing_opens_with_stable_id(self):
        open_, opened, closed = self.step({}, {"codex:s1": tree(2 * T, complete=False)})
        self.assertEqual([e["episode"] for e in opened], ["codex:s1@1800000000000"])
        self.assertEqual((open_["codex:s1"]["complete"], open_["codex:s1"]["first_crossed_at"]), (False, NOW))
        self.assertEqual(closed, [])
        self.assertEqual(self.step({}, {"codex:s1": tree(T)})[0], {})  # at the line: no crossing

    def test_close_requires_complete_below_close_line(self):
        open_, _, _ = self.step({}, {"codex:s1": tree(2 * T)})
        episode = open_["codex:s1"]["episode"]
        for value, complete in ((T // 2, False), (9 * T // 10, True), (8 * T // 10, True)):
            open_, opened, closed = self.step(open_, {"codex:s1": tree(value, complete, measured_at=NOW + 1)},
                                              NOW + 1)
            self.assertEqual((list(open_), opened, closed), (["codex:s1"], [], []), (value, complete))
            self.assertEqual((open_["codex:s1"]["episode"], open_["codex:s1"]["value"]), (episode, value))
        open_, opened, closed = self.step(open_, {"codex:s1": tree(8 * T // 10 - 1, measured_at=NOW + 2)},
                                          NOW + 2)
        self.assertEqual((open_, opened, [e["episode"] for e in closed]), ({}, [], [episode]))

    def test_absent_root_keeps_last_entry_unchanged(self):
        open_, _, _ = self.step({}, {"codex:s1": tree(2 * T)})
        before = dict(open_["codex:s1"])
        open_, opened, closed = self.step(open_, {}, NOW + 5 * H)
        self.assertEqual((open_["codex:s1"], opened, closed), (before, [], []))

    def test_dormant_open_episode_closes_after_window(self):
        """An absent root last measured a whole window ago has no in-window response left: any
        file holding one would have been discovered and measured."""
        open_, _, _ = self.step({}, {"codex:s1": tree(2 * T)})
        entry = open_["codex:s1"]
        open_, opened, closed = self.step(open_, {}, NOW + WINDOW)
        self.assertEqual((open_, opened, closed), ({}, [], [entry]))

    def test_dormant_open_episode_held_by_an_unattributed_file(self):
        """A file of the harness that has named no session may hold the tree's in-window
        responses, so the dormant close waits for it."""
        open_, _, _ = self.step({}, {"codex:s1": tree(2 * T)})
        before = dict(open_["codex:s1"])
        open_, opened, closed = self.step(open_, {}, NOW + WINDOW, held={"codex"})
        self.assertEqual((open_["codex:s1"], opened, closed), (before, [], []))
        open_, opened, closed = self.step(open_, {}, NOW + WINDOW, held={"claude-code"})
        self.assertEqual((open_, opened, closed), ({}, [], [before]))

    def test_dormant_open_episode_kept_within_window(self):
        open_, _, _ = self.step({}, {"codex:s1": tree(2 * T)})
        before = dict(open_["codex:s1"])
        open_, opened, closed = self.step(open_, {}, NOW + WINDOW - 1)
        self.assertEqual((open_["codex:s1"], opened, closed), (before, [], []))


class SeededTests(Base):
    """History episodes open in `history` but not in `open`: a seed-history import."""
    OPENED = NOW - 3 * DAY
    EPISODE = f"codex:s1@{NOW - 3 * DAY}"

    def seed(self):
        write_private(self.dir, signals.STATE, {"history": [
            {"root": "codex:s1", "harness": "codex", "episode": self.EPISODE, "opened_at": self.OPENED,
             "closed_at": None}]})

    def live(self, value, now=NOW, complete=True):
        a = self.file("a.jsonl")
        fake = Fake({a: [inc([("r1", now - 5, value, 1)], end=10, eof=complete)]})
        return self.cycle([("codex", a, ".codex")], fake, now=now)

    def history(self):
        return [item for item in self.state()["history"] if item["root"] == "codex:s1"]

    def test_seeded_open_episode_closes_when_dormant_a_window(self):
        self.baseline(computed_at=self.OPENED + WINDOW - H)
        self.seed()
        kept = self.cycle([], Fake({}), now=self.OPENED + WINDOW - 1)
        self.assertEqual((kept["open"], kept["closed"]), ([], []))
        self.assertEqual(self.history()[0]["closed_at"], None)
        result = self.cycle([], Fake({}), now=self.OPENED + WINDOW)
        self.assertEqual((result["open"], result["closed"]), ([], [self.EPISODE]))
        self.assertEqual(self.history(), [{"root": "codex:s1", "harness": "codex", "episode": self.EPISODE,
                                           "opened_at": self.OPENED, "closed_at": self.OPENED + WINDOW}])
        self.assertEqual(self.view()["trees"], [])

    def test_seeded_dormant_close_held_by_an_unattributed_file(self):
        """Cold start: a file not yet read (or not yet naming a session) may belong to the seeded
        tree, so the seeded episode stays open until every such file is attributed."""
        self.baseline(computed_at=self.OPENED + WINDOW - H)
        self.seed()
        d = self.file("d.jsonl")
        found = [("codex", d, ".codex")]
        fake = Fake({d: [inc([], sessions=(), end=5, eof=False)]})
        result = self.cycle(found, fake, now=self.OPENED + WINDOW)
        self.assertEqual((result["open"], result["closed"]), ([], []))
        self.assertEqual(self.history()[0]["closed_at"], None)
        fake.plan[str(d)] = [inc([], sessions=(("other", None),), end=10)]
        result = self.cycle(found, fake, now=self.OPENED + WINDOW + 1)
        self.assertEqual(result["closed"], [self.EPISODE])
        self.assertEqual(self.history()[0]["closed_at"], self.OPENED + WINDOW + 1)

    def test_seeded_duplicate_of_open_root_closes(self):
        self.baseline()
        duplicate = f"codex:s1@{self.OPENED}"
        live = f"codex:s1@{NOW - H}"
        write_private(self.dir, signals.STATE, {
            "history": [
                {"root": "codex:s1", "harness": "codex", "episode": duplicate, "opened_at": self.OPENED,
                 "closed_at": None},
                {"root": "codex:s1", "harness": "codex", "episode": live, "opened_at": NOW - H,
                 "closed_at": None}],
            "open": {"codex:s1": watch._entry(tree(2 * T), live, NOW - H, T)}})
        result = self.live(2 * T)
        self.assertIn(duplicate, result["closed"])
        closed = {item["episode"]: item["closed_at"] for item in self.state()["history"]}
        self.assertEqual((closed[duplicate], closed[live]), (NOW, None))

    def test_seeded_second_open_episode_for_one_root_closes(self):
        self.baseline()
        first = f"codex:s1@{self.OPENED}"
        second = f"codex:s1@{self.OPENED + 1000}"
        write_private(self.dir, signals.STATE, {
            "history": [
                {"root": "codex:s1", "harness": "codex", "episode": first, "opened_at": self.OPENED,
                 "closed_at": None},
                {"root": "codex:s1", "harness": "codex", "episode": second,
                 "opened_at": self.OPENED + 1000, "closed_at": None}],
            "open": {}})
        result = self.live(2 * T)
        self.assertEqual((result["open"], result["closed"]), (["codex:s1"], [second]))
        self.assertEqual(self.state()["open"]["codex:s1"]["episode"], first)
        closed = {item["episode"]: item["closed_at"] for item in self.state()["history"]}
        self.assertEqual((closed[first], closed[second]), (None, NOW))

    def test_seeded_open_episode_adopted_when_live_no_duplicate(self):
        self.baseline()
        self.seed()
        result = self.live(2 * T)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:s1"], [], []))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["episode"], entry["first_crossed_at"]), (self.EPISODE, self.OPENED))
        self.assertEqual(self.history(), [{"root": "codex:s1", "harness": "codex", "episode": self.EPISODE,
                                           "opened_at": self.OPENED, "closed_at": None}])
        self.assertEqual(self.state()["open"]["codex:s1"]["episode"], self.EPISODE)
        # Hysteresis closes it at adoption when a complete measurement is below the close line.
        self.seed()
        result = self.live(T // 2, now=NOW + 1)
        self.assertEqual((result["open"], result["closed"]), ([], [self.EPISODE]))
        self.assertEqual([item["closed_at"] for item in self.history()], [NOW + 1])

    def test_seeded_adopted_episode_alerts_only_above_threshold(self):
        self.baseline()
        self.seed()
        result = self.live(9 * T // 10)  # kept open (above the close line), never told: no alert
        self.assertEqual(result["open"], ["codex:s1"])
        self.assertNotIn(EPISODE_TITLE, self.titles())
        self.assertEqual(result["alerts_pending"], [])
        self.seed()
        send = Send()
        a = self.file("a.jsonl")
        result = self.cycle([("codex", a, ".codex")], Fake({a: [inc([("r1", NOW - 5, 2 * T, 1)], end=10)]}),
                            send=send)
        self.assertEqual(result["open"], ["codex:s1"])
        self.assertEqual(self.titles(send), [EPISODE_TITLE])
        self.assertEqual(list(self.state()["alerted"]), [f"episode:{self.EPISODE}"])


class CycleTests(Base):
    def test_partial_cycle_confirmed_crossing_opens_and_is_published(self):
        self.baseline()
        a, b = self.file("a.jsonl"), self.file("b.jsonl", 100)
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)],
                     b: [inc([("q1", NOW - 5, 10, 1)], sessions=(("s2", None),), end=40, eof=False)]})
        result = self.cycle([("codex", a, ".codex"), ("codex", b, ".codex")], fake)
        view = self.view()
        self.assertEqual((result["status"], view["status"], view["generated_at"]), ("partial", "partial", NOW))
        self.assertEqual(view["coverage"]["trees_unfinished"], ["codex:s2"])
        [entry] = view["trees"]
        self.assertEqual((entry["root"], entry["complete"], entry["measured_at"], entry["value"]),
                         ("codex:s1", True, NOW, 5 * T))
        self.assertEqual((entry["episode"], entry["first_crossed_at"], entry["ratio"]),
                         (f"codex:s1@{NOW}", NOW, 5.0))
        self.assertEqual((result["open"], result["opened"], result["closed"]),
                         (["codex:s1"], [f"codex:s1@{NOW}"], []))
        self.assertEqual(self.state()["history"], [{"root": "codex:s1", "episode": f"codex:s1@{NOW}",
                                                    "opened_at": NOW, "closed_at": None}])
        self.assertEqual(self.titles(), [EPISODE_TITLE])
        self.assertEqual(os.stat(self.dir / signals.SIGNALS).st_mode & 0o777, 0o600)

    def test_omitted_tree_keeps_episode_and_old_measured_at(self):
        self.baseline()
        a = self.file("a.jsonl")
        self.cycle([("codex", a, ".codex")], Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]}))
        later = NOW + 2 * 60_000
        result = self.cycle([], Fake(), now=later)
        self.assertEqual((result["status"], result["open"], result["closed"]), ("ok", ["codex:s1"], []))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["measured_at"], entry["value"], self.view()["generated_at"]),
                         (NOW, 5 * T, later))
        self.assertTrue(signals.read_view(self.dir, NOW + 600_001, DEFAULTS["stale_ms"])["trees"][0]["stale"])
        self.assertIsNone(self.state()["history"][0]["closed_at"])

    def test_open_episode_kept_while_measured_and_baseline_not_ok(self):
        """A tree still measured and spending is never dormant, whatever its harness's baseline
        state: its episode stays open (its last thresholded entry carried unchanged) through more
        than a window of an insufficient baseline, and keeps its id and single alert after."""
        self.baseline()
        a = self.file("a.jsonl")
        self.cycle([("codex", a, ".codex")], Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]}))
        [entry] = self.view()["trees"]
        episode = entry["episode"]
        self.assertEqual(self.titles(), [EPISODE_TITLE])
        later = NOW + WINDOW + H
        self.baseline({"codex": insufficient(), "claude-code": ok()}, computed_at=later - H)
        a = self.file("a.jsonl", 20)
        result = self.cycle([("codex", a, ".codex")],
                            Fake({a: [inc([("r2", later - 5, 5 * T, 1)], end=20)]}), now=later)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:s1"], [], []))
        self.assertEqual(self.view()["trees"], [entry])  # carried unchanged, measured_at NOW
        self.assertIsNone(self.state()["history"][0]["closed_at"])
        last = later + H
        self.baseline(computed_at=last - H)
        a = self.file("a.jsonl", 30)
        result = self.cycle([("codex", a, ".codex")],
                            Fake({a: [inc([("r3", last - 5, 5 * T, 1)], end=30)]}), now=last)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:s1"], [], []))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["episode"], entry["measured_at"]), (episode, last))
        self.assertEqual(len(self.state()["history"]), 1)
        self.assertEqual(self.titles().count(EPISODE_TITLE), 1)

    def test_unevaluated_root_opens_nothing_and_ages(self):
        self.baseline()
        a = self.file("a.jsonl")
        self.cycle([("codex", a, ".codex")], Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]}))
        # Next cycle: s1's file left discovery; b uses the read allowance, so c (an extreme new
        # tree) is listed but never read and its tree is never evaluated.
        b, c = self.file("b.jsonl"), self.file("c.jsonl")
        clock, read = fixed()
        fake = Fake({b: [inc([("q1", NOW, 1, 1)], sessions=(("s2", None),), end=10)],
                     c: [inc([("z1", NOW, 9 * T, 1)], sessions=(("s3", None),), end=10)]},
                    clock=clock, cost=CYCLE - DEFAULTS["publish_reserve_seconds"] + 1)
        later = NOW + 2 * 60_000
        result = self.cycle([("codex", b, ".codex"), ("codex", c, ".codex")], fake, now=later,
                            dl=Deadline(CYCLE, clock=read))
        self.assertEqual([call[0] for call in fake.calls], [str(b)])
        self.assertEqual((result["status"], result["open"], result["opened"]), ("partial", ["codex:s1"], []))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["root"], entry["measured_at"]), ("codex:s1", NOW))
        self.assertEqual(self.view()["coverage"]["files_unfinished"], 1)

    def test_history_open_close_and_retention(self):
        self.baseline()
        old = {"root": "codex:gone", "episode": "codex:gone@1", "opened_at": NOW - 70 * DAY,
               "closed_at": NOW - 61 * DAY}
        kept = {"root": "codex:kept", "episode": "codex:kept@2", "opened_at": NOW - 70 * DAY,
                "closed_at": NOW - 55 * DAY}
        write_private(self.dir, signals.STATE, {"history": [old, kept]})
        a = self.file("a.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        self.cycle([("codex", a, ".codex")], fake)
        later = NOW + WINDOW + H  # r1 has left the window; a complete zero closes the episode
        fake.plan[str(a)] = [inc([], end=10)]
        result = self.cycle([("codex", a, ".codex")], fake, now=later)
        self.assertEqual((result["open"], result["closed"]), ([], [f"codex:s1@{NOW}"]))
        self.assertEqual(self.view()["trees"], [])
        self.assertEqual(self.state()["history"], [kept, {"root": "codex:s1", "episode": f"codex:s1@{NOW}",
                                                          "opened_at": NOW, "closed_at": later}])

    def test_starved_file_alert_once(self):
        self.baseline()
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        starved = inc([], end=0, eof=False, oversized=True)
        fake = Fake({a: [starved]})
        result = self.cycle(found, fake)
        self.assertEqual(result["coverage"]["files_starved"],
                         [{"path": str(a), "reason": "record_too_large", "root": "codex:s1"}])
        self.assertEqual(self.titles(), [STARVED_TITLE])
        self.assertIn(str(a), self.send.calls[0][1])
        self.assertIn("codex:s1", self.send.calls[0][1])
        fake.plan[str(a)] = [starved]
        self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(len(self.send.calls), 1)
        fake.plan[str(a)] = [inc([], end=10)]  # read through: leaves the list
        self.assertEqual(self.cycle(found, fake, now=NOW + 2)["coverage"]["files_starved"], [])
        fake.plan[str(a)] = [inc([], end=10, eof=False, oversized=True)]
        self.cycle(found, fake, now=NOW + 3)
        self.assertEqual(self.titles(), [STARVED_TITLE, STARVED_TITLE])

    def test_malformed_rate_files_alert_once_per_home_while_listed(self):
        """A Codex format change marks every active rollout of a home at once: one alert per
        home, never one per file."""
        self.baseline()
        a, b, c = self.file("a.jsonl"), self.file("b.jsonl"), self.file("c.jsonl")
        found = [("codex", a, ".codex"), ("codex", b, ".codex"), ("codex", c, ".codex-work")]

        def plan(a_bad, b_bad, c_bad):
            return {str(path): [inc([], sessions=((session, None),), end=10,
                                    state={"rate_malformed": bad} if bad else {})]
                    for path, session, bad in ((a, "s1", a_bad), (b, "s2", b_bad), (c, "s3", c_bad))}

        fake = Fake({})
        fake.plan = plan(1, 2, 0)
        result = self.cycle(found, fake)
        self.assertEqual((result["status"], result["coverage"]["files_malformed"]), ("ok", [
            {"path": str(a), "root": "codex:s1", "codex_home": ".codex", "lines": 1},
            {"path": str(b), "root": "codex:s2", "codex_home": ".codex", "lines": 2}]))
        self.assertEqual(self.view()["coverage"]["files_malformed"], result["coverage"]["files_malformed"])
        self.assertEqual(self.titles(), [MALFORMED_TITLE])
        body = self.send.calls[0][1]
        self.assertIn(".codex: 2 file(s), 3 rate_limits line(s)", body)
        self.assertIn(str(a), body)
        fake.plan = plan(1, 2, 0)
        self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(len(self.send.calls), 1)  # still listed: no second alert
        fake.plan = plan(0, 0, 4)  # .codex clears, .codex-work starts
        result = self.cycle(found, fake, now=NOW + 2)
        self.assertEqual([item["codex_home"] for item in result["coverage"]["files_malformed"]],
                         [".codex-work"])
        self.assertEqual(self.titles(), [MALFORMED_TITLE, MALFORMED_TITLE])
        self.assertIn(".codex-work: 1 file(s), 4 rate_limits line(s)", self.send.calls[1][1])
        fake.plan = plan(1, 0, 4)  # .codex returns after it cleared: alerted again
        self.cycle(found, fake, now=NOW + 3)
        self.assertEqual(len(self.send.calls), 3)

    def test_unparsed_files_alert_once_per_home_and_partial(self):
        """A Codex format change the parser rejects breaks every rollout of a home: one alert
        per home while any of its files stay listed, and the cycle is `partial`."""
        self.baseline()
        a, b, c = self.file("a.jsonl"), self.file("b.jsonl"), self.file("c.jsonl")
        found = [("codex", a, ".codex"), ("codex", b, ".codex"), ("codex", c, ".codex-work")]
        sessions = {a: "s1", b: "s2", c: "s3"}

        def error(path):
            return f"AttributeError: 'list' object has no attribute 'get' ({path.name})"

        def plan(**bad):
            """`bad` maps a file's name to the offset its read stops at, the caller's own: 0 for
            a file never parsed; every other file reads to its end."""
            return {str(path): [Increment(state={"decoder": {"next_offset": bad[path.stem]}} if bad[path.stem] else {},
                                          end_offset=bad[path.stem], parse_error=error(path))
                                if path.stem in bad else
                                inc([], sessions=((sessions[path], None),), end=10)]
                    for path in (a, b, c)}

        self.assertEqual(watch.UNPARSED_TITLE, UNPARSED_TITLE)
        fake = Fake({})
        fake.plan = plan(a=0, b=0)
        result = self.cycle(found, fake)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["files_unparsed"], [
            {"path": str(a), "root": None, "codex_home": ".codex", "error": error(a)},
            {"path": str(b), "root": None, "codex_home": ".codex", "error": error(b)}])
        self.assertEqual(self.view()["coverage"]["files_unparsed"], result["coverage"]["files_unparsed"])
        self.assertEqual(self.titles(), [UNPARSED_TITLE])
        body = self.send.calls[0][1]
        self.assertIn(".codex: 2 file(s)", body)
        self.assertIn(f"{a}: {error(a)}", body)
        fake.plan = plan(a=0, b=0)
        result = self.cycle(found, fake, now=NOW + 1)
        self.assertEqual((result["status"], len(self.send.calls)), ("partial", 1))  # still listed
        fake.plan = plan(c=10)  # .codex clears, .codex-work starts
        result = self.cycle(found, fake, now=NOW + 2)
        self.assertEqual(result["coverage"]["files_unparsed"],
                         [{"path": str(c), "root": "codex:s3", "codex_home": ".codex-work",
                           "error": error(c)}])
        self.assertEqual(self.titles(), [UNPARSED_TITLE, UNPARSED_TITLE])
        self.assertIn(".codex-work: 1 file(s)", self.send.calls[1][1])
        self.assertIn(f"{c}: {error(c)}", self.send.calls[1][1])
        fake.plan = plan(a=10, c=10)  # .codex returns after it cleared: alerted again
        result = self.cycle(found, fake, now=NOW + 3)
        self.assertEqual((result["status"], len(self.send.calls)), ("partial", 3))
        self.assertEqual(self.titles()[2], UNPARSED_TITLE)
        self.assertIn(".codex: 1 file(s)", self.send.calls[2][1])
        fake.plan = plan()
        result = self.cycle(found, fake, now=NOW + 4)
        self.assertEqual((result["status"], result["coverage"]["files_unparsed"]), ("ok", []))

    def test_cold_claude_file_over_the_cycle_allowance_alerts_once(self):
        # At 10 s per MiB a cold 1 MiB transcript needs 10 s: a full allowance (16 s) admits it,
        # but a cycle whose discovery took 7 s leaves 9 s, every cycle.
        self.baseline()
        cfg = dict(DEFAULTS, claude_s_per_mb=10.0)
        c = self.file("c.jsonl", 1_048_576)
        fake = Fake()
        starved = [{"path": str(c), "reason": "over_budget", "root": None}]
        listed = []
        for cycle in range(DEFAULTS["starve_cycles"] + 2):
            result = self.cycle([("claude-code", c, None)], fake, now=NOW + cycle, dl=late(7.0), cfg=cfg)
            listed.append(result["coverage"]["files_starved"])
            self.assertEqual(result["status"], "partial")
        self.assertEqual(listed, [[], []] + [starved] * 3)
        self.assertEqual(self.titles(), [STARVED_TITLE])
        self.assertIn(str(c), self.send.calls[0][1])
        self.assertIn("over_budget", self.send.calls[0][1])
        self.assertEqual(self.view()["coverage"]["files_starved"], starved)

    def test_claude_file_skipped_after_other_reads_is_not_starved(self):
        self.baseline()
        cfg = dict(DEFAULTS, claude_s_per_mb=10.0)
        c = self.file("c.jsonl", 8 * 1_048_576 // 10)  # 8 s: fits the cycle, not after a 10 s read
        for cycle in range(DEFAULTS["starve_cycles"] + 1):
            first = self.file(f"a{cycle}.jsonl")  # a new cold file, read first by path
            clock, now = fixed()
            fake = Fake({first: [inc([("q", NOW, 1, 1)], sessions=((f"x{cycle}", None),))],
                         c: [inc([], sessions=(), end=0, eof=False)]}, clock=clock, cost=10.0)
            result = self.cycle([("codex", first, ".codex"), ("claude-code", c, None)], fake,
                                now=NOW + cycle, dl=Deadline(CYCLE, clock=now), cfg=cfg)
            self.assertEqual(result["coverage"]["files_starved"], [])
        self.assertNotIn(STARVED_TITLE, self.titles())

    def test_unattributed_unfinished_file_holds_close(self):
        self.baseline()
        c, d = self.file("c.jsonl"), self.file("d.jsonl")
        fake = Fake({c: [inc([("m1", NOW - 5, 5 * T, 1)], sessions=(("cl", None),), end=10)]})
        result = self.cycle([("claude-code", c, None)], fake)
        self.assertEqual(result["opened"], [f"claude-code:cl@{NOW}"])
        later = NOW + WINDOW + H  # m1 has left the window: c's tree reads 0
        found = [("claude-code", c, None), ("claude-code", d, None)]
        fake.plan = {str(c): [inc([], sessions=(("cl", None),), end=10)],
                     str(d): [inc([], sessions=(), end=0, eof=False)]}
        result = self.cycle(found, fake, now=later)
        # d has named no session, so it may hold cl's bytes: the episode stays open.
        self.assertEqual((result["status"], result["open"], result["closed"]),
                         ("partial", ["claude-code:cl"], []))
        self.assertEqual(result["coverage"]["trees_unfinished"], ["claude-code:cl"])
        [entry] = self.view()["trees"]
        self.assertEqual((entry["complete"], entry["value"]), (False, 0))
        fake.plan = {str(c): [inc([], sessions=(("cl", None),), end=10)],
                     str(d): [inc([], sessions=(("d1", None),), end=10)]}
        result = self.cycle(found, fake, now=later + 1)
        self.assertEqual((result["open"], result["closed"]), ([], [f"claude-code:cl@{NOW}"]))

    def test_episode_opens_while_its_harness_is_held(self):
        """A file that has named no session holds only closes: a measured tree above its
        threshold still opens an episode, published incomplete, with its one alert."""
        self.baseline()
        a, d = self.file("a.jsonl"), self.file("d.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)],
                     d: [inc([], sessions=(), end=5, eof=False)]})
        result = self.cycle([("codex", a, ".codex"), ("codex", d, ".codex")], fake)
        self.assertEqual((result["status"], result["opened"]), ("partial", [f"codex:s1@{NOW}"]))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["root"], entry["complete"]), ("codex:s1", False))
        self.assertEqual(self.titles(), [EPISODE_TITLE])

    def test_one_alert_per_episode(self):
        self.baseline()
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        for step in range(3):
            if step:
                fake.plan[str(a)] = [inc([], end=10)]
            result = self.cycle(found, fake, now=NOW + step * 120_000)
            self.assertEqual((result["open"], result["alerts_pending"]), (["codex:s1"], []))
        self.assertEqual(self.titles(), [EPISODE_TITLE])
        self.assertEqual(self.state()["alerted"], {f"episode:codex:s1@{NOW}": NOW})

    def test_notify_failure_retried_then_once(self):
        self.baseline()
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        send = Send(errors=["no session bus"])
        key = f"episode:codex:s1@{NOW}"
        result = self.cycle(found, fake, send=send)
        self.assertEqual(result["alerts_pending"], [key])
        self.assertEqual((self.state()["notify_error"], self.state()["alerted"]),
                         ({key: "no session bus"}, {}))
        for step in (1, 2):
            fake.plan[str(a)] = [inc([], end=10)]
            result = self.cycle(found, fake, send=send, now=NOW + step)
            self.assertEqual(result["alerts_pending"], [])
        self.assertEqual(len(send.calls), 2)
        self.assertEqual(send.calls[0][:2], send.calls[1][:2])
        self.assertEqual((self.state()["alerted"], self.state()["notify_error"]), ({key: NOW + 1}, {}))

    def test_pending_alert_dropped_when_episode_closes(self):
        self.baseline()
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        send = Send(errors=["no session bus"])
        key = f"episode:codex:s1@{NOW}"
        result = self.cycle(found, fake, send=send)
        self.assertEqual((result["alerts_pending"], result["alerts_dropped"]), ([key], []))
        fake.plan[str(a)] = [inc([("r1", NOW + 4, T // 10, 1)], end=10)]
        result = self.cycle(found, fake, send=send, now=NOW + 5)
        self.assertEqual((result["open"], result["closed"]), ([], [f"codex:s1@{NOW}"]))
        self.assertEqual((result["alerts_pending"], result["alerts_dropped"]), ([], [key]))
        self.assertEqual((self.state()["pending_alerts"], self.state()["notify_error"]), ({}, {}))
        fake.plan[str(a)] = [inc([], end=10)]
        result = self.cycle(found, fake, send=send, now=NOW + 6)
        self.assertEqual((len(send.calls), result["alerts_dropped"]), (1, []))

    def test_pending_alert_of_a_forgotten_episode_is_dropped_unsent(self):
        """With notify-send failing for months, an episode's pending alert goes when its history
        record does (the alerted-mark rule), instead of firing that late."""
        self.baseline()
        gone = "codex:old@1"
        write_private(self.dir, signals.STATE, {
            "history": [{"root": "codex:old", "episode": gone, "opened_at": NOW - 70 * DAY,
                         "closed_at": NOW - 61 * DAY}],
            "pending_alerts": {f"episode:{gone}": {"title": EPISODE_TITLE, "body": "old"}},
            "notify_error": {f"episode:{gone}": "no session bus"}})
        result = self.cycle([], Fake())
        self.assertEqual((self.send.calls, result["alerts_pending"], result["alerts_dropped"]),
                         ([], [], [f"episode:{gone}"]))
        state = self.state()
        self.assertEqual((state["history"], state["pending_alerts"], state["notify_error"]), ([], {}, {}))

    def test_slow_alerts_bounded_by_cycle_budget(self):
        self.baseline()
        clock, read = fixed()
        paths = [self.file(f"{n}.jsonl") for n in range(5)]
        fake = Fake({p: [inc([(f"r{n}", NOW - 5, 5 * T, 1)], sessions=((f"s{n}", None),), end=10)]
                     for n, p in enumerate(paths)})
        found = [("codex", p, ".codex") for p in paths]
        send = Send(clock=clock, cost=5.0, signals_path=self.dir / signals.SIGNALS)
        dl = Deadline(CYCLE, clock=read)
        result = self.cycle(found, fake, send=send, dl=dl)
        # 20 s: three 5 s alerts fit, the fourth gets 4.5 s and times out, the fifth is not tried.
        self.assertEqual([call[2] for call in send.calls], [5.0, 5.0, 5.0, 4.5])
        self.assertEqual(send.published_before, [True] * 4)
        self.assertLessEqual(clock[0], CYCLE)
        self.assertEqual(len(result["alerts_pending"]), 2)
        state = self.state()
        self.assertEqual((len(state["alerted"]), list(state["notify_error"].values())),
                         (3, ["notify-send timed out"]))
        quick = Send()
        for p in paths:
            fake.plan[str(p)] = [inc([], sessions=(), end=10)]
        result = self.cycle(found, fake, send=quick, now=NOW + 1)
        self.assertEqual((len(quick.calls), result["alerts_pending"]), (2, []))
        sent = {body for _, body, _ in send.calls[:3]} | {body for _, body, _ in quick.calls}
        self.assertEqual(len(sent), 5)

    def test_state_rewritten_after_alerts_only_when_they_changed_it(self):
        self.baseline()
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        real = watch.write_private
        writes = []

        def spy(state_dir, name, payload):
            writes.append(name)
            real(state_dir, name, payload)

        def state_writes(now, send):
            writes.clear()
            with mock.patch.object(watch, "write_private", side_effect=spy):
                self.cycle(found, fake, send=send, now=now)
            return writes.count(signals.STATE)

        failing = Send(errors=["no session bus", "no session bus"])
        # The first failure records notify_error, so the state is written again after alerts.
        self.assertEqual(state_writes(NOW, failing), 2)
        fake.plan[str(a)] = [inc([], end=10)]
        # The same failure again changes nothing the first write did not already hold.
        self.assertEqual(state_writes(NOW + 1, failing), 1)
        fake.plan[str(a)] = [inc([], end=10)]
        self.assertEqual(state_writes(NOW + 2, Send()), 2)  # sent: alerted recorded
        fake.plan[str(a)] = [inc([], end=10)]
        self.assertEqual(state_writes(NOW + 3, Send()), 1)  # nothing pending
        self.assertEqual(self.state()["alerted"], {f"episode:codex:s1@{NOW}": NOW + 2})

    def test_slow_read_bounded_by_cycle_budget(self):
        self.baseline()
        a, b = self.file("a.jsonl"), self.file("b.jsonl")
        clock, read = fixed()
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]}, clock=clock, cost=CYCLE - 3.0)
        dl = Deadline(CYCLE, clock=read)
        remaining = []
        real = watch.write_private

        def spy(state_dir, name, payload):
            remaining.append((name, dl.remaining()))
            real(state_dir, name, payload)

        with mock.patch.object(watch, "write_private", side_effect=spy):
            result = self.cycle([("codex", a, ".codex"), ("codex", b, ".codex")], fake, dl=dl)
        self.assertEqual(remaining[0][0], signals.SIGNALS)
        self.assertGreater(remaining[0][1], 0.0)
        self.assertEqual((result["status"], result["open"]), ("partial", ["codex:s1"]))
        self.assertEqual(self.view()["coverage"]["files_unfinished"], 1)

    def test_baseline_stale_alert_once_and_harness_not_evaluated(self):
        self.baseline(computed_at=NOW - DEFAULTS["baseline_max_age_days"] * DAY - 1)
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        result = self.cycle(found, fake)
        self.assertEqual((result["open"], self.view()["trees"]), ([], []))
        states = {h: v["state"] for h, v in self.view()["baseline"]["harnesses"].items()}
        self.assertEqual(states, {"claude-code": "stale", "codex": "stale"})
        self.assertEqual(sorted(self.titles()), ["obs: spend baseline stale for claude-code",
                                                 "obs: spend baseline stale for codex"])
        fake.plan[str(a)] = [inc([], end=10)]
        self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(len(self.send.calls), 2)

    def test_missing_baseline_alerts_once_and_evaluates_nothing(self):
        a = self.file("a.jsonl")
        found = [("codex", a, ".codex")]
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        result = self.cycle(found, fake)
        baseline = self.view()["baseline"]
        self.assertEqual((baseline["id"], baseline["computed_at"]), (None, None))
        self.assertEqual({h: v["state"] for h, v in baseline["harnesses"].items()},
                         {"claude-code": "missing", "codex": "missing"})
        self.assertEqual(result["open"], [])
        self.assertEqual(sorted(self.titles()), ["obs: spend baseline missing for claude-code",
                                                 "obs: spend baseline missing for codex"])
        fake.plan[str(a)] = [inc([], end=10)]
        self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(len(self.send.calls), 2)

    def test_insufficient_harness_not_evaluated(self):
        self.baseline({"codex": insufficient(), "claude-code": ok()})
        a, c = self.file("a.jsonl"), self.file("c.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)],
                     c: [inc([("m1", NOW - 5, 3 * T, 1)], sessions=(("cl", None),), end=10)]})
        result = self.cycle([("codex", a, ".codex"), ("claude-code", c, None)], fake)
        self.assertEqual(result["open"], ["claude-code:cl"])
        self.assertEqual(self.view()["baseline"]["harnesses"]["codex"]["state"], "insufficient")
        self.assertEqual(sorted(self.titles()), [EPISODE_TITLE, "obs: spend baseline insufficient for codex"])

    def test_unreadable_state_raises_and_writes_nothing(self):
        self.baseline()
        (self.dir / signals.STATE).write_bytes(b"{not json")
        a = self.file("a.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], end=10)]})
        with self.assertRaises(ValueError):
            self.cycle([("codex", a, ".codex")], fake)
        self.assertFalse((self.dir / signals.SIGNALS).exists())
        self.assertEqual((self.dir / signals.STATE).read_bytes(), b"{not json")
        self.assertEqual((fake.calls, self.send.calls), ([], []))

    def test_non_object_baseline_entry_raises_and_writes_nothing(self):
        self.baseline({"codex": 5, "claude-code": ok()})
        with self.assertRaisesRegex(ValueError, r"unreadable spend-baseline\.json: codex entry is not an object"):
            self.cycle([], Fake())
        self.assertFalse((self.dir / signals.SIGNALS).exists())

    def test_old_state_shape_is_a_named_unreadable_state(self):
        """A state an older producer wrote (a file entry from before `starve_streak`, a history
        record or an open entry without a field the cycle reads) is unreadable, never a KeyError."""
        self.baseline()
        old_file = {"device": 1, "inode": 2, "size": 10, "offset": 10, "reader_state": {},
                    "observed_at": NOW - 1, "eof_at": NOW - 1, "cancelled_streak": 0,
                    "oversized": False, "responses": [], "sessions": [["s1", None]],
                    "harness": "codex", "codex_home": ".codex"}
        open_entry = {key: None for key in signals.TREE_FIELDS if key != "measured_at"}
        cases = {
            r"files\['/f/a\.jsonl'\] lacks starve_streak, starve_reason": {"files": {"/f/a.jsonl": old_file}},
            r"history\[0\] lacks opened_at, closed_at": {"history": [{"root": "codex:s1", "episode": "e"}]},
            r"open\['codex:s1'\] lacks measured_at": {"open": {"codex:s1": open_entry}},
            r"open\['codex:s1'\] is not an object": {"open": {"codex:s1": []}},
            r"samples\['\.codex'\]\[0\] lacks balance": {"samples": {".codex": [{"at_ms": 1}]}},
            r"samples\['\.codex'\] is not a list": {"samples": {".codex": {}}},
            r"pending_alerts\['k'\] lacks body": {"pending_alerts": {"k": {"title": "t"}}},
        }
        for pattern, data in cases.items():
            with self.subTest(pattern):
                write_private(self.dir, signals.STATE, data)
                with self.assertRaisesRegex(ValueError, r"unreadable spend-state\.json: " + pattern):
                    self.cycle([], Fake())
                self.assertFalse((self.dir / signals.SIGNALS).exists())

    def test_state_without_parse_error_field_loads(self):
        """The live state an earlier producer wrote has file entries without `parse_error`:
        it loads and cycles unchanged, read or not."""
        self.baseline()
        a = self.file("a.jsonl")
        info = a.stat()
        old = {"device": info.st_dev, "inode": info.st_ino, "size": 10, "offset": 10,
               "reader_state": {}, "observed_at": NOW - 1, "eof_at": NOW - 1, "starve_streak": 0,
               "starve_reason": None, "oversized": False, "responses": [], "sessions": [["s1", None]],
               "harness": "codex", "codex_home": ".codex"}
        self.assertEqual(set(old), set(measure.FILE_FIELDS))
        write_private(self.dir, signals.STATE, {"history": [], "files": {str(a): old}})
        found = [("codex", a, ".codex")]
        result = self.cycle(found, Fake(), dl=late(CYCLE))  # no time to read: the entry as loaded
        self.assertEqual(result["coverage"]["files_unparsed"], [])
        fake = Fake({a: [inc([], end=10)]})
        result = self.cycle(found, fake, now=NOW + 1)
        self.assertEqual((result["status"], result["coverage"]["files_unparsed"]), ("ok", []))
        self.assertEqual(len(fake.calls), 1)

    def test_malformed_files_outside_both_codex_homes_alert_under_a_fixed_label(self):
        """A store outside `.codex`/`.codex-work` gives `codex_home` null: grouped under one
        label beside a named home, every cycle, without failing to sort the homes."""
        self.baseline()
        a, b = self.file("a.jsonl"), self.file("b.jsonl")
        found = [("codex", a, None), ("codex", b, ".codex")]
        fake = Fake({str(path): [inc([], sessions=((session, None),), end=10, state={"rate_malformed": 1})]
                     for path, session in ((a, "s1"), (b, "s2"))})
        result = self.cycle(found, fake)
        self.assertEqual([item["codex_home"] for item in result["coverage"]["files_malformed"]], [None, ".codex"])
        self.assertEqual(self.titles(), [MALFORMED_TITLE, MALFORMED_TITLE])
        bodies = sorted(call[1] for call in self.send.calls)
        self.assertTrue(bodies[0].startswith(".codex: 1 file(s)"), bodies[0])
        self.assertTrue(bodies[1].startswith(f"{watch.UNNAMED_CODEX_HOME}: 1 file(s)"), bodies[1])
        fake.plan = {str(path): [inc([], sessions=((session, None),), end=10, state={"rate_malformed": 1})]
                     for path, session in ((a, "s1"), (b, "s2"))}
        self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(len(self.send.calls), 2)

    def test_credits_per_home_cross_file_drawn_and_ambiguous(self):
        self.baseline()
        write_private(self.dir, signals.STATE, {"history": [], "samples": {".codex": [
            {"at_ms": NOW - 26 * H, "balance": 500.0, "weekly_used_percent": 1.0},
            {"at_ms": NOW - DAY - 10, "balance": 100.0, "weekly_used_percent": 10.0}]}})
        a, b, w = self.file("a.jsonl"), self.file("b.jsonl"), self.file("w.jsonl")

        def rated(responses, session, samples):
            return Increment([tuple(r) for r in responses], [(session, None)], samples, {"decoder": {"next_offset": 10}}, 10, True)

        fake = Fake({
            a: [rated([("r1", NOW - 5, 5 * T, 1)], "s1",
                      [{"at_ms": NOW - 2 * H, "balance": 95.0, "weekly_used_percent": 20.0}])],
            b: [rated([("q1", NOW - 5, 1, 1)], "s2",
                      [{"at_ms": NOW - 2 * H, "balance": 97.0, "weekly_used_percent": 20.0},
                       {"at_ms": NOW - H, "balance": 90.0, "weekly_used_percent": 30.0}])],
            w: [rated([("x1", NOW - 5, 1, 1)], "s3",
                      [{"at_ms": NOW - H, "balance": 50.0, "weekly_used_percent": None}])]})
        self.cycle([("codex", a, ".codex"), ("codex", b, ".codex"), ("codex", w, ".codex-work")], fake)
        credits = self.view()["credits"]
        # 100 -> {95, 97} -> 90: the running minimum fell from 100 to 90; the lagging 97 is not a second debit.
        self.assertEqual(credits[".codex"], {"balance": 90.0, "drawn_24h": 10.0,
                                             "weekly_used_percent": 30.0,
                                             "weekly_used_change_24h": 20.0, "sampled_at": NOW - H,
                                             "coverage": "ok", "ambiguous": True})
        self.assertEqual(credits[".codex-work"], {"balance": 50.0, "drawn_24h": None,
                                                  "weekly_used_percent": None,
                                                  "weekly_used_change_24h": None, "sampled_at": NOW - H,
                                                  "coverage": "unknown", "ambiguous": False})
        [entry] = self.view()["trees"]
        self.assertEqual((entry["codex_home"], entry["credits_drawn_24h"]), (".codex", 10.0))
        kept = [s["at_ms"] for s in self.state()["samples"][".codex"]]
        self.assertNotIn(NOW - 26 * H, kept)
        self.assertIn("; credits drawn 24 h on .codex: 10", self.send.calls[0][1])

    def test_entry_and_alert_use_trip_window(self):
        self.baseline()
        a = self.file("a.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 30 * H, 4 * T, 1), ("r2", NOW - 5, T // 2, 1)], end=10)]})
        self.cycle([("codex", a, ".codex")], fake)
        [entry] = self.view()["trees"]
        self.assertEqual((entry["window_hours"], entry["info_window_hours"], entry["value_info"]),
                         (72, 24, T // 2))
        self.assertNotIn("value_6h", entry)
        self.assertIn("tokens in 72 h", self.send.calls[0][1])


class RekeyTests(Base):
    """An open episode under an unresolved root U whose root session later resolves to R (spec
    M9): it moves to R, or closes as a duplicate, without a second alert."""
    SESSIONS = [("codex", "U", "R")]  # U is indexed with parent R; R is not indexed yet
    EPISODE = f"codex:U@{NOW}"

    def index(self, *sessions):
        """Index more `(harness, session, parent)` rows, as a later `obs index` would."""
        conn = db.open_index(self.dir)
        try:
            for harness, session, parent in sessions:
                insert_session(conn, harness, session, parent)
        finally:
            conn.close()

    def open_under_u(self):
        """R -> U -> C with only C live: C's spend opens an episode under the unresolved U."""
        self.baseline()
        c = self.file("c.jsonl")
        fake = Fake({c: [inc([("r1", NOW - 5, 5 * T, 1)], sessions=(("C", "U"),), end=10)]})
        result = self.cycle([("codex", c, ".codex")], fake)
        self.assertEqual((result["open"], result["opened"]), (["codex:U"], [self.EPISODE]))
        self.assertFalse(self.state()["open"]["codex:U"]["root_resolved"])
        return c

    def test_rekey_moves_episode_to_resolved_root(self):
        c = self.open_under_u()
        self.index(("codex", "R", None))
        later = NOW + 60_000
        fake = Fake({c: [inc([], sessions=(("C", "U"),), end=10)]})
        result = self.cycle([("codex", c, ".codex")], fake, now=later)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:R"], [], []))
        [entry] = self.view()["trees"]
        self.assertEqual((entry["root"], entry["root_session"], entry["root_resolved"], entry["episode"],
                          entry["first_crossed_at"], entry["measured_at"]),
                         ("codex:R", "R", True, self.EPISODE, NOW, later))
        self.assertEqual(list(self.state()["open"]), ["codex:R"])
        self.assertEqual(self.state()["history"], [{"root": "codex:R", "episode": self.EPISODE,
                                                    "opened_at": NOW, "closed_at": None}])
        self.assertEqual(self.titles(), [EPISODE_TITLE])

    def test_rekey_after_u_ages_out_of_discovery(self):
        """U's own rollout leaves discovery before R is indexed: U is then in no file, and
        resolves through the index alone once R is."""
        self.baseline()
        u = self.file("u.jsonl")
        self.cycle([("codex", u, ".codex")],
                   Fake({u: [inc([("r1", NOW - 5, 5 * T, 1)], sessions=(("U", "R"),), end=10)]}))
        self.assertEqual(list(self.state()["open"]), ["codex:U"])
        kept = self.cycle([], Fake(), now=NOW + 60_000)
        self.assertEqual((kept["open"], kept["closed"]), (["codex:U"], []))
        self.index(("codex", "R", None))
        later = NOW + 120_000
        d = self.file("d.jsonl")
        result = self.cycle([("codex", d, ".codex")],
                            Fake({d: [inc([("q1", later - 5, 5 * T, 1)], sessions=(("D", "R"),), end=10)]}),
                            now=later)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:R"], [], []))
        self.assertEqual(self.state()["open"]["codex:R"]["episode"], f"codex:U@{NOW}")
        self.assertEqual(self.state()["history"], [{"root": "codex:R", "episode": f"codex:U@{NOW}",
                                                    "opened_at": NOW, "closed_at": None}])
        self.assertEqual(self.titles(), [EPISODE_TITLE])

    def test_rekey_two_episodes_to_one_root_earliest_moves(self):
        self.baseline()
        self.index(("codex", "V", "R"))
        u, v = self.file("u.jsonl"), self.file("v.jsonl")
        found = [("codex", u, ".codex"), ("codex", v, ".codex")]
        fake = Fake({u: [inc([("r1", NOW - 5, 5 * T, 1)], sessions=(("U", "R"),), end=10),
                         inc([], sessions=(("U", "R"),), end=10),
                         inc([], sessions=(("U", "R"),), end=10)],
                     v: [inc([("q1", NOW - 5, 5 * T, 1)], sessions=(("V", "R"),), end=10),
                         inc([], sessions=(("V", "R"),), end=10)]})
        self.cycle(found[:1], fake)
        second = self.cycle(found, fake, now=NOW + 1)
        self.assertEqual(second["opened"], [f"codex:V@{NOW + 1}"])
        self.index(("codex", "R", None))
        result = self.cycle(found, fake, now=NOW + 2)
        self.assertEqual((result["open"], result["opened"], result["closed"]),
                         (["codex:R"], [], [f"codex:V@{NOW + 1}"]))
        self.assertEqual(self.state()["open"]["codex:R"]["episode"], f"codex:U@{NOW}")
        self.assertEqual(self.state()["history"], [
            {"root": "codex:R", "episode": f"codex:U@{NOW}", "opened_at": NOW, "closed_at": None},
            {"root": "codex:R", "episode": f"codex:V@{NOW + 1}", "opened_at": NOW + 1, "closed_at": NOW + 2}])
        self.assertEqual(self.titles(), [EPISODE_TITLE, EPISODE_TITLE])

    def test_rekey_root_already_open_closes_mover(self):
        """R is open on its own while W's chain stops at M; once the index names M's parent R,
        W closes as a duplicate and R's episode stands."""
        self.baseline()
        u, r = self.file("u.jsonl"), self.file("r.jsonl")
        found = [("codex", u, ".codex"), ("codex", r, ".codex")]
        fake = Fake({u: [inc([("r1", NOW - 5, 5 * T, 1)], sessions=(("W", "M"),), end=10),
                         inc([], sessions=(("W", "M"),), end=10)],
                     r: [inc([("q1", NOW - 5, 5 * T, 1)], sessions=(("R", None),), end=10),
                         inc([], sessions=(("R", None),), end=10)]})
        first = self.cycle(found, fake)
        self.assertEqual(first["open"], ["codex:R", "codex:W"])
        self.index(("codex", "M", "R"))
        result = self.cycle(found, fake, now=NOW + 1)
        self.assertEqual((result["open"], result["opened"], result["closed"]),
                         (["codex:R"], [], [f"codex:W@{NOW}"]))
        self.assertEqual(self.state()["open"]["codex:R"]["episode"], f"codex:R@{NOW}")
        self.assertEqual(sorted(self.state()["history"], key=lambda item: item["episode"]), [
            {"root": "codex:R", "episode": f"codex:R@{NOW}", "opened_at": NOW, "closed_at": None},
            {"root": "codex:R", "episode": f"codex:W@{NOW}", "opened_at": NOW, "closed_at": NOW + 1}])
        self.assertEqual(self.titles(), [EPISODE_TITLE, EPISODE_TITLE])

    def test_rekey_move_and_close_same_cycle_rewrites_history(self):
        c = self.open_under_u()
        self.index(("codex", "R", None))
        later = NOW + WINDOW + H  # r1 has left the window: R's tree is complete at 0
        self.baseline(computed_at=later - H)
        result = self.cycle([("codex", c, ".codex")],
                            Fake({c: [inc([], sessions=(("C", "U"),), end=10)]}), now=later)
        self.assertEqual((result["open"], result["opened"], result["closed"]), ([], [], [self.EPISODE]))
        self.assertEqual(self.state()["history"], [{"root": "codex:R", "episode": self.EPISODE,
                                                    "opened_at": NOW, "closed_at": later}])
        self.assertEqual(self.titles(), [EPISODE_TITLE])

    def test_rekey_moved_entry_kept_when_root_harness_not_evaluated(self):
        c = self.open_under_u()
        before = self.state()["open"]["codex:U"]
        self.index(("codex", "R", None))
        later = NOW + 60_000
        self.baseline({"codex": insufficient(), "claude-code": ok()}, computed_at=later - H)
        result = self.cycle([("codex", c, ".codex")],
                            Fake({c: [inc([], sessions=(("C", "U"),), end=10)]}), now=later)
        self.assertEqual((result["open"], result["opened"], result["closed"]), (["codex:R"], [], []))
        self.assertEqual(self.state()["open"], {"codex:R": {**before, "root": "codex:R", "root_session": "R",
                                                            "root_resolved": True}})
        self.assertEqual(self.state()["history"][0]["root"], "codex:R")
        self.assertEqual(self.titles().count(EPISODE_TITLE), 1)

    def test_rekey_raises_when_open_episode_has_no_open_history_record(self):
        unresolved = watch._entry(
            {**tree(5 * T), "root": "codex:U", "root_session": "U", "root_resolved": False},
            self.EPISODE, NOW, T)
        resolved = {**tree(5 * T), "root": "codex:R", "root_session": "R", "root_resolved": True}
        roots = {"codex:U": ("R", True), "codex:R": ("R", True)}
        open_r = {"root": "codex:R", "episode": f"codex:R@{NOW}", "opened_at": NOW, "closed_at": None}
        for name, open_, history in (
            ("moved without record", {"codex:U": unresolved}, []),
            ("merged-closed without record",
             {"codex:U": unresolved, "codex:R": watch._entry(resolved, f"codex:R@{NOW}", NOW, T)},
             [open_r]),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, r"without an open history record"):
                    watch.rekey(open_, history, {"codex:R": resolved}, roots, NOW + 1)


class AlertTextTests(Base):
    SESSIONS = [("claude-code", "cl", None)]

    def test_episode_alert_text(self):
        self.baseline()
        a, c = self.file("a.jsonl"), self.file("c.jsonl")
        fake = Fake({a: [inc([("r1", NOW - 5, 5 * T, 1)], sessions=(("w1", "p1"),), end=10)],
                     c: [inc([("m1", NOW - 5, 3 * T, 1)], sessions=(("cl", None),), end=10)]})
        self.cycle([("codex", a, ".codex"), ("claude-code", c, None)], fake)
        bodies = sorted(body for _, body, _ in self.send.calls)
        self.assertEqual(bodies, [
            "claude-code tree cl (/c): 3M tokens in 72 h vs threshold 1M (3.0x)",
            "codex tree w1: 5M tokens in 72 h vs threshold 1M (5.0x). Nothing stops this Codex agent "
            "before its next tool call, and nothing in obs stops it at all; interrupt it in its "
            "terminal now if it is polling. (controller not resolved; turn-pause cannot match it)"])


class CrossingTimeTests(Base):
    """A real Codex rollout through the real reader and discovery: the episode opens at the first
    cycle at or after the response that takes the 72 h sum over the threshold, never before."""
    SESSIONS = [("codex", "c1", None)]
    STEP = 120_000  # the timer's 2-minute cycle
    UNIT = 107  # context + output tokens of each `count` record's last_token_usage
    CROSSING = 5  # the count record whose response takes the sum over the threshold

    def test_episode_opens_at_first_cycle_after_crossing(self):
        # Count records every 10 minutes; the crossing one carries a sub-millisecond time.
        stamps = [f"2026-11-13T{9 + (40 + 10 * i) // 60:02d}:{(40 + 10 * i) % 60:02d}:24.444600Z"
                  for i in range(8)]
        lines = rollout(turns=0) + [self.at(count(100 * (i + 1), str(1000 - i), 10.0, 0), stamp)
                                    for i, stamp in enumerate(stamps)]
        crossed_at = at(stamps[self.CROSSING - 1])
        threshold = self.UNIT * self.CROSSING - 0.5  # four responses stay under it, five cross
        self.baseline({"codex": ok(threshold)}, computed_at=crossed_at - H)
        store = self.files / ".codex" / "sessions"
        path = store / "2026" / "11" / "13" / "rollout-c1.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(lines))
        os.utime(path, ns=(crossed_at * 1_000_000, crossed_at * 1_000_000))
        env = {"PATH": hq_path(), "HOME": str(self.files), "OBS_CODEX_SESSIONS": str(store)}

        def refuse(*args, **kwargs):
            raise AssertionError("no Claude Code file is discovered")

        clocks = range(crossed_at - 20 * 60_000, crossed_at + 10 * 60_000, self.STEP)
        self.assertIn(crossed_at, clocks)  # a cycle lands exactly on the crossing's at_ms
        opened = {}
        reader = self.enterContext(codex_reader(store))
        for clock in clocks:
            result = watch.run_cycle(self.dir, env, clock, dict(DEFAULTS),
                                     readers={"codex": reader.read, "claude-code": refuse},
                                     send=self.send, deadline=Deadline(CYCLE, clock=fixed()[1]),
                                     discovered=measure.discovered_rows(env, clock - WINDOW))
            self.assertEqual(result["coverage"]["files_seen"], 1)
            if result["opened"]:
                opened[clock] = result["opened"]
        self.assertEqual(opened, {crossed_at: [f"codex:c1@{crossed_at}"]})
        entry = self.state()["open"]["codex:c1"]
        self.assertEqual((entry["episode"], entry["first_crossed_at"]),
                         (f"codex:c1@{crossed_at}", crossed_at))

    @staticmethod
    def at(line, stamp):
        """`line` (one `test_readers` record) with its timestamp replaced by `stamp`."""
        return json.dumps({**json.loads(line), "timestamp": stamp}) + "\n"


class LockTests(Base):
    def test_reset_keeps_episodes_and_other_files_and_obeys_watch_lock(self):
        self.baseline()
        a, c = self.file("codex"), self.file("claude")
        fake = Fake({a: [inc([("r", NOW, 2*T, 1)])], c: [inc([("q", NOW, 45, 2)])]})
        self.cycle([("codex", a, ".codex"), ("claude-code", c, None)], fake)
        expected = self.state()
        expected["files"].pop(str(a))
        fd = os.open(self.dir / signals.LOCK, os.O_WRONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(watch.Busy):
                watch.reset_codex_files(self.dir)
        finally:
            os.close(fd)
        self.assertEqual(watch.reset_codex_files(self.dir), 1)
        self.assertEqual(self.state(), expected)
        self.assertEqual(watch.reset_codex_files(self.dir), 0)
        a.write_text("".join(rollout(1)))
        with codex_reader(a.parent) as reader:
            out = reader.read(a, 0, {}, Deadline(CYCLE), 10000, 4., 0.1, 2., CYCLE, allowance=12.)
        self.assertTrue(out.at_eof)
        self.assertEqual(len(out.responses), 1)

    def test_bad_codex_source_keeps_other_codex_and_claude_file_measured(self):
        self.baseline()
        bad, good, transcript = (self.file(s) for s in ("a.jsonl", "b.jsonl", "c.jsonl"))
        bad.write_text(meta() + rec("turn_context", {"model": 5}))
        good.write_text("".join(rollout(1)))
        transcript.write_bytes((NATIVE / "original-029.jsonl").read_bytes())
        env = claude_env(self.files)
        with codex_reader(self.files) as codex_live, readers.ClaudeReader(
                env, CHECKOUT, decoder.pinned_revision(CHECKOUT),
                [{"harness": "claude-code", "path": str(self.files)}],
                declaration=DECLARATIONS["claude-code"]) as claude:
            rows = [{"object": "file", "harness": h, "path": str(p), "state": "listed"}
                    for h, p in (("codex", bad), ("codex", good), ("claude-code", transcript))]
            result = watch.run_cycle(self.dir, env, NOW, DEFAULTS, send=self.send, deadline=Deadline(CYCLE),
                                     readers={"codex": codex_live.read, "claude-code": claude.read}, discovered=rows)
        self.assertEqual(result["status"], "partial")
        self.assertEqual([i["path"] for i in result["coverage"]["files_unparsed"]], [str(bad)])
        for path in (good, transcript):
            self.assertEqual(self.state()["files"][str(path)]["eof_at"], NOW)

    def test_busy_lock(self):
        self.baseline()
        fd = os.open(self.dir / signals.LOCK, os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(watch.Busy):
            self.cycle([], Fake())
        self.assertFalse((self.dir / signals.SIGNALS).exists())
        self.assertFalse((self.dir / signals.STATE).exists())

    def test_existing_wrong_mode_lock_file_is_refused(self):
        self.baseline()
        lock_path = self.dir / signals.LOCK
        lock_path.touch(mode=0o600)
        lock_path.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.cycle([], Fake())
        self.assertFalse((self.dir / signals.SIGNALS).exists())
        self.assertFalse((self.dir / signals.STATE).exists())


if __name__ == "__main__":
    unittest.main()
