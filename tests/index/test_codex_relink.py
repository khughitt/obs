"""Transactional relocation of a Codex rollout with an indexed-span proof."""
import hashlib
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from index.test_db import codex_count, codex_fixture, codex_rec, codex_usage_record
from obs.index import db
from support.index_samples import index_harness


THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


class CodexRelinkTests(unittest.TestCase):
    def fixture(self, *, initial=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        state = root / "state"
        conn = db.open_index(state)
        self.addCleanup(conn.close)
        name = f"rollout-2026-09-04T09-38-28-{THREAD}.jsonl"
        live = root / "sessions" / "2026" / "09" / "04" / name
        archive = root / "archived_sessions" / name
        for path in (live, archive):
            path.parent.mkdir(parents=True)
        if initial is None:
            initial = "".join(codex_fixture(THREAD)) + codex_usage_record("r1")
        live.write_text(initial)
        index_harness(conn, "codex", live, 10, store_origin="override")
        live.rename(archive)
        return conn, state, live, archive

    def relink(self, conn, live, archive, **kwargs):
        return index_harness(conn, "codex", archive, 30, store_origin="override",
                             relink_from=(live, THREAD), **kwargs)

    def evidence(self, conn):
        return tuple(conn.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
                     for name in ("turns", "sessions", "record_counts", "field_presence"))

    def test_relink_keeps_file_and_complete_rows(self):
        for earlier_mark in (None, 20):
            with self.subTest(earlier_mark=earlier_mark):
                conn, _, live, archive = self.fixture()
                if earlier_mark is not None:
                    db.mark_missing(conn, "codex", set(), earlier_mark)
                (file_id,) = conn.execute("SELECT file_id FROM files").fetchone()
                before = self.evidence(conn)
                self.assertTrue(before[0])
                with patch.object(db, "read_lines", side_effect=AssertionError("reparsed")):
                    self.relink(conn, live, archive)
                self.assertEqual(self.evidence(conn), before)
                self.assertEqual(conn.execute(
                    "SELECT file_id, path, missing_since_ms, read_path FROM files"
                ).fetchall(), [(file_id, str(archive), None, None)])
                self.assertEqual(conn.execute("SELECT * FROM file_relocations").fetchall(),
                                 [(file_id, str(live), str(archive), earlier_mark, 30)])

    def test_relink_appends_and_stale_checkpoint_reparses(self):
        for mode in ("append", "partial", "restart", "stale", "full"):
            with self.subTest(mode=mode):
                base = "".join(codex_fixture(THREAD))
                first = codex_usage_record("r1")
                extension = "".join(codex_fixture(THREAD)[1:]) + codex_usage_record("r2")
                initial = base + (codex_count() if mode == "restart" else first)
                if mode == "partial":
                    initial += extension[:20]
                    extension = extension[20:]
                if mode == "restart":
                    extension = first
                conn, state, live, archive = self.fixture(initial=initial)
                with archive.open("a") as handle:
                    handle.write(extension)
                (file_id,) = conn.execute("SELECT file_id FROM files").fetchone()
                if mode == "stale":
                    conn.execute("UPDATE files SET extractors = ''")
                stats = self.relink(conn, live, archive, full=(mode == "full"))
                data = archive.read_bytes()
                self.assertEqual(stats["bytes"], len(data))
                self.assertEqual(stats["restarted"], mode == "restart")
                self.assertEqual(conn.execute("""
                    SELECT file_id, byte_offset, span_sha256, extractors, partial_tail FROM files
                """).fetchall(), [(file_id, len(data), hashlib.sha256(data).hexdigest(),
                                    db.extractor_stamp("codex"), 0)])
                self.assertEqual(conn.execute("SELECT response_id FROM turns ORDER BY response_id").fetchall(),
                                 [("r1",)] if mode == "restart" else [("r1",), ("r2",)])
                fresh = db.open_index(state.parent / "fresh")
                self.addCleanup(fresh.close)
                index_harness(fresh, "codex", archive, 30)
                self.assertEqual(self.evidence(conn), self.evidence(fresh))

    def test_unproven_relink_rolls_back(self):
        mutations = {
            "digestless": "span_sha256 = NULL",
            "unstable": "span_stable = 0",
            "missing identity": "parser_state = json_remove(parser_state, '$.identity')",
            "conflicted identity": "parser_state = json_set(parser_state, '$.identity.conflicts', json('[\"x\"]'))",
            "other origin": "store_origin = 'default'",
            "other host": "index_host = 'other-host'",
        }
        for case in (*mutations, "short", "diverged", "suffix conflict", "dangling source alias",
                     "archive alias", "restored source", "archive replaced"):
            with self.subTest(case=case):
                conn, _, live, archive = self.fixture()
                if case in mutations:
                    conn.execute(f"UPDATE files SET {mutations[case]}")
                if case == "short":
                    archive.write_bytes(archive.read_bytes()[:-1])
                if case == "diverged":
                    archive.write_text(archive.read_text().replace("do x", "do y"))
                if case == "suffix conflict":
                    with archive.open("a") as handle:
                        handle.write(codex_rec("session_meta", {"id": OTHER, "cwd": "/checkout"}))
                if case == "dangling source alias":
                    live.symlink_to(live.with_name("absent"))
                if case == "archive alias":
                    other = archive.with_name("actual.jsonl")
                    archive.rename(other)
                    archive.symlink_to(other)

                def race(handle, length, expected):
                    proof = prefix_hasher(handle, length, expected)
                    if case == "restored source":
                        shutil.copyfile(archive, live)
                    if case == "archive replaced":
                        new = archive.with_name("replacement.jsonl")
                        shutil.copyfile(archive, new)
                        new.replace(archive)
                    return proof

                before = (self.evidence(conn), conn.execute("SELECT * FROM files").fetchall())
                prefix_hasher = db._prefix_hasher
                with patch.object(db, "_prefix_hasher", side_effect=race):
                    with self.assertRaises(db.RelinkUnproven):
                        self.relink(conn, live, archive)
                self.assertEqual((self.evidence(conn), conn.execute("SELECT * FROM files").fetchall()), before)
                self.assertEqual(conn.execute("SELECT * FROM file_relocations").fetchall(), [])

    def test_rechecks_locations_after_writing_coverage(self):
        for change in ("original reappeared", "archive replaced"):
            with self.subTest(change=change):
                conn, _, live, archive = self.fixture()
                with archive.open("a") as handle:
                    handle.write(codex_usage_record("r2"))
                before = (self.evidence(conn), conn.execute("SELECT * FROM files").fetchall())
                insert_coverage = db._insert_coverage

                def write_coverage(*args):
                    insert_coverage(*args)
                    if change == "original reappeared":
                        shutil.copyfile(archive, live)
                    else:
                        replacement = archive.with_name("replacement.jsonl")
                        shutil.copyfile(archive, replacement)
                        replacement.replace(archive)

                with patch.object(db, "_insert_coverage", side_effect=write_coverage):
                    with self.assertRaises(db.RelinkUnproven):
                        self.relink(conn, live, archive)
                self.assertEqual((self.evidence(conn), conn.execute("SELECT * FROM files").fetchall()), before)
                self.assertEqual(conn.execute("SELECT * FROM file_relocations").fetchall(), [])

    def test_open_index_adds_history_without_rewriting_evidence(self):
        conn, state, _, _ = self.fixture()
        before = (self.evidence(conn), conn.execute("SELECT * FROM files").fetchall())
        conn.execute("DROP TABLE IF EXISTS file_relocations")
        conn.close()
        for _ in range(2):
            reopened = db.open_index(state)
            self.addCleanup(reopened.close)
            self.assertEqual((self.evidence(reopened), reopened.execute("SELECT * FROM files").fetchall()),
                             before)
            self.assertEqual(reopened.execute("SELECT * FROM file_relocations").fetchall(), [])
            self.assertEqual(reopened.execute("PRAGMA user_version").fetchone(), (22,))
