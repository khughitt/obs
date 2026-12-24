"""Archive replay: index_file reads an archive copy as the file it mirrors."""
from support.harness_metadata import DECLARATIONS
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support.index_samples import index_harness
from obs.index import db
from obs.collect import pipeline
from index.test_db import Stub, codex_count, codex_fixture, codex_usage_record, line
from support.tasks_stubs import INGEST_STUB, scratch


class IndexFileReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.conn = db.open_index(self.dir / "obs")
        self.addCleanup(lambda: self.conn.close())
        self.live = self.dir / "live" / "a.jsonl"
        self.copy = self.dir / "archive" / "a.jsonl"
        self.live.parent.mkdir()
        self.copy.parent.mkdir()

    def run_live(self, now=1, **kwargs):
        return db.index_file(self.conn, "claude-code", self.live, Stub, now, **kwargs)

    def replay(self, now=10, **kwargs):
        return db.index_file(self.conn, "claude-code", self.live, Stub, now,
                                read_path=self.copy, **kwargs)

    def row(self):
        return self.conn.execute(
            "SELECT file_id, missing_since_ms, read_path, extractors, span_sha256, byte_offset, "
            "partial_tail FROM files WHERE path = ?", (str(self.live),)).fetchone()

    def snapshot(self):
        return (self.conn.execute("SELECT * FROM files").fetchall(),
                self.conn.execute("SELECT * FROM turns ORDER BY seq").fetchall(),
                self.conn.execute("SELECT * FROM sessions").fetchall())

    def responses(self):
        return [r[0] for r in self.conn.execute("SELECT response_id FROM turns ORDER BY seq")]

    def digest(self, path, length=None):
        data = path.read_bytes()
        return hashlib.sha256(data if length is None else data[:length]).hexdigest()

    def prune(self, text, now=2):
        """Index `text` live, archive it with its mtime, delete it, and mark it missing."""
        self.live.write_text(text)
        self.run_live()
        shutil.copy2(self.live, self.copy)
        self.live.unlink()
        db.mark_missing(self.conn, "claude-code", set(), now)

    def grow(self, text):
        with open(self.copy, "a") as handle:
            handle.write(text)

    def test_replay_reparses_under_the_same_file_id_and_keeps_the_missing_mark(self):
        self.prune(line("r1") + line("r2"))
        file_id = self.row()[0]
        before = self.row()[3]
        with patch.dict(db._HARNESS_EXTRACTORS, {"claude-code": ("replay-test",)}):
            stats = self.replay()
        self.assertEqual(stats["replay"], "reparsed")
        self.assertEqual(self.row()[:5], (file_id, 2, str(self.copy), before + ",replay-test",
                                          self.digest(self.copy)))
        self.assertEqual(self.responses(), ["r1", "r2"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_a_second_replay_is_unchanged_and_reads_nothing(self):
        self.prune(line("r1"))
        self.replay()
        with patch.dict(db._HARNESS_EXTRACTORS, {"codex": ("codex-test-v2",)}), \
                patch.object(db, "read_lines", side_effect=AssertionError("read")), \
                patch.object(db, "_prefix_hasher", side_effect=AssertionError("hashed")):
            stats = self.replay(now=11)
        self.assertEqual((stats["replay"], stats["bytes"]), ("unchanged", 0))

    def test_replay_uses_and_stamps_the_archive_copys_mtime_ns(self):
        self.prune(line("r1") + line("r2"))
        self.replay()
        info = self.copy.stat()
        self.assertEqual(self.conn.execute("SELECT mtime_ns FROM files").fetchone()[0],
                         info.st_mtime_ns)
        self.conn.execute("UPDATE files SET mtime_ns = NULL")
        with patch.object(db, "read_lines", side_effect=AssertionError("read")), \
                patch.object(db, "_prefix_hasher", side_effect=AssertionError("hashed")):
            stats = self.replay(now=11)
        self.assertEqual((stats["replay"], stats["unchanged"], stats["bytes"]),
                         ("unchanged", True, 0))
        self.assertEqual(self.conn.execute("SELECT mtime_ns FROM files").fetchone()[0],
                         info.st_mtime_ns)
        ms = info.st_mtime_ns // 1_000_000
        ns = ms * 1_000_000 + (info.st_mtime_ns + 500) % 1_000_000
        with open(self.copy, "r+b") as handle:
            handle.write(line("r8").encode())
        os.utime(self.copy, ns=(info.st_atime_ns, ns))
        before = self.snapshot()
        self.assertEqual(self.replay(now=12)["replay"], "diverged")
        self.assertEqual(self.snapshot(), before)

    def test_an_ordinary_call_reports_no_replay_outcome(self):
        self.live.write_text(line("r1"))
        self.assertIsNone(self.run_live()["replay"])

    def test_an_archive_copy_without_a_row_is_adopted_as_missing(self):
        self.copy.write_text(line("r1"))
        stats = self.replay(now=5)
        self.assertEqual(stats["replay"], "adopted")
        self.assertEqual(self.row()[1:3], (5, str(self.copy)))
        self.assertEqual(self.responses(), ["r1"])

    def test_a_row_not_yet_marked_missing_is_marked_by_the_replay_write(self):
        self.live.write_text(line("r1"))
        self.run_live()
        shutil.copy2(self.live, self.copy)
        self.live.unlink()  # gone, but no ordinary run has marked it yet
        self.assertEqual(self.replay(now=7)["replay"], "reparsed")
        self.assertEqual(self.row()[1], 7)

    def test_a_rewritten_prefix_is_diverged_and_changes_nothing(self):
        self.prune(line("r1") + line("r2"))
        self.copy.write_text(line("r8") + line("r2"))  # same length, different bytes
        before = self.snapshot()
        self.assertEqual(self.replay()["replay"], "diverged")
        self.assertEqual(self.snapshot(), before)

    def test_a_copy_shorter_than_the_indexed_span_is_diverged(self):
        self.prune(line("r1") + line("r2"))
        self.copy.write_text(line("r1"))
        before = self.snapshot()
        self.assertEqual(self.replay()["replay"], "diverged")
        self.assertEqual(self.snapshot(), before)

    def test_a_digestless_row_is_unverified_even_with_matching_size_and_mtime(self):
        self.prune(line("r1") + line("r2"))
        self.assertEqual(self.replay()["replay"], "reparsed")
        self.conn.execute("UPDATE files SET span_sha256 = NULL")
        before = self.snapshot()
        stats = self.replay(now=11)
        self.assertEqual((stats["replay"], stats["rows"], stats["bytes"]), ("unverified", 0, 0))
        self.assertEqual(self.snapshot(), before)

    def test_an_extending_copy_is_reparsed_and_covers_the_extension(self):
        self.prune(line("r1") + line("r2"))
        self.grow(line("r3"))
        stats = self.replay()
        self.assertEqual((stats["replay"], stats["bytes"]),
                         ("reparsed", self.copy.stat().st_size))
        self.assertEqual(self.responses(), ["r1", "r2", "r3"])
        self.assertEqual(self.row()[4], self.digest(self.copy))

    def test_a_partial_tail_copy_is_proved_on_its_complete_lines(self):
        self.prune(line("r1") + line("r2")[:-5])
        with patch.object(db, "_SHARED_EXTRACTORS", "replay-test"):
            self.assertEqual(self.replay()["replay"], "reparsed")
            offset = len(line("r1"))
            self.assertEqual(self.row()[4:], (self.digest(self.copy, offset), offset, 1))
            self.assertEqual(self.replay(now=11)["replay"], "unchanged")

    def test_a_grown_replayed_copy_with_its_prefix_intact_appends(self):
        self.prune(line("r1") + line("r2"))
        self.replay()
        self.grow(line("r3"))
        stats = self.replay(now=11)
        self.assertEqual((stats["replay"], stats["bytes"]), ("appended", len(line("r3"))))
        self.assertEqual(self.responses(), ["r1", "r2", "r3"])
        self.assertEqual(self.row()[4], self.digest(self.copy))

    def test_a_grown_replayed_copy_with_a_rewritten_prefix_is_diverged_not_reparsed(self):
        self.prune(line("r1") + line("r2"))
        self.replay()
        before = self.snapshot()
        with open(self.copy, "r+b") as handle:  # same inode
            handle.write(line("r8").encode())
        self.grow(line("r3"))
        self.assertEqual(self.replay(now=11)["replay"], "diverged")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.responses(), ["r1", "r2"])

    def test_stale_stamps_plus_growth_reparse_from_zero(self):
        self.prune(line("r1") + line("r2"))
        with patch.object(db, "_SHARED_EXTRACTORS", "extractor-1"):
            self.replay()
        self.grow(line("r3"))
        with patch.object(db, "_SHARED_EXTRACTORS", "extractor-2"):
            stats = self.replay(now=11)
        self.assertEqual((stats["replay"], stats["bytes"]),
                         ("reparsed", self.copy.stat().st_size))
        self.assertEqual(self.row()[3:5], ("extractor-2", self.digest(self.copy)))
        self.assertEqual(self.responses(), ["r1", "r2", "r3"])

    def test_full_plus_growth_reparses_from_zero(self):
        self.prune(line("r1") + line("r2"))
        self.replay()
        self.grow(line("r3"))
        stats = self.replay(now=11, full=True)
        self.assertEqual((stats["replay"], stats["bytes"]),
                         ("reparsed", self.copy.stat().st_size))

    def test_a_restart_during_an_append_is_reported_as_reparsed(self):
        # Codex's first token_usage_record after indexed token_count records restarts the
        # parse from zero (test_index's count-to-record restart).
        self.live.write_text("".join(codex_fixture("c1")) + codex_count())
        index_harness(self.conn, "codex", self.live, 1)
        shutil.copy2(self.live, self.copy)
        self.live.unlink()
        db.mark_missing(self.conn, "codex", set(), 2)
        index_harness(self.conn, "codex", self.live, 10, read_path=self.copy)
        self.grow(codex_usage_record("resp_2"))
        stats = index_harness(self.conn, "codex", self.live, 11,
                                 read_path=self.copy)
        self.assertEqual((stats["replay"], stats["restarted"], stats["bytes"]),
                         ("reparsed", True, self.copy.stat().st_size))
        self.assertEqual(self.responses(), ["resp_2"])
        self.assertEqual(self.row()[1:5], (2, str(self.copy), db.extractor_stamp("claude-code"),
                                           self.digest(self.copy)))

    def test_a_recaptured_copy_under_a_new_inode_is_reproved(self):
        self.prune(line("r1") + line("r2"))
        self.replay()
        fresh = self.copy.with_name("tmp")
        fresh.write_text(line("r1") + line("r2") + line("r3"))
        os.replace(fresh, self.copy)  # capture renames a new copy into place
        self.assertEqual(self.replay(now=11)["replay"], "reparsed")
        fresh.write_text(line("r8") + line("r2") + line("r3") + line("r4"))
        os.replace(fresh, self.copy)
        before = self.snapshot()
        self.assertEqual(self.replay(now=12)["replay"], "diverged")
        self.assertEqual(self.snapshot(), before)

    def test_the_live_file_returning_resets_read_path_and_clears_missing(self):
        self.prune(line("r1") + line("r2"))
        file_id = self.row()[0]
        self.replay()
        self.live.write_text(line("r1") + line("r2"))
        stats = self.run_live(now=20)
        self.assertIsNone(stats["replay"])
        self.assertEqual(self.row()[:3], (file_id, None, None))

    def test_schema_fifteen_adds_read_path_and_carries_schema_fourteen_rows_over(self):
        self.live.write_text(line("r1"))
        self.run_live()
        self.conn.execute("ALTER TABLE files DROP COLUMN read_path")
        self.conn.execute("UPDATE files SET indexed_schema = 14")
        self.conn.execute("PRAGMA user_version = 14")
        self.conn.close()
        self.conn = db.open_index(self.dir / "obs")
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.CURRENT_SCHEMA)
        # Carried to 15; schema 16 (obs-628349), 18 (activity runs) and 19 (call candidates) then re-read every file.
        self.assertEqual(self.conn.execute("SELECT indexed_schema, read_path FROM files").fetchone(),
                         (15, None))
        self.assertFalse(self.run_live(now=2)["unchanged"])
        self.assertEqual(self.conn.execute("SELECT indexed_schema FROM files").fetchone()[0],
                         db.FILE_SCHEMA)


def claude_lines(session, uuid, request, *, agent=None):
    base = {"sessionId": session, "cwd": "/checkout", "entrypoint": "cli",
            "isSidechain": agent is not None}
    if agent:
        base["agentId"] = agent
    user = {**base, "type": "user", "timestamp": "2026-09-18T10:00:00.000Z", "uuid": f"{uuid}u",
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}
    assistant = {**base, "type": "assistant", "timestamp": "2026-09-18T10:00:05.000Z",
                 "uuid": f"{uuid}a", "requestId": request, "apiBlockIndex": 0,
                 "message": {"role": "assistant", "model": "m",
                             "content": [{"type": "text", "text": "ok"}],
                             "usage": {"input_tokens": 10, "cache_creation_input_tokens": 0,
                                       "cache_read_input_tokens": 0, "output_tokens": 1}}}
    return json.dumps(user) + "\n" + json.dumps(assistant) + "\n"


CODEX_ID = "019a0000-0000-7000-8000-000000000001"


class RunReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        self.archive = self.root / "archive"
        _, self.env, _ = scratch(self, {"demo": "/checkout"})
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}}))
        self.env.update(OBS_CLAUDE_PROJECTS=str(self.claude), OBS_CODEX_SESSIONS=str(self.codex),
                        TASK_FIXTURE=str(data), TASK_LOG=str(self.root / "calls.jsonl"))
        (Path(self.env["HOME"]) / "bin" / "tasks").write_text(INGEST_STUB)
        self.state = self.root / "state"
        project = self.claude / "-checkout"
        self.b = project / "s1.jsonl"
        self.b_sub = project / "s1" / "subagents" / "agent-ab12.jsonl"
        self.a = project / "s2.jsonl"
        self.c = self.codex / "2026" / "10" / "01" / f"rollout-2026-10-01T00-00-00-{CODEX_ID}.jsonl"
        for path in (self.b_sub, self.c):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.b.write_text(claude_lines("s1", "b", "req_1"))
        self.b_sub.write_text(claude_lines("s1", "s", "req_2", agent="ab12"))
        self.a.write_text(claude_lines("s2", "a", "req_3"))
        self.c.write_text("".join(codex_fixture(CODEX_ID)) + codex_count())

    def run_index(self, now, **kwargs):
        return pipeline.run(self.state, self.env, ["claude-code", "codex"], None, False, now,
                          **kwargs, declarations=DECLARATIONS)

    def pairs(self):
        return [(self.archive / "claude", self.claude), (self.archive / "codex", self.codex)]

    def archive_and_prune(self):
        """Mirror both stores, then delete B (with its subagent) and C from the live stores."""
        shutil.copytree(self.claude, self.archive / "claude")
        shutil.copytree(self.codex, self.archive / "codex")
        results = self.archive / "claude" / "-checkout" / "s1" / "tool-results"
        results.mkdir()
        (results / "out.jsonl").write_text('{"not": "a transcript"}\n')
        self.b.unlink()
        shutil.rmtree(self.b.parent / "s1")
        self.c.unlink()
        self.run_index(2000)

    def connect(self):
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        return conn

    def counts(self, conn):
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("files", "sessions", "turns"))

    def rows(self, conn):
        return {path: rest for path, *rest in conn.execute(
            "SELECT path, file_id, missing_since_ms, read_path, extractors FROM files")}

    def sessions(self, conn):
        """Each file's session identities. A session id may repeat across files (a Codex
        fork holds its parent's session), so replay is checked per file, not by uniqueness."""
        found = {}
        for path, *identity in conn.execute(
                "SELECT f.path, s.harness, s.session_id, s.parent_session, s.subagent "
                "FROM sessions s JOIN files f ON f.file_id = s.file_id ORDER BY 1, 2, 3"):
            found.setdefault(path, []).append(tuple(identity))
        return found

    def test_an_archived_month_replays_without_duplicates_or_missing_live_files(self):
        self.run_index(1000)
        baseline = self.counts(self.connect())
        self.archive_and_prune()
        before = self.rows(self.connect())
        before_sessions = self.sessions(self.connect())
        pruned = [str(self.b), str(self.b_sub), str(self.c)]
        self.assertTrue(all(before[path][1] == 2000 for path in pruned))
        with patch.object(db, "_SHARED_EXTRACTORS", "replay-acceptance"), \
                patch.object(db, "mark_missing", side_effect=AssertionError("mark_missing")):
            report = self.run_index(3000, replay=self.pairs())
            again = self.run_index(4000, replay=self.pairs())
        self.assertEqual(report["files"], {})
        claude, codex = report["replay"]
        self.assertEqual(list(claude), ["archive", "as", "harness", "scanned", "live", "adopted",
                                        "unchanged", "reparsed", "appended", "rows", "bytes",
                                        "refused"])
        self.assertEqual({k: claude[k] for k in ("harness", "scanned", "live", "adopted",
                                                  "reparsed", "refused")},
                         {"harness": "claude-code", "scanned": 3, "live": 1, "adopted": 0,
                          "reparsed": 2, "refused": []})
        self.assertEqual({k: codex[k] for k in ("scanned", "live", "reparsed", "refused")},
                         {"scanned": 1, "live": 0, "reparsed": 1, "refused": []})
        conn = self.connect()
        self.assertEqual(self.counts(conn), baseline)
        after = self.rows(conn)
        for path in pruned:
            self.assertEqual(after[path][:2], before[path][:2])  # file_id, missing_since_ms
            self.assertEqual(after[path][3], "replay-acceptance")
            self.assertTrue(after[path][2].startswith(str(self.archive)))
        self.assertEqual(after[str(self.a)], before[str(self.a)])  # the live control
        self.assertIsNone(after[str(self.a)][1])
        self.assertEqual(self.sessions(conn), before_sessions)
        self.assertEqual(conn.execute(
            "SELECT complete FROM index_runs ORDER BY started_ms DESC LIMIT 1").fetchone()[0], 0)
        self.assertEqual([(e["reparsed"], e["unchanged"]) for e in again["replay"]],
                         [(0, 2), (0, 1)])

    def test_candidate_archive_keeps_logical_subagent_identity(self):
        from obs import decoder
        from obs.decoder.index import IndexClient
        from obs.harness import stores
        checkout = Path(__file__).resolve().parents[2]
        self.run_index(1000)
        before_sessions = self.sessions(self.connect())
        self.archive_and_prune()
        before = self.rows(self.connect())
        old_state = self.root / "old-replay"
        old_conn = db.open_index(old_state)
        self.connect().backup(old_conn)
        old_conn.close()
        old_report = pipeline.run(old_state, self.env, ["claude-code", "codex"], None, False,
                                  3000, replay=self.pairs(), declarations=DECLARATIONS)
        discovered = stores.discover(self.env, checkout)
        roots = [{key: row[key] for key in ("harness", "path")}
                 for row in discovered if row["object"] == "root"]
        with IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')) as client, \
                patch.object(db, "mark_missing", side_effect=AssertionError("replay never marks missing")):
            report = self.run_index(3000, replay=self.pairs(), index_client=client, discovered=discovered)
            again = self.run_index(4000, replay=self.pairs(), index_client=client, discovered=discovered)
        self.assertEqual(self.sessions(self.connect()), before_sessions)
        self.assertEqual(report["replay"], old_report["replay"])
        self.assertEqual([(e["scanned"], e["live"], e["reparsed"], e["refused"]) for e in report["replay"]],
                         [(3, 1, 2, []), (1, 0, 1, [])])
        self.assertEqual([(e["unchanged"], e["rows"], e["bytes"]) for e in again["replay"]], [(2, 0, 0), (1, 0, 0)])
        after = self.rows(self.connect())
        for path in (self.b, self.b_sub, self.c):
            self.assertEqual(after[str(path)][:2], before[str(path)][:2])
            self.assertTrue(after[str(path)][2].startswith(str(self.archive)))
        self.assertEqual(after[str(self.a)], before[str(self.a)])

    def test_candidate_archive_preserves_proof_refusals_without_starting_decoder(self):
        from obs import decoder
        from obs.decoder.index import IndexClient
        from obs.harness import stores
        checkout = Path(__file__).resolve().parents[2]
        self.run_index(1000)
        self.archive_and_prune()
        archived = self.archive / "claude" / self.b.relative_to(self.claude)
        shutil.copyfile(self.a, archived)  # Different unchanged native fixture bytes.
        conn = self.connect()
        conn.execute("UPDATE files SET span_sha256=NULL WHERE path=?", (str(self.b_sub),))
        before = self.rows(conn)
        discovered = stores.discover(self.env, checkout)
        roots = [{key: row[key] for key in ("harness", "path")}
                 for row in discovered if row["object"] == "root"]
        with IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')) as client:
            report = self.run_index(3000, replay=[self.pairs()[0]], index_client=client, discovered=discovered)
            self.assertIsNone(client.process)
        entry = report["replay"][0]
        self.assertEqual(entry["refused"], [{"path": str(self.b_sub), "reason": "unverified"},
                                            {"path": str(self.b), "reason": "diverged"}])
        self.assertEqual([entry[key] for key in ("scanned", "live", "adopted", "unchanged", "reparsed",
                                                "appended", "rows", "bytes")], [3, 1, 0, 0, 0, 0, 0, 0])
        self.assertEqual(self.rows(conn), before)

    def test_candidate_archive_directory_replacement_preserves_failure_and_missing_mark(self):
        from obs import decoder
        from obs.decoder.index import IndexClient
        from obs.harness import stores
        checkout = Path(__file__).resolve().parents[2]
        self.run_index(1000)
        self.archive_and_prune()
        physical = self.archive / "claude" / self.b_sub.relative_to(self.claude)
        physical.unlink()
        physical.mkdir()
        conn = self.connect()
        before = (self.rows(conn), self.sessions(conn), conn.execute("SELECT * FROM turns").fetchall())
        checkpoint = conn.execute("SELECT * FROM files WHERE path=?", (str(self.b_sub),)).fetchone()
        self.assertEqual(conn.execute("SELECT missing_since_ms FROM files WHERE path=?", (str(self.b_sub),)).fetchone(), (2000,))
        with self.assertRaises(IsADirectoryError):
            self.run_index(3000, replay=[self.pairs()[0]])
        listing = stores.discover(self.env, checkout)
        roots = [{key: row[key] for key in ("harness", "path")}
                 for row in listing if row["object"] == "root"]
        with IndexClient(self.env, checkout, decoder.pinned_revision(checkout), roots=roots, harnesses=('claude-code', 'codex')) as client, \
                patch.object(db, "mark_missing", side_effect=AssertionError("replay must not mark missing")):
            with self.subTest(check="visible failure"), self.assertRaises((IsADirectoryError, decoder.DecoderError)):
                self.run_index(4000, replay=[self.pairs()[0]], index_client=client, discovered=listing)
            self.assertIsNone(client.process)
        self.assertEqual(conn.execute("SELECT * FROM files WHERE path=?", (str(self.b_sub),)).fetchone(), checkpoint)
        self.assertEqual((self.rows(conn), self.sessions(conn), conn.execute("SELECT * FROM turns").fetchall()), before)
        self.assertEqual(conn.execute("SELECT finished_ms FROM index_runs WHERE started_ms IN (3000,4000) ORDER BY started_ms").fetchall(),
                         [(None,), (None,)])

    def test_invalid_pairs_fail_before_the_index_opens(self):
        self.archive.mkdir()
        cases = [
            [(self.archive, self.root / "elsewhere")],          # not a store root
            [(self.claude / "-checkout", self.codex)],           # archive inside a store root
            [(self.root, self.claude)],                          # store roots inside the archive
            [(self.root / "absent", self.claude)],               # archive is not a directory
        ]
        for pairs in cases:
            with self.subTest(pairs=pairs), self.assertRaises(pipeline.ReplayInvalid):
                self.run_index(1000, replay=pairs)
        with self.assertRaises(pipeline.ReplayInvalid):
            pipeline.run(self.state, self.env, ["claude-code"], "demo", False, 1000,
                       replay=[(self.archive, self.claude)], declarations=DECLARATIONS)
        self.assertFalse(self.state.exists())

    def test_an_original_root_spelled_through_a_symlink_maps_onto_existing_rows(self):
        self.run_index(1000)
        self.archive_and_prune()
        alias = self.root / "alias"
        alias.symlink_to(self.claude)
        report = self.run_index(3000, replay=[(self.archive / "claude", Path(str(alias) + "/"))])
        self.assertEqual((report["replay"][0]["as"], report["replay"][0]["adopted"],
                          report["replay"][0]["reparsed"]), (str(self.claude), 0, 2))

    def test_an_empty_archive_directory_reports_zeros_and_changes_nothing(self):
        self.run_index(1000)
        before = self.rows(self.connect())
        (self.archive / "claude").mkdir(parents=True)
        report = self.run_index(2000, replay=[(self.archive / "claude", self.claude)])
        entry = report["replay"][0]
        self.assertEqual([entry[k] for k in ("scanned", "live", "adopted", "unchanged", "reparsed",
                                             "appended", "rows", "bytes")], [0] * 8)
        self.assertEqual(self.rows(self.connect()), before)

    def test_paths_with_spaces_and_non_ascii_map_exactly(self):
        odd = self.claude / "-chéck out" / "s 9.jsonl"
        odd.parent.mkdir()
        odd.write_text(claude_lines("s9", "o", "req_9"))
        self.run_index(1000)
        shutil.copytree(self.claude, self.archive / "claude")
        odd.unlink()
        self.run_index(2000)
        report = self.run_index(3000, replay=[(self.archive / "claude", self.claude)])
        self.assertEqual((report["replay"][0]["reparsed"], report["replay"][0]["adopted"]), (1, 0))
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT read_path FROM files WHERE path = ?",
                                      (str(odd),)).fetchone()[0],
                         str(self.archive / "claude" / "-chéck out" / "s 9.jsonl"))

    def test_a_relative_archive_is_stored_resolved_and_replays_unchanged_under_any_spelling(self):
        self.run_index(1000)
        self.archive_and_prune()
        real = (self.archive / "claude").resolve()
        previous = Path.cwd()
        os.chdir(self.archive)
        self.addCleanup(os.chdir, previous)
        report = self.run_index(3000, replay=[(Path("claude"), self.claude)])
        os.chdir(previous)
        self.assertEqual(report["replay"][0]["archive"], str(real))
        self.assertEqual(report["replay"][0]["reparsed"], 2)
        conn = self.connect()
        stored = [path for (path,) in conn.execute(
            "SELECT read_path FROM files WHERE path IN (?, ?)", (str(self.b), str(self.b_sub)))]
        self.assertEqual(len(stored), 2)
        for path in stored:
            self.assertTrue(Path(path).is_absolute() and Path(path).is_relative_to(real), path)
        again = self.run_index(4000, replay=[(self.archive / "claude", self.claude)])
        self.assertEqual((again["replay"][0]["unchanged"], again["replay"][0]["reparsed"]), (2, 0))

    def test_replay_rejects_empty_project_and_archive_equal_to_store_root(self):
        self.run_index(1000)
        self.archive_and_prune()
        with self.assertRaises(pipeline.ReplayInvalid):
            pipeline.run(self.state, self.env, ["claude-code", "codex"], "", False, 3000,
                         replay=self.pairs(), declarations=DECLARATIONS)
        with self.assertRaises(pipeline.ReplayInvalid):
            self.run_index(3000, replay=[(self.claude, self.claude)])

    def test_dangling_symlink_at_logical_path_is_not_treated_as_live(self):
        self.run_index(1000)
        self.archive_and_prune()
        self.b.symlink_to(self.root / "missing-target.jsonl")
        report = self.run_index(3000, replay=[(self.archive / "claude", self.claude)])
        entry = report["replay"][0]
        self.assertEqual((entry["live"], entry["reparsed"], entry["refused"]), (1, 2, []))
        self.assertTrue(self.b.is_symlink() and not self.b.exists())

    def test_replay_leaves_archive_tree_unwritten(self):
        self.run_index(1000)
        self.archive_and_prune()

        def tree_state(root):
            found = []
            for p in sorted(root.rglob("*")):
                rel = str(p.relative_to(root))
                if p.is_file():
                    st = p.stat()
                    found.append((rel, "f", st.st_size, st.st_mtime_ns,
                                  hashlib.sha256(p.read_bytes()).hexdigest()))
                else:
                    found.append((rel, "d", 0, 0, ""))
            return found

        before = tree_state(self.archive)
        report = self.run_index(3000, replay=self.pairs())
        self.assertEqual([(e["reparsed"], e["refused"]) for e in report["replay"]], [(2, []), (1, [])])
        self.assertEqual(tree_state(self.archive), before)


if __name__ == "__main__":
    unittest.main()
