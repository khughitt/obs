import json
import unittest

from obs.evidence import coverage
from obs.index.db import Restart
from pathlib import Path
from obs.decoder import pinned_revision
from support.codex_index_facts import mapped, stream
from support.tracing import covered, declared, feeds_valid, reasons_valid
from support.codex_records import (ASSIST, CALL, META, OUT, USER, command_item, count, exec_end,
                                exec_command_call, exec_output, exec_script, fn_call, fn_output,
                                rec, tool_item, DONE)

CTX_BOTH = rec("turn_context", {"model": "gpt-5.6-sol", "effort": "high", "cwd": "/checkout",
                                "collaboration_mode": {"settings": {"reasoning_effort": "low"}}})
CTX_FALLBACK = rec("turn_context", {"model": "gpt-5.6-sol", "cwd": "/checkout",
                                    "collaboration_mode": {"settings": {"reasoning_effort": "low"}}})
META_FULL = rec("session_meta", {"id": "c1", "cwd": "/checkout", "originator": "codex-tui",
                                 "thread_source": "user", "cli_version": "0.156.1",
                                 "base_instructions": {"text": "B"},
                                 "source": {"subagent": {"thread_spawn": {"parent_thread_id": "p"}}}})
COUNTERS = {"input_tokens": 1, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
            "output_tokens": 1, "reasoning_output_tokens": 0}


def usage_record(response_id="r9", **drop):
    usage = {key: value for key, value in COUNTERS.items() if key not in drop}
    return rec("token_usage_record", {"response_id": response_id, "usage": usage})


LINES = [META_FULL, CTX_BOTH, CTX_FALLBACK, USER, ASSIST, CALL, OUT, exec_command_call("call_2", "ls"),
         count(100), rec("event_msg", {"type": "turn_aborted"}),
         rec("compacted", {"replacement_history": []}),
         rec("event_msg", {"type": "brand_new_event"}),
         exec_command_call("call_3", "ls"), exec_end("call_3", 0, 1, "2026-09-04T09:38:29.000Z"),
         fn_output("call_3", "Exit code: 0\nOutput:\n", "2026-09-04T09:38:30.000Z"),
         fn_call("p1", "apply_patch", {"input": "x"}, "2026-09-04T09:38:31.000Z"),
         rec("event_msg", {"type": "patch_apply_end", "call_id": "p1", "success": False}),
         rec("event_msg", {"type": "mcp_tool_call_end", "call_id": "m1",
                           "result": {"Ok": {"content": [], "isError": True}}}),
         exec_script("x1", 'text("x");', "2026-09-04T09:38:32.000Z"),
         command_item("i1", 1, "2026-09-04T09:38:32.000Z", "2026-09-04T09:38:33.000Z"),
         tool_item("FileChange", "failed", "2026-09-04T09:38:33.000Z"),
         exec_output("x1", "2026-09-04T09:38:34.000Z", DONE, "x")]
CHECKOUT = Path(__file__).resolve().parents[2]
CAPABILITIES = CHECKOUT / '.cache/harness-evidence' / pinned_revision(CHECKOUT) / 'harness_evidence/capabilities.json'
INDEX = json.loads(CAPABILITIES.read_text())['harnesses']['codex']['index']


def parsed(lines):
    numbered = list(enumerate(lines))
    try:
        _, _, state = mapped(stream(numbered, {}))
    except Restart as restart:
        seed = restart.state['decoder']
        _, _, state = mapped(stream(numbered, dict(seed)), {'restarted': True, **restart.state})
    records, fields = coverage.rows(state)
    return ({row["record_kind"]: row for row in records},
            {(row["record_kind"], row["field"]): (row["seen"], row["present"]) for row in fields})


def renamed(line, *path_and_new):
    record = json.loads(line)
    *path, old, new = path_and_new
    target = record
    for key in path:
        target = target[key]
    target[new] = target.pop(old)
    return json.dumps(record) + "\n"


class CodexCoverageTests(unittest.TestCase):
    def test_pinned_decoder_declares_sources_feeds_and_reasons(self):
        self.assertEqual(reasons_valid(INDEX), [])
        self.assertEqual(feeds_valid(INDEX), [])
        for kind, spec in INDEX['watched'].items():
            paths = declared(INDEX, kind)
            for sources in spec.get('inputs', {}).values():
                for path in sources:
                    self.assertIn(path, paths, kind)
        self.assertIn('payload.rate_limits', declared(INDEX, 'event_msg:token_count'))

    def test_a_parent_declaration_does_not_cover_descendants(self):
        self.assertFalse(covered("payload.info.last_token_usage.output_tokens",
                                 ("payload", "payload.info.last_token_usage")))
        self.assertTrue(covered("payload.info", ("payload.info.last_token_usage.output_tokens",)))
        self.assertTrue(covered("payload.content", ("payload.content[].text",)))

    def test_effort_input_follows_the_parsers_fallback_order(self):
        self.assertEqual(INDEX["watched"]["turn_context"]["inputs"]["effort"],
                         ["payload.effort", "payload.collaboration_mode.settings.reasoning_effort"])
        for ctx, expected in ((CTX_BOTH, "high"), (CTX_FALLBACK, "low")):
            rows, _, _ = mapped(stream(list(enumerate([META, ctx, USER, count(50)])), {}))
            self.assertEqual([row for row in rows if row["table"] == "turns"][0]["effort"], expected)

    def test_records_are_counted_by_kind_with_leaf_presence(self):
        kinds, presence = parsed(LINES)
        self.assertEqual(kinds["turn_context"]["known"], 1)
        self.assertEqual(kinds["event_msg:brand_new_event"]["known"], 0)
        self.assertEqual(presence[("turn_context", "input:effort")], (2, 2))
        self.assertEqual(presence[("turn_context", "payload.effort")], (2, 1))
        self.assertEqual(presence[("event_msg:token_count",
                                   "payload.info.last_token_usage.output_tokens")], (1, 1))
        self.assertEqual(presence[("applied:usage", "input:output_tokens")], (1, 1))
        self.assertEqual(presence[("applied:tool_call", "input:name")], (5, 5))
        self.assertEqual(presence[("applied:base_instructions", "input:text")], (1, 1))
        self.assertEqual(presence[("applied:spawn", "input:parent_thread_id")], (1, 1))

    def test_applied_usage_follows_the_selected_source(self):
        # the parser selects token_usage_record and ignores token_count from then on
        _, presence = parsed([META, CTX_BOTH, USER, count(100), usage_record("r1"),
                              count(200), usage_record("r2")])
        self.assertEqual(presence[("applied:usage", "input:output_tokens")], (2, 2))
        _, presence = parsed([META, CTX_BOTH, USER, count(100), usage_record("r1", output_tokens=1),
                              count(200), usage_record("r2", output_tokens=1)])
        self.assertEqual(presence[("applied:usage", "input:output_tokens")], (2, 0))
        self.assertEqual(presence[("event_msg:token_count",
                                   "payload.info.last_token_usage.output_tokens")], (2, 2))

    def test_a_renamed_counter_or_text_key_is_visible(self):
        _, presence = parsed([META, CTX_BOTH, USER, renamed(count(50), "payload", "info",
                                                            "last_token_usage", "output_tokens", "out")])
        self.assertEqual(presence[("applied:usage", "input:output_tokens")], (1, 0))
        self.assertEqual(presence[("applied:usage", "input:input_tokens")], (1, 1))
        assistant = json.loads(ASSIST)
        assistant["payload"]["content"][0]["value"] = assistant["payload"]["content"][0].pop("text")
        _, presence = parsed([META, CTX_BOTH, json.dumps(assistant) + "\n"])
        self.assertEqual(presence[("applied:text_block", "input:text")], (1, 0))

    def test_record_kind_qualifies_event_and_response_items(self):
        kinds, _ = parsed(LINES)
        for kind in ('event_msg:token_count', 'turn_context', 'response_item:message'):
            self.assertIn(kind, kinds)
        self.assertTrue(INDEX['watched'].keys() <= set(INDEX['known_kinds']))

    def test_outcome_kinds_are_handled(self):
        kinds, _ = parsed(LINES)
        for kind in ("event_msg:item_completed", "event_msg:exec_command_end",
                     "event_msg:patch_apply_end", "event_msg:mcp_tool_call_end"):
            self.assertIn(kind, INDEX['known_kinds'])
            self.assertEqual(kinds[kind]['known'], 1)


from harness.test_claude import run
from support.index_facts import frames


def crec(kind, ts="2026-09-04T09:38:28.000Z", **fields):
    return json.dumps({"type": kind, "timestamp": ts, "sessionId": "s1", "cwd": "/checkout",
                       "entrypoint": "cli", "version": "2.1.281", **fields}) + "\n"


USAGE = {"input_tokens": 5, "output_tokens": 2, "cache_creation_input_tokens": 0,
         "cache_read_input_tokens": 0, "output_tokens_details": {"thinking_tokens": 1}}
QUESTIONS = {"questions": [{"question": "q", "options": [{"label": "a (Recommended)"}]}]}
CLAUDE_LINES = [
    crec("user", message={"content": "please do x"}),
    json.dumps({"type": "ai-title", "title": "t"}) + "\n",
    crec("assistant", requestId="r1", effort="high",
         message={"id": "m1", "model": "claude-opus-5-5", "usage": USAGE,
                  "content": [{"type": "text", "text": "hi"},
                              {"type": "tool_use", "id": "t1", "name": "Bash",
                               "input": {"command": "just test"}},
                              {"type": "tool_use", "id": "t2", "name": "Skill",
                               "input": {"skill": "x"}},
                              {"type": "tool_use", "id": "t3", "name": "AskUserQuestion",
                               "input": QUESTIONS}]}),
    crec("user", message={"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                      {"type": "tool_result", "tool_use_id": "t3", "content": "a"}]},
         toolUseResult={"answers": {"q": "a (Recommended)"}, "durationMs": 5}),
    crec("user", message={"content": [{"type": "image", "source": {"type": "base64", "data": "x"}},
                                      {"type": "text", "text": "more please"}]}),
    crec("user", isCompactSummary=True, message={"content": "summary"}),
    crec("user", message={"content": "[Request interrupted by user]"}),
    crec("attachment", attachment={"type": "hook_additional_context", "content": "x"}),
    crec("attachment", attachment={"type": "instructions",
                                   "files": [{"path": "/a/AGENTS.md", "content": "rules"}]}),
    crec("system", subtype="interrupted"),
    crec("attachment", attachment={"type": "hook_blocking_error", "hookEvent": "Stop",
                                   "toolUseID": "tu1",
                                   "blockingError": {"blockingError": "no", "command": "guard"}}),
    crec("attachment", attachment={"type": "hook_success", "hookEvent": "SessionStart",
                                   "command": "open", "content": ""}),
    crec("system", subtype="stop_hook_summary", uuid="te1", toolUseID="tu1", hookCount=2,
         hookInfos=[{"command": "pet", "durationMs": 9}, {"command": "guard"}],
         hookErrors=["no"], preventedContinuation=False),
    crec("brand-new-kind"),
]


WRITERS = crec("assistant", requestId="r2", message={
    "id": "m2", "model": "claude-opus-5-5", "usage": USAGE,
    "content": [{"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "/a/x.md"}},
                {"type": "tool_use", "id": "w2", "name": "NotebookEdit",
                 "input": {"notebook_path": "/a/x.ipynb"}}]})


class ClaudeCoverageTests(unittest.TestCase):
    def test_every_read_is_declared_exactly_with_a_valid_reason(self):
        # Native reads belong to HQ; OBS validates every supplied fact's provenance.
        from obs.decoder.index import expand_provenance
        for name in ('original-081.jsonl', 'original-082.jsonl'):
            values = frames(name)
            defaults = values[0]['provenance_defaults']
            for event in values:
                if event['object'] != 'index_event':
                    continue
                proofs = expand_provenance(event, defaults)
                self.assertEqual(sorted(set(event['provenance']) - set(defaults)), [])
                self.assertEqual([key for key, proof in proofs.items() if not proof['rule']], [])
                self.assertEqual([key for key, proof in proofs.items() if not proof['native_paths']], [])

    def test_response_input_follows_the_parsers_fallback_order(self):
        proof = frames('original-081.jsonl')[0]['provenance_defaults']['response.id']
        self.assertEqual(tuple(proof['native_paths']), ('requestId', 'message.id'))

    def test_records_and_applied_sites(self):
        _, state = run(CLAUDE_LINES)
        records, fields = coverage.rows(state)
        kinds = {row["record_kind"]: row for row in records}
        self.assertEqual((kinds["ai-title"]["day"], kinds["ai-title"]["known"]), ("2026-09-04", 1))
        self.assertEqual(kinds["brand-new-kind"]["known"], 0)
        presence = {(row["record_kind"], row["field"]): (row["seen"], row["present"])
                    for row in fields}
        self.assertEqual(presence[("assistant", "input:effort")], (1, 1))
        self.assertEqual(presence[("applied:usage", "input:output_tokens")], (1, 1))
        self.assertEqual(presence[("applied:text_block", "input:text")], (2, 2))
        self.assertEqual(presence[("applied:tool_use", "input:name")], (3, 3))
        self.assertEqual(presence[("applied:bash", "input:command")], (1, 1))
        self.assertEqual(presence[("applied:skill", "input:skill")], (1, 1))
        self.assertEqual(presence[("applied:question", "input:labels")], (1, 1))
        self.assertEqual(presence[("applied:tool_result", "input:content")], (2, 2))
        self.assertEqual(presence[("applied:answers", "input:answers")], (1, 1))
        # a blocking error keeps its text under blockingError, not content
        self.assertEqual(presence[("applied:attachment", "input:body")], (4, 3))
        self.assertEqual(presence[("applied:stop_block", "input:reason")], (1, 1))
        self.assertEqual(presence[("applied:turn_end", "input:errors")], (1, 1))
        self.assertEqual(presence[("applied:hook_run", "input:command")], (2, 2))
        self.assertEqual(presence[("applied:hook_run", "input:duration")], (2, 1))

    def test_a_renamed_block_field_is_visible_in_its_population(self):
        assistant = json.loads(CLAUDE_LINES[2])
        assistant["message"]["content"][0]["body"] = assistant["message"]["content"][0].pop("text")
        _, state = run([CLAUDE_LINES[0], json.dumps(assistant) + "\n"])
        presence = {(row["record_kind"], row["field"]): (row["seen"], row["present"])
                    for row in coverage.rows(state)[1]}
        self.assertEqual(presence[("applied:text_block", "input:text")], (1, 0))
        self.assertEqual(presence[("assistant", "message.content")], (1, 1))

    def test_a_renamed_user_text_block_field_is_visible_in_its_population(self):
        user = json.loads(CLAUDE_LINES[4])
        user["message"]["content"][1]["body"] = user["message"]["content"][1].pop("text")
        _, state = run([CLAUDE_LINES[0], json.dumps(user) + "\n"])
        presence = {(row["record_kind"], row["field"]): (row["seen"], row["present"])
                    for row in coverage.rows(state)[1]}
        self.assertEqual(presence[("applied:text_block", "input:text")], (1, 0))

    def test_kind_sets_are_consistent(self):
        _, state = run(CLAUDE_LINES)
        rows, _ = coverage.rows(state)
        known = {row['record_kind'] for row in rows if row['known']}
        self.assertTrue({'assistant', 'user', 'ai-title'} <= known)
        self.assertEqual({row['record_kind'] for row in rows} - known, {'brand-new-kind'})
