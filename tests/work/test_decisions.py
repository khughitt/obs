"""Typed approval requests read from record files, and the ones that ask again."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.work import decisions, task_records


def entry_id(number):
    return f"{number:08x}-0000-4000-8000-000000000000"


def decision(number, at, text="Approve the run?", kind="approval", path="demo/docs/notes/request.md",
             session="codex:asker"):
    return entry_id(number) + " " + json.dumps(
        {"type": "decision", "at": at, "by": "main", "subject": {"path": path, "sha256": "0"},
         "data": {"kind": kind, "origin": "workflow", "text": text},
         "provenance": {"harness_session": session}}, separators=(",", ":"))


def resolution(number, of, at, outcome="accept", session="codex:asker"):
    return entry_id(number) + " " + json.dumps(
        {"type": "resolution", "at": at, "by": "main", "subject": {"entry": entry_id(of)},
         "data": {"outcome": outcome, "text": "Approve."},
         "provenance": {"harness_session": session}}, separators=(",", ":"))


def at(hour, minute=0):
    return f"2026-12-28T{hour:02}:{minute:02}:00Z"


class DecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = {}
        self.project("demo")

    def project(self, prefix):
        (self.root / prefix / "tasks").mkdir(parents=True)
        self.projects[prefix] = {"prefix": prefix, "records": str(self.root / prefix), "kind": "detached"}

    def record(self, task, *entries, source=None, closed=None, status="todo"):
        header = ["---", "format: 3", f"id: {task}", f"status: {status}"]
        header += [f"closed: {closed}"] if closed else []
        header += [f"source: {source}"] if source else []
        path = self.root / task.rsplit("-", 1)[0] / "tasks" / f"{task}.md"
        path.write_text("\n".join([*header, "---", "", "Body.", "", "## Entries", "", *entries, ""]))

    def read(self):
        with patch.object(task_records, "projects", return_value=self.projects):
            requests, tasks, coverage = decisions.read({})
        decisions.mark_repeats(requests, tasks)
        return requests, coverage

    def repeats(self):
        return [request.id for request in self.read()[0] if request.repeats]

    def test_reads_times_sessions_outcome_and_boundary(self):
        self.record("demo-00000a",
                    decision(1, at(1), text="Approve?\nNew boundary: Data - a new cohort", session="codex:a"),
                    resolution(2, 1, at(1, 30), session="claude-code:b"))
        (request,), coverage = self.read()
        self.assertEqual((request.answered_ms - request.asked_ms, request.outcome), (30 * 60_000, "accept"))
        self.assertEqual((request.harness, request.asked_by, request.answered_by), ("codex", "codex:a", "claude-code:b"))
        self.assertEqual((request.boundary, request.design), ("data", False))
        self.assertEqual(coverage, {"projects": 1, "unreadable": []})

    def test_tasks_filed_from_one_source_are_one_piece_of_work(self):
        # The case that hid repeats: a fresh approval-only task per attempt.
        self.record("demo-00000a", decision(1, at(1)), resolution(2, 1, at(2)), source="demo-0000ff")
        self.record("demo-00000b", decision(3, at(3)), resolution(4, 3, at(4)), source="demo-0000ff")
        self.record("demo-0000ff", decision(5, at(5)))
        self.record("demo-00000c", decision(6, at(6)))
        self.assertEqual(self.repeats(), [entry_id(3), entry_id(5)])

    def test_only_an_accepted_answer_given_before_the_ask_stands(self):
        self.record("demo-00000a", decision(1, at(1)), resolution(2, 1, at(4)), decision(3, at(3)))
        self.record("demo-00000b", decision(5, at(1)), resolution(6, 5, at(2)),
                    decision(7, at(3)), resolution(8, 7, at(4), "decline"), decision(9, at(5)))
        self.assertEqual(self.repeats(), [entry_id(7)])

    def test_design_reviews_and_withdrawn_requests_neither_repeat_nor_stand(self):
        self.record("demo-00000a", decision(1, at(1), path="demo/docs/specs/x.md"), resolution(2, 1, at(2)),
                    decision(3, at(3)), resolution(4, 3, at(4), "withdraw"),
                    decision(5, at(5)), resolution(6, 5, at(6)),
                    decision(7, at(7), path="demo/docs/plans/x.md"),
                    decision(8, at(8)), resolution(9, 8, at(9), "withdraw"),
                    decision(10, at(10), kind="question"))
        self.assertEqual(self.repeats(), [])

    def test_a_closed_source_ends_other_tasks_approvals_only(self):
        accepted = decision(1, at(1)), resolution(2, 1, at(2))
        self.record("demo-0000ff", *accepted, closed=at(3), status="done")
        self.record("demo-00000a", decision(3, at(2, 30)), resolution(4, 3, at(2, 40)),
                    decision(5, at(4)), source="demo-0000ff")
        self.record("demo-00000b", decision(6, at(5)), source="demo-0000ff")
        self.assertEqual(self.repeats(), [entry_id(3), entry_id(5)])

    def test_a_dropped_tasks_approval_does_not_stand_for_others(self):
        self.record("demo-00000a", decision(1, at(1)), resolution(2, 1, at(2)), source="demo-0000ff",
                    status="dropped")
        self.record("demo-00000b", decision(3, at(3)), source="demo-0000ff")
        self.assertEqual(self.repeats(), [])

    def test_a_later_drop_leaves_an_earlier_repeat(self):
        self.record("demo-00000a", decision(1, at(1)), resolution(2, 1, at(2)), source="demo-0000ff",
                    status="dropped", closed=at(4))
        self.record("demo-00000b", decision(3, at(3)), decision(4, at(5)), source="demo-0000ff")
        self.assertEqual(self.repeats(), [entry_id(3)])

    def test_related_tasks_in_other_projects_count_and_end_like_its_own(self):
        self.project("next")
        self.record("next-0000ff", decision(1, at(1)), resolution(2, 1, at(2)), closed=at(4), status="done")
        self.record("demo-00000a", decision(3, at(3)), decision(4, at(5)), source="next-0000ff")
        self.assertEqual(self.repeats(), [entry_id(3)])

    def test_a_moved_tasks_old_copy_does_not_count_twice(self):
        self.project("next")
        self.record("next-00000a", decision(1, at(1)), resolution(2, 1, at(2)))
        self.record("demo-00000a", decision(1, at(1)), status="moved")
        requests, _ = self.read()
        self.assertEqual([(r.task, r.outcome) for r in requests], [("next-00000a", "accept")])

    def test_an_unreadable_record_or_project_is_named(self):
        self.record("demo-00000a", entry_id(1) + ' {"type":"decision","at":"never"}')
        self.projects["gone"] = {"prefix": "gone", "records": str(self.root / "gone"), "kind": None}
        self.record("demo-00000b", decision(2, at(1)))
        requests, coverage = self.read()
        self.assertEqual([r.task for r in requests], ["demo-00000b"])
        self.assertEqual(coverage["unreadable"], ["demo-00000a", "gone"])

    def test_a_directory_that_cannot_be_listed_is_not_an_empty_project(self):
        self.project("shut")
        (self.root / "shut" / "tasks").chmod(0)
        self.addCleanup((self.root / "shut" / "tasks").chmod, 0o700)
        self.assertEqual(self.read()[1], {"projects": 1, "unreadable": ["shut"]})


if __name__ == "__main__":
    unittest.main()
