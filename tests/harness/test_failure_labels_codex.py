"""Codex failure labels from native records, through the pinned decoder and the mapper."""
import json
import unittest

from obs.decoder import DecoderError
from obs.evidence import failures
from support.codex_records import (CTX, DONE, META, T0, T1, T2, T3, call_row, chunk, command_item, commands_of, count,
                                exec_command_call, exec_end, exec_output, exec_script, exited, fn_call, fn_output,
                                rec, running, wait_call, wait_output)
from support.codex_index_facts import mapped, stream


def run(lines, state=None):
    """Rows of one index run; `state` is (decoder state, consumer state), as a resume saves it."""
    native, consumer = ({}, {}) if state is None else state
    start = native.get("next_line", 1) - 1
    rows, _, consumer = mapped(stream(list(enumerate(lines, start)), native, incremental=state is not None), consumer)
    return rows, (native, consumer)


def final(rows):
    """The stored rows: the last one for each key."""
    keys = {"tool_calls": "call_id", "tool_commands": "command_id"}
    return {(row["table"], row[keys[row["table"]]]): row for row in rows if row["table"] in keys}


class CodexFailureLabels(unittest.TestCase):
    def parse(self, lines, state=None):
        return run([META, CTX, *lines], state)

    def test_late_runner_exit_keeps_sole_invocation_after_serialized_resume(self):
        for command, mode, kind in (("pytest", "test_gate_build_failed", "expected"),
                                    ("cd repo && just test", "unclassified", None)):
            prefix = [exec_command_call("e1", command, T0), fn_output("e1", exited(0), T1), count(10, ts=T2)]
            late = exec_end("e1", 1, 1, T3)
            _, state = self.parse(prefix)
            resumed, _ = run([late], json.loads(json.dumps(state)))
            full, _ = self.parse([*prefix, late])
            a, b = call_row(resumed, "e1"), call_row(full, "e1")
            self.assertEqual((a["failure_mode"], a["failure_kind"]), (mode, kind))
            for name in ("failure_mode", "failure_kind", "failure_basis", "command_count", "exit_code", "is_error"):
                self.assertEqual(a[name], b[name])

    def test_late_exit_keeps_its_diagnostic_and_binary(self):
        rows, state = self.parse([exec_command_call("e1", "rg needle file", T0),
                                  fn_output("e1", exited(0), T1), count(10, ts=T2)])
        more, state = run([exec_end("e1", 1, 1, T3)], state)
        row = call_row(more, "e1")
        self.assertEqual((row["failure_mode"], row["first_binary"], row["exit_code"]),
                         ("search_no_match", "rg", 1))
        self.assertTrue(row["is_error"])

    def test_stronger_exit_recomputes_an_inferred_signal_label(self):
        rows, _ = self.parse([exec_command_call("e1", "rg needle file", T0),
            fn_output("e1", exited(130), T1), count(10, ts=T2), exec_end("e1", 1, 1, T3)])
        row = call_row(rows, "e1")
        self.assertEqual((row["exit_code"], row["failure_mode"], row["failure_kind"]),
                         (1, "search_no_match", "expected"))
        self.assertTrue(row["interrupted"])

    def test_dynamic_script_has_unknown_syntactic_command_count(self):
        rows, _ = self.parse([exec_script("x1", 'for (const cmd of commands) text(await tools.exec_command({cmd}));', T0),
            exec_output("x1", T1, "Script failed\nOutput:\nScript error: Error: unavailable"), count(10, ts=T2)])
        self.assertIsNone(call_row(rows, "x1")["command_count"])

    def test_success_output_diagnostic_survives_a_late_failed_event(self):
        rows, state = self.parse([exec_command_call("e1", "cat missing", T0),
                                  fn_output("e1", exited(0) + "cat: missing: No such file or directory", T1),
                                  count(10, ts=T2)])
        self.assertIsNone(call_row(rows, "e1")["failure_mode"])
        more, state = run([exec_end("e1", 1, 1, T3)], json.loads(json.dumps(state)))
        self.assertEqual((call_row(more, "e1")["failure_mode"], call_row(more, "e1")["first_binary"]),
                         ("path_not_found", "cat"))
        self.assertNotIn("cat missing", json.dumps(state))
        self.assertNotIn("No such file", json.dumps(state))

    def test_printed_launch_result_gets_its_own_semantics(self):
        rows, state = self.parse([exec_script("x1", 'text(await tools.exec_command({cmd:"rg needle file"}));', T0),
                                  exec_output("x1", T1, DONE, chunk(1, exit_code=1)), count(10, ts=T2)])
        command = commands_of(rows)["x1#r0"]
        self.assertEqual((command["failure_mode"], command["first_binary"]), ("search_no_match", "rg"))
        self.assertEqual(call_row(rows, "x1")["failure_mode"], "search_no_match")
        self.assertNotIn("needle", json.dumps(state))

    def test_command_item_argv_and_diagnostic_are_transient(self):
        item = json.loads(command_item("i1", 1, T0, T1))
        item["payload"]["item"].update(command=["/bin/zsh", "-lc", "cat PRIVATE_ARGUMENT"],
            aggregated_output="cat: PRIVATE_OUTPUT: No such file or directory")
        rows, state = self.parse([exec_script("x1", 'await tools.exec_command({cmd:"cat PRIVATE_ARGUMENT"});', T0),
                                  json.dumps(item) + "\n", exec_output("x1", T1, DONE), count(10, ts=T2)])
        command = commands_of(rows)["i1"]
        self.assertEqual((command["failure_mode"], command["first_binary"]), ("path_not_found", "cat"))
        self.assertNotIn("PRIVATE_ARGUMENT", json.dumps(state))
        self.assertNotIn("PRIVATE_OUTPUT", json.dumps(state))

    def test_native_patch_uses_decoded_diagnostic(self):
        rows, _ = self.parse([rec("response_item", {"type": "custom_tool_call", "call_id": "p1",
            "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"}, T0),
            rec("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": False}, T1),
            fn_output("p1", "Failed to find expected lines in missing", T1), count(10, ts=T2)])
        self.assertEqual(call_row(rows, "p1")["failure_mode"], "patch_context_mismatch")

    def test_late_item_keeps_command_diagnostic(self):
        item = json.loads(command_item("e1", 1, T0, T1))
        item["payload"]["item"]["aggregated_output"] = "cat: missing: No such file or directory"
        rows, _ = self.parse([exec_command_call("e1", "cat missing", T0),
            fn_output("e1", exited(0), T1), count(10, ts=T2), json.dumps(item) + "\n"])
        self.assertEqual(call_row(rows, "e1")["failure_mode"], "path_not_found")
        self.assertEqual(commands_of(rows)["e1"]["first_binary"], "cat")

    def test_mixed_batch_has_null_exit_and_unclassified_mode(self):
        script = ('text(await tools.exec_command({cmd:"rg needle file"}));'
                  'text(await tools.exec_command({cmd:"opaque thing"}));')
        rows, _ = self.parse([exec_script("x1", script, T0),
            exec_output("x1", T1, DONE, chunk(1, exit_code=1) + "\n" + chunk(1, exit_code=2)),
            count(10, ts=T2)])
        row = call_row(rows, "x1")
        self.assertEqual((row["failure_mode"], row["failure_kind"], row["exit_code"], row["command_count"]),
                         ("unclassified", None, None, 2))

    def test_poll_diagnostic_explains_launch_only(self):
        rows, state = self.parse([exec_command_call("e1", "cat missing", T0),
            fn_output("e1", running(7), T1),
            fn_call("w1", "write_stdin", {"session_id": 7, "chars": ""}, T2),
            fn_output("w1", exited(1) + "cat: missing: No such file or directory", T3),
            count(10, ts=T3)])
        self.assertEqual(commands_of(rows)["e1#s7"]["failure_mode"], "path_not_found")
        self.assertIsNone(call_row(rows, "e1")["failure_mode"])
        self.assertIsNone(call_row(rows, "w1")["failure_mode"])
        self.assertNotIn("No such file", json.dumps(state))

    def test_stronger_early_exit_wins_on_call_too(self):
        rows, _ = self.parse([exec_command_call("e1", "rg needle file", T0),
            exec_end("e1", 1, 1, T1), fn_output("e1", exited(0), T2), count(10, ts=T3)])
        self.assertEqual((call_row(rows, "e1")["exit_code"], call_row(rows, "e1")["failure_mode"]),
                         (1, "search_no_match"))

    def test_named_mcp_error_keeps_only_its_diagnostic_label(self):
        rows, state = self.parse([fn_call("m1", "mcp__upstream__read", {}, T0),
            fn_output("m1", "success", T1), count(10, ts=T2),
            rec("event_msg", {"type": "mcp_tool_call_end", "call_id": "m1",
                "result": {"Err": "HTTP 503 PRIVATE_OUTPUT"}}, T3)])
        self.assertEqual(call_row(rows, "m1")["failure_mode"], "mcp_upstream_5xx_or_timeout")
        self.assertNotIn("PRIVATE_OUTPUT", json.dumps(state))

    def test_legacy_result_envelopes_and_success_mask(self):
        for output, mode in (
            ("Exit code: 1\nOutput:\ncat: missing: No such file or directory", "path_not_found"),
            (json.dumps({"metadata": {"exit_code": 1}, "output": "cat: missing: No such file or directory"}), "path_not_found"),
            ("Exit code: 0\nOutput:\ncat: missing: No such file or directory", None),
        ):
            with self.subTest(mode=mode, output=output[:20]):
                rows, _ = self.parse([exec_command_call("e1", "cat missing", T0),
                    fn_output("e1", output, T1), count(10, ts=T2)])
                self.assertEqual(call_row(rows, "e1")["failure_mode"], mode)

    def test_concurrent_items_keep_their_own_label_without_call_attribution(self):
        item = json.loads(command_item("i1", 1, T0, T1))
        item["payload"]["item"].update(command=["rg", "PRIVATE_ARGUMENT"], aggregated_output="")
        rows, state = self.parse([exec_script("x1", 'text("a");', T0),
            exec_script("x2", 'text("b");', T0), json.dumps(item) + "\n"])
        command = commands_of(rows)["i1"]
        self.assertEqual((command["call_id"], command["failure_mode"]), (None, "search_no_match"))
        self.assertNotIn("PRIVATE_ARGUMENT", json.dumps(state))

    def test_printed_diagnostics_use_the_paired_input_facts(self):
        for command, output, expected, kind in (
            ("python -c PRIVATE_ARGUMENT", "ValueError: PRIVATE_OUTPUT", "python_exception", None),
            ("tasks start x", '{"error":{"kind":"claimed","detail":"PRIVATE_OUTPUT"}}', "tasks_refusal", "guard"),
            ("just test", "FAILED PRIVATE_OUTPUT", "test_gate_build_failed", "expected"),
        ):
            with self.subTest(expected=expected):
                rows, state = self.parse([exec_script("x1", f'text(await tools.exec_command({{cmd:{json.dumps(command)}}}));', T0),
                    exec_output("x1", T1, DONE, chunk(1, exit_code=1, output=output)), count(10, ts=T2)])
                row = commands_of(rows)["x1#r0"]
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (expected, kind))
                self.assertNotIn("PRIVATE_", json.dumps(state))

    def test_split_inputs_outputs_and_late_items_match_full_parse(self):
        item = json.loads(command_item("e1", 1, T0, T1))
        item["payload"]["item"]["aggregated_output"] = "cat: missing: No such file or directory"
        cases = [
            [exec_command_call("e1", "cat missing", T0), fn_output("e1", exited(0), T1),
             count(10, ts=T2), json.dumps(item) + "\n"],
            [exec_script("x1", 'text(await tools.exec_command({cmd:"rg needle file"}));', T0),
             exec_output("x1", T1, DONE, chunk(1, exit_code=1)), count(10, ts=T2)],
            [exec_command_call("e1", "rg needle file", T0), exec_end("e1", 1, 1, T1),
             fn_output("e1", exited(0), T2), count(10, ts=T3)],
        ]
        for tail in cases:
            lines = [META, CTX, *tail]
            whole, _ = run(lines)
            for split in range(1, len(lines)):
                with self.subTest(split=split, input=tail[0][:40]):
                    first, state = run(lines[:split])
                    second, _ = run(lines[split:], json.loads(json.dumps(state)))
                    self.assertEqual(final(first + second), final(whole))

    def test_reused_call_id_keeps_each_occurrences_label(self):
        first = [exec_command_call("e1", "cat missing", T0),
                 fn_output("e1", exited(1) + "cat: missing: No such file or directory", T1), count(10, ts=T1)]
        second = [exec_command_call("e1", "rg needle file", T2), fn_output("e1", exited(1), T3), count(20, ts=T3)]
        rows, _ = self.parse([*first, *second])
        modes = [row["failure_mode"] for row in rows if row["table"] == "tool_calls" and row["failure_mode"]]
        self.assertEqual((modes[0], modes[-1]), ("path_not_found", "search_no_match"))

    def test_a_reused_script_id_does_not_inherit_a_yielded_cells_label(self):
        def script(command, ts):
            return exec_script("x1", f'text(await tools.exec_command({{cmd:"{command}"}}));', ts)
        lines = [script("cat missing", T0),
                 exec_output("x1", T0, "Script running with cell ID 5\nWall time 1 seconds\nOutput:\n"), count(10, ts=T0),
                 wait_call("w1", "5", T1),
                 wait_output("w1", T1, DONE, chunk(1, exit_code=1, output="cat: missing: No such file or directory")),
                 count(20, ts=T1), script("opaque n f", T2), exec_output("x1", T3, DONE, chunk(1, exit_code=2)),
                 count(30, ts=T3)]
        rows, _ = self.parse(lines)
        self.assertEqual(commands_of(rows)["x1#r0"]["failure_mode"], "unclassified")
        self.assertEqual(call_row(rows, "x1")["failure_mode"], "unclassified")
        first = [r["failure_mode"] for r in rows if r["table"] == "tool_commands"]
        self.assertEqual(first[0], "path_not_found")

    def test_a_reused_direct_id_does_not_inherit_a_sessions_facts(self):
        def session(command, output, code, total):
            return [exec_command_call("e1", command, T0), fn_output("e1", running(7), T1), count(total, ts=T1),
                    fn_call("w", "write_stdin", {"session_id": 7, "chars": ""}, T2),
                    fn_output("w", exited(code) + output, T3), count(total + 5, ts=T3)]
        rows, _ = self.parse([*session("cat missing", "cat: missing: No such file or directory", 1, 10),
                              *session("rg needle file", "", 1, 30)])
        row = commands_of(rows)["e1#s7"]
        self.assertEqual((row["first_binary"], row["failure_mode"]), ("rg", "search_no_match"))

    def test_an_early_completion_without_output_matches_a_full_read(self):
        lines = [META, CTX, exec_command_call("e1", "rg needle file", T0), exec_end("e1", 1, 1, T1)]
        whole, _ = run(lines)
        for split in range(1, len(lines)):
            first, state = run(lines[:split])
            second, _ = run(lines[split:], json.loads(json.dumps(state)))
            self.assertEqual(final(first + second), final(whole), split)

    def test_a_script_printing_a_claude_refusal_is_not_a_guard_or_user_failure(self):
        for text in ("This session is isolated in the worktree", "The user doesn't want to proceed",
                     "File has not been read yet"):
            rows, _ = self.parse([exec_script("x1", "boom()", T0),
                fn_output("x1", f"Script failed\nWall time 1 seconds\nOutput:\n{text}\nScript error: boom", T1),
                count(10, ts=T2)])
            self.assertEqual(call_row(rows, "x1")["failure_mode"], "unclassified", text)

    def test_an_absent_operation_is_a_protocol_error(self):
        values = stream(list(enumerate([META, CTX, exec_script("x1", 'text(await tools.exec_command({cmd:"ls"}));', T0),
                                        exec_output("x1", T1, DONE, chunk(1, exit_code=1))])), {})
        command = next(c for v in values for c in v.get("execution", {}).get("commands", []))
        command["operation_seq"] = 9
        with self.assertRaises(DecoderError):
            mapped(values)

    def test_a_command_without_identity_abstains(self):
        rows, _ = self.parse([command_item("i1", 1, T0, T1)])
        row = commands_of(rows)["i1"]
        self.assertEqual((row["failure_mode"], row["first_binary"], row["command_count"]), ("unclassified", None, None))

    def test_aborted_call_without_error_has_no_mode(self):
        rows, _ = self.parse([exec_command_call("e1", "sleep 9", T0),
                              fn_output("e1", "aborted by user after 1s", T1), count(10, ts=T2)])
        row = call_row(rows, "e1")
        self.assertEqual((row["interrupted"], row["is_error"], row["failure_mode"]), (True, False, None))

    def test_argument_parse_failure_is_a_refusal_and_collab_failure_is_not(self):
        for text, label in (("failed to parse function arguments: x", ("input_validation", "agent", "harness")),
                            ("collab spawn failed: x", ("unclassified", None, None))):
            rows, _ = self.parse([fn_call("c1", "spawn_agent", {"message": "x"}, T0), fn_output("c1", text, T1),
                                  count(10, ts=T2)])
            row = call_row(rows, "c1")
            self.assertEqual((row["failure_mode"], row["failure_kind"], row["failure_basis"]), label)

    def test_native_missing_patch_target_has_no_kind(self):
        patch = "*** Begin Patch\n*** Update File: gone.py\n@@\n-a\n+b\n*** End Patch"
        rows, _ = self.parse([rec("response_item", {"type": "custom_tool_call", "call_id": "p1",
            "name": "apply_patch", "input": patch}, T0),
            fn_output("p1", "File does not exist: gone.py", T1),
            rec("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": False}, T2), count(10, ts=T3)])
        self.assertEqual((call_row(rows, "p1")["failure_mode"], call_row(rows, "p1")["failure_kind"]),
                         ("path_not_found", None))

    def test_a_later_textless_fact_keeps_the_commands_label(self):
        # The session's item arrives before its launch is printed: the join re-emits the
        # command with its call and no text.
        item = json.loads(command_item("i1", 1, T0, T1, process_id="7"))
        item["payload"]["item"].update(command="cat missing",
                                       aggregated_output="cat: missing: No such file or directory")
        rows, _ = self.parse([json.dumps(item) + "\n",
                              exec_script("x1", 'text(await tools.exec_command({cmd:"cat missing"}));', T0),
                              exec_output("x1", T2, DONE, chunk(1, session=7)), count(10, ts=T3)])
        row = commands_of(rows)["i1"]
        self.assertEqual((row["call_id"], row["failure_mode"], row["first_binary"]), ("x1", "path_not_found", "cat"))

    def test_poll_with_a_partial_chunk_failure_abstains(self):
        # Spec: text of earlier partial chunks is not carried, so this command abstains.
        rows, _ = self.parse([exec_command_call("e1", "cat missing", T0),
            fn_output("e1", running(7) + "cat: missing: No such file or directory", T1),
            fn_call("w1", "write_stdin", {"session_id": 7, "chars": ""}, T2), fn_output("w1", exited(1), T3),
            count(10, ts=T3)])
        self.assertEqual(commands_of(rows)["e1#s7"]["failure_mode"], "unclassified")

    def test_script_wait_result_uses_its_operation_after_resume(self):
        lines = [META, CTX, exec_script("x1", 'text(await tools.exec_command({cmd:"rg needle"}));', T0),
                 exec_output("x1", T1, "Script running with cell ID 5\nWall time 1 seconds\nOutput:\n"),
                 wait_call("w1", "5", T2), wait_output("w1", T3, DONE, chunk(1, exit_code=1)), count(10, ts=T3)]
        whole, _ = run(lines)
        self.assertEqual(commands_of(whole)["x1#r0"]["failure_mode"], "search_no_match")
        for split in range(1, len(lines)):
            first, state = run(lines[:split])
            second, _ = run(lines[split:], json.loads(json.dumps(state)))
            self.assertEqual(final(first + second), final(whole), split)

    def test_successful_rows_keep_scalars_only(self):
        rows, _ = self.parse([exec_command_call("e1", "ls", T0), fn_output("e1", exited(0) + "a", T1), count(10, ts=T2)])
        row = call_row(rows, "e1")
        self.assertEqual({name: row[name] for name in failures.CALL_COLUMNS},
                         {"failure_mode": None, "failure_kind": None, "failure_basis": None, "exit_code": 0,
                          "first_binary": "ls", "last_binary": "ls", "command_count": 1, "empty_result": 0})
        self.assertFalse({"diagnostic", "command", "operation_seq"} & commands_of(rows)["e1"].keys())


if __name__ == "__main__":
    unittest.main()
