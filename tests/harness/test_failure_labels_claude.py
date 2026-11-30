"""Claude failure labels from native records, through the pinned decoder into the index."""
import json
from pathlib import Path
import tempfile
import unittest

from obs.evidence import failures
from obs.harness import index
from obs.index import db
from harness import test_additional_mapping as additional
from support.harness_metadata import DECLARATIONS
from support.index_samples import index_sample

USAGE = {"input_tokens": 1, "output_tokens": 1}


class ClaudeFailureLabels(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "session.jsonl"
        self.conn = db.open_index(self.dir / "state")
        self.addCleanup(self.conn.close)
        self.now = 0

    def use(self, call_id, tool, arguments, cwd="/checkout"):
        return {"type": "assistant", "timestamp": "2026-11-24T10:00:05.000Z", "sessionId": "s1", "cwd": cwd,
                "requestId": "req_" + call_id, "message": {"id": "m_" + call_id, "role": "assistant", "model": "m",
                "usage": USAGE, "content": [{"type": "tool_use", "id": call_id, "name": tool, "input": arguments}]}}

    def result(self, call_id, text, error=False, meta=None):
        return {"type": "user", "timestamp": "2026-11-24T10:00:07.000Z", "sessionId": "s1", "cwd": "/checkout",
                **({} if meta is None else {"toolUseResult": meta}),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                                                         "content": text, "is_error": error}]}}

    def index(self, *records):
        with open(self.path, "a") as handle:
            handle.writelines(json.dumps(record) + "\n" for record in records)
        self.now += 1
        index_sample(self.conn, self.path, self.now)

    def call(self, call_id):
        columns = ("is_error", *failures.CALL_COLUMNS)
        row = self.conn.execute(f"SELECT {', '.join(columns)} FROM tool_calls WHERE call_id = ?",
                                (call_id,)).fetchone()
        return dict(zip(columns, row, strict=True))

    def labels(self, call_id):
        row = self.call(call_id)
        return row["failure_mode"], row["failure_kind"], row["failure_basis"]

    def test_bash_no_match_exact_exit_body_and_long_diagnostic(self):
        self.index(self.use("search", "Bash", {"command": "rg needle file"}), self.result("search", "Exit code 1", True),
                   self.use("path", "Bash", {"command": "cat missing"}),
                   self.result("path", "log\n" * 150 + "cat: missing: No such file or directory", True))
        self.assertEqual(self.labels("search"), ("search_no_match", "expected", "command_semantics"))
        search = self.call("search")
        self.assertEqual((search["exit_code"], search["empty_result"]), (1, 1))
        self.assertEqual(self.labels("path"), ("path_not_found", None, "diagnostic"))
        self.assertEqual(self.call("path")["empty_result"], 0)

    def test_exit_header_beside_output_is_not_an_observed_exit(self):
        self.index(self.use("x", "Bash", {"command": "rg needle file"}), self.result("x", "example:\nExit code 1", True),
                   self.use("y", "Bash", {"command": "rg needle file"}), self.result("y", "Exit code 1\nnoise", True))
        for call_id in ("x", "y"):
            self.assertIsNone(self.call(call_id)["exit_code"])
            self.assertEqual(self.labels(call_id), ("unclassified", None, None))

    def test_success_masks_error_text_and_pending_keeps_binary_facts(self):
        self.index(self.use("x", "Bash", {"command": "cat log"}))
        self.assertEqual((self.call("x")["first_binary"], self.call("x")["failure_mode"]), ("cat", None))
        self.index(self.result("x", "cat: x: No such file or directory"))
        self.assertEqual(self.labels("x"), (None, None, None))
        row = self.call("x")
        self.assertEqual((row["is_error"], row["first_binary"], row["command_count"], row["empty_result"]), (0, "cat", 1, 0))

    def test_a_failure_split_across_index_runs_equals_one_read(self):
        use, result = self.use("x", "Bash", {"command": "cat missing"}), self.result("x", "cat: missing: No such file or directory", True)
        self.index(use)
        self.index(result)
        split = self.call("x")
        self.path = self.dir / "whole.jsonl"
        self.conn.execute("DELETE FROM tool_calls")
        self.index(use, result)
        self.assertEqual(self.call("x"), split)

    def test_harness_refusal_and_a_command_printing_the_same_text(self):
        cases = (("This session is isolated in the worktree", "worktree_isolation_guard", "guard"),
                 ("PreToolUse hook refused this call", "hook_refusal", "guard"),
                 ("sleep 60 is blocked by the harness", "sleep_guard", "guard"),
                 ("Permission to use Bash has been denied", "permission_policy", "environment"))
        for number, (text, mode, kind) in enumerate(cases):
            real, printed = f"r{number}", f"p{number}"
            self.index(self.use(real, "Bash", {"command": "cat log"}), self.result(real, text, True, f"Error: {text}"),
                       self.use(printed, "Bash", {"command": "cat log"}),
                       self.result(printed, text, True, {"stdout": text, "stderr": "", "interrupted": False}))
            with self.subTest(mode=mode):
                self.assertEqual(self.labels(real), (mode, kind, "harness"))
                self.assertEqual(self.labels(printed), ("unclassified", None, None))

    def test_failed_result_without_text_is_unclassified(self):
        self.index(self.use("a", "Read", {"file_path": "/checkout/x.png"}),
                   self.result("a", [{"type": "image", "source": {}}], True),
                   self.use("b", "Read", {"file_path": "/checkout/x"}), self.result("b", {"unknown": "PRIVATE"}, True))
        for call_id in ("a", "b"):
            self.assertEqual(self.labels(call_id), ("unclassified", None, None))
            self.assertIsNone(self.call(call_id)["empty_result"])

    def test_native_missing_path_has_no_kind(self):
        for call_id, target in (("a", "/checkout/gone"), ("b", "gone")):
            self.index(self.use(call_id, "Read", {"file_path": target}), self.result(call_id, "File does not exist.", True))
            self.assertEqual(self.labels(call_id), ("path_not_found", None, "diagnostic"), target)

    def test_unsplit_native_modes(self):
        for call_id, text, mode, kind in (("a", "File has not been read yet", "not_read_yet", "guard"),
                ("b", "String to replace not found", "old_string_not_found", "agent"),
                ("c", "File has been modified since read", "modified_since_read", None)):
            self.index(self.use(call_id, "Edit", {"file_path": "/checkout/f", "old_string": "a", "new_string": "b"}),
                       self.result(call_id, text, True))
            self.assertEqual(self.labels(call_id)[:2], (mode, kind))

    def test_long_and_non_ascii_text_classifies(self):
        self.index(self.use("x", "Bash", {"command": "cat missing"}),
                   self.result("x", "\U0001f600" + "x" * 1_000_000 + "\ncat: missing: No such file or directory", True))
        self.assertEqual(self.labels("x")[0], "path_not_found")

    def test_claude_exit_code_leaves_tool_runs_unchanged(self):
        self.index(self.use("x", "Bash", {"command": "rg needle"}), self.result("x", "Exit code 1", True))
        self.assertEqual(self.conn.execute("SELECT status, exit_code FROM tool_runs").fetchall(), [("failed", None)])

    def test_no_text_in_state_or_rows(self):
        self.index(self.use("x", "Bash", {"command": "cat PRIVATE_CMD"}))
        self.index(self.result("x", "cat: PRIVATE_OUT: No such file or directory", True),
                   self.use("y", "Read", {"file_path": "/checkout/PRIVATE_PATH"}))
        self.index(self.result("y", "File does not exist: PRIVATE_OUT", True))
        stored = json.dumps([list(row) for table in ("tool_calls", "tool_commands")
                             for row in self.conn.execute(f"SELECT * FROM {table}")])
        state = json.loads(self.conn.execute("SELECT parser_state FROM files").fetchone()[0])
        for value in (stored, json.dumps(state["consumer"]), json.dumps(state["decoder"])):
            for secret in ("PRIVATE_CMD", "PRIVATE_OUT"):
                self.assertNotIn(secret, value)

    def test_other_harness_rows_have_null_labels(self):
        for harness in ("agy", "pi"):
            state = {}
            rows = [row for value in (
                        additional.event(response=additional.response("r"),
                                         calls=[additional.call("shell", command="cat x")]),
                        additional.event(results=[additional.result(error=True, exit_code=1, diagnostic="boom")],
                                         offset=1))
                    for row in index._map(value, state, harness=harness, declaration=DECLARATIONS[harness])]
            row = next(row for row in rows if row["table"] == "tool_calls")
            self.assertTrue(row["is_error"])
            self.assertEqual({row.get(column) for column in failures.CALL_COLUMNS}, {None}, harness)


if __name__ == "__main__":
    unittest.main()
