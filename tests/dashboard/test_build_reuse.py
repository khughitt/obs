"""The dashboard build with the reuse store (spec §5.5, §5.7, §5.8; §6 items 2, 3, 7 and 8):
the snapshot a warm build returns and publishes equals a from-scratch one, one build per state
directory holds the build lock through publication, and every defect of the store ends in a
from-scratch snapshot, no store, a non-zero exit and a next build that writes the store anew.

The index is the reuse fixture's (tests/support/reuse_fixtures.py); its named sequences and
seeded random sequences are replayed here through `snapshot()`."""

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from obs import cli
from obs.dashboard import snapshot
from obs.index import db, lock
from obs.views import calendar, reuse
from support import reuse_fixtures as fixtures
from support.dashboard_fixtures import empty_resolve
from support.harness_metadata import DECLARATIONS

NOW = fixtures.NOW
DAY = 86_400_000
DAYS = 30
HOST = "fixture"
BUILD = snapshot.build


def section_errors(snap):
    return {name: section["error"] for name, section in snap["sections"].items()
            if section["status"] == "error"}


def grow(writer, turns=400):
    """Enough new turns in the subagent's file that the store must grow to hold their owner rows."""
    for n in range(turns):
        fixtures.turn(writer, 2, fixtures.AGENT, f"grown-{n:04d}-" + "x" * 40, 27)
    fixtures.restamp(writer, 2)


def index_dump(writer):
    return list(writer.iterdump())


class Fixture(unittest.TestCase):
    """The reuse fixture's index in a private state directory, a writer on it, and the clock,
    days, zone, environment and host every build of a test shares."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "obs"
        self.writer = fixtures.fixture_index(self.state)
        self.addCleanup(self.writer.close)
        self.store = self.state / reuse.STORE
        self.out = self.root / "page"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "TZ": "America/New_York"}
        self.tz = calendar.zone(self.env)

    def snapshot(self, state=None, now=NOW, declarations=DECLARATIONS, **reuse_args):
        """snapshot() on its own connection to the index at `state`."""
        conn = db.open_index_readonly(state or self.state)
        try:
            return snapshot.snapshot(conn, state or self.state, now, DAYS, self.tz, self.env, HOST,
                                     run_names=empty_resolve, declarations=declarations, **reuse_args)
        finally:
            conn.close()

    def scratch_bytes(self, now=NOW):
        """The bytes a from-scratch build of the index as it stands writes: the stateless
        snapshot, with the panel build() adds, encoded as build() encodes it."""
        snap = self.snapshot(now=now)
        snap["lore_context"] = snapshot.lore_context_panel(None)
        return snapshot.encode(snap).encode()

    def build(self, now=NOW, out=None, state=None):
        return BUILD(state or self.state, out or self.out, now, DAYS, self.env, HOST,
                     run_names=empty_resolve, declarations=DECLARATIONS)

    def cli(self, now=NOW, mode="--json"):
        """`obs dashboard build` through the CLI, its clock, host and declarations fixed.
        Returns (exit status, the result read from stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        argv = ["obs", "--state-dir", str(self.state), *([mode] if mode else []), "dashboard", "build",
                "--out", str(self.out)]

        def build(state_dir, out_dir, _now, _days, env, _host, **kwargs):
            return BUILD(state_dir, out_dir, now, DAYS, env, HOST,
                         **{**kwargs, "declarations": DECLARATIONS, "run_names": empty_resolve})

        with patch.dict(os.environ, self.env, clear=True), patch.object(snapshot, "build", build), \
                patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main()
        text = out.getvalue()
        return status, (json.loads(text) if mode == "--json" and text else text), err.getvalue()

    def published(self):
        return (self.out / "snapshot.js").read_bytes()

    def files(self, directory):
        return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}

    def assert_reuse(self, report, mode, reason):
        self.assertEqual((report["mode"], report["reason"]), (mode, reason), report)

    def establish(self, now=NOW):
        status, result, err = self.cli(now)
        self.assertEqual(status, 0, err)
        self.assert_reuse(result["reuse"], "from_scratch", "no_store")
        self.assertTrue(self.store.is_file())
        return result


class ReplayTests(Fixture):
    """§6 items 2, 7 and 8 through the snapshot: after each build, every table of the snapshot
    a build with the store returns equals the snapshot a stateless build returns for the same
    index on another connection.

    A warm build after a change must have recomputed something: after every change of a named
    sequence, and after every random change that alters the from-scratch owner rows (a random
    change can reach no owner row, as a task record without events does, and then dirties no
    session)."""

    def replay(self, name, sequence, *, every_change_dirties=True):
        state = self.root / name.replace(" ", "-").replace(":", "")
        writer = fixtures.fixture_index(state)
        try:
            sequence.prepare(writer)
            declarations = DECLARATIONS
            first = fixtures.Step("the first build", mode="from_scratch", reason="no_store")
            owners = None
            for step in (first, *sequence.steps):
                label = f"{name}: {step.label}"
                before = index_dump(writer)
                step.change(writer)
                if step.declarations is not None:
                    declarations = step.declarations
                if every_change_dirties:
                    changed = index_dump(writer) != before
                else:
                    previous, owners = owners, fixtures.scratch_build(state, declarations)[0]
                    changed = previous is not None and owners != previous
                report = {}
                warm = self.snapshot(state, declarations=declarations, store=state / reuse.STORE,
                                     reuse_report=report)
                scratch = self.snapshot(state, declarations=declarations)
                self.assert_reuse(report, step.mode, step.reason)
                if step.mode == "warm" and changed:
                    self.assertGreaterEqual(report["dirty_sessions"], 1, label)
                self.assertEqual((section_errors(warm), section_errors(scratch)), ({}, {}), label)
                self.assertNotIn("reuse", warm)
                for table in scratch["tables"]:
                    self.assertEqual(warm["tables"].get(table), scratch["tables"][table], f"{label}: {table}")
                self.assertEqual(warm, scratch, label)
        finally:
            writer.close()

    def test_each_rule_sequence_gives_the_tables_a_from_scratch_build_gives(self):
        for name, sequence in fixtures.SEQUENCES.items():
            with self.subTest(sequence=name):
                self.replay(name, sequence)

    def test_random_sequences_give_the_tables_a_from_scratch_build_gives(self):
        for seed in fixtures.RANDOM_SEEDS:
            log = []
            with self.subTest(seed=seed):
                try:
                    self.replay(f"seed {seed}", fixtures.random_sequence(seed, log=log),
                                every_change_dirties=False)
                except AssertionError as error:
                    error.add_note(f"seed {seed} changes: {log}")
                    raise

    def test_the_tables_compared_hold_owner_dependent_rows(self):
        """The fixture's snapshot is not empty where owners matter, so the comparisons above
        compare something."""
        tables = self.snapshot()["tables"]
        for name in ("task_usage", "task_diagnostics", "tasks"):
            self.assertTrue(tables[name]["rows"], name)


class BytesTests(Fixture):
    def test_a_warm_build_writes_the_bytes_a_from_scratch_build_writes(self):
        self.build()
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a3", 27)
        fixtures.restamp(self.writer, 2)
        warm = self.build()
        self.assert_reuse(warm["reuse"], "warm", None)
        self.assertGreaterEqual(warm["reuse"]["dirty_sessions"], 1)
        other = self.root / "other"
        writer = fixtures.fixture_index(other)
        try:
            fixtures.turn(writer, 2, fixtures.AGENT, "a3", 27)
            fixtures.restamp(writer, 2)
        finally:
            writer.close()
        scratch = self.build(out=self.root / "other-page", state=other)
        self.assert_reuse(scratch["reuse"], "from_scratch", "no_store")
        self.assertEqual((warm["errors"], scratch["errors"]), ({}, {}))
        self.assertEqual(self.published(), (self.root / "other-page" / "snapshot.js").read_bytes())
        self.assertNotIn(b"dirty_sessions", self.published())


class DefectTests(Fixture):
    """§5.7: one recovery for every defect. The result names the original error, the exit is 1,
    the published snapshot is from scratch, the store is gone; the next build establishes one
    and exits 0, and the build after it is warm."""

    def assert_recovered(self, status, result, err, error_type, message):
        self.assertEqual(status, 1, err)
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["reuse"], {
            "mode": "from_scratch", "reason": "defect", "dirty_sessions": None,
            "recomputed_owner_rows": None, "largest_group": None, "verification": None,
            "error": {"type": error_type, "message": result["reuse"]["error"]["message"]},
            "removal_error": None})
        self.assertIn(message, result["reuse"]["error"]["message"])
        error = json.loads(err)["error"]
        self.assertEqual(error["kind"], "reuse_defect")
        self.assertIn(error_type, error["detail"])
        self.assertIn(message, error["detail"])
        self.assertFalse(self.store.exists())
        self.assertFalse(Path(f"{self.store}-journal").exists())
        self.assertEqual(self.published(), self.scratch_bytes())

    def assert_next_builds_establish_then_warm(self):
        self.establish()
        self.assertEqual(self.published(), self.scratch_bytes())
        status, result, err = self.cli()
        self.assertEqual(status, 0, err)
        self.assert_reuse(result["reuse"], "warm", None)

    def test_a_store_that_cannot_grow_ends_in_a_from_scratch_snapshot(self):
        self.establish()
        grow(self.writer)
        attach = reuse.attach

        def cramped(conn, path):
            attach(conn, path)
            pages = conn.execute(f"PRAGMA {reuse.SCHEMA}.page_count").fetchone()[0]
            conn.execute(f"PRAGMA {reuse.SCHEMA}.max_page_count = {pages}")

        with patch.object(reuse, "attach", cramped):
            status, result, err = self.cli()
        self.assert_recovered(status, result, err, "OperationalError", "full")
        self.assert_next_builds_establish_then_warm()

    def test_a_failed_commit_ends_the_same_way(self):
        self.establish()
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a3", 27)
        fixtures.restamp(self.writer, 2)
        attach, readers, statements = reuse.attach, [], []

        def read_while_building(conn, path):
            """Another connection holds a read on the store, so its commit cannot take the
            exclusive lock; the build does not wait."""
            attach(conn, path)
            conn.execute("PRAGMA busy_timeout = 0")
            conn.set_trace_callback(statements.append)
            reader = sqlite3.connect(path, isolation_level=None)
            readers.append(reader)
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM meta").fetchone()

        try:
            with patch.object(reuse, "attach", read_while_building):
                status, result, err = self.cli()
        finally:
            for reader in readers:
                reader.close()
        # The warm update ran to its commit, and the commit failed
        self.assertIn("COMMIT", statements)
        self.assertTrue(any(s.startswith("DELETE FROM reuse.") for s in statements[:statements.index("COMMIT")]))
        self.assert_recovered(status, result, err, "OperationalError", "locked")
        self.assert_next_builds_establish_then_warm()

    def test_an_unreadable_store_ends_the_same_way(self):
        for case in ("garbage bytes", "a table missing"):
            with self.subTest(case=case):
                if case == "garbage bytes":
                    self.store.unlink(missing_ok=True)
                    with os.fdopen(os.open(self.store, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                        f.write(b"not a database " * 512)
                    error_type, message = "DatabaseError", "not a database"
                else:
                    self.store.unlink()
                    self.establish()
                    conn = sqlite3.connect(self.store)
                    try:
                        conn.execute("DROP TABLE partners")
                        conn.commit()
                    finally:
                        conn.close()
                    error_type, message = "Defect", "partners"
                status, result, err = self.cli()
                self.assert_recovered(status, result, err, error_type, message)
                self.assert_next_builds_establish_then_warm()

    def test_a_store_file_the_state_rules_refuse_is_a_defect(self):
        """The ruling on Task 7: attach's file-system refusals of the store file (mode not 600,
        a symlink, a second link) are a defect; the store path is removed without following a
        link, and the next build establishes a store."""
        elsewhere = self.root / "elsewhere.sqlite"
        for case in ("mode 644", "a symlink", "a second link"):
            with self.subTest(case=case):
                self.store.unlink(missing_ok=True)
                self.establish()
                if case == "mode 644":
                    self.store.chmod(0o644)
                elif case == "a symlink":
                    self.store.rename(elsewhere)
                    self.store.symlink_to(elsewhere)
                else:
                    os.link(self.store, elsewhere)
                target = elsewhere.read_bytes() if elsewhere.exists() else None
                status, result, err = self.cli()
                self.assertFalse(self.store.is_symlink())
                self.assert_recovered(status, result, err, *{
                    "mode 644": ("PermissionError", "private"), "a symlink": ("OSError", "symbolic links"),
                    "a second link": ("OSError", "one link")}[case])
                if target is not None:
                    self.assertEqual(elsewhere.read_bytes(), target)   # the link went, not its target
                    elsewhere.unlink()
                self.assert_next_builds_establish_then_warm()

    def test_a_state_directory_that_is_not_private_fails_the_build(self):
        self.establish()
        published, stored = self.files(self.out), self.store.read_bytes()
        self.state.chmod(0o755)
        try:
            status, result, err = self.cli()
        finally:
            self.state.chmod(0o700)
        self.assertEqual((status, result), (1, ""))
        self.assertEqual(json.loads(err)["error"]["kind"], "dashboard_failed")
        self.assertEqual((self.files(self.out), self.store.read_bytes()), (published, stored))

    def test_an_index_lock_that_is_not_private_fails_the_build_and_keeps_the_store(self):
        """Only the store file's own refusals are a defect: a refused index lock is a fault of
        the state directory, so the build fails as the indexer would and the store stays."""
        self.establish()
        published, stored = self.files(self.out), self.store.read_bytes()
        index_lock = self.state / lock.LOCK
        index_lock.touch(mode=0o600)
        index_lock.chmod(0o644)
        try:
            status, result, err = self.cli()
        finally:
            index_lock.chmod(0o600)
        self.assertEqual((status, result), (1, ""))
        self.assertEqual(json.loads(err)["error"]["kind"], "dashboard_failed")
        self.assertIn("private", json.loads(err)["error"]["detail"])
        self.assertEqual((self.files(self.out), self.store.read_bytes()), (published, stored))

    def test_a_store_that_cannot_be_removed_is_reported(self):
        self.store.mkdir(mode=0o700)   # attach refuses it, and unlink cannot remove it
        for mode in ("--json", None):
            status, result, err = self.cli(mode=mode)
            self.assertEqual(status, 1, err)
            self.assertTrue(self.store.is_dir())
            self.assertEqual(self.published(), self.scratch_bytes())
            if mode:
                self.assert_reuse(result["reuse"], "from_scratch", "defect")
                self.assertEqual(result["reuse"]["error"]["type"], "IsADirectoryError")
                self.assertEqual(result["reuse"]["removal_error"]["type"], "IsADirectoryError")
                self.assertIn("could not be removed", json.loads(err)["error"]["detail"])
            else:
                self.assertIn("'reason': 'defect'", result)
                self.assertTrue(err.startswith("obs: "), err)
                self.assertIn("could not be removed", err)

    def test_a_build_interrupted_before_its_first_commit_is_followed_by_an_establishing_build(self):
        with patch.object(reuse, "establish", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.build()
        # Not a defect: no recovery ran, nothing was published, the store is still there and empty
        self.assertFalse((self.out / "snapshot.js").exists())
        self.assertTrue(self.store.exists())
        conn = sqlite3.connect(self.store)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)
        finally:
            conn.close()
        self.establish()
        self.assertEqual(self.published(), self.scratch_bytes())

    def test_a_failure_in_a_later_section_leaves_the_store(self):
        """The read transaction covers the reuse steps only: a section failing after them is a
        failed section, as today, and the store it committed stays."""
        self.establish()
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a3", 27)
        fixtures.restamp(self.writer, 2)
        with patch.object(snapshot, "coverage", side_effect=sqlite3.OperationalError("later boom")):
            status, result, err = self.cli()
        self.assertEqual(status, 1, err)
        self.assertEqual(result["errors"], {"coverage": {"coverage": "OperationalError"}})
        self.assert_reuse(result["reuse"], "warm", None)
        self.assertTrue(self.store.is_file())
        stored = self.store.read_bytes()
        # A later error that fails the whole build comes after the store's commit: the store
        # holds that build's update, and the next build uses it
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a4", 28)
        fixtures.restamp(self.writer, 2)
        with patch.object(snapshot, "attention", side_effect=RuntimeError("later crash")), \
                self.assertRaisesRegex(RuntimeError, "later crash"):
            self.build()
        self.assertTrue(self.store.is_file())
        self.assertNotEqual(self.store.read_bytes(), stored)
        status, result, err = self.cli()
        self.assertEqual(status, 0, err)
        self.assertEqual((result["reuse"]["mode"], result["reuse"]["dirty_sessions"]), ("warm", 0))
        self.assertEqual(self.published(), self.scratch_bytes())


class LockTests(Fixture):
    def test_a_second_build_is_refused_and_publishes_nothing(self):
        self.establish()
        published, stored = self.files(self.out), self.store.read_bytes()
        with lock.hold(self.state, name=snapshot.BUILD_LOCK, what="a dashboard build"):
            with self.assertRaisesRegex(lock.Busy, f"a dashboard build .*pid {os.getpid()}"):
                self.build()
            status, result, err = self.cli()
        self.assertNotEqual(status, 0)
        self.assertEqual(result, "")
        error = json.loads(err)["error"]
        self.assertEqual(error["kind"], "busy")
        self.assertIn(f"pid {os.getpid()}", error["detail"])
        self.assertEqual((self.files(self.out), self.store.read_bytes()), (published, stored))

    def test_a_build_during_an_index_run_exits_zero_and_leaves_the_store_alone(self):
        self.establish()
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a3", 27)
        fixtures.restamp(self.writer, 2)
        stored = self.store.read_bytes()
        with lock.hold(self.state):
            status, result, err = self.cli()
        self.assertEqual(status, 0, err)
        self.assert_reuse(result["reuse"], "from_scratch", "index_run_active")
        self.assertEqual(self.store.read_bytes(), stored)
        self.assertEqual(self.published(), self.scratch_bytes())
        status, result, err = self.cli()
        self.assert_reuse(result["reuse"], "warm", None)
        self.assertGreaterEqual(result["reuse"]["dirty_sessions"], 1)

    def test_an_index_run_started_during_the_shared_hold_waits_and_then_runs(self):
        self.establish()
        events, attach, shared = [], reuse.attach, lock.shared
        index_run = threading.Thread(target=lambda: self.index_run(events))

        def paused(conn, path):
            """The build, inside its shared hold, starts an index run and lets it try for a while."""
            index_run.start()
            time.sleep(0.5)
            events.append("build moves on")
            attach(conn, path)

        @contextlib.contextmanager
        def logged(state_dir):
            with shared(state_dir):
                events.append("shared hold taken")
                yield
                # Appended before the hold ends, so the index run cannot be seen holding first
                events.append("shared hold ends")

        with patch.object(reuse, "attach", paused), patch.object(lock, "shared", logged):
            result = self.build()
        index_run.join(10)
        self.assertFalse(index_run.is_alive())
        self.assertEqual(events, ["shared hold taken", "index run tries", "build moves on",
                                  "shared hold ends", "index run holds the lock"])
        self.assert_reuse(result["reuse"], "warm", None)

    def index_run(self, events):
        events.append("index run tries")
        with lock.hold(self.state):
            events.append("index run holds the lock")

    def test_the_build_lock_is_held_until_the_snapshot_is_published(self):
        held, attach, replace = [], reuse.attach, snapshot._replace

        def is_held():
            try:
                with lock.hold(self.state, name=snapshot.BUILD_LOCK, what="a check"):
                    return False
            except lock.Busy:
                return True

        def attached(conn, path):
            held.append(("store", is_held()))
            attach(conn, path)

        def replaced(path, data):
            replace(path, data)
            held.append((path.name, is_held()))

        with patch.object(reuse, "attach", attached), patch.object(snapshot, "_replace", replaced):
            self.build()
        self.assertEqual(held, [("store", True), ("snapshot.js", True),
                                *((name, True) for name in snapshot.ASSETS)])
        self.assertFalse(is_held())


class SurfaceTests(Fixture):
    def test_snapshot_without_a_store_touches_nothing_in_the_state_directory(self):
        def listing():
            return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in self.state.iterdir()
                    if not path.name.endswith("-shm")}

        before = listing()
        snap = self.snapshot()
        self.assertEqual(listing(), before)
        self.assertNotIn("reuse", snap)
        for name in (reuse.STORE, snapshot.BUILD_LOCK, lock.LOCK):
            self.assertFalse((self.state / name).exists(), name)

    def test_the_result_carries_the_reuse_object_in_json_and_text(self):
        status, result, err = self.cli()
        self.assertEqual(status, 0, err)
        self.assertEqual(result["reuse"], {
            "mode": "from_scratch", "reason": "no_store", "dirty_sessions": None,
            "recomputed_owner_rows": None, "largest_group": None, "verification": None, "error": None})
        self.assertEqual(err, "")
        fixtures.turn(self.writer, 2, fixtures.AGENT, "a3", 27)
        fixtures.restamp(self.writer, 2)
        status, text, err = self.cli(mode=None)
        self.assertEqual(status, 0, err)
        self.assertIn("reuse={'mode': 'warm', 'reason': None, 'dirty_sessions': 1, ", text)
        self.assertEqual(err, "")

    def test_a_failed_self_check_exits_one_with_a_correct_snapshot(self):
        self.establish()
        conn = sqlite3.connect(self.store)
        try:
            conn.execute("UPDATE turn_owner_rows SET output_tokens = output_tokens + 1 WHERE response_id = 'r1'")
            conn.commit()
        finally:
            conn.close()
        for mode in ("--json", None):
            # The first build is due a day on and finds the seeded difference; the second, at the
            # same clock, finds the store it rewrote equal and is warm
            status, result, err = self.cli(NOW + DAY, mode=mode)
            self.assertEqual(status, 1 if mode else 0, err)
            self.assertEqual(self.published(), self.scratch_bytes(NOW + DAY))
            if mode:
                verification = result["reuse"]["verification"]
                self.assert_reuse(result["reuse"], "from_scratch", "verification_due")
                self.assertEqual((verification["outcome"], verification["bookkeeping"], verification["sessions"]),
                                 ("different", 0, [[fixtures.CC, fixtures.CTL]]))
                self.assertGreater(verification["owner_rows"], 0)
                self.assertTrue(verification["tasks"])
                error = json.loads(err)["error"]
                self.assertEqual(error["kind"], "reuse_verification")
                for part in (f"{verification['owner_rows']} owner rows", "0 bookkeeping",
                             f"{fixtures.CC}:{fixtures.CTL}", *verification["tasks"]):
                    self.assertIn(part, error["detail"])
            else:
                self.assertIn("reuse={'mode': 'warm', 'reason': None, 'dirty_sessions': 0, ", result)
                self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
