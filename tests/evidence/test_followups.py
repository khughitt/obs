import json
import os
import tempfile
import unittest
from pathlib import Path

from obs.evidence import followups
from obs.index import db
from obs.work import names
from support.dashboard_fixtures import _insert


class Mentions(unittest.TestCase):
    def test_mentions_across_fields_without_self(self):
        task = {"id": "relay-ba3153", "title": "Darwin probe unit tests fail", "source": "relay-6e9410",
                "body": "See relay-6e9410 and ops-998bbb.", "notes": [{"text": "relay-ba3153 itself"}]}
        self.assertEqual(followups.mentions(task),
                         [("relay-6e9410", "body"), ("ops-998bbb", "body"), ("relay-6e9410", "source")])

    def test_followups_scan_long_title_and_tldr(self):
        task = {"id": "a-000009", "title": "Short", "long_title": "Follow up a-000001",
                "tldr": "after a-000002", "body": ""}
        self.assertEqual(followups.mentions(task), [("a-000001", "long_title"), ("a-000002", "tldr")])

    def test_only_the_first_three_notes_are_read(self):
        task = {"id": "a-000009", "title": "t",
                "notes": [{"text": "x"}, {"text": "y"}, {"text": "a-000001"}, {"text": "a-000002"}]}
        self.assertEqual(followups.mentions(task), [("a-000001", "notes")])


class Judgments(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def test_judgments_are_mapped_in_the_loader_and_later_rows_win(self):
        rows = [{"followup": "old-000002", "concerned": "old-000001", "kind": "none",
                 "rubric": followups.RUBRIC, "judge": "j"},
                {"followup": "new-000002", "concerned": "new-000001", "kind": "defect",
                 "rubric": followups.RUBRIC, "judge": "j"}]
        path = self.state / followups.FILE
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        before = path.read_bytes()
        canonical = lambda ids: {item: item.replace("old-", "new-") for item in ids}
        loaded = followups.load_judgments(self.state, canonical)
        self.assertEqual([(r["followup"], r["concerned"], r["kind"]) for r in loaded],
                         [("new-000002", "new-000001", "none"),
                          ("new-000002", "new-000001", "defect")])
        self.assertEqual(path.read_bytes(), before)

    def test_append_validates_and_is_private(self):
        good = {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
                "rubric": followups.RUBRIC, "judge": "claude-code/claude-opus-5-5"}
        followups.append_judgments(self.state, [good])
        path = self.state / "followup-judgments.jsonl"
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(followups.load_judgments(self.state, names.IDENTITY), [good])
        with self.assertRaises(ValueError):
            followups.append_judgments(self.state, [good, {**good, "kind": "bug"}])
        self.assertEqual(len(followups.load_judgments(self.state, names.IDENTITY)), 1)

    def test_a_judgment_under_an_older_rubric_loads_but_cannot_be_appended(self):
        self.assertEqual(followups.RUBRIC, "followup-rubric-v2")
        old = {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
               "rubric": "followup-rubric-v1", "judge": "j"}
        (self.state / "followup-judgments.jsonl").write_text(json.dumps(old) + "\n")
        self.assertEqual(followups.load_judgments(self.state, names.IDENTITY), [old])
        with self.assertRaises(ValueError):
            followups.append_judgments(self.state, [old])

    def test_a_torn_file_refuses_the_append_and_keeps_its_bytes(self):
        good = {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
                "rubric": followups.RUBRIC, "judge": "j"}
        path = self.state / "followup-judgments.jsonl"
        torn = (json.dumps(good) + "\n" + '{"followup": "a-00').encode()
        path.write_bytes(torn)
        with self.assertRaisesRegex(ValueError, f"{path}:2: last line is torn"):
            followups.append_judgments(self.state, [good])
        self.assertEqual(path.read_bytes(), torn)

    def test_loading_a_torn_file_names_the_file_and_line(self):
        good = {"followup": "a-000002", "concerned": "a-000001", "kind": "defect",
                "rubric": followups.RUBRIC, "judge": "j"}
        path = self.state / "followup-judgments.jsonl"
        path.write_text(json.dumps(good) + "\n" + '{"followup": "a-00')
        with self.assertRaisesRegex(ValueError, f"{path}:2"):
            followups.load_judgments(self.state, names.IDENTITY)
        path.write_text(json.dumps(good) + "\n" + json.dumps({**good, "kind": "bug"}) + "\n")
        with self.assertRaisesRegex(ValueError, f"{path}:2"):
            followups.load_judgments(self.state, names.IDENTITY)

    def test_no_file_is_no_judgments(self):
        self.assertEqual(followups.load_judgments(self.state / "absent", names.IDENTITY), [])

    def test_export_reads_through_show(self):
        texts = {"a-000002": {"title": "Fix x", "body": "b", "notes": [{"text": "n1"}]},
                 "a-000001": {"title": "Build x", "body": "c", "notes": [{"text": "not for the judge"}]}}
        rows = followups.export([{"followup": "a-000002", "concerned": "a-000001"}], texts.__getitem__)
        self.assertEqual(rows[0]["followup_text"], {"title": "Fix x", "body": "b", "notes": ["n1"]})
        # The judge reads notes only from the follow-up task.
        self.assertEqual(rows[0]["concerned_text"], {"title": "Build x", "body": "c"})

    def test_export_carries_long_title_and_tldr_when_present(self):
        texts = {"a-000002": {"title": "Fix", "long_title": "Fix the x loader", "tldr": "x reads once",
                              "body": "b"},
                 "a-000001": {"title": "Build x", "body": "c"}}
        rows = followups.export([{"followup": "a-000002", "concerned": "a-000001"}], texts.__getitem__)
        self.assertEqual(rows[0]["followup_text"], {"title": "Fix", "long_title": "Fix the x loader",
                                                    "tldr": "x reads once", "body": "b", "notes": []})
        self.assertEqual(rows[0]["concerned_text"], {"title": "Build x", "body": "c"})


class Candidates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)
        for task, created in (("a-000001", 1000), ("a-000002", 7000), ("a-000003", 500),
                              ("a-000004", 8000), ("a-000005", 9000)):
            _insert(self.conn, "task_records", project="a", task_id=task, status="todo", title="t",
                    created_ms=created, child_count=0, indexed_at_ms=0)
        _insert(self.conn, "outcome_tasks", task_id="a-000001", first_close_ms=6000, window_complete=1,
                reopens=0, reopens_excluded=0, dispositions=None, authorship="{}")
        for task in ("a-000002", "a-000003", "a-000004", "a-000005"):
            _insert(self.conn, "task_mentions", task_id=task, mentioned="a-000001", field="body")
        _insert(self.conn, "task_mentions", task_id="a-000002", mentioned="a-000001", field="source")
        # a-000004 carries a recorded concerns: note for the pair
        _insert(self.conn, "outcome_links", followup="a-000004", concerned="a-000001", kind="defect",
                evidence="claimed", conflict=0)

    def test_later_mentions_not_recorded_and_not_judged_under_this_rubric(self):
        judged = [{"followup": "a-000005", "concerned": "a-000001", "kind": "none",
                   "rubric": followups.RUBRIC, "judge": "j"}]
        # a-000003 was created before the close: a finding before close is no follow-up
        self.assertEqual(followups.candidates(self.conn, judged),
                         [{"followup": "a-000002", "concerned": "a-000001"}])
        older = [{**judged[0], "rubric": "followup-rubric-v1"}]
        self.assertEqual([pair["followup"] for pair in followups.candidates(self.conn, older)],
                         ["a-000002", "a-000005"])
