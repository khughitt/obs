"""Native Codex moves through discovery, the index, and its read-side consumers."""
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from index.test_db import codex_fixture, codex_rec, codex_usage_record
from obs.collect import pipeline
from obs.commands import index as index_command
from obs.harness import stores
from obs.index import db
from support.harness_metadata import DECLARATIONS
from support.session_logs_harness import run_cli
from support.tasks_stubs import INGEST_STUB, scratch


CHECKOUT = Path(__file__).resolve().parents[2]
THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
NAME = f"rollout-2026-09-04T09-38-28-{THREAD}.jsonl"
TRANSCRIPT = "".join(codex_fixture(THREAD)) + codex_usage_record("r1")


class StoreFixture:
    def __init__(self, test, *, override=False):
        self.root, self.env, _ = scratch(test, {"demo": "/checkout"})
        data = self.root / "tasks.json"
        data.write_text(json.dumps({"list": [], "show": {}}))
        (self.root / "bin" / "tasks").write_text(INGEST_STUB)
        self.env.update(TASK_FIXTURE=str(data), TASK_LOG=str(self.root / "ingest.log"),
                        XDG_STATE_HOME=str(self.root))
        self.state = self.root / "obs"
        home = self.root / ".codex"
        self.live_root = home / "sessions"
        self.archive_root = home / "archived_sessions"
        self.live = self.live_root / "2026" / "09" / "04" / NAME
        self.archive = self.archive_root / NAME
        self.live.parent.mkdir(parents=True)
        self.archive_root.mkdir()
        self.live.write_text(TRANSCRIPT)
        self.now = time.time_ns() // 1_000_000
        if override:
            self.roots(self.live_root, self.archive_root)

    def roots(self, *paths):
        self.env["OBS_CODEX_SESSIONS"] = os.pathsep.join(map(str, paths))

    def run(self, *, project=None, replay=None, complete=False):
        self.now += 1000
        harnesses = list(stores.INDEX_HARNESSES) if complete else ["codex"]
        return pipeline.run(self.state, self.env, harnesses, project, False, self.now,
                            replay=replay, declarations=DECLARATIONS)

    def rows(self, sql):
        with closing(db.open_index_readonly(self.state)) as conn:
            return conn.execute(sql).fetchall()

    def files(self):
        return self.rows("SELECT file_id, path, missing_since_ms FROM files ORDER BY path")

    def history(self):
        return self.rows("SELECT * FROM file_relocations ORDER BY relinked_at_ms")

    def index_cli(self, *args):
        return subprocess.run([str(CHECKOUT / "bin/obs"), "--state-dir", str(self.state), "--json", *args],
                              env=self.env, cwd=self.root, capture_output=True, text=True)

    def show(self, *args):
        return run_cli(["show", *args], self.env, self.root)


class CodexArchiveRelinkTests(unittest.TestCase):
    def test_index_move_then_extend(self):
        for extend in (False, True):
            with self.subTest(extend=extend):
                store = StoreFixture(self, override=extend)
                store.run()
                [(file_id, _, _)] = store.files()
                store.live.rename(store.archive)
                if extend:
                    with store.archive.open("a") as handle:
                        handle.write("".join(codex_fixture(THREAD)[1:]) + codex_usage_record("r2"))
                report = store.run()
                self.assertEqual(store.files(), [(file_id, str(store.archive), None)])
                self.assertEqual(report["files"]["codex"]["duplicate_threads"], 0)
                self.assertEqual(store.rows("SELECT file_id FROM live_sessions"), [(file_id,)])
                self.assertEqual(store.rows("SELECT response_id FROM turns ORDER BY response_id"),
                                 [("r1",), ("r2",)] if extend else [("r1",)])
                data = store.archive.read_bytes()
                self.assertEqual(store.rows("SELECT byte_offset, span_sha256 FROM files"),
                                 [(len(data), hashlib.sha256(data).hexdigest())])
                history = [(file_id, str(store.live), str(store.archive), None, store.now)]
                self.assertEqual(store.history(), history)
                repeat = store.run()
                self.assertEqual(repeat["files"]["codex"]["unchanged"], 1)
                self.assertEqual(store.history(), history)
                store.archive.unlink()
                store.run()
                self.assertEqual(store.files(), [(file_id, str(store.archive), store.now)])

    def test_keeps_unproved_files_separate(self):
        cases = ("coexisting", "prior duplicate", "diverged", "other home", "unpaired",
                 "filename mismatch", "conflict", "digestless", "alias", "segment",
                 "multiple originals", "multiple destinations", "filtered competitor")
        for case in cases:
            with self.subTest(case=case):
                store = StoreFixture(self, override=True)
                destination = store.archive
                if case == "other home":
                    other_home = store.root / "different" / ".codex"
                    other_live = other_home / "sessions"
                    other_archive = other_home / "archived_sessions"
                    other_live.mkdir(parents=True)
                    other_archive.mkdir()
                    destination = other_archive / NAME
                    store.roots(store.live_root, store.archive_root, other_live, other_archive)
                if case == "multiple originals":
                    other = store.live_root / NAME
                    shutil.copyfile(store.live, other)
                if case == "filename mismatch":
                    store.live.write_text(TRANSCRIPT.replace(THREAD, OTHER))
                if case == "prior duplicate":
                    shutil.copyfile(store.live, destination)

                store.run()
                if case in ("coexisting", "digestless"):
                    with closing(db.open_index(store.state)) as conn:
                        if case == "coexisting":
                            db.mark_missing(conn, "codex", set(), store.now)
                        else:
                            conn.execute("UPDATE files SET span_sha256 = NULL")
                if case == "coexisting":
                    shutil.copyfile(store.live, destination)
                elif case == "prior duplicate":
                    store.live.unlink()
                else:
                    if case == "segment":
                        destination = destination.with_stem(destination.stem + "_" + OTHER)
                    store.live.rename(destination)

                if case == "multiple originals":
                    other.unlink()
                if case == "unpaired":
                    store.roots(store.archive_root)
                if case == "diverged":
                    destination.write_text(TRANSCRIPT.replace("do x", "do y"))
                if case == "conflict":
                    with destination.open("a") as handle:
                        handle.write(codex_rec("session_meta", {"id": OTHER, "cwd": "/checkout"}))
                if case in ("alias", "multiple destinations", "filtered competitor"):
                    competing = destination.parent / "other" / NAME
                    competing.parent.mkdir()
                    if case == "alias":
                        competing.symlink_to(destination)
                    else:
                        competing.write_text(TRANSCRIPT.replace("/checkout", "/elsewhere")
                                             if case == "filtered competitor" else TRANSCRIPT)
                project = "demo" if case == "filtered competitor" else None
                report = store.run(project=project)
                paths = {path for _, path, _ in store.files()}
                self.assertTrue({str(store.live), str(destination)} <= paths)
                self.assertEqual(report["files"]["codex"]["duplicate_threads"], 1)
                self.assertEqual(store.history(), [])

    def test_retired_path_replay(self):
        store = StoreFixture(self, override=True)
        mirror = store.root / "mirror"
        shutil.copytree(store.live_root, mirror)
        mirror_file = mirror / store.live.relative_to(store.live_root)
        pairs = [(mirror, store.live_root)]
        store.run()
        [(file_id, _, _)] = store.files()
        store.live.rename(store.archive)
        store.run()
        self.assertEqual(store.run(replay=pairs)["replay"][0]["live"], 1)
        store.archive.unlink()
        store.run()
        missing_mark = store.now
        store.roots(store.live_root)
        report = store.run(replay=pairs)["replay"][0]
        self.assertEqual(report["reparsed"], 1)
        self.assertEqual(store.files(), [(file_id, str(store.archive), missing_mark)])
        history = store.history()
        mirror_file.write_text(TRANSCRIPT.replace("do x", "do y"))
        self.assertEqual(store.run(replay=pairs)["replay"][0]["refused"],
                         [{"path": str(store.live), "reason": "diverged"}])
        self.assertEqual(store.history(), history)

        replacement = TRANSCRIPT.replace("do x", "do q")
        store.live.write_text(replacement)
        store.run()
        new_id = next(row[0] for row in store.files() if row[1] == str(store.live))
        self.assertNotEqual(new_id, file_id)
        store.live.unlink()
        store.run()
        mirror_file.write_text(replacement)
        self.assertEqual(store.run(replay=pairs)["replay"][0]["reparsed"], 1)
        self.assertEqual(store.history(), history)

        store.roots(store.live_root, store.archive_root)
        store.live.write_text(replacement)
        store.run()
        second_archive = store.archive_root / "other" / NAME
        second_archive.parent.mkdir()
        store.live.rename(second_archive)
        store.run()
        self.assertCountEqual(store.files(),
                              [(file_id, str(store.archive), missing_mark), (new_id, str(second_archive), None)])
        self.assertEqual(len(store.history()), 2)

    def test_replay_unresolved_reports_partial_success(self):
        store = StoreFixture(self, override=True)
        mirror = store.root / "mirror"
        shutil.copytree(store.live_root, mirror)
        store.live.unlink()
        # Seed two retired owners and leave the original path without a current row.
        with closing(db.open_index(store.state)) as conn:
            for number in (1, 2):
                owner = store.archive_root / str(number) / NAME
                conn.execute("""
                    INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms)
                    VALUES (?, 'codex', ?, 1, 0, 1, 1)
                """, (number, str(owner)))
                conn.execute("INSERT INTO file_relocations VALUES (?, ?, ?, ?, ?)",
                             (number, str(store.live), str(owner), None, number))
        adopted = mirror / NAME.replace(THREAD, OTHER)
        adopted.write_text(TRANSCRIPT.replace(THREAD, OTHER))
        result = store.index_cli("index", "--replay", str(mirror), str(store.live_root))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stderr.splitlines()[-1])["error"]["kind"], "replay_unresolved")
        report = json.loads(result.stdout)["replay"][0]
        self.assertEqual(report["adopted"], 1)
        self.assertEqual(report["refused"], [{"path": str(store.live), "reason": "ambiguous_relocation"}])
        self.assertIn(str(store.live_root / adopted.name), [row[1] for row in store.files()])

    def test_historical_replay_requires_both_locations_missing(self):
        store = StoreFixture(self, override=True)
        mirror = store.root / "mirror"
        shutil.copytree(store.live_root, mirror)
        with (mirror / store.live.relative_to(store.live_root)).open("a") as handle:
            handle.write(codex_usage_record("r2"))
        store.run()
        store.live.rename(store.archive)
        store.run()
        store.archive.unlink()
        store.run()
        before = store.rows("SELECT * FROM files")
        for path in (store.live, store.archive):
            for kind in ("symlink", "directory"):
                with self.subTest(path=path, kind=kind):
                    if kind == "symlink":
                        path.symlink_to(path.with_name("absent"))
                    else:
                        path.mkdir()
                    try:
                        result = store.run(replay=[(mirror, store.live_root)])["replay"][0]
                        self.assertEqual(result["refused"],
                                         [{"path": str(store.live), "reason": "relocation_path_unavailable"}])
                        self.assertEqual(store.rows("SELECT * FROM files"), before)
                        self.assertEqual(store.rows("SELECT response_id FROM turns"), [("r1",)])
                    finally:
                        path.unlink() if kind == "symlink" else path.rmdir()

    def test_historical_replay_reports_denied_lookups_and_indexes_other_files(self):
        for inaccessible in ("retired", "current"):
            with self.subTest(inaccessible=inaccessible):
                store = StoreFixture(self, override=True)
                mirror = store.root / "mirror"
                shutil.copytree(store.live_root, mirror)
                adopted = mirror / NAME.replace(THREAD, OTHER)
                adopted.write_text(TRANSCRIPT.replace(THREAD, OTHER))
                store.run()
                store.live.rename(store.archive)
                store.run()
                store.archive.unlink()
                store.run()
                store.roots(store.live_root)
                blocked = store.live if inaccessible == "retired" else store.archive
                path_stat, path_is_file = Path.stat, Path.is_file

                def denied_stat(path, *args, **kwargs):
                    if path == blocked:
                        raise PermissionError(13, "fixture denies traversal", str(path))
                    return path_stat(path, *args, **kwargs)

                def denied_is_file(path, *args, **kwargs):
                    if path == blocked:
                        # Python 3.11 propagates this error from Path.is_file().
                        denied_stat(path)
                    return path_is_file(path, *args, **kwargs)

                args = SimpleNamespace(state_dir=store.state, command="index", harness=None,
                                       project=None, replay=[(mirror, store.live_root)], full=False)
                stdout, stderr = StringIO(), StringIO()
                with (patch.dict(os.environ, store.env, clear=True),
                      patch.object(Path, "stat", denied_stat), patch.object(Path, "is_file", denied_is_file),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    code = index_command.run(args, "json")
                self.assertEqual(code, 1, stdout.getvalue() + stderr.getvalue())
                self.assertTrue(stdout.getvalue(), stderr.getvalue())
                report = json.loads(stdout.getvalue())["replay"][0]
                self.assertEqual(report["adopted"], 1)
                self.assertEqual(report["refused"],
                                 [{"path": str(store.live), "reason": "relocation_path_unavailable"}])
                self.assertEqual(json.loads(stderr.getvalue().splitlines()[-1])["error"]["kind"],
                                 "replay_unresolved")

    def test_archive_path_remains_readable_to_consumers(self):
        store = StoreFixture(self)
        store.run(complete=True)
        [(file_id, _, _)] = store.files()
        status, objects, error = store.show(THREAD, "--lines", "1-1")
        self.assertEqual((status, error), (0, ""))
        old = next(item for item in objects if item["type"] == "record")
        store.live.rename(store.archive)
        store.run(complete=True)
        result = store.index_cli("index-state")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["contract"], 2)
        self.assertEqual(len(payload["files"]), 1)
        (entry,) = payload["files"]
        data = store.archive.read_bytes()
        self.assertEqual(entry["path"], str(store.archive))
        self.assertTrue(entry["ready"], entry)
        self.assertEqual(entry["observed"]["inode"], store.archive.stat().st_ino)
        self.assertEqual(entry["indexed_span"], {"length": len(data),
                                                  "sha256": hashlib.sha256(data).hexdigest()})

        status, objects, error = store.show(THREAD)
        self.assertEqual((status, error), (0, ""))
        current = next(item for item in objects if item["type"] == "session")
        self.assertIn("archived_sessions/", current["ref"])
        self.assertEqual((current["index"]["state"], current["index"]["file_id"]), ("used", file_id))
        status, objects, error = store.show(old["ref"], "--expect-sha256", old["sha256"])
        self.assertEqual((status, error, objects[-1]["outcome"]), (0, "", "unknown"))

        store.live.write_text(TRANSCRIPT.replace("/checkout", "/elsewhere"))
        status, objects, error = store.show(old["ref"], "--expect-sha256", old["sha256"])
        self.assertEqual((status, error, objects[-1]["outcome_basis"]), (0, "", "line_changed"))
        store.archive.unlink()
        store.run()
        result = store.index_cli("index-state")
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = next(row for row in json.loads(result.stdout)["files"]
                     if row["path"] == str(store.archive))
        self.assertFalse(entry["ready"])
        self.assertIn("missing", entry["not_ready"])
