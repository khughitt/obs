from support.index_samples import index_sample, index_harness
from support.harness_metadata import DECLARATIONS
import gc
import hashlib
import inspect
import json
import os
import sqlite3
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from obs.evidence import calls, failures
from obs.index import db
from obs.index.db import Restart
from obs.work import join
from support import schema9_main
from harness.test_claude import REASON, TURN_ENDS


class Stub:
    @staticmethod
    def parse(lines, state):
        for offset, line in lines:
            r = json.loads(line)
            if r.get("restart") and "restarted" not in state:
                raise Restart("switch", {"usage_source": "record"})
            state["n"] = state.get("n", 0) + 1
            state.setdefault("sessions", {}).setdefault(r["s"], {"at": r["t"]})
            yield {"table": "turns", "session_id": r["s"], "response_id": r["r"],
                   "seq": state["n"], "at_ms": r["t"], "model": "m", "context_tokens": 10,
                   "cached_tokens": 4, "cache_write_tokens": 1, "uncached_tokens": 6,
                   "output_tokens": 2, "thinking_tokens": 0, "context_window": None,
                   "after_compaction": False, "output_text_bytes": 8, "prompt_bytes": 3,
                   "native": {}}

    @staticmethod
    def session_rows(state):
        return [dict(session_id=s, project=None, worktree=None, cwd="/checkout",
                     entrypoint="cli", model_first="m",
                     parent_session=state.get("parent_session"), subagent=False,
                     interactive=True, start_ms=v["at"], end_ms=v["at"], human_turns=1,
                     assistant_msgs=1, tool_calls=0, compactions=0, interruptions=0,
                     active_seconds=0.0, questions=0, questions_with_rec=0, rec_accepted=0,
                     rec_free_text=0, tasks_cmds={}, commits=0, test_runs=0, waits=[])
                for s, v in state.get("sessions", {}).items()]


def line(r, s="a", t=1000, **extra):
    return json.dumps({"r": r, "s": s, "t": t, **extra}) + "\n"


def rewrite_in_place(path, text):
    # Keeps the inode, so same-size text takes the replaced-file path; a coarse kernel
    # clock can give two writes in the same tick the same nanosecond, so move mtime_ns
    # within the indexed millisecond.
    info = path.stat()
    ms = info.st_mtime_ns // 1_000_000
    ns = ms * 1_000_000 + (info.st_mtime_ns + 1) % 1_000_000
    path.write_text(text)
    os.utime(path, ns=(info.st_atime_ns, ns))


def codex_rec(kind, payload, ts="2026-09-04T09:38:28.000Z"):
    return json.dumps({"timestamp": ts, "type": kind, "payload": payload}) + "\n"


def codex_fixture(session_id):
    return [
        codex_rec("session_meta", {"id": session_id, "cwd": "/checkout",
                                   "originator": "codex-tui", "thread_source": "user"}),
        codex_rec("turn_context", {"model": "gpt-5.6-sol", "effort": "high",
                                   "cwd": "/checkout"}),
        codex_rec("response_item", {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": "do x"}]}),
        codex_rec("response_item", {"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "done"}]}),
    ]


def codex_count(total=100):
    usage = {"input_tokens": total, "cached_input_tokens": 0,
             "cache_write_input_tokens": 0, "output_tokens": 5,
             "reasoning_output_tokens": 1, "total_tokens": total + 5}
    return codex_rec("event_msg", {"type": "token_count", "info": {
        "total_token_usage": usage, "last_token_usage": usage,
        "model_context_window": 258400}}, "2026-09-04T09:38:45.000Z")


def codex_usage_record(response_id):
    return codex_rec("token_usage_record", {"response_id": response_id, "usage": {
        "input_tokens": 20196, "cached_input_tokens": 11904,
        "cache_write_input_tokens": 0, "output_tokens": 395,
        "reasoning_output_tokens": 149}}, "2026-09-04T09:38:46.000Z")


class IndexTests(unittest.TestCase):
    def test_existing_index_gains_long_doing_fields_without_losing_tasks(self):
        self.conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                          "indexed_at_ms) VALUES ('a', 'a-000001', 'doing', 'task', 0, 1)")
        # Simulate the current schema before long-doing and decay evidence were introduced.
        for column in ("root_status", "depends", "decayed"):
            present = {row[1] for row in self.conn.execute("PRAGMA table_info(task_records)")}
            if column in present:
                self.conn.execute(f"ALTER TABLE task_records DROP COLUMN {column}")
        self.conn.commit()
        repaired = db.open_index(self.state)
        self.addCleanup(repaired.close)
        columns = {row[1] for row in repaired.execute("PRAGMA table_info(task_records)")}
        self.assertTrue({"root_status", "depends", "decayed"} <= columns)
        self.assertEqual(repaired.execute(
            "SELECT task_id, root_status, depends, decayed FROM task_records").fetchall(),
            [("a-000001", None, "[]", 0)])

    def test_nested_transaction_rolls_back_only_its_scope_and_never_commits_its_parent(self):
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO outcome_unplaced VALUES ('outer', 1, 'keep')")
            with self.assertRaisesRegex(ValueError, "fail inner"):
                with db.transaction(self.conn):
                    self.conn.execute("INSERT INTO outcome_unplaced VALUES ('inner', 1, 'discard')")
                    raise ValueError("fail inner")
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(self.conn.execute("SELECT locator FROM outcome_unplaced").fetchall(), [("outer",)])
        self.assertFalse(self.conn.in_transaction)
        with self.assertRaisesRegex(ValueError, "fail outer"):
            with db.transaction(self.conn):
                with db.transaction(self.conn):
                    self.conn.execute("INSERT INTO outcome_unplaced VALUES ('joined', 1, 'discard')")
                self.assertTrue(self.conn.in_transaction)
                raise ValueError("fail outer")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT locator FROM outcome_unplaced").fetchall(), [("outer",)])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "obs"
        self.conn = db.open_index(self.state)
        # A lambda, not self.conn.close: migration tests reopen self.conn.
        self.addCleanup(lambda: self.conn.close())
        self.path = self.dir / "store" / "a.jsonl"
        self.path.parent.mkdir()

    def run_index(self, now=1):
        return db.index_file(self.conn, "claude-code", self.path, Stub, now)

    def count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_factory_receives_held_span_not_discovery_stat(self):
        for replay in (False, True):
            for replacement in (False, True):
                with self.subTest(replay=replay, replacement=replacement):
                    self.path.write_text(line("discovered"))
                    discovered = self.path.stat()
                    if replacement:
                        other = self.path.with_name("replacement")
                        other.write_text(line("held", t=2000))
                        other.replace(self.path)
                    else:
                        self.path.write_text(line("held", t=2000) + line("added"))
                    held = self.path.stat()
                    received = []
                    def factory(source):
                        received.append(source)
                        return Stub
                    logical = self.dir / ("logical-" + str(replacement)) if replay else self.path
                    result = db.index_file(self.conn, "claude-code", logical, None, 1,
                                           read_path=self.path if replay else None,
                                           adapter_factory=factory)
                    expected = {"path": str(logical), "size": held.st_size,
                                "identity": {"device": held.st_dev, "inode": held.st_ino}}
                    if replay:
                        expected["read_path"] = str(self.path)
                    self.assertEqual(received, [expected])
                    self.assertNotEqual((discovered.st_size, discovered.st_ino),
                                        (held.st_size, held.st_ino))
                    self.assertGreater(result["rows"], 0)
                    self.assertEqual(self.conn.execute(
                        "SELECT size, inode FROM files WHERE path = ?", (str(logical),)
                    ).fetchone(), (held.st_size, held.st_ino))

    def test_unchanged_file_never_constructs_or_calls_decoder(self):
        self.path.write_text(line("r1"))
        self.run_index()
        def forbidden(source):
            self.fail("unchanged source constructed its decoder adapter")
        result = db.index_file(self.conn, "claude-code", self.path, None, 2,
                               adapter_factory=forbidden)
        self.assertTrue(result["unchanged"])
        self.assertEqual(self.count("turns"), 1)

    def test_factory_requires_exactly_one_adapter_source(self):
        self.path.write_text(line("r1"))
        for adapter, factory in ((None, None), (Stub, lambda source: Stub)):
            with self.subTest(adapter=adapter), self.assertRaises(ValueError):
                db.index_file(self.conn, "claude-code", self.path, adapter, 1,
                              adapter_factory=factory)
        self.assertEqual(self.count("files"), 0)

    def test_factory_restart_reuses_span_and_rolls_back_fault(self):
        self.path.write_text(line("kept"))
        self.run_index()
        before_files = self.conn.execute("SELECT * FROM files").fetchall()
        before_turns = self.conn.execute("SELECT * FROM turns").fetchall()
        self.path.write_text(line("replacement", restart=True) + line("partial")[:-3])
        received, states = [], []
        class Fault:
            @staticmethod
            def parse(lines, state):
                states.append(dict(state))
                yield from Stub.parse(lines, state)
                raise RuntimeError("late fault after seeded retry")
            session_rows = Stub.session_rows
        def factory(source):
            received.append(source)
            return Fault
        with self.assertRaisesRegex(RuntimeError, "late fault"):
            db.index_file(self.conn, "claude-code", self.path, None, 2,
                          adapter_factory=factory)
        self.assertEqual(len(received), 1)
        self.assertEqual(states, [{}, {"restarted": True, "usage_source": "record"}])
        self.assertEqual(self.conn.execute("SELECT * FROM files").fetchall(), before_files)
        self.assertEqual(self.conn.execute("SELECT * FROM turns").fetchall(), before_turns)
        result = db.index_file(self.conn, "claude-code", self.path, None, 3,
                               adapter_factory=lambda source: Stub)
        self.assertTrue(result["restarted"])
        self.assertTrue(result["partial_tail"])
        self.assertEqual(self.conn.execute("SELECT response_id FROM turns").fetchall(),
                         [("replacement",)])

    def test_parsing_leaves_session_placement_to_the_run(self):
        self.path.write_text(line("r1"))
        self.run_index()
        self.assertEqual(self.conn.execute("SELECT project, worktree FROM sessions").fetchone(), (None, None))

    def test_append_resumes_from_offset_and_keeps_partial_tail(self):
        self.path.write_text(line("r1") + line("r2")[:-5])
        stats = self.run_index()
        self.assertEqual((self.count("turns"), stats["partial_tail"]), (1, True))
        with open(self.path, "a") as h:
            h.write(line("r2")[-5:] + line("r3"))
        stats = self.run_index(now=2)
        self.assertEqual((self.count("turns"), stats["partial_tail"], stats["rows"]),
                         (3, False, 2))
        offset = self.conn.execute("SELECT byte_offset FROM files").fetchone()[0]
        self.assertEqual(offset, self.path.stat().st_size)

    def test_shrunk_or_replaced_file_is_reread_by_file_id(self):
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        self.path.write_text(line("r9"))
        self.run_index(now=2)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT response_id FROM turns")],
                         ["r9"])
        self.assertEqual(self.count("files"), 1)
        new = self.path.with_name("tmp")
        new.write_text(line("r1") + line("r2") + line("r3"))
        os.replace(new, self.path)
        self.run_index(now=3)
        self.assertEqual(self.count("turns"), 3)

    def test_same_size_mtime_change_rereads_whole_file(self):
        # obs-9f6e83: an idle transcript whose mtime moves in place, same inode and size,
        # is read again from byte zero; an untouched one is not.
        self.path.write_text(line("r1") + line("r2"))
        size, inode = self.path.stat().st_size, self.path.stat().st_ino
        self.run_index()
        stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["bytes"]), (True, 0))
        info = self.path.stat()
        os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns + 60_000_000_000))
        self.assertEqual((self.path.stat().st_size, self.path.stat().st_ino), (size, inode))
        stats = self.run_index(now=3)
        self.assertFalse(stats["unchanged"])
        self.assertEqual((stats["bytes"], stats["rows"], stats["restarted"]), (size, 2, False))
        self.assertEqual(self.count("turns"), 2)
        self.assertEqual(self.run_index(now=4)["bytes"], 0)

    def test_missing_file_keeps_rows(self):
        self.path.write_text(line("r1"))
        self.run_index()
        self.path.unlink()
        self.assertEqual(db.mark_missing(self.conn, "claude-code", set(), 5), 1)
        self.assertEqual(self.count("turns"), 1)
        self.assertEqual(self.conn.execute(
            "SELECT missing_since_ms FROM files").fetchone()[0], 5)

    def test_overlapping_files_dedupe_and_replacement(self):
        other = self.path.with_name("b.jsonl")
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        other.write_text(line("r1", s="b") + line("r2", s="b") + line("r3", s="b"))
        db.index_file(self.conn, "claude-code", other, Stub, 2)
        self.assertEqual(self.count("turns"), 5)
        self.assertEqual(self.count("turns_unique"), 3)
        db.supersede_sessions(self.conn)
        rows = dict(self.conn.execute("SELECT session_id, superseded_by FROM sessions"))
        self.assertEqual(rows, {"a": "b", "b": None})
        other.write_text(line("r1", s="b") + line("r3", s="b"))
        db.index_file(self.conn, "claude-code", other, Stub, 3)
        self.assertEqual(self.count("turns_unique"), 3)
        db.supersede_sessions(self.conn)
        self.assertEqual(dict(self.conn.execute(
            "SELECT session_id, superseded_by FROM sessions")), {"a": None, "b": None})

    def test_supersession_requires_total_overlap_not_only_more_turns(self):
        full = self.path.with_name("full.jsonl")
        partial = self.path.with_name("partial.jsonl")
        self.path.write_text(line("r1") + line("r2"))
        full.write_text(line("r1", s="full") + line("r2", s="full")
                        + line("r3", s="full"))
        partial.write_text(line("r1", s="partial") + line("r4", s="partial")
                           + line("r5", s="partial") + line("r6", s="partial"))
        self.run_index()
        db.index_file(self.conn, "claude-code", full, Stub, 2)
        db.index_file(self.conn, "claude-code", partial, Stub, 3)

        self.assertEqual(db.supersede_sessions(self.conn), 1)
        self.assertEqual(dict(self.conn.execute(
            "SELECT session_id, superseded_by FROM sessions")),
            {"a": "full", "full": None, "partial": None})

    def test_tool_runs_is_indexed_by_harness_and_session(self):
        indexes = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertIn("tool_runs_by_session", indexes)

    def test_supersession_query_is_set_based_and_uses_response_index(self):
        plan = "\n".join(row[3] for row in self.conn.execute(
            "EXPLAIN QUERY PLAN " + db.SUPERSEDE_UPDATE))
        self.assertNotIn("CORRELATED", plan)
        self.assertIn("turns_by_response", plan)

    def test_restart_rereads_from_zero_in_one_transaction(self):
        self.path.write_text(line("r1"))
        self.run_index()
        with open(self.path, "a") as h:
            h.write(line("r2", restart=True))
        stats = self.run_index(now=2)
        self.assertTrue(stats["restarted"])
        self.assertEqual(self.count("turns"), 2)
        self.assertEqual(self.conn.execute("SELECT MAX(seq) FROM turns").fetchone()[0], 2)
        saved = json.loads(self.conn.execute("SELECT parser_state FROM files").fetchone()[0])
        self.assertTrue(saved["restarted"])
        self.assertEqual(saved["usage_source"], "record")
        self.assertEqual(self.conn.execute("SELECT usage_source FROM files").fetchone()[0],
                         "record")

    def test_second_restart_rolls_back(self):
        class Twice(Stub):
            @staticmethod
            def parse(lines, state):
                raise Restart("again")

        self.path.write_text(line("r1"))
        self.run_index()
        with open(self.path, "a") as h:
            h.write(line("r2"))
        with self.assertRaises(Restart):
            db.index_file(self.conn, "claude-code", self.path, Twice, 2)
        self.assertEqual(self.count("turns"), 1)

    def test_same_response_id_in_unrelated_sessions_is_not_merged(self):
        other = self.path.with_name("b.jsonl")
        self.path.write_text(line("tc:a:0", s="a"))
        self.run_index()
        other.write_text(line("tc:b:0", s="b"))
        db.index_file(self.conn, "claude-code", other, Stub, 2)
        self.assertEqual(self.count("turns_unique"), 2)
        db.supersede_sessions(self.conn)
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT superseded_by FROM sessions")], [None, None])

    def test_codex_count_to_record_restart_matches_fresh_full_parse(self):
        lines = codex_fixture("c1") + [codex_count()]
        self.path.write_text("".join(lines))
        index_harness(self.conn, "codex", self.path, 1)
        with open(self.path, "a") as handle:
            handle.write(codex_usage_record("resp_2"))
        stats = index_harness(
            self.conn, "codex", self.path, 2)

        fresh = db.open_index(self.dir / "fresh-state")
        self.addCleanup(fresh.close)
        index_harness(fresh, "codex", self.path, 2)
        rows = list(self.conn.execute("SELECT * FROM turns ORDER BY response_id"))
        self.assertTrue(stats["restarted"])
        self.assertEqual(rows, list(fresh.execute("SELECT * FROM turns ORDER BY response_id")))
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.conn.execute("SELECT response_id FROM turns").fetchone()[0],
                         "resp_2")
        self.assertEqual(self.conn.execute("SELECT usage_source FROM files").fetchone()[0],
                         "record")
        saved = json.loads(self.conn.execute("SELECT parser_state FROM files").fetchone()[0])
        self.assertEqual(saved["identity"], {"thread_id": "c1", "ancestors": [], "conflicts": []})

    def test_codex_prompt_before_context_survives_incremental_split(self):
        meta, context, user, assistant = codex_fixture("c1")
        self.path.write_text(meta + user)
        index_harness(self.conn, "codex", self.path, 1)
        offset, saved = self.conn.execute(
            "SELECT byte_offset, parser_state FROM files").fetchone()
        self.assertEqual(offset, self.path.stat().st_size)
        self.assertEqual(json.loads(saved)["consumer"]["open_turn"]["prompt_bytes"], 4)

        with self.path.open("a") as handle:
            handle.write(context + assistant + codex_count())
        index_harness(self.conn, "codex", self.path, 2)
        self.assertEqual(self.conn.execute(
            "SELECT prompt_bytes, output_text_bytes, model FROM turns").fetchone(),
            (4, 4, "gpt-5.6-sol"))
        incremental = list(self.conn.execute("SELECT * FROM turns"))
        index_harness(self.conn, "codex", self.path, 3,
                         full=True)
        self.assertEqual(list(self.conn.execute("SELECT * FROM turns")), incremental)

    def test_codex_count_ids_include_session_at_same_offset(self):
        other = self.path.with_name("b.jsonl")
        first = codex_fixture("c1")
        second = codex_fixture("c2")
        self.assertEqual(sum(map(len, first)), sum(map(len, second)))
        self.path.write_text("".join(first + [codex_count()]))
        other.write_text("".join(second + [codex_count()]))
        index_harness(self.conn, "codex", self.path, 1)
        index_harness(self.conn, "codex", other, 2)

        self.assertEqual(self.count("turns_unique"), 2)
        self.assertEqual({row[0] for row in self.conn.execute(
            "SELECT response_id FROM turns_unique")},
            {f"tc:c1:{sum(map(len, first))}", f"tc:c2:{sum(map(len, second))}"})
        self.assertEqual(db.supersede_sessions(self.conn), 0)
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT superseded_by FROM sessions")], [None, None])

    def test_unsafe_state_dir_is_refused(self):
        self.state.chmod(0o755)
        with self.assertRaises(PermissionError):
            db.open_index(self.state)

    def test_intermediate_state_dir_symlink_is_refused(self):
        target = self.dir / "target"
        target.mkdir(mode=0o700)
        link = self.dir / "link"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            db.open_index(link / "obs")
        self.assertEqual(list(target.iterdir()), [])

    def test_state_dir_and_index_require_exact_modes(self):
        self.conn.close()
        self.state.chmod(0o1700)
        with self.assertRaises(PermissionError):
            db.open_index(self.state)
        self.state.chmod(0o700)
        database = self.state / "index.sqlite"
        database.chmod(0o1600)
        with self.assertRaises(PermissionError):
            db.open_index(self.state)

    def test_hard_linked_index_is_refused(self):
        self.conn.close()
        other = self.dir / "other.sqlite"
        os.link(self.state / "index.sqlite", other)
        with self.assertRaises(OSError):
            db.open_index(self.state)

    def test_connection_uses_validated_database_after_path_swap(self):
        self.conn.execute("CREATE TABLE validated_only (value INTEGER)")
        self.conn.close()
        database = self.state / "index.sqlite"
        moved = self.state / "validated.sqlite"
        replacement = self.state / "replacement.sqlite"
        replacement.touch(mode=0o600)
        connect = sqlite3.connect

        def swap_then_connect(path, *args, **kwargs):
            database.rename(moved)
            replacement.rename(database)
            return connect(path, *args, **kwargs)

        with patch("obs.index.db.sqlite3.connect", side_effect=swap_then_connect):
            conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("validated_only", tables)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_normalize_usage_per_harness(self):
        from harness.test_claude import run, fixture
        rows, _ = run(fixture())
        turn = next(row for row in rows if row['table'] == 'turns')
        self.assertEqual({key: turn[key] for key in ('context_tokens', 'cached_tokens',
                         'cache_write_tokens', 'uncached_tokens', 'output_tokens', 'thinking_tokens')},
                         {"context_tokens": 48926, "cached_tokens": 24841,
                          "cache_write_tokens": 24083, "uncached_tokens": 24085,
                          "output_tokens": 573, "thinking_tokens": 371})
        from support.codex_records import META, record
        from support.codex_index_facts import mapped, stream
        rows, _, _ = mapped(stream(list(enumerate([META, record("r")])), {}))
        turn = next(row for row in rows if row['table'] == 'turns')
        self.assertEqual({key: turn[key] for key in ('context_tokens', 'cached_tokens',
                         'cache_write_tokens', 'uncached_tokens', 'output_tokens', 'thinking_tokens')},
                         {"context_tokens": 20196, "cached_tokens": 11904,
                          "cache_write_tokens": 0, "uncached_tokens": 8292,
                          "output_tokens": 395, "thinking_tokens": 149})

    def test_initial_state_is_kept_when_rereading_from_zero(self):
        self.path.write_text(line("r1"))
        for kwargs in ({}, {"full": True}):
            db.index_file(self.conn, "claude-code", self.path, Stub, 1,
                             initial_state={"parent_session": "p"}, **kwargs)
            self.assertEqual(self.conn.execute(
                "SELECT parent_session FROM sessions").fetchone()[0], "p")
        new = self.path.with_name("tmp")
        new.write_text(line("r2"))
        os.replace(new, self.path)
        db.index_file(self.conn, "claude-code", self.path, Stub, 2,
                         initial_state={"parent_session": "p"})
        self.assertEqual(self.conn.execute(
            "SELECT parent_session FROM sessions").fetchone()[0], "p")

    def test_skill_calls_rows_insert_and_delete_with_the_file(self):
        class SkillStub(Stub):
            @staticmethod
            def parse(lines, state):
                yield from Stub.parse(lines, state)
                yield {"table": "skill_calls", "session_id": "a", "response_id": "r1",
                       "call_id": "call_1", "at_ms": 1000, "skill": "tasks",
                       "kind": "native", "source": "Skill"}

        self.path.write_text(line("r1"))
        db.index_file(self.conn, "claude-code", self.path, SkillStub, 1)
        self.assertEqual(self.count("skill_calls"), 1)
        self.assertEqual(self.conn.execute("SELECT indexed_schema FROM files").fetchone()[0],
                         db.FILE_SCHEMA)
        rewrite_in_place(self.path, line("r9"))
        self.run_index(now=2)
        self.assertEqual(self.count("skill_calls"), 0)

    def test_version_one_index_reparses_present_files_and_keeps_missing_history(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        # Downgrade the index to version 1: drop the column and the table this slice adds.
        self.conn.execute("ALTER TABLE files DROP COLUMN indexed_schema")
        self.conn.execute("DROP VIEW skill_calls_unique")
        self.conn.execute("DROP TABLE skill_calls")
        self.conn.execute("PRAGMA user_version = 1")
        self.conn.close()
        other.unlink()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT indexed_schema FROM files ORDER BY path")], [1, 1])
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {str(self.path)}, 2), 1)
        stats = self.run_index(now=3)
        self.assertEqual(stats["rows"], 1)
        rows = {r[0]: r[1] for r in self.conn.execute(
            "SELECT path, indexed_schema FROM files")}
        self.assertEqual(rows, {str(self.path): db.FILE_SCHEMA, str(other): 1})
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT response_id FROM turns ORDER BY response_id")], ["r1", "r2"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE indexed_schema < ? AND missing_since_ms IS NOT NULL",
            (db.FILE_SCHEMA,)).fetchone()[0], 1)
        unchanged = self.run_index(now=4)
        self.assertEqual(unchanged["rows"], 0)

    def test_interrupted_or_downgraded_migration_recovers_on_reopen(self):
        # Column present but version still 1: an interrupted migration, or an older obs
        # (which writes user_version = 1 unconditionally) reopened a migrated index.
        self.path.write_text(line("r1"))
        self.run_index()
        self.conn.execute("PRAGMA user_version = 1")
        self.conn.close()
        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual(self.conn.execute("SELECT indexed_schema FROM files").fetchone()[0],
                         db.FILE_SCHEMA)
        self.assertEqual(self.run_index(now=2)["rows"], 0)

    def test_schema_three_migrates_only_schema_two_claude_rows(self):
        rows = [
            ("claude-code", "/claude-1", 1, None, 1),
            ("claude-code", "/claude-2", 2, None, 2),
            ("claude-code", "/claude-1-missing", 3, 10, 1),
            ("claude-code", "/claude-2-missing", 4, 10, 2),
            ("codex", "/codex-2", 5, None, 2),
            ("codex", "/codex-2-missing", 6, 10, 2),
        ]
        self.conn.executemany(
            "INSERT INTO files (harness, path, inode, size, mtime_ms, byte_offset, "
            "indexed_at_ms, missing_since_ms, indexed_schema) "
            "VALUES (?, ?, ?, 0, 0, 0, 0, ?, ?)", rows)
        self.conn.execute("PRAGMA user_version = 2")
        self.conn.close()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual(dict(self.conn.execute(
            "SELECT path, indexed_schema FROM files ORDER BY path")), {
                "/claude-1": 1,
                "/claude-2": 3,
                "/claude-1-missing": 1,
                "/claude-2-missing": 3,
                "/codex-2": 2,
                "/codex-2-missing": 2,
            })
        self.assertEqual(db.SKILL_SCHEMA, 2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE indexed_schema < ? "
            "AND missing_since_ms IS NOT NULL", (db.SKILL_SCHEMA,)).fetchone()[0], 1)
        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue({"task_records", "task_events"} <= tables)
        indexes = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertTrue({"task_events_by_task_time", "task_events_by_session"} <= indexes)

    def test_schema_four_adds_effort_and_reparses_present_files(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        # Downgrade to version 3: no effort column, every file stamped 3.
        self.conn.execute("DROP VIEW injections_unique")
        self.conn.execute("DROP VIEW turns_unique")
        self.conn.execute("ALTER TABLE turns DROP COLUMN effort")
        self.conn.execute("UPDATE files SET indexed_schema = 3")
        self.conn.execute("PRAGMA user_version = 3")
        self.conn.close()
        other.unlink()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertIn("effort", {r[1] for r in self.conn.execute("PRAGMA table_info(turns)")})
        self.assertIn("effort", [d[0] for d in self.conn.execute(
            "SELECT * FROM turns_unique").description])
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {str(self.path)}, 2), 1)
        self.assertEqual(self.run_index(now=3)["rows"], 1)
        self.assertEqual(dict(self.conn.execute("SELECT path, indexed_schema FROM files")),
                         {str(self.path): db.FILE_SCHEMA, str(other): 3})
        self.assertEqual(db.effort_coverage(self.conn, "claude-code"),
                         {"effort_known": 0, "effort_unknown": 2, "history_without_effort": 1})

    def test_schema_six_adds_runs_and_task_columns_and_reparses_present_files(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        self.conn.execute("DROP VIEW tool_runs_unique")
        self.conn.execute("DROP TABLE tool_runs")
        self.conn.execute("ALTER TABLE task_records DROP COLUMN checkout")
        self.conn.execute("ALTER TABLE task_records DROP COLUMN divergent")
        self.conn.execute("ALTER TABLE task_records DROP COLUMN copies")
        self.conn.execute("UPDATE files SET indexed_schema = 5")
        self.conn.execute("PRAGMA user_version = 5")
        self.conn.close()
        other.unlink()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual(self.count("tool_runs"), 0)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(task_records)")}
        self.assertLessEqual({"checkout", "divergent", "copies"}, columns)
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {str(self.path)}, 2), 1)
        self.assertEqual(self.run_index(now=3)["rows"], 1)
        self.assertEqual(dict(self.conn.execute("SELECT path, indexed_schema FROM files")),
                         {str(self.path): db.FILE_SCHEMA, str(other): 5})
        self.assertEqual(db.run_coverage(self.conn, "claude-code"),
                         {"runs_total": 0, "history_without_runs": 1})

    def test_schema_seven_adds_tool_commands_and_reparses_present_files(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        self.conn.execute("DROP VIEW tool_commands_unique")
        self.conn.execute("DROP TABLE tool_commands")
        self.conn.execute("UPDATE files SET indexed_schema = 6")
        self.conn.execute("PRAGMA user_version = 6")
        self.conn.close()
        other.unlink()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual(self.count("tool_commands"), 0)
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {str(self.path)}, 2), 1)
        self.assertEqual(self.run_index(now=3)["rows"], 1)
        self.assertEqual(dict(self.conn.execute("SELECT path, indexed_schema FROM files")),
                         {str(self.path): db.FILE_SCHEMA, str(other): 6})
        self.assertEqual(db.command_coverage(self.conn, "claude-code"), {
            "commands_total": 0, "history_without_outcomes": 1, "commands_unattributed": 0,
            "commands_ambiguous": 0, "late_event_unmatched": 0})

    def test_schema_eight_reparses_only_codex_files(self):
        # Schema 8 changes only the Codex parser state's layout (obs-b638e7).
        codex = self.dir / "store" / "c.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        self.conn.execute("UPDATE files SET indexed_schema = 7")
        self.conn.execute("PRAGMA user_version = 7")
        self.conn.close()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual(dict(self.conn.execute("SELECT harness, indexed_schema FROM files")),
                         {"claude-code": 8, "codex": 7})

    def test_schema_nine_reparses_only_claude_files(self):
        # Schema 9 changes only the Claude adapter's injection source (obs-c6db17).
        codex = self.dir / "store" / "c.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        self.conn.execute("UPDATE files SET indexed_schema = 8")
        self.conn.execute("PRAGMA user_version = 8")
        self.conn.close()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        # Schemas 10 to 13 then carry Codex files over again (outcome measures add
        # columns only; turn ends and child notices are read from Claude transcripts alone).
        self.assertEqual(dict(self.conn.execute("SELECT harness, indexed_schema FROM files")),
                         {"claude-code": 8, "codex": 13})
        self.assertEqual(db.injection_coverage(self.conn, "claude-code"),
                         {"hook_injections_total": 0, "hook_injections_without_source": 0,
                          "history_without_source": 0})

    def test_schema_eleven_adds_turn_ends_and_reparses_only_claude_files(self):
        codex = self.dir / "store" / "c.jsonl"
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="c"))
        other.write_text(line("r3", s="b"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        for name in ("turn_ends", "hook_runs"):
            self.conn.execute(f"DROP VIEW {name}_unique")
            self.conn.execute(f"DROP TABLE {name}")
        self.conn.execute("UPDATE files SET indexed_schema = 10")
        self.conn.execute("PRAGMA user_version = 10")
        self.conn.close()
        other.unlink()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0],
                         db.CURRENT_SCHEMA)
        self.assertEqual((self.count("turn_ends"), self.count("hook_runs")), (0, 0))
        self.assertEqual(dict(self.conn.execute("SELECT path, indexed_schema FROM files")),
                         {str(self.path): 10, str(codex): 13, str(other): 10})
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {str(self.path)}, 2), 1)
        self.assertEqual(db.turn_end_coverage(self.conn, "claude-code"),
                         {"turn_ends_total": 0, "history_without_turn_ends": 1})
        self.assertEqual(db.turn_end_coverage(self.conn, "codex"),
                         {"turn_ends_total": 0, "history_without_turn_ends": 0})

    def test_schema_sixteen_adds_truncation_and_reparses_every_file(self):
        codex = self.dir / "store" / "c.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="c"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        self.conn.execute("DROP VIEW tool_calls_unique")
        for column in ("truncation", "original_tokens", "original_bytes"):
            self.conn.execute(f"ALTER TABLE tool_calls DROP COLUMN {column}")
        self.conn.execute("UPDATE files SET indexed_schema = 15")
        self.conn.execute("PRAGMA user_version = 15")
        self.conn.close()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(tool_calls)")}
        self.assertLessEqual({"truncation", "original_tokens", "original_bytes"}, columns)
        self.assertEqual(dict(self.conn.execute("SELECT harness, indexed_schema FROM files")),
                         {"claude-code": 15, "codex": 15})
        self.assertEqual(db.mark_missing(self.conn, "codex", set(), 2), 1)
        self.assertEqual(db.truncation_coverage(self.conn, "codex"),
                         {"truncated_dropped": 0, "truncated_persisted": 0,
                          "truncation_unknown": 0, "history_without_truncation": 1})

    def test_a_truncation_pattern_change_reparses_every_file(self):
        self.assertIn("truncation-v2", db.extractor_stamp("claude-code").split(","))

    def test_pinned_harness_extractors_scopes_one_harness_and_restores(self):
        live = db.extractor_stamp("codex")
        with db.pinned_harness_extractors("codex", ("rehearsal-baseline",)):
            self.assertEqual(db.extractor_stamp("codex"), live + ",rehearsal-baseline")
            self.assertEqual(db.extractor_stamp("claude-code"), db.extractor_stamp("agy"))
        self.assertEqual(db.extractor_stamp("codex"), live)
        with self.assertRaises(RuntimeError):
            with db.pinned_harness_extractors("codex", ("rehearsal-baseline",)):
                raise RuntimeError
        self.assertEqual(db.extractor_stamp("codex"), live)

    def test_truncation_coverage_counts_each_kind_and_unknown_rows(self):
        self.path.write_text(line("r1"))
        self.run_index()
        file_id = self.conn.execute("SELECT file_id FROM files").fetchone()[0]
        for call_id, cut in (("a", "dropped"), ("b", "persisted"), ("c", "none"), ("d", None)):
            self.conn.execute(
                "INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, "
                "input_bytes, is_error, interrupted, truncation) "
                "VALUES (?, 'claude-code', 's', ?, 1, 'Bash', 1, 0, 0, ?)", (file_id, call_id, cut))
        self.assertEqual(db.truncation_coverage(self.conn, "claude-code"),
                         {"truncated_dropped": 1, "truncated_persisted": 1,
                          "truncation_unknown": 1, "history_without_truncation": 0})

    def test_schema_thirteen_adds_dispatch_prompts_and_reparses_only_claude_files(self):
        # Any Claude file may hold a dispatch, root or subagent (obs-a2d95f), so only Codex
        # files carry over.
        codex = self.dir / "store" / "c.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="c"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        self.conn.execute("DROP TABLE dispatch_prompts")
        self.conn.execute("UPDATE files SET indexed_schema = 12")
        self.conn.execute("PRAGMA user_version = 12")
        self.conn.close()

        self.conn = db.open_index(self.state)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertEqual(self.count("dispatch_prompts"), 0)
        self.assertEqual(dict(self.conn.execute("SELECT harness, indexed_schema FROM files")),
                         {"claude-code": 12, "codex": 13})

    def test_dispatch_rows_insert_and_delete_with_the_file(self):
        class DispatchStub(Stub):
            @staticmethod
            def parse(lines, state):
                yield from Stub.parse(lines, state)
                yield {"table": "dispatch_prompts", "session_id": "a", "call_id": "toolu_1",
                       "child_session": "agent-x", "at_ms": 1000,
                       "task_ids": '["obs-a2d95f"]'}

        self.path.write_text(line("r1"))
        db.index_file(self.conn, "claude-code", self.path, DispatchStub, 1)
        self.assertEqual(self.conn.execute(
            "SELECT harness, child_session, task_ids FROM dispatch_prompts").fetchall(),
            [("claude-code", "agent-x", '["obs-a2d95f"]')])
        rewrite_in_place(self.path, line("r9"))
        self.run_index(now=2)
        self.assertEqual(self.count("dispatch_prompts"), 0)

    def test_no_prompt_text_reaches_the_index(self):
        from harness.test_claude import agent_call, agent_result, T1, T2
        self.path.write_text(agent_call("toolu_a", "QUOKKASENTINEL obs-a2d95f", T1)
                             + agent_result("toolu_a", T2))
        index_sample(self.conn, self.path, 1)
        self.assertEqual(self.count("dispatch_prompts"), 1)
        tables = [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            for row in self.conn.execute(f"SELECT * FROM {table}"):
                self.assertFalse(any(isinstance(v, str) and "QUOKKASENTINEL" in v for v in row),
                                 table)

    def test_turn_ends_from_a_resumed_copy_count_once_and_delete_with_the_file(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text("".join(TURN_ENDS))
        other.write_text("".join(line.replace('"s1"', '"s2"') for line in TURN_ENDS))
        for path in (self.path, other):
            index_sample(self.conn, path, 1)
        self.assertEqual((self.count("turn_ends"), self.count("hook_runs")), (4, 12))
        self.assertEqual(list(self.conn.execute(
            "SELECT session_id, turn_end_id, hooks, blocked FROM turn_ends_unique ORDER BY at_ms")),
            [("s1", "te_1", 3, 1), ("s1", "te_2", 3, 0)])
        self.assertEqual(list(self.conn.execute(
            "SELECT command, duration_ms, reason_bytes FROM hook_runs_unique WHERE blocked = 1")),
            [("~/src/ops/hooks/claim-guard --harness claude-code", None, len(REASON))])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM hook_runs_unique").fetchone()[0], 6)
        self.assertEqual(db.turn_end_coverage(self.conn, "claude-code"),
                         {"turn_ends_total": 4, "history_without_turn_ends": 0})
        db._delete_file_rows(self.conn, 1)
        self.assertEqual(list(self.conn.execute(
            "SELECT session_id, COUNT(*) FROM hook_runs_unique GROUP BY 1")), [("s2", 6)])

    def test_tool_commands_rows_insert_dedupe_and_delete_with_the_file(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        ids = dict(self.conn.execute("SELECT path, file_id FROM files"))
        command = {"table": "tool_commands", "session_id": "a", "command_id": "c1#s7",
                   "call_id": "c1", "start_ms": 100, "end_ms": 300, "timing": "bounds",
                   "exit_code": 1, "source": "poll", "attribution": "session"}
        db._insert_adapter_row(self.conn, ids[str(self.path)], "codex", command)
        db._insert_adapter_row(self.conn, ids[str(self.path)], "codex",
                                  {**command, "start_ms": 150, "end_ms": 250, "timing": "exact",
                                   "source": "item", "attribution": "process_id"})
        db._insert_adapter_row(self.conn, ids[str(other)], "codex", command)
        self.assertEqual(list(self.conn.execute(
            "SELECT file_id, source, start_ms FROM tool_commands_unique")),
            [(ids[str(self.path)], "item", 150)])
        db._delete_file_rows(self.conn, ids[str(self.path)])
        self.assertEqual(self.count("tool_commands"), 1)
        state = json.dumps({"command_diagnostics": {"commands_unattributed": 2,
                                                    "commands_ambiguous": 1,
                                                    "late_event_unmatched": 0}})
        self.conn.execute("UPDATE files SET harness = 'codex', parser_state = ? WHERE file_id = ?",
                          (state, ids[str(other)]))
        coverage = db.command_coverage(self.conn, "codex")
        self.assertEqual((coverage["commands_total"], coverage["commands_unattributed"],
                          coverage["commands_ambiguous"]), (1, 2, 1))

    def test_tool_runs_rows_insert_dedupe_and_delete_with_the_file(self):
        self.path.write_text(line("r1"))
        self.run_index()
        run = {"table": "tool_runs", "session_id": "a", "run_id": "toolu_1", "call_id": "toolu_1",
               "start_ms": 100, "start_hi_ms": 100, "end_lo_ms": 200, "end_ms": 200,
               "mode": "foreground", "end_basis": "result", "role": "run",
               "status": "completed", "exit_code": None}
        db._insert_adapter_row(self.conn, 1, "claude-code", run)
        db._insert_adapter_row(self.conn, 1, "claude-code", {**run, "end_ms": 300, "end_lo_ms": 300})
        self.assertEqual(list(self.conn.execute("SELECT end_ms FROM tool_runs_unique")), [(300,)])
        db._delete_file_rows(self.conn, 1)
        self.assertEqual(self.count("tool_runs"), 0)

    def test_tool_runs_unique_prefers_the_copy_that_saw_the_end(self):
        other = self.dir / "store" / "b.jsonl"
        self.path.write_text(line("r1"))
        other.write_text(line("r2", s="b"))
        self.run_index()
        db.index_file(self.conn, "claude-code", other, Stub, 1)
        ids = dict(self.conn.execute("SELECT path, file_id FROM files"))
        run = {"table": "tool_runs", "session_id": "a", "run_id": "toolu_1", "call_id": "toolu_1",
               "start_ms": 100, "start_hi_ms": 100, "end_lo_ms": None, "end_ms": None,
               "mode": "background", "end_basis": None, "role": "run", "status": None,
               "exit_code": None}
        db._insert_adapter_row(self.conn, ids[str(self.path)], "claude-code", run)
        db._insert_adapter_row(self.conn, ids[str(other)], "claude-code",
                                  {**run, "end_lo_ms": 900, "end_ms": 900,
                                   "end_basis": "notification", "status": "completed"})
        self.assertLess(ids[str(self.path)], ids[str(other)])
        self.assertEqual(list(self.conn.execute("SELECT file_id, end_ms FROM tool_runs_unique")),
                         [(ids[str(other)], 900)])

    def test_newer_index_is_refused(self):
        self.conn.execute("PRAGMA user_version = 99")
        self.conn.close()
        with self.assertRaises(ValueError):
            db.open_index(self.state)

    def _codex_skill_read(self, call_id="call_a"):
        path = "/home/u/.codex/superpowers/skills/using-superpowers/SKILL.md"
        call = codex_rec("response_item", {
            "type": "custom_tool_call", "status": "completed", "call_id": call_id,
            "name": "exec", "input": 'await tools.exec_command({"cmd":"cat ' + path + '"})'})
        output = codex_rec("response_item", {"type": "custom_tool_call_output",
                                             "call_id": call_id, "output": "o" * 10})
        return call, output

    def test_codex_skill_row_gains_its_response_id_across_an_incremental_split(self):
        meta, context, user, assistant = codex_fixture("c1")
        call, output = self._codex_skill_read()
        self.path.write_text(meta + context + user + call + output)
        index_harness(self.conn, "codex", self.path, 1)
        self.assertEqual(list(self.conn.execute(
            "SELECT call_id, response_id, skill FROM skill_calls")),
            [("call_a", None, "using-superpowers")])

        with self.path.open("a") as handle:
            handle.write(assistant + codex_count())
        index_harness(self.conn, "codex", self.path, 2)
        linked = list(self.conn.execute(
            "SELECT k.call_id, k.response_id, k.skill FROM skill_calls k "
            "JOIN tool_calls t ON t.file_id = k.file_id AND t.call_id = k.call_id "
            "AND t.response_id IS k.response_id"))
        self.assertEqual(len(linked), 1)
        self.assertIsNotNone(linked[0][1])
        self.assertEqual(self.count("skill_calls"), 1)

        incremental = list(self.conn.execute("SELECT * FROM skill_calls"))
        index_harness(self.conn, "codex", self.path, 3,
                         full=True)
        self.assertEqual(list(self.conn.execute("SELECT * FROM skill_calls")), incremental)

    def test_codex_skill_row_without_usage_is_kept_with_null_linkage(self):
        meta, context, user, _ = codex_fixture("c1")
        call, output = self._codex_skill_read()
        self.path.write_text(meta + context + user + call + output)
        index_harness(self.conn, "codex", self.path, 1)
        index_harness(self.conn, "codex", self.path, 2)
        self.assertEqual(list(self.conn.execute(
            "SELECT response_id, skill, kind FROM skill_calls")),
            [(None, "using-superpowers", "inferred")])

    def test_recurrence_columns_are_added_to_an_index_without_them(self):
        old = db.open_index(self.dir / "old")
        old.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                    "indexed_at_ms, evidence_version) VALUES ('a', 'a-000001', 'done', 'x', 0, 1, 3)")
        for column in ("every", "last_done_ms", "due_ms"):
            old.execute(f"ALTER TABLE task_records DROP COLUMN {column}")
        old.close()
        upgraded = db.open_index(self.dir / "old")
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.execute(
            "SELECT every, last_done_ms, due_ms, evidence_version FROM task_records").fetchall(),
            [(None, None, None, 3)])
        self.assertLess(3, join.EVIDENCE_VERSION)

    def test_task_columns_are_present_and_migrate_from_schema_eight(self):
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(task_records)")}
        self.assertTrue({"spec", "plan", "evidence_version"} <= columns)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        old = db.open_index(self.dir / "old")
        for column in ("spec", "plan", "evidence_version"):
            old.execute(f"ALTER TABLE task_records DROP COLUMN {column}")
        old.execute("PRAGMA user_version = 8")
        old.close()
        migrated = db.open_index(self.dir / "old")
        self.addCleanup(migrated.close)
        self.assertTrue({"spec", "plan", "evidence_version"} <= {
            row[1] for row in migrated.execute("PRAGMA table_info(task_records)")})

    def test_evidence_rows_are_stored_replaced_and_reparsed_on_extractor_change(self):
        use = {"type": "assistant", "timestamp": "2026-09-18T10:00:00.000Z", "sessionId": "s1", "cwd": "/w",
               "requestId": "r1", "message": {"role": "assistant", "model": "m", "usage": {},
                                              "content": [{"type": "tool_use", "id": "t1", "name": "Write",
                                                           "input": {"file_path": "/w/a.md"}}]}}
        done = {"type": "user", "timestamp": "2026-09-18T10:00:01.000Z", "sessionId": "s1", "cwd": "/w",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                         "content": "ok", "is_error": False}]}}
        self.path.write_text(json.dumps(use) + "\n")
        index_sample(self.conn, self.path, 1)
        self.assertEqual(self.conn.execute("SELECT path, status FROM file_writes").fetchall(), [("/w/a.md", "unknown")])
        with open(self.path, "a") as handle:
            handle.write(json.dumps(done) + "\n")
        index_sample(self.conn, self.path, 2)
        self.assertEqual(self.conn.execute("SELECT path, status FROM file_writes").fetchall(), [("/w/a.md", "ok")])
        unchanged = index_sample(self.conn, self.path, 3)
        self.assertEqual(unchanged["rows"], 0)
        with patch.object(db, "_SHARED_EXTRACTORS", "clear-v0"):
            reparsed = index_sample(self.conn, self.path, 4)
        self.assertGreater(reparsed["rows"], 0)
        self.assertEqual(self.conn.execute("SELECT extractors FROM files").fetchall(), [("clear-v0",)])

    def test_schema_22_adds_failure_columns_and_keeps_rows(self):
        self.assertIn(failures.VERSION, db.extractor_stamp("claude-code").split(","))
        old = db.open_index(self.dir / "old")
        old.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                    "VALUES (1, 'codex', '/r.jsonl', 1, 1, 1, 1)")
        old.execute("INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, input_bytes, "
                    "is_error, interrupted) VALUES (1, 'codex', 's', 'c', 1, 'exec', 2, 1, 0)")
        old.execute("INSERT INTO tool_commands (file_id, harness, session_id, command_id, end_ms, timing, source, "
                    "attribution) VALUES (1, 'codex', 's', 'k', 2, 'exact', 'item', 'none')")
        added = {"tool_calls": failures.CALL_COLUMNS, "tool_commands": failures.COMMAND_COLUMNS}
        for table, columns in added.items():
            for column in columns:
                old.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        old.execute("PRAGMA user_version = 21")
        before = {table: old.execute(f"SELECT * FROM {table}").fetchone() for table in added}
        old.close()
        migrated = db.open_index(self.dir / "old")
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 22)
        for table, columns in added.items():
            row = migrated.execute(f"SELECT * FROM {table}").fetchone()
            self.assertEqual(tuple(row)[:len(before[table])], tuple(before[table]))
            self.assertEqual(tuple(row)[len(before[table]):], (None,) * len(columns))
            fresh = [r[1:3] for r in self.conn.execute(f"PRAGMA table_info({table})")]
            self.assertEqual([r[1:3] for r in migrated.execute(f"PRAGMA table_info({table})")], fresh)

    def test_place_extractor_reparses_and_an_upgraded_index_equals_a_fresh_one(self):
        self.assertIn(calls.PLACE_VERSION, db.extractor_stamp("claude-code").split(","))
        use = {"type": "assistant", "timestamp": "2026-09-18T10:00:00.000Z", "sessionId": "s1",
               "cwd": "/w/.worktrees/x", "requestId": "r1",
               "message": {"role": "assistant", "model": "m", "usage": {},
                           "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                        "input": {"command": "cd sub && ls"}}]}}
        self.path.write_text(json.dumps(use) + "\n")
        # A schema-9 index built before place-v1: no shell_calls.places, the older extractors.
        old = db.open_index(self.dir / "old")
        with patch.object(db, "_SHARED_EXTRACTORS", "clear-v1,review-v1"):
            index_sample(old, self.path, 1)
        old.execute("ALTER TABLE shell_calls DROP COLUMN places")
        old.close()
        upgraded = db.open_index(self.dir / "old")
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertGreater(index_sample(upgraded, self.path, 2)["rows"], 0)
        index_sample(self.conn, self.path, 2)
        query = "SELECT * FROM shell_calls ORDER BY call_id, seq"
        self.assertEqual(upgraded.execute(query).fetchall(), self.conn.execute(query).fetchall())
        self.assertEqual([json.loads(row[0]) for row in self.conn.execute("SELECT places FROM shell_calls")],
                         [["/w/.worktrees/x", "/w/.worktrees/x/sub"]])

    def test_open_index_adds_text_parts_column(self):
        fresh = db.open_index(self.dir / "fresh")
        self.addCleanup(fresh.close)
        self.assertIn("text_parts", {row[1] for row in fresh.execute("PRAGMA table_info(injections)")})
        old = db.open_index(self.dir / "old")
        old.execute("ALTER TABLE injections DROP COLUMN text_parts")
        file_id = old.execute("INSERT INTO files (harness, path, inode, size, mtime_ms, indexed_at_ms) "
                              "VALUES ('codex', '/s.jsonl', 1, 1, 1, 1)").lastrowid
        old.execute("INSERT INTO injections (file_id, harness, session_id, record_offset, piece_index, "
                    "at_ms, kind, bytes) VALUES (?, 'codex', 's', 0, 0, 1, 'base_instructions', 5)",
                    (file_id,))
        old.commit()
        old.close()
        migrated = db.open_index(self.dir / "old")
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.execute("SELECT kind, bytes, text_parts FROM injections").fetchall(),
                         [("base_instructions", 5, None)])

    def test_migration_adds_the_extractors_column(self):
        old = db.open_index(self.dir / "old")
        old.execute("ALTER TABLE files DROP COLUMN extractors")
        old.execute("PRAGMA user_version = 8")
        old.close()
        migrated = db.open_index(self.dir / "old")
        self.addCleanup(migrated.close)
        self.assertIn("extractors", {row[1] for row in migrated.execute("PRAGMA table_info(files)")})


    def test_an_index_at_mains_schema_nine_gains_every_outcome_column_and_renews_its_rows(self):
        # Main's schema 9 (hook injection source) predates every outcome-measures column, so
        # its version alone must not let `open_index` skip the migration.
        use = {"type": "assistant", "timestamp": "2026-09-18T10:00:00.000Z", "sessionId": "s1",
               "cwd": "/w", "requestId": "r1",
               "message": {"role": "assistant", "model": "m", "usage": {},
                           "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                        "input": {"command": "cd sub && ls"}}]}}
        self.path.write_text(json.dumps(use) + "\n")
        info = self.path.stat()
        old = schema9_main.create(self.dir / "main9")
        old.execute(
            "INSERT INTO files (harness, path, inode, size, mtime_ms, byte_offset, indexed_at_ms, "
            "indexed_schema) VALUES ('claude-code', ?, ?, ?, ?, ?, 1, 9)",
            (str(self.path), info.st_ino, info.st_size, info.st_mtime_ns // 1_000_000, info.st_size))
        old.execute(
            "INSERT INTO task_records (project, task_id, status, title, child_count, indexed_at_ms, "
            "checkout, copies) VALUES ('a', 'a-000001', 'done', 'x', 0, 1, '/a', 'digest')")
        old.close()

        upgraded = db.open_index(self.dir / "main9")
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertEqual(db._missing_columns(upgraded), [])
        for table, columns in db.OUTCOME_COLUMNS.items():
            self.assertLessEqual(set(columns), {row[1] for row in upgraded.execute(
                f"PRAGMA table_info({table})")}, table)
        self.assertEqual(upgraded.execute("SELECT extractors, indexed_schema FROM files").fetchall(),
                         [("", 9)])
        self.assertEqual(upgraded.execute(
            "SELECT spec, plan, evidence_version FROM task_records").fetchall(), [(None, None, 0)])
        self.assertLess(0, join.EVIDENCE_VERSION)

        # The unchanged file is due for a re-parse, and both stamp checks' queries run.
        stats = index_sample(upgraded, self.path, 2)
        self.assertEqual(stats["unchanged"], False)
        self.assertGreater(stats["rows"], 0)
        stats = index_sample(upgraded, self.path, 3)
        self.assertEqual((stats["unchanged"], stats["rows"]), (True, 0))

        # Re-parsed, the upgraded index equals a fresh one, schema included.
        index_sample(self.conn, self.path, 2)
        for table in ("turns", "tool_calls", "injections", "shell_calls", "file_writes",
                      "task_commands", "review_candidates", "sessions"):
            query = f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4"
            self.assertEqual(upgraded.execute(query).fetchall(), self.conn.execute(query).fetchall(),
                             table)
        query = "SELECT path, byte_offset, indexed_schema, extractors FROM files"
        self.assertEqual(upgraded.execute(query).fetchall(), self.conn.execute(query).fetchall())
        shape = "SELECT name, sql FROM sqlite_master ORDER BY name"
        self.assertEqual([name for name, _ in upgraded.execute(shape)],
                         [name for name, _ in self.conn.execute(shape)])
        for table in ("files", "task_records", "shell_calls"):
            info = f"PRAGMA table_info({table})"
            self.assertEqual(upgraded.execute(info).fetchall(), self.conn.execute(info).fetchall(), table)

    def test_an_outcome_tasks_table_without_first_start_gains_it_and_keeps_its_rows(self):
        old = db.open_index(self.dir / "old")
        old.execute("ALTER TABLE outcome_tasks DROP COLUMN first_start_ms")
        old.execute("INSERT INTO outcome_tasks (task_id, first_close_ms, window_complete, reopens, "
                    "reopens_excluded, authorship) VALUES ('a-000001', 5, 1, 0, 0, '{}')")
        old.close()
        upgraded = db.open_index(self.dir / "old")
        self.addCleanup(upgraded.close)
        self.assertEqual(upgraded.execute("SELECT task_id, first_start_ms FROM outcome_tasks").fetchall(),
                         [("a-000001", None)])

    def test_a_mislabelled_index_regains_every_outcome_column(self):
        # Stamped current but lacking the columns: `open_index` repairs it whatever the stamp.
        old = db.open_index(self.dir / "old")
        # An index from before full_digest has no index on it either; SQLite refuses to
        # drop a column an index still names.
        old.execute("DROP INDEX env_records_by_full_digest")
        for table, columns in db.OUTCOME_COLUMNS.items():
            for column in columns:
                old.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        self.assertEqual({(table, column) for table, column, _ in db._missing_columns(old)},
                         {(table, column) for table, columns in db.OUTCOME_COLUMNS.items()
                          for column in columns})
        old.close()
        repaired = db.open_index(self.dir / "old")
        self.addCleanup(repaired.close)
        self.assertEqual(repaired.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertEqual(db._missing_columns(repaired), [])


class IndexTestsCleanupTests(unittest.TestCase):
    """A test that reopens self.conn leaves no open connection behind (obs-e8a4ae): the
    cleanup closes whichever connection self.conn holds at tearDown, not the first one."""

    def test_every_reopened_connection_is_closed_at_teardown(self):
        names = [n for n in unittest.TestLoader().getTestCaseNames(IndexTests)
                 if "self.conn = db.open_index" in inspect.getsource(getattr(IndexTests, n))]
        self.assertGreaterEqual(len(names), 11)
        for name in names:
            with self.subTest(name):
                case = IndexTests(name)
                result = unittest.TestResult()
                case.run(result)
                self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
                with self.assertRaises(sqlite3.ProgrammingError):
                    case.conn.execute("SELECT 1")


class SpanTests(unittest.TestCase):
    """The indexed span's digest, the held handle and observation stability."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.conn = db.open_index(self.dir / "obs")
        self.addCleanup(lambda: self.conn.close())
        self.path = self.dir / "store" / "a.jsonl"
        self.path.parent.mkdir()

    def run_index(self, now=1, adapter=Stub, **kwargs):
        return db.index_file(self.conn, "claude-code", self.path, adapter, now, **kwargs)

    def saved(self):
        return self.conn.execute(
            "SELECT device, inode, byte_offset, span_sha256, span_stable FROM files").fetchone()

    def digest(self, length=None):
        data = self.path.read_bytes()
        return hashlib.sha256(data if length is None else data[:length]).hexdigest()

    def responses(self):
        return [row[0] for row in self.conn.execute("SELECT response_id FROM turns ORDER BY seq")]

    def age(self):
        # A coarse kernel clock can give a write in the same tick the same mtime; an old
        # mtime makes any later write visible.
        os.utime(self.path, ns=(1_000_000_000, 1_000_000_000))

    def test_new_file_records_device_and_the_digest_of_the_parsed_span(self):
        self.path.write_text(line("r1") + line("r2"))
        stats = self.run_index()
        info = self.path.stat()
        self.assertEqual(self.saved(), (info.st_dev, info.st_ino, info.st_size, self.digest(), 1))
        self.assertEqual((stats["unchanged"], stats["prefix_changed"], stats["unstable"]),
                         (False, False, False))

    def test_partial_tail_is_outside_the_digest(self):
        self.path.write_text(line("r1") + line("r2")[:-5])
        self.run_index()
        offset = len(line("r1"))
        self.assertEqual(self.saved()[2:], (offset, self.digest(offset), 1))

    def test_empty_file_digest_is_the_empty_digest(self):
        self.path.write_bytes(b"")
        self.run_index()
        self.assertEqual(self.saved()[2:], (0, hashlib.sha256(b"").hexdigest(), 1))

    def test_safe_append_verifies_the_prefix_and_reads_only_new_bytes(self):
        self.path.write_text(line("r1"))
        self.run_index()
        with open(self.path, "a") as handle:
            handle.write(line("r2"))
        stats = self.run_index(now=2)
        self.assertEqual((stats["bytes"], stats["prefix_changed"], stats["unchanged"]),
                         (len(line("r2")), False, False))
        self.assertEqual(self.responses(), ["r1", "r2"])
        self.assertEqual(self.saved()[3], self.digest())

    def test_prefix_rewrite_then_append_replaces_every_row(self):
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        self.path.write_text(line("r8") + line("r2") + line("r3"))  # same inode, longer
        stats = self.run_index(now=2)
        self.assertTrue(stats["prefix_changed"])
        self.assertEqual(stats["bytes"], self.path.stat().st_size)
        self.assertEqual(self.responses(), ["r8", "r2", "r3"])
        self.assertEqual(self.saved()[3], self.digest())

    def test_truncation_touch_inode_device_stamps_and_full_each_replace_with_a_fresh_digest(self):
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        self.path.write_text(line("r9"))  # truncation
        self.assertEqual(self.run_index(now=2)["bytes"], len(line("r9")))
        info = self.path.stat()
        os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns + 60_000_000_000))  # touch
        self.assertEqual(self.run_index(now=3)["bytes"], len(line("r9")))
        new = self.path.with_name("tmp")
        new.write_text(line("r7"))
        os.replace(new, self.path)  # new inode
        self.assertEqual(self.run_index(now=4)["bytes"], len(line("r7")))
        self.conn.execute("UPDATE files SET device = device + 1")  # a remount's new st_dev
        self.assertEqual(self.run_index(now=5)["bytes"], len(line("r7")))
        self.conn.execute("UPDATE files SET extractors = 'stale'")
        self.assertEqual(self.run_index(now=6)["bytes"], len(line("r7")))
        self.assertEqual(self.run_index(now=7, full=True)["bytes"], len(line("r7")))
        self.assertEqual(self.responses(), ["r7"])
        self.assertEqual(self.saved()[3:], (self.digest(), 1))
        self.assertTrue(self.run_index(now=8)["unchanged"])

    def test_restart_rereads_the_held_handle_not_the_path(self):
        swapped = self.path.with_name("swapped")
        swapped.write_text(line("x1") + line("x2") + line("x3"))
        path = self.path

        class Swap(Stub):
            @staticmethod
            def parse(lines, state):
                if "restarted" not in state:
                    os.replace(swapped, path)
                    raise Restart("switch")
                yield from Stub.parse(lines, state)

        self.path.write_text(line("r1") + line("r2"))
        original = self.path.read_bytes()
        stats = self.run_index(adapter=Swap)
        self.assertTrue(stats["restarted"])
        self.assertEqual(self.responses(), ["r1", "r2"])
        self.assertEqual(self.saved()[3:], (hashlib.sha256(original).hexdigest(), 0))
        self.assertTrue(stats["unstable"])  # the path names another file now

    def test_an_append_while_reading_is_unstable_and_the_next_run_appends(self):
        path = self.path

        class Appending(Stub):
            @staticmethod
            def parse(lines, state):
                if not state.get("appended"):
                    state["appended"] = True
                    with open(path, "a") as handle:
                        handle.write(line("r3"))
                yield from Stub.parse(lines, state)

        self.path.write_text(line("r1") + line("r2"))
        self.age()
        self.assertTrue(self.run_index(adapter=Appending)["unstable"])
        offset = len(line("r1") + line("r2"))
        self.assertEqual(self.saved()[2:], (offset, self.digest(offset), 0))
        stats = self.run_index(now=2, adapter=Appending)
        self.assertEqual((stats["prefix_changed"], stats["unstable"], stats["bytes"]),
                         (False, False, len(line("r3"))))
        self.assertEqual(self.saved()[3:], (self.digest(), 1))
        self.assertEqual(self.responses(), ["r1", "r2", "r3"])

    def test_an_in_place_rewrite_while_reading_is_unstable_and_the_next_run_rereads(self):
        path, marker = self.path, self.path.with_name("rewritten")

        class Rewriting(Stub):
            @staticmethod
            def parse(lines, state):
                if not marker.exists():
                    marker.touch()
                    with open(path, "r+b") as handle:
                        handle.write(line("r8").encode())
                yield from Stub.parse(lines, state)

        self.path.write_text(line("r1") + line("r2"))
        original = self.path.read_bytes()
        self.age()
        self.assertTrue(self.run_index(adapter=Rewriting)["unstable"])
        self.assertEqual(self.saved()[3:], (hashlib.sha256(original).hexdigest(), 0))
        stats = self.run_index(now=2, adapter=Rewriting)
        self.assertEqual((stats["unstable"], stats["bytes"]), (False, self.path.stat().st_size))
        self.assertEqual(self.responses(), ["r8", "r2"])
        self.assertEqual(self.saved()[3:], (self.digest(), 1))

    def test_unchanged_file_is_neither_read_nor_hashed(self):
        self.path.write_text(line("r1"))
        self.run_index()
        with patch.object(db, "read_lines", side_effect=AssertionError("read")), \
                patch.object(db, "_prefix_hasher", side_effect=AssertionError("hashed")):
            stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["bytes"]), (True, 0))

    def test_same_size_in_place_rewrite_within_the_indexed_millisecond_is_reread(self):
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        info = self.path.stat()
        ms = info.st_mtime_ns // 1_000_000
        ns = ms * 1_000_000 + (info.st_mtime_ns + 500) % 1_000_000
        with open(self.path, "r+b") as handle:
            handle.write(line("r8").encode())
        os.utime(self.path, ns=(info.st_atime_ns, ns))
        after = self.path.stat()
        self.assertEqual((after.st_ino, after.st_size, after.st_mtime_ns // 1_000_000),
                         (info.st_ino, info.st_size, ms))
        self.assertNotEqual(after.st_mtime_ns, info.st_mtime_ns)
        stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["bytes"], stats["rows"]),
                         (False, info.st_size, 2))
        self.assertEqual(self.responses(), ["r8", "r2"])
        self.assertEqual(self.conn.execute("SELECT mtime_ms, mtime_ns FROM files").fetchone(),
                         (ms, ns))

    def test_null_mtime_ns_row_takes_the_fast_path_once_and_is_stamped(self):
        self.path.write_text(line("r1") + line("r2"))
        self.run_index()
        info = self.path.stat()
        self.assertEqual(self.conn.execute("SELECT mtime_ns FROM files").fetchone()[0],
                         info.st_mtime_ns)
        self.conn.execute("UPDATE files SET mtime_ns = NULL")
        with patch.object(db, "read_lines", side_effect=AssertionError("read")), \
                patch.object(db, "_prefix_hasher", side_effect=AssertionError("hashed")):
            stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["bytes"]), (True, 0))
        self.assertEqual(self.conn.execute("SELECT mtime_ns FROM files").fetchone()[0],
                         info.st_mtime_ns)
        ms = info.st_mtime_ns // 1_000_000
        ns = ms * 1_000_000 + (info.st_mtime_ns + 500) % 1_000_000
        with open(self.path, "r+b") as handle:
            handle.write(line("r8").encode())
        os.utime(self.path, ns=(info.st_atime_ns, ns))
        stats = self.run_index(now=3)
        self.assertFalse(stats["unchanged"])
        self.assertEqual(self.responses(), ["r8", "r2"])

    def test_an_unstable_row_never_takes_the_fast_path(self):
        self.path.write_text(line("r1"))
        self.run_index()
        self.conn.execute("UPDATE files SET span_stable = 0")
        stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["bytes"]), (False, len(line("r1"))))
        self.assertEqual(self.saved()[4], 1)

    def test_schema_thirteen_gains_span_columns_and_every_present_file_reparses(self):
        codex = self.dir / "store" / "c.jsonl"
        self.path.write_text(line("r1"))
        codex.write_text(line("r2", s="c"))
        self.run_index()
        db.index_file(self.conn, "codex", codex, Stub, 1)
        for column in ("device", "span_sha256", "span_stable"):
            self.conn.execute(f"ALTER TABLE files DROP COLUMN {column}")
        self.conn.execute("UPDATE files SET indexed_schema = 13")
        self.conn.execute("PRAGMA user_version = 13")
        self.conn.close()
        self.conn = db.open_index(self.dir / "obs")
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        self.assertEqual(self.conn.execute(
            "SELECT harness, indexed_schema, device, span_sha256, span_stable FROM files "
            "ORDER BY harness").fetchall(),
            [("claude-code", 13, None, None, 0), ("codex", 13, None, None, 0)])
        stats = self.run_index(now=2)
        self.assertEqual((stats["unchanged"], stats["rows"]), (False, 1))
        self.assertEqual(self.conn.execute(
            "SELECT indexed_schema, span_sha256, span_stable FROM files WHERE path = ?",
            (str(self.path),)).fetchone(), (db.FILE_SCHEMA, self.digest(), 1))


if __name__ == "__main__":
    unittest.main()


class ActivityIntervalIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def snapshot(self, conn):
        tables = ('activity_intervals', 'sessions', 'turns', 'tool_calls', 'injections',
                  'record_counts', 'field_presence')
        return {t: conn.execute(f'SELECT * FROM {t} ORDER BY 1, 2, 3, 4').fetchall()
                for t in tables}

    def test_all_byte_splits_partial_tails_and_replacements_match_full_parse(self):
        import datetime as dt
        for harness in ('claude-code', 'codex'):
            lines = []
            for i, at in enumerate([0, 0, 300000, 300000, 200000, 400000, 1000000, 1000001]):
                ts = (dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
                      + dt.timedelta(milliseconds=at)).isoformat()
                if harness == 'claude-code':
                    row = {'timestamp': ts, 'sessionId': 's', 'type': 'user',
                           'uuid': f'u{i}', 'message': {'role': 'user', 'content': 'é'}}
                else:
                    row = {'timestamp': ts, 'type': 'session_meta', 'payload': {'id': 's', 'cwd': '/é'}}
                lines.append((json.dumps(row, ensure_ascii=False) + '\n').encode())
            data = b''.join(lines)
            path = self.root / f'{harness}.jsonl'
            path.write_bytes(data)
            full = db.open_index(self.root / f'{harness}-full')
            self.addCleanup(full.close)
            index_harness(full, harness, path, 1)
            expected = self.snapshot(full)
            self.assertEqual(sum(r[6] - r[5] for r in expected['activity_intervals']), 500001)
            cuts = {0, len(data), data.index('é'.encode()) + 1}
            pos = 0
            for line_bytes in lines:
                pos += len(line_bytes)
                cuts.update((pos, pos - 2))
            for cut in sorted(cuts):
                with self.subTest(harness=harness, cut=cut):
                    conn = db.open_index(self.root / f'{harness}-{cut}')
                    try:
                        path.write_bytes(data[:cut])
                        index_harness(conn, harness, path, 1)
                        with path.open('ab') as handle:
                            handle.write(data[cut:])
                        index_harness(conn, harness, path, 2)
                        self.assertEqual(self.snapshot(conn), expected)
                        # Truncation drops every old run, and a forced full parse restores it.
                        path.write_bytes(lines[0])
                        index_harness(conn, harness, path, 3)
                        self.assertEqual(conn.execute('SELECT * FROM activity_intervals').fetchall(), [])
                        path.write_bytes(data)
                        index_harness(conn, harness, path, 4, full=True)
                        self.assertEqual(self.snapshot(conn), expected)
                    finally:
                        conn.close()

    def test_restart_discards_first_pass_interval_rows(self):
        from harness.test_claude import fixture
        path = self.root / 'restart.jsonl'
        path.write_text(''.join(fixture()))
        conn = db.open_index(self.root / 'restart-state')
        self.addCleanup(conn.close)

        from obs.harness.index import IndexAdapter
        from obs.decoder.index import IndexClient
        from obs import decoder
        from support.index_samples import CHECKOUT
        env = {'PATH': os.defpath, 'HOME': str(self.root)}
        class Restarting(IndexAdapter):
            def parse(self, lines, state):
                retry = state.get('restarted')
                yield from super().parse(lines, state)
                if not retry:
                    raise Restart('exercise reset')

        with IndexClient(env, CHECKOUT, decoder.pinned_revision(CHECKOUT),
                         roots=[{'harness': 'claude-code', 'path': str(self.root)}], harnesses=('claude-code', 'codex')) as client:
            stats = db.index_file(conn, 'claude-code', path, None, 1,
                                 adapter_factory=lambda source: Restarting(client, source, declaration=DECLARATIONS['claude-code']))
        self.assertTrue(stats['restarted'])
        before = self.snapshot(conn)
        index_sample(conn, path, 2, full=True)
        self.assertEqual(self.snapshot(conn), before)

    def test_schema_fifteen_missing_file_is_not_promoted_to_interval_readiness(self):
        from support.dashboard_fixtures import add_file
        conn = db.open_index(self.root / 'migration')
        add_file(conn, 1, 'codex', missing_since=10)
        conn.execute('UPDATE files SET indexed_schema = 15')
        conn.execute('DROP TABLE activity_intervals')
        conn.execute('ALTER TABLE task_records DROP COLUMN source')
        conn.execute('ALTER TABLE task_records DROP COLUMN lane')
        conn.execute('PRAGMA user_version = 15')
        conn.close()
        conn = db.open_index(self.root / 'migration')
        self.addCleanup(conn.close)
        self.assertLess(conn.execute('SELECT indexed_schema FROM files').fetchone()[0],
                        db.ACTIVITY_SCHEMA)
        self.assertEqual(conn.execute('SELECT * FROM activity_intervals').fetchall(), [])
        self.assertIn('lane', {r[1] for r in conn.execute('PRAGMA table_info(task_records)')})
        self.assertIn('source', {r[1] for r in conn.execute('PRAGMA table_info(task_records)')})


class CallCandidateIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def rows(self, conn):
        return conn.execute('SELECT * FROM call_candidates ORDER BY record_offset, seq').fetchall()

    def test_call_candidates_follow_file_reset_and_append(self):
        from support import off_task_fixtures as fx
        for harness in ('claude-code', 'codex'):
            lines = [line.encode() for line in fx.relay_lines(harness)]
            data = b''.join(lines)
            path = self.root / f'{harness}.jsonl'
            path.write_bytes(data)
            full = db.open_index(self.root / f'{harness}-full')
            self.addCleanup(full.close)
            index_harness(full, harness, path, 1)
            expected = self.rows(full)
            self.assertEqual(len(expected), 5)
            self.assertEqual([row[4] for row in expected], fx.call_offsets(harness))
            cuts, pos = {0, len(data)}, 0
            for line in lines:
                pos += len(line)
                cuts.update((pos, pos - 2))
            for cut in sorted(cuts):
                with self.subTest(harness=harness, cut=cut):
                    conn = db.open_index(self.root / f'{harness}-{cut}')
                    try:
                        path.write_bytes(data[:cut])
                        index_harness(conn, harness, path, 1)
                        with path.open('ab') as handle:
                            handle.write(data[cut:])
                        index_harness(conn, harness, path, 2)
                        self.assertEqual(self.rows(conn), expected)
                        # A reset drops every row; a forced full parse restores them.
                        path.write_bytes(lines[0])
                        index_harness(conn, harness, path, 3)
                        self.assertEqual(self.rows(conn), [])
                        path.write_bytes(data)
                        index_harness(conn, harness, path, 4, full=True)
                        self.assertEqual(self.rows(conn), expected)
                        file_id = conn.execute('SELECT file_id FROM files').fetchone()[0]
                        db._delete_file_rows(conn, file_id)
                        self.assertEqual(self.rows(conn), [])
                    finally:
                        conn.close()

    def test_schema_eighteen_migrates_and_every_file_is_stale(self):
        from support import off_task_fixtures as fx
        from obs.evidence import call_targets
        path = self.root / 'codex.jsonl'
        path.write_text(''.join(fx.relay_lines('codex')))
        conn = db.open_index(self.root / 'state')
        index_harness(conn, 'codex', path, 1)
        self.assertIn(call_targets.VERSION, db.extractor_stamp('codex').split(','))
        old = ','.join(v for v in db.extractor_stamp('codex').split(',') if v != call_targets.VERSION)
        conn.execute('DROP TABLE call_candidates')
        conn.execute('UPDATE files SET indexed_schema = 18, extractors = ?', (old,))
        conn.execute('PRAGMA user_version = 18')
        conn.close()
        conn = db.open_index(self.root / 'state')
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], db.CURRENT_SCHEMA)
        self.assertEqual(self.rows(conn), [])
        schema, extractors = conn.execute('SELECT indexed_schema, extractors FROM files').fetchone()
        self.assertTrue(schema < db.FILE_SCHEMA or extractors != db.extractor_stamp('codex'))
        self.assertNotEqual(extractors, db.extractor_stamp('codex'))
        index_harness(conn, 'codex', path, 2)
        self.assertEqual(len(self.rows(conn)), 5)
        self.assertEqual(conn.execute('SELECT extractors FROM files').fetchone()[0], db.extractor_stamp('codex'))


class ReadonlyOpenTests(unittest.TestCase):
    def test_a_corrupt_index_raises_without_leaking_its_connection(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        (state / "index.sqlite").write_bytes(b"not a database" * 100)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with self.assertRaises(sqlite3.DatabaseError):
                db.open_index_readonly(state)
            gc.collect()
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])


class CoverageQueryPlansTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)

    def _explain_calls(self, fn):
        plans = []

        def trace(sql):
            if sql.lstrip().upper().startswith("SELECT "):
                plans.append((sql, [r[3] for r in self.conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()]))

        self.conn.set_trace_callback(trace)
        try:
            result = fn()
        finally:
            self.conn.set_trace_callback(None)
        return result, plans

    def test_truncation_coverage_drives_from_files_via_file_id_primary_key(self):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, indexed_schema) "
            "VALUES (1, 'codex', '/a', 1, 1, 1, 1, ?), (2, 'codex', '/b', 2, 1, 1, 1, ?), "
            "(3, 'claude-code', '/c', 3, 1, 1, 1, ?)",
            (db.TRUNCATION_SCHEMA, db.TRUNCATION_SCHEMA - 1, db.TRUNCATION_SCHEMA),
        )
        self.conn.execute(
            "INSERT INTO tool_calls (file_id, harness, session_id, call_id, at_ms, tool, "
            "input_bytes, is_error, interrupted, truncation) VALUES "
            "(1, 'codex', 's1', 'c1', 1, 'shell', 1, 0, 0, 'dropped'), "
            "(1, 'codex', 's1', 'c2', 2, 'shell', 1, 0, 0, NULL), "
            "(2, 'codex', 's2', 'c3', 3, 'shell', 1, 0, 0, 'dropped'), "
            "(3, 'claude-code', 's3', 'c4', 4, 'Bash', 1, 0, 0, 'persisted')"
        )
        self.conn.execute("UPDATE files SET missing_since_ms = 5 WHERE file_id = 2")
        result, plans = self._explain_calls(lambda: db.truncation_coverage(self.conn, "codex"))
        self.assertEqual(result, {
            "truncated_dropped": 1, "truncated_persisted": 0,
            "truncation_unknown": 1, "history_without_truncation": 1,
        })
        join_plan = next(p for sql, p in plans if "tool_calls" in sql)
        self.assertFalse(any("tool_calls_by_call" in step for step in join_plan), join_plan)
        self.assertTrue(any("sqlite_autoindex_tool_calls_1 (file_id=?)" in step for step in join_plan), join_plan)

    def test_effort_coverage_uses_sequential_turns_scan(self):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, indexed_schema) "
            "VALUES (1, 'codex', '/a', 1, 1, 1, 1, ?), (2, 'claude-code', '/b', 2, 1, 1, 1, ?)",
            (db.CURRENT_SCHEMA, db.CURRENT_SCHEMA),
        )
        self.conn.execute(
            "INSERT INTO turns (file_id, harness, session_id, response_id, seq, at_ms, context_tokens, "
            "cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, thinking_tokens, "
            "after_compaction, output_text_bytes, prompt_bytes, native, effort) VALUES "
            "(1, 'codex', 's1', 'r1', 1, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, '{}', 'high'), "
            "(1, 'codex', 's1', 'r2', 2, 2, 1, 0, 0, 1, 1, 0, 0, 1, 1, '{}', NULL), "
            "(2, 'claude-code', 's2', 'r3', 1, 3, 1, 0, 0, 1, 1, 0, 0, 1, 1, '{}', 'low')"
        )
        result, plans = self._explain_calls(lambda: db.effort_coverage(self.conn, "codex"))
        self.assertEqual(result, {"effort_known": 1, "effort_unknown": 1, "history_without_effort": 0})
        turns_plan = next(p for sql, p in plans if "FROM turns" in sql)
        self.assertIn("SCAN turns", turns_plan)
        self.assertFalse(any("USING INDEX" in step for step in turns_plan), turns_plan)

    def test_mark_missing_skips_unchanged_rows_and_handles_large_present_sets(self):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, missing_since_ms) "
            "VALUES (1, 'codex', '/present', 1, 1, 1, 1, NULL), "
            "(2, 'codex', '/reappear', 2, 1, 1, 1, 10), "
            "(3, 'codex', '/vanish', 3, 1, 1, 1, NULL), "
            "(4, 'codex', '/still-missing', 4, 1, 1, 1, 7), "
            "(5, 'claude-code', '/other', 5, 1, 1, 1, NULL)"
        )
        # Normal steady state for claude-code: zero writes when nothing changed.
        before = self.conn.total_changes
        self.assertEqual(db.mark_missing(self.conn, "claude-code", {"/other"}, 99), 0)
        self.assertEqual(self.conn.total_changes, before)
        # Reappear + vanish + still-missing preserved + >32,766 present paths without variable-limit error.
        large_present = {"/present", "/reappear", *(f"/extra/{i}" for i in range(40_000))}
        self.assertEqual(db.mark_missing(self.conn, "codex", large_present, 50), 1)
        rows = dict(self.conn.execute("SELECT path, missing_since_ms FROM files ORDER BY file_id").fetchall())
        self.assertEqual(rows, {
            "/present": None, "/reappear": None, "/vanish": 50, "/still-missing": 7, "/other": None,
        })
        # Repeating the same call writes nothing.
        before = self.conn.total_changes
        self.assertEqual(db.mark_missing(self.conn, "codex", large_present, 60), 0)
        self.assertEqual(self.conn.total_changes, before)
        # Empty present marks remaining present rows missing without touching already-missing timestamps.
        self.assertEqual(db.mark_missing(self.conn, "codex", set(), 70), 2)
        rows = dict(self.conn.execute("SELECT path, missing_since_ms FROM files ORDER BY file_id").fetchall())
        self.assertEqual(rows, {
            "/present": 70, "/reappear": 70, "/vanish": 50, "/still-missing": 7, "/other": None,
        })

    def test_command_coverage_sums_diagnostics_only_from_matching_harness(self):
        self.conn.execute(
            "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms, parser_state) VALUES "
            "(1, 'codex', '/a', 1, 1, 1, 1, '{}'), "
            "(2, 'codex', '/b', 2, 1, 1, 1, '{\"command_diagnostics\":{\"commands_unattributed\":3,\"commands_ambiguous\":1,\"late_event_unmatched\":2}}'), "
            "(3, 'codex', '/b2', 3, 1, 1, 1, '{\"command_diagnostics\":{\"commands_unattributed\":4,\"commands_ambiguous\":0,\"late_event_unmatched\":1}}'), "
            "(4, 'claude-code', '/c', 4, 1, 1, 1, '{\"command_diagnostics\":{\"commands_unattributed\":9}}')"
        )
        self.assertEqual(db.command_coverage(self.conn, "codex"), {
            "commands_total": 0, "history_without_outcomes": 0,
            "commands_unattributed": 7, "commands_ambiguous": 1, "late_event_unmatched": 3,
        })
        self.assertEqual(db.command_coverage(self.conn, "agy"), {
            "commands_total": 0, "history_without_outcomes": 0,
            "commands_unattributed": 0, "commands_ambiguous": 0, "late_event_unmatched": 0,
        })
