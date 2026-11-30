"""Turns, final messages and statuses across the synthetic transcript fixtures."""
from pathlib import Path
import unittest

from obs.session_logs import _lines as rec
from support.session_logs_harness import read_place, read_places
from obs.session_logs import _sessions as ss
from obs.session_logs import _turns as st
from support.session_logs_harness import CAPTURES, FIXTURES, ref_of
from obs.session_logs._lines import Place, ref
from support.session_logs_harness import InlineRollouts, complete, event, item, message, meta, started
from session_logs.test_sessions import fixture_place, read_file


def turns_of(short):
    read = read_file(fixture_place(short))
    return read, st.turns(read)


def refs(shorts):
    return [ref_of(s) for s in shorts]


def span(read, turn):
    """The first and last line of the records that carry this turn's ref."""
    lines = [r["line"] for r in read.records if r.get("turn") == turn["turn"]]
    return min(lines), max(lines)


# -- records built directly, to prove the rules read roles and flags --------------------------

PLACE = Place("claude-code", "claude", "personal", "live", "projects/-w-x/s.jsonl",
              Path("/nonexistent/s.jsonl"))


def built(line, role, kind, flags=(), **fields):
    out = {"type": "record", "ref": ref(PLACE, line), "line": line, "role": role, "kind": kind,
           "flags": frozenset(flags)}
    out.update(fields)
    return out


def human(line, text="a person's words"):
    return built(line, "human", "user", {"prompt"}, origin_kind="human", text=text)


def say(line, message_id, stop="end_turn", text="the answer", **fields):
    return built(line, "assistant", "assistant", block_type="text", message_id=message_id,
                 stop_class=None if stop is None else "closing" if stop in {"end_turn", "stop_sequence"} else "other",
                 readable_text=True, text=text,
                 model={"value": "claude-model-a", "basis": "runtime"}, **fields)


def call(line, message_id, tool="Bash", status=None):
    record = built(line, "tool_call", "assistant", block_type="tool_use", message_id=message_id,
                   stop_class="other", waits_for_user=tool in {"AskUserQuestion", "EnterPlanMode", "ExitPlanMode"}, call={"id": f"c{line}", "tool": tool, "peer": None},
                   model={"value": "claude-model-a", "basis": "runtime"})
    if status:
        record["call"]["status"] = status
    return record


def result(line):
    return built(line, "tool_output", "user", {"tool_result"}, block_type="tool_result",
                 call={"id": "c", "peer": None, "is_error": False})


def duration(line):
    return built(line, "metadata", "system/turn_duration", {"turn_duration"})


def interrupt(line):
    return built(line, "injected", "user", {"prompt", "interrupt_marker"}, text="hello")


def file_of(records, markers=True):
    return rec.FileRead(PLACE, records, [], {"session": "s", "markers": markers})


class ClaudeMarkerRule(unittest.TestCase):
    """CM: thirteen turns under the turn_duration marker rule (SL11 Question A)."""

    @classmethod
    def setUpClass(cls):
        cls.read, cls.turns = turns_of("CM")
        assert cls.read.header["markers"] is True

    def test_cm_marker_rule_statuses(self):
        self.assertEqual([t["status"] for t in self.turns],
                         ["completed", "completed", "completed", "completed", "completed",
                          "completed", "completed", "interrupted", "interrupted", "waiting",
                          "no_final", "completed", "incomplete"])
        self.assertEqual([t["status_basis"] for t in self.turns],
                         [st.MARKER_TURN_DURATION] * 7 + [st.MARKER_INTERRUPT] * 2
                         + [st.MARKER_NO_END_MARKER, st.MARKER_TURN_DURATION,
                            st.MARKER_TURN_DURATION, st.MARKER_EOF])
        self.assertEqual(st.MARKER_NO_END_MARKER, "marker:no_end_marker")
        self.assertEqual(st.MARKER_EOF, "marker:no_end_marker_eof")
        for t in self.turns:
            self.assertIn(t["status_basis"], st.STATUS_BASES)
            self.assertEqual(t["type"], "turn")
            self.assertEqual(t["session"], self.read.header["session"])
            self.assertNotIn("turn_id", t)
            self.assertNotIn("copy", t)
            self.assertNotIn("asks_user", t)

    def test_cm_turn_table(self):
        """Expected line spans, refs, ends and triggers for the CM transcript."""
        spans = [(1, 8), (9, 14), (15, 21), (22, 31), (32, 38), (39, 43), (44, 47), (48, 52),
                 (53, 54), (55, 56), (57, 59), (60, 63), (64, 65)]
        self.assertEqual([span(self.read, t) for t in self.turns], spans)
        self.assertEqual([t["end"] for t in self.turns], refs(f"CM:{b}" for _a, b in spans))
        # A turn's ref is its first input record's: CM:39 (scheduled_task_fire) is metadata.
        self.assertEqual([t["turn"] for t in self.turns],
                         refs(["CM:1", "CM:9", "CM:15", "CM:22", "CM:32", "CM:40", "CM:44",
                               "CM:48", "CM:53", "CM:55", "CM:57", "CM:60", "CM:64"]))
        triggers = [("CM:1", "human"), ("CM:11", "human"), ("CM:15", "human"), ("CM:22", "human"),
                    ("CM:32", "human"), ("CM:40", "injected"), ("CM:44", "injected"),
                    ("CM:48", "human"), ("CM:53", "human"), ("CM:55", "human"), ("CM:57", "human"),
                    ("CM:60", "injected"), ("CM:64", "human")]
        self.assertEqual([(t["trigger"]["ref"], t["trigger"]["role"]) for t in self.turns],
                         [(ref_of(s), role) for s, role in triggers])
        self.assertEqual(self.turns[6]["trigger"]["origin_kind"], "peer")
        self.assertEqual(self.turns[11]["trigger"]["origin_kind"], "task-notification")
        self.assertIsNone(self.turns[5]["trigger"]["origin_kind"])
        # Every record of CM falls in exactly one turn.
        self.assertTrue(all("turn" in r for r in self.read.records))

    def test_cm_finals_and_triggers(self):
        t = self.turns
        finals = {0: "CM:6#0", 1: "CM:12#0", 2: "CM:19#0", 3: "CM:29#0", 4: "CM:36#0",
                  5: "CM:41#0", 6: "CM:45#0", 11: "CM:61#0"}
        for index, short in finals.items():
            self.assertEqual(t[index]["final"]["ref"], ref_of(short), index + 1)
            self.assertEqual(t[index]["final"]["basis"], "stop_reason", index + 1)
            self.assertNotIn("last_assistant", t[index])
        self.assertEqual(t[0]["final"]["text"], "There are 12 fixture files.")
        # Turn 1: the earlier text is commentary; CM:5 is the final message's thinking.
        self.assertEqual(t[0]["commentary"], refs(["CM:2#0"]))
        self.assertEqual(t[0]["calls"], 1)
        # Turn 2: the typed prompt triggers, not the local command or its output.
        self.assertEqual(t[1]["inputs"], [{"ref": ref_of("CM:9"), "role": "human"},
                                          {"ref": ref_of("CM:10"), "role": "injected"},
                                          {"ref": ref_of("CM:11"), "role": "human"}])
        # Turn 3: the queued human message is an input, never the trigger.
        self.assertEqual(t[2]["inputs"], [{"ref": ref_of("CM:15"), "role": "human"},
                                          {"ref": ref_of("CM:18"), "role": "human"}])
        self.assertEqual(t[2]["trigger"]["ref"], ref_of("CM:15"))
        # Turn 4: one turn through the Stop-hook continuation; its first end_turn is commentary.
        self.assertEqual(t[3]["commentary"], refs(["CM:23#0"]))
        self.assertEqual(t[3]["inputs"], [{"ref": ref_of("CM:22"), "role": "human"}])
        # Turn 5: the Skill-load isMeta record joins it.
        self.assertEqual(t[4]["trigger"]["role"], "human")
        self.assertEqual(self.read.records[[r["ref"] for r in self.read.records]
                                           .index(ref_of("CM:35#0"))]["turn"], t[4]["turn"])
        for index in (5, 6, 11):
            self.assertEqual(t[index]["trigger"]["role"], "injected", index + 1)
        # Turn 8: interrupted after its response.
        self.assertEqual(t[7]["last_assistant"], ref_of("CM:49#0"))
        self.assertEqual(t[7]["inputs"], [{"ref": ref_of("CM:48"), "role": "human"}])
        # Turn 9: no response, no final.
        self.assertIsNone(t[8]["last_assistant"])
        self.assertEqual(t[8]["commentary"], [])
        self.assertEqual(t[8]["calls"], 0)
        self.assertEqual(t[8]["models"], [])
        # Turn 10: the AskUserQuestion call has no result.
        self.assertIsNone(t[9]["last_assistant"])
        self.assertEqual(t[9]["calls"], 1)
        # Turn 11: the synthetic message is never final, commentary or a runtime model.
        self.assertIsNone(t[10]["last_assistant"])
        self.assertEqual(t[10]["commentary"], [])
        self.assertEqual(t[10]["models"], [])
        # Turn 13: its call has no result at end of file.
        self.assertIsNone(t[12]["last_assistant"])
        for turn in t:
            if turn["status"] != "completed":
                self.assertNotIn("final", turn)
                self.assertIn("last_assistant", turn)
            if turn["models"]:
                self.assertEqual(turn["models"], ["claude-model-a"])


class ClaudeDerivedRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.read, cls.turns = turns_of("CA")
        assert cls.read.header["markers"] is False

    def test_ca_derived_rule(self):
        first, second = self.turns
        self.assertEqual(first["inputs"], [{"ref": ref_of("CA:1"), "role": "human"}])
        self.assertEqual(first["trigger"]["ref"], ref_of("CA:1"))
        self.assertEqual(first["status"], "no_final")
        self.assertEqual(first["status_basis"], st.DERIVED_NEXT_INPUT)
        self.assertEqual(first["last_assistant"], ref_of("CA:3#0"))
        self.assertEqual(first["calls"], 4)  # CA:10's copies are not calls
        self.assertEqual(span(self.read, first), (1, 13))
        self.assertEqual(second["turn"], ref_of("CA:14"))
        self.assertEqual(second["inputs"], [{"ref": ref_of("CA:14"), "role": "injected"},
                                            {"ref": ref_of("CA:15"), "role": "human"}])
        self.assertEqual(second["trigger"], {"ref": ref_of("CA:15"), "role": "human",
                                             "origin_kind": "human"})
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["status_basis"], st.DERIVED_EOF)
        self.assertEqual(second["final"]["ref"], ref_of("CA:19#0"))
        self.assertEqual(second["final"]["basis"], "stop_reason")
        self.assertEqual(span(self.read, second), (14, 19))
        # A copy inside a turn's span carries the turn's ref without being one of its calls.
        blob = [r for r in self.read.records if r["line"] == 10]
        self.assertEqual({r["copy"] for r in blob}, {"request_blob"})
        self.assertEqual({r["turn"] for r in blob}, {first["turn"]})

    def test_ca_models_per_turn(self):
        self.assertEqual([t["models"] for t in self.turns], [["claude-model-a"]] * 2)

    def test_ct1_has_two_completed_turns(self):
        read, turns = turns_of("CT1")
        self.assertEqual([span(read, t) for t in turns], [(1, 7), (8, 11)])
        self.assertEqual([t["status"] for t in turns], ["completed", "completed"])

    def test_resume_copies_are_not_turns_of_the_resume(self):
        cw, cw2 = read_file(fixture_place("CW")), read_file(fixture_place("CW2"))
        cw, cw2 = read_places([cw.place, cw2.place])
        turns = st.turns(cw2)
        self.assertEqual([t["turn"] for t in turns], refs(["CW2:4"]))
        self.assertEqual(turns[0]["calls"], 1)
        for r in cw2.records:
            if r["line"] <= 3:
                self.assertNotIn("turn", r, r["ref"])

    def test_responses_before_any_input_form_a_turn_without_trigger(self):
        """An SDK capture records no prompt: its responses still form one turn."""
        place = Place("claude-code", "file", None, "explicit", CAPTURES["SDK"],
                      FIXTURES / CAPTURES["SDK"])
        read = read_place(place)
        turns = st.turns(read)
        self.assertEqual(len(turns), 1)
        self.assertIsNone(turns[0]["trigger"])
        self.assertEqual(turns[0]["inputs"], [])
        self.assertEqual(turns[0]["turn"], ref(place, 2))
        self.assertEqual(turns[0]["calls"], 4)
        self.assertEqual(turns[0]["status"], "incomplete")
        line4 = [r for r in read.records if r["line"] == 4]
        self.assertEqual({r["turn"] for r in line4}, {turns[0]["turn"]})


class ClaudeRulesFromFlags(unittest.TestCase):
    def test_turn_rules_read_flags_not_text(self):
        # An isMeta record right after a turn_duration opens a turn (its text looks local).
        reminder = built(4, "injected", "user", {"prompt", "meta"}, text="<command-name>/x")
        read = file_of([human(1), say(2, "m1"), duration(3), reminder, say(5, "m2"), duration(6)])
        turns = st.turns(read)
        self.assertEqual([t["turn"] for t in turns], [ref(PLACE, 1), ref(PLACE, 4)])
        self.assertEqual(turns[1]["trigger"], {"ref": ref(PLACE, 4), "role": "injected",
                                               "origin_kind": None})
        self.assertEqual(turns[1]["final"]["ref"], ref(PLACE, 5))
        # The same record after a response, with no marker between, joins the open turn.
        reminder = built(4, "injected", "user", {"prompt", "meta"}, text="Please start over.")
        read = file_of([human(1), call(2, "m1"), result(3), reminder, say(5, "m2"), duration(6)])
        turns = st.turns(read)
        self.assertEqual(len(turns), 1)
        self.assertEqual(read.records[3]["turn"], ref(PLACE, 1))
        self.assertEqual(turns[0]["inputs"], [{"ref": ref(PLACE, 1), "role": "human"}])
        # A compact summary never opens a turn: not after a marker, nor after a response.
        summary = built(4, "injected", "user", {"prompt", "compaction_summary"}, text="Typed words.")
        read = file_of([human(1), say(2, "m1"), duration(3), summary])
        self.assertEqual(len(st.turns(read)), 1)
        self.assertNotIn("turn", read.records[3])
        read = file_of([human(1), call(2, "m1"), result(3), summary, say(5, "m2"), duration(6)])
        turns = st.turns(read)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "completed")
        # A record whose text is the interrupt marker's but whose flags are a person's is a prompt.
        typed = human(3, text="[Request interrupted by user]")
        read = file_of([human(1), say(2, "m1"), typed, say(4, "m2"), duration(5)])
        self.assertEqual([t["status"] for t in st.turns(read)], ["completed", "completed"])

    def test_completed_at_end_of_file_without_marker(self):
        read = file_of([human(1), say(2, "m1"), duration(3), human(4), say(5, "m2")])
        turns = st.turns(read)
        self.assertEqual(turns[1]["status"], "completed")
        self.assertEqual(turns[1]["status_basis"], st.MARKER_EOF)
        self.assertEqual(turns[1]["final"]["ref"], ref(PLACE, 5))

    def test_interrupt_outranks_a_final(self):
        read = file_of([human(1), say(2, "m1"), interrupt(3)])
        (turn,) = st.turns(read)
        self.assertEqual(turn["status"], "interrupted")
        self.assertNotIn("final", turn)
        self.assertEqual(turn["last_assistant"], ref(PLACE, 2))
        self.assertEqual(turn["inputs"], [{"ref": ref(PLACE, 1), "role": "human"}])

    def test_after_an_interrupt_marker_the_next_turn_starts_at_an_input(self):
        title = built(5, "metadata", "ai-title")
        read = file_of([human(1), say(2, "m1"), duration(3), interrupt(4), title, human(6),
                        say(7, "m2"), duration(8)])
        turns = st.turns(read)
        self.assertEqual([t["turn"] for t in turns], [ref(PLACE, 1), ref(PLACE, 6)])
        self.assertEqual([span(read, t) for t in turns], [(1, 3), (6, 8)])
        self.assertNotIn("turn", read.records[3])
        self.assertNotIn("turn", read.records[4])

    def test_waiting_needs_a_pending_wait_tool(self):
        for tool, status, expected in (("AskUserQuestion", "pending", "waiting"),
                                       ("ExitPlanMode", "pending", "waiting"),
                                       ("Bash", "pending", "no_final")):
            read = file_of([human(1), call(2, "m1", tool, status), human(3), say(4, "m2"),
                            duration(5)])
            self.assertEqual(st.turns(read)[0]["status"], expected, tool)
            self.assertEqual(st.turns(read)[0]["status_basis"], st.MARKER_NO_END_MARKER)

    def test_no_final_and_incomplete(self):
        # An end_turn message with no text, closed by its marker: no_final.
        read = file_of([human(1), say(2, "m1", text=""), duration(3)])
        self.assertEqual(st.turns(read)[0]["status"], "no_final")
        # A call with its result present at end of file: still running.
        read = file_of([human(1), call(2, "m1"), result(3)])
        self.assertEqual(st.turns(read)[0]["status"], "incomplete")
        # Inputs with no response at end of file: a turn when a person or an injection
        # triggers it; a local command followed by nothing is not one.
        read = file_of([human(1)])
        self.assertEqual([t["status"] for t in st.turns(read)], ["incomplete"])
        local = built(1, "human", "system/local_command", {"local_input"}, text="hi")
        output = built(2, "injected", "system/local_command", {"local_output"}, text="hi")
        read = file_of([local, output])
        self.assertEqual(st.turns(read), [])
        self.assertFalse(any("turn" in r for r in read.records))

    def test_position_final_without_stop_reasons(self):
        read = file_of([human(1), say(2, None, stop=None, text="first"),
                        say(3, None, stop=None, text="last")], markers=False)
        (turn,) = st.turns(read)
        self.assertEqual(turn["final"], {"ref": ref(PLACE, 3), "text": "last", "basis": "position"})
        self.assertEqual(turn["commentary"], [ref(PLACE, 2)])
        self.assertEqual(turn["status_basis"], st.DERIVED_EOF)

    def test_derived_rule_ignores_is_meta_and_ends_at_interrupt(self):
        reminder = built(2, "injected", "user", {"prompt", "meta"})
        read = file_of([human(1), reminder, say(3, "m1"), interrupt(4), say(5, "m2", text="later"),
                        human(6), interrupt(7), human(8), say(9, "m3")], markers=False)
        turns = st.turns(read)
        self.assertEqual([t["status"] for t in turns],
                         ["interrupted", "completed", "interrupted", "completed"])
        self.assertEqual([t["status_basis"] for t in turns],
                         [st.DERIVED_INTERRUPT, st.DERIVED_NEXT_INPUT, st.DERIVED_INTERRUPT,
                          st.DERIVED_EOF])
        self.assertEqual(turns[0]["inputs"], [{"ref": ref(PLACE, 1), "role": "human"}])
        # After an interrupt the next turn starts at the next input; a response before one
        # forms a turn with no recorded trigger.
        self.assertIsNone(turns[1]["trigger"])
        self.assertEqual(turns[1]["turn"], ref(PLACE, 5))
        self.assertEqual(turns[2]["inputs"], [{"ref": ref(PLACE, 6), "role": "human"}])

    def test_ambiguous_records_make_an_ambiguous_turn(self):
        read = file_of([human(1), say(2, "m1"), duration(3)])
        for r in read.records[:2]:
            r["copy"] = "ambiguous"
        (turn,) = st.turns(read)
        self.assertEqual(turn["copy"], "ambiguous")
        self.assertNotIn("final", turn)
        self.assertEqual(turn["status"], "no_final")
        self.assertEqual(turn["last_assistant"], ref(PLACE, 2))
        self.assertEqual(turn["models"], ["claude-model-a"])

    def test_turns_is_repeatable(self):
        read, first = turns_of("CM")
        self.assertEqual(st.turns(read), first)


class TurnFollowUps(unittest.TestCase):
    """Step 7 review follow-ups R31 and R33."""

    def test_last_assistant_is_never_also_commentary(self):
        """R31, a no-final turn's last assistant text appears only as last_assistant."""
        read = file_of([human(1), say(2, "m1"), interrupt(3)])
        (turn,) = st.turns(read)
        self.assertEqual((turn["last_assistant"], turn["commentary"]), (ref(PLACE, 2), []))
        read = file_of([human(1), say(2, "m1", stop="tool_use", text="first"), call(3, "m1"),
                        result(4), say(5, "m2", text="second"), interrupt(6)])
        (turn,) = st.turns(read)
        self.assertEqual((turn["last_assistant"], turn["commentary"]),
                         (ref(PLACE, 5), [ref(PLACE, 2)]))
        # A completed turn still lists its non-final text as commentary.
        read = file_of([human(1), say(2, "m1", stop="tool_use", text="first"), call(3, "m1"),
                        result(4), say(5, "m2"), duration(6)])
        (turn,) = st.turns(read)
        self.assertEqual((turn["final"]["ref"], turn["commentary"]), (ref(PLACE, 5), [ref(PLACE, 2)]))

    def test_triggerless_turn_ref_is_its_first_response(self):
        """R33: a turn with no opening input takes its first response line as its ref under
        both Claude rules, never a metadata line."""
        title = built(1, "metadata", "ai-title")
        for markers in (True, False):
            read = file_of([title, say(2, "m1"), duration(3)] if markers else [title, say(2, "m1")],
                           markers=markers)
            (turn,) = st.turns(read)
            self.assertEqual(turn["turn"], ref(PLACE, 2), markers)
            self.assertIsNone(turn["trigger"])
        title = built(4, "metadata", "ai-title")
        read = file_of([human(1), say(2, "m1"), duration(3), title, say(5, "m2"), duration(6)])
        turns = st.turns(read)
        self.assertEqual([t["turn"] for t in turns], [ref(PLACE, 1), ref(PLACE, 5)])
        self.assertEqual(read.records[4]["turn"], ref(PLACE, 5))

    def test_derived_rule_never_closes_at_a_turn_duration(self):
        """R33: only the marker rule ends a span at a turn_duration."""
        read = file_of([human(1), say(2, "m1"), duration(3), say(4, "m2", text="later")],
                       markers=False)
        (turn,) = st.turns(read)
        self.assertEqual(turn["status_basis"], st.DERIVED_EOF)
        self.assertEqual(span(read, turn), (1, 4))
        self.assertEqual(turn["final"]["ref"], ref(PLACE, 4))


class CodexTurns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.read, cls.turns = turns_of("XE")

    def test_xe_codex_statuses_need_closing_events(self):
        t = {turn["turn_id"]: turn for turn in self.turns}
        self.assertEqual([turn["turn_id"] for turn in self.turns],
                         ["te1", "te2", "te3", "te4", "te5", "te6", "te7"])
        self.assertEqual([turn["status"] for turn in self.turns],
                         ["completed", "completed", "interrupted", "no_final", "completed",
                          "incomplete", "incomplete"])
        self.assertEqual([turn["status_basis"] for turn in self.turns],
                         [st.CODEX_TASK_COMPLETE, st.CODEX_TASK_COMPLETE, st.CODEX_TURN_ABORTED,
                          st.CODEX_TASK_COMPLETE, st.CODEX_TASK_COMPLETE,
                          st.CODEX_NEXT_TASK_STARTED, st.CODEX_EOF])
        self.assertEqual([turn["turn"] for turn in self.turns],
                         refs(["XE:2", "XE:10", "XE:16", "XE:21", "XE:27", "XE:32", "XE:36"]))
        self.assertEqual([turn["end"] for turn in self.turns],
                         refs(["XE:9", "XE:15", "XE:20", "XE:26", "XE:31", "XE:35", "XE:42"]))
        self.assertEqual([span(self.read, turn) for turn in self.turns],
                         [(2, 9), (10, 15), (16, 20), (21, 26), (27, 31), (32, 35), (36, 42)])
        # te1: the phase decides; the mirrors are neither final nor commentary.
        self.assertEqual(t["te1"]["final"], {"ref": ref_of("XE:7#0"), "basis": "phase",
                                             "text": "Gamma holds four Claude and three Codex fixtures."})
        self.assertEqual(t["te1"]["commentary"], refs(["XE:5#0"]))
        self.assertEqual(t["te1"]["trigger"], {"ref": ref_of("XE:4"), "role": "human",
                                               "origin_kind": None})
        self.assertEqual(t["te1"]["models"], ["codex-model-a"])
        self.assertFalse(t["te1"]["asks_user"])
        # te2 asks the user and is still completed.
        self.assertTrue(t["te2"]["asks_user"])
        self.assertEqual(t["te2"]["final"]["ref"], ref_of("XE:13#0"))
        self.assertEqual(t["te2"]["final"]["basis"], "phase")
        # te3: aborted, with its reason.
        self.assertEqual(t["te3"]["abort_reason"], "interrupted")
        self.assertEqual(t["te3"]["last_assistant"], ref_of("XE:19#0"))
        self.assertNotIn("final", t["te3"])
        # te4: a null last_agent_message and no assistant text.
        self.assertIsNone(t["te4"]["last_assistant"])
        self.assertEqual(t["te4"]["calls"], 1)
        # te5: no phase, so the matching text decides.
        self.assertEqual(t["te5"]["final"]["ref"], ref_of("XE:30#0"))
        self.assertEqual(t["te5"]["final"]["basis"], "last_agent_message")
        # te6: a final_answer message with no task_complete is never final.
        self.assertNotIn("final", t["te6"])
        self.assertEqual(t["te6"]["last_assistant"], ref_of("XE:35#0"))
        # te7: the child's report after the spawn is not an input.
        self.assertEqual(t["te7"]["inputs"], [{"ref": ref_of("XE:38"), "role": "human"}])
        self.assertIsNone(t["te7"]["last_assistant"])
        self.assertNotIn("abort_reason", t["te1"])
        # The first session_meta is in no turn.
        self.assertNotIn("turn", self.read.records[0])

    def test_xf_dispatch_trigger_and_final(self):
        read, turns = turns_of("XF")
        (tf1,) = turns
        self.assertEqual(tf1["turn_id"], "tf1")
        self.assertEqual(tf1["trigger"]["ref"], ref_of("XF:4"))
        self.assertEqual(tf1["trigger"]["role"], "dispatch")
        self.assertEqual(tf1["inputs"], [{"ref": ref_of("XF:4"), "role": "dispatch"}])
        self.assertEqual(tf1["status"], "completed")
        self.assertEqual(tf1["final"]["ref"], ref_of("XF:5#0"))
        self.assertEqual(tf1["final"]["basis"], "phase")

    def test_xk_ambiguous_turn_has_no_final(self):
        read, turns = turns_of("XK")
        (turn,) = turns
        self.assertEqual(turn["copy"], "ambiguous")
        self.assertNotEqual(turn["status"], "completed")
        self.assertNotIn("final", turn)
        self.assertEqual(turn["last_assistant"], ref_of("XK:6#0"))
        self.assertEqual(turn["turn"], ref_of("XK:3"))
        self.assertFalse(turn["asks_user"])
        for r in read.records:
            if r["line"] <= 2:
                self.assertNotIn("turn", r, r["ref"])


class CodexInline(InlineRollouts):
    THREAD = "01900000-0000-7000-8000-0000000000ff"

    def rows(self, *body):
        return [meta(self.THREAD), *body]

    def test_pending_web_search_never_waits(self):
        search = item("web_search_call", id="ws_1", status="completed",
                      action={"type": "search", "query": "fixtures"})
        read = self.read_inline(self.rows(started("t1"), message("user", "look it up"), search,
                                          complete("t1", None)))
        calls = [r for r in read.records if r["role"] == "tool_call"]
        self.assertEqual(calls[0]["call"]["status"], "pending")
        (turn,) = st.turns(read)
        self.assertEqual(turn["status"], "no_final")
        self.assertEqual(turn["calls"], 1)

    def test_unanswered_request_user_input_waits(self):
        ask = item("function_call", name="request_user_input", arguments="{}", call_id="c_ask")
        read = self.read_inline(self.rows(started("t1"), message("user", "ask me"), ask,
                                          complete("t1", None)))
        self.assertEqual(st.turns(read)[0]["status"], "waiting")

    def test_last_agent_message_event_and_unended_turns(self):
        read = self.read_inline(self.rows(
            started("t1"), message("user", "go"), message("assistant", "working", phase="commentary"),
            complete("t1", "said only in the event"),
            started("t2"), message("user", "again"),
            message("assistant", "done", phase="final_answer")))
        t1, t2 = st.turns(read)
        self.assertEqual(t1["status"], "completed")
        self.assertEqual(t1["final"], {"ref": ref(read.place, 5),
                                       "text": "said only in the event",
                                       "basis": "last_agent_message_event"})
        self.assertEqual(t1["commentary"], [ref(read.place, 4, 0)])
        self.assertEqual(t2["status"], "incomplete")
        self.assertEqual(t2["status_basis"], st.CODEX_EOF)
        self.assertEqual(t2["last_assistant"], ref(read.place, 8, 0))

    def test_records_between_turns_and_mismatched_ends(self):
        read = self.read_inline(self.rows(
            started("t1"), message("user", "go"), complete("other", "x"),
            message("assistant", "done", phase="final_answer"), complete("t1", "done"),
            event("token_count")))
        (turn,) = st.turns(read)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["end"], ref(read.place, 6))
        self.assertNotIn("turn", read.records[-1])


if __name__ == "__main__":
    unittest.main()
