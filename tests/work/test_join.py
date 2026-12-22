import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from obs.work import join
from obs.work import names
from obs.work.join import (classify, lifecycle_associations, load_store, normalize_session,
                  normalize_task, read_task, store_path, task_index_rows)


def note(at, text, session=None, source=None, by="worker"):
    item = {"at": at, "by": by, "text": text}
    if session is not None:
        item["harness_session"] = session
        item["harness_session_source"] = source
    return item


def show(task_id="demo-000001", status="doing", notes=(), started="2026-09-17T10:00:00Z"):
    task = {"id": task_id, "title": "Demo", "status": status, "priority": 2,
            "created": "2026-09-17T09:00:00Z", "updated": "2026-09-17T10:00:00Z",
            "body": "scope", "notes": list(notes)}
    if started is not None:
        task["started"] = started
    return {"task": task, "warnings": []}


def claim(session, task_id="demo-000001", **extra):
    entry = {"owner": "worker", "session": session, "host": "host-a",
             "worktree": "/checkout/.worktrees/example",
             "started": "2026-09-17T10:00:00Z", "seen": "2026-09-17T10:05:00Z"}
    entry.update(extra)
    return {"claims": {task_id: entry}}


def park(session, waiting_on="user", reason=None, task_id="demo-000001", **extra):
    entry = {"owner": "worker", "session": session, "host": "host-a",
             "worktree": "/checkout/.worktrees/example", "at": "2026-09-17T10:30:00Z",
             "next_step": "Confirm the plan", "waiting_on": waiting_on, "title": "Demo"}
    if reason is not None:
        entry["reason"] = reason
    entry.update(extra)
    return {"parks": {task_id: entry}}


STORE = "claims:demo.toml"
OPEN = {"id": "demo-000001", "open": True, "started": True, "park": None}


class ClassifyTests(unittest.TestCase):
    def test_stopped_and_harness_wait_states(self):
        task = {"id": "demo-000001", "open": True, "started": True, "park": None}
        for state in ("done", "idle", "error", "removed"):
            with self.subTest(state=state):
                execution = {"state": state, "qualified": True,
                             "terminal_evidence": True, "liveness": "alive"}
                self.assertEqual(classify(task, execution, 3000), "stalled")
        for state in ("needs-input", "needs-approval"):
            self.assertEqual(classify(task, {"state": state, "qualified": True}, 3000),
                             "user-wait")
        self.assertEqual(classify(task, {"state": "absent", "qualified": True}, 3000),
                         "unknown")
        self.assertEqual(classify(task, {"state": "absent", "qualified": True, "terminal_evidence": True}, 3000),
                         "stalled")
        self.assertIsNone(normalize_session("sid:42", None))
        self.assertEqual(normalize_session("claude:s", None), "claude-code:s")

    def test_closed_or_unstarted_work_has_no_finding(self):
        stopped = {"state": "done", "qualified": True, "terminal_evidence": True}
        self.assertIsNone(classify({**OPEN, "open": False}, stopped, 3000))
        self.assertIsNone(classify({**OPEN, "started": False}, stopped, 3000))

    def test_user_park_wins_over_any_execution_state(self):
        parked = {**OPEN, "park": {"waiting_on": "user", "reason": "review", "at": 1000}}
        for execution in ({"state": "working", "qualified": True, "liveness": "alive"},
                          {"state": "done", "qualified": True, "terminal_evidence": True},
                          {"state": "absent", "qualified": False},
                          {"state": "needs-input", "qualified": True}):
            with self.subTest(execution=execution):
                self.assertEqual(classify(parked, execution, 3000), "user-wait")
        quiet = {**OPEN, "park": {"waiting_on": "user", "reason": "quiet", "at": 1000}}
        self.assertEqual(classify(quiet, {"state": "absent", "qualified": True}, 3000), "user-wait")

    def test_agent_park_is_ordinary_continuation(self):
        stopped = {"state": "done", "qualified": True, "terminal_evidence": True}
        for reason in (None, "session", "dependency", "capability", "environment"):
            with self.subTest(reason=reason):
                parked = {**OPEN, "park": {"waiting_on": "agent", "reason": reason, "at": 1000}}
                self.assertIsNone(classify(parked, stopped, 3000))

    def test_unresolved_identity_and_absence_are_unknown(self):
        for execution in ({"state": "done", "qualified": False, "terminal_evidence": True},
                          {"state": "working", "qualified": False, "liveness": "alive"},
                          {"state": "needs-input", "qualified": False},
                          {"state": "removed", "qualified": True, "terminal_evidence": False},
                          {"state": "absent", "qualified": True, "liveness": "unknown"}):
            with self.subTest(execution=execution):
                self.assertEqual(classify(OPEN, execution, 3000), "unknown")

    def test_working_is_no_finding_unless_the_process_is_dead(self):
        self.assertIsNone(classify(OPEN, {"state": "working", "qualified": True, "liveness": "alive"}, 3000))
        self.assertIsNone(classify(OPEN, {"state": "working", "qualified": True, "liveness": "unknown"}, 3000))
        self.assertEqual(classify(OPEN, {"state": "working", "qualified": True, "liveness": "dead"}, 3000), "stalled")
        self.assertEqual(classify(OPEN, {"state": "needs-input", "qualified": True, "liveness": "dead"}, 3000), "stalled")

    def test_invalid_inputs_fail_early(self):
        good = {"state": "working", "qualified": True, "liveness": "alive"}
        for task, execution, now in (
                ({**OPEN, "park": {"waiting_on": "reviewer", "reason": None, "at": 1000}}, good, 3000),
                ({**OPEN, "park": {"waiting_on": "agent", "reason": "child", "at": 1000}}, good, 3000),
                ({"id": "demo-000001", "open": True, "started": True}, good, 3000),
                (OPEN, {"state": "sleeping", "qualified": True}, 3000),
                (OPEN, {"state": "working", "qualified": "yes"}, 3000),
                (OPEN, {"state": "working", "qualified": True, "liveness": "maybe"}, 3000),
                (OPEN, {"state": "working", "qualified": True, "updated_at": 4000}, 3000),
                (OPEN, good, "3000")):
            with self.subTest(task=task, execution=execution, now=now):
                with self.assertRaises(ValueError):
                    classify(task, execution, now)


class NormalizeSessionTests(unittest.TestCase):
    def test_qualified_keys_and_historical_claude_prefix(self):
        for value, harness, expected in (
                ("codex:01b50000-5b60", None, "codex:01b50000-5b60"),
                ("claude-code:abc", None, "claude-code:abc"),
                ("claude-code:abc", "claude-code", "claude-code:abc"),
                ("opencode:opencode:42", None, "opencode:opencode:42"),
                ("claude:abc:with:colons", None, "claude-code:abc:with:colons"),
                ("claude:abc", "claude-code", "claude-code:abc")):
            with self.subTest(value=value):
                self.assertEqual(normalize_session(value, harness), expected)

    def test_raw_ids_need_harness_provenance(self):
        self.assertEqual(normalize_session("c0b50000-0000", "claude-code"), "claude-code:c0b50000-0000")
        self.assertEqual(normalize_session("thread-1", "codex"), "codex:thread-1")
        self.assertIsNone(normalize_session("c0b50000-0000", None))
        self.assertIsNone(normalize_session("world-first-build", None))
        self.assertIsNone(normalize_session("codex-material-265eb0", None))

    def test_agy_conversation_keys(self):
        conversation = "7c1d2e3f-0a1b-4c2d-8e3f-123456789abc"
        self.assertEqual(normalize_session(f"agy:{conversation}", None), f"agy:{conversation}")
        self.assertEqual(normalize_session(f"agy:{conversation}", "agy"), f"agy:{conversation}")
        self.assertEqual(normalize_session(conversation, "agy"), f"agy:{conversation}")
        self.assertIsNone(normalize_session("agy:", None))
        self.assertIsNone(normalize_session("agy:x", "codex"))
        self.assertIsNone(normalize_session("codex:x", "agy"))

    def test_sid_and_conflicts_never_join(self):
        self.assertIsNone(normalize_session("sid:42", "codex"))
        self.assertIsNone(normalize_session("sid:42", "claude-code"))
        self.assertIsNone(normalize_session("codex:abc", "claude-code"))
        self.assertIsNone(normalize_session("claude:abc", "codex"))
        self.assertIsNone(normalize_session("codex:", None))
        self.assertIsNone(normalize_session("claude:", None))

    def test_invalid_values_fail_early(self):
        for value, harness in (("", None), (None, None), (42, None), ("codex:abc", "bash")):
            with self.subTest(value=value, harness=harness):
                with self.assertRaises(ValueError):
                    normalize_session(value, harness)


class AssociationTests(unittest.TestCase):
    def test_dependencies_are_json_ids_without_task_prose(self):
        data = show()
        data["task"]["depends"] = ["demo-000002", "other-000003"]
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual(json.loads(record["depends"]), ["demo-000002", "other-000003"])
        del data["task"]["depends"]
        self.assertEqual(task_index_rows(data, 1, "/checkout")[0]["depends"], "[]")

    def test_park_dates_are_utc_without_retaining_next_step_text(self):
        for text, expected in (
                ("on or after 2026-10-25", 1792886400000),
                ("not before 2027-02-17", 1802822400000),
                (">= 2026-11-06T00:00:00Z", 1793923200000),
                ("On or after 2026-11-06T02:00:00+02:00", 1793923200000),
                ("not before 2026-11-06t02:00:00+02:00", 1793923200000),
                ("not before 2026-11-06T00:00:00z", 1793923200000),
                ("not before 2026-10-25; on or after 2027-02-17", 1802822400000),
                ("review the 2026-11-06 report", None)):
            with self.subTest(text=text):
                data = show(notes=[note("2026-09-17T10:00:00Z",
                    f"parked (waiting on user, environment): private command; {text}")])
                _, events, _ = task_index_rows(data, 1, "/checkout")
                detail = json.loads(events[0]["detail"])
                self.assertEqual(detail.get("not_before_ms"), expected)
                self.assertEqual(set(detail) - {"not_before_ms"}, {"waiting_on", "reason"})
                self.assertNotIn("private command", json.dumps(events))

    def test_invalid_dependencies_and_explicit_dates_fail_early(self):
        for depends in ("demo-000001", [None], [42]):
            with self.subTest(depends=depends):
                data = show()
                data["task"]["depends"] = depends
                with self.assertRaisesRegex(ValueError, "dependencies"):
                    task_index_rows(data, 1, "/checkout")
        with self.assertRaisesRegex(ValueError, "timestamp"):
            task_index_rows(show(notes=[note("2026-09-17T10:00:00Z",
                "parked (waiting on user): not before 2026-02-30")]), 1, "/checkout")

    def test_occurrences_keep_note_provenance_and_discussions_stay_notes(self):
        created = note("2026-09-17T09:00:00Z", "created", "codex:a", "CODEX_THREAD_ID")
        created.update(origin="user", origin_session="claude-code:older", root_session="codex:root")
        recurrence = note("2026-09-17T10:00:00Z", "feedback from obs: another occurrence",
                          "claude-code:b", "CLAUDE_CODE_SESSION_ID")
        recurrence["origin"] = "agent"
        data = show(notes=[created, recurrence,
                           note("2026-09-17T10:00:00Z", "detail from obs: context",
                                "claude-code:b", "CLAUDE_CODE_SESSION_ID"),
                           note("2026-09-17T10:01:00Z", "discussion", "codex:c", "CODEX_THREAD_ID"),
                           note("2026-09-17T10:02:00Z", "feedback from obs: unstamped"),
                           note("2026-09-17T09:00:00Z", "created"),
                           note("2026-09-17T10:03:00Z", "created")])
        _, events, diagnostics = task_index_rows(data, 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"], e["session_key"]) for e in events], [
            ("occurrence", "created", "codex:a"),
            ("occurrence", "recurrence", "claude-code:b"),
            ("note", None, "claude-code:b"), ("note", None, "codex:c"),
            ("occurrence", "recurrence", None), ("note", None, None), ("note", None, None)])
        self.assertEqual(json.loads(events[0]["detail"]),
                         {"origin": "user", "origin_session": "claude-code:older", "root_session": "codex:root"})
        self.assertEqual(json.loads(events[1]["detail"]), {"origin": "agent"})
        self.assertEqual(json.loads(events[4]["detail"]), {})
        self.assertEqual(events[0]["evidence_class"], "observed")
        self.assertIsNone(events[2]["detail"])
        self.assertEqual(diagnostics, [])

    def test_created_needs_the_first_note_at_the_records_creation_time(self):
        data = show(notes=[note("2026-09-17T10:00:00Z", "created", "codex:a", "CODEX_THREAD_ID")])
        _, events, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual((events[0]["kind"], events[0]["session_key"]), ("note", "codex:a"))

    def test_typed_notes_keep_their_session_without_changing_their_evidence_class(self):
        texts = [("gate: implementing", "gate"),
                 ("review: impl round 1 — verdict: accept; findings: none; reviewer: human", "review"),
                 ("run: 1 min (est 1, idle); smoke 1; passed", "run")]
        data = show(notes=[note("2026-09-17T10:00:00Z", text, "codex:a", "CODEX_THREAD_ID")
                           for text, _ in texts])
        _, events, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual([(e["kind"], e["session_key"], e["evidence_class"]) for e in events],
                         [(kind, "codex:a", "claimed") for _, kind in texts])

    def test_non_lifecycle_stamps_are_validated(self):
        for stamp in ({"harness_session": "codex:a"},
                      {"harness_session": "codex:a", "harness_session_source": "CLAUDE_CODE_SESSION_ID"}):
            with self.subTest(stamp=stamp):
                data = show(notes=[{**note("2026-09-17T10:00:00Z", "discussion"), **stamp}])
                with self.assertRaises(ValueError):
                    task_index_rows(data, 1, "/checkout")

    def test_task_index_rows_preserve_event_order_and_evidence(self):
        item = show(notes=[
            note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T10:01:00Z", "gate: implementing — adopted"),
            note("2026-09-17T10:02:00Z", "ordinary note"),
            note("2026-09-17T10:03:00Z",
                 "parked (waiting on user, review): secret next step",
                 "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T10:04:00Z", "resumed"),
            note("2026-09-17T10:05:00Z", "done", "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T10:05:01Z", "done", "codex:s1", "CODEX_SESSION_ID"),
        ])
        item["task"].update({"parent": "demo-parent", "process": "direct", "size": "s",
                             "complexity": "low"})
        item["children"] = [{"id": "demo-child1"}, {"id": "demo-child2"}]

        record, events, diagnostics = task_index_rows(item, 2000, "/checkout")

        self.assertEqual(record, {
            "project": "demo", "task_id": "demo-000001", "status": "doing",
            "title": "Demo", "parent": "demo-parent", "process": "direct",
            "size": "s", "complexity": "low", "created_ms": 1789635600000,
            "started_ms": 1789639200000, "completed_ms": None,
            "updated_ms": 1789639200000, "child_count": 2,
            "indexed_at_ms": 2000, "missing_since_ms": None,
            "checkout": "/checkout", "divergent": None, "copies": None,
            "spec": None, "plan": None, "evidence_version": join.EVIDENCE_VERSION,
            "every": None, "last_done_ms": None, "due_ms": None, "source": None, "lane": False,
            "depends": "[]", "defer_ms": None, "decayed": False,
        })
        self.assertEqual([event["note_index"] for event in events], list(range(7)))
        self.assertEqual([event["kind"] for event in events],
                         ["start", "gate", "note", "park", "resume", "close", "close"])
        self.assertEqual([event["evidence_class"] for event in events],
                         ["observed", "claimed", "claimed", "observed", "observed",
                          "observed", "observed"])
        self.assertEqual((events[1]["state"], events[1]["detail"]),
                         ("implementing", "— adopted"))
        self.assertEqual(json.loads(events[3]["detail"]),
                         {"reason": "review", "waiting_on": "user"})
        self.assertIsNone(events[2]["detail"])
        self.assertEqual(events[6]["detail"], "ambiguous")
        self.assertEqual(diagnostics, [{"kind": "unstamped_transition",
                                        "source": "task:demo-000001:note:4"}])

    def test_lifecycle_markers_become_associations(self):
        notes = [
            note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T10:01:00Z", "gate: implementing .worktrees/example"),
            note("2026-09-17T10:30:00Z", "parked (waiting on user, review; idle, 15 min): Inspect the sheet",
                 "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T11:00:00Z", "resumed", "claude-code:s2", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T11:05:00Z", "started"),
            note("2026-09-17T12:00:00Z", "done", "claude-code:s2", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T12:00:00Z", "resumed", "claude-code:s2", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T12:00:00Z", "Landed the join", "claude-code:s2", "CLAUDE_CODE_SESSION_ID"),
        ]
        found = lifecycle_associations(show(notes=notes)["task"])
        self.assertEqual([(a["action"], a["at"], a["session_key"], a["harness_session_source"], a["ambiguous"])
                          for a in found], [
            ("start", 1789639200000, "codex:s1", "CODEX_SESSION_ID", False),
            ("park", 1789641000000, "codex:s1", "CODEX_SESSION_ID", False),
            ("resume", 1789642800000, "claude-code:s2", "CLAUDE_CODE_SESSION_ID", False),
            ("start", 1789643100000, None, None, False),
            ("close", 1789646400000, "claude-code:s2", "CLAUDE_CODE_SESSION_ID", False),
            ("close", 1789646400000, "claude-code:s2", "CLAUDE_CODE_SESSION_ID", True),
        ])
        self.assertEqual(found[1]["waiting_on"], "user")
        self.assertEqual(found[1]["reason"], "review")
        self.assertEqual(found[1]["next_step"], "Inspect the sheet")
        self.assertEqual([a["source"] for a in found],
                         [f"task:demo-000001:note:{i}" for i in (0, 2, 3, 4, 5, 6)])
        self.assertTrue(all(a["task_id"] == "demo-000001" and a["evidence_class"] == "observed"
                            and a["host"] is None and a["worktree"] is None for a in found))

    def test_close_message_ambiguity_is_anchored_to_the_adjacent_note(self):
        notes = [note("2026-09-17T12:00:00Z", "done", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T12:00:01Z", "done", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T12:00:01Z", "resumed", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T12:00:02Z", "dropped", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T12:00:05Z", "started", "codex:s1", "CODEX_SESSION_ID")]
        found = lifecycle_associations(show(notes=notes)["task"])
        self.assertEqual([(a["action"], a["ambiguous"]) for a in found],
                         [("close", False), ("close", True), ("resume", False),
                          ("close", False), ("start", False)])

    def test_ambiguous_lifecycle_messages_are_stored_as_closes(self):
        for marker in ("started", "resumed", "parked (waiting on agent): next"):
            with self.subTest(marker=marker):
                found = lifecycle_associations(show(notes=[
                    note("2026-09-17T12:00:00Z", "done", "codex:s1", "CODEX_SESSION_ID"),
                    note("2026-09-17T12:00:00Z", marker, "codex:s1", "CODEX_SESSION_ID"),
                ])["task"])
                self.assertEqual((found[1]["action"], found[1]["ambiguous"]),
                                 ("close", True))

    def test_recurring_completion_and_drop_close(self):
        notes = [note("2026-09-17T10:00:00Z", "completed; next due 2026-10-17", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T10:00:01Z", "dropped", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T10:00:02Z", "parked (waiting on agent): continue", "codex:s1", "CODEX_SESSION_ID")]
        found = lifecycle_associations(show(notes=notes)["task"])
        self.assertEqual([a["action"] for a in found], ["close", "close", "park"])
        self.assertEqual((found[2]["waiting_on"], found[2]["reason"]), ("agent", None))

    def test_agy_stamps_join_on_their_prefixed_conversation(self):
        found = lifecycle_associations(show(notes=[
            note("2026-09-17T10:00:00Z", "started", "agy:c1", "ANTIGRAVITY_CONVERSATION_ID")])["task"])
        self.assertEqual([(a["action"], a["session_key"], a["harness_session_source"]) for a in found],
                         [("start", "agy:c1", "ANTIGRAVITY_CONVERSATION_ID")])
        for session in ("c1", "codex:c1"):
            with self.subTest(session=session):
                with self.assertRaisesRegex(ValueError, "disagrees"):
                    lifecycle_associations(show(notes=[
                        note("2026-09-17T10:00:00Z", "started", session, "ANTIGRAVITY_CONVERSATION_ID")])["task"])

    def test_stamps_are_validated(self):
        for item in (note("2026-09-17T10:00:00Z", "started", "sid:42", "CODEX_SESSION_ID"),
                     note("2026-09-17T10:00:00Z", "started", "codex:s1", "TASKS_SESSION"),
                     note("2026-09-17T10:00:00Z", "started", "claude-code:s1", "CODEX_SESSION_ID"),
                     note("not a time", "started", "codex:s1", "CODEX_SESSION_ID"),
                     {"at": "2026-09-17T10:00:00Z", "by": "w", "text": "started", "harness_session": "codex:s1"}):
            with self.subTest(note=item):
                with self.assertRaises(ValueError):
                    lifecycle_associations(show(notes=[item])["task"])


class OutcomeNotes(unittest.TestCase):
    def test_review_and_concerns_notes_become_typed_events(self):
        record, events, diagnostics = task_index_rows(show(notes=[
            note("2026-09-17T10:01:00Z",
                 "review: spec round 1 — verdict: revise; findings: P1 2; reviewer: codex/gpt-5.5"),
            note("2026-09-17T10:02:00Z", "concerns: demo-00000a defect — broke parsing"),
            note("2026-09-17T10:03:00Z", "review: spec round one — nonsense"),
            note("2026-09-17T10:04:00Z", "concerns: whatever"),
        ]), 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"], e["evidence_class"]) for e in events],
                         [("review", "revise", "claimed"), ("concerns", "defect", "claimed"),
                          ("note", "unrecognized_review", "claimed"),
                          ("note", "unrecognized_concerns", "claimed")])
        self.assertEqual(json.loads(events[0]["detail"])["findings"], {"P1": 2})
        self.assertEqual(json.loads(events[1]["detail"]), {"concerns": "demo-00000a", "kind": "defect"})
        self.assertEqual([d["kind"] for d in diagnostics], ["unrecognized_review", "unrecognized_concerns"])

    def test_review_regime_joins_without_extra_round(self):
        review = "review: impl round 2 — verdict: accept; findings: none; reviewer: codex/gpt-6.1-sol"
        companion = ("review regime: impl round 2 — stages: demo=experimental,ops=pre-release; "
                     "process: planned; rubric: early-1")
        verified = {"stages": {"demo": "experimental", "ops": "pre-release"},
                    "process": "planned", "rubric": "early-1"}
        cases = [
            ([], None, []),
            ([companion, companion], verified, []),
            ([companion.replace("impl round 2", "spec round 2")], None, ["orphan_review_regime"]),
            ([companion.replace("early-1", "early-0")], None, ["unrecognized_review_regime"]),
            ([companion, companion.replace("early-1", "early-0")], None, ["unrecognized_review_regime"]),
            ([companion, companion.replace("early-1", "early-2")], None, ["conflicting_review_regime"]),
            ([companion.replace("demo=experimental,ops=pre-release", "ops=pre-release,demo=experimental")],
             None, ["unrecognized_review_regime"]),
            ([companion.replace("ops=pre-release", "demo=experimental")], None, ["unrecognized_review_regime"]),
        ]
        for companions, expected, kinds in cases:
            with self.subTest(companions=companions):
                notes = [note("2026-11-30T14:20:00Z", text) for text in [review, *companions]]
                _, events, diagnostics = task_index_rows(show(notes=notes), 1, "/checkout")
                [event] = [event for event in events if event["kind"] == "review"]
                detail = json.loads(event["detail"])
                self.assertEqual(detail.get("regime"), expected)
                self.assertEqual(event["state"], "accept")
                self.assertEqual(detail["reviewer"], "codex/gpt-6.1-sol")
                self.assertEqual([diagnostic["kind"] for diagnostic in diagnostics], kinds)

    def test_curate_docs_notes_become_doc_review_events(self):
        _, events, diagnostics = task_index_rows(show(notes=[
            note("2026-10-24T13:45:54Z", "curate-docs: rubric v2; commit bfea33f0; covered: README.md; unresolved: 1"),
            note("2026-10-24T13:50:18Z", "curate-docs: resolution; README.md: fix -> demo-00000a (filed); "
                                         "decision: 1 awaiting the human"),
            note("2026-10-24T13:51:00Z", "curate-docs: demo-000001 at bfea33f0 confirms: README.md:3 is wrong"),
            note("2026-10-24T13:52:00Z", "curate-docs: resolution; README.md: fix"),
            note("2026-10-25T09:00:00Z", "curate-docs: ruling demo-000001 at bfea33f0; AGENTS.md: split it "
                                         "-> demo-00000b (filed); docs/a.md: keep it -> declined"),
        ]), 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"], e["evidence_class"]) for e in events],
                         [("doc_review", "review", "claimed"), ("doc_review", "resolution", "claimed"),
                          ("doc_review", "confirmation", "claimed"),
                          ("note", "unrecognized_doc_review", "claimed"),
                          ("doc_review", "ruling", "claimed")])
        self.assertEqual(json.loads(events[1]["detail"])["findings"],
                         [{"text": "README.md: fix", "owner": "demo-00000a", "action": "filed"}])
        self.assertEqual(json.loads(events[4]["detail"]), {
            "review": "demo-000001", "commit": "bfea33f0", "tasked": 1, "declined": 1, "answered": 0,
            "findings": [{"text": "AGENTS.md: split it", "owner": "demo-00000b", "action": "filed"}]})
        self.assertEqual(diagnostics, [{"kind": "unrecognized_doc_review", "source": "task:demo-000001:note:3"}])

    def test_tools_note_indexed_and_malformed_keeps_previous(self):
        _, events, diagnostics = task_index_rows(show(notes=[
            note("2026-11-26T10:00:00Z", "tools: rg, jq, rg", session="codex:t1", source="CODEX_THREAD_ID"),
            note("2026-11-26T10:05:00Z", "tools: jq;rm"),
            note("2026-11-26T10:10:00Z", "tools: none"),
            note("2026-11-26T10:15:00Z", "uses tools: jq"),
        ]), 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"], e["detail"], e["evidence_class"]) for e in events],
                         [("tools", "declared", '["jq", "rg"]', "claimed"),
                          ("tools", "tools_malformed", None, "claimed"),
                          ("tools", "declared", "[]", "claimed"),
                          ("note", None, None, "claimed")])
        self.assertEqual(events[0]["session_key"], "codex:t1")
        # The malformed note is its own event and diagnostic; the declaration before it is unchanged.
        self.assertEqual(diagnostics, [{"kind": "tools_malformed", "source": "task:demo-000001:note:1"}])
        self.assertEqual(join.EVIDENCE_VERSION, 14)

    def test_spec_plan_links_and_evidence_version_are_recorded(self):
        data = show()
        data["task"]["spec"] = "docs/specs/2026-09-28-x-design.md"
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual((record["spec"], record["plan"], record["evidence_version"]),
                         ("docs/specs/2026-09-28-x-design.md", None, join.EVIDENCE_VERSION))

    def test_close_events_carry_their_kind(self):
        _, events, _ = task_index_rows(show(notes=[
            note("2026-09-17T10:00:00Z", "started", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T11:00:00Z", "done", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T12:00:00Z", "dropped", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T13:00:00Z", "completed; next due 2026-10-17", "claude-code:s",
                 "CLAUDE_CODE_SESSION_ID"),
        ]), 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"]) for e in events],
                         [("start", None), ("close", "done"), ("close", "dropped"), ("close", "recurring")])

    def test_an_ambiguous_close_carries_no_kind(self):
        # A marker text right after a close, within a second, is probably its message.
        _, events, _ = task_index_rows(show(notes=[
            note("2026-09-17T11:00:00Z", "done", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-17T11:00:00.500Z", "done", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
        ]), 1, "/checkout")
        self.assertEqual([(e["kind"], e["state"], e["detail"]) for e in events],
                         [("close", "done", None), ("close", None, "ambiguous")])

    def test_records_the_defer_date_at_midnight_utc(self):
        data = show(status="todo", started=None)
        data["task"]["defer"] = "2026-10-24"
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual(record["defer_ms"], 1792800000000)

    def test_decayed_drops_and_confirmations_are_distinguished_from_deliberate_drops(self):
        receipt = "decayed: was todo; class default; lifetime 30d; last attention 2026-08-01"
        decayed_show = show(status="dropped", started=None, notes=[
            note("2026-08-01T10:00:00Z", "created"),
            note("2026-09-17T10:00:00Z", receipt, "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
        ])
        decayed_show["task"]["tags"] = ["decayed"]
        record, events, _ = task_index_rows(decayed_show, 1, "/checkout")
        self.assertTrue(record["decayed"])
        self.assertEqual([(e["kind"], e["state"]) for e in events], [("note", None), ("note", None)])
        self.assertTrue(normalize_task(decayed_show, {}, STORE)["decayed"])

        confirmed_show = show(status="dropped", started=None, notes=[
            note("2026-08-01T10:00:00Z", "created"),
            note("2026-09-17T10:00:00Z", receipt, "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
            note("2026-09-18T10:00:00Z", "decay confirmed", "claude-code:s", "CLAUDE_CODE_SESSION_ID"),
        ])
        record, events, _ = task_index_rows(confirmed_show, 1, "/checkout")
        self.assertFalse(record["decayed"])
        self.assertEqual([(e["kind"], e["state"]) for e in events],
                         [("note", None), ("note", None), ("close", "dropped")])
        self.assertFalse(normalize_task(confirmed_show, {}, STORE)["decayed"])

        # A `decayed` tag on any non-dropped status has no effect.
        for status in ("todo", "done"):
            tagged = show(status=status, started=None)
            tagged["task"]["tags"] = ["decayed"]
            rec, _, _ = task_index_rows(tagged, 1, "/checkout")
            self.assertFalse(rec["decayed"])
            self.assertFalse(normalize_task(tagged, {}, STORE)["decayed"])

        bad = show(status="dropped", started=None)
        bad["task"]["tags"] = "decayed"
        with self.assertRaises(ValueError):
            task_index_rows(bad, 1, "/checkout")
        with self.assertRaises(ValueError):
            normalize_task(bad, {}, STORE)

    def test_a_recurrence_records_its_cadence_last_completion_and_due_time(self):
        data = show(status="done")
        data["task"].update({"every": "14d", "last_done": "2026-10-08T17:20:00Z"})
        data["periodic"] = {"every": "14d", "last_done": "2026-10-08T17:20:00Z",
                            "due": "2026-10-22T17:20:00Z", "due_now": True}
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual((record["every"], record["last_done_ms"], record["due_ms"]),
                         ("14d", 1791480000000, 1792689600000))

    def test_a_recurrence_never_completed_has_a_cadence_and_no_due_time(self):
        data = show(status="todo", started=None)
        data["task"]["every"] = "1w"
        data["periodic"] = {"every": "1w", "due_now": False}
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual((record["every"], record["last_done_ms"], record["due_ms"]),
                         ("1w", None, None))

    def test_a_recurrence_given_its_cadence_once_done_is_due_now_with_no_due_time(self):
        # `tasks edit --every` on a done task: no last completion, so tasks counts it due now
        # and gives no due time; report recurrences lists it on that rule.
        data = show(status="done")
        data["task"]["every"] = "7d"
        data["periodic"] = {"every": "7d", "due_now": True}
        record, _, _ = task_index_rows(data, 1, "/checkout")
        self.assertEqual((record["status"], record["every"], record["last_done_ms"], record["due_ms"]),
                         ("done", "7d", None, None))
        for status, last_done in (("todo", None), ("done", "2026-10-08T17:20:00Z")):
            with self.subTest(status=status, last_done=last_done):
                other = show(status=status)
                other["task"]["every"] = "7d"
                other["periodic"] = {"every": "7d", "due_now": True}
                if last_done:
                    other["task"]["last_done"] = other["periodic"]["last_done"] = last_done
                with self.assertRaisesRegex(ValueError, "due now with no due time"):
                    task_index_rows(other, 1, "/checkout")

    def test_a_recurrence_needs_its_periodic_block_and_the_two_must_agree(self):
        data = show(status="done")
        data["task"].update({"every": "14d", "last_done": "2026-10-08T17:20:00Z"})
        with self.assertRaisesRegex(ValueError, "no periodic block"):
            task_index_rows(data, 1, "/checkout")
        data["periodic"] = {"every": "2w", "due": "2026-10-22T17:20:00Z"}
        with self.assertRaisesRegex(ValueError, "disagrees"):
            task_index_rows(data, 1, "/checkout")
        plain = show()
        plain["periodic"] = {"every": "14d", "due_now": False}
        with self.assertRaisesRegex(ValueError, "not recurring"):
            task_index_rows(plain, 1, "/checkout")


class NormalizeTaskTests(unittest.TestCase):
    def test_codex_qualified_note_joins_beside_its_sid_claim(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID")]
        task = normalize_task(show(notes=notes), claim("sid:4242"), STORE)
        self.assertEqual(task["session_key"], "codex:s1")
        self.assertEqual(task["harness_session_source"], "CODEX_SESSION_ID")
        self.assertEqual(task["claim"]["session"], "sid:4242")
        self.assertEqual((task["host"], task["worktree"]), ("host-a", "/checkout/.worktrees/example"))
        self.assertTrue(task["open"] and task["started"])
        self.assertIsNone(task["park"])
        self.assertEqual(task["diagnostics"], [])
        self.assertEqual(task["evidence"], ["claims:demo.toml:claims.demo-000001", "task:demo-000001:note:0"])

    def test_raw_claude_claim_joins_only_through_a_stamped_note(self):
        raw = "c0b50000-0000-4000-8000-000000000003"
        bare = normalize_task(show(), claim(raw), STORE)
        self.assertIsNone(bare["session_key"])
        self.assertEqual([d["kind"] for d in bare["diagnostics"]], ["missing_provenance"])
        stamped = normalize_task(
            show(notes=[note("2026-09-17T10:00:00Z", "started", f"claude-code:{raw}", "CLAUDE_CODE_SESSION_ID")]),
            claim(raw), STORE)
        self.assertEqual(stamped["session_key"], f"claude-code:{raw}")
        self.assertEqual(stamped["claim"]["session"], raw)
        self.assertEqual(stamped["diagnostics"], [])

    def test_historical_claude_park_normalizes_and_arbitrary_overrides_are_not_relabeled(self):
        historical = normalize_task(show(), park("claude:c0b50000", reason="review"), STORE)
        self.assertEqual(historical["session_key"], "claude-code:c0b50000")
        self.assertIsNone(historical["harness_session_source"])
        self.assertEqual(historical["park"]["waiting_on"], "user")
        self.assertEqual(historical["park"]["reason"], "review")
        self.assertEqual(historical["park"]["at"], 1789641000000)
        self.assertEqual(historical["park"]["session"], "claude:c0b50000")
        override = normalize_task(show(), claim("world-first-build"), STORE)
        self.assertIsNone(override["session_key"])
        self.assertEqual([d["kind"] for d in override["diagnostics"]], ["missing_provenance"])
        joined = normalize_task(
            show(notes=[note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID")]),
            claim("codex-material-265eb0"), STORE)
        self.assertEqual(joined["session_key"], "codex:s1")
        self.assertEqual(joined["claim"]["session"], "codex-material-265eb0")

    def test_conflicting_qualified_sources_stay_unknown(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "codex:b", "CODEX_SESSION_ID")]
        task = normalize_task(show(notes=notes), claim("codex:a"), STORE)
        self.assertIsNone(task["session_key"])
        self.assertIsNone(task["harness_session_source"])
        self.assertEqual(task["diagnostics"],
                         [{"kind": "session_conflict", "keys": ["codex:a", "codex:b"]}])
        agreeing = normalize_task(show(notes=notes), claim("codex:b"), STORE)
        self.assertEqual(agreeing["session_key"], "codex:b")
        self.assertEqual(agreeing["harness_session_source"], "CODEX_SESSION_ID")
        alone = normalize_task(show(), claim("codex:a"), STORE)
        self.assertEqual(alone["session_key"], "codex:a")
        self.assertIsNone(alone["harness_session_source"])

    def test_stale_stamp_never_names_the_current_session(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T11:00:00Z", "resumed")]
        task = normalize_task(show(notes=notes), claim("sid:7"), STORE)
        self.assertIsNone(task["session_key"])
        self.assertEqual([d["kind"] for d in task["diagnostics"]],
                         ["unstamped_transition", "missing_provenance"])
        parked = normalize_task(show(notes=notes + [
            note("2026-09-17T11:30:00Z", "parked (waiting on agent, session): Continue")]),
            park("sid:7", "agent", "session"), STORE)
        self.assertIsNone(parked["session_key"])
        override = normalize_task(show(notes=notes), claim("codex:s3"), STORE)
        self.assertEqual(override["session_key"], "codex:s3")
        self.assertIsNone(override["harness_session_source"])

    def test_outstanding_work_is_presently_owned(self):
        stamped = [note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID")]
        for status, store, expected in (("doing", {}, True), ("doing", claim("sid:1"), True),
                                        ("todo", {}, False), ("todo", claim("sid:1"), True),
                                        ("todo", park("sid:1"), True), ("blocked", {}, False),
                                        ("blocked", park("sid:1", "agent", "dependency"), True),
                                        ("shelved", {}, False), ("shelved", park("sid:1"), False),
                                        ("idea", {}, False), ("done", {}, False)):
            with self.subTest(status=status, store=store):
                task = normalize_task(show(status=status, notes=stamped), store, STORE)
                self.assertEqual(task["started"], expected)
                self.assertEqual(task["started_at"], 1789639200000)
        self.assertIsNone(normalize_task(show(started=None), {}, STORE)["started_at"])
        stopped = {"state": "done", "qualified": True, "terminal_evidence": True}
        reset = normalize_task(show(status="todo", notes=stamped), {}, STORE)
        self.assertIsNone(classify(reset, stopped, 3000))
        self.assertEqual(reset["diagnostics"], [])
        released = normalize_task(show(status="doing", notes=stamped), {}, STORE)
        self.assertEqual(classify(released, stopped, 3000), "stalled")

    def test_old_park_then_resume_follows_the_store(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T10:30:00Z", "parked (waiting on user, review): Inspect", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T11:00:00Z", "resumed", "codex:s2", "CODEX_SESSION_ID")]
        resumed = normalize_task(show(notes=notes), claim("sid:7"), STORE)
        self.assertIsNone(resumed["park"])
        self.assertEqual(resumed["session_key"], "codex:s2")
        self.assertEqual([a["action"] for a in resumed["associations"]], ["start", "park", "resume"])
        self.assertEqual(classify(resumed, {"state": "done", "qualified": True, "terminal_evidence": True}, 3000),
                         "stalled")
        still_parked = normalize_task(show(notes=notes[:2]), park("codex:s1", reason="review"), STORE)
        self.assertEqual(still_parked["park"]["next_step"], "Confirm the plan")
        self.assertEqual(classify(still_parked, {"state": "done", "qualified": True, "terminal_evidence": True}, 3000),
                         "user-wait")

    def test_gate_invalidation_is_the_last_claimed_gate(self):
        tree, other = "0" * 40, "1" * 40
        verified = show(notes=[
            note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
            note("2026-09-17T10:10:00Z", "gate: implementing .worktrees/example"),
            note("2026-09-17T11:00:00Z", f"gate: verified tree:{tree} — just gate, review clean")])
        task = normalize_task(verified, claim("sid:7"), STORE)
        self.assertEqual(task["gate"], {"state": "verified", "tree": tree, "at": 1789642800000,
                                        "evidence_class": "claimed", "source": "task:demo-000001:note:2"})
        self.assertEqual(task["evidence"][-1], "task:demo-000001:note:2")
        verified["task"]["notes"].append(note("2026-09-17T11:30:00Z", "gate: scoped — invalidated: spec changed"))
        reopened = normalize_task(verified, claim("sid:7"), STORE)
        self.assertEqual((reopened["gate"]["state"], reopened["gate"]["tree"]), ("scoped", None))
        verified["task"]["notes"].append(note(
            "2026-09-17T11:40:00Z", f"gate: implementing — reopened: commit abc landed tree:{other}, verified tree:{tree}"))
        reopened = normalize_task(verified, claim("sid:7"), STORE)
        self.assertEqual((reopened["gate"]["state"], reopened["gate"]["tree"]), ("implementing", None))
        verified["task"]["notes"].append(note("2026-09-17T11:50:00Z", "gate: closed — typo"))
        odd = normalize_task(verified, claim("sid:7"), STORE)
        self.assertEqual(odd["gate"]["state"], "implementing")
        self.assertEqual(odd["diagnostics"], [{"kind": "unrecognized_gate", "source": "task:demo-000001:note:5"}])
        self.assertIsNone(normalize_task(show(), claim("sid:7"), STORE)["gate"])
        self.assertIsNone(normalize_task(show(), claim("sid:7"), STORE)["next_step"])
        self.assertEqual(normalize_task(show(), park("sid:7", reason="review"), STORE)["next_step"], "Confirm the plan")

    def test_claude_subagent_notes_join_the_parent_session(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "claude-code:parent", "CLAUDE_CODE_SESSION_ID", by="main"),
                 note("2026-09-17T10:20:00Z", "parked (waiting on agent, session): Continue after review",
                      "claude-code:parent", "CLAUDE_CODE_SESSION_ID", by="subagent")]
        task = normalize_task(show(notes=notes), park("claude:parent", "agent", "session"), STORE)
        self.assertEqual(task["session_key"], "claude-code:parent")
        self.assertEqual({a["session_key"] for a in task["associations"]}, {"claude-code:parent"})
        self.assertIsNone(classify(task, {"state": "done", "qualified": True, "terminal_evidence": True}, 3000))
        # A second qualified session in the same checkout keeps its own key: nothing is
        # inferred from the shared worktree.
        other = show("demo-000002", notes=[note("2026-09-17T10:00:00Z", "started", "codex:s2", "CODEX_SESSION_ID")])
        neighbour = normalize_task(other, claim("sid:9", "demo-000002"), STORE)
        self.assertEqual(neighbour["worktree"], task["worktree"])
        self.assertEqual(neighbour["session_key"], "codex:s2")

    def test_released_claim_history_keeps_the_last_qualified_session(self):
        notes = [note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T10:30:00Z", "parked (waiting on agent, session): Continue", "codex:s1", "CODEX_SESSION_ID"),
                 note("2026-09-17T11:00:00Z", "resumed", "codex:s2", "CODEX_SESSION_ID")]
        task = normalize_task(show(notes=notes), {}, STORE)
        self.assertTrue(task["open"] and task["started"])
        self.assertIsNone(task["claim"])
        self.assertIsNone(task["park"])
        self.assertEqual(task["session_key"], "codex:s2")
        self.assertEqual((task["host"], task["worktree"]), (None, None))
        self.assertEqual(len(task["associations"]), 3)
        self.assertEqual(task["diagnostics"], [])
        self.assertEqual(classify(task, {"state": "done", "qualified": True, "terminal_evidence": True}, 3000),
                         "stalled")

    def test_missing_and_unstamped_transitions_stay_unknown(self):
        task = normalize_task(show(notes=[note("2026-09-17T10:00:00Z", "started")]), claim("sid:7"), STORE)
        self.assertIsNone(task["session_key"])
        self.assertEqual([d["kind"] for d in task["diagnostics"]],
                         ["unstamped_transition", "missing_provenance"])
        self.assertEqual(task["diagnostics"][0]["source"], "task:demo-000001:note:0")
        self.assertEqual(classify(task, {"state": "done", "qualified": task["session_key"] is not None,
                                         "terminal_evidence": True}, 3000), "unknown")
        closed = normalize_task(show(status="done"), {}, STORE)
        self.assertFalse(closed["open"])
        self.assertEqual(closed["diagnostics"], [])
        idle = normalize_task(show(status="todo", started=None), {}, STORE)
        self.assertTrue(idle["open"])
        self.assertFalse(idle["started"])

    def test_invalid_records_fail_early(self):
        for record, store in ((show(status="paused"), {}),
                              ({"task": {"id": "demo-000001"}}, {}),
                              (show(), {"claims": {"demo-000001": {"session": "sid:1"}}}),
                              (show(), {"parks": {"demo-000001": {**park("sid:1")["parks"]["demo-000001"], "waiting_on": "them"}}}),
                              (show(), {"locks": {}}),
                              (show(), {"claims": {"demo-000001": {**claim("sid:1")["claims"]["demo-000001"], "seen": "soon"}}})):
            with self.subTest(record=record, store=store):
                with self.assertRaises(ValueError):
                    normalize_task(record, store, STORE)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_load_store_reads_toml_without_mutation(self):
        path = self.root / "demo.toml"
        path.write_text('[claims.demo-000001]\nowner = "w"\nsession = "sid:1"\npid = 1\nhost = "h"\n'
                        'worktree = "/c"\nstarted = "2026-09-17T10:00:00Z"\nseen = "2026-09-17T10:00:00Z"\n\n'
                        '[parks.demo-000002]\nowner = "w"\nsession = "claude:x"\nhost = "h"\nworktree = "/c"\n'
                        'at = "2026-09-17T10:00:00Z"\nnext_step = "n"\nwaiting_on = "user"\nreason = "quiet"\n'
                        'needs = "idle"\nminutes = 15\ntitle = "t"\n')
        before = (path.stat().st_mtime_ns, path.read_bytes())
        store = load_store(path)
        self.assertEqual(sorted(store), ["claims", "parks"])
        self.assertEqual(store["claims"]["demo-000001"]["session"], "sid:1")
        self.assertEqual(store["parks"]["demo-000002"]["minutes"], 15)
        self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before)
        self.assertEqual(load_store(self.root / "missing.toml"), {})
        path.write_text("claims = [\n")
        with self.assertRaises(ValueError):
            load_store(path)
        path.write_text("[locks]\n")
        with self.assertRaises(ValueError):
            load_store(path)

    def test_store_path_follows_xdg_state_home(self):
        self.assertEqual(store_path("demo-000001", {"XDG_STATE_HOME": "/state", "HOME": "/home/u"}),
                         Path("/state/tasks/claims/demo.toml"))
        self.assertEqual(store_path("demo-000001", {"HOME": "/home/u"}),
                         Path("/home/u/.local/state/tasks/claims/demo.toml"))
        for task_id, env in (("demo-000001", {"XDG_STATE_HOME": "relative"}), ("demo", {"HOME": "/h"}),
                             ("demo-000001", {})):
            with self.subTest(task_id=task_id, env=env):
                with self.assertRaises(ValueError):
                    store_path(task_id, env)

    def test_read_task_runs_tasks_show_in_the_worktree(self):
        calls = []
        record = show(notes=[note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID")])
        path = self.root / "demo.toml"
        path.write_text('[claims.demo-000001]\nowner = "w"\nsession = "sid:1"\nhost = "h"\nworktree = "/c"\n'
                        'started = "2026-09-17T10:00:00Z"\nseen = "2026-09-17T10:00:00Z"\n')

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[:2] == ["tasks", "resolve"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                    {"input": "demo-000001", "kind": "id", "status": "resolved", "id": "demo-000001",
                     "prefix": "demo", "root": "/c"}], "warnings": []}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps(record), "")

        task = read_task("demo-000001", Path("/c"), path, run)
        self.assertEqual(calls[1][0], ["tasks", "-C", "/c", "show", "demo-000001"])
        self.assertEqual(calls[1][1], {"text": True, "capture_output": True, "timeout": 10, "env": os.environ})
        self.assertEqual(task["session_key"], "codex:s1")
        self.assertEqual(task["evidence"][0], f"claims:{path}:claims.demo-000001")

        def fail(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", '{"error": "not found"}')

        with self.assertRaises(names.NamesError):
            read_task("demo-000001", Path("/c"), path, fail)

    def test_an_alias_id_follows_to_its_canonical_task(self):
        SHOWN_DEMO_000001 = show()
        def run(argv, **kwargs):
            self.assertEqual(kwargs["env"], {})
            if argv[:2] == ["tasks", "resolve"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                    {"input": "old-000001", "kind": "id", "status": "resolved", "id": "demo-000001",
                     "prefix": "demo", "alias": "old", "root": "/d"}], "warnings": []}), "")
            self.assertEqual(argv[-1], "demo-000001")
            return subprocess.CompletedProcess(argv, 0, json.dumps(SHOWN_DEMO_000001), "")
        detail = join.read_task("old-000001", Path("/d"), self.root / "demo.toml", run=run, env={})
        self.assertEqual(detail["id"], "demo-000001")

    def test_show_answering_another_id_is_a_tasks_defect(self):
        SHOWN_OTHER = show(task_id="demo-000002")
        def run(argv, **kwargs):
            if argv[:2] == ["tasks", "resolve"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                    {"input": "demo-000001", "kind": "id", "status": "resolved", "id": "demo-000001",
                     "prefix": "demo", "root": "/d"}], "warnings": []}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps(SHOWN_OTHER), "")
        with self.assertRaisesRegex(ValueError, "tasks defect"):
            join.read_task("demo-000001", Path("/d"), self.root / "demo.toml", run=run, env={})

    def test_cli_join_prints_the_normalized_task(self):
        record = show(notes=[note("2026-09-17T10:00:00Z", "started", "codex:s1", "CODEX_SESSION_ID")])
        fixture = self.root / "show.json"
        fixture.write_text(json.dumps(record))
        stub = self.root / "bin" / "tasks"
        stub.parent.mkdir()
        stub.write_text(f'''#!/usr/bin/env python3
import json, sys
if sys.argv[1] == "resolve":
    task_id = sys.stdin.read().strip()
    print(json.dumps({{"results": [{{"input": task_id, "kind": "id", "status": "resolved",
        "id": "demo-000001", "prefix": "demo", "root": "/c"}}], "warnings": []}}))
else:
    assert sys.argv[-1] == "demo-000001"
    print(open({str(fixture)!r}).read())
''')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        store = self.root / "state" / "tasks" / "claims"
        store.mkdir(parents=True)
        (store / "demo.toml").write_text('[claims.demo-000001]\nowner = "w"\nsession = "sid:1"\nhost = "h"\n'
                                         'worktree = "/c"\nstarted = "2026-09-17T10:00:00Z"\nseen = "2026-09-17T10:00:00Z"\n')
        env = {**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}",
               "XDG_STATE_HOME": str(self.root / "state")}
        result = subprocess.run([sys.executable, "bin/obs", "join", "old-000001", "--worktree", "/c"],
                                cwd=Path(__file__).resolve().parents[2], env=env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(result.stdout)
        self.assertEqual(task["session_key"], "codex:s1")
        self.assertEqual(task["claim"]["session"], "sid:1")
        stub.write_text("#!/bin/sh\necho resolver-boom >&2\nexit 1\n")
        failed = subprocess.run([sys.executable, "bin/obs", "join", "old-000001", "--worktree", "/c"],
                                cwd=Path(__file__).resolve().parents[2], env=env,
                                text=True, capture_output=True)
        self.assertEqual((failed.returncode, failed.stdout), (1, ""))
        self.assertNotIn("Traceback", failed.stderr)
        self.assertIn("resolver-boom", json.loads(failed.stderr)["error"]["detail"])


from obs.work.join import parse_recipe, parse_run
from support import park_notes


class QuietEvidenceTests(unittest.TestCase):
    def events(self, *texts):
        notes = []
        for i, text in enumerate(texts):
            stamped = text.startswith("parked (")
            notes.append(note(f"2026-09-17T10:{i:02d}:00Z", text,
                              "codex:s1" if stamped else None,
                              "CODEX_SESSION_ID" if stamped else None))
        _, events, diagnostics = task_index_rows(show(notes=notes), 2000, "/checkout")
        return events, diagnostics

    def test_recipe_forms(self):
        self.assertEqual(parse_recipe("idle, 50 min"), {"needs": "idle", "minutes": 50})
        self.assertEqual(parse_recipe("headless"), {"needs": "headless"})
        self.assertEqual(parse_recipe("5 min"), {"minutes": 5})
        self.assertIsNone(parse_recipe("50 min, idle"))
        self.assertIsNone(parse_recipe("monitors off"))

    def test_quiet_park_keeps_its_recipe(self):
        events, diagnostics = self.events(
            "parked (waiting on user, quiet; idle, 40 min): run smoke (est 20) then; clips",
            "parked (waiting on user, quiet): no recipe",
            "parked (waiting on user, quiet; monitors off): odd")
        self.assertEqual(json.loads(events[0]["detail"]),
                         {"minutes": 40, "needs": "idle", "reason": "quiet", "waiting_on": "user"})
        self.assertEqual(json.loads(events[1]["detail"]), {"reason": "quiet", "waiting_on": "user"})
        self.assertEqual(json.loads(events[2]["detail"]),
                         {"reason": "quiet", "unrecognized_recipe": True, "waiting_on": "user"})
        self.assertEqual(diagnostics, [{"kind": "unrecognized_recipe",
                                        "source": "task:demo-000001:note:2"}])

    def test_typed_requirement_recipes(self):
        self.assertEqual(parse_recipe("idle, tty, 40 min"), {"needs": "headless", "minutes": 40})
        self.assertEqual(parse_recipe("idle, user-present, 50 min"), {"minutes": 50})
        self.assertEqual(parse_recipe("records-exclusive, 10 min"), {"minutes": 10})
        self.assertEqual(parse_recipe("idle, sessions-exited=claude-code,codex, stop:dropbox, host:all, 5 min"),
                         {"minutes": 5})
        self.assertEqual(parse_recipe("idle, tty"), {"needs": "headless"})
        for bad in ("idle, tty, 40 min, wayland", "idle, monitors-off, 40 min", "headless, tty, 5 min",
                    "idle, sessions-exited=, 5 min", "idle,, 5 min", ""):
            self.assertIsNone(parse_recipe(bad), bad)

    def test_pin_text_is_opaque_after_the_requirements(self):
        self.assertEqual(parse_recipe("idle, 35 min; pin main@e5feb249[src/(b).rs,src/a.rs]"),
                         {"needs": "idle", "minutes": 35})
        self.assertEqual(parse_recipe("pin main@e5feb249, decision 85f5a1c0"), {})
        self.assertEqual(parse_recipe("tty, 7 min; pin a@b; pin c"), {"minutes": 7})
        self.assertIsNone(parse_recipe("monitors off; pin main@e5feb249"))
        self.assertIsNone(parse_recipe("idle, 35 min; pin"))
        self.assertIsNone(parse_recipe("idle, 35 min; pin "))
        self.assertIsNone(parse_recipe("idle, 35 min;pin main@e5feb249"))
        self.assertIsNone(parse_recipe("unattended, 5 min"))

    def test_next_step_with_parenthetical_colon_does_not_swallow_recipe(self):
        events, diagnostics = self.events(
            "parked (waiting on user, quiet; idle, 40 min): verify (a): then (b): done",
            "parked (waiting on user, quiet; idle, 35 min; pin main@e5feb249[src/(b).rs]): "
            "verify (a): then (b): done")
        self.assertEqual(json.loads(events[0]["detail"]),
                         {"minutes": 40, "needs": "idle", "reason": "quiet", "waiting_on": "user"})
        self.assertEqual(json.loads(events[1]["detail"]),
                         {"minutes": 35, "needs": "idle", "reason": "quiet", "waiting_on": "user"})
        self.assertEqual(diagnostics, [])

    def test_decision_only_and_dependency_wait_park_notes_form_clean_park_events(self):
        for text, waiting_on, reason in (
                (park_notes.REVIEW_DECISION_ONLY, "user", "review"),
                (park_notes.DEPENDENCY_OPEN_DEPS, "agent", "dependency"),
                (park_notes.DEPENDENCY_ON_DECISION, "agent", "dependency"),
                (park_notes.DEPENDENCY_OPEN_DEPS_AND_ON_DECISION, "agent", "dependency"),
                (park_notes.DEPENDENCY_PIN_OPEN_DEPS_AND_ON_DECISION, "agent", "dependency")):
            with self.subTest(text=text):
                events, diagnostics = self.events(text)
                self.assertEqual(events[0]["kind"], "park")
                self.assertEqual(json.loads(events[0]["detail"]),
                                 {"waiting_on": waiting_on, "reason": reason})
                self.assertEqual(diagnostics, [])
                self.assertEqual(events[0]["session_key"], "codex:s1")
        for bad in ("open deps: ", "open deps: not-an-id", "on decision aa-faedb2:not-a-uuid"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_recipe(bad))

    def test_candidate_quiet_parks_keep_their_estimate(self):
        legacy = {"waiting_on": "user", "reason": "quiet"}
        for text, expected in (
                (park_notes.QUIET_DEFAULT, {"needs": "idle", "minutes": 30}),
                (park_notes.QUIET_IDLE_TTY, {"needs": "headless", "minutes": 40}),
                (park_notes.QUIET_RICH, {"minutes": 50}),
                (park_notes.QUIET_RECORDS, {"minutes": 10}),
                (park_notes.QUIET_WAYLAND, {"minutes": 15}),
                (park_notes.QUIET_UNATTENDED, {"minutes": 20}),
                (park_notes.QUIET_TTY_PRESENT_ALL, {"minutes": 25}),
                (park_notes.QUIET_PINNED_PAREN, {"needs": "idle", "minutes": 35}),
                (park_notes.QUIET_IDLE_SESSIONS_PINNED, {"minutes": 45})):
            with self.subTest(text=text):
                events, diagnostics = self.events(text)
                self.assertEqual((events[0]["kind"], json.loads(events[0]["detail"])),
                                 ("park", {**legacy, **expected}))
                self.assertEqual(diagnostics, [])
                self.assertEqual(events[0]["session_key"], "codex:s1")

    def test_candidate_pins_on_other_reasons_are_not_unrecognized(self):
        for text, waiting_on, reason in (
                (park_notes.REVIEW_PINNED_DECISION, "user", "review"),
                (park_notes.DEPENDENCY_TWO_PINS, "agent", "dependency")):
            with self.subTest(text=text):
                events, diagnostics = self.events(text)
                self.assertEqual(json.loads(events[0]["detail"]),
                                 {"waiting_on": waiting_on, "reason": reason})
                self.assertEqual(diagnostics, [])

    def test_pin_text_does_not_leak_into_the_next_step_or_event(self):
        events, _ = self.events(park_notes.QUIET_PINNED_PAREN)
        self.assertNotIn("src/a.rs", json.dumps(events))
        self.assertNotIn("e5feb249", json.dumps(events))

    def test_historical_notes_still_parse_beside_the_typed_ones(self):
        events, diagnostics = self.events(
            "parked (waiting on user, quiet; headless, 25 min): old",
            "parked (waiting on user, quiet; 5 min): old",
            "parked (waiting on user, quiet; idle): old",
            park_notes.QUIET_DEFAULT)
        self.assertEqual([json.loads(e["detail"]).get("needs") for e in events],
                         ["headless", None, "idle", "idle"])
        self.assertEqual([json.loads(e["detail"]).get("minutes") for e in events], [25, 5, None, 30])
        self.assertEqual(diagnostics, [])

    def test_run_note_forms(self):
        readme = "run: 69 min (est 40, idle); preflight 1, build 4, smoke 64; hung: tracy-csvexport export"
        self.assertEqual(parse_run(readme), {
            "actual_min": 69, "est_min": 40, "est_needs": "idle",
            "phases": [["preflight", 1], ["build", 4], ["smoke", 64]],
            "outcome": "hung", "cause": "tracy-csvexport export"})
        self.assertEqual(parse_run("run: 2.5 min (est 20); clips 2.5; passed")["phases"],
                         [["clips", 2.5]])
        self.assertIsNone(parse_run("run: 2.5 min (est 20); clips 2.5; passed")["cause"])
        self.assertEqual(parse_run("run: 1 min (est 90, headless); preflight 1; refused: GPU 35.5 %")
                         ["cause"], "GPU 35.5 %")
        for bad in ("run: 69 min (est idle, 40 min); smoke 64; hung",
                    "run: 69 min (est 40, idle); smoke; hung",
                    "run: 69 min (est 40, idle); smoke 64; crashed",
                    "run: about an hour"):
            self.assertIsNone(parse_run(bad), bad)

    def test_run_notes_become_claimed_run_events(self):
        events, diagnostics = self.events(
            "run: 69 min (est 40, idle); preflight 1, build 4, smoke 64; hung: trace export",
            "run: sometime (est 40)",
            "ordinary note")
        self.assertEqual((events[0]["kind"], events[0]["state"], events[0]["evidence_class"]),
                         ("run", "hung", "claimed"))
        self.assertEqual(json.loads(events[0]["detail"]), {
            "actual_min": 69, "cause": "trace export", "est_min": 40, "est_needs": "idle",
            "phases": [["preflight", 1], ["build", 4], ["smoke", 64]]})
        self.assertEqual((events[1]["kind"], events[1]["state"]), ("note", "unrecognized_run"))
        self.assertEqual((events[2]["kind"], events[2]["state"]), ("note", None))
        self.assertEqual(diagnostics, [{"kind": "unrecognized_run",
                                        "source": "task:demo-000001:note:1"}])

    def test_arm_override_and_document_closeout_notes_become_claimed_events(self):
        rev = "a" * 40
        events, diagnostics = self.events(
            "arm: flow-default — override: user approved closing outside flow",
            "arm: flow-default — override:   ",
            "arm: flow-trial-1 — unit demo-000001 — flow on",
            f"closeout: document docs/specs/demo.md — revision: {rev}",
            "closeout: document docs/specs/demo.md — revision: deadbeef",
            "closeout: summary of work")
        self.assertEqual((events[0]["kind"], events[0]["state"], events[0]["evidence_class"]),
                         ("arm_override", "flow-default", "claimed"))
        self.assertEqual(json.loads(events[0]["detail"]),
                         {"reason": "user approved closing outside flow", "trial": "flow-default"})
        self.assertEqual((events[1]["kind"], events[1]["state"]), ("note", "unrecognized_arm_override"))
        self.assertEqual((events[2]["kind"], events[2]["state"]), ("note", None))
        self.assertEqual((events[3]["kind"], events[3]["state"], events[3]["evidence_class"]),
                         ("closeout", "document", "claimed"))
        self.assertEqual(json.loads(events[3]["detail"]),
                         {"reference": "docs/specs/demo.md", "revision": rev})
        self.assertEqual((events[4]["kind"], events[4]["state"]), ("note", "unrecognized_closeout"))
        self.assertEqual((events[5]["kind"], events[5]["state"]), ("note", None))
        self.assertEqual(diagnostics, [
            {"kind": "unrecognized_arm_override", "source": "task:demo-000001:note:1"},
            {"kind": "unrecognized_closeout", "source": "task:demo-000001:note:4"},
        ])
        self.assertGreaterEqual(join.EVIDENCE_VERSION, 12)


if __name__ == "__main__":
    unittest.main()


class EligibilityProjectionTests(unittest.TestCase):
    def test_source_and_lane_are_preserved_and_validated(self):
        item = show()
        item['task'].update(source='obs:postmortem:demo-000002', lane=True)
        record, _, _ = task_index_rows(item, 1, '/checkout')
        self.assertEqual((record['source'], record['lane']),
                         ('obs:postmortem:demo-000002', True))
        for key, bad in [('source', 1), ('source', []), ('lane', 1), ('lane', 'false')]:
            with self.subTest(key=key, bad=bad):
                item = show()
                item['task'][key] = bad
                with self.assertRaises(ValueError):
                    task_index_rows(item, 1, '/checkout')
