"""Deferred reader findings: consistent output, late I/O failures and repeated work."""
import json
from pathlib import Path
import time
import unittest
from unittest import mock

from obs.decoder import Client
from support.session_logs_harness import OBS
from obs.session_logs import cli
from obs.session_logs import _place as sp
from obs.session_logs import _query as sq
from obs.session_logs import _read as sr
from obs.session_logs import _show as sw
from support.session_logs_harness import FIXTURES, PATHS, ref_of, run_cli
from session_logs import test_search as search_tests
from session_logs import test_show as show_tests


class SearchFollowups(search_tests.SearchTest):
    def test_sessions_coverage_uses_the_show_container(self):
        objects, cov = self.found(["--session", search_tests.CA_ID, "--sessions"],
                                  self.env(self.home("home")))
        self.assertTrue(objects)
        self.assertIsInstance(cov["sessions"], dict)
        self.assertEqual(cov["sessions"]["count"], 1)
        self.assertEqual(cov["sessions"]["items"][0]["id"], search_tests.CA_ID)

    def test_sessions_outcome_checks_beyond_the_coverage_sample(self):
        home = self.home("home")
        self.index(home)
        self.write_index("UPDATE files SET indexed_at_ms = 1")
        with Client(self.env(home), OBS, harnesses=('claude-code', 'codex')) as client:
            run = sq._Run(sq.Query(pattern="absent", session=[search_tests.CA_ID]),
                          self.env(home), search_tests.now_ms(), client)
            list(run.objects(None))
        run.sessions = [{"id": str(n), "own": 1, "files": []} for n in range(20)] + [
            {"id": "missing", "own": 0, "files": []}]
        cov = run.coverage()
        self.assertEqual(cov["sessions"]["count"], 21)
        self.assertEqual(len(cov["sessions"]["items"]), 20)
        self.assertEqual(cov["outcome_basis"], "no_candidate")

    def test_explicit_session_has_no_index_currency(self):
        objects, _cov = self.found(["--file", str(FIXTURES / PATHS["CA"]), "--sessions"],
                                   self.env(self.home("home")))
        self.assertIsNone(objects[0]["index"]["current"])

    def test_harness_stamps_are_usage_errors_for_both_verbs(self):
        env = self.env(self.home("home"))
        for stamp in (f"claude-code:{search_tests.CA_ID}", f"codex:{search_tests.XE_ID}"):
            for args in (["show", stamp], ["search", "--session", stamp]):
                with self.subTest(args=args):
                    rc, out, err = run_cli(args, env, self.tmp, raw=True)
                    self.assertEqual((rc, out), (2, ""))
                    self.assertIn("session id", err)

    def test_pretty_names_collapsed_copy_matches(self):
        home = self.home("home")
        path = home / ".claude/projects/p/blob.jsonl"
        path.parent.mkdir()
        blob = {"type": "api-request-blob", "sessionId": "blob", "message": {
            "role": "system", "content": "unique hidden phrase"}}
        path.write_text(json.dumps(blob) + "\n")
        rc, out, err = run_cli(["search", "unique hidden phrase", "--file", str(path),
                                "--pretty"], self.env(home), self.tmp, raw=True)
        self.assertEqual(rc, 0, err)
        self.assertIn("1 collapsed copy matches", " ".join(out.split()))

    def test_repeated_blob_text_is_matched_once_but_every_match_is_counted(self):
        home = self.home("home")
        path = self.tmp / "blobs.jsonl"
        blob = {"type": "api-request-blob", "sessionId": "blob", "message": {
            "role": "system", "content": "unique hidden phrase"}}
        path.write_text((json.dumps(blob) + "\n") * 40)
        real = sq.matcher
        tested = []

        def counting(*args):
            matches = real(*args)

            def match(text):
                tested.append(text)
                return matches(text)
            return match

        with mock.patch.object(sq, "matcher", counting):
            cov = self.in_process(["hidden phrase", "--file", str(path)], self.env(home),
                                  search_tests.now_ms())[-1]
        self.assertEqual(cov["matches"]["collapsed_copies"], 40)
        self.assertEqual(cov["outcome_basis"], "collapsed_copy_match")
        self.assertEqual(tested.count("unique hidden phrase"), 1)

    def test_late_search_reopens_are_counted_as_vanished_or_unreadable(self):
        home = self.home("home")
        self.index(home)
        env = self.env(home)
        for operation, options in (("changed", []), ("raw_lines", ["--raw"])):
            for error, field in ((FileNotFoundError("gone"), "vanished"),
                                 (PermissionError("denied"), "unreadable")):
                with self.subTest(operation=operation, field=field):
                    # Store lookup avoids checking indexed hashes until after the read.
                    owner = sp if operation == "changed" else sq
                    with mock.patch.object(owner, operation, side_effect=error):
                        objects = self.in_process(["--home", "claude", "--all-time", *options],
                                                  env, search_tests.now_ms())
                    self.assertEqual(objects[-1]["type"], "coverage")
                    self.assertGreater(objects[-1]["files"][field]["count"], 0)


class ShowFollowups(show_tests.ShowTest):
    def test_explicit_session_has_no_index_currency(self):
        objects, _cov = self.show(["--file", str(FIXTURES / PATHS["CA"])],
                                  self.env(self.home("home")))
        self.assertIsNone(objects[0]["index"]["current"])

    def test_child_only_lookup_names_the_missing_own_candidate(self):
        home = self.home("home")
        self.index(home)
        (home / search_tests.under_home("CA")).unlink()
        self.write_no_own_row()
        objects, cov = self.show([search_tests.CA_ID], self.env(home))
        self.assertTrue(objects)
        self.assertEqual(cov["outcome_basis"], "no_own_candidate")

    def write_no_own_row(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.state / "obs/index.sqlite")) as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (search_tests.CA_ID,))
            conn.execute("DELETE FROM files WHERE path LIKE ?", (f"%/{search_tests.CA_ID}.jsonl",))
            conn.commit()

    def test_late_show_raw_and_record_reopens_do_not_abort_the_stream(self):
        home = self.home("home")
        env = self.env(home)
        for operation, target, opts in (
                ("raw_lines", search_tests.CA_ID, sw.ShowOptions(view="turn", raw=True)),
                ("physical_lines", ref_of("CA:4#0"), sw.ShowOptions()),
                ("raw_lines", search_tests.AG_SESSION, sw.ShowOptions(links=True, raw=True))):
            with self.subTest(operation=operation, target=target):
                with mock.patch.object(sw, operation, side_effect=FileNotFoundError("gone")):
                    objects = list(sw.show(target, opts, env, int(time.time() * 1000)))
                self.assertEqual(objects[-1]["type"], "coverage")
                self.assertGreater(objects[-1]["files"]["vanished"]["count"], 0)

    def test_link_lookups_share_the_subagent_listing(self):
        home = self.home("home")
        sub = home / ".claude/projects/-w-alpha" / search_tests.CA_ID / "subagents"
        for n in range(20):
            (sub / f"agent-extra{n}.jsonl").write_text('{}\n')
        from obs import decoder
        real = decoder.discover
        walks = []

        def discover(*args, **kwargs):
            walks.append(1)
            return real(*args, **kwargs)

        with mock.patch.object(decoder, "discover", discover):
            objects = list(sw.show(search_tests.CA_ID, sw.ShowOptions(links=True), self.env(home),
                                   int(time.time() * 1000)))
        self.assertEqual(len([o for o in objects if o.get("relation") == "child"]), 21)
        self.assertEqual(len(walks), 1)  # all lookups share the run's normalized listing


class CandidateRaces(search_tests.SearchTest):
    def test_candidate_peek_and_hash_races_are_reported(self):
        home = self.home("home")
        self.index(home)
        roots = sp.roots(self.env(home))
        facts = sp.read_index(self.state / "obs", search_tests.now_ms(), roots, [])
        for operation in ("_peek_identity", "changed"):
            for error, state in ((FileNotFoundError("gone"), "vanished"),
                                 (PermissionError("denied"), "unreadable")):
                with self.subTest(operation=operation, state=state):
                    with mock.patch.object(sp, operation, side_effect=error):
                        found = sp.candidates("01900000-0000-7000-8000-0000000000a1", roots, facts)
                    own = [c for c in found if c.relation == "own"]
                    self.assertEqual(len(own), 1)
                    self.assertEqual(own[0].state, state)
