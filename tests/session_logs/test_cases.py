"""Acceptance replay of the session-logs reader: synthetic cases SL1 to SL10B run
through the CLI against a fixture copy and check results by ref, plus location
controls O10 and A01."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import unittest

from support.session_logs_harness import FIXTURES, PATHS, build_index, cli_env, materialize, ref_of, \
    run_cli

CA_ID = "c0000000-0000-4000-8000-00000000000a"
CA_NATIVE_OTHER = "c0000000-0000-4000-8000-00000000009a"
CW_ID = "c0000000-0000-4000-8000-00000000000b"
CW2_ID = "c0000000-0000-4000-8000-00000000000c"
CF_ID = "c0000000-0000-4000-8000-00000000000f"
AG_ID = "agent-a0000000000000b01"
XP_ID = "01900000-0000-7000-8000-0000000000a1"
XA_ID = "01900000-0000-7000-8000-0000000000a2"
XW_ID = "01900000-0000-7000-8000-0000000000b1"
XC_ID = "01900000-0000-7000-8000-0000000000c1"
XG_ID = "01900000-0000-7000-8000-0000000000c2"
XK_ID = "01900000-0000-7000-8000-0000000000f2"
XK_INHERITED = "01900000-0000-7000-8000-0000000000f9"
SDK = "captures/sdk-stream.jsonl"  # as given, relative to FIXTURES (the command's cwd)
ROOT = os.geteuid() == 0
TASK_FIXTURE = {"list": [], "fail": [],
                "show": {"zz-000001": {"id": "zz-000001", "created": "2026-10-08T11:00:00Z",
                                       "notes": []}}}


def file_ref(short):
    """A store file's ref, without a line."""
    return ref_of(f"{short}:1").rsplit("#L", 1)[0]


def at(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


_SHARED = {}


class _ModuleCleanups:
    """What `build_index` needs of a test: its scratch directories go with the module."""
    addCleanup = staticmethod(unittest.addModuleCleanup)


def shared():
    """The materialized and indexed fixture homes, built once for the module."""
    if not _SHARED:
        tmp = tempfile.TemporaryDirectory()
        unittest.addModuleCleanup(tmp.cleanup)
        root = Path(tmp.name)
        now = int(time.time() * 1000)
        home = materialize("home", root)
        build_index(_ModuleCleanups, home, root / "state-home", now)
        task_file = root / "tasks-zz-000001.json"
        task_file.write_text(json.dumps(TASK_FIXTURE))
        turns = materialize("turns", root)
        build_index(_ModuleCleanups, turns, root / "state-turns", now)
        degraded = materialize("degraded", root)
        _SHARED.update(
            tmp=root, home=home, state=root / "state-home", state_turns=root / "state-turns",
            env_home=cli_env(home, root / "state-home", task_file),
            env_turns=cli_env(turns, root / "state-turns", None),
            degraded=degraded, env_degraded=cli_env(degraded, root / "state-degraded", None),
            raw_cache={})
    return _SHARED


class Replay(unittest.TestCase):
    """The fixture homes are materialized and indexed once; no test writes to them."""

    @classmethod
    def setUpClass(cls):
        for key, value in shared().items():
            setattr(cls, key, value)

    def run_ok(self, args, env=None, cwd=None):
        """A completed run: its non-coverage objects and its coverage."""
        code, objects, stderr = run_cli(args, env or self.env_home, cwd or self.tmp)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(objects[-1]["type"], "coverage")
        return objects[:-1], objects[-1]

    def search(self, *args, env=None, cwd=None):
        return self.run_ok(["search", *args, "--all-time"], env, cwd)

    def show(self, *args, env=None, cwd=None):
        return self.run_ok(["show", *args], env, cwd)

    def records(self, *args, env=None, cwd=None):
        """A search's record objects by ref (a repeated ref would be a reader bug)."""
        objects, _cov = self.search(*args, env=env, cwd=cwd)
        found = [o for o in objects if o["type"] == "record"]
        by_ref = {o["ref"]: o for o in found}
        self.assertEqual(len(found), len(by_ref), "a ref appeared twice")
        return by_ref

    def session_objects(self, *args, env=None):
        objects, _cov = self.show(*args, env=env)
        return {o["session"]: o for o in objects if o["type"] == "session"}

    def raw(self, session_id, short):
        """The native line of a record, as the reader's --raw prints it, parsed."""
        return self.raw_of_ref(session_id, ref_of(short))

    def raw_of_ref(self, session_id, ref):
        return json.loads(self.raw_records(session_id)[ref]["raw"])

    def raw_records(self, session_id):
        if session_id not in self.raw_cache:
            self.raw_cache[session_id] = self.records("--session", session_id, "--raw", "--copies",
                                                      "--no-limit")
        return self.raw_cache[session_id]

    def assert_pair(self, by_ref, call_short, result_short, is_error):
        call, result = by_ref[ref_of(call_short)], by_ref[ref_of(result_short)]
        self.assertEqual((call["role"], result["role"]), ("tool_call", "tool_output"))
        self.assertEqual(call["call"]["id"], result["call"]["id"])
        self.assertEqual(call["call"]["peer"], result["ref"])
        self.assertEqual(result["call"]["peer"], call["ref"])
        self.assertIs(result["call"]["is_error"], is_error)


class CaseSL1(Replay):
    def test_sl1_calls_blocks_and_unknown_kind(self):
        by_ref = self.records("--session", CA_ID, "--no-limit")
        pairs = {"toolu_fx_park1": ("CA:4#0", "CA:7#0", True),
                 "toolu_fx_status": ("CA:5#0", "CA:6#0", False),
                 "toolu_fx_park2": ("CA:8#0", "CA:9#0", False),
                 "toolu_fx_agent": ("CA:11#0", "CA:12#0", False),
                 "toolu_fx_show": ("CA:17#0", "CA:18#0", False)}
        for call_id, (call, result, is_error) in pairs.items():
            self.assert_pair(by_ref, call, result, is_error)
            self.assertEqual(by_ref[ref_of(call)]["call"]["id"], call_id)
        calls = [o for o in by_ref.values() if o["role"] == "tool_call"]
        self.assertEqual(sorted(o["call"]["id"] for o in calls), sorted(pairs))
        # The results come back in the reverse record order: CA:6 before CA:7.
        self.assertLess(by_ref[ref_of("CA:6#0")]["line"], by_ref[ref_of("CA:7#0")]["line"])
        self.assertGreater(by_ref[ref_of("CA:5#0")]["line"], by_ref[ref_of("CA:4#0")]["line"])
        # CA:3 to CA:5 are one message with apiBlockIndex 0 to 2.
        self.assertEqual([by_ref[ref_of(s)]["message_id"] for s in ("CA:3#0", "CA:4#0", "CA:5#0")],
                         ["msg_fx_m1"] * 3)
        self.assertEqual([by_ref[ref_of(s)]["role"] for s in ("CA:3#0", "CA:4#0", "CA:5#0")],
                         ["assistant", "tool_call", "tool_call"])
        self.assertEqual([self.raw(CA_ID, s)["apiBlockIndex"] for s in ("CA:3#0", "CA:4#0", "CA:5#0")],
                         [0, 1, 2])
        # Every assistant record ran claude-model-a: message.model and requestedModel agree.
        assistant = [o for o in by_ref.values() if o["kind"] == "assistant"]
        self.assertTrue(assistant)
        for record in assistant:
            self.assertEqual(record["model"], {"value": "claude-model-a", "basis": "runtime"})
            native = self.raw_of_ref(CA_ID, record["ref"])
            self.assertEqual((native["message"]["model"], native["requestedModel"]),
                             ("claude-model-a", "claude-model-a"))
        # CA:16 is not dropped; CA:13 is metadata.
        self.assertEqual((by_ref[ref_of("CA:16")]["role"], by_ref[ref_of("CA:16")]["kind"]),
                         ("unknown", "future-record-kind"))
        self.assertEqual(by_ref[ref_of("CA:13")]["role"], "metadata")
        # CA:10 is collapsed by default and, with --copies, re-carries the calls: a copy.
        self.assertNotIn(10, {o["line"] for o in by_ref.values()})
        copies = self.records("--session", CA_ID, "--no-limit", "--copies")
        blob = {r: o for r, o in copies.items() if o.get("copy") == "request_blob"}
        self.assertEqual(set(blob), {ref_of("CA:10#0"), ref_of("CA:10#1"), ref_of("CA:10#2")})
        self.assertEqual({blob[ref_of("CA:10#1")]["call"]["id"], blob[ref_of("CA:10#2")]["call"]["id"]},
                         {"toolu_fx_park1", "toolu_fx_status"})
        for short in ("CA:10#0", "CA:10#1", "CA:10#2"):
            self.assertEqual(blob[ref_of(short)]["kind"], "api-request-blob")
        native = self.raw(CA_ID, "CA:10#1")
        self.assertNotIn("uuid", native)
        self.assertNotIn("timestamp", native)
        # Hard negative: counting tool_use blocks per file gives seven, not five.
        self.assertEqual(len([o for o in copies.values() if o["role"] == "tool_call"]), 7)
        # R10: CA:3 and CA:6 carry a native session_id that is not CA's identity.
        for short in ("CA:3#0", "CA:6#0"):
            native = self.raw(CA_ID, short)
            self.assertEqual((native["sessionId"], native["session_id"]), (CA_ID, CA_NATIVE_OTHER))
        self.assertEqual({o["session"] for o in by_ref.values()}, {CA_ID})


class CaseSL2(Replay):
    def test_sl2_block_release_and_human_records(self):
        mentions = self.records("zz-000001", "--session", CA_ID)
        # The call input alone proves neither outcome: CA:4#0 matches, and so does CA:8#0.
        self.assertIn(ref_of("CA:4#0"), mentions)
        self.assertIn(ref_of("CA:8#0"), mentions)
        objects, _cov = self.show(ref_of("CA:4#0"))
        turn = {o["ref"]: o for o in objects if o["type"] == "record"}
        self.assertEqual(turn[ref_of("CA:4#0")]["call"]["peer"], ref_of("CA:7#0"))
        block = turn[ref_of("CA:7#0")]
        self.assertTrue(block["call"]["is_error"])
        self.assertIn("hook denied", block["text"])
        self.assertEqual(block["call"]["peer"], ref_of("CA:4#0"))
        self.assertEqual(turn[ref_of("CA:8#0")]["call"]["peer"], ref_of("CA:9#0"))
        release = turn[ref_of("CA:9#0")]
        self.assertEqual((release["text"], release["call"]["is_error"]),
                         ('{"id":"zz-000001","warnings":[]}', False))
        # --task: CA:8 is a successful_task_command, CA:4 an unsuccessful one.
        objects, cov = self.search("--task", "zz-000001", "--sessions")
        (session,) = [o for o in objects if o["type"] == "session"]
        self.assertEqual(session["session"], CA_ID)
        evidence = {e["ref"]: e for e in session["task_evidence"]}
        self.assertEqual(set(evidence), {ref_of("CA:4#0"), ref_of("CA:8#0")})  # CA:10 is a copy
        success, attempt = evidence[ref_of("CA:8#0")], evidence[ref_of("CA:4#0")]
        self.assertEqual((success["kind"], success["basis"], success["index_status"],
                          success["result"]),
                         ("successful_task_command", "index_status", "ok", ref_of("CA:9#0")))
        self.assertEqual((attempt["kind"], attempt["basis"], attempt["index_status"],
                          attempt["result"], attempt["is_error"]),
                         ("unsuccessful_task_command", "result_is_error", "unknown",
                          ref_of("CA:7#0"), True))
        self.assertEqual(cov["outcome"], "found")
        # Hard negatives: CA:2 and CA:14 are injected, CA:10 is a collapsed copy.
        self.assertEqual(mentions[ref_of("CA:2")]["role"], "injected")
        every = self.records("--session", CA_ID, "--no-limit")
        self.assertEqual(every[ref_of("CA:14")]["role"], "injected")
        self.assertEqual(every[ref_of("CA:14")]["origin_kind"], "task-notification")
        self.assertTrue(every[ref_of("CA:14")]["text"].startswith("<"))
        self.assertFalse([o for o in mentions.values() if o.get("copy")])
        # CA's human records are CA:1 and CA:15, both origin human; only CA:1 is typed.
        human = self.records("--session", CA_ID, "--role", "human")
        self.assertEqual(set(human), {ref_of("CA:1"), ref_of("CA:15")})
        for record in human.values():
            self.assertEqual((record["role_basis"], record["origin_kind"]), ("origin", "human"))
        self.assertEqual(human[ref_of("CA:1")]["prompt_source"], "typed")
        self.assertNotEqual(human[ref_of("CA:15")].get("prompt_source"), "typed")
        self.assertTrue(human[ref_of("CA:15")]["text"].startswith("<command-message>"))


class CaseSL3(Replay):
    def test_sl3_models_and_controller(self):
        sessions = self.session_objects(XC_ID, "--links")
        xc, xp, xg = sessions[XC_ID], sessions[XP_ID], sessions[XG_ID]
        models = {(m["value"], m["basis"]): m["ref"] for m in xc["models"]}
        # XC: runtime codex-model-b from XC:3 (turn-c1); creation codex-model-a from XC:1.
        self.assertEqual(models[("codex-model-b", "runtime")], ref_of("XC:3"))
        self.assertEqual(models[("codex-model-a", "creation")], ref_of("XC:1"))
        self.assertNotIn(("codex-model-a", "runtime"), models)
        self.assertEqual(self.raw(XC_ID, "XC:3")["payload"]["turn_id"], "turn-c1")
        # XP ran codex-model-a (XP:3); codex-model-b in its spawn arguments (XP:7) is a request.
        xp_models = {(m["value"], m["basis"]): m["ref"] for m in xp["models"]}
        self.assertEqual(xp_models[("codex-model-a", "runtime")], ref_of("XP:3"))
        self.assertEqual(xp_models[("codex-model-b", "requested")], ref_of("XP:7"))
        self.assertNotIn(("codex-model-b", "runtime"), xp_models)
        # XC's controller is XP by child_to_parent from XC:1 (native_metadata).
        native = [link for link in xc["links"] if link["basis"] == "native_metadata"]
        self.assertEqual([(l["kind"], l["target"], l["ref"]) for l in native],
                         [("child_to_parent", XP_ID, ref_of("XC:1"))])
        # Hard negative: XC:1's session_id is XP's, inherited; XC's identity is payload.id.
        meta = self.raw(XC_ID, "XC:1")["payload"]
        self.assertEqual((meta["id"], meta["session_id"]), (XC_ID, XP_ID))
        self.assertEqual(xc["session"], XC_ID)
        self.assertEqual(xc["identity_basis"], "session_meta")
        xc_records = self.records("--session", XC_ID, "--no-limit")
        self.assertEqual([o for o in xc_records.values() if o["kind"] == "session_meta"],
                         [xc_records[ref_of("XC:1")]])
        # R6, XG: runtime codex-model-c from XG:3 (turn-g1); controller XC by child_to_parent
        # from XG:1, depth 2, agent path /root/filer/reviewer; session_id names XP.
        xg_models = {(m["value"], m["basis"]): m["ref"] for m in xg["models"]}
        self.assertEqual(xg_models[("codex-model-c", "runtime")], ref_of("XG:3"))
        self.assertEqual(self.raw(XG_ID, "XG:3")["payload"]["turn_id"], "turn-g1")
        native = [link for link in xg["links"] if link["basis"] == "native_metadata"]
        self.assertEqual([(l["kind"], l["target"], l["ref"]) for l in native],
                         [("child_to_parent", XC_ID, ref_of("XG:1"))])
        meta = self.raw(XG_ID, "XG:1")["payload"]
        self.assertEqual(meta["source"]["subagent"]["thread_spawn"]["depth"], 2)
        self.assertEqual(meta["source"]["subagent"]["thread_spawn"]["agent_path"],
                         "/root/filer/reviewer")
        self.assertEqual(meta["session_id"], XP_ID)
        self.assertNotIn(meta["session_id"], (meta["id"], native[0]["target"]))
        self.assertNotIn(XP_ID, {link["target"] for link in xg["links"]})
        self.assertEqual(xg["session"], XG_ID)

    def test_sl3_claude_child_models(self):
        sessions = self.session_objects(AG_ID, "--links")
        ag, ca = sessions[AG_ID], sessions[CA_ID]
        models = {(m["value"], m["basis"]): m["ref"] for m in ag["models"]}
        self.assertEqual(models[("claude-model-b", "runtime")], ref_of("AG:2"))
        # sonnet (the dispatch input and the child's .meta.json) is a requested alias only.
        self.assertEqual({basis for (value, basis) in models if value == "sonnet"}, {"requested"})
        self.assertTrue(models[("sonnet", "requested")].endswith("agent-a0000000000000b01.meta.json"))
        ca_models = {(m["value"], m["basis"]): m["ref"] for m in ca["models"]}
        self.assertEqual(ca_models[("sonnet", "requested")], ref_of("CA:11#0"))
        # resolvedModel in the launch result (CA:12) is a resolution, not proof of what ran.
        self.assertEqual(ca_models[("claude-model-b", "resolved")], ref_of("CA:12"))
        self.assertNotIn(("claude-model-b", "runtime"), ca_models)
        self.assertNotIn(("sonnet", "runtime"), models)


class CaseSL4(Replay):
    def test_sl4_homes_and_archive(self):
        objects, cov = self.search("--sessions", "--cwd", "/w/beta")
        found = {o["session"]: (o["harness"], o["home"], o["profile"], o["store"])
                 for o in objects if o["type"] == "session"}
        self.assertEqual(found, {
            CW_ID: ("claude-code", "claude-work", "work", "live"),
            CW2_ID: ("claude-code", "claude-work", "work", "live"),
            XW_ID: ("codex", "codex-work", "work", "live")})
        states = {r["root"]: r["state"] for r in cov["roots"]}
        self.assertEqual(states, {
            "claude:projects": "searched", "claude-work:projects": "searched",
            "codex:sessions": "searched", "codex:archived_sessions": "searched",
            "codex-work:sessions": "searched", "codex-work:archived_sessions": "absent"})
        self.assertEqual(sorted(s for s in states.values()), ["absent"] + ["searched"] * 5)
        self.assertEqual(cov["outcome"], "found")  # an absent root is a coverage fact, not an error
        # XA is in .codex/archived_sessions: Codex, personal, archived.
        (xa,) = [o for o in self.show(XA_ID)[0] if o["type"] == "session"]
        self.assertEqual((xa["session"], xa["harness"], xa["home"], xa["profile"], xa["store"],
                          xa["ref"]),
                         (XA_ID, "codex", "codex", "personal", "archived", file_ref("XA")))
        self.assertTrue(xa["ref"].startswith("codex:archived_sessions/"))
        # Hard negative: a reader limited to the default homes misses XW; here the default
        # run (no --home) reaches the work homes and the archive.
        everything, _cov = self.search("--sessions")
        self.assertTrue({XW_ID, XA_ID, AG_ID} <= {o["session"] for o in everything
                                                  if o["type"] == "session"})


class CaseSL5(Replay):
    def test_sl5_human_turns_and_resume_copy(self):
        phrase = "eight review findings"
        human = self.records(phrase, "--role", "human")
        self.assertEqual(set(human), {ref_of("XA:5#0")})
        self.assertEqual(human[ref_of("XA:5#0")]["store"], "archived")
        self.assertEqual(human[ref_of("XA:5#0")]["session"], XA_ID)
        injected = self.records(phrase, "--role", "injected")
        self.assertEqual(set(injected), {ref_of("XA:4#0")})
        self.assertTrue(injected[ref_of("XA:4#0")]["text"].startswith("# AGENTS.md"))
        self.assertNotIn(ref_of("XA:4#0"), human)
        # The push: CW:1; CW2:1 is the same uuid under another sessionId, a resume copy.
        push = self.records("Push", "--role", "human", "--home", "claude-work")
        self.assertEqual(set(push), {ref_of("CW:1"), ref_of("CW2:4")})
        self.assertEqual(push[ref_of("CW:1")]["text"], "Push the branch.")
        self.assertEqual(push[ref_of("CW2:4")]["text"], "Push again after the fix.")
        with_copies = self.records("Push", "--role", "human", "--home", "claude-work", "--copies")
        self.assertEqual(with_copies[ref_of("CW2:1")]["copy"], "resume_history")
        self.assertEqual(with_copies[ref_of("CW2:1")]["text"], "Push the branch.")
        cw1, cw2_1 = self.raw(CW_ID, "CW:1"), self.raw(CW2_ID, "CW2:1")
        self.assertEqual((cw1["uuid"], cw2_1["uuid"]), ("u-w01", "u-w01"))
        self.assertEqual((cw1["sessionId"], cw2_1["sessionId"]), (CW_ID, CW2_ID))
        self.assertNotIn("copy", with_copies[ref_of("CW2:4")])


class CaseSL6(Replay):
    def test_sl6_three_hook_outputs(self):
        outputs = self.records("test-fast", "--profile", "work", "--role", "tool_output",
                               "--no-limit")
        self.assertEqual(set(outputs), {ref_of("CW:3#0"), ref_of("CW:6#0"), ref_of("CW2:6#0")})
        grouped = {}
        for record in outputs.values():
            grouped.setdefault(record["call"]["id"], []).append(record)
        self.assertEqual(set(grouped), {"toolu_fx_push1", "toolu_fx_push2", "toolu_fx_push3"})
        self.assertTrue(all(len(v) == 1 for v in grouped.values()))
        # R10: the durations are found in the outputs' text, wherever they sit in it.
        durations = {call_id: float(re.search(r"(\d+\.\d)s", group[0]["text"]).group(1))
                     for call_id, group in grouped.items()}
        self.assertEqual(durations, {"toolu_fx_push1": 41.2, "toolu_fx_push2": 63.0,
                                     "toolu_fx_push3": 38.9})
        failed = outputs[ref_of("CW:6#0")]
        self.assertTrue(failed["call"]["is_error"])
        self.assertTrue(failed["text"].startswith("Exit code 1"))
        self.assertGreater(failed["text"].index("63.0s"), 0)
        self.assertEqual([call_id for call_id, g in grouped.items() if g[0]["call"]["is_error"]],
                         ["toolu_fx_push2"])
        self.assertEqual({call_id: g[0]["ref"] for call_id, g in grouped.items()},
                         {"toolu_fx_push1": ref_of("CW:3#0"), "toolu_fx_push2": ref_of("CW:6#0"),
                          "toolu_fx_push3": ref_of("CW2:6#0")})
        # Five tool_result blocks match: CW:7#0 (request blob) and CW2:3#0 (resume copy)
        # repeat toolu_fx_push1.
        with_copies = self.records("test-fast", "--profile", "work", "--role", "tool_output",
                                   "--no-limit", "--copies")
        self.assertEqual(len(with_copies), 5)
        self.assertEqual({r: o["copy"] for r, o in with_copies.items() if o.get("copy")},
                         {ref_of("CW:7#0"): "request_blob", ref_of("CW2:3#0"): "resume_history"})
        for short in ("CW:7#0", "CW2:3#0"):
            self.assertEqual(with_copies[ref_of(short)]["call"]["id"], "toolu_fx_push1")
        # CW:4 mentions pre-push but is an injected reminder, not hook output.
        injected = self.records("test-fast", "--profile", "work", "--role", "injected")
        self.assertEqual(injected[ref_of("CW:4")]["role"], "injected")
        self.assertNotIn(ref_of("CW:4"), outputs)
        # The personal home holds none of these.
        objects, cov = self.search("test-fast", "--profile", "personal", "--role", "tool_output")
        self.assertEqual([o for o in objects if o["type"] == "record"], [])


class CaseSL7(Replay):
    def test_sl7_filing_chain(self):
        found = self.records("zz-0000f1", "--no-limit")
        # 1. The filing: the report id appears only in the output at XC:6, not in the call.
        output = found[ref_of("XC:6")]
        self.assertEqual((output["role"], output["session"], output["call"]["id"],
                          output["call"]["peer"]), ("tool_output", XC_ID, "call_fx_file",
                                                    ref_of("XC:5")))
        self.assertIn('"exit_code":0', output["text"])
        self.assertIn("zz-0000f1", output["text"])
        self.assertNotIn(ref_of("XC:5"), found)  # a search of tool inputs alone cannot anchor it
        call = self.records("--session", XC_ID, "--no-limit")[ref_of("XC:5")]
        self.assertEqual((call["role"], call["call"]["id"]), ("tool_call", "call_fx_file"))
        self.assertIn("tasks feedback", call["call"]["command"] if "command" in call["call"]
                      else call["text"])
        self.assertIn("$(cat fb.txt)", call["text"])
        self.assertNotIn("zz-0000f1", call["text"])
        # 2. The controller: child_to_parent XC -> XP from XC:1 (native_metadata).
        sessions = self.session_objects(XC_ID, "--links")
        native = [l for l in sessions[XC_ID]["links"] if l["basis"] == "native_metadata"]
        self.assertEqual([(l["kind"], l["target"], l["ref"]) for l in native],
                         [("child_to_parent", XP_ID, ref_of("XC:1"))])
        # 3. The human turn: XP:6, the only human record in XP; XP:4 and XP:5 are injected.
        xp = self.records("--session", XP_ID, "--no-limit")
        self.assertEqual([r for r, o in xp.items() if o["role"] == "human"], [ref_of("XP:6#0")])
        self.assertEqual([xp[ref_of(s)]["role"] for s in ("XP:4#0", "XP:5#0")], ["injected"] * 2)
        self.assertIn("tasks feedback", xp[ref_of("XP:4#0")]["text"])
        # 4. The dispatch brief: XC:4 is encrypted; XP:7 (spawn_agent) is bound to XC by XP:8.
        brief = [o for r, o in self.records("--session", XC_ID, "--no-limit").items()
                 if o["line"] == 4]
        self.assertIn("encrypted_content", {o["block_type"] for o in brief})
        self.assertEqual({o["role"] for o in brief}, {"dispatch"})
        spawn = xp[ref_of("XP:7")]
        self.assertEqual((spawn["role"], spawn["call"]["tool"], spawn["call"]["id"]),
                         ("tool_call", "spawn_agent", "call_fx_spawn"))
        item = self.raw(XP_ID, "XP:8")["payload"]["item"]
        self.assertEqual((item["id"], item["agent_thread_id"], item["kind"]),
                         ("call_fx_spawn", XC_ID, "started"))
        (binding,) = [l for l in self.session_objects(XP_ID, "--links")[XP_ID]["links"]
                      if l["kind"] == "dispatch_binding"]
        self.assertEqual((binding["target"], binding["basis"], binding["ref"], binding["call"]),
                         (XC_ID, "native_metadata", ref_of("XP:8"),
                          {"id": "call_fx_spawn", "ref": ref_of("XP:7")}))
        # Supporting evidence only: the agent path agrees at XP:8 and XC:1.
        self.assertEqual(item["agent_path"], "/root/filer")
        self.assertEqual(self.raw(XC_ID, "XC:1")["payload"]["agent_path"], "/root/filer")
        # Hard negatives: XP:13 is an assistant mention; CA:17#0 is the only tool input naming
        # the id; CA:15 is a human mention; none of them is ownership.
        self.assertEqual(found[ref_of("XP:13#0")]["role"], "assistant")
        self.assertEqual(found[ref_of("XP:13#0")]["session"], XP_ID)
        inputs = [r for r, o in found.items() if o["role"] == "tool_call"]
        self.assertEqual(inputs, [ref_of("CA:17#0")])
        self.assertEqual(found[ref_of("CA:17#0")]["call"]["command"], "tasks show zz-0000f1")
        self.assertEqual(found[ref_of("CA:17#0")]["call"]["peer"], ref_of("CA:18#0"))
        self.assertIn("title", found[ref_of("CA:18#0")]["text"])
        self.assertEqual(found[ref_of("CA:15")]["role"], "human")
        # The only record carrying the id as a filing result is XC's output.
        filed = [r for r, o in found.items() if o["role"] == "tool_output" and o["session"] != CA_ID]
        self.assertEqual(filed, [ref_of("XC:6")])


class CaseSL8(Replay):
    def test_sl8_reviewer_before_notice(self):
        sessions = self.session_objects(CA_ID, "--links")
        ca, ag = sessions[CA_ID], sessions[AG_ID]
        by_basis = {l["basis"]: l for l in ca["links"]}
        launch = by_basis["native_metadata"]
        self.assertEqual((launch["kind"], launch["target"], launch["ref"]),
                         ("parent_to_child", AG_ID, ref_of("CA:12")))
        self.assertEqual(launch["call"], {"id": "toolu_fx_agent", "ref": ref_of("CA:11#0")})
        self.assertEqual((by_basis["path"]["kind"], by_basis["path"]["target"], by_basis["path"]["ref"]),
                         ("parent_to_child", AG_ID, file_ref("AG")))
        child_link = {l["basis"]: l for l in ag["links"]}["path"]
        self.assertEqual(child_link["call"]["id"], "toolu_fx_agent")  # the .meta.json toolUseId
        # The times: AG:4 at 12:02:40Z, CA:13 queued at 12:02:41Z, CA:14 delivered 12:03:00Z.
        ca_records = self.records("--session", CA_ID, "--no-limit")
        ag_records = self.records("--session", AG_ID, "--no-limit")
        child_last = at(ag_records[ref_of("AG:4#0")]["at"])
        queued, delivered = at(ca_records[ref_of("CA:13")]["at"]), at(ca_records[ref_of("CA:14")]["at"])
        self.assertEqual(child_last, at("2026-10-08T12:02:40Z"))
        self.assertEqual((delivered - child_last).total_seconds(), 20)
        self.assertEqual((queued - child_last).total_seconds(), 1)
        self.assertEqual(ag["last_at"], "2026-10-08T12:02:40.000Z")
        self.assertEqual((ca_records[ref_of("CA:13")]["role"], ca_records[ref_of("CA:14")]["role"],
                          ca_records[ref_of("CA:14")]["origin_kind"]),
                         ("metadata", "injected", "task-notification"))
        content = self.raw(CA_ID, "CA:13")["content"]
        self.assertEqual(content, self.raw(CA_ID, "CA:14")["message"]["content"])
        self.assertEqual(self.raw(CA_ID, "CA:13")["operation"], "enqueue")
        # AG:1 holds the dispatch prompt and is `dispatch`, not human.
        self.assertEqual(ag_records[ref_of("AG:1")]["role"], "dispatch")
        self.assertEqual(ag_records[ref_of("AG:1")]["kind"], "user")
        self.assertNotIn("human", {o["role"] for o in ag_records.values()})
        # The child's identity is its agentId; every AG record carries sessionId CA.
        self.assertEqual({o["session"] for o in ag_records.values()}, {AG_ID})
        natives = [json.loads(o["raw"]) for o in self.raw_records(AG_ID).values()]
        self.assertEqual(len(natives), 4)
        self.assertEqual({n["sessionId"] for n in natives}, {CA_ID})
        self.assertEqual(ag["identity_basis"], "agent_id")
        # Hard negatives: no link from parentUuid, XC:2's parent_turn_id, or XP.
        self.assertEqual(self.raw(CA_ID, "CA:2")["parentUuid"], "u-a01")
        self.assertEqual({l["target"] for l in ca["links"]}, {AG_ID})
        self.assertNotIn("child_to_parent", {l["kind"] for l in ca["links"]})
        self.assertEqual({l["target"] for l in ag["links"]}, {CA_ID})
        xc_sessions = self.session_objects(XC_ID, "--links")
        self.assertIn("parent_turn_id", json.dumps(self.raw(XC_ID, "XC:2")))
        self.assertEqual({l["target"] for l in xc_sessions[XC_ID]["links"]}, {XP_ID})
        self.assertEqual([l for l in xc_sessions[XP_ID]["links"] if l["kind"] == "child_to_parent"], [])
        self.assertNotIn("parent_thread_id", self.raw(XP_ID, "XP:1")["payload"])


class CaseSL9(Replay):
    def test_sl9_sdk_dispatch(self):
        by_ref = self.records("--file", SDK, "--role", "tool_call", "--role", "tool_output",
                              "--no-limit", cwd=FIXTURES)

        def sdk(short):
            return ref_of(short, SDK)
        for child, dispatch, result, is_error in (("SDK:4#0", "toolu_fx_dA", "SDK:7#0", False),
                                                  ("SDK:5#0", "toolu_fx_dB", "SDK:6#0", True)):
            call = by_ref[sdk(child)]
            self.assertEqual(call["dispatch"], {"kind": "sdk_dispatch", "call": dispatch})
            self.assertEqual(call["call"]["peer"], sdk(result))
            self.assertEqual(by_ref[sdk(result)]["dispatch"], {"kind": "sdk_dispatch", "call": dispatch})
            self.assertIs(by_ref[sdk(result)]["call"]["is_error"], is_error)
        self.assertIn("refused", by_ref[sdk("SDK:6#0")]["text"])
        # The dispatches' own results are root events: no dispatch field, parent_tool_use_id null.
        self.assertEqual(by_ref[sdk("SDK:2#0")]["call"]["id"], "toolu_fx_dA")
        self.assertEqual(by_ref[sdk("SDK:8#0")]["call"]["id"], "toolu_fx_dA")
        self.assertEqual(by_ref[sdk("SDK:9#0")]["call"]["id"], "toolu_fx_dB")
        for short in ("SDK:2#0", "SDK:3#0", "SDK:8#0", "SDK:9#0"):
            self.assertNotIn("dispatch", by_ref[sdk(short)], short)
        root_events = self.records("--file", SDK, "--raw", "--no-limit", cwd=FIXTURES)
        for line in (8, 9):
            native = json.loads(root_events[f"file:{SDK}#L{line}#0"]["raw"])
            self.assertIsNone(native["parent_tool_use_id"])
            self.assertEqual(len(native["message"]["content"]), 1)
        # Hard negatives: one shared session_id; results arrive in a different order.
        self.assertEqual({o["session"] for o in by_ref.values()}, {"c0000000-0000-4000-8000-000000000051"})
        self.assertLess(by_ref[sdk("SDK:6#0")]["line"], by_ref[sdk("SDK:7#0")]["line"])
        self.assertLess(by_ref[sdk("SDK:4#0")]["line"], by_ref[sdk("SDK:5#0")]["line"])
        # An sdk_dispatch link names a tool call; it is never child_to_parent, and there is
        # no session link.
        objects, _cov = self.show("--file", SDK, "--links", cwd=FIXTURES)
        (session,) = [o for o in objects if o["type"] == "session"]
        self.assertEqual([(l["kind"], l["target"], l["basis"], l["ref"]) for l in session["links"]],
                         [("sdk_dispatch", "toolu_fx_dA", "native_metadata", sdk("SDK:4")),
                          ("sdk_dispatch", "toolu_fx_dB", "native_metadata", sdk("SDK:5"))])


@unittest.skipIf(ROOT, "root reads a mode-0 file, so CU would not be unreadable")
class CaseSL10(Replay):
    def search_degraded(self, *args):
        return self.search(*args, env=self.env_degraded)

    def test_sl10a_degraded_coverage(self):
        objects, cov = self.search_degraded("needle-term")
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unreadable_file"))
        self.assertEqual([o for o in objects if o["type"] == "record"], [])  # no parsed match
        self.assertEqual(cov["matches"], {"parsed": 0, "unparsed_raw": 2, "collapsed_copies": 0})
        # Raw hits in the unparsed lines are labelled unparsed, never parsed matches of a role.
        unparsed = {o["ref"]: o for o in objects if o["type"] == "unparsed"}
        self.assertEqual({r: (o["reason"], o["raw_match"]) for r, o in unparsed.items()},
                         {ref_of("CD:2"): ("malformed", True), ref_of("XD:3"): ("truncated", True)})
        self.assertNotIn("role", json.dumps(list(unparsed.values())))
        states = {r["root"]: r["state"] for r in cov["roots"]}
        self.assertEqual(states, {
            "claude:projects": "searched", "claude-work:projects": "searched",
            "codex:sessions": "searched", "codex:archived_sessions": "absent",
            "codex-work:sessions": "absent", "codex-work:archived_sessions": "absent"})
        self.assertEqual(cov["files"]["unreadable"],
                         {"count": 1, "items": [file_ref("CU")]})
        self.assertEqual(cov["lines"]["malformed"],
                         {"count": 1, "items": [{"ref": ref_of("CD:2"), "raw_match": True}]})
        self.assertEqual(cov["lines"]["truncated"],
                         {"count": 1, "items": [{"ref": ref_of("XD:3"), "raw_match": True}]})
        self.assertEqual(cov["index"]["state"], "absent")
        self.assertEqual((self.degraded / PATHS["CU"].split("/", 1)[1]).stat().st_mode & 0o777, 0)

    def test_sl10b_missing_session_unknown(self):
        objects, cov = self.show(CF_ID, env=self.env_degraded)
        self.assertEqual(objects, [])  # no candidate: unavailable
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "index_absent"))
        self.assertEqual(cov["sessions"]["items"], [{"id": CF_ID, "candidates": 0, "own": 0}])
        _a, cov_a = self.search_degraded("needle-term")
        self.assertEqual([(r["root"], r["state"]) for r in cov["roots"]],  # Question A's roots
                         [(r["root"], r["state"]) for r in cov_a["roots"]])
        self.assertEqual(cov["index"]["state"], "absent")
        # The only evidence is CD:3, an assistant mention of the clipped command.
        found = self.records("rm -rf", env=self.env_degraded)
        self.assertEqual(set(found), {ref_of("CD:3#0")})
        mention = found[ref_of("CD:3#0")]
        self.assertEqual(mention["role"], "assistant")
        self.assertIn(CF_ID, mention["text"])
        self.assertIn("clipped", mention["text"])
        # Never presented as a recovered command: no tool_call or tool_output carries it.
        self.assertNotIn("tool_call", {o["role"] for o in found.values()})
        self.assertNotIn("tool_output", {o["role"] for o in found.values()})


class LocationControls(Replay):
    def test_o10_claude_children(self):
        sessions = self.session_objects(CA_ID, "--links")
        self.assertEqual({s: o["relation"] for s, o in sessions.items()},
                         {CA_ID: "own", AG_ID: "child"})
        child = sessions[AG_ID]
        # By path and by the index's parent_session.
        self.assertEqual({(l["kind"], l["target"]) for l in child["links"] if l["basis"] in ("path", "index")},
                         {("child_to_parent", CA_ID)})
        self.assertEqual({l["basis"] for l in child["links"]}, {"path", "index"})
        own = self.session_objects(AG_ID)
        self.assertEqual(own[AG_ID]["relation"], "own")
        self.assertEqual(own[AG_ID]["identity_basis"], "agent_id")

    def test_o10_codex_inherited_rows(self):
        # XP lists XC as a child through the index.
        sessions = self.session_objects(XP_ID)
        self.assertEqual({s: o["relation"] for s, o in sessions.items()},
                         {XP_ID: "own", XC_ID: "child"})
        # The fixture shapes the index holds under another id: one file, two session ids.
        conn = sqlite3.connect(self.state_turns / "obs" / "index.sqlite")
        try:
            rows = conn.execute("SELECT f.path, s.session_id FROM sessions s JOIN files f USING (file_id) "
                                "WHERE f.harness = 'codex'").fetchall()
        finally:
            conn.close()
        by_file = {}
        for path, session_id in rows:
            by_file.setdefault(path, set()).add(session_id)
        shared = {Path(p).name: ids for p, ids in by_file.items() if len(ids) > 1}
        (name,) = shared
        self.assertTrue(name.endswith(f"{XK_ID}.jsonl"))
        self.assertEqual(shared[name], {XK_ID, XK_INHERITED})
        # That file is `child` or `inherited` by its native payload.id, not the inherited id.
        sessions = self.session_objects(XK_INHERITED, env=self.env_turns)
        (found,) = sessions.values()
        self.assertEqual((found["session"], found["identity_basis"], found["relation"]),
                         (XK_ID, "session_meta", "child"))
        self.assertIn(found["relation"], ("child", "inherited"))
        self.assertNotEqual(found["session"], XK_INHERITED)

    def test_a01_archive_store(self):
        (xa,) = [o for o in self.show(XA_ID)[0] if o["type"] == "session"]
        self.assertEqual((xa["store"], xa["harness"], xa["relation"]), ("archived", "codex", "own"))
        self.assertTrue(xa["ref"].startswith("codex:archived_sessions/"))
        self.assertEqual(xa["ref"], file_ref("XA"))
        found = self.records("--session", XA_ID, "--no-limit")
        self.assertTrue(found)
        self.assertEqual({o["store"] for o in found.values()}, {"archived"})
        self.assertTrue(all(r.startswith("codex:archived_sessions/") for r in found))
        self.assertEqual(found[ref_of("XA:5#0")]["role"], "human")


if __name__ == "__main__":
    unittest.main()
