from support.harness_metadata import DECLARATIONS
import json
import unittest

from datetime import datetime
from obs import decoder
from obs.harness.index import IndexAdapter
from support.index_facts import CORPUS, frames, source, wire_client
import hashlib
from support.evidence_rows import final


def rec(kind, ts="2026-09-18T10:00:00.000Z", **fields):
    base = {"type": kind, "timestamp": ts, "sessionId": "s1", "cwd": "/checkout",
            "entrypoint": "cli", "isSidechain": False, "uuid": fields.pop("uuid", kind)}
    base.update(fields)
    return json.dumps(base) + "\n"


def assistant(req, blocks, usage, ts, model="claude-fable-5-1", index_=0, **fields):
    return rec("assistant", ts, requestId=req, apiBlockIndex=index_,
               message={"role": "assistant", "model": model, "content": blocks,
                        "usage": usage}, **fields)


USAGE = {"input_tokens": 2, "cache_creation_input_tokens": 24083,
         "cache_read_input_tokens": 24841, "output_tokens": 573,
         "output_tokens_details": {"thinking_tokens": 371}}


def fixture():
    return [
        rec("attachment", attachment={"type": "skill_listing", "content": "x" * 100}),
        rec("attachment", attachment={"type": "prompt_snapshot",
                                      "systemPrompt": ["a" * 10, "b" * 20]}),
        rec("attachment", attachment={"type": "instructions", "files": [
            {"path": "/home/u/CLAUDE.md", "type": "User", "content": "c" * 30}]}),
        rec("user", message={"role": "user", "content": [
            {"type": "text", "text": "hello there"}]}),
        assistant("req_1", [{"type": "thinking", "signature": "sig"},
                            {"type": "text", "text": "hi"},
                            {"type": "tool_use", "id": "toolu_1", "name": "Bash",
                             "input": {"command": "git commit -m x"}}], USAGE,
                  "2026-09-18T10:00:05.000Z"),
        assistant("req_1", [{"type": "text", "text": "more"}], USAGE,
                  "2026-09-18T10:00:06.000Z", index_=1),
        rec("user", "2026-09-18T10:00:07.000Z",
            message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": "ok" * 50, "is_error": False}]},
            toolUseResult={"interrupted": False, "stdout": "ok" * 50}),
        rec("user", "2026-09-18T10:12:00.000Z", isCompactSummary=True,
            message={"role": "user", "content": [
                {"type": "text", "text": "summary " * 10}]}),
        assistant("req_2", [{"type": "text", "text": "after"}],
                  {"input_tokens": 100, "cache_creation_input_tokens": 0,
                   "cache_read_input_tokens": 0, "output_tokens": 5},
                  "2026-09-18T10:12:10.000Z"),
    ]


def run(lines, state=None):
    """Map the already accepted normalized export for these original input bytes."""
    state = {} if state is None else state
    digest = hashlib.sha256(''.join(lines).encode()).hexdigest()
    matches = [name for name, case in CORPUS['cases'].items()
               if case['control']['sha256'] == digest and name.startswith(
                   'original-parent-' if state.get('parent_session') else 'original-')
               and (state.get('parent_session') or not name.startswith('original-parent-'))]
    if len(matches) != 1:
        raise AssertionError(f'original input has no unique pinned normalized sample: {digest}: {matches}')
    # These original fragments are independent exported requests, not append checkpoints.
    state.pop('decoder', None)
    adapter = IndexAdapter(wire_client([frames(matches[0])]), source(), declaration=DECLARATIONS['claude-code'])
    return list(adapter.parse([], state)), state


def session_rows(state):
    return IndexAdapter(None, None, declaration=DECLARATIONS['claude-code']).session_rows(state)


def at_ms(value):
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() * 1000)


class ClaudeAdapterTests(unittest.TestCase):
    def test_timestamp_free_metadata_is_skipped(self):
        metadata = json.dumps({"type": "ai-title", "sessionId": "s1",
                               "aiTitle": "private title"}) + "\n"
        rows, state = run([metadata, *fixture()])
        self.assertEqual(len([row for row in rows if row["table"] == "turns"]), 2)
        self.assertEqual(len(session_rows(state)), 1)

    def test_session_free_file_history_is_skipped(self):
        history = json.dumps({"type": "file-history-delta",
                              "timestamp": "2026-09-18T10:00:00.000Z",
                              "messageId": "u1", "backup": {}}) + "\n"
        rows, state = run([history, *fixture()])
        self.assertEqual(len([row for row in rows if row["table"] == "turns"]), 2)
        self.assertEqual(len(session_rows(state)), 1)

    def test_message_id_identifies_assistant_without_request_id(self):
        record = json.loads(assistant(
            "req_1", [{"type": "text", "text": "ok"}], USAGE,
            "2026-09-18T10:00:05.000Z"))
        record.pop("requestId")
        record["message"]["id"] = "msg_1"
        rows, _ = run([json.dumps(record) + "\n"])
        turn = next(row for row in rows if row["table"] == "turns")
        self.assertEqual(turn["response_id"], "msg_1")

    def test_turns_collapse_per_request_and_normalize(self):
        rows, state = run(fixture())
        turns = [r for r in rows if r["table"] == "turns"]
        self.assertEqual([t["response_id"] for t in turns], ["req_1", "req_2"])
        t = turns[0]
        self.assertEqual((t["context_tokens"], t["cached_tokens"],
                          t["thinking_tokens"]), (48926, 24841, 371))
        self.assertEqual(t["output_text_bytes"],
                         len("hi") + len("more")
                         + len(json.dumps({"command": "git commit -m x"})))
        self.assertEqual(t["prompt_bytes"], len("hello there"))
        self.assertTrue(turns[1]["after_compaction"])
        self.assertFalse(t["after_compaction"])

    def test_tool_calls_and_injections(self):
        rows, _ = run(fixture())
        calls = [r for r in rows if r["table"] == "tool_calls"]
        self.assertEqual(calls[0]["tool"], "Bash")
        self.assertEqual(calls[0]["result_bytes"], 100)
        inj = [r for r in rows if r["table"] == "injections"]
        kinds = sorted((i["kind"], i["piece_index"], i["bytes"]) for i in inj)
        self.assertIn(("prompt_snapshot", 1, 20), kinds)
        self.assertIn(("skill_listing", 0, 100), kinds)
        self.assertEqual([i["source"] for i in inj if i["kind"] == "instructions"],
                         ["/home/u/CLAUDE.md"])
        self.assertTrue(all(i["response_id"] == "req_1" for i in inj
                            if i["kind"] != "compact_summary"))
        self.assertEqual([i["response_id"] for i in inj
                          if i["kind"] == "compact_summary"], ["req_2"])

    def test_hook_injections_carry_the_hook_command(self):
        lines = [
            rec("attachment", attachment={"type": "hook_blocking_error",
                                          "hookEvent": "Stop",
                                          "blockingError": {"blockingError": "blocked",
                                                            "command": "~/src/ops/hooks/guard"}}),
            rec("attachment", attachment={"type": "hook_success",
                                          "hookEvent": "SessionStart",
                                          "command": "~/src/ops/hooks/open", "content": ""}),
            rec("attachment", attachment={"type": "hook_non_blocking_error",
                                          "hookEvent": "PostToolUse",
                                          "command": "~/src/ai/hooks/paths", "stderr": "gone"}),
            rec("attachment", attachment={"type": "hook_additional_context",
                                          "hookEvent": "UserPromptSubmit",
                                          "content": ["ctx"]}),
            assistant("req_1", [{"type": "text", "text": "x"}], USAGE,
                      "2026-09-18T10:00:05.000Z"),
        ]
        rows, _ = run(lines)
        inj = {r["kind"]: r for r in rows if r["table"] == "injections"}
        self.assertEqual(inj["hook_blocking_error"]["source"], "~/src/ops/hooks/guard")
        self.assertEqual(inj["hook_success"]["source"], "~/src/ops/hooks/open")
        self.assertEqual(inj["hook_non_blocking_error"]["source"], "~/src/ai/hooks/paths")
        self.assertIsNone(inj["hook_additional_context"]["source"])
        bare = [rec("attachment", attachment={"type": "hook_blocking_error",
                                              "hookEvent": "Stop",
                                              "blockingError": {"blockingError": "blocked"}}),
                assistant("req_1", [{"type": "text", "text": "x"}], USAGE,
                          "2026-09-18T10:00:05.000Z")]
        rows, _ = run(bare)
        inj = [r for r in rows if r["table"] == "injections"]
        self.assertIsNone(inj[0]["source"])

    def test_a_delivered_child_notice_is_an_injection_and_not_a_human_turn(self):
        notice = ("<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n"
                  "<summary>Agent \"review\" finished</summary>\n</task-notification>")
        rows, state = run([
            rec("user", "2026-09-18T10:00:00.000Z", uuid="u1", message={"role": "user", "content": notice},
                origin={"kind": "task-notification"}),
            rec("user", "2026-09-18T10:00:01.000Z", uuid="u2", message={"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>x</system-reminder>"}]}),
            assistant("req_1", [{"type": "text", "text": "ok"}], USAGE, "2026-09-18T10:00:05.000Z"),
        ])
        inj = [r for r in rows if r["table"] == "injections"]
        self.assertEqual([(i["kind"], i["source"], i["bytes"], i["response_id"]) for i in inj],
                         [("user_injection:<task-notification>", "<task-notification>",
                           len(notice), "req_1")])
        self.assertEqual(session_rows(state)[0]["human_turns"], 0)

    def test_fifteen_pieces_before_first_response_are_all_retained(self):
        lines = [rec("attachment", attachment={"type": f"kind{i}", "content": "z"})
                 for i in range(15)]
        lines.append(assistant("req_1", [{"type": "text", "text": "x"}], USAGE,
                               "2026-09-18T10:00:05.000Z"))
        rows, _ = run(lines)
        inj = [r for r in rows if r["table"] == "injections"]
        self.assertEqual(len(inj), 15)
        self.assertEqual(len({(i["record_offset"], i["piece_index"]) for i in inj}), 15)

    def test_split_and_whole_parses_store_identical_rows(self):
        lines = fixture()
        rows1, state = run(lines[:5])
        self.assertEqual([r["response_id"] for r in rows1 if r["table"] == "turns"],
                         ["req_1"])
        rows2, state = run(lines[5:], state)
        self.assertEqual([(r["response_id"], r["seq"]) for r in rows2
                          if r["table"] == "turns"], [("req_1", 1), ("req_2", 2)])
        whole, _ = run(lines)
        final = {r["response_id"]: r for r in rows1 + rows2 if r["table"] == "turns"}
        self.assertEqual(final,
                         {r["response_id"]: r for r in whole if r["table"] == "turns"})
        s = session_rows(state)[0]
        self.assertEqual((s["human_turns"], s["assistant_msgs"], s["compactions"],
                          s["commits"]), (1, 3, 1, 1))
        self.assertEqual(s["model_first"], "claude-fable-5-1")
        self.assertTrue(s["interactive"])
        self.assertEqual(s["waits"], [])

    def test_pending_question_state_holds_no_tool_input(self):
        q = [{"question": "Which approach?", "header": "Approach",
              "options": [{"label": "Views (Recommended)", "description": "d"},
                          {"label": "Tables", "description": "d"}]}]
        lines = [assistant("req_1", [
            {"type": "tool_use", "id": "toolu_q", "name": "AskUserQuestion",
             "input": {"questions": q}}], USAGE, "2026-09-18T10:00:05.000Z")]
        rows, state = run(lines)
        self.assertNotIn("Which approach?", json.dumps(state))
        self.assertNotIn("Views", json.dumps(state))
        answer = rec("user", "2026-09-18T10:00:09.000Z",
                     message={"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": "toolu_q",
                          "content": "ok"}]},
                     toolUseResult={"questions": q,
                                    "answers": {"Which approach?":
                                                "Views (Recommended)"}})
        rows, state = run([answer], state)
        s = session_rows(state)[0]
        self.assertEqual((s["questions"], s["questions_with_rec"], s["rec_accepted"]),
                         (1, 1, 1))

    def test_question_scoring_reads_answers_without_duplicated_questions(self):
        q = [{"question": "Which approach?", "options": [
            {"label": "Views (Recommended)"}, {"label": "Tables"}]}]
        _, state = run([assistant("req_1", [
            {"type": "tool_use", "id": "toolu_q", "name": "AskUserQuestion",
             "input": {"questions": q}}], USAGE, "2026-09-18T10:00:05.000Z")])
        answer = rec("user", "2026-09-18T10:00:09.000Z",
                     message={"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": "toolu_q",
                          "content": "ok"}]},
                     toolUseResult={"answers": {"Which approach?": "Views"}})
        run([answer], state)
        s = session_rows(state)[0]
        self.assertEqual((s["questions_with_rec"], s["rec_accepted"],
                          s["rec_free_text"]), (1, 1, 0))

    def test_question_result_updates_the_owning_session(self):
        q = [{"question": "Which approach?", "options": [
            {"label": "Views (Recommended)"}, {"label": "Tables"}]}]
        _, state = run([assistant("req_1", [
            {"type": "tool_use", "id": "toolu_q", "name": "AskUserQuestion",
             "input": {"questions": q}}], USAGE, "2026-09-18T10:00:05.000Z")])
        answer = rec("user", "2026-09-18T10:00:09.000Z", sessionId="s2",
                     message={"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": "toolu_q",
                          "content": "ok"}]},
                     toolUseResult={"questions": q,
                                    "answers": {"Which approach?": "Views"}})
        run([answer], state)
        sessions = {row["session_id"]: row for row in session_rows(state)}
        self.assertEqual((sessions["s1"]["questions"],
                          sessions["s1"]["questions_with_rec"],
                          sessions["s1"]["rec_accepted"]), (1, 1, 1))
        self.assertEqual((sessions["s2"]["questions_with_rec"],
                          sessions["s2"]["rec_accepted"]), (0, 0))

    def test_prompt_bytes_keep_surrounding_whitespace(self):
        prompt = " \nhello \n"
        rows, _ = run([
            rec("user", message={"role": "user", "content": [
                {"type": "text", "text": prompt}]}),
            assistant("req_1", [{"type": "text", "text": "ok"}], USAGE,
                      "2026-09-18T10:00:05.000Z"),
        ])
        turn = next(row for row in rows if row["table"] == "turns")
        self.assertEqual(turn["prompt_bytes"], len(prompt.encode("utf-8")))

    def test_a_pasted_content_turn_is_the_human(self):
        paste = ('<pasted_content id="7ce0">\nReview findings:\n- fix the parser\n'
                 '</pasted_content id="7ce0">\n\nIs it still running?')
        rows, state = run([
            rec("user", message={"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>\nnot the person\n</system-reminder>"}]}),
            rec("user", "2026-09-18T10:00:01.000Z", uuid="u2", message={"role": "user", "content": [
                {"type": "text", "text": paste}]}),
            assistant("req_1", [{"type": "text", "text": "ok"}], USAGE,
                      "2026-09-18T10:00:05.000Z"),
        ])
        self.assertEqual(session_rows(state)[0]["human_turns"], 1)
        turn = next(row for row in rows if row["table"] == "turns")
        # the bytes are what the model received, wrapper tags included
        self.assertEqual(turn["prompt_bytes"], len(paste.encode("utf-8")))

    def test_child_records_share_one_normalized_identity(self):
        child = dict(sessionId="s1", agentId="ab12", isSidechain=True)
        lines = [rec("attachment", attachment={"type": "skill_listing", "content": "x"},
                     **child),
                 rec("user", message={"role": "user", "content": [
                     {"type": "text", "text": "do it"}]}, **child),
                 assistant("req_9", [
                     {"type": "tool_use", "id": "toolu_9", "name": "Read",
                      "input": {"file_path": "/f"}}], USAGE,
                     "2026-09-18T10:00:05.000Z", **child),
                 rec("user", "2026-09-18T10:00:06.000Z", **child,
                     message={"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": "toolu_9",
                          "content": "c"}]})]
        rows, state = run(lines, {"parent_session": "s1"})
        self.assertEqual({r["session_id"] for r in rows}, {"agent-ab12"})
        s = session_rows(state)[0]
        self.assertEqual((s["session_id"], s["parent_session"], s["subagent"]),
                         ("agent-ab12", "s1", True))
        rows, state = run(lines)
        self.assertEqual(session_rows(state)[0]["parent_session"], "s1")

    def test_child_api_requests_without_sidechain_share_child_identity(self):
        for kind in ("api-request", "api-request-shape"):
            with self.subTest(kind=kind):
                request = json.dumps({"type": kind, "sessionId": "s1", "agentId": "ab12",
                                      "timestamp": "2026-10-18T09:07:55.887Z"}) + "\n"
                _, state = run([request], {"parent_session": "s1"})
                sessions = session_rows(state)
                self.assertEqual(len(sessions), 1)
                self.assertEqual((sessions[0]["session_id"], sessions[0]["parent_session"],
                                  sessions[0]["subagent"]), ("agent-ab12", "s1", True))

    def test_root_agent_id_without_sidechain_keeps_recorded_session(self):
        _, state = run([rec("api-request", agentId="ab12")])
        session, = session_rows(state)
        self.assertEqual((session["session_id"], session["parent_session"], session["subagent"]),
                         ("s1", None, False))

    def test_sidechain_without_agent_id_keeps_recorded_session(self):
        lines = [assistant("req_9", [{"type": "text", "text": "done"}], USAGE,
                           "2026-09-18T10:00:05.000Z", sessionId="old-child",
                           isSidechain=True)]
        rows, state = run(lines)
        s = session_rows(state)[0]
        self.assertEqual((s["session_id"], s["parent_session"], s["subagent"]),
                         ("old-child", None, True))
        self.assertEqual([r["session_id"] for r in rows if r["table"] == "turns"],
                         ["old-child"])

    def test_skill_tool_calls_emit_native_rows(self):
        blocks = [
            {"type": "tool_use", "id": "toolu_s1", "name": "Skill", "input": {"skill": "tasks"}},
            {"type": "tool_use", "id": "toolu_s2", "name": "Skill",
             "input": {"skill": "superpowers:brainstorming", "args": "x"}},
            {"type": "tool_use", "id": "toolu_s3", "name": "Skill", "input": {"args": "x"}},
            {"type": "tool_use", "id": "toolu_s4", "name": "Skill", "input": {"skill": ""}},
            {"type": "tool_use", "id": "toolu_s5", "name": "Skill", "input": {"skill": 5}},
            {"type": "tool_use", "id": "toolu_r1", "name": "Read",
             "input": {"file_path": "/h/.claude/skills/tasks/SKILL.md"}},
            {"type": "tool_use", "id": "toolu_b1", "name": "Bash",
             "input": {"command": "cat /h/.claude/skills/tasks/SKILL.md"}},
        ]
        rows, _ = run([rec("user", message={"role": "user", "content": [
                           {"type": "text", "text": "go"}]}),
                       assistant("req_1", blocks, USAGE, "2026-09-18T10:00:05.000Z")])
        skills = [r for r in rows if r["table"] == "skill_calls"]
        self.assertEqual(
            [(r["call_id"], r["response_id"], r["skill"], r["kind"], r["source"]) for r in skills],
            [("toolu_s1", "req_1", "tasks", "native", "Skill"),
             ("toolu_s2", "req_1", "superpowers:brainstorming", "native", "Skill")])
        self.assertEqual({r["session_id"] for r in skills}, {"s1"})
        self.assertEqual(skills[0]["at_ms"], 1789725605000)
        self.assertEqual(len([r for r in rows if r["table"] == "tool_calls"]), 7)


    def test_turn_effort_from_the_assistant_record(self):
        usage = {"input_tokens": 1, "cache_creation_input_tokens": 0,
                 "cache_read_input_tokens": 0, "output_tokens": 1}
        for fields, effort in (({"effort": "xhigh", "perTurnEffort": None}, "xhigh"), ({}, None)):
            with self.subTest(fields=fields):
                rows, _ = run([assistant("req_e", [{"type": "text", "text": "x"}], usage,
                                         "2026-09-18T10:00:05.000Z", **fields)])
                turns = [r for r in rows if r["table"] == "turns"]
                self.assertEqual([t["effort"] for t in turns], [effort])


GUARD = "~/src/ops/hooks/claim-guard --harness claude-code"
REASON = "You are ending a turn while this session holds a live task claim."


def stop_block(tool_use_id, command=GUARD, reason=REASON, ts="2026-09-18T10:00:09.000Z",
               event="Stop"):
    return rec("attachment", ts, uuid=f"a_{tool_use_id}", attachment={
        "type": "hook_blocking_error", "hookName": event, "hookEvent": event,
        "toolUseID": tool_use_id, "blockingError": {"blockingError": reason, "command": command}})


def turn_end(uuid, tool_use_id, infos, errors=(), ts="2026-09-18T10:00:10.000Z"):
    return rec("system", ts, uuid=uuid, subtype="stop_hook_summary", hookCount=len(infos),
               hookInfos=list(infos), hookErrors=list(errors), hookAdditionalContext=[],
               preventedContinuation=False, stopReason="", hasOutput=bool(errors),
               level="suggestion", toolUseID=tool_use_id)


FAMILIAR = {"command": "~/src/familiar/bin/familiar hook Stop", "durationMs": 194}
PLUGIN = {"command": 'bash "${CLAUDE_PLUGIN_ROOT}/hooks/sg-python.sh"'}
TURN_ENDS = [
    rec("user", message={"role": "user", "content": [{"type": "text", "text": "go"}]}),
    assistant("req_1", [{"type": "text", "text": "done"}], USAGE, "2026-09-18T10:00:05.000Z"),
    stop_block("tu_1"),
    turn_end("te_1", "tu_1", [FAMILIAR, {"command": GUARD}, PLUGIN], [REASON]),
    assistant("req_2", [{"type": "text", "text": "ok"}], USAGE, "2026-09-18T10:00:20.000Z"),
    turn_end("te_2", "tu_2", [FAMILIAR, {"command": GUARD, "durationMs": 77}, PLUGIN],
             ts="2026-09-18T10:00:21.000Z"),
]


NOTICE = ("<persisted-output>\nOutput too large (30KB). Full output saved to: "
          "/x/tool-results/b1.txt\n\nPreview (first 2KB):\nhead")


def result_lines(content, ts="2026-09-18T10:00:07.000Z", **use_result):
    return [assistant("req_1", [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                 "input": {"command": "cat big"}}], USAGE,
                      "2026-09-18T10:00:05.000Z"),
            rec("user", ts, message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": content}]},
                toolUseResult={"interrupted": False, **use_result})]


class TruncationTests(unittest.TestCase):
    def call(self, lines):
        rows, state = run(lines)
        return [r for r in rows if r["table"] == "tool_calls"][-1], state

    def test_a_persisted_result_records_its_size(self):
        call, _ = self.call(result_lines(NOTICE, persistedOutputSize=30749))
        self.assertEqual((call["truncation"], call["original_tokens"], call["original_bytes"]),
                         ("persisted", None, 30749))

    def test_an_ordinary_result_records_none(self):
        call, _ = self.call(result_lines("ok"))
        self.assertEqual((call["truncation"], call["original_tokens"], call["original_bytes"]),
                         ("none", None, None))

    def test_a_call_without_a_result_is_unknown(self):
        call, _ = self.call(result_lines("ok")[:1])
        self.assertEqual((call["result_bytes"], call["truncation"]), (None, None))

    def test_the_persisted_size_input_is_counted_where_a_notice_is_applied(self):
        _, state = self.call(result_lines(NOTICE))
        fields = state["coverage"]["fields"]
        self.assertEqual(fields["s1\t2026-09-18\tapplied:truncation\tinput:persisted_size"], [1, 0])


class TurnEndTests(unittest.TestCase):
    def test_allowed_and_blocked_turn_ends_with_their_hook_runs(self):
        rows, _ = run(TURN_ENDS)
        ends = [{k: r[k] for k in ("session_id", "turn_end_id", "at_ms", "hooks", "blocked",
                                   "reason_bytes")} for r in rows if r["table"] == "turn_ends"]
        self.assertEqual(ends, [
            {"session_id": "s1", "turn_end_id": "te_1", "at_ms": at_ms("2026-09-18T10:00:10.000Z"),
             "hooks": 3, "blocked": True, "reason_bytes": len(REASON)},
            {"session_id": "s1", "turn_end_id": "te_2", "at_ms": at_ms("2026-09-18T10:00:21.000Z"),
             "hooks": 3, "blocked": False, "reason_bytes": 0}])
        runs = [(r["turn_end_id"], r["seq"], r["command"], r["duration_ms"], r["blocked"],
                 r["reason_bytes"]) for r in rows if r["table"] == "hook_runs"]
        self.assertEqual(runs, [
            ("te_1", 0, FAMILIAR["command"], 194, False, None),
            ("te_1", 1, GUARD, None, True, len(REASON)),
            ("te_1", 2, PLUGIN["command"], None, False, None),
            ("te_2", 0, FAMILIAR["command"], 194, False, None),
            ("te_2", 1, GUARD, 77, False, None),
            ("te_2", 2, PLUGIN["command"], None, False, None)])
        self.assertTrue(all(r["session_id"] == "s1" and r["at_ms"] > 0
                            for r in rows if r["table"] == "hook_runs"))

    def test_a_block_read_before_its_turn_end_carries_across_reads(self):
        whole, _ = run(TURN_ENDS)
        from support.index_samples import map_pinned
        (first, state), (second, _) = map_pinned(
            'original-029.jsonl', cuts=[len(''.join(TURN_ENDS[:3]).encode())])
        saved = json.dumps(state)
        self.assertNotIn(REASON, saved)
        whole, _ = run(TURN_ENDS)
        tables = ("turn_ends", "hook_runs")
        self.assertEqual([r for r in first + second if r["table"] in tables],
                         [r for r in whole if r["table"] in tables])

    def test_no_reason_text_is_kept_in_rows_or_state(self):
        rows, state = run(TURN_ENDS)
        self.assertNotIn(REASON, json.dumps(rows) + json.dumps(state))
        self.assertEqual([row for row in rows if row["table"] == "hook_runs" and row["reason_bytes"]],
                         [row for row in rows if row["table"] == "hook_runs" and row["blocked"]])

    def test_an_error_without_its_attachment_blocks_the_turn_end_but_no_hook(self):
        rows, _ = run([turn_end("te_x", "tu_x", [FAMILIAR, {"command": GUARD}], ["why"])])
        self.assertEqual([(r["blocked"], r["reason_bytes"]) for r in rows
                          if r["table"] == "turn_ends"], [(True, 3)])
        self.assertEqual([r["blocked"] for r in rows if r["table"] == "hook_runs"],
                         [False, False])

    def test_blocks_from_other_events_never_wait_for_a_turn_end(self):
        # Producer-owned pending state stays opaque; the exact original coverage
        # identifies the sole retained SubagentStop application.
        _, state = run([stop_block("tu_p", event="PreToolUse"), stop_block("tu_s", event="SubagentStop")])
        self.assertEqual(state['coverage']['fields']['s1\t2026-09-18\tapplied:stop_block\tinput:turn'], [1, 1])

    def test_a_subagent_turn_end_belongs_to_the_subagent_session(self):
        line = json.loads(turn_end("te_a", "tu_a", [FAMILIAR]))
        line.update(isSidechain=True, agentId="abc")
        rows, _ = run([json.dumps(line) + "\n"])
        self.assertEqual({r["session_id"] for r in rows if r["table"] in ("turn_ends", "hook_runs")},
                         {"agent-abc"})

    def test_a_turn_end_without_identity_fails(self):
        from support.index_samples import map_pinned
        with self.assertRaises(decoder.DecoderError):
            map_pinned('original-033.jsonl')


def bash(call_id, command, ts, background=False, **fields):
    tool_input = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    return assistant(f"req_{call_id}", [{"type": "tool_use", "id": call_id, "name": "Bash",
                                         "input": tool_input}], USAGE, ts, **fields)


def result(call_id, ts, is_error=False, **extra):
    return rec("user", ts, uuid=f"u_{call_id}", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": "out", "is_error": is_error}]},
        toolUseResult={"interrupted": False, **extra})


def notification(call_id, ts, status="completed", exit_code=0):
    content = (f"<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{call_id}</tool-use-id>\n"
               f"<output-file>/tmp/b1.output</output-file>\n<status>{status}</status>\n"
               f"<summary>Background command \"smoke\" {status} (exit code {exit_code})</summary>\n"
               "</task-notification>")
    return json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": ts,
                       "sessionId": "s1", "content": content}) + "\n"


def last(rows, table, key):
    found = {}
    for row in rows:
        if row["table"] == table:
            found[row[key]] = row
    return found


T0 = "2026-09-18T10:00:00.000Z"
MS0 = at_ms(T0)


class ClaudeRunTests(unittest.TestCase):
    def test_foreground_bash_has_a_duration_and_an_exact_run(self):
        rows, _ = run([bash("toolu_f", "just test", T0), result("toolu_f", "2026-09-18T10:02:30.000Z")])
        self.assertEqual(last(rows, "tool_calls", "call_id")["toolu_f"]["duration_ms"], 150_000)
        self.assertEqual(last(rows, "tool_runs", "run_id")["toolu_f"], {
            "table": "tool_runs", "session_id": "s1", "run_id": "toolu_f", "call_id": "toolu_f",
            "start_ms": MS0, "start_hi_ms": MS0, "end_lo_ms": MS0 + 150_000,
            "end_ms": MS0 + 150_000, "mode": "foreground", "end_basis": "result", "role": "run",
            "status": "completed", "exit_code": None})

    def test_foreground_statuses_and_wait_role(self):
        rows, _ = run([
            bash("toolu_i", "just bench", T0), result("toolu_i", "2026-09-18T10:01:00.000Z", interrupted=True),
            bash("toolu_e", "just bench", T0), result("toolu_e", "2026-09-18T10:01:00.000Z", is_error=True),
            bash("toolu_w", "until [ -s f ]; do sleep 15; done; cat f", T0),
            result("toolu_w", "2026-09-18T10:05:00.000Z")])
        runs = last(rows, "tool_runs", "run_id")
        self.assertEqual(runs["toolu_i"]["status"], "interrupted")
        self.assertEqual(runs["toolu_e"]["status"], "failed")
        self.assertEqual(runs["toolu_w"]["role"], "wait")

    def test_background_run_closes_at_its_notification_across_reads(self):
        lines = [bash("toolu_bg", "just smoke", T0, background=True),
                 result("toolu_bg", "2026-09-18T10:00:01.000Z", backgroundTaskId="b1"),
                 notification("toolu_bg", "2026-09-18T11:09:06.000Z", "failed", 1)]
        first, state = run(lines[:2])
        opened = last(first, "tool_runs", "run_id")["toolu_bg"]
        self.assertEqual((opened["mode"], opened["end_ms"], opened["end_lo_ms"]), ("background", None, None))
        self.assertIn("toolu_bg", state["consumer"]["pending_runs"])
        self.assertNotIn("command", json.dumps(state["consumer"]["pending_runs"]))
        second, state = run(lines[2:], state)
        closed = last(second, "tool_runs", "run_id")["toolu_bg"]
        self.assertEqual((closed["end_ms"], closed["end_lo_ms"], closed["end_basis"],
                          closed["status"], closed["exit_code"]),
                         (MS0 + 4_146_000, MS0 + 4_146_000, "notification", "failed", 1))
        self.assertEqual(state["consumer"]["pending_runs"], {})

    def test_background_detected_from_the_result_and_unmatched_runs_stay_open(self):
        rows, state = run([bash("toolu_auto", "just smoke", T0),
                           result("toolu_auto", "2026-09-18T10:02:00.000Z", backgroundTaskId="b2"),
                           notification("toolu_other", "2026-09-18T10:03:00.000Z")])
        opened = last(rows, "tool_runs", "run_id")["toolu_auto"]
        self.assertEqual((opened["mode"], opened["end_ms"]), ("background", None))
        self.assertIn("toolu_auto", state["consumer"]["pending_runs"])

    def test_subagent_runs_carry_the_subagent_session(self):
        rows, _ = run([bash("toolu_s", "just smoke", T0, isSidechain=True, agentId="x"),
                       result("toolu_s", "2026-09-18T10:01:00.000Z")])
        self.assertEqual(last(rows, "tool_runs", "run_id")["toolu_s"]["session_id"], "agent-x")


CALLS = [
    assistant("req_w", [
        {"type": "tool_use", "id": "t_ok", "name": "Edit", "input": {"file_path": "/w/a.py"}},
        {"type": "tool_use", "id": "t_bad", "name": "Edit", "input": {"file_path": "/w/b.py"}},
        {"type": "tool_use", "id": "t_open", "name": "Write", "input": {"file_path": "/w/c.py"}},
        {"type": "tool_use", "id": "t_b", "name": "Bash",
         "input": {"command": "tasks start demo-000001 && python x.py"}},
        {"type": "tool_use", "id": "t_e", "name": "Bash", "input": {"command": 'echo "tasks start demo-000009"'}}],
        USAGE, "2026-09-18T10:00:05.000Z"),
]
RESULTS = [result("t_ok", "2026-09-18T10:00:06.000Z"), result("t_bad", "2026-09-18T10:00:06.000Z", is_error=True),
           result("t_b", "2026-09-18T10:00:07.000Z"), result("t_e", "2026-09-18T10:00:07.000Z")]


class OutcomeEvidence(unittest.TestCase):
    def test_rows_carry_the_call_outcome(self):
        rows, _ = run(CALLS + RESULTS)
        writes = {r["path"]: r["status"] for r in final(rows).values() if r["table"] == "file_writes"}
        self.assertEqual(writes, {"/w/a.py": "ok", "/w/b.py": "failed", "/w/c.py": "unknown"})
        self.assertEqual([(r["call_id"], r["cleared"]) for r in rows if r["table"] == "shell_calls"],
                         [("t_b", False), ("t_e", True)])
        self.assertEqual([(r["verb"], r["task_id"], r["status"]) for r in final(rows).values()
                          if r["table"] == "task_commands"], [("start", "demo-000001", "ok")])

    def test_incremental_equals_single_run(self):
        whole, _ = run(CALLS + RESULTS)
        first, state = run(CALLS)
        second, _ = run(RESULTS, json.loads(json.dumps(state)))
        self.assertEqual(final(first + second), final(whole))

    def test_a_bash_call_places_the_session_in_its_record_directory(self):
        lines = [bash("t_p", "ls", T0, cwd="/w/.worktrees/x"), result("t_p", "2026-09-18T10:00:01.000Z"),
                 bash("t_q", "cd sub && ls", "2026-09-18T10:00:02.000Z", cwd="/w/.worktrees/x"),
                 result("t_q", "2026-09-18T10:00:03.000Z")]
        whole, _ = run(lines)
        first, state = run(lines[:2])
        second, _ = run(lines[2:], json.loads(json.dumps(state)))
        for rows in (whole, first + second):
            self.assertEqual({key[1]: json.loads(row["places"]) for key, row in final(rows).items()
                              if row["table"] == "shell_calls"},
                             {"t_p": ["/w/.worktrees/x"], "t_q": ["/w/.worktrees/x", "/w/.worktrees/x/sub"]})

    def test_pending_evidence_keeps_no_command_text(self):
        _, state = run(CALLS)
        saved = json.dumps(state)
        for text in ("python x.py", "demo-000009"):
            self.assertNotIn(text, saved)


WRAPPED = ('<pasted_content id="1">I\'d revise this before planning.\n1. **[P1] a**\n'
           '</pasted_content id="1">')


class ReviewCandidates(unittest.TestCase):
    def test_request_then_wrapped_review_then_acceptance(self):
        lines = [
            assistant("req_a", [{"type": "text", "text": "Please review the spec before I write the plan."}],
                      USAGE, "2026-09-18T10:00:05.000Z"),
            rec("user", "2026-09-18T10:05:00.000Z", message={"role": "user", "content": WRAPPED}),
            assistant("req_b", [{"type": "text", "text": "Revised."}], USAGE, "2026-09-18T10:06:00.000Z"),
            rec("user", "2026-09-18T10:07:00.000Z", message={"role": "user", "content":
                "No blocking findings; the spec is ready for implementation planning."}),
            rec("user", "2026-09-18T10:08:00.000Z", message={"role": "user", "content": "thanks, what next?"}),
        ]
        rows, state = run(lines)
        found = [(r["record_offset"], r["form"], r["verdict"], r["artifact"])
                 for r in rows if r["table"] == "review_candidates"]
        self.assertEqual(found, [(len(lines[0].encode()), "findings", "revise", "spec"),
                                 (len("".join(lines[:3]).encode()), "pending", "accept", "spec")])
        self.assertTrue(all("_open_revise" not in row for row in session_rows(state)))


def agent_call(call_id, prompt, ts, req="req_d", tool="Agent", **fields):
    return assistant(req, [{"type": "tool_use", "id": call_id, "name": tool,
                            "input": {"description": "d", "prompt": prompt,
                                      "subagent_type": "general-purpose"}}],
                     USAGE, ts, **fields)


def agent_result(call_id, ts, agent_id="a1b2c3", is_error=False, **fields):
    result = {"status": "async_launched", "description": "d", "prompt": "copy of the prompt"}
    if agent_id is not None:
        result["agentId"] = agent_id
    return rec("user", ts, message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": "launched",
         "is_error": is_error}]}, toolUseResult=result, **fields)


def fork_ref(agent_id):
    return json.dumps({"type": "fork-context-ref", "agentId": agent_id,
                       "parentSessionId": "s1", "parentLastUuid": "u0",
                       "contextLength": 3}) + "\n"


def dispatches(rows):
    return [(r["session_id"], r["call_id"], r["child_session"], json.loads(r["task_ids"]))
            for r in rows if r["table"] == "dispatch_prompts"]


T1, T2, T3, T4 = ("2026-09-18T10:00:0%d.000Z" % n for n in (1, 2, 3, 4))


class DispatchPromptTests(unittest.TestCase):
    def test_an_agent_call_names_its_child_with_ids_only(self):
        rows, _ = run([agent_call("toolu_a", "Do obs-a2d95f under obs-b73ee6; see ns-6c56fc "
                                  "and obs-a2d95f again.", T1),
                       agent_result("toolu_a", T2)])
        self.assertEqual(dispatches(rows), [("s1", "toolu_a", "agent-a1b2c3",
                                             ["ns-6c56fc", "obs-a2d95f", "obs-b73ee6"])])

    def test_a_prompt_naming_no_task_still_records_the_dispatch(self):
        rows, _ = run([agent_call("toolu_a", "Review the branch.", T1), agent_result("toolu_a", T2)])
        self.assertEqual(dispatches(rows), [("s1", "toolu_a", "agent-a1b2c3", [])])

    def test_no_row_without_a_child(self):
        for lines in ([agent_call("toolu_a", "obs-a2d95f", T1),
                       agent_result("toolu_a", T2, is_error=True)],
                      [agent_call("toolu_a", "obs-a2d95f", T1),
                       agent_result("toolu_a", T2, agent_id=None)],
                      [agent_call("toolu_a", "obs-a2d95f", T1)]):
            rows, _ = run(lines)
            self.assertEqual(dispatches(rows), [])

    def test_a_legacy_task_call_is_a_dispatch(self):
        rows, _ = run([agent_call("toolu_t", "obs-a2d95f", T1, tool="Task"),
                       agent_result("toolu_t", T2)])
        self.assertEqual(dispatches(rows), [("s1", "toolu_t", "agent-a1b2c3", ["obs-a2d95f"])])

    def test_a_result_in_a_later_read_still_yields_the_row(self):
        first, state = run([agent_call("toolu_a", "obs-a2d95f", T1)])
        state = json.loads(json.dumps(state))          # the saved parser state
        second, _ = run([agent_result("toolu_a", T2)], state)
        self.assertEqual(dispatches(first), [])
        self.assertEqual(dispatches(second), [("s1", "toolu_a", "agent-a1b2c3", ["obs-a2d95f"])])

    def test_a_subagent_dispatch_is_keyed_to_the_subagent(self):
        sub = dict(isSidechain=True, agentId="sub1")
        rows, _ = run([agent_call("toolu_n", "Implement obs-cccccc", T1, **sub),
                       agent_result("toolu_n", T2, agent_id="nested", **sub)])
        self.assertEqual(dispatches(rows), [("agent-sub1", "toolu_n", "agent-nested", ["obs-cccccc"])])

    def test_a_forks_copied_call_is_excluded_and_its_own_calls_are_not(self):
        fork = dict(isSidechain=True, agentId="fork1")
        rows, _ = run([fork_ref("fork1"),
                       # the copy of the parent's message, in two records of one response;
                       # its result carries an agentId so only the exclusion can stop it
                       agent_call("toolu_copy", "obs-aaaaaa", T1, req="req_copy", **fork),
                       agent_call("toolu_copy2", "obs-aaaaab", T1, req="req_copy", index_=1, **fork),
                       agent_result("toolu_copy", T2, agent_id="x", **fork),
                       agent_result("toolu_copy2", T2, agent_id="x2", **fork),
                       rec("user", T2, message={"role": "user", "content": "Your directive."}, **fork),
                       agent_call("toolu_own", "obs-dddddd", T3, req="req_own", **fork),
                       agent_result("toolu_own", T4, agent_id="y", **fork)])
        self.assertEqual(dispatches(rows), [("agent-fork1", "toolu_own", "agent-y", ["obs-dddddd"])])

    def test_a_fork_is_named_by_its_parents_call_not_its_copied_history(self):
        parent, _ = run([agent_call("toolu_old", "obs-aaaaaa", T1, req="req_old"),
                         agent_result("toolu_old", T2, agent_id="old"),
                         agent_call("toolu_b", "obs-bbbbbb", T3, req="req_b"),
                         agent_result("toolu_b", T4, agent_id="fork1")])
        fork = dict(isSidechain=True, agentId="fork1")
        child, _ = run([fork_ref("fork1"),
                        agent_call("toolu_b", "obs-bbbbbb obs-aaaaaa", T3, req="req_b", **fork),
                        agent_result("toolu_b", T4, agent_id="fork1", **fork)])
        self.assertIn(("s1", "toolu_b", "agent-fork1", ["obs-bbbbbb"]), dispatches(parent))
        self.assertEqual(dispatches(child), [])


if __name__ == "__main__":
    unittest.main()


class CompactActivityTests(unittest.TestCase):
    def test_real_parser_keeps_routed_sessions_separate_across_every_split(self):
        lines = [rec('user', '2026-09-18T10:00:00Z', message={'content': 'é'}),
                 rec('user', '2026-09-18T10:00:00Z'),
                 rec('user', '2026-09-18T10:01:00Z', agentId='child', isSidechain=True),
                 rec('user', '2026-09-18T10:05:00Z'),
                 rec('user', '2026-09-18T10:02:00Z', agentId='child', isSidechain=True),
                 rec('user', '2026-09-18T10:05:00Z'),
                 rec('user', '2026-09-18T10:03:00Z'),
                 rec('user', '2026-09-18T10:06:00Z'),
                 rec('user', '2026-09-18T10:16:00Z')]
        whole = None
        for split in range(len(lines) + 1):
            from support.index_samples import map_pinned
            (first, _), (second, state) = map_pinned(
                'original-061.jsonl', cuts=[len(''.join(lines[:split]).encode())])
            by_key = {(row['session_id'], row['start_offset']): row for row in first + second
                      if row['table'] == 'activity_intervals'}
            runs = sorted(by_key.values(), key=lambda row: (row['session_id'], row['start_offset']))
            for session in session_rows(state):
                total = sum(row['end_ms'] - row['start_ms'] for row in runs
                            if row['session_id'] == session['session_id'])
                self.assertAlmostEqual(total, session['active_seconds'] * 1000)
            if whole is None:
                whole = runs
            self.assertEqual(runs, whole, split)
        self.assertEqual([(r['session_id'], r['end_ms'] - r['start_ms']) for r in runs],
                         [('agent-child', 60000), ('s1', 300000), ('s1', 180000)])
        self.assertEqual(runs[1]['start_offset'], len(lines[0].encode()))
        self.assertEqual(runs[1]['end_offset'], sum(len(s.encode()) for s in lines[:5]))


class CallCandidates(unittest.TestCase):
    def test_relay_shapes_emit_one_row_per_call(self):
        from support import off_task_fixtures as fx
        lines = fx.relay_lines("claude-code")
        rows = [row for row in run(lines)[0]
                if row["table"] == "call_candidates"]
        calls = fx.RELAY_CALLS["claude-code"]
        self.assertEqual(len(rows), len(calls))
        for row, call, offset in zip(rows, calls, fx.call_offsets("claude-code"), strict=True):
            self.assertEqual(
                (row["session_id"], row["call_id"], row["record_offset"], row["seq"], row["at_ms"]),
                (fx.SESSION, call["call_id"], offset, call["seq"], call["at_ms"]), call["label"])
            self.assertEqual((bool(row["parsed"]), json.loads(row["tasks"]), json.loads(row["paths"]),
                              json.loads(row["prefixes"])),
                             (call["expect"]["parsed"], call["expect"]["tasks"],
                              call["expect"]["paths"], []), call["label"])
        self.assertEqual(rows[3]["parsed"], 0)
        self.assertEqual(json.loads(rows[1]["paths"]), ["/w/ops/bin/capture", "/w/ops/identity-mirror.toml"])
