import datetime
import tempfile
import unittest
from pathlib import Path

from obs.drift import _publish, evaluate
from obs.state import write_private

FROM = datetime.date(2026, 8, 1)
T0 = 1_789_000_000_000
HOUR = 3_600_000


def derived(derived_id="d1", status="open", first_day="2026-09-05", resolution=None,
            resolved_day=None, detector="zero-collapse"):
    return {"derived_id": derived_id,
            "series": {"name": "sessions.questions/human_turns", "category": None,
                       "harness": "codex", "model": None},
            "detector": detector, "direction": "down", "cause": "observed",
            "first_day": first_day, "detected_day": first_day, "observed": {}, "baseline": {},
            "status": status, "resolution": resolution, "resolved_day": resolved_day,
            "possible_explanations": [], "explanations_complete": True}


RECOVERED = derived(status="resolved", resolution="recovered", resolved_day="2026-09-08")


class PublishedState(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.state = _publish.load_state(self.dir)[0]

    def run_at(self, now, *findings):
        return _publish.publish(self.state, list(findings), now, FROM)


class PublishTests(PublishedState):
    def test_a_new_episode_is_published_at_generation_zero(self):
        [found], resolved = self.run_at(T0, derived())
        self.assertEqual((found["id"], found["kind"], found["evidence_class"]), ("d1", "drift", "inferred"))
        self.assertEqual((found["owner"], found["next_action"], found["reopens"]), (None, None, None))
        self.assertEqual(found["first_seen"], int(datetime.datetime(2026, 9, 5, tzinfo=datetime.timezone.utc).timestamp() * 1000))
        self.assertEqual((found["last_seen"], resolved), (T0, []))
        self.assertEqual(found["evidence"], ["index:sessions.questions/human_turns:codex:2026-09-05"])

    def test_resolved_at_is_kept_and_the_entry_leaves_after_a_day(self):
        self.run_at(T0, derived())
        _, [closed] = self.run_at(T0 + HOUR, RECOVERED)
        self.assertEqual((closed["resolution"], closed["resolved_at"], closed["resolved_day"]),
                         ("recovered", T0 + HOUR, "2026-09-08"))
        _, [again] = self.run_at(T0 + 2 * HOUR, RECOVERED)
        self.assertEqual((again["resolved_at"], again["last_seen"]), (T0 + HOUR, T0 + HOUR))
        episodes, resolved = self.run_at(T0 + HOUR + _publish.DISPLAY_MS + 1, RECOVERED)
        self.assertEqual((episodes, resolved), ([], []))
        self.assertEqual(self.state["records"]["d1"]["status"], "resolved")
        self.assertEqual(self.run_at(T0 + 3 * _publish.DISPLAY_MS, RECOVERED), ([], []))

    def test_a_later_break_turns_recovered_into_acknowledged(self):
        self.run_at(T0, derived())
        self.run_at(T0 + HOUR, RECOVERED)
        acknowledged = derived(status="resolved", resolution="acknowledged", resolved_day="2026-09-05")
        _, [closed] = self.run_at(T0 + 2 * HOUR, acknowledged)
        self.assertEqual((closed["resolution"], closed["resolved_at"]), ("acknowledged", T0 + HOUR))

    def test_reopening_while_displayed_gets_a_new_id(self):
        self.run_at(T0, derived())
        self.run_at(T0 + HOUR, RECOVERED)
        [reopened], [old] = self.run_at(T0 + 2 * HOUR, derived())
        self.assertEqual(reopened["id"], _publish.published_id("d1", 1))
        self.assertEqual((reopened["reopens"], old["id"]), ("d1", "d1"))

    def test_reopening_after_pruning_and_a_second_cycle(self):
        self.run_at(T0, derived())
        self.run_at(T0 + HOUR, RECOVERED)
        later = T0 + HOUR + _publish.DISPLAY_MS + 1
        self.run_at(later, RECOVERED)
        [first], _ = self.run_at(later + HOUR, derived())
        self.assertEqual((first["id"], first["reopens"]), (_publish.published_id("d1", 1), "d1"))
        _, [closed] = self.run_at(later + 2 * HOUR, RECOVERED)
        self.assertEqual(closed["id"], first["id"])
        [second], _ = self.run_at(later + 3 * HOUR, derived())
        self.assertEqual((second["id"], second["reopens"]), (_publish.published_id("d1", 2), first["id"]))
        self.assertEqual(len({"d1", first["id"], second["id"]}), 3)

    def test_an_unsupported_episode_is_revised_and_names_its_replacement(self):
        self.run_at(T0, derived())
        [replacement], [revised] = self.run_at(T0 + HOUR, derived("d2", first_day="2026-09-03"))
        self.assertEqual((revised["id"], revised["resolution"], revised["superseded_by"]),
                         ("d1", "revised", "d2"))
        self.assertEqual(replacement["id"], "d2")

    def test_episodes_never_published_open_are_not_published(self):
        self.assertEqual(self.run_at(T0, RECOVERED), ([], []))

    def test_cold_start_and_pruning_before_evaluate_from(self):
        state, cold = _publish.load_state(Path(tempfile.mkdtemp()))
        self.assertTrue(cold)
        _publish.publish(state, [derived(first_day="2026-07-30")], T0, FROM)
        self.assertEqual(state["records"], {})


class PublishedSinceTests(PublishedState):
    """The window counts, read back from state the publisher wrote."""

    def since(self, at):
        write_private(self.dir, _publish.STATE, self.state)
        return evaluate.published_since(self.dir, at)

    def test_counts_outlive_the_display_of_a_resolution(self):
        self.run_at(T0, derived("old"), derived("brief"))
        self.run_at(T0 + HOUR, derived("old"), derived("new"), derived("brief", "resolved", resolution="recovered",
                                                                       resolved_day="2026-09-08"))
        late = T0 + 3 * _publish.DISPLAY_MS
        _, displayed = self.run_at(late, derived("old"), derived("new"))
        self.assertEqual(displayed, [])
        found = self.since(T0)
        self.assertEqual((found["new"], found["resolved"]), (3, 1))
        found = self.since(T0 + 1)
        self.assertEqual((found["new"], found["resolved"], [f["id"] for f in found["findings"]]), (1, 1, ["new"]))
        self.assertEqual(self.since(late), {"new": 0, "resolved": 0, "findings": [],
                                            "history_from_ms": T0})

    def test_a_reopened_finding_is_new_again(self):
        self.run_at(T0, derived())
        self.run_at(T0 + HOUR, RECOVERED)
        self.run_at(T0 + 2 * HOUR, derived())
        found = self.since(T0 + 1)
        self.assertEqual((found["new"], found["resolved"], len(found["findings"])), (1, 0, 1))

    def test_no_state_is_unknown(self):
        self.assertIsNone(evaluate.published_since(self.dir, 0))
