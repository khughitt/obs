from support.harness_metadata import DECLARATIONS
import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from obs.session_logs import _place as sp
from support.session_logs_harness import PATHS, build_index, install_stubs, materialize, ref_of, \
    run_cli, write_task_fixture
from obs.session_logs._lines import ref
from obs.index import db
from obs.collect import pipeline
from obs.index import db
from obs.harness import stores
from support import tasks_stubs
from support.hq_homes import hq_path, registry_command

CA_ID = "c0000000-0000-4000-8000-00000000000a"
CW_ID = "c0000000-0000-4000-8000-00000000000b"
AG_ID = "a0000000000000b01"
XP_ID = "01900000-0000-7000-8000-0000000000a1"
XW_ID = "01900000-0000-7000-8000-0000000000b1"
HOUR_MS = 3_600_000


def under_home(short):
    """A fixture's path below its home directory (`.claude/projects/…`)."""
    return PATHS[short].split("/", 1)[1]


def relpath(short):
    """A fixture's path below its dot-directory, as refs spell it."""
    return PATHS[short].split("/", 2)[2]


class PlaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = materialize("home", self.tmp)
        self.state = self.tmp / "state"
        self.env = {"HOME": str(self.home), "PATH": hq_path()}
        self.roots = sp.roots(self.env)
        self.now = int(time.time() * 1000)

    def path(self, short):
        return self.home / under_home(short)

    def index(self):
        build_index(self, self.home, self.state, self.now)
        return self.facts()

    def facts(self):
        return sp.read_index(self.state / "obs", self.now, self.roots, [])

    def no_index(self):
        return sp.read_index(self.tmp / "no-state" / "obs", self.now, self.roots, [])

    def write_index(self, sql, *params):
        """Alter the test's own scratch index, never a live one."""
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def shapes(self, found):
        return sorted((c.relation, c.place.relpath, c.state) for c in found)

    def test_reader_uses_the_declared_home_name_profile_and_relative_path(self):
        home = self.home / ".operator"
        store = home / "data/projects"
        path = store / "project" / f"{CA_ID}.jsonl"
        path.parent.mkdir(parents=True)
        native = self.path("CA").read_bytes()
        literal = {"ref": "data:projects/literal", "child": {"peer": "data:projects/source"}}
        record = {"type": "user", "sessionId": CA_ID, "message": {"content": "literal"},
                  "promptSource": literal}
        path.write_bytes(native + (json.dumps(record) + "\n").encode())
        homes = {
            "agy": {"harness": "claude-code", "profile": "work", "path": str(home),
                        "stores": {"live": str(store)}},
            "second": {"harness": "claude-code", "profile": "personal", "path": str(self.home),
                       "stores": {"live": str(self.home / "data/projects")}},
            "third": {"harness": "claude-code", "profile": "work", "path": str(self.home / "third"),
                      "stores": {"live": str(self.home / "third/data/projects")}},
            "codex": {"harness": "codex", "profile": "personal", "path": str(home),
                      "stores": {"live": str(home / "codex/sessions"),
                                 "archived": str(home / "codex/archive")}},
            "antigravity": {"harness": "agy", "profile": "personal", "path": str(home),
                    "stores": {"live": str(home / "agy/brain")}},
            "pi": {"harness": "pi", "profile": "personal", "path": str(home),
                   "stores": {"live": str(home / "pi/sessions")}},
        }
        env = {"HOME": str(self.home), "PATH": registry_command(self.tmp, homes)}
        roots = sp.roots(env)
        place = sp.place_of(path, roots)
        self.assertEqual((place.profile, place.store, ref(place)),
                         ("work", "live", f"agy:data/projects/project/{CA_ID}.jsonl"))
        code, objects, stderr = run_cli(["show", ref(place), "--lines", "1-80"], env, self.tmp)
        self.assertEqual(code, 0, stderr)
        records = [row for row in objects if row["type"] == "record"]
        self.assertEqual(records[0]["ref"], ref(place) + "#L1")
        self.assertEqual({(row["home"], row["profile"]) for row in records}, {("agy", "work")})
        self.assertEqual(records[-1]["prompt_source"], literal)
        coverage = objects[-1]
        self.assertIn(("agy:data/projects", "work"),
                      [(row["root"], row["profile"]) for row in coverage["roots"]])
        for parent in (self.home, self.home / "third"):
            duplicate = parent / "data/projects/project" / path.name
            duplicate.parent.mkdir(parents=True)
            shutil.copyfile(path, duplicate)
        code, objects, stderr = run_cli(["search", "--all-time", "--copies", "--harness", "claude-code"],
                                        env, self.tmp)
        self.assertEqual(code, 0, stderr)
        originals = [row["original"] for row in objects if row.get("copy") == "duplicate_file"]
        self.assertTrue(originals)
        self.assertTrue(all(value.startswith(ref(place) + "#L") for value in originals))

        parent_id = "c0000000-0000-4000-8000-000000000009"
        first = dict(json.loads(native.splitlines()[0]), sessionId=parent_id)
        continued = {"type": "continued-in", "sessionId": parent_id, "continuedInSessionId": CA_ID}
        parent = path.with_name(f"{parent_id}.jsonl")
        parent.write_text("".join(json.dumps(row) + "\n" for row in (first, continued)))
        code, objects, stderr = run_cli(["search", "--all-time", "--no-limit", "--copies",
                                        "--harness", "claude-code"], env, self.tmp)
        self.assertEqual(code, 0, stderr)
        resumed, = [row for row in objects if row.get("ref") == ref(place) + "#L1"]
        self.assertEqual(resumed["copy"], "resume_history")
        self.assertEqual(resumed["original"], ref(sp.place_of(parent, roots)) + "#L1")
        duplicates = [row for row in objects if row.get("original") == ref(place) + "#L1"]
        self.assertEqual({row["home"] for row in duplicates}, {"second", "third"})

    def test_standalone_file_read_does_not_use_hq(self):
        self.index()
        env = {"HOME": str(self.home), "PATH": str(self.tmp / "no-executables"),
               "XDG_STATE_HOME": str(self.state)}
        path = str(self.path("CA"))
        for args in (["show", f"file:{path}", "--lines", "1-4"], ["search", "--file", path]):
            with self.subTest(args=args):
                code, objects, stderr = run_cli(args, env, self.tmp)
                self.assertEqual(code, 0, stderr)
                self.assertGreater(len(objects), 1)
                self.assertIsNone(objects[-1]["index"]["rows_outside_roots"])
                self.assertEqual(objects[-1]["index"]["outside_root_paths"], [])

    def test_declared_live_copies_precede_renamed_archives(self):
        personal, work = self.home / "personal", self.home / "work"
        archive, live = personal / "cold", work / "sessions"
        for store in (archive, live):
            store.mkdir(parents=True)
            shutil.copyfile(self.path("XP"), store / self.path("XP").name)
        homes = {
            "claude": {"harness": "claude-code", "profile": "personal", "path": str(personal),
                       "stores": {"live": str(personal / "projects")}},
            "personal": {"harness": "codex", "profile": "personal", "path": str(personal),
                         "stores": {"live": str(personal / "sessions"), "archived": str(archive)}},
            "work": {"harness": "codex", "profile": "work", "path": str(work),
                     "stores": {"live": str(live), "archived": str(work / "old")}},
            "agy": {"harness": "agy", "profile": "personal", "path": str(personal),
                    "stores": {"live": str(personal / "brain")}},
            "pi": {"harness": "pi", "profile": "personal", "path": str(personal),
                   "stores": {"live": str(personal / "pi-sessions")}},
        }
        env = {"HOME": str(self.home), "PATH": registry_command(self.tmp, homes)}
        code, objects, stderr = run_cli(["search", "--all-time", "--copies", "--harness", "codex"],
                                        env, self.tmp)
        self.assertEqual(code, 0, stderr)
        records = [row for row in objects if row["type"] == "record"]
        self.assertEqual({row["store"] for row in records if row.get("copy") == "duplicate_file"},
                         {"archived"})


    def test_state_dir_agrees_with_obs(self):
        from obs import state
        cases = [("/given/state", {"HOME": "/h", "XDG_STATE_HOME": "/x"}),
                 (None, {"HOME": "/h", "XDG_STATE_HOME": "/x"}),
                 (None, {"HOME": "/h"}),
                 (None, {"HOME": "/h", "XDG_STATE_HOME": ""})]
        for given, env in cases:
            with self.subTest(given=given, env=env):
                args = argparse.Namespace(state_dir=Path(given) if given else None)
                with mock.patch.dict(os.environ, env, clear=True):
                    expected = state.state_dir(args)
                self.assertEqual(sp.state_dir(given, env), expected)
        env = {"HOME": "/h", "XDG_STATE_HOME": "relative/state"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError):
                state.state_dir(argparse.Namespace(state_dir=None))
        with self.assertRaises(sp.StateDirError):
            sp.state_dir(None, env)

    def test_index_absent_stale_schema_and_coverage(self):
        absent = self.no_index()
        self.assertEqual(absent.state, "absent")
        self.assertTrue(absent.reason)
        self.assertEqual((absent.files, absent.sessions, absent.schema), ({}, [], None))

        used = self.index()
        self.assertEqual((used.state, used.schema), ("used", db.CURRENT_SCHEMA))
        self.assertIsNotNone(used.last_complete_run_ms)
        self.assertEqual(len(used.files), 9)
        self.assertIn(str(self.path("CA")), used.files)
        self.assertTrue(any(s["session_id"] == f"agent-{AG_ID}" and s["parent_session"] == CA_ID
                            for s in used.sessions))
        self.assertEqual(used.files[str(self.path("XC"))]["thread_id"],
                         "01900000-0000-7000-8000-0000000000c1")

        # Distinct stamps per file, so each root's minimum is its own.
        self.write_index("UPDATE files SET indexed_at_ms = 1000 * file_id")
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        rows = conn.execute("SELECT path, indexed_at_ms FROM files").fetchall()
        conn.close()
        facts = self.facts()
        for root in self.roots:
            stamps = [at for path, at in rows if Path(path).is_relative_to(root.path)]
            self.assertEqual(facts.coverage_start[root.path], min(stamps) if stamps else None,
                             root)
        self.assertIsNone(facts.coverage_start[self.roots[-1].path])

        self.write_index("UPDATE index_runs SET finished_ms = ?", self.now - 3 * HOUR_MS)
        stale = self.facts()
        self.assertEqual(stale.state, "stale")
        self.assertTrue(stale.reason)
        self.assertEqual(len(stale.files), 9)  # stale still loads the facts

        self.write_index("PRAGMA user_version = 14")
        old = self.facts()
        self.assertEqual((old.state, old.schema, old.files), ("unsupported_schema", 14, {}))
        self.assertTrue(old.reason)

        broken = self.tmp / "broken" / "obs"
        broken.mkdir(parents=True)
        (broken / "index.sqlite").write_bytes(b"not a database" * 100)
        bad = sp.read_index(broken, self.now, self.roots, [])
        self.assertEqual((bad.state, bad.files), ("unreadable", {}))
        self.assertTrue(bad.reason)

    def test_index_task_rows(self):
        self.index()
        self.write_index(
            "INSERT INTO task_commands (file_id, harness, session_id, call_id, seq, at_ms, verb, "
            "task_id, status) VALUES (1, 'claude-code', 's', 'c', 0, 5, 'start', 'zz-000021', 'ok')")
        facts = sp.read_index(self.state / "obs", self.now, self.roots, ["zz-000021", "zz-000022"])
        self.assertEqual([r["verb"] for r in facts.task_rows["zz-000021"]], ["start"])
        self.assertEqual(facts.task_rows["zz-000022"], [])

    def test_candidates_claude_session_and_children(self):
        for facts in (self.no_index(), self.index()):
            with self.subTest(index=facts.state):
                self.assertEqual(self.shapes(sp.candidates(CA_ID, self.roots, facts)), [
                    ("child", relpath("AG"), "readable"), ("own", relpath("CA"), "readable")])
                for given in (f"agent-{AG_ID}", AG_ID):
                    found = sp.candidates(given, self.roots, facts)
                    self.assertEqual(self.shapes(found), [("own", relpath("AG"), "readable")])
                    self.assertEqual(found[0].identity, f"agent-{AG_ID}")
        own = sp.candidates(CA_ID, self.roots, self.facts())[0]
        self.assertEqual((own.relation, own.place.home, own.place.profile, own.place.store),
                         ("own", "claude", "personal", "live"))
        self.assertEqual(ref(own.place, 1), ref_of("CA:1"))
        self.assertIsNotNone(own.file_id)

    def test_candidates_by_index_parent_alone(self):
        """A child whose file is gone is still listed through the index's parent_session."""
        facts = self.index()
        self.path("AG").unlink()
        found = sp.candidates(CA_ID, self.roots, facts)
        self.assertEqual(self.shapes(found), [("child", relpath("AG"), "missing"),
                                              ("own", relpath("CA"), "readable")])

    def test_candidates_codex_child_through_index(self):
        facts = self.index()
        found = sp.candidates(XP_ID, self.roots, facts)
        self.assertEqual(self.shapes(found), [("child", relpath("XC"), "readable"),
                                              ("own", relpath("XP"), "readable")])
        self.assertEqual([c.relation for c in found], ["own", "child"])
        self.assertEqual(found[0].identity_basis, "session_meta")
        bare = sp.candidates(XP_ID, self.roots, self.no_index())
        self.assertEqual(self.shapes(bare), [("own", relpath("XP"), "readable")])
        self.assertEqual(bare[0].identity_basis, "session_meta")

    def rollout(self, name, records):
        path = self.home / ".codex" / "sessions" / "2026" / "10" / "09" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    def test_mismatch_is_listed_with_its_own_identity(self):
        """A rollout named for XP that records XW's thread is a `mismatch`, never dropped."""
        xw = [json.loads(line) for line in self.path("XW").read_text().splitlines()]
        odd = self.rollout(f"rollout-2026-10-09T00-00-00-{XP_ID}.jsonl", xw)
        rel = odd.relative_to(self.home / ".codex").as_posix()
        for facts in (self.no_index(), self.index()):
            with self.subTest(index=facts.state):
                found = sp.candidates(XP_ID, self.roots, facts)
                last = found[-1]
                self.assertEqual((last.relation, last.place.relpath, last.identity,
                                  last.identity_basis, last.state),
                                 ("mismatch", rel, XW_ID, "session_meta", "readable"))
                self.assertEqual(found[0].relation, "own")
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        odd.chmod(0)
        self.addCleanup(odd.chmod, 0o644)
        last = sp.candidates(XP_ID, self.roots, self.facts())[-1]
        self.assertEqual((last.relation, last.identity, last.identity_basis, last.state),
                         ("mismatch", XW_ID, "index", "unreadable"))

    def test_inherited_rows_of_a_fork(self):
        """A fork whose first session_meta is its own thread (parent not named) and whose
        later session_meta is XP's holds XP's rows: `inherited`, ranked after `child`."""
        meta = json.loads(self.path("XP").read_text().splitlines()[0])
        fork_id = "01900000-0000-7000-8000-0000000000a9"
        first = json.loads(json.dumps(meta))
        first["payload"].update(id=fork_id, session_id=fork_id, forked_from_id=XP_ID)
        fork = self.rollout(f"rollout-2026-10-09T01-00-00-{fork_id}.jsonl", [first, meta])
        facts = self.index()
        found = sp.candidates(XP_ID, self.roots, facts)
        self.assertEqual([(c.relation, c.place.path) for c in found], [
            ("own", self.path("XP")), ("child", self.path("XC")), ("inherited", fork)])
        self.assertEqual(found[-1].identity, fork_id)

    def test_continuation_segment_is_found_with_its_base_file(self):
        """Codex 0.165+ continues XP's thread in `rollout-<ts>-<XP>_<segment>.jsonl`, whose
        session_meta records XP: an `own` file beside XP's base, with or without an index,
        and named for XP by its first UUID when it cannot be read."""
        meta = json.loads(self.path("XP").read_text().splitlines()[0])
        later = {"timestamp": "2026-10-09T02:00:00.000Z", "type": "event_msg",
                 "payload": {"type": "task_started"}}
        segment = "01900000-0000-7000-8000-0000000000a7"
        continuation = self.rollout(f"rollout-2026-10-09T02-00-00-{XP_ID}_{segment}.jsonl",
                                    [meta, later])
        for facts in (self.no_index(), self.index()):
            with self.subTest(index=facts.state):
                found = sp.candidates(XP_ID, self.roots, facts)
                own = [(c.place.path, c.identity, c.identity_basis, c.state)
                       for c in found if c.relation == "own"]
                self.assertEqual(own, [
                    (self.path("XP"), XP_ID, "session_meta", "readable"),
                    (continuation, XP_ID, "session_meta", "readable")])
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        continuation.chmod(0)
        self.addCleanup(continuation.chmod, 0o644)
        unread = [c for c in sp.candidates(XP_ID, self.roots, self.no_index())
                  if c.place.path == continuation]
        self.assertEqual([(c.relation, c.identity, c.identity_basis, c.state) for c in unread],
                         [("own", XP_ID, "file_name", "unreadable")])

    def test_index_rows_outside_roots_are_counted_not_placed(self):
        self.index()
        self.write_index("UPDATE files SET path = '/elsewhere/projects/-w-x/gone.jsonl' "
                         "WHERE path = ?", str(self.path("CW")))
        facts = self.facts()
        self.assertEqual((facts.rows_outside_roots, facts.outside_root_paths),
                         (1, ["/elsewhere/projects/-w-x/gone.jsonl"]))
        self.assertNotIn("/elsewhere/projects/-w-x/gone.jsonl",
                         [str(c.place.path) for c in sp.candidates(CW_ID, self.roots, facts)])
        self.assertEqual(self.no_index().rows_outside_roots, 0)

    def test_rows_of_a_harness_the_reader_has_no_roots_for_are_not_a_mismatch(self):
        """The index holds harnesses the reader does not read; their rows say nothing
        about the reader's own roots."""
        self.index()
        self.write_index("INSERT INTO files (harness, path, inode, size, mtime_ms, indexed_at_ms) "
                         "VALUES ('agy', '/elsewhere/brain/c1/transcript_full.jsonl', 1, 0, 0, 1)")
        facts = self.facts()
        self.assertEqual((facts.rows_outside_roots, facts.outside_root_paths), (0, []))
        self.assertNotIn('/elsewhere/brain/c1/transcript_full.jsonl', facts.files)
        self.write_index("UPDATE files SET path = '/elsewhere/projects/-w-x/gone.jsonl' "
                         "WHERE path = ?", str(self.path("CW")))
        self.assertEqual(self.facts().rows_outside_roots, 1)

    def test_codex_fork_rows_under_another_id(self):
        """XK holds a later session_meta for f9: the index keeps rows under f9 for XK's file,
        and XK is f9's child by its first session_meta's parent."""
        home = materialize("turns", self.tmp)
        roots = sp.roots({"HOME": str(home), "PATH": hq_path()})
        build_index(self, home, self.tmp / "turns-state", self.now)
        facts = sp.read_index(self.tmp / "turns-state" / "obs", self.now, roots, [])
        found = sp.candidates("01900000-0000-7000-8000-0000000000f9", roots, facts)
        self.assertEqual([(c.relation, c.identity) for c in found],
                         [("child", "01900000-0000-7000-8000-0000000000f2")])

    def test_missing_with_alternate(self):
        archived = self.home / ".codex" / "archived_sessions" / self.path("XP").name
        shutil.copy2(self.path("XP"), archived)
        facts = self.index()
        self.path("XP").unlink()
        found = sp.candidates(XP_ID, self.roots, facts)
        own = [c for c in found if c.relation == "own"]
        self.assertEqual(sorted((c.place.store, c.place.relpath, c.state) for c in own), [
            ("archived", f"archived_sessions/{archived.name}", "readable"),
            ("live", relpath("XP"), "missing")])
        missing = next(c for c in own if c.state == "missing")
        self.assertIsNone(missing.read_path)
        self.assertIsNone(missing.missing_since_ms)  # gone before the index marked it

    def replay(self, archive, root):
        scratch, env, _log = tasks_stubs.scratch(self, {"zz": "/w/alpha"})
        env["HOME"] = str(self.home)
        install_stubs(scratch / "bin")
        env["TASK_FIXTURE"] = str(write_task_fixture(scratch / "tasks.json"))
        env["TASK_LOG"] = str(scratch / "tasks.log")
        pipeline.run(self.state / "obs", env, ["claude-code", "codex"], None, False, self.now + 1,
                   replay=[(archive, root)], declarations=DECLARATIONS)

    def test_replayed_copy_and_unreadable_copy(self):
        self.index()
        root = self.home / ".claude-work" / "projects"
        archive = self.tmp / "archive" / "claude-work"
        copy = archive / self.path("CW").relative_to(root)
        copy.parent.mkdir(parents=True)
        shutil.copy2(self.path("CW"), copy)
        self.path("CW").unlink()
        self.replay(archive, root)

        (found,) = sp.candidates(CW_ID, self.roots, self.facts())
        self.assertEqual((found.relation, found.state, found.place.store),
                         ("own", "readable", "replayed"))
        self.assertEqual(found.read_path, copy.resolve())
        self.assertEqual(found.place.path, copy.resolve())
        self.assertEqual(ref(found.place, 3), ref_of("CW:3"))  # refs keep the logical path
        self.assertIsNotNone(found.missing_since_ms)

        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        copy.chmod(0)
        self.addCleanup(copy.chmod, 0o644)
        (found,) = sp.candidates(CW_ID, self.roots, self.facts())
        self.assertEqual((found.state, found.place.store), ("missing", "live"))
        self.assertEqual(found.read_path, copy.resolve())
        self.assertEqual(found.place.path, self.path("CW"))

    def test_symlink_is_alias(self):
        link = self.home / ".claude-work" / "projects" / "-w-link" / self.path("CW").name
        link.parent.mkdir()
        link.symlink_to(self.path("CW"))
        for facts in (self.no_index(), self.index()):
            found = sp.candidates(CW_ID, self.roots, facts)
            self.assertEqual(self.shapes(found), [
                ("alias", "projects/-w-link/" + link.name, "readable"),
                ("own", relpath("CW"), "readable")])
            alias = next(c for c in found if c.relation == "alias")
            self.assertEqual(alias.target, self.path("CW"))
            self.assertIsNone(alias.read_path)
        self.path("CW").unlink()
        alias = next(c for c in sp.candidates(CW_ID, self.roots, self.no_index())
                     if c.relation == "alias")
        self.assertEqual(alias.state, "missing")  # dangling

    def test_unreadable_candidate(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        self.path("CW").chmod(0)
        self.addCleanup(self.path("CW").chmod, 0o644)
        (found,) = sp.candidates(CW_ID, self.roots, self.no_index())
        self.assertEqual(found.state, "unreadable")

    def test_vanished_file_is_found_in_archive_or_reported(self):
        listing = sp.list_files(self.roots, None)
        xa = self.path("XA")
        self.assertIn(xa, listing.files)
        moved = self.home / ".codex" / "sessions" / "2026" / "09" / "20" / xa.name
        moved.parent.mkdir(parents=True)
        xa.rename(moved)
        self.assertEqual(sp.open_listed(xa, self.roots), (moved, moved.stat().st_size))
        # And back: sessions/ to archived_sessions/.
        xp = self.path("XP")
        back = self.home / ".codex" / "archived_sessions" / xp.name
        xp.rename(back)
        self.assertEqual(sp.open_listed(xp, self.roots), (back, back.stat().st_size))
        cw = self.path("CW")
        self.assertEqual(sp.open_listed(cw, self.roots), (cw, cw.stat().st_size))
        cw.unlink()
        self.assertIsNone(sp.open_listed(cw, self.roots))
        self.path("XW").unlink()  # its home's archived root is absent
        self.assertIsNone(sp.open_listed(self.path("XW"), self.roots))

    def test_changed_prefix(self):
        facts = self.index()
        cw = self.path("CW")
        row = facts.files[str(cw)]
        self.assertTrue(row["span_stable"])
        self.assertFalse(sp.changed(cw, row))
        with cw.open("ab") as handle:  # an append leaves the indexed span alone
            handle.write(b'{"type":"x"}\n')
        self.assertFalse(sp.changed(cw, row))
        data = bytearray(cw.read_bytes())
        first = data.index(b"\n")
        data[first - 2] = ord("X") if data[first - 2] != ord("X") else ord("Y")
        cw.write_bytes(bytes(data))  # CW:1 rewritten in place, same length
        self.assertTrue(sp.changed(cw, row))
        self.assertFalse(sp.changed(cw, {**row, "span_stable": 0}))
        cw.write_bytes(b"")
        self.assertTrue(sp.changed(cw, row))  # the indexed span is gone


if __name__ == "__main__":
    unittest.main()
