"""Bounded incremental live readers over obs's existing Codex adapter and Claude decoder."""
from support.harness_metadata import DECLARATIONS
from contextlib import contextmanager
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from obs import decoder
from obs.decoder.index import DeadlineExceeded
from obs.harness.index import IndexAdapter
from obs.observer.reconcile import Deadline
from obs.spend import readers
from obs.spend.config import DEFAULTS

CHECKOUT = Path(__file__).resolve().parents[2]
NATIVE = CHECKOUT / "tests/fixtures/harness-evidence/index/native"
MB = 1_048_576
RESERVE = DEFAULTS["publish_reserve_seconds"]
CYCLE = DEFAULTS["cycle_seconds"]


def rec(kind, payload, ts="2026-11-13T09:30:00.000Z"):
    return json.dumps({"timestamp": ts, "type": kind, "payload": payload}) + "\n"


def meta(thread="c1", **extra):
    return rec("session_meta", {"id": thread, "cwd": "/checkout", "originator": "codex-tui",
                                "thread_source": "user", **extra})


def user(text):
    return rec("response_item", {"type": "message", "role": "user",
                                 "content": [{"type": "input_text", "text": text}]})


def count(total, balance, weekly, second):
    usage = {"input_tokens": 100, "cached_input_tokens": 40, "cache_write_input_tokens": 0,
             "output_tokens": 7, "reasoning_output_tokens": 2, "total_tokens": 107}
    return rec("event_msg", {"type": "token_count", "info": {
        "total_token_usage": dict(usage, input_tokens=total), "last_token_usage": usage,
        "model_context_window": 258400}, "rate_limits": {
            "primary": {"used_percent": weekly, "window_minutes": 10080},
            "secondary": None, "credits": {"balance": balance}}},
        f"2026-11-13T09:30:{second:02d}.000Z")


def rollout(turns=10):
    lines = [meta(), rec("turn_context", {"model": "gpt-5.6-sol", "effort": "high"})]
    for turn in range(turns):
        lines += [user(f"step {turn}"), count(100 * (turn + 1), str(1000 - turn), 10.0 + turn, turn)]
    return lines


def fixed(now=0.0):
    """A controlled clock: time moves only when the test moves it."""
    clock = [now]
    return clock, (lambda: clock[0])


def ticking(step):
    """A controlled clock that advances `step` seconds every time it is read."""
    clock = [0.0]

    def read():
        clock[0] += step
        return clock[0]
    return read


def codex_reader(root):
    return readers.CodexReader(claude_env(root), CHECKOUT, decoder.pinned_revision(CHECKOUT),
                               [{"harness": "codex", "path": str(root)}],
                               declaration=DECLARATIONS["codex"])


class CodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "rollout.jsonl"
        self.reader = self.enterContext(codex_reader(self.path.parent))

    def write(self, lines, mode="w"):
        with self.path.open(mode) as handle:
            handle.write("".join(lines))

    def read(self, offset=0, state=None, deadline=None, slice_bytes=DEFAULTS["slice_bytes"],
             s_per_mb=DEFAULTS["codex_s_per_mb"], allowance=CYCLE - RESERVE):
        _, clock = fixed()
        deadline = deadline or Deadline(CYCLE, clock=clock)
        return self.reader.read(self.path, offset, {} if state is None else state, deadline,
                                  slice_bytes, RESERVE, s_per_mb, DEFAULTS["admit_factor"], CYCLE,
                                  allowance=allowance)

    def test_live_append_mode_and_verified_index_read_different_prefix_sizes(self):
        suffix = count(100, "9", 6, 1)
        for root_name, padding in (("sessions", 4096), ("archived_sessions", MB)):
            root = self.path.parent / root_name
            if root_name == "sessions":
                physical = self.path.parent / "configured-store"
                physical.mkdir()
                root.symlink_to(physical, target_is_directory=True)
            else:
                root.mkdir()
            path = root / "rollout.jsonl"
            head = meta(padding="x" * padding)
            path.write_text(head)
            with self.subTest(root=root_name), codex_reader(root) as reader:
                def read(offset, state, info):
                    return reader.read(path, offset, state, Deadline(CYCLE), DEFAULTS["slice_bytes"],
                                       RESERVE, DEFAULTS["codex_s_per_mb"], DEFAULTS["admit_factor"],
                                       CYCLE, allowance=CYCLE - RESERVE, info=info)

                client = reader._session.open()
                with mock.patch.object(client, "_objects", wraps=client._objects) as wire:
                    list(client.events(source_of(path), harness="codex"))
                    self.assertNotIn("append_only", wire.call_args.args[0])
                    self.assertEqual(client.checkpoint["digest"], hashlib.sha256(head.encode()).hexdigest())
                    prior = read(0, {}, path.stat())
                    self.assertIs(wire.call_args.args[0].get("append_only"), True)
                    self.assertTrue(prior.state["decoder"]["index"]["append_only"])
                    self.assertEqual(prior.state["decoder"]["digest"], hashlib.sha256(b"").hexdigest())
                    with path.open("a") as file:
                        file.write(suffix)
                    held = path.stat()
                    with path.open("a") as file:
                        file.write(count(200, "99", 8, 2))
                    resumed = read(prior.end_offset, prior.state, held)
                    self.assertEqual(wire.call_args.args[0]["files"][0]["size"], held.st_size)
                    self.assertEqual(resumed.end_offset, len(head) + len(suffix))
                    self.assertEqual([row["balance"] for row in resumed.rate_samples], [9.])
                    self.assertEqual(len(resumed.responses), 1)

    def test_newline_scan_does_not_fetch_beyond_held_size(self):
        self.path.write_bytes(b"a" * 100 + b"b\n" + b"c" * 17000)
        positions = []

        @contextmanager
        def opened(*args, **kwargs):
            with open(*args, **kwargs) as handle:
                yield handle
                positions.append(os.lseek(handle.fileno(), 0, os.SEEK_CUR))

        with mock.patch.object(readers, "open", opened, create=True):
            end = readers.next_newline(self.path, 100, 102, Deadline(CYCLE), RESERVE, 65536)
        self.assertEqual((end, positions), (102, [102]))

    def test_codex_sliced_equals_full(self):
        self.write(rollout())
        whole = self.read()
        self.assertTrue(whole.at_eof)
        self.assertEqual(len(whole.responses), 10)
        with mock.patch.object(self.reader._session, "open", wraps=self.reader._session.open) as spy:
            sliced = self.read(slice_bytes=600)
        self.assertGreaterEqual(spy.call_count, 3)
        self.assertEqual(sliced.responses, whole.responses)
        self.assertEqual(sliced.rate_samples, whole.rate_samples)
        self.assertEqual((sliced.end_offset, sliced.at_eof), (self.path.stat().st_size, True))
        first = whole.responses[0]
        self.assertEqual(first[2], first[3] + 7)
        self.assertEqual(first[3], 100)

    def test_codex_record_larger_than_slice_advances(self):
        head = meta()
        slice_bytes = len(head) + 10
        big = user("x" * (3 * slice_bytes))
        self.write([head, big, count(100, "5", 1.0, 1)])
        with mock.patch.object(self.reader._session, "open", wraps=self.reader._session.open) as spy:
            out = self.read(slice_bytes=slice_bytes)
        self.assertEqual((out.end_offset, out.at_eof, out.oversized), (self.path.stat().st_size, True, False))
        self.assertEqual(spy.call_count, 3)
        self.assertEqual(len(out.responses), 1)

    def test_record_found_but_not_admitted_leaves_publish_time(self):
        head = meta()
        big = user("x" * 10_000)
        self.write([head, big, count(100, "5", 1.0, 1)])
        # The big record costs 10 s: more than the 4 s left after the reserve, under a full 16.
        s_per_mb = 10 * MB / (len(big) * DEFAULTS["admit_factor"])
        clock, read_clock = fixed()
        deadline = Deadline(CYCLE, clock=read_clock)
        clock[0] = CYCLE - 8.0
        out = self.read(deadline=deadline, slice_bytes=len(head) + 10, s_per_mb=s_per_mb)
        self.assertEqual((out.end_offset, out.at_eof, out.oversized), (len(head), False, False))
        self.assertGreaterEqual(deadline.remaining(), RESERVE)
        later = self.read(out.end_offset, out.state, slice_bytes=len(head) + 10, s_per_mb=s_per_mb)
        self.assertEqual((later.end_offset, later.at_eof), (self.path.stat().st_size, True))
        self.assertEqual(len(later.responses), 1)

    def test_codex_first_slice_over_allowance_is_over_budget(self):
        big = user("x" * 10_000)
        self.write([big])
        # The record costs 10 s: within a full cycle (16 - 4 = 12 s), over the 4 s that discovery
        # left (8 s used, 4 s reserved), so it cannot be admitted even as the first read.
        s_per_mb = 10 * MB / (len(big) * DEFAULTS["admit_factor"])
        clock, read_clock = fixed()
        deadline = Deadline(CYCLE, clock=read_clock)
        clock[0] = 8.0
        with mock.patch.object(self.reader._session, "open", wraps=self.reader._session.open) as spy:
            out = self.read(deadline=deadline, slice_bytes=200,
                            s_per_mb=s_per_mb, allowance=4.0)
        self.assertEqual((out.over_budget, out.oversized, out.end_offset, out.at_eof),
                         (True, False, 0, False))
        self.assertEqual(out.responses, [])
        spy.assert_not_called()

    def test_codex_first_slice_within_allowance_is_read(self):
        head, big = meta(), user("x" * 10_000)
        self.write([head, big, count(100, "5", 1.0, 1)])
        s_per_mb = 10 * MB / (len(big) * DEFAULTS["admit_factor"])
        out = self.read(slice_bytes=len(head) + 10, s_per_mb=s_per_mb, allowance=12.0)
        self.assertEqual((out.over_budget, out.oversized, out.at_eof), (False, False, True))
        self.assertEqual(out.end_offset, self.path.stat().st_size)

    def test_codex_later_slice_not_admitted_is_not_over_budget(self):
        head, big = meta(), user("x" * 10_000)
        self.write([head, big, count(100, "5", 1.0, 1)])
        s_per_mb = 10 * MB / (len(big) * DEFAULTS["admit_factor"])
        clock, read_clock = fixed()
        deadline = Deadline(CYCLE, clock=read_clock)
        clock[0] = CYCLE - 8.0  # 4 s after the reserve: the head fits, the 10 s record does not
        out = self.read(deadline=deadline, slice_bytes=len(head) + 10, s_per_mb=s_per_mb,
                        allowance=6.0)
        self.assertEqual((out.over_budget, out.oversized, out.at_eof), (False, False, False))
        self.assertEqual(out.end_offset, len(head))

    def test_record_too_large_for_any_cycle_reported(self):
        big = user("x" * 10_000)
        self.write([big])
        s_per_mb = 10_000.0
        self.assertGreater(len(big) / MB * s_per_mb * DEFAULTS["admit_factor"], CYCLE - RESERVE)
        with mock.patch.object(self.reader._session, "open", wraps=self.reader._session.open) as spy:
            out = self.read(slice_bytes=200, s_per_mb=s_per_mb)
        self.assertEqual((out.oversized, out.end_offset, out.at_eof), (True, 0, False))
        spy.assert_not_called()

    def test_codex_partial_final_line_waits(self):
        lines = rollout(2)
        tail = lines[-1]
        self.write(lines[:-1] + [tail[:20]])
        out = self.read()
        complete = sum(len(line) for line in lines[:-1])
        self.assertEqual((out.end_offset, out.at_eof), (complete, True))
        self.assertEqual(len(out.responses), 1)
        self.write([tail[20:]], mode="a")
        later = self.read(out.end_offset, out.state)
        self.assertEqual((later.end_offset, later.at_eof), (self.path.stat().st_size, True))
        self.assertEqual(len(later.responses), 1)
        self.assertEqual(later.responses[0][0], self.read().responses[1][0])

    def test_codex_newline_scan_resumes_across_cycles(self):
        big = user("x" * 3000)
        self.write([big])
        with mock.patch.object(readers, "SCAN_CHUNK", 64), \
                mock.patch.object(readers, "next_newline", wraps=readers.next_newline) as scan:
            first = self.read(deadline=Deadline(10.0, clock=ticking(1.0)), slice_bytes=200)
            self.assertEqual((first.end_offset, first.at_eof, first.oversized), (0, False, False))
            scanned_to = first.state["scan"]["scanned_to"]
            self.assertEqual(first.state["scan"]["offset"], 0)
            self.assertTrue(0 < scanned_to < len(big))
            scan.reset_mock()
            later = self.read(first.end_offset, first.state, slice_bytes=200)
            self.assertEqual(scan.call_args_list[0].args[1], scanned_to)
        self.assertEqual((later.end_offset, later.at_eof), (len(big), True))
        self.assertNotIn("scan", later.state)

    def test_codex_scan_beyond_a_shrunk_file_restarts(self):
        """A file replaced by a shorter one past the saved scan position, but not below the saved
        offset, is read again from 0, never reported caught up."""
        self.write([user("x" * 3000)[:-1]])  # one long partial line: scanned to its end
        first = self.read()
        self.assertEqual((first.end_offset, first.at_eof, first.state["scan"]["scanned_to"]),
                         (0, True, self.path.stat().st_size))
        self.write(rollout(1))
        self.assertLess(self.path.stat().st_size, first.state["scan"]["scanned_to"])
        later = self.read(first.end_offset, first.state)
        self.assertEqual((later.restart, later.end_offset, later.responses), (True, 0, []))
        self.assertEqual(later.state, {})

    def test_codex_deadline_stops_between_slices(self):
        lines = rollout()
        self.write(lines)
        clock, read_clock = fixed()
        deadline = Deadline(10.0, clock=read_clock)
        open_client = self.reader._session.open

        def slow():
            clock[0] += 3.0
            return open_client()
        with mock.patch.object(self.reader._session, "open", side_effect=slow) as spy:
            out = self.read(deadline=deadline, slice_bytes=600)
        self.assertEqual(spy.call_count, 2)
        self.assertFalse(out.at_eof)
        self.assertTrue(0 < out.end_offset < self.path.stat().st_size)
        self.assertGreaterEqual(deadline.remaining(), RESERVE)
        later = self.read(out.end_offset, out.state, slice_bytes=600)
        self.assertTrue(later.at_eof)
        self.assertEqual(out.responses + later.responses, self.read().responses)

    def test_codex_child_parent_from_session_rows(self):
        self.write([meta("child", thread_source="subagent", source={
            "subagent": {"thread_spawn": {"parent_thread_id": "parent"}}})])
        self.assertEqual(self.read().sessions, [("child", "parent")])
        self.write([meta("root")])
        self.assertEqual(self.read().sessions, [("root", None)])

    def test_codex_rate_samples_collected(self):
        self.write(rollout(3))
        self.assertEqual(self.read().rate_samples, [
            {"at_ms": 1794562200000 + 1000 * turn, "balance": 1000.0 - turn,
             "weekly_used_percent": 10.0 + turn} for turn in range(3)])

    def test_codex_malformed_rate_line_counted_and_skipped(self):
        lines = rollout(3)
        lines[5] = count(200, "unlimited", 11.0, 1)  # the second turn's token_count
        self.write(lines)
        out = self.read()
        # The read reaches EOF: the bad line costs only its own sample, never the cycle.
        self.assertTrue(out.at_eof)
        self.assertEqual([sample["balance"] for sample in out.rate_samples], [1000.0, 998.0])
        self.assertEqual(out.state["rate_malformed"], 1)
        self.assertEqual(len(out.responses), 3)

    def test_codex_reader_skips_every_rate_limits_shape_it_cannot_read(self):
        """Each shape loses its own credit sample only; the read reaches EOF."""
        def bad(rate_limits):
            return rec("event_msg", {"type": "token_count", "info": None, "rate_limits": rate_limits},
                       "2026-11-13T09:30:01.000Z")

        for name, line in {"rate_limits a list": bad(["x"]),
                           "credits a string": bad({"credits": "lots"}),
                           "balance a word": bad({"credits": {"balance": "unlimited"}}),
                           "balance an object": bad({"credits": {"balance": {"v": 1}}}),
                           "balance too large": bad({"credits": {"balance": 10 ** 400}}),
                           "balance not finite": bad({"credits": {"balance": "inf"}}),
                           "weekly percent a word": bad({"primary": {"window_minutes": 10080,
                                                                     "used_percent": "hi"}})}.items():
            with self.subTest(name):
                lines = rollout(2)
                lines.insert(4, line)
                self.write(lines)
                out = self.read()
                self.assertTrue(out.at_eof)
                self.assertEqual(out.state["rate_malformed"], 1)
                self.assertEqual(len(out.rate_samples), 2)

    def assert_isolated(self, out, offset, state, error_type, at=None):
        """A read the parser stopped in the slice at `at` (default `offset`): nothing it read is
        returned, and the resume point is the caller's own."""
        self.assertIsNotNone(out.parse_error)
        self.assertTrue(out.parse_error.startswith(f"{error_type}: "), out.parse_error)
        self.assertTrue(out.parse_error.endswith(f" at offset {offset if at is None else at}"),
                        out.parse_error)
        self.assertEqual((out.responses, out.sessions, out.rate_samples), ([], [], []))
        self.assertEqual((out.end_offset, out.at_eof, out.restart, out.oversized),
                         (offset, False, False, False))
        self.assertEqual(out.state, state)
        self.assertIsNot(out.state, state)

    def test_codex_reader_isolates_a_record_parse_cannot_read(self):
        """A decoder source error discards this read and reports `parse_error` for the file."""
        self.write([meta(), "[1]\n", user("after")])
        self.assert_isolated(self.read(), 0, {}, "AttributeError")
        count_line = json.loads(count(100, "5", 1.0, 1))
        for name, (record, error_type) in {
                "timestamp a word": (dict(count_line, timestamp="yesterday"), "ValueError"),
                "timestamp a number": (dict(count_line, timestamp=17), "AttributeError"),
                "record a list": (["x"], "AttributeError"),
                "payload a string": (dict(count_line, payload="s"), "AttributeError")}.items():
            with self.subTest(name):
                self.write(rollout(1))
                first = self.read()
                self.assertTrue(first.at_eof)
                self.write([json.dumps(record) + "\n"], mode="a")
                state = json.loads(json.dumps(first.state))
                out = self.read(first.end_offset, state)
                self.assert_isolated(out, first.end_offset, state, error_type)
                self.assertEqual(state, first.state)  # the caller's state is not mutated

    def test_codex_parse_error_discards_earlier_slices(self):
        """No per-slice snapshot: a bad record in a later slice discards what earlier slices
        read, and the state carries no `scan` the read added."""
        good = rollout(2)
        head = len("".join(good))
        self.write(good + ["[1]\n", user("after")])
        with mock.patch.object(self.reader._session, "open", wraps=self.reader._session.open) as spy:
            out = self.read(slice_bytes=head)
        self.assertEqual(spy.call_count, 2)  # the first slice was parsed before the bad one
        self.assert_isolated(out, 0, {}, "AttributeError", at=head)
        self.assertNotIn("scan", out.state)

    def test_codex_parse_error_caps_long_exception_message(self):
        self.write(rollout(1))
        first = self.read()
        bad = dict(json.loads(count(100, "5", 1.0, 1)), timestamp="x" * 500)
        self.write([json.dumps(bad) + "\n"], mode="a")
        state = json.loads(json.dumps(first.state))
        out = self.read(first.end_offset, state)
        self.assert_isolated(out, first.end_offset, state, "ValueError")
        prefix, suffix = "ValueError: ", f" at offset {first.end_offset}"
        message = out.parse_error[len(prefix):-len(suffix)]
        self.assertEqual((len(message), message[-1]), (200, "…"))
        self.assertEqual(state, first.state)

    def test_codex_restart_returns_seed_and_no_output(self):
        usage = rec("token_usage_record", {"response_id": "r1", "usage": {
            "input_tokens": 1, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
            "output_tokens": 1, "reasoning_output_tokens": 0}})
        self.write(rollout(1) + [usage])
        out = self.read()
        self.assertTrue(out.restart)
        self.assertEqual((out.responses, out.rate_samples, out.end_offset), ([], [], 0))
        self.assertTrue(out.state["restarted"])
        self.assertTrue(out.state["decoder"]["index"]["append_only"])
        again = self.read(state=out.state)
        self.assertTrue(again.at_eof)
        self.assertEqual(len(again.rate_samples), 1)
        sliced = self.read(slice_bytes=len("".join(rollout(1))))
        self.assertTrue(sliced.restart)
        self.assertEqual(sliced.rate_samples, [])
        self.assertEqual(self.read(state=sliced.state).rate_samples, again.rate_samples)

    def test_bad_normalized_facts_drain_and_other_source_records_stay_isolated(self):
        cases = [(meta(cli_version=1), "DecoderFactError"),
                 (meta(originator={}), "DecoderFactError"),
                 (rec("response_item", {"type": "function_call", "name": 7,
                                        "call_id": "test", "arguments": "{}"}), "DecoderFactError"),
                 (rec("turn_context", {"model": 5}), "DecoderFactError"),
                 (rec("turn_context", {"cwd": 7}), "DecoderFactError"),
                 (rec("response_item", {"type": "function_call", "name": "exec_command",
                                        "call_id": 5, "arguments": "{}"}), "DecoderFactError"),
                 (rec("token_usage_record", {"response_id": 9, "usage": {"input_tokens": 1}}),
                  "DecoderFactError"),
                 (user(5), "TypeError"), (user(chr(0xd800)), "UnicodeEncodeError"),
                 (rec("token_usage_record", {"usage": {"input_tokens": "1"}}),
                  "TypeError")]
        for line, expected in cases:
            with self.subTest(expected=expected, line=line[:100]):
                self.write([line] if json.loads(line)["type"] == "session_meta" else [meta(), line])
                self.assert_isolated(self.read(), 0, {}, expected)
                client = self.reader._session.client
                self.write(rollout(1))
                self.assertTrue(self.read().at_eof)
                self.assertIs(self.reader._session.client, client)

    def test_bad_native_roles_directories_and_execution_ids_allow_the_next_file(self):
        def call(call_id):
            return rec("response_item", {"type": "function_call", "name": "exec_command",
                                         "arguments": '{"cmd":"pwd"}', "call_id": call_id})
        def output(text):
            return rec("response_item", {"type": "function_call_output", "call_id": 5, "output": text})

        message = {"type": "message", "content": []}
        cases = {
            "numeric role": [rec("response_item", dict(message, role=5))],
            "missing role": [rec("response_item", message)],
            "command cwd": [rec("turn_context", {"cwd": 7}), call("shell")],
            "foreground run id": [call(5), output("ok")],
            "command and run ids at completion": [call(5), output("Process exited with code 0\nOutput:\nok")],
            "command item id": [rec("event_msg", {"type": "item_completed",
                                 "item": {"type": "CommandExecution", "id": 5}})],
            "command id at exit": [call(5), rec("event_msg", {"type": "exec_command_end",
                                                              "call_id": 5, "exit_code": 0})],
        }
        good = self.path.with_name("rollout-good.jsonl")
        good.write_text("".join(rollout(1)))
        for case, lines in cases.items():
            with self.subTest(case=case), codex_reader(self.path.parent) as reader:
                def read(path):
                    return reader.read(path, 0, {}, Deadline(CYCLE), DEFAULTS["slice_bytes"], RESERVE,
                                       DEFAULTS["codex_s_per_mb"], DEFAULTS["admit_factor"], CYCLE,
                                       allowance=CYCLE - RESERVE)

                self.write([meta(), *lines])
                client = reader._session.open()
                self.assert_isolated(read(self.path), 0, {}, "DecoderFactError")
                process = client.process
                self.assertFalse(client._failed)
                self.assertIsNone(client.checkpoint)
                self.assertIsNone(client.restart)
                healthy = read(good)
                self.assertTrue(healthy.at_eof)
                self.assertEqual(len(healthy.responses), 1)
                self.assertIs(reader._session.client, client)
                self.assertIs(client.process, process)

    def test_process_matched_command_id_follows_the_producing_event(self):
        from obs.decoder.index import SourceParseError
        call = rec("response_item", {"type": "custom_tool_call", "call_id": "A", "name": "exec",
                                     "input": 'text(await tools.exec_command({cmd:"pwd"}));'})
        output = rec("response_item", {"type": "custom_tool_call_output", "call_id": "A", "output": [
            {"type": "input_text", "text": '{"chunk_id":"c","session_id":7,"output":""}'}]})
        good = self.path.with_name("rollout-good.jsonl")
        good.write_text("".join(rollout(1)))
        for early, item_id, corrupt, error in (
                (False, "i7", False, None), (False, 5, False, None),
                (False, "i7", True, decoder.DecoderError),
                (True, "i7", False, None), (True, 5, False, SourceParseError)):
            with self.subTest(early=early, item_id=item_id, corrupt=corrupt), codex_reader(self.path.parent) as reader:
                item = rec("event_msg", {"type": "item_completed", "started_at_ms": 1794562200000,
                           "completed_at_ms": 1794562200000, "item": {"type": "CommandExecution",
                           "id": item_id, "process_id": "7", "exit_code": 1}})
                self.write([meta(), *([item, call, output] if early else [call, output, item])])
                client = reader._session.open()
                objects = client._objects
                matched = []

                def observe(request):
                    for frame in objects(request):
                        for row in frame.get("execution", {}).get("commands", []):
                            if row["source"] == "item" and row["attribution"] == "process_id":
                                matched.append((frame["native_kind"], row["command_id"]))
                                if corrupt:
                                    row["command_id"] = 5
                        yield frame

                with mock.patch.object(client, "_objects", observe):
                    events = client.events(source_of(self.path), harness="codex", append_only=True)
                    if error is None:
                        list(events)
                        self.assertEqual(client.checkpoint["next_offset"], self.path.stat().st_size)
                    else:
                        with self.assertRaises(decoder.DecoderError) as caught:
                            list(events)
                        self.assertIs(type(caught.exception), error)
                        self.assertIsNone(client.checkpoint)
                        self.assertIsNone(client.restart)
                expected = (("response_item:custom_tool_call_output", item_id) if early
                            else ("event_msg:item_completed", "A#s7"))
                self.assertEqual(matched, [expected])
                self.assertIs(client._failed, corrupt)
                if error is SourceParseError:
                    process = client.process
                    self.assertTrue(list(client.events(source_of(good), harness="codex", append_only=True)))
                    self.assertIs(client.process, process)

    def test_missing_meter_event_kind_is_fatal_to_live_reader(self):
        self.write(rollout(1))
        client = self.reader._session.open()
        objects = client._objects

        def missing_kind(request, until):
            for value in objects(request, until):
                if value["object"] == "index_event":
                    del value["object"]
                yield value

        with mock.patch.object(client, "_objects", missing_kind), self.assertRaises(decoder.DecoderError) as caught:
            self.read()
        self.assertIs(type(caught.exception), decoder.DecoderError)
        self.assertTrue(client._failed)
        self.assertIsNone(client.checkpoint)

    def test_mapper_failure_and_expiry_roll_back_all_slices_and_close(self):
        lines = rollout(2)
        cut = len("".join(lines[:4]))
        self.write(lines)
        for error in (RuntimeError("mapper"), KeyError("mapper"), RecursionError("mapper depth"),
                      DeadlineExceeded("expired")):
            original = IndexAdapter.parse
            calls = []
            def parse(adapter, lines, state):
                calls.append(adapter)
                if len(calls) == 2:
                    raise error
                return original(adapter, lines, state)
            with self.subTest(error=error), mock.patch.object(IndexAdapter, "parse", parse):
                out = self.read(slice_bytes=cut)
                self.assertIsNone(self.reader._session.client)
                if isinstance(error, DeadlineExceeded):
                    self.assertTrue(out.cancelled)
                    self.assertEqual((out.state, out.end_offset, out.responses, out.rate_samples), ({}, 0, [], []))
                else:
                    self.assert_isolated(out, 0, {}, type(error).__name__, at=cut)

    def test_legacy_offset_and_concurrent_shrink_are_visible(self):
        self.write(rollout(1))
        with self.assertRaises(ValueError):
            self.read(offset=1)
        info = self.path.stat()
        self.write([meta()])
        with self.assertRaises(decoder.DecoderError):
            self.reader.read(self.path, 0, {}, Deadline(CYCLE), MB, RESERVE, 0.1, 2, CYCLE,
                             allowance=CYCLE, info=info)


    def test_a_slice_no_cycle_could_admit_is_a_configuration_error(self):
        self.write(rollout(1))
        with self.assertRaises(ValueError):
            self.read(slice_bytes=10 * MB, s_per_mb=10.0)


def claude_env(home):
    return {"PATH": os.defpath, "HOME": str(home)}


def source_of(path):
    info = path.stat()
    return {"path": str(path), "size": info.st_size,
            "identity": {"device": info.st_dev, "inode": info.st_ino}}


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def reader(self):
        return readers.ClaudeReader(claude_env(self.home), CHECKOUT, decoder.pinned_revision(CHECKOUT),
                                    [{"harness": "claude-code", "path": str(self.home)}], declaration=DECLARATIONS['claude-code'])

    def deadline(self):
        return Deadline(CYCLE, clock=fixed()[1])

    def test_claude_resume_equals_full(self):
        data = (NATIVE / "original-029.jsonl").read_bytes()
        cut = len(b"".join(data.splitlines(keepends=True)[:2]))
        path = self.home / "original-029.jsonl"
        with self.reader() as reader:
            path.write_bytes(data)
            client = reader._session.open()
            with mock.patch.object(client, "_objects", wraps=client._objects) as wire:
                whole = reader.read(path, source_of(path), {}, self.deadline(), RESERVE, 0.0)
                self.assertNotIn("append_only", wire.call_args.args[0])
        path.unlink()
        with self.reader() as reader:
            path.write_bytes(data[:cut])
            first = reader.read(path, source_of(path), {}, self.deadline(), RESERVE, 0.0)
            self.assertEqual((first.end_offset, first.at_eof), (cut, True))
            path.write_bytes(data)
            second = reader.read(path, source_of(path), first.state, self.deadline(), RESERVE, 0.0)
        self.assertEqual((second.end_offset, second.at_eof), (len(data), True))
        self.assertEqual(whole.end_offset, len(data))
        # A later tuple for the same response id supersedes the earlier one.
        latest = {item[0]: item for item in first.responses + second.responses}
        self.assertEqual(latest, {item[0]: item for item in whole.responses})
        self.assertEqual([item[0] for item in whole.responses], ["req_1", "req_2"])
        self.assertEqual(whole.responses[0][2:], (2 + 24083 + 24841 + 573, 2 + 24083 + 24841))

    def test_claude_skips_file_when_estimate_exceeds_budget(self):
        path = self.home / "s.jsonl"
        path.write_bytes((NATIVE / "original-029.jsonl").read_bytes())
        state = {"decoder": {"next_offset": 7}}
        with mock.patch.object(readers, "IndexClient") as factory, self.reader() as reader:
            out = reader.read(path, source_of(path), state, self.deadline(), RESERVE,
                              CYCLE - RESERVE + 0.01)
        factory.assert_not_called()
        self.assertEqual((out.at_eof, out.cancelled, out.end_offset, out.responses), (False, False, 7, []))
        self.assertEqual(out.state, state)
        self.assertIsNot(out.state, state)  # a copy: the caller's state is never shared

    def test_claude_deadline_keeps_checkpoint(self):
        path = self.home / "s.jsonl"
        path.write_bytes((NATIVE / "original-029.jsonl").read_bytes())
        state = {"decoder": {"next_offset": 7, "next_line": 2, "digest": "0" * 64, "index": {}},
                 "consumer": {"seq": 1}}
        saved = json.loads(json.dumps(state))
        clients = []

        class Expiring:
            checkpoint = restart = None

            def __init__(self, *args, **kwargs):
                self.untils, self.exited = [], False
                clients.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.exited = True

            def events(self, source, *, until=None, harness=None, append_only=False):
                self.untils.append(until)
                raise DeadlineExceeded("expired")
                yield

        with mock.patch.object(readers, "IndexClient", Expiring), self.reader() as reader:
            before = time.monotonic()
            out = reader.read(path, source_of(path), state, self.deadline(), RESERVE, 1.0)
            self.assertEqual((out.cancelled, out.at_eof, out.end_offset), (True, False, 7))
            self.assertEqual(out.state, saved)
            self.assertEqual(state, saved)
            self.assertIsNot(out.state, state)
            self.assertTrue(clients[0].exited)
            until = clients[0].untils[0]
            self.assertTrue(before + CYCLE - RESERVE <= until <= time.monotonic() + CYCLE - RESERVE)
            reader.read(path, source_of(path), state, self.deadline(), RESERVE, 1.0)
            self.assertEqual(len(clients), 2)

    def test_claude_subagent_parent(self):
        child = {"sessionId": "s1", "agentId": "ab12", "isSidechain": True, "cwd": "/checkout",
                 "entrypoint": "cli"}
        lines = [
            {"type": "user", "timestamp": "2026-09-18T10:00:00.000Z", "uuid": "u1",
             "message": {"role": "user", "content": [{"type": "text", "text": "do it"}]}, **child},
            {"type": "assistant", "timestamp": "2026-09-18T10:00:05.000Z", "uuid": "a1",
             "requestId": "req_9", "apiBlockIndex": 0, "message": {
                 "role": "assistant", "model": "claude-fable-5-1",
                 "content": [{"type": "text", "text": "done"}],
                 "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3,
                           "cache_read_input_tokens": 4, "output_tokens": 5}}, **child}]
        path = self.home / "agent-ab12.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        with self.reader() as reader:
            out = reader.read(path, source_of(path), {}, self.deadline(), RESERVE, 0.0)
        self.assertEqual(out.sessions, [("agent-ab12", "s1")])
        self.assertEqual(out.responses, [("req_9", out.responses[0][1], 14, 9)])


if __name__ == "__main__":
    unittest.main()
