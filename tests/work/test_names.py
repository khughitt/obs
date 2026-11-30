import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.index import db
from obs.work import names
from support.tasks_stubs import scratch


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


class ResolveTests(unittest.TestCase):
    def test_one_call_per_batch_and_none_for_empty_input(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        results, warnings = names.resolve(["demo", "demo-000001", "/d/demo/x", "zz"], env)
        self.assertEqual(results["demo-000001"]["status"], "resolved")
        self.assertEqual(results["/d/demo/x"]["prefix"], "demo")
        self.assertEqual(results["zz"]["status"], "unregistered")
        self.assertEqual((warnings, len(calls(log))), ([], 1))
        self.assertEqual(names.resolve([], env), ({}, []))
        self.assertEqual(len(calls(log)), 1)

    def test_failure_raises_with_stderr(self):
        def run(*a, **k):
            return subprocess.CompletedProcess(a[0], 1, "", "registry malformed")
        with self.assertRaisesRegex(names.NamesError, "registry malformed"):
            names.resolve(["x"], {}, run=run)

    def test_count_mismatch_and_bad_json_raise(self):
        def short(*a, **k):
            return subprocess.CompletedProcess(a[0], 0, json.dumps({"results": [], "warnings": []}), "")
        def junk(*a, **k):
            return subprocess.CompletedProcess(a[0], 0, "not json", "")
        for run in (short, junk):
            with self.assertRaises(names.NamesError):
                names.resolve(["x"], {}, run=run)

    def test_warnings_are_reported_not_fatal(self):  # Review Focus 4
        def run(*a, **k):
            body = {"results": [{"input": "x", "kind": "prefix", "status": "unregistered", "prefix": "x"}],
                    "warnings": ["storage link dangles"]}
            return subprocess.CompletedProcess(a[0], 0, json.dumps(body), "note on stderr")
        results, warnings = names.resolve(["x"], {}, run=run)
        self.assertEqual((results["x"]["status"], warnings),
                         ("unregistered", ["storage link dangles", "note on stderr"]))


class CanonicalIdTests(unittest.TestCase):
    def test_resolves_each_call_and_refuses_non_ids_or_process_failure(self):
        answers = [
            {"input": "old-000001", "kind": "id", "status": "resolved", "id": "demo-000001", "prefix": "demo", "root": "/d"},
            {"input": "old-000001", "kind": "id", "status": "resolved", "id": "next-000001", "prefix": "next", "root": "/n"},
            {"input": "old-000001", "kind": "id", "status": "unregistered"},
            {"input": "old-000001", "kind": "invalid", "status": "invalid"},
            {"input": "old-000001", "kind": "prefix", "status": "resolved", "prefix": "demo", "root": "/d"},
        ]
        def run(argv, **kwargs):
            self.assertEqual(kwargs["env"], {"HOME": "/isolated"})
            answer = answers.pop(0)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [answer], "warnings": []}), "")
        env = {"HOME": "/isolated"}
        self.assertEqual(names.canonical_id("old-000001", env, run=run), "demo-000001")
        self.assertEqual(names.canonical_id("old-000001", env, run=run), "next-000001")
        for _ in range(3):
            with self.assertRaises(ValueError):
                names.canonical_id("old-000001", env, run=run)
        with self.assertRaises(names.NamesError):
            names.canonical_id("old-000001", env, run=lambda argv, **kw:
                subprocess.CompletedProcess(argv, 1, "", "resolver-boom"))


class LookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)

    def test_cold_lookup_calls_once_warm_lookup_never(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        stats = names.Stats()
        found = names.lookup(self.conn, {"demo", "/d/demo/a"}, env, stats)
        self.assertEqual(found["/d/demo/a"]["prefix"], "demo")
        self.assertEqual((stats.resolved_now, stats.cached, len(calls(log))), (2, 0, 1))
        names.lookup(self.conn, {"demo", "/d/demo/a"}, env, stats)
        self.assertEqual((stats.resolved_now, stats.cached, len(calls(log))), (2, 2, 1))

    def test_a_registry_change_re_asks(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        names.lookup(self.conn, {"/d/demo/a"}, env, names.Stats())
        (root / "cfg" / "tasks" / "projects.toml").write_text('[projects]\nother = "/d/demo"\n')
        stats = names.Stats()
        found = names.lookup(self.conn, {"/d/demo/a"}, env, stats)
        self.assertEqual((found["/d/demo/a"]["prefix"], stats.resolved_now), ("other", 1))

    def test_inside_a_transaction_the_cache_joins_it(self):
        root, env, _ = scratch(self, {"demo": "/d/demo"})
        self.conn.execute("BEGIN IMMEDIATE")
        names.lookup(self.conn, {"demo"}, env, names.Stats())    # must not BEGIN again
        self.conn.execute("ROLLBACK")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)
        names.lookup(self.conn, {"demo"}, env, names.Stats())
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 1)

    def test_warnings_accumulate_across_batches(self):
        def run(argv, **kwargs):
            line = kwargs["input"].split()[0]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                {"input": line, "kind": "prefix", "status": "unregistered", "prefix": line}],
                "warnings": [f"w-{line}"]}), "")
        stats = names.Stats()
        names.lookup(self.conn, {"aa"}, {}, stats, run=run)
        names.lookup(self.conn, {"bb"}, {}, stats, run=run)
        self.assertEqual(stats.as_dict()["warning_samples"], ["w-aa", "w-bb"])

    def test_a_storage_retarget_changes_the_fingerprint(self):
        root, env, _ = scratch(self, {})
        checkout = root / "c"
        checkout.mkdir()
        (root / "cfg" / "tasks" / "projects.toml").write_text(f'[projects]\nc = "{checkout}"\n')
        (checkout / ".worktrees").symlink_to(root / "s1")
        first = names.fingerprint(env)
        (checkout / ".worktrees").unlink()
        (checkout / ".worktrees").symlink_to(root / "s2")
        self.assertNotEqual(first, names.fingerprint(env))

    def test_store_false_reads_the_cache_but_writes_nothing(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        names.lookup(self.conn, {"demo"}, env, names.Stats(), store=False)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)

    def test_canonical_ids_map_prefix_answers_keep_unresolved_and_use_cache(self):
        def run(argv, **kwargs):
            results = [{"input": "old", "kind": "prefix", "status": "resolved",
                        "prefix": "new", "root": "/d/new"},
                       {"input": "gone", "kind": "prefix", "status": "unregistered"},
                       {"input": "many", "kind": "prefix", "status": "ambiguous"},
                       {"input": "bad", "kind": "invalid", "status": "invalid"}]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": results, "warnings": []}), "")
        ids = {"old-000001", "old-000002", "gone-000003", "many-000004", "bad-000005"}
        expected = {"old-000001": "new-000001", "old-000002": "new-000002",
                    "gone-000003": "gone-000003", "many-000004": "many-000004", "bad-000005": "bad-000005"}
        stats = names.Stats()
        self.assertEqual(names.canonical_ids(self.conn, ids, {}, stats, run=run), expected)
        self.assertFalse(self.conn.in_transaction)
        self.conn.execute("PRAGMA query_only = ON")
        self.assertEqual(names.canonical_ids(self.conn, ids | {"new-000006"}, {}, stats, run=lambda argv, **kwargs:
            subprocess.CompletedProcess(argv, 0, json.dumps({"results": [{"input": "new", "kind": "prefix",
                "status": "resolved", "prefix": "new", "root": "/d/new"}], "warnings": []}), ""),
            store=False), {**expected, "new-000006": "new-000006"})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 4)
        self.assertEqual(stats.as_dict(), {"resolved_now": 5, "cached": 4, "unregistered": 2,
                                         "ambiguous": 2, "warnings": 0, "warning_samples": []})


class EnvelopeTests(unittest.TestCase):
    def test_malformed_success_raises_names_error(self):
        result = {"input": "aa", "kind": "prefix", "status": "unregistered", "prefix": "aa"}
        bodies = [None, [], {}, {"results": None, "warnings": []},
                  {"results": {}, "warnings": []},
                  {"results": [None], "warnings": []},
                  {"results": [{}], "warnings": []},
                  {"results": [{**result, "input": "bb"}], "warnings": []},
                  {"results": [{**result, "input": []}], "warnings": []},
                  {"results": [result], "warnings": "oops"},
                  {"results": [result], "warnings": [None]},
                  {"results": [{**result, "status": "unknown"}], "warnings": []},
                  {"results": [{"input": "aa"}], "warnings": []},
                  {"results": [{**result, "status": "resolved"}], "warnings": []},
                  {"results": [{**result, "status": "resolved", "root": "/d/aa", "prefix": None}], "warnings": []}]
        for body in bodies:
            with self.subTest(body=body):
                def run(argv, **kwargs):
                    return subprocess.CompletedProcess(argv, 0, json.dumps(body), "resolver detail")
                with self.assertRaisesRegex(names.NamesError, "resolver detail"):
                    names.resolve(["aa"], {}, run=run)

    def test_duplicate_results_rejected_even_when_count_matches(self):
        def run(argv, **kwargs):
            item = {"input": "aa", "kind": "prefix", "status": "unregistered", "prefix": "aa"}
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [item, item], "warnings": []}), "")
        with self.assertRaises(names.NamesError):
            names.resolve(["aa", "bb"], {}, run=run)

    def test_process_errors_are_names_errors(self):
        for error in (FileNotFoundError("missing tasks"), subprocess.TimeoutExpired("tasks", 600)):
            with self.subTest(error=error):
                def run(*args, **kwargs):
                    raise error
                with self.assertRaises(names.NamesError):
                    names.resolve(["aa"], {}, run=run)


class StatsTests(unittest.TestCase):
    setUp = LookupTests.setUp
    def test_status_counts_include_warm_answers_and_warning_limit(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                {"input": "aa", "kind": "prefix", "status": "unregistered", "prefix": "aa"},
                {"input": "bb", "kind": "prefix", "status": "ambiguous", "prefix": "bb"}],
                "warnings": [str(i) for i in range(7)]}), "")
        stats = names.Stats()
        names.lookup(self.conn, {"aa", "bb"}, {}, stats, run=run)
        names.lookup(self.conn, {"aa", "bb"}, {}, stats, run=run)
        self.assertEqual(stats.as_dict(), {"resolved_now": 2, "cached": 2,
            "unregistered": 2, "ambiguous": 2, "warnings": 7,
            "warning_samples": ["0", "1", "2", "3", "4"]})

    def test_store_false_uses_existing_cache(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        names.lookup(self.conn, {"demo"}, env, names.Stats())
        stats = names.Stats()
        names.lookup(self.conn, {"demo"}, env, stats, store=False)
        self.assertEqual((stats.cached, len(calls(log))), (1, 1))


def ok(prefix, via, location, relpath, worktree=None):
    found = {"kind": "path", "status": "resolved", "prefix": prefix, "root": "/r", "via": via,
             "location": location, "relpath": relpath}
    if worktree:
        found["worktree"] = worktree
    return found


class PlacesTests(unittest.TestCase):
    def test_worktree_from_the_result_field(self):
        p = names.Places({"/s/.worktrees/x/a/b.py": ok("obs", "storage", "/s/.worktrees", "a/b.py", "/s/.worktrees/x")})
        self.assertEqual(p.locate("/s/.worktrees/x/a/b.py"), ("obs", "x", "a/b.py"))

    def test_worktree_from_the_first_worktrees_component(self):
        # Twelve synthetic nested sub-checkout cases.
        p = names.Places({"/d/sci/tool/.worktrees/w/src/e.py": ok("sci", "root", "/d/sci", "tool/.worktrees/w/src/e.py"),
                          "/d/sci/tool": ok("sci", "root", "/d/sci", "tool")})
        self.assertEqual(p.locate("/d/sci/tool/.worktrees/w/src/e.py"), ("sci", "w", "src/e.py"))
        self.assertEqual(p.resolve("/d/sci/tool"), ("sci", "main"))
        self.assertEqual(p.locate("/d/sci/tool"), ("sci", "main", "tool"))

    def test_bare_worktrees_and_checkout_tops_are_not_files(self):
        p = names.Places({"/d/o/.worktrees": ok("o", "root", "/d/o", ".worktrees"),
                          "/d/o": ok("o", "root", "/d/o", ""),
                          "/s/.worktrees": ok("o", "storage", "/s/.worktrees", "")})
        self.assertEqual(p.resolve("/d/o/.worktrees"), ("o", "main"))
        self.assertIsNone(p.locate("/d/o/.worktrees"))
        self.assertIsNone(p.locate("/d/o"))
        self.assertEqual(p.resolve("/s/.worktrees"), ("o", "main"))

    def test_former_locations_place_like_current_ones(self):
        p = names.Places({"/old/x.py": ok("new", "former_root", "/old", "x.py"),
                          "/ws/old/.worktrees/w/y.py": ok("new", "former_storage", "/ws/old/.worktrees", "y.py",
                                                          "/ws/old/.worktrees/w")})
        self.assertEqual(p.locate("/old/x.py"), ("new", "main", "x.py"))
        self.assertEqual(p.locate("/ws/old/.worktrees/w/y.py"), ("new", "w", "y.py"))

    def test_ambiguous_is_unplaced(self):  # Review Focus 2
        p = names.Places({"/x/y": {"kind": "path", "status": "ambiguous", "candidates": []},
                          "/z": {"kind": "path", "status": "unregistered"}})
        self.assertEqual((p.resolve("/x/y"), p.locate("/x/y")), ((None, None), None))
        self.assertEqual(p.resolve("/z"), (None, None))

    def test_an_undeclared_path_raises_and_none_is_no_place(self):
        p = names.Places({})
        with self.assertRaises(KeyError):
            p.resolve("/never/declared")
        self.assertEqual(p.resolve(None), (None, None))

    def test_overlap_takes_the_resolver_answer(self):
        # A former child root beneath a live parent:
        # obs takes whatever tasks resolve answered, never a shallower guess of its own.
        p = names.Places({"/d/sci/.worktrees/beliefs/python": ok("beliefs", "former_root", "/d/sci/.worktrees/beliefs", "python")})
        self.assertEqual(p.resolve("/d/sci/.worktrees/beliefs/python"), ("beliefs", "main"))


class PlaceSessionsTests(unittest.TestCase):
    setUp = LookupTests.setUp

    def session(self, sid, cwd, project=None):
        self.conn.execute("INSERT OR IGNORE INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                          "VALUES (1, 'claude-code', '/f', 1, 1, 1, 1)")
        self.conn.execute(
            "INSERT INTO sessions (file_id, harness, session_id, project, worktree, cwd, subagent, interactive, "
            "human_turns, assistant_msgs, tool_calls, compactions, interruptions, active_seconds, questions, "
            "questions_with_rec, rec_accepted, rec_free_text, tasks_cmds, commits, test_runs, waits) "
            "VALUES (1, 'claude-code', ?, ?, NULL, ?, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '{}', 0, 0, '[]')",
            (sid, project, cwd))

    def test_sessions_take_the_resolver_answer_and_a_warm_run_spawns_nothing(self):
        root, env, log = scratch(self, {"demo": "/d/demo"})
        self.session("a", "/d/demo")
        self.session("b", "/d/demo/.worktrees/w/sub")
        self.session("c", "/elsewhere", project="stale")
        self.session("d", None)
        stats = names.Stats()
        placed = names.place_sessions(self.conn, env, stats)
        got = dict((r[0], r[1:]) for r in self.conn.execute("SELECT session_id, project, worktree FROM sessions"))
        self.assertEqual(got, {"a": ("demo", "main"), "b": ("demo", "w"), "c": (None, None), "d": (None, None)})
        self.assertEqual((placed, stats.resolved_now, len(calls(log))), (3, 3, 1))
        self.assertEqual((names.place_sessions(self.conn, env, stats), len(calls(log))), (0, 1))

    def test_failed_resolution_writes_no_session_or_cache_rows(self):
        root, env, _ = scratch(self, {"demo": "/d/demo"})
        self.session("a", "/d/demo", project="stale")
        def failing(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        with self.assertRaisesRegex(names.NamesError, "boom"):
            names.place_sessions(self.conn, env, names.Stats(), run=failing)
        self.assertEqual(self.conn.execute("SELECT project, worktree FROM sessions").fetchone(), ("stale", None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], 0)


ALIAS = {"old": {"kind": "prefix", "status": "resolved", "prefix": "new", "alias": "old", "root": "/d/new"}}


class CanonicalizeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.env, self.log = scratch(self, {"new": "/d/new"})
        overrides = Path(tmp.name) / "fake.json"
        overrides.write_text(json.dumps(ALIAS))
        self.env["FAKE_RESOLVE"] = str(overrides)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                          "VALUES (1, 'claude-code', '/f', 1, 1, 1, 1)")

    def task(self, task_id, missing=None, parent=None):
        self.conn.execute("INSERT INTO task_records (project, task_id, status, title, parent, child_count, "
                          "indexed_at_ms, missing_since_ms, evidence_version) VALUES (?, ?, 'done', 't', ?, 0, 1, ?, 1)",
                          (task_id.rpartition("-")[0], task_id, parent, missing))

    def event(self, task_id, index_, kind="note", detail=None):
        self.conn.execute("INSERT INTO task_events (task_id, note_index, at_ms, kind, state, session_key, detail, "
                          "evidence_class) VALUES (?, ?, 1, ?, NULL, NULL, ?, 'claimed')", (task_id, index_, kind, detail))

    def run_pass(self):
        return names.canonicalize(self.conn, {"new"}, self.env, names.Stats())

    def test_superseded_rows_go_and_ids_are_rewritten(self):
        self.task("old-000001", missing=5)
        self.event("old-000001", 0)
        self.task("new-000001")
        self.task("new-000002", parent="old-000001")
        self.event("new-000002", 0, "concerns", json.dumps({"concerns": "old-000001", "kind": "defect"}))
        self.conn.execute("INSERT INTO task_commands VALUES (1, 'claude-code', 's', 'c1', 0, 1, 'start', 'old-000001', 'ok')")
        self.conn.execute("INSERT INTO dispatch_prompts (file_id, harness, session_id, call_id, child_session, at_ms, task_ids) "
                          "VALUES (1, 'claude-code', 's', 'c2', 'k', 1, '[\"old-000001\", \"new-000002\"]')")
        self.conn.execute("INSERT INTO tt_source (source_id, path, parser_version, indexed_at_ms) VALUES (1, '/log', 1, 1)")
        self.conn.execute("INSERT INTO tt_runs (source_id, record_offset, at_ms, project, target, seconds, exit_code) "
                          "VALUES (1, 0, 1, 'old', 'test-fast', 1.0, 0)")
        report = self.run_pass()
        self.assertEqual(self.conn.execute("SELECT project FROM tt_runs").fetchone()[0], "new")
        rows = lambda sql: [tuple(r) for r in self.conn.execute(sql)]
        self.assertEqual(rows("SELECT task_id, parent FROM task_records ORDER BY 1"),
                         [("new-000001", None), ("new-000002", "new-000001")])
        self.assertEqual(rows("SELECT task_id FROM task_events WHERE task_id LIKE 'old-%'"), [])
        self.assertEqual(json.loads(rows("SELECT detail FROM task_events WHERE kind = 'concerns'")[0][0])["concerns"], "new-000001")
        self.assertEqual(rows("SELECT task_id FROM task_commands"), [("new-000001",)])
        self.assertEqual(json.loads(rows("SELECT task_ids FROM dispatch_prompts")[0][0]), ["new-000001", "new-000002"])
        self.assertEqual((report["prefixes"], report["superseded_tasks"], report["orphaned_tasks"]),
                         ({"old": "new"}, 1, 0))

    def test_collisions_collapse(self):
        self.task("new-000009")
        self.conn.executemany("INSERT INTO task_mentions VALUES ('new-000009', ?, 'body')",
                              [("old-123456",), ("new-123456",)])
        self.conn.execute("INSERT INTO dispatch_prompts (file_id, harness, session_id, call_id, child_session, at_ms, task_ids) "
                          "VALUES (1, 'claude-code', 's', 'c3', 'k', 1, '[\"new-123456\", \"old-123456\", \"new-000009\"]')")
        self.run_pass()
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT mentioned FROM task_mentions")], [("new-123456",)])
        self.assertEqual(json.loads(self.conn.execute("SELECT task_ids FROM dispatch_prompts").fetchone()[0]),
                         ["new-123456", "new-000009"])

    def test_two_run_orphan_recovery(self):
        self.task("old-000003", missing=5)
        self.event("old-000003", 0)
        report = self.run_pass()
        self.assertEqual(report["orphaned_tasks"], 1)
        self.assertEqual(self.conn.execute("SELECT project FROM task_records WHERE task_id = 'old-000003'").fetchone()[0], "new")
        self.task("new-000003")              # the canonical record arrives on a later run
        report = self.run_pass()
        self.assertEqual((report["superseded_tasks"], report["orphaned_tasks"]), (1, 0))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT task_id FROM task_records")], ["new-000003"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = 'old-000003'").fetchone()[0], 0)

    def test_non_task_prefix_untouched(self):  # Review Focus 1
        self.task("new-000004")
        self.conn.execute("INSERT INTO task_mentions VALUES ('new-000004', 'sha256-abcdef', 'body')")
        report = self.run_pass()
        self.assertEqual(self.conn.execute("SELECT mentioned FROM task_mentions").fetchone()[0], "sha256-abcdef")
        self.assertEqual(report["prefixes"], {})

    def test_nothing_stale_spawns_nothing(self):
        self.task("new-000005")
        self.run_pass()
        self.assertEqual(calls(self.log), [])

    def test_failed_resolution_keeps_every_canonicalization_row_unchanged(self):
        self.task("old-000003", missing=5)
        self.event("old-000003", 0)
        self.conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                          "VALUES ('claude-code', 'old', 'p', '/x', 10, 100, '')")
        before = list(self.conn.iterdump())

        def failing(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "canonicalization unavailable")

        with self.assertRaisesRegex(names.NamesError, "canonicalization unavailable"):
            names.canonicalize(self.conn, {"new"}, self.env, names.Stats(), run=failing)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_a_context_file_under_both_spellings_keeps_the_newest_sweep(self):
        # context_files keys on (harness, project, path, source): a path swept under both
        # spellings collapses into one row, the newest sweep's, in either direction
        # A tie keeps the live row.
        rows = [("old", "/x", 10, 100),                       # alone: just renamed
                ("old", "/newer-alias", 20, 300), ("new", "/newer-alias", 10, 200),
                ("old", "/older-alias", 30, 100), ("new", "/older-alias", 40, 200),
                ("old", "/tie", 50, 100), ("new", "/tie", 60, 100)]
        self.conn.executemany("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                              "VALUES ('claude-code', ?, 'p', ?, ?, ?, '')", rows)
        self.run_pass()
        got = sorted(tuple(r) for r in self.conn.execute("SELECT project, path, bytes, swept_at_ms FROM context_files"))
        self.assertEqual(got, [("new", "/newer-alias", 20, 300), ("new", "/older-alias", 40, 200),
                               ("new", "/tie", 60, 100), ("new", "/x", 10, 100)])
