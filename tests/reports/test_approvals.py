"""Repeat approvals per week and harness, and transcript approvals no typed decision records."""

from concurrent.futures import BrokenExecutor
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.index import db
from obs.reports import _approval_replies, approvals
from obs.work import decisions
from support.dashboard_fixtures import add_file, add_session

UTC = dt.timezone.utc
MINUTE = 60_000
DAY = 24 * 60 * MINUTE
START = int(dt.datetime(2026, 12, 14, tzinfo=UTC).timestamp() * 1000)     # a Monday
END = START + 14 * DAY


def stamp(at_ms):
    return dt.datetime.fromtimestamp(at_ms / 1000, UTC).isoformat().replace("+00:00", "Z")


def request(number, asked, answered=None, **fields):
    values = {"task": "demo-00000a", "kind": "approval", "asked_by": "codex:a", "design": False, "boundary": None,
              "outcome": "accept" if answered is not None else "pending", "answered_ms": answered,
              "answered_by": "codex:a" if answered is not None else None, "repeats": None}
    return decisions.Request(id=str(number), asked_ms=asked, **{**values, **fields})


def codex_turn(at_ms, text):
    return {"timestamp": stamp(at_ms), "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}


def codex_question(at_ms, title):
    return {"timestamp": stamp(at_ms), "type": "response_item",
            "payload": {"type": "function_call", "name": "request_user_input_async",
                        "arguments": json.dumps({"questions": [{"title": title}]})}}


def claude_turn(at_ms, text, **fields):
    return {"type": "user", "timestamp": stamp(at_ms), "message": {"role": "user", "content": text}, **fields}


def claude_answer(at_ms, question, answer):
    return {"type": "user", "timestamp": stamp(at_ms), "toolUseResult": {"answers": {question: answer}},
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "answered"}]}}


class ReportTests(unittest.TestCase):
    def report(self, requests, replies=(), sessions=()):
        return approvals.report(requests, list(replies), list(sessions), START, END, UTC)

    def row(self, payload, week, harness="codex"):
        return next(r for r in payload["weeks"] if (r["week"], r["harness"]) == (week, harness))

    def test_repeats_count_by_week_session_and_elapsed_time(self):
        payload = self.report([
            request(1, START, START + MINUTE),
            request(2, START + DAY, START + DAY + 10 * MINUTE, repeats="1"),
            request(3, START + 2 * DAY, START + 2 * DAY + 30 * MINUTE, repeats="1", boundary="spend"),
            request(4, START + 8 * DAY, repeats="1", asked_by="codex:b"),
            request(5, START, START, design=True), request(6, START, START, outcome="withdraw"),
            request(7, START, kind="question"), request(8, START - 1, repeats="1"), request(9, END, repeats="1")])
        first, second, total = (self.row(payload, week) for week in ("2026-12-14", "2026-12-21", "all"))
        self.assertEqual({key: first[key] for key in ("requests", "repeats", "boundary_named", "repeat_sessions",
                                                      "most_in_session", "design_reviews", "withdrawn")},
                         {"requests": 3, "repeats": 2, "boundary_named": 1, "repeat_sessions": 1,
                          "most_in_session": 2, "design_reviews": 1, "withdrawn": 1})
        self.assertEqual((first["elapsed_median_min"], first["elapsed_total_min"]), (20.0, 40.0))
        self.assertEqual((second["repeats"], second["elapsed_median_min"]), (1, None))
        self.assertEqual((total["repeats"], total["repeat_sessions"], total["most_in_session"]), (3, 2, 2))
        self.assertEqual([r["decision"] for r in payload["repeats"]], ["2", "3", "4"])

    def test_a_repeat_names_the_task_of_the_request_it_follows(self):
        payload = self.report([request(1, START - DAY, START - DAY, task="demo-0000ff"), request(2, START, repeats="1")])
        (repeat,) = payload["repeats"]
        self.assertEqual((repeat["task"], repeat["follows"], repeat["follows_task"]), ("demo-00000a", "1", "demo-0000ff"))

    def test_the_baseline_is_every_typed_request_before_the_rules_changed(self):
        change = int(dt.datetime.fromisoformat(approvals.CHANGES[0][0]).timestamp() * 1000)
        early = [request(1, START - 30 * DAY, START - 30 * DAY), request(2, START - 29 * DAY, repeats="1"),
                 request(3, START, asked_by="agy:a"), request(4, change - 1, repeats="1"), request(5, change, repeats="1"),
                 request(6, START, kind="question")]
        later = approvals.report(early, [], [], change, change + DAY, UTC)
        self.assertEqual([(r["week"], r["harness"], r["requests"], r["repeats"], r["sessions"], r["replies"],
                           r["unrecorded"]) for r in later["baseline"]],
                         [("before 12-27", "agy", 1, 0, None, None, None), ("before 12-27", "codex", 3, 2, None, None, None)])
        self.assertEqual([r["requests"] for r in later["weeks"] if r["week"] == "all"], [1])

    def test_a_transcript_approval_is_recorded_only_by_its_own_session_nearby(self):
        def reply(session, at_ms):
            return _approval_replies.Reply(session, at_ms, "reply", "/t/x.jsonl", 7)
        asked, answered = START + DAY, START + DAY + 5 * 60 * MINUTE
        typed = [request(1, asked, answered, answered_by="codex:b"),
                 request(2, START + 3 * DAY, kind="question", asked_by="codex:q")]
        near = [reply("codex:a", asked), reply("codex:b", answered - 30 * MINUTE)]
        far = [reply("codex:a", answered), reply("codex:b", answered - 31 * MINUTE), reply("codex:c", asked)]
        payload = self.report(typed, [*near, *far, reply("codex:q", START + 3 * DAY)])
        self.assertEqual([r["session"] for r in payload["unrecorded"]], [r.session for r in far])
        self.assertEqual(payload["unrecorded"][0]["ref"], "file:/t/x.jsonl#L7")
        self.assertEqual((self.row(payload, "all")["replies"], self.row(payload, "all")["unrecorded"]), (6, 3))

    def test_harnesses_whose_transcripts_are_not_read_show_unknown_not_zero(self):
        row = self.row(self.report([request(1, START, asked_by="agy:a")]), "all", "agy")
        self.assertEqual((row["requests"], row["sessions"], row["replies"], row["unrecorded"]), (1, None, None, None))

    def test_sessions_count_in_the_week_they_started(self):
        sessions = [{"harness": "codex", "start_ms": at, "end_ms": END} for at in (START - 1, START, START + 7 * DAY)]
        payload = self.report([], sessions=sessions)
        self.assertEqual([(r["week"], r["sessions"]) for r in payload["weeks"]],
                         [("2026-12-14", 1), ("2026-12-21", 1), ("all", 2)])

    def test_instruction_changes_stay_marked_after_their_week(self):
        self.assertEqual(approvals.report([], [], [], START, START + 7 * DAY, UTC)["changes"], [])
        later = approvals.report([], [], [], END + 6 * DAY, END + 7 * DAY, UTC)["changes"]
        self.assertEqual([stamp(change["at_ms"])[:10] for change in later], ["2026-12-27", "2026-12-29"])


class ScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.conn = db.open_index(self.dir / "state")
        self.addCleanup(self.conn.close)
        self.files = 0

    def session(self, harness, sid, *records, tail="", **fields):
        self.files += 1
        path = self.dir / f"{self.files}.jsonl"
        path.write_text("".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records) + tail)
        add_file(self.conn, self.files, harness, path=str(path))
        add_session(self.conn, self.files, harness, sid, "demo", START, END, **fields)
        return path

    def scan(self):
        replies, sessions, missing = _approval_replies.scan(self.conn, START, END)
        return [(r.session, r.at_ms - START, r.form, r.line) for r in replies], len(sessions), missing

    def test_reads_typed_replies_and_question_tools_of_both_harnesses(self):
        self.session("codex", "a", codex_turn(START, "Let's take demo-00000a"), codex_turn(START + 1, "Approve."),
                     codex_question(START + 2, "Which colour?"), codex_question(START + 3, "Approve the push?"),
                     codex_turn(START + 4, "push it"), codex_question(START + 5, "Authorize the run?"),
                     codex_turn(START + 6, "Approved"))
        self.session("claude-code", "b", claude_turn(START + 10, "yes, approved"),
                     claude_answer(START + 11, "Approve the plan?", "Yes"),
                     claude_answer(START + 12, "Which colour?", "Blue"), claude_turn(START + 13, "proceed"))
        found, sessions, missing = self.scan()
        self.assertEqual(found, [("codex:a", 1, "reply", 2), ("codex:a", 3, "question", 4), ("codex:a", 6, "reply", 7),
                                 ("claude-code:b", 10, "reply", 1), ("claude-code:b", 11, "question", 2)])
        self.assertEqual((sessions, missing), (2, 0))

    def test_only_interactive_root_sessions_in_the_window_are_read(self):
        approve = claude_turn(START + 1, "Approve")
        self.session("claude-code", "child", approve, subagent=1, parent="root")
        self.session("claude-code", "headless", approve, interactive=0)
        self.session("claude-code", "old-copy", approve, superseded_by="new")
        self.session("agy", "other", approve)
        self.session("claude-code", "early", claude_turn(START - 1, "Approve"), claude_turn(END, "Approve"))
        self.assertEqual(self.scan(), ([], 1, 0))

    def test_a_copied_transcript_counts_once_and_bad_files_are_reported(self):
        for sid in ("first", "resumed"):
            self.session("claude-code", sid, claude_turn(START + 1, "Approve"), tail='{"type":"user","mess')
        self.session("codex", "gone").unlink()
        found, _, missing = self.scan()
        self.assertEqual((len(found), missing), (1, 1))

    def test_a_codex_question_joins_only_the_next_typed_turn(self):
        self.session("codex", "a", codex_question(START + 1, "Approve the run?"), codex_turn(START + 2, "fix it first"),
                     codex_turn(START + 3, "Approved"), codex_question(START + 4, "Approve the run?"),
                     codex_turn(START + 5, "<environment_context>"), codex_turn(START + 6, "Approved"))
        self.assertEqual([(at_ms, form) for _, at_ms, form, _ in self.scan()[0]],
                         [(1, "question"), (3, "reply"), (6, "reply")])

    def test_a_record_of_unexpected_shape_makes_its_file_unreadable(self):
        good, text = claude_turn(START + 1, "Approve"), {"content": [{"type": "text", "text": 5}]}
        self.session("claude-code", "good", good)
        for number, bad in enumerate(({**good, "message": "Approve"}, [good], {**good, "message": text},
                                      {**good, "timestamp": "never"}, {k: v for k, v in good.items() if k != "timestamp"})):
            self.session("claude-code", f"bad-{number}", bad)
        found, _, missing = self.scan()
        self.assertEqual((found, missing), ([("claude-code:good", 1, "reply", 1)], 5))

    def test_injected_records_are_not_the_users(self):
        self.session("claude-code", "a", *(claude_turn(START + n, "Approve", **{flag: True}) for n, flag in
                                           enumerate(("isMeta", "isSidechain", "isCompactSummary"))))
        self.assertEqual(self.scan()[0], [])


class WordingTests(unittest.TestCase):
    def test_what_reads_as_an_approval(self):
        long = "x" * 101
        for text in ("Approve", "approved.", "Yes, I approve.", "ok - authorized", "Approval granted",
                     f"<pasted_content>{long}</pasted_content>\n\nKeith: approved"):
            self.assertTrue(_approval_replies.approves(text), text)
        for text in ("", "yes", "proceed", "not approved", "Please approve", f"Approve {long}", "approvals dashboard",
                     f"<system-reminder>{long}\nApprove", f"# AGENTS.md {long}\nApprove"):
            self.assertFalse(_approval_replies.approves(text), text)


class CollectTests(unittest.TestCase):
    def test_joins_records_and_transcripts_with_their_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            db.open_index(Path(temp)).close()
            asked = request(1, START, START + MINUTE)
            with patch.object(decisions, "read", return_value=(
                    [asked], {"demo-00000a": decisions._Task(None, None, False)}, {"projects": 1, "unreadable": []})):
                payload = approvals.collect(Path(temp), {}, START, END, UTC)
        self.assertEqual((payload["status"], payload["weeks"][0]["requests"]), ("ok", 1))
        self.assertEqual(payload["coverage"], {"projects": 1, "unreadable": [], "transcripts_unreadable": 0,
                                               "typed_only": ["agy", "pi"], "typed_from_ms": START})

    def test_a_missing_index_or_tracker_is_unreadable_not_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(decisions, "read", return_value=([], {}, {"projects": 1, "unreadable": []})):
                self.assertEqual(approvals.collect(Path(temp), {}, START, END, UTC)["status"], "unreadable")
            payload = approvals.collect(Path(temp), {"PATH": temp}, START, END, UTC)
            self.assertEqual(payload["status"], "unreadable")
            self.assertIn("tasks", payload["reason"])

    def test_no_readable_project_or_a_killed_worker_is_unreadable_not_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            db.open_index(Path(temp)).close()
            with patch.object(decisions, "read", return_value=([], {}, {"projects": 0, "unreadable": ["demo"]})):
                payload = approvals.collect(Path(temp), {}, START, END, UTC)
            self.assertEqual((payload["status"], "demo" in payload["reason"]), ("unreadable", True))
            with patch.object(decisions, "read", return_value=([], {}, {"projects": 1, "unreadable": []})), \
                    patch.object(_approval_replies, "scan", side_effect=BrokenExecutor("killed")):
                self.assertEqual(approvals.collect(Path(temp), {}, START, END, UTC)["status"], "unreadable")


if __name__ == "__main__":
    unittest.main()
