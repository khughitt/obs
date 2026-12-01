"""Per-session Lore delivery records: launch F/H, timing bins, coverage and Band joins."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from obs import decoder
from obs.decoder.index import IndexClient
from obs.index import db
from obs.reports import _lore_deliveries as ld
from support.index_samples import index_harness

ROOT = Path(__file__).resolve().parents[2]
DAY = 86_400_000
SINCE, UNTIL = 20 * DAY, 34 * DAY
HOME = "/h"
GLOBAL = HOME + "/.claude/CLAUDE.md"


def parts(*sizes):
    return json.dumps([{"sha256": hashlib.sha256(str(n).encode()).hexdigest(), "utf8_bytes": n} for n in sizes])


class Index:
    """A scratch index holding hand-written rows."""

    def __init__(self, root):
        self.conn = db.open_index(Path(root))
        self.next_file = 1

    def session(self, sid="s", *, harness="claude-code", project="obs", start=21 * DAY,
                end: int | None = 21 * DAY + 600_000,
                subagent=0, interactive=1, superseded=None, path=None, mtime=None, partial_tail=0):
        file_id = self.next_file
        self.next_file += 1
        path = path or f"{HOME}/.claude/projects/-w/{sid}.jsonl"
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, partial_tail) "
            "VALUES (?,?,?,?,?,?,?,?)", (file_id, harness, path, file_id, 100, mtime or (end or start) + 1, 0,
                                         partial_tail))
        self.conn.execute(
            "INSERT INTO sessions (file_id, harness, session_id, project, subagent, interactive, start_ms, end_ms, "
            "superseded_by, model_first, human_turns, assistant_msgs, tool_calls, compactions, interruptions, "
            "active_seconds, questions, questions_with_rec, rec_accepted, rec_free_text, tasks_cmds, commits, "
            "test_runs, waits) VALUES (?,?,?,?,?,?,?,?,?,'m',0,0,0,0,0,0,0,0,0,0,'[]',0,0,'[]')",
            (file_id, harness, sid, project, subagent, interactive, start, end, superseded))
        return file_id

    def turn(self, file_id, response, seq, sid="s", harness="claude-code"):
        self.conn.execute(
            "INSERT INTO turns (file_id, harness, session_id, response_id, seq, at_ms, context_tokens, "
            "cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, thinking_tokens, after_compaction, "
            "output_text_bytes, prompt_bytes, native) VALUES (?,?,?,?,?,0,0,0,0,0,0,0,0,0,0,'{}')",
            (file_id, harness, sid, response, seq))

    def piece(self, file_id, offset, kind, source, text_parts, response, index=0, sid="s", harness="claude-code"):
        self.conn.execute(
            "INSERT INTO injections (file_id, harness, session_id, record_offset, piece_index, response_id, at_ms, "
            "kind, source, bytes, text_parts) VALUES (?,?,?,?,?,?,0,?,?,0,?)",
            (file_id, harness, sid, offset, index, response, kind, source, text_parts))

    def compaction(self, file_id, offset, sid="s"):
        self.conn.execute("INSERT INTO compaction_events (file_id, harness, session_id, record_offset, at_ms, class) "
                          "VALUES (?, 'claude-code', ?, ?, 0, 'unknown')", (file_id, sid, offset))

    def skill(self, file_id, sid="s"):
        self.conn.execute("INSERT INTO skill_calls (file_id, harness, session_id, call_id, at_ms, skill, kind, "
                          "source) VALUES (?, 'claude-code', ?, 'k', 0, 'review', 'native', 'Skill')", (file_id, sid))


def native(pieces=None, reads=None, results=None, decoded=True):
    return {"pieces": pieces or {}, "reads": reads or {}, "results": results or {}, "decoded": decoded}


def fact(record=None, event=None, segments=None, reason=None):
    return {"record": record, "event": event, "segments": segments, "segment_reason": reason}


class LoreRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.index = Index(self.tmp.name)

    def tearDown(self):
        self.index.conn.close()
        self.tmp.cleanup()

    def record(self, facts, sid="s", roots=()):
        row = next(r for r in ld.inventory(self.index.conn, SINCE, UNTIL) if r["session_id"] == sid)
        return ld.session_record(self.index.conn, row, facts, lore_roots=list(roots), closed_before_ms=UNTIL)

    def launch(self, *, hook=True, start_record=False):
        f = self.index.session()
        self.index.turn(f, "r1", 1)
        self.index.piece(f, 10, "instructions", GLOBAL, parts(90_000), "r1")
        self.index.piece(f, 10, "instructions", "/w/.claude/CLAUDE.md", parts(700), "r1", index=1)
        facts = {(10, 0): fact("a0"), (10, 1): fact("a0")}
        if hook:
            self.index.piece(f, 20, "hook_additional_context", None, parts(3_000, 1_500), "r1")
            facts[(20, 0)] = fact("a1", "SessionStart")
        if start_record:
            self.index.piece(f, 30, "hook_success", "lore-hook", parts(10), "r1")
            facts[(30, 0)] = fact("a2", "SessionStart")
        return f, facts

    def test_launch_sums_home_global_file_and_every_hook_string(self):
        _, facts = self.launch()
        record = self.record(native(facts))
        self.assertEqual(record["launch"], {"status": "measured", "reason": None, "F": 90_000, "H": 4_500})
        self.assertEqual(record["deliveries"]["initial"], {"exact": 90_000, "mixed": 4_500})
        self.assertEqual(record["classification"], "complete")

    def test_project_local_file_with_the_global_suffix_is_not_lore(self):
        _, facts = self.launch()
        self.assertEqual(self.record(native(facts))["global_parts"],
                         [json.loads(parts(90_000))[0]["sha256"]])

    def test_no_hook_record_proves_zero_hook_text(self):
        _, facts = self.launch(hook=False)
        self.assertEqual(self.record(native(facts))["launch"]["reason"], "hooks_unverified")
        self.setUp()
        _, facts = self.launch(hook=False, start_record=True)
        self.assertEqual(self.record(native(facts))["launch"]["reason"], "hooks_unverified")

    def test_non_text_hook_or_missing_native_leaves_launch_unknown(self):
        f = self.index.session()
        self.index.turn(f, "r1", 1)
        self.index.piece(f, 10, "instructions", GLOBAL, parts(10), "r1")
        self.index.piece(f, 20, "hook_additional_context", None, None, "r1")
        record = self.record(native({(10, 0): fact("a0"), (20, 0): fact("a1", "SessionStart")}))
        self.assertEqual((record["launch"]["reason"], record["channels"]["hooks"]), ("non_text", "unknown"))
        self.assertEqual(self.record(None)["classification"], "partial")

    def test_ambiguous_anchor_is_unmeasured(self):
        f, facts = self.launch()
        self.index.turn(f, "r2", 1)
        self.assertEqual(self.record(native(facts))["launch"]["reason"], "boundary_unknown")

    def test_repeated_record_counts_once_and_distinct_record_twice(self):
        f, facts = self.launch()
        self.index.piece(f, 40, "instructions", GLOBAL, parts(90_000), "r1")
        facts[(40, 0)] = fact("a0")
        self.assertEqual(self.record(native(facts))["launch"]["F"], 90_000)
        facts[(40, 0)] = fact("b9")
        self.assertEqual(self.record(native(facts))["launch"]["reason"], "global_repeated")

    def test_later_deliveries_are_binned_by_event_and_compaction(self):
        f, facts = self.launch()
        self.index.turn(f, "r2", 2)
        self.index.compaction(f, 50)
        self.index.piece(f, 60, "instructions", GLOBAL, parts(90_000), "r2")
        self.index.piece(f, 70, "hook_additional_context", None, parts(200), "r2")
        self.index.piece(f, 80, "hook_additional_context", None, parts(300), "r2")
        self.index.piece(f, 90, "hook_additional_context", None, parts(400), "r2")
        facts.update({(60, 0): fact("c0"), (70, 0): fact("c1", "UserPromptSubmit"),
                      (80, 0): fact("c2", "SessionStart"), (90, 0): fact("c3")})
        bins = self.record(native(facts))["deliveries"]
        self.assertEqual(bins["reinjection"], {"exact": 90_000, "mixed": 300})
        self.assertEqual(bins["later_hook"], {"exact": 0, "mixed": 200})
        self.assertEqual(bins["later_unknown"], {"exact": 0, "mixed": 400})

    def test_pieces_on_a_response_an_earlier_file_holds_are_inherited(self):
        parent = self.index.session("p", start=20 * DAY + 1)
        self.index.turn(parent, "r1", 1, sid="p")
        _, facts = self.launch()
        record = self.record(native(facts))
        self.assertEqual(record["inherited_pieces"], 3)
        self.assertIn("inherited_pieces", record["reasons"])
        self.assertEqual(record["launch"]["reason"], "global_absent")

    def test_lore_file_read_is_a_bounded_later_amount_and_skills_stay_unknown(self):
        with tempfile.TemporaryDirectory() as lore:
            skill = Path(lore) / "skills/x/SKILL.md"
            _, facts = self.launch()
            record = self.record(native(facts, reads={"c1": ([str(skill)], "r1"), "c2": (["/elsewhere"], "r1")},
                                        results={"c1": 777, "c2": 5}), roots=[os.path.realpath(lore)])
        self.assertEqual(record["deliveries"]["later_unknown"]["mixed"], 777)
        self.assertEqual((record["channels"]["tool_output"], record["lore_reads"]), ("bounded", 1))
        f = self.index.next_file - 1
        self.index.skill(f)
        record = self.record(native(facts))
        self.assertEqual((record["channels"]["skills"], record["classification"]), ("unknown", "partial"))

    def test_a_lore_read_on_an_inherited_response_is_not_charged_again(self):
        parent = self.index.session("p", start=20 * DAY + 1)
        self.index.turn(parent, "r0", 1, sid="p")
        f, facts = self.launch()
        with tempfile.TemporaryDirectory() as lore:
            skill = str(Path(lore) / "SKILL.md")
            record = self.record(native(facts, reads={"old": ([skill], "r0"), "new": ([skill], "r1")},
                                        results={"old": 500, "new": 600}), roots=[os.path.realpath(lore)])
        self.assertEqual((record["deliveries"]["later_unknown"]["mixed"], record["lore_reads"]), (600, 1))

    def test_record_names_the_home_directory_and_task_mix(self):
        f, facts = self.launch()
        self.index.conn.execute("INSERT INTO task_records (task_id, project, status, title, size, complexity, "
                                "child_count, indexed_at_ms) VALUES ('obs-000001', 'obs', 'doing', 't', 'm', "
                                "'high', 0, 0)")
        self.index.conn.execute("INSERT INTO task_events (task_id, note_index, kind, at_ms, session_key, "
                                "evidence_class) VALUES ('obs-000001', 0, 'start', 0, 'claude-code:s', 'claimed')")
        record = self.record(native(facts))
        self.assertEqual((record["home"], record["task"]), (".claude", {"size": "m", "complexity": "high"}))

    def test_open_span_and_undecoded_delivery_are_partial(self):
        f = self.index.session(mtime=UNTIL + 1)
        self.index.turn(f, "r1", 1)
        self.index.piece(f, 10, "instructions", GLOBAL, parts(5), "r1")
        record = self.record(native({(10, 0): fact("a0")}))
        self.assertIn("span_open", record["reasons"])
        self.assertEqual(record["classification"], "partial")

    def test_codex_segments_give_exact_user_instructions_and_missing_hooks_are_unverified(self):
        path = "/h/.codex/sessions/2026/11/20/rollout-x.jsonl"
        f = self.index.session("c", harness="codex", path=path)
        self.index.turn(f, "t1", 1, sid="c", harness="codex")
        self.index.piece(f, 10, "user_injection:# AGENTS.md", "# AGENTS.md", parts(1_100), "t1",
                         sid="c", harness="codex")
        segments = [{"part": 0, "role": "wrapper", "utf8_bytes": 100, "sha256": "a" * 64},
                    {"part": 0, "role": "user_instructions", "utf8_bytes": 900, "sha256": "b" * 64},
                    {"part": 0, "role": "project_doc", "utf8_bytes": 100, "sha256": "c" * 64}]
        record = self.record(native({(10, 0): fact(segments=segments)}), sid="c")
        self.assertEqual(record["deliveries"]["initial"], {"exact": 900, "mixed": 0})
        self.assertEqual(record["launch"]["reason"], "hooks_unverified")
        self.assertIn("developer_instructions_unknown", record["reasons"])
        record = self.record(native({(10, 0): fact(reason="no_separator")}), sid="c")
        self.assertEqual((record["deliveries"]["initial"], record["channels"]["global_file"]),
                         ({"exact": 0, "mixed": 1_100}, "bounded"))
        self.index.piece(f, 20, "developer_instructions", "developer_instructions", parts(12), "t1",
                         sid="c", harness="codex")
        record = self.record(native({(10, 0): fact(segments=segments)}), sid="c")
        self.assertEqual(record["channels"]["developer_instructions"], "bounded")

    def test_inventory_keeps_exclusions_and_unsupported_harnesses(self):
        self.index.session("cross", end=UNTIL + 1)
        self.index.session("open", end=None)
        self.index.session("copy", superseded="x")
        self.index.session("pi", harness="pi", path="/h/.pi/agent/sessions/x.jsonl")
        rows = ld.inventory(self.index.conn, SINCE, UNTIL)
        self.assertEqual(ld.exclusions(rows), {"claude-code": {"crossing": 1, "superseded": 1, "unfinished": 1}})
        records = ld.records(self.index.conn, rows, lambda _row: None, lore_roots=[], closed_before_ms=UNTIL)
        self.assertEqual([(r["session_id"], r["classification"]) for r in records], [("pi", "unobservable")])


class BandJoinTests(unittest.TestCase):
    def attempt(self, root, name, *, sealed=True, digest=None, workers=1, at="2026-11-20T10:00:00Z"):
        directory = root / name
        directory.mkdir(parents=True)
        events: list[dict] = [{"type": "created", "at": at}]
        record = json.dumps({"delivery": {"path": "agent/AGENTS.md", "sha256": "d" * 64, "bytes": 58_288}}).encode()
        if sealed:
            (directory / "worker-context.json").write_bytes(record)
            events.append({"type": "worker-context", "path": "worker-context.json",
                           "sha256": hashlib.sha256(record).hexdigest()})
        for n in range(workers):
            events.append({"type": "runtime-started", "sessionId": f"pi-{name}-{n}", "contextFiles": [
                {"path": f"/state/{name}/agent/AGENTS.md", "digest": digest or "d" * 64, "source": "copied"}]})
        (directory / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_sealed_delivery_joins_matching_runtime_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.attempt(root, "a")
            self.attempt(root, "b", digest="e" * 64)
            self.attempt(root, "c", sealed=False)
            self.attempt(root, "d", workers=0)
            self.attempt(root, "e", at="2026-12-20T10:00:00Z")
            self.attempt(root, "f", workers=2)
            (root / "g").mkdir()
            (root / "g" / "events.jsonl").write_text(json.dumps({"type": "state"}) + "\n")
            since = int(__import__("datetime").datetime(2026, 11, 16, tzinfo=__import__("datetime").timezone.utc)
                        .timestamp() * 1000)
            rows = ld.band_attempts(root, since, since + 14 * DAY, {"pi-a-0": {}})
        launch = {"F": 58_288, "byte_domain": "worker_read_back"}
        self.assertEqual([(r["attempt"], r["worker"], r["launch"], r["reason"], r["whole_session"]) for r in rows], [
            ("a", 0, launch, None, "pi_injections_not_decoded"),
            ("b", 0, None, "runtime_digest_mismatch", "pi_session_not_indexed"),
            ("c", 0, None, "selection_unrecorded", "pi_session_not_indexed"),
            ("d", None, None, "no_worker_started", None),
            ("f", 0, launch, None, "pi_session_not_indexed"),
            ("f", 1, launch, None, "pi_session_not_indexed"),
            ("g", None, None, "created_missing", None)])


class PinnedDecoderTests(unittest.TestCase):
    """Hand-counted native files through the pinned decoder, the index and the reader."""

    def test_claude_and_codex_native_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            global_text, hook = "G" * 1_000 + "é", ["start hook", "second"]
            claude = home / ".claude/projects/-w/c1.jsonl"
            claude.parent.mkdir(parents=True)
            common = {"sessionId": "c1", "cwd": "/w", "entrypoint": "cli", "version": "2.1.300",
                      "isSidechain": False}

            def line(n, **body):
                return json.dumps({**common, "uuid": f"x{n}", "timestamp": f"2026-11-20T10:00:{n:02d}.000Z",
                                   **body}) + "\n"
            claude.write_text("".join([
                line(0, type="attachment", attachment={"type": "instructions", "files": [
                    {"path": str(home / ".claude/CLAUDE.md"), "content": global_text},
                    {"path": "/w/.claude/CLAUDE.md", "content": "local"}]}),
                line(1, type="attachment", attachment={"type": "hook_additional_context", "content": hook,
                                                       "hookEvent": "SessionStart", "hookName": "SessionStart"}),
                line(2, type="user", message={"role": "user", "content": [{"type": "text", "text": "hi"}]}),
                line(3, type="assistant", message={"role": "assistant", "id": "m1", "model": "m",
                                                   "content": [{"type": "text", "text": "ok"}],
                                                   "usage": {"input_tokens": 1, "output_tokens": 1}}),
            ]))
            codex = home / ".codex/sessions/2026/11/20/rollout-2026-11-20T10-00-00-0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b.jsonl"
            codex.parent.mkdir(parents=True)
            agents = ("# AGENTS.md instructions for /w\n\n<INSTRUCTIONS>\n" + "U" * 300
                      + "\n\n--- project-doc ---\n\n" + "P" * 40 + "\n</INSTRUCTIONS>")

            def rollout(n, kind, payload):
                return json.dumps({"timestamp": f"2026-11-20T10:00:{n:02d}.000Z", "type": kind,
                                   "payload": payload}) + "\n"
            sid = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
            def developer(text, kind, provenance=None):
                metadata = {"content_item_kinds": [kind]}
                if provenance is not None:
                    metadata["content_item_metadata"] = [{"provenance": provenance}]
                return {"type": "message", "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                        "internal_chat_message_metadata_passthrough": metadata}

            config, first_hook, second_hook, later_hook = "configured é", "hook é", "second hook", "later hook"
            launch_hook_bytes = len(first_hook.encode()) + len(second_hook.encode())
            hook_proof = {"type": "harness", "hook": True}
            codex.write_text("".join([
                rollout(0, "session_meta", {"id": sid, "cwd": "/w"}),
                rollout(1, "response_item", {"type": "message", "role": "user",
                                             "content": [{"type": "input_text", "text": agents}]}),
                rollout(2, "response_item", developer(config, "generic.developer_instructions",
                        {"type": "developer_instructions", "from_additional_requirements": False})),
                rollout(3, "response_item", developer(first_hook, "hooks.additional_context", hook_proof)),
                rollout(4, "response_item", developer(second_hook, "hooks.additional_context")),
                rollout(5, "response_item", developer("unattributed config", "generic.developer_instructions")),
                rollout(6, "event_msg", {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": 5, "output_tokens": 1},
                    "total_token_usage": {"input_tokens": 5, "output_tokens": 1},
                    "model_context_window": 1000}}),
                rollout(7, "response_item", developer(later_hook, "hooks.additional_context", hook_proof)),
                rollout(8, "event_msg", {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": 6, "output_tokens": 1},
                    "total_token_usage": {"input_tokens": 11, "output_tokens": 2},
                    "model_context_window": 1000}}),
            ]))
            conn = db.open_index(home / "state")
            now = 1_800_000_000_000
            index_harness(conn, "claude-code", claude, now)
            index_harness(conn, "codex", codex, now)
            env = {"PATH": os.defpath, "HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null",
                   "GIT_CONFIG_NOSYSTEM": "1"}
            roots = [{"harness": "claude-code", "path": str(home / ".claude/projects")},
                     {"harness": "codex", "path": str(home / ".codex/sessions")}]
            since = 1_795_000_000_000
            rows = ld.inventory(conn, since, now)
            with IndexClient(env, ROOT, decoder.pinned_revision(ROOT), roots=roots,
                             harnesses=("claude-code", "codex")) as client:
                info = codex.stat()
                source = {"path": str(codex), "size": info.st_size,
                          "identity": {"device": info.st_dev, "inode": info.st_ino}}
                unattributed, = [event for event in client.events(source, harness="codex")
                                 if "unattributed_developer_instructions" in event]
                self.assertEqual(unattributed["unattributed_developer_instructions"], [0])
                self.assertEqual(unattributed["injections"], [])
                records = {r["harness"]: r for r in ld.records(conn, rows, ld.decoder_reader(client),
                                                               lore_roots=[], closed_before_ms=now)}
            conn.close()
        expected_f = len(global_text.encode())
        expected_h = sum(len(s.encode()) for s in hook)
        self.assertEqual(records["claude-code"]["launch"], {"status": "measured", "reason": None,
                                                            "F": expected_f, "H": expected_h})
        self.assertEqual(records["claude-code"]["global_parts"],
                         [hashlib.sha256(global_text.encode()).hexdigest()])
        record = records["codex"]
        self.assertEqual(record["launch"], {"status": "measured", "reason": None,
                                            "F": 300, "H": launch_hook_bytes})
        self.assertEqual(record["deliveries"]["initial"],
                         {"exact": 300, "mixed": len(config.encode()) + launch_hook_bytes})
        self.assertEqual(record["deliveries"]["later_unknown"], {"exact": 0, "mixed": len(later_hook.encode())})
        self.assertEqual(record["channels"]["developer_instructions"], "unknown")
        self.assertIn("developer_instructions_unattributed", record["reasons"])
        self.assertEqual(record["classification"], "partial", record["reasons"])


if __name__ == "__main__":
    unittest.main()
