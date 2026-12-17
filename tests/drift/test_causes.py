from support.harness_metadata import DECLARATIONS
import datetime
import unittest

from obs.drift import _causes
from obs.drift import _detect
from obs.drift._catalog import Catalog, Family
from obs.drift._series import Cell

START = datetime.date(2026, 6, 1)
PRESENCE = Family("field_presence", "field_presence", "field", "presence", "seen", True, False, False)
KINDS = Family("record_counts.record_kind", "record_counts", "record_kind", "kind_share",
               "records", True, True, False)
NULL_MODEL = Family("null_share(turns.model)", "turns", "model", "null_share", "turns", False, False, True)
EFFORT = Family("turns.effort", "turns", "effort", "share", "turns", True, True, True,
                inputs=(("codex", ("turn_context/input:effort",)),))
TOKENS = Family("turns.output_tokens/turns", "turns", "output_tokens", "rate", "turns", False, False,
                True, inputs=(("codex", ("applied:usage/input:output_tokens",)),))
LOADED = Catalog((PRESENCE, KINDS, NULL_MODEL, EFFORT, TOKENS), START, {}, 20, (), ())
COMP = Family("sessions.compactions/human_turns", "sessions", "compactions", "rate", "human_turns",
              False, False, True, inputs=(("codex", ("compacted/input:history",)),))
TOOLS = Family("sessions.tool_calls/human_turns", "sessions", "tool_calls", "rate", "human_turns",
               False, False, True, inputs=(("codex", ("applied:tool_call/input:name",)),))
EXTRA = Catalog((PRESENCE, KINDS, COMP, TOOLS), START, {}, 20, (), ())


def day(offset):
    return START + offset * _detect.DAY


def episode(key, movement, first=30, detected=None, resolved=None, detector="zero-collapse"):
    result = _detect.Episode(key, detector, day(first), day(detected or first),
                            {"from": day(first - 28), "to": day(first - 1), "days": 28,
                             "min": 1.0, "max": 1.0}, movement,
                            {"day": day(first), "value": 0.0, "numerator": 0.0, "denominator": 10.0})
    if resolved is not None:
        result.resolution, result.resolved_day = "recovered", day(resolved)
    return result


def flat(value, days=40, change=None):
    """A presence series at `value`, switching to change[1] from day change[0]."""
    return {day(offset): Cell(value if change is None or offset < change[0] else change[1], 10.0,
                              value if change is None or offset < change[0] else change[1], True)
            for offset in range(days)}


def written(zeros, days=40):
    """A record kind's daily share cells, with no record on each day offset in `zeros`."""
    return {day(offset): Cell(*((0.0, 100.0, 0.0) if offset in zeros else (2.0, 100.0, 0.02)), True)
            for offset in range(days)}


class CauseTests(unittest.TestCase):
    def test_input_presence_loss(self):
        key = ("field_presence", "codex", None, "turn_context/input:effort")
        [found] = _causes.annotate([episode(key, "down")], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual((found["direction"], found["cause"]), ("loss", "input_loss"))

    def test_source_field_loss_with_and_without_the_fallback(self):
        key = ("field_presence", "codex", None, "turn_context/payload.effort")
        held = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0)}
        lost = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0, change=(30, 0.1))}
        [found] = _causes.annotate([episode(key, "down")], held, LOADED, declarations=DECLARATIONS)
        self.assertEqual((found["cause"], found["input_held"]), ("source_field_loss", True))
        [found] = _causes.annotate([episode(key, "down")], lost, LOADED, declarations=DECLARATIONS)
        self.assertFalse(found["input_held"])

    def test_input_held_needs_evaluable_evidence(self):
        key = ("field_presence", "codex", None, "event_msg:token_count/payload.info.last_token_usage.output_tokens")
        applied = ("field_presence", "codex", None, "applied:usage/input:output_tokens")
        silent = {applied: {d: c for d, c in flat(1.0).items() if d < day(30)}}
        [found] = _causes.annotate([episode(key, "down", detected=32)], silent, LOADED, declarations=DECLARATIONS)
        self.assertIsNone(found["input_held"])
        thin = {applied: {d: (Cell(c.value, 1.0, c.value, False) if d >= day(30) else c)
                          for d, c in flat(1.0).items()}}
        [found] = _causes.annotate([episode(key, "down", detected=32)], thin, LOADED, declarations=DECLARATIONS)
        self.assertIsNone(found["input_held"])
        effort_key = ("field_presence", "codex", None, "turn_context/payload.effort")
        effort = ("field_presence", "codex", None, "turn_context/input:effort")
        [found] = _causes.annotate([episode(effort_key, "down")], {effort: flat(1.0, change=(30, 0.2))}, LOADED, declarations=DECLARATIONS)
        self.assertIs(found["input_held"], False)

    def test_a_raw_leaf_lost_while_its_applied_input_holds(self):
        key = ("field_presence", "codex", None, "event_msg:token_count/payload.info.last_token_usage.output_tokens")
        held = {("field_presence", "codex", None, "applied:usage/input:output_tokens"): flat(1.0)}
        [found] = _causes.annotate([episode(key, "down")], held, LOADED, declarations=DECLARATIONS)
        self.assertEqual((found["cause"], found["input_held"]), ("source_field_loss", True))

    def test_source_field_gain_is_never_a_loss(self):
        key = ("field_presence", "codex", None, "session_meta/payload.cli_version")
        [found] = _causes.annotate([episode(key, "up", detector="baseline")], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual((found["direction"], found["cause"]), ("gain", "source_field_gain"))

    def test_null_shares_rise_as_loss_and_fall_as_gain(self):
        key = ("null_share(turns.model)", "codex", None, None)
        up, down = _causes.annotate([episode(key, "up"), episode(key, "down", first=31)], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual((up["direction"], up["cause"]), ("loss", "input_loss"))
        self.assertEqual((down["direction"], down["cause"]), ("gain", "input_gain"))
        effort_null = ("turns.effort", "codex", None, "NULL")
        [found] = _causes.annotate([episode(effort_null, "up")], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_loss")

    def test_record_kinds(self):
        gone = ("record_counts.record_kind", "codex", None, "turn_context")
        new = ("record_counts.record_kind", "codex", None, "(unrecognized)")
        lost, gained = _causes.annotate([episode(gone, "down"), episode(new, "up")], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual((lost["direction"], lost["cause"], lost["unrecognized"]), ("loss", "kind_loss", False))
        self.assertEqual((gained["direction"], gained["cause"], gained["unrecognized"]), ("loss", "kind_gain", True))

    def test_a_falling_kind_share_is_movement_not_loss(self):
        """Only zero-collapse says records of a kind stopped: a baseline fall is a smaller
        share of the records, whether others grew or this kind became rarer."""
        for category, unrecognized in (("turn_context", False), ("(unrecognized)", True), ("(other)", False)):
            with self.subTest(category=category):
                key = ("record_counts.record_kind", "codex", None, category)
                [found] = _causes.annotate([episode(key, "down", detected=32, detector="baseline")], {},
                                           LOADED, declarations=DECLARATIONS)
                self.assertEqual((found["direction"], found["cause"], found["unrecognized"]),
                                 ("down", "kind_share_fall", unrecognized))

    def test_a_falling_kind_share_does_not_lose_the_input_it_carries(self):
        value = ("turns.effort", "codex", None, "high")
        cells = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0)}
        own = episode(("record_counts.record_kind", "codex", None, "turn_context"), "down",
                      first=5, detected=7, detector="baseline")
        pooled = episode(("record_counts.record_kind", "codex", None, "(other)"), "down",
                         first=5, detected=7, detector="baseline")
        pooled.members = frozenset({"turn_context", "compacted"})
        for fall in (own, pooled):
            with self.subTest(category=fall.key[3]):
                [found, _] = _causes.annotate([episode(value, "down"), fall], cells, LOADED,
                                              declarations=DECLARATIONS)
                self.assertEqual(found["cause"], "observed")

    def stopped_kind(self, zeros, *, value_first=30, kind_first=5, category="turn_context", members=None,
                     resolved=None):
        """The causes of (a value series read from turn_context, a baseline fall of `category`)."""
        value = episode(("turns.effort", "codex", None, "high"), "down", first=value_first)
        fall = episode(("record_counts.record_kind", "codex", None, category), "down", first=kind_first,
                       resolved=resolved, detector="baseline")
        fall.members = members
        cells = {("record_counts.record_kind", "codex", None, "turn_context"): written(zeros),
                 ("record_counts.record_kind", "codex", None, "compacted"): written(())}
        return [item["cause"] for item in
                _causes.annotate([value, fall], cells, LOADED, declarations=DECLARATIONS)]

    def test_a_kind_that_stops_after_an_earlier_empty_day_is_lost(self):
        """zero-collapse stays silent when the window already holds an empty day, so a
        stop is read from the kind's own records."""
        stop = {20, *range(30, 40)}
        self.assertEqual(self.stopped_kind(stop, kind_first=30), ["input_lost", "kind_loss"])
        self.assertEqual(self.stopped_kind(stop, kind_first=5), ["input_lost", "kind_loss"])

    def test_a_value_shift_before_the_stop_is_not_explained_by_it(self):
        self.assertEqual(self.stopped_kind(set(range(30, 40)), value_first=29), ["observed", "kind_loss"])

    def test_an_ordinary_gap_is_not_a_stop(self):
        for name, zeros in (("too short to confirm", {38, 39}),
                            ("no longer than an earlier gap", {10, 11, 12, 13, *range(36, 40)}),
                            ("never written before", set(range(40)))):
            with self.subTest(name):
                self.assertEqual(self.stopped_kind(zeros, value_first=39), ["observed", "kind_share_fall"])

    def test_a_kind_written_again_is_no_longer_lost(self):
        stop = set(range(20, 30))
        self.assertEqual(self.stopped_kind(stop, value_first=30), ["observed", "kind_share_fall"])
        self.assertEqual(self.stopped_kind(stop, value_first=29, resolved=31), ["input_lost", "kind_loss"])

    def test_a_pooled_member_that_stops_loses_its_input_though_the_pool_goes_on(self):
        self.assertEqual(self.stopped_kind(set(range(30, 40)), category="(other)",
                                           members=frozenset({"turn_context", "compacted"})),
                         ["input_lost", "kind_share_fall"])

    def test_value_series_input_lost_or_observed(self):
        value = ("turns.effort", "codex", None, "high")
        kind_gone = episode(("record_counts.record_kind", "codex", None, "turn_context"), "down", first=29)
        [lost, _] = _causes.annotate([episode(value, "down"), kind_gone], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual((lost["direction"], lost["cause"]), ("down", "input_lost"))
        absent = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0, change=(30, 0.0))}
        [lost] = _causes.annotate([episode(value, "down")], absent, LOADED, declarations=DECLARATIONS)
        self.assertEqual(lost["cause"], "input_lost")
        present = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0)}
        [observed] = _causes.annotate([episode(value, "down")], present, LOADED, declarations=DECLARATIONS)
        self.assertEqual(observed["cause"], "observed")
        self.assertEqual(observed["observed"]["inputs"], {"turn_context/input:effort": 1.0})

    def test_applied_coverage_decides_not_raw_presence_on_an_ignored_kind(self):
        value = ("turns.output_tokens/turns", "codex", None, None)
        raw_leaf = ("field_presence", "codex", None,
                    "event_msg:token_count/payload.info.last_token_usage.output_tokens")
        applied = ("field_presence", "codex", None, "applied:usage/input:output_tokens")
        lost = {applied: flat(1.0, change=(30, 0.0)), raw_leaf: flat(1.0)}
        [found] = _causes.annotate([episode(value, "down")], lost, LOADED, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_lost")
        switched = {applied: flat(1.0), raw_leaf: flat(1.0, change=(30, 0.0))}
        [found] = _causes.annotate([episode(value, "down")], switched, LOADED, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "observed")
        applied_episode = episode(("field_presence", "codex", None, "applied:usage/input:output_tokens"), "down")
        [annotated] = _causes.annotate([applied_episode], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual(annotated["cause"], "input_loss")

    def test_a_recovered_input_episode_does_not_explain_a_later_one(self):
        value = ("turns.effort", "codex", None, "high")
        earlier = episode(("record_counts.record_kind", "codex", None, "turn_context"), "down",
                          first=10, resolved=12)
        [found, _] = _causes.annotate([episode(value, "down"), earlier], {}, LOADED, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "observed")

    def test_input_held_examines_the_whole_open_episode_span(self):
        """An open source-field-loss episode whose fallback holds through its detected
        day but leaves its range afterward is not held: `input_held` looks at every day
        through the last one the fallback has evidence for, not only the episode's
        first or detected day."""
        key = ("field_presence", "codex", None, "turn_context/payload.effort")
        fallback = ("field_presence", "codex", None, "turn_context/input:effort")
        cells = {fallback: flat(1.0, change=(33, 0.2))}
        [found] = _causes.annotate([episode(key, "down", first=30, detected=32)], cells, LOADED, declarations=DECLARATIONS)
        self.assertIs(found["input_held"], False)

    def test_a_resolved_input_episode_does_not_explain_its_resolution_day(self):
        """A value-series episode on the day an input-loss episode resolves is not
        explained by that input: the input has recovered by its own resolution day."""
        value = ("sessions.tool_calls/human_turns", "codex", None, None)
        tool_input = ("field_presence", "codex", None, "applied:tool_call/input:name")
        resolved = episode(tool_input, "down", first=25, resolved=30)
        cells = {tool_input: flat(1.0)}
        [found, _] = _causes.annotate([episode(value, "down"), resolved], cells, EXTRA, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "observed")

    def test_pooled_other_kind_loss_explains_a_member_kind_input_loss(self):
        """A kind loss on the pooled "(other)" record-kind episode explains a value
        series input drawn from any of its member kinds, not only a kind tracked on
        its own."""
        value = ("turns.effort", "codex", None, "high")
        other = episode(("record_counts.record_kind", "codex", None, "(other)"), "down", first=29)
        other.members = frozenset({"turn_context", "compacted"})
        cells = {("field_presence", "codex", None, "turn_context/input:effort"): flat(1.0)}
        [found, _] = _causes.annotate([episode(value, "down"), other], cells, LOADED, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_lost")

    def test_observed_inputs_reports_none_for_an_inevaluable_cell(self):
        """An inevaluable presence cell is not evidence of the value the parser
        obtained, so `observed.inputs` reports `None` for it rather than its raw
        (meaningless) value."""
        value = ("sessions.tool_calls/human_turns", "codex", None, None)
        tool_input = ("field_presence", "codex", None, "applied:tool_call/input:name")
        cells = {tool_input: {**flat(1.0), day(30): Cell(0.0, 2.0, 0.0, False)}}
        [found] = _causes.annotate([episode(value, "down")], cells, EXTRA, declarations=DECLARATIONS)
        self.assertIsNone(found["observed"]["inputs"]["applied:tool_call/input:name"])

    def test_an_event_driven_input_missing_on_the_day_is_observed_not_lost(self):
        """An input present only on a handful of window days -- the shape coverage.py
        leaves for a field that only appears alongside its own event, like a compaction
        -- has *no cell at all* on the days its event didn't fire. That makes the window
        missing on some days, which is the event-driven signature: a day without the event, including D itself, is not a loss."""
        value = ("sessions.compactions/human_turns", "codex", None, None)
        comp_input = ("field_presence", "codex", None, "compacted/input:history")
        sparse = {day(offset): Cell(1.0, 10.0, 1.0, True) for offset in (5, 10, 15, 20)}
        [found] = _causes.annotate([episode(value, "down")], {comp_input: sparse}, EXTRA, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "observed")

    def test_an_always_present_input_missing_on_the_day_is_input_lost(self):
        """An input with a cell on every calendar day of its window -- none missing --
        that then goes to zero on D is a genuine loss."""
        value = ("sessions.compactions/human_turns", "codex", None, None)
        comp_input = ("field_presence", "codex", None, "compacted/input:history")
        cells = {comp_input: flat(1.0, change=(30, 0.0))}
        [found] = _causes.annotate([episode(value, "down")], cells, EXTRA, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_lost")

    def test_input_lost_from_a_missing_or_zero_numerator_cell(self):
        """`_absent` pins its two triggering shapes for D itself: no cell at all for
        the day, and a present-but-zero-numerator cell — both count as absence when
        the input was present (a positive numerator) on every evaluable day of its
        window, with no missing calendar day in it, which is how a vanished applied
        population is caught."""
        value = ("sessions.compactions/human_turns", "codex", None, None)
        comp_input = ("field_presence", "codex", None, "compacted/input:history")
        missing = {comp_input: {d: c for d, c in flat(1.0).items() if d != day(30)}}
        [found] = _causes.annotate([episode(value, "down")], missing, EXTRA, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_lost")
        self.assertIsNone(found["observed"]["inputs"]["compacted/input:history"])

        tool_value = ("sessions.tool_calls/human_turns", "codex", None, None)
        tool_input = ("field_presence", "codex", None, "applied:tool_call/input:name")
        zero = {tool_input: {**flat(1.0), day(30): Cell(0.0, 2.0, 0.0, False)}}
        [found] = _causes.annotate([episode(tool_value, "down")], zero, EXTRA, declarations=DECLARATIONS)
        self.assertEqual(found["cause"], "input_lost")
