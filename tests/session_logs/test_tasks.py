"""Task evidence tiers: hook denials and success in CA, a stamp in CT1 and attempts in CT3."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest

from obs.session_logs import _place as sp
from support.hq_homes import hq_path
from support.session_logs_harness import read_place, read_places
from obs.session_logs import _sessions as ss
from obs.session_logs import _tasks as tasks_evidence
from support.session_logs_harness import FIXTURES, PATHS, TD, build_index, cli_env, materialize, ref_of, \
    write_task_fixture
from obs.session_logs._lines import ref

CT1_ID = "c0000000-0000-4000-8000-000000000022"
CT3_ID = "c0000000-0000-4000-8000-000000000024"
CA_ID = "c0000000-0000-4000-8000-00000000000a"


def ms(iso):
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def td_task():
    return json.loads((FIXTURES / TD).read_text())["task"]


def bare_task(task_id, created="2026-10-01T00:00:00Z"):
    return {"id": task_id, "created": created, "notes": []}


def by_ref(found):
    return {entry["ref"]: entry for entry in found}


class FixtureIndex:
    """A fixture home materialized and indexed, with its task rows and paired calls."""

    def __init__(self, test, home_name, task_id):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = materialize(home_name, self.tmp)
        self.roots = sp.roots({"HOME": str(self.home), "PATH": hq_path()})
        now = int(time.time() * 1000)
        build_index(test, self.home, self.tmp / "state", now)
        facts = sp.read_index(self.tmp / "state" / "obs", now, self.roots, [task_id])
        test.assertEqual(facts.state, "used")
        self.rows = facts.task_rows[task_id]

    def calls(self, *shorts):
        records = []
        for short in shorts:
            path = self.home / PATHS[short].split("/", 1)[1]
            records += read_place(sp.place_of(path, self.roots)).records
        return tasks_evidence.paired_calls(records)


def inline_call(call_id, command, is_error, session="s-inline"):
    """A paired Bash call and its result, as the records readers build them."""
    call = {"ref": f"claude:projects/-w-x/{session}.jsonl#L2#0", "role": "tool_call",
            "session": session,
            "call": {"id": call_id, "tool": "Bash", "peer": f"claude:projects/-w-x/{session}.jsonl#L3#0",
                     "command": command}}
    result = {"ref": f"claude:projects/-w-x/{session}.jsonl#L3#0", "role": "tool_output",
              "session": session,
              "call": {"id": call_id, "peer": call["ref"], "is_error": is_error}}
    return call, result


def row(call_id, status, task_id="zz-000001", verb="start", session="s-inline", at_ms=1000):
    return {"file_id": 1, "harness": "claude-code", "session_id": session, "call_id": call_id,
            "seq": 0, "at_ms": at_ms, "verb": verb, "task_id": task_id, "status": status}


class StampTests(unittest.TestCase):
    def test_stamp_from_notes_field_path(self):
        found = tasks_evidence.evidence(td_task(), [], {})
        self.assertEqual(found, [{
            "kind": "provenance_stamp", "session": CT1_ID, "harness": "claude-code",
            "ref": "zz-000021@2026-10-12T12:00:30Z", "at_ms": ms("2026-10-12T12:00:30+00:00"),
            "basis": "harness_session"}])

    def test_stamp_ignores_the_session_source_value(self):
        """The reader does not depend on harness_session_source (TD's is the real CLI value)."""
        task = td_task()
        for source in ("CLAUDE_CODE_SESSION_ID", "native", None):
            task["notes"][0]["harness_session_source"] = source
            self.assertEqual([e["session"] for e in tasks_evidence.evidence(task, [], {})], [CT1_ID])

    def test_stamp_splits_at_the_first_colon(self):
        task = bare_task("zz-000002")
        task["notes"] = [{"at": "2026-10-12T12:00:00Z", "text": "x",
                          "harness_session": "codex:01900000-0000:7000"}]
        entry, = tasks_evidence.evidence(task, [], {})
        self.assertEqual((entry["harness"], entry["session"]), ("codex", "01900000-0000:7000"))

    def test_unstamped_note_gives_nothing(self):
        task = bare_task("zz-000002")
        task["notes"] = [{"at": "2026-10-12T12:00:00Z", "text": "x"},
                         {"at": "2026-10-12T12:00:01Z", "text": "y", "harness_session": None}]
        self.assertEqual(tasks_evidence.evidence(task, [], {}), [])

    def test_malformed_stamp_fails(self):
        for value in ("no-colon", ":id", "claude-code:", 7):
            task = bare_task("zz-000002")
            task["notes"] = [{"at": "2026-10-12T12:00:00Z", "text": "x", "harness_session": value}]
            with self.subTest(value=value), self.assertRaises(tasks_evidence.TasksFailed):
                tasks_evidence.evidence(task, [], {})

    def test_earliest_ms(self):
        self.assertEqual(tasks_evidence.earliest_ms(td_task()), ms("2026-10-12T11:30:00+00:00"))

    def test_earliest_ms_takes_an_earlier_note(self):
        task = bare_task("zz-000002", created="2026-10-12T11:30:00Z")
        task["notes"] = [{"at": "2026-10-12T11:00:00Z", "text": "imported"}]
        self.assertEqual(tasks_evidence.earliest_ms(task), ms("2026-10-12T11:00:00+00:00"))
        self.assertEqual(tasks_evidence.earliest_ms(bare_task("zz-000002")),
                         ms("2026-10-01T00:00:00+00:00"))

    def test_bad_times_fail(self):
        for created in (None, "yesterday", "2026-10-12T11:30:00"):
            with self.subTest(created=created), self.assertRaises(tasks_evidence.TasksFailed):
                tasks_evidence.earliest_ms(bare_task("zz-000002", created=created))


class FixtureCommandTests(unittest.TestCase):
    def test_ca_park_success_and_hook_denial(self):
        """SL2: CA:8 is a successful park from an `ok` row; CA:4 (denied by a hook, result
        CA:7 is_error) is an unsuccessful attempt, whose row is `unknown`."""
        fx = FixtureIndex(self, "home", "zz-000001")
        found = by_ref(tasks_evidence.evidence(bare_task("zz-000001"), fx.rows, fx.calls("CA")))
        success = found[ref_of("CA:8#0")]
        self.assertEqual((success["kind"], success["basis"], success["session"], success["verb"],
                          success["index_status"], success["result"]),
                         ("successful_task_command", "index_status", CA_ID, "park", "ok",
                          ref_of("CA:9#0")))
        attempt = found[ref_of("CA:4#0")]
        self.assertEqual((attempt["kind"], attempt["basis"], attempt["index_status"],
                          attempt["result"], attempt["is_error"]),
                         ("unsuccessful_task_command", "result_is_error", "unknown",
                          ref_of("CA:7#0"), True))
        self.assertEqual(set(found), {ref_of("CA:4#0"), ref_of("CA:8#0")})  # CA:10 is a copy

    def test_ct3_chain_errors_stay_uncertain(self):
        """SL11 Question C: the lone failing start is an attempt; both chains are task_command;
        CT1's stamp ranks first."""
        fx = FixtureIndex(self, "turns", "zz-000021")
        found = tasks_evidence.evidence(td_task(), fx.rows, fx.calls("CT1", "CT2", "CT3"))
        self.assertEqual([(e["kind"], e["ref"]) for e in found], [
            ("provenance_stamp", "zz-000021@2026-10-12T12:00:30Z"),
            ("unsuccessful_task_command", ref_of("CT3:2#0")),
            ("task_command", ref_of("CT3:4#0")),
            ("task_command", ref_of("CT3:6#0"))])
        attempt = found[1]
        self.assertEqual((attempt["session"], attempt["basis"], attempt["result"]),
                         (CT3_ID, "result_is_error", ref_of("CT3:3#0")))
        for entry, result in zip(found[2:], ("CT3:5#0", "CT3:7#0")):
            self.assertEqual((entry["basis"], entry["index_status"], entry["is_error"],
                              entry["result"]), ("chain", "unknown", True, ref_of(result)))


class InlineCommandTests(unittest.TestCase):
    def classify(self, status, command, is_error, call_id="c1"):
        calls = tasks_evidence.paired_calls(list(inline_call(call_id, command, is_error)))
        entry, = tasks_evidence.evidence(bare_task("zz-000001"), [row(call_id, status)], calls)
        return entry["kind"], entry["basis"]

    def test_indexed_failed_on_a_chain_is_uncertain(self):
        self.assertEqual(self.classify("failed", "tasks start zz-000001 && false", False),
                         ("task_command", "chain"))

    def test_indexed_failed_single_segment_is_an_attempt(self):
        self.assertEqual(self.classify("failed", "tasks start zz-000001", False),
                         ("unsuccessful_task_command", "index_status"))
        self.assertEqual(self.classify("failed", "TASKS_X=1 tasks start zz-000001", False),
                         ("unsuccessful_task_command", "index_status"))

    def test_ok_row_is_success_even_on_a_chain(self):
        """obs gives an all-&& chain the call's status; its `ok` is sound."""
        self.assertEqual(self.classify("ok", "cd /w && tasks start zz-000001", False),
                         ("successful_task_command", "index_status"))

    def test_unknown_rows(self):
        self.assertEqual(self.classify("unknown", "tasks start zz-000001; echo x", False),
                         ("task_command", "chain"))
        self.assertEqual(self.classify("unknown", "tasks start zz-000001", False),
                         ("task_command", "uncertain_status"))

    def test_pending_single_segment_has_no_result(self):
        call, _result = inline_call("c1", "tasks start zz-000001", False)
        call["call"]["peer"] = None
        calls = tasks_evidence.paired_calls([call])
        entry, = tasks_evidence.evidence(bare_task("zz-000001"), [row("c1", "unknown")], calls)
        self.assertEqual((entry["kind"], entry["basis"], entry["result"], entry["is_error"]),
                         ("task_command", "no_result", None, None))

    def test_unread_call(self):
        """Without the call's record only `ok` is decided; the ref is unknown."""
        found = tasks_evidence.evidence(bare_task("zz-000001"),
                                        [row("c1", "ok"), row("c2", "failed", at_ms=2000)], {})
        self.assertEqual([(e["kind"], e["basis"], e["ref"]) for e in found],
                         [("successful_task_command", "index_status", None),
                          ("task_command", "call_unread", None)])

    def test_call_without_command(self):
        call, result = inline_call("c1", None, True)
        del call["call"]["command"]
        calls = tasks_evidence.paired_calls([call, result])
        entry, = tasks_evidence.evidence(bare_task("zz-000001"), [row("c1", "failed")], calls)
        self.assertEqual((entry["kind"], entry["basis"]), ("task_command", "no_command"))

    def test_other_tasks_rows_are_refused(self):
        with self.assertRaises(ValueError):
            tasks_evidence.evidence(bare_task("zz-000001"), [row("c1", "ok", task_id="zz-000002")], {})

    def test_paired_calls_skip_copies_and_results(self):
        call, result = inline_call("c1", "tasks start zz-000001", True)
        copy = {**call, "ref": "claude:projects/-w-x/s-inline.jsonl#L9#0", "copy": "request_blob",
                "call": {**call["call"], "peer": None}}
        for order in ([call, result, copy], [copy, call, result]):
            calls = tasks_evidence.paired_calls(order)
            self.assertEqual(list(calls), [("s-inline", "c1")])
            self.assertIs(calls["s-inline", "c1"][0], call)
            self.assertIs(calls["s-inline", "c1"][1], result)

    def test_command_entries_carry_seq(self):
        """Two `tasks` segments of one all-&& call are two rows, told apart by seq."""
        calls = tasks_evidence.paired_calls(list(inline_call(
            "c1", "tasks start zz-000001 && tasks note zz-000001 'review: x'", False)))
        rows = [row("c1", "ok"), {**row("c1", "ok", verb="review"), "seq": 1}]
        found = tasks_evidence.evidence(bare_task("zz-000001"), rows, calls)
        self.assertEqual([(e["verb"], e["seq"]) for e in found], [("start", 0), ("review", 1)])

    def test_repeated_rows_are_one_command(self):
        """A duplicate file's rows repeat the original's session, call id and seq."""
        calls = tasks_evidence.paired_calls(list(inline_call("c1", "tasks start zz-000001", False)))
        found = tasks_evidence.evidence(bare_task("zz-000001"),
                                        [row("c1", "ok"), {**row("c1", "ok"), "file_id": 2}], calls)
        self.assertEqual(len(found), 1)

    def test_codex_exec_call_has_no_command(self):
        """XC:5 is a Codex `exec` (code-mode) call: its shell command is inside a script, so
        the reader records none and a failed row from it is task_command / no_command."""
        home = materialize("home", Path(self.enterContext(tempfile.TemporaryDirectory())))
        path = home / PATHS["XC"].split("/", 1)[1]
        place = sp.place_of(path, sp.roots({"HOME": str(home), "PATH": hq_path()}))
        read = read_place(place)
        calls = tasks_evidence.paired_calls(read.records)
        xc = "01900000-0000-7000-8000-0000000000c1"
        record, result = calls[xc, "call_fx_file"]
        self.assertEqual((record["call"]["tool"], "command" in record["call"]), ("exec", False))
        entry, = tasks_evidence.evidence(
            bare_task("zz-0000f1"),
            [{**row("call_fx_file", "failed", task_id="zz-0000f1", session=xc), "harness": "codex"}],
            calls)
        self.assertEqual((entry["kind"], entry["basis"], entry["ref"], entry["result"]),
                         ("task_command", "no_command", ref_of("XC:5"), ref_of("XC:6")))


A_ID = "c0000000-0000-4000-8000-0000000000a1"
B_ID = "c0000000-0000-4000-8000-0000000000b1"


def claude_line(kind, uuid, at, session, content, **extra):
    message = {"role": kind, "content": content}
    if kind == "assistant":
        message.update(model="claude-model-a", id=f"msg_{uuid}")
    return {"type": kind, "uuid": uuid, "timestamp": at, "sessionId": session,
            "message": message, **extra}


def started_task(session):
    """The lines both files of a resume pair hold: a prompt, `tasks start` and its result."""
    return [
        claude_line("user", "u1", "2026-10-12T09:00:00.000Z", session, "claim it",
                    origin={"kind": "human"}),
        claude_line("assistant", "u2", "2026-10-12T09:00:05.000Z", session,
                    [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                      "input": {"command": "tasks start zz-000001"}}]),
        claude_line("user", "u3", "2026-10-12T09:00:06.000Z", session,
                    [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "{}"}])]


class CopiedHistoryTests(unittest.TestCase):
    """R36: a resumed session's copied `tasks start` is not its own command; a tie keeps each
    session's record."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def read(self, session, lines):
        path = self.home / ".claude" / "projects" / "-w-x" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
        place = sp.place_of(path, sp.roots({"HOME": str(self.home), "PATH": hq_path()}))
        return read_place(place)

    def pair(self, b_at):
        """A's own lines are at 10:00 and 10:20; B's own line at `b_at`."""
        a = self.read(A_ID, started_task(A_ID) + [claude_line(
            "user", a_uuid, a_at, A_ID, "next", origin={"kind": "human"})
            for a_uuid, a_at in (("a4", "2026-10-12T10:00:00.000Z"),
                                 ("a5", "2026-10-12T10:20:00.000Z"))])
        b = self.read(B_ID, started_task(B_ID) + [claude_line(
            "user", "b4", b_at, B_ID, "resumed", origin={"kind": "human"})])
        a, b = read_places([a.place, b.place])
        rows = [row("toolu_1", "ok", session=A_ID), row("toolu_1", "ok", session=B_ID)]
        calls = tasks_evidence.paired_calls(a.records + b.records)
        return a, b, tasks_evidence.evidence(bare_task("zz-000001"), rows, calls)

    def test_resume_copy_gives_one_ownership_entry(self):
        a, b, found = self.pair("2026-10-12T11:00:00.000Z")  # B's own line is later: B resumed A
        self.assertEqual(by_ref(b.records)[ref(b.place, 2, 0)]["copy"], "resume_history")
        self.assertEqual([(e["kind"], e["session"], e["basis"], e["ref"], e["original"])
                          for e in found], [
            ("successful_task_command", A_ID, "index_status", ref(a.place, 2, 0), None),
            ("task_command", B_ID, "copy", ref(b.place, 2, 0), ref(a.place, 2, 0))])
        self.assertEqual((found[1]["result"], found[1]["is_error"]), (None, None))

    def test_ambiguous_pair_keeps_each_sessions_record(self):
        a, b, found = self.pair("2026-10-12T10:10:00.000Z")  # interleaved: a tie
        self.assertEqual(by_ref(b.records)[ref(b.place, 2, 0)]["copy"], "ambiguous")
        self.assertEqual([(e["kind"], e["session"], e["ref"], e["result"]) for e in found], [
            ("successful_task_command", A_ID, ref(a.place, 2, 0), ref(a.place, 3, 0)),
            ("successful_task_command", B_ID, ref(b.place, 2, 0), ref(b.place, 3, 0))])


class SingleSegmentTests(unittest.TestCase):
    def test_single_tasks_segment(self):
        for command, expected in (("tasks start zz-000001", True),
                                  ("TASKS_X=1 tasks park zz-000001 'x'", True),
                                  ("false && tasks start zz-000001", False),
                                  ("tasks start zz-000001 && false", False),
                                  ("tasks start zz-000001 | cat", False),
                                  ("echo $X", False),
                                  ("git status", False)):
            with self.subTest(command=command):
                self.assertIs(tasks_evidence.single_tasks_segment(command), expected)


STUB = "#!/bin/sh\n{body}\n"


class ReadTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def stub_env(self, body):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "tasks").write_text(STUB.format(body=body))
        (bin_dir / "tasks").chmod(0o755)
        return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(self.tmp)}

    def test_read_task_through_the_cli(self):
        env = cli_env(self.tmp, self.tmp / "state", write_task_fixture(self.tmp / "tasks.json"))
        self.assertEqual(tasks_evidence.read_task("zz-000021", env), td_task())
        logged = [json.loads(line) for line in Path(env["TASK_LOG"]).read_text().splitlines()]
        self.assertEqual([entry["argv"] for entry in logged], [["show", "zz-000021", "--json"]])

    def test_read_task_failure_raises(self):
        with self.assertRaises(tasks_evidence.TasksFailed) as caught:
            tasks_evidence.read_task("zz-000021", self.stub_env("echo nope >&2; exit 1"))
        self.assertIn("nope", str(caught.exception))

    def test_read_task_refuses_bad_documents(self):
        for body in ("echo not json", "echo '[]'", "echo '{\"task\": null}'",
                     "echo '{\"task\": {\"id\": \"zz-000022\"}}'", "echo '{\"warnings\": []}'"):
            with self.subTest(body=body), self.assertRaises(tasks_evidence.TasksFailed):
                tasks_evidence.read_task("zz-000021", self.stub_env(body))

    def test_read_task_without_tasks_on_path(self):
        with self.assertRaises(tasks_evidence.TasksFailed):
            tasks_evidence.read_task("zz-000021", {"PATH": str(self.tmp / "empty"),
                                                   "HOME": str(self.tmp)})


if __name__ == "__main__":
    unittest.main()
