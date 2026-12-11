from support.harness_metadata import DECLARATIONS
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from obs import decoder
from obs.dashboard import snapshot
from support.dashboard_fixtures import NOW, TZ, costed_fixture, open_fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import snapshot_bench  # noqa: E402


class Schedule(unittest.TestCase):
    def test_warm_rounds_interleave_then_cold_then_one_of_each_other_kind(self):
        self.assertEqual(snapshot_bench.schedule(["a", "b"], 2, 1, True), [
            ("a", "warm"), ("b", "warm"), ("a", "warm"), ("b", "warm"),
            ("a", "cold"), ("b", "cold"), ("a", "profile"), ("b", "profile"),
            ("a", "plans"), ("b", "plans"), ("a", "analyzed"), ("b", "analyzed")])
        self.assertNotIn(("a", "analyzed"), snapshot_bench.schedule(["a"], 1, 0, False))


def run(commit, kind, seconds, share, round=None):
    """A recorded run with `share` of its one second of process wall time spent on CPU."""
    record = {"commit": commit, "kind": kind, "seconds": seconds, "process_seconds": 1.0,
              "cpu_user_seconds": share, "cpu_system_seconds": 0.0}
    return record if round is None else {**record, "round": round}


class Contention(unittest.TestCase):
    """A warm round is flagged when any member's CPU share of its process wall time is
    strictly below 0.75 (obs-ea70a1); only complete unflagged rounds give comparable medians."""

    def test_clean_rounds_keep_every_warm_time(self):
        records = [run("a", "warm", 1.0, 0.97, 0), run("b", "warm", 2.0, 0.96, 0),
                   run("a", "warm", 3.0, 0.98, 1), run("b", "warm", 4.0, 0.95, 1)]
        timing, unflagged = snapshot_bench.contention(records, ["a", "b"])
        self.assertEqual(timing["threshold"], 0.75)
        self.assertEqual((timing["total_rounds"], timing["unflagged_rounds"]), (2, 2))
        self.assertEqual(timing["result"], "compared_on_unflagged_rounds")
        self.assertEqual([r["flagged"] for r in timing["rounds"]], [False, False])
        self.assertEqual(unflagged, {"a": [1.0, 3.0], "b": [2.0, 4.0]})

    def test_one_contended_member_flags_its_whole_round(self):
        records = [run("a", "warm", 1.0, 0.97, 0), run("b", "warm", 2.0, 0.96, 0),
                   run("a", "warm", 3.0, 0.98, 1), run("b", "warm", 9.0, 0.49, 1)]
        timing, unflagged = snapshot_bench.contention(records, ["a", "b"])
        self.assertEqual([r["flagged"] for r in timing["rounds"]], [False, True])
        self.assertEqual(timing["rounds"][1]["cpu_shares"], {"a": 0.98, "b": 0.49})
        self.assertEqual((timing["total_rounds"], timing["unflagged_rounds"]), (2, 1))
        self.assertEqual(unflagged, {"a": [1.0], "b": [2.0]})

    def test_the_threshold_is_strict(self):
        for share, flagged in ((0.75, False), (0.7499, True)):
            with self.subTest(share=share):
                timing, _ = snapshot_bench.contention([run("a", "warm", 1.0, share, 0)], ["a"])
                self.assertEqual(timing["rounds"][0]["flagged"], flagged)

    def test_no_clean_round_is_insufficient_evidence(self):
        records = [run("a", "warm", 1.0, 0.5, 0), run("b", "warm", 2.0, 0.97, 0)]
        timing, unflagged = snapshot_bench.contention(records, ["a", "b"])
        self.assertEqual((timing["total_rounds"], timing["unflagged_rounds"]), (1, 0))
        self.assertEqual(timing["result"], "insufficient_clean_evidence")
        self.assertEqual(unflagged, {"a": [], "b": []})

    def test_an_incomplete_round_is_not_compared(self):
        records = [run("a", "warm", 1.0, 0.97, 0), run("b", "warm", 2.0, 0.97, 0),
                   run("a", "warm", 3.0, 0.97, 1)]
        timing, unflagged = snapshot_bench.contention(records, ["a", "b"])
        self.assertEqual([(r["complete"], r["flagged"]) for r in timing["rounds"]],
                         [(True, False), (False, False)])
        self.assertEqual(timing["unflagged_rounds"], 1)
        self.assertEqual(unflagged, {"a": [1.0], "b": [2.0]})

    def test_only_warm_runs_are_judged(self):
        records = [run("a", "warm", 1.0, 0.97, 0), run("a", "cold", 5.0, 0.2),
                   run("a", "profile", 1.0, 0.1), run("a", "plans", 1.0, 0.1),
                   run("a", "analyzed", 1.0, 0.1)]
        timing, unflagged = snapshot_bench.contention(records, ["a"])
        self.assertEqual(len(timing["rounds"]), 1)
        self.assertEqual(timing["result"], "compared_on_unflagged_rounds")
        self.assertEqual(unflagged, {"a": [1.0]})


STUB_INDEX = "CURRENT_SCHEMA = 7\n"
STUB_DASHBOARD = (
    "def zone(env):\n    return 'UTC'\n"
    "def snapshot(conn, state, now_ms, days, tz, env, label):\n"
    "    return {'sections': {'stub': {'status': 'ok'}}, 'tables': {'rows': [1, 2]},\n"
    "            'window': {'days': days}}\n")


class Layouts(unittest.TestCase):
    """The worker reads archived commits of either era from stub trees, never the real code."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = self.root / "home"
        home.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(home)}
        patcher = patch.dict(os.environ, self.env, clear=True)
        patcher.start(); self.addCleanup(patcher.stop)
        self.state = self.root / "state"
        self.state.mkdir()
        conn = sqlite3.connect(self.state / "index.sqlite")
        conn.execute("PRAGMA user_version = 7")
        conn.close()

    def tree(self, name, era):
        tree = self.root / name
        if era == "flat":
            tree.mkdir()
            (tree / "index.py").write_text(STUB_INDEX)
            (tree / "dashboard.py").write_text(STUB_DASHBOARD)
        else:
            for sub in ("index", "dashboard"):
                (tree / "src/obs" / sub).mkdir(parents=True)
                (tree / "src/obs" / sub / "__init__.py").write_text("")
            (tree / "src/obs/__init__.py").write_text("")
            (tree / "src/obs/index/db.py").write_text(STUB_INDEX)
            (tree / "src/obs/dashboard/snapshot.py").write_text(STUB_DASHBOARD)
        return tree

    def test_layout_detects_each_era(self):
        self.assertEqual(snapshot_bench.layout(self.tree("flat", "flat")), "flat")
        self.assertEqual(snapshot_bench.layout(self.tree("package", "package")), "package")
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(ValueError, "neither src/obs/"):
            snapshot_bench.layout(empty)

    def test_worker_runs_each_era_in_a_child(self):
        for era in ("flat", "package"):
            with self.subTest(era=era):
                result, timing = snapshot_bench.launch(self.tree(era, era), self.state, 1, 3, 0, "time")
                self.assertEqual(result["sha256"], snapshot_bench.tables_hash({"rows": [1, 2]}))
                self.assertEqual(set(timing), {"process_seconds", "cpu_user_seconds",
                                               "cpu_system_seconds"})
                # The child's own interpreter startup is CPU time inside its process wall time.
                self.assertGreater(timing["cpu_user_seconds"] + timing["cpu_system_seconds"], 0)
                self.assertGreater(timing["process_seconds"], 0)
                self.assertEqual(result["window"], {"days": 3})
                self.assertEqual(result["failed_sections"], [])

    def run_worker(self, tree, preimport=None):
        """The worker in a fresh process on `tree`, with `preimport` stubbed into sys.modules
        first; the finished process."""
        code = ("import sys, types\n"
                f"name = {preimport!r}\n"
                "if name:\n"
                "    sys.modules[name] = types.ModuleType(name)\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import snapshot_bench\n"
                "from pathlib import Path\n"
                "snapshot_bench.worker(Path(sys.argv[2]), Path(sys.argv[3]), 1, 3, 'time')\n")
        return subprocess.run(
            [sys.executable, "-I", "-c", code, str(Path(snapshot_bench.__file__).parent),
             str(tree), str(self.state)],
            env=self.env, capture_output=True, text=True, timeout=60)

    def test_worker_refuses_preimported_modules(self):
        tree = self.tree("flat", "flat")
        for name in ("index", "dashboard", "obs"):
            with self.subTest(name=name):
                done = self.run_worker(tree, name)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn(f"ValueError: {name} is already imported", done.stderr)

    def test_worker_refuses_a_module_from_outside_the_tree(self):
        tree = self.tree("flat", "flat")
        outside = self.root / "elsewhere.py"
        outside.write_text(STUB_DASHBOARD)
        (tree / "dashboard.py").unlink()
        (tree / "dashboard.py").symlink_to(outside)
        done = self.run_worker(tree)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn(f"ValueError: dashboard came from {tree / 'dashboard.py'}, outside {tree}",
                      done.stderr)

    def test_import_leaves_the_path_alone(self):
        """Only the parent side puts this checkout's src/ on the path; a worker never sees it."""
        code = ("import sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "before = list(sys.path)\n"
                "import snapshot_bench\n"
                "print(sys.path == before)\n")
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, str(Path(snapshot_bench.__file__).parent)],
            env=self.env, capture_output=True, text=True, timeout=60, check=True)
        self.assertEqual(done.stdout, "True\n")


class EndToEnd(unittest.TestCase):
    """The smallest run that exercises every part: a backup, an exported commit, a warm, a
    cold and a profiled run, and a table hash that matches a direct snapshot."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = self.root / "home"
        home.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(home),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "TZ": str(TZ),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        patcher = patch.dict(os.environ, self.env, clear=True)
        patcher.start(); self.addCleanup(patcher.stop)
        # Export a fixture commit of the working implementation. Exporting the real
        # HEAD beside a working-tree schema or snapshot-table edit makes uncommitted
        # changes fail before commit (obs-c4a123).
        source = Path(__file__).resolve().parents[2]
        driver = self.export_working_tree(source, self.root / "repo")
        origin = patch.object(snapshot_bench, "__file__", str(driver))
        origin.start(); self.addCleanup(origin.stop)
        self.state = self.root / "obs"
        conn = open_fixture(self.state)
        try:
            costed_fixture(conn)
        finally:
            conn.close()
        (self.state / "drift.json").write_text(json.dumps(
            {"schema": 1, "evaluated_at": NOW, "complete": True, "diagnostics": [], "episodes": []}))

    def export_working_tree(self, source, repo):
        shutil.rmtree(repo, ignore_errors=True)
        repo.mkdir()
        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], env=self.env,
                                  check=True, text=True, capture_output=True).stdout.strip()
        git("init", "-q")
        self.assertEqual(Path(git("rev-parse", "--show-toplevel")), repo)
        self.assertTrue(Path(git("rev-parse", "--absolute-git-dir")).is_relative_to(repo))
        shutil.copytree(source / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
        # Terminal styles read the vendored palette relative to the tree, as git archive exports it.
        (repo / "tools").mkdir()
        shutil.copy2(source / "tools/palette.toml", repo / "tools/palette.toml")
        # The exported implementation resolves its own pin offline, including nested fixture exports.
        shutil.copy2(source / "harness-evidence.toml", repo / "harness-evidence.toml")
        pin = decoder.pinned_revision(source)
        shutil.copytree(decoder.resolve(self.env, source), repo / ".cache/harness-evidence" / pin,
                        ignore=shutil.ignore_patterns("__pycache__"))
        (repo / "scripts").mkdir()
        driver = repo / "scripts/snapshot_bench.py"
        shutil.copy2(source / "scripts/snapshot_bench.py", driver)
        git("add", ".")
        git("commit", "-qm", "test: snapshot fixture implementation")
        return driver

    def run_bench(self, *argv, status=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(snapshot_bench.main(list(argv)), status, err.getvalue())
        return json.loads(out.getvalue()), err.getvalue()

    def test_head_on_a_fixture_copy(self):
        copy = self.root / "copy"
        result, log = self.run_bench("HEAD", "--copy-to", str(copy), "--state-dir", str(self.state),
                                     "--now-ms", str(NOW), "--runs", "1", "--cold", "1", "--analyze")
        self.assertTrue((copy / "drift.json").is_file())
        self.assertIn("load", log)
        self.assertTrue(result["accepted"])
        self.assertTrue(result["tables_identical"])
        self.assertEqual([r["kind"] for r in result["runs"]],
                         ["warm", "cold", "profile", "plans", "analyzed"])
        self.assertIsNotNone(result["method"]["analyze_seconds"])
        (version,) = result["versions"]
        self.assertEqual(version["names"], ["HEAD"])
        self.assertEqual(version["failed_sections"], [])
        self.assertEqual(result["method"]["now_ms"], NOW)
        self.assertEqual(result["method"]["tz"], str(TZ))
        for step in ("prepare", "cost_rows", "facts:usage", "task_diagnostics", "coverage", "other"):
            self.assertIn(step, version["profile"])
        for step in ("prepare:health", "health_sessions", "health_hooks", "health_daily",
                     "health_markers", "health_commits"):
            self.assertIn(step, version["profile"])
        self.assertEqual(version["profile"]["prepare"]["calls"], 2)
        self.assertEqual(version["profile"]["prepare:health"]["calls"], 1)
        # Nested timings sit beside the exclusive steps and are not part of their sum.
        for step in ("health_tables", "health_query:health_sessions", "health_query:health_hooks",
                     "health_query:health_daily"):
            self.assertIn(step, version["nested"])
            self.assertNotIn(step, version["profile"])
        self.assertEqual(len(version["analyzed_seconds"]), 1)
        owners = version["plans"]["prepare"]["statements"]
        built = [s for s in owners if s["sql"].startswith("CREATE TEMP TABLE response_owner")]
        self.assertEqual(len(built), 3)  # Dashboard, 62-day health and task-tree lifetime windows.
        for statement in built:
            self.assertTrue(statement["plan"])
            self.assertIn("vm_steps", statement)
            self.assertEqual(statement["bytecode"]["columns"][:2], ["addr", "opcode"])
        statements = [s for step in version["plans"].values() for s in step["statements"]]
        for statement in statements:
            self.assertTrue(statement["bytecode"]["rows"], statement["sql"][:60])
            self.assertGreaterEqual(statement["cursors"], 0, statement["sql"][:60])
        self.assertEqual(result["method"]["cursor_ceiling"], snapshot_bench.CURSOR_CEILING)
        self.assertEqual(version["max_cursors"], max(s["cursors"] for s in statements))
        self.assertGreater(version["max_cursors"], 0)
        self.assertLessEqual(version["max_cursors"], snapshot_bench.CURSOR_CEILING)
        self.assertEqual(version["over_ceiling"], [])
        indexed = [s for s in owners if s["sql"].startswith("CREATE UNIQUE INDEX")]
        self.assertTrue(indexed and not indexed[0]["plan"])   # no plan, but bytecode
        (bulk,) = [s for s in statements if s["sql"].startswith("INSERT INTO dash_tasks")]
        self.assertEqual(bulk["step"], "tasks")
        self.assertGreater(bulk["executions"], 0)
        self.assertIn("seconds", bulk)
        diagnostics = version["plans"]["task_diagnostics"]["statements"]
        self.assertTrue(diagnostics[0]["plan"])

        conn = snapshot.db.open_index_readonly(copy)
        try:
            direct = snapshot.snapshot(conn, copy, NOW, 30, TZ, os.environ, "direct", declarations=DECLARATIONS)
        finally:
            conn.close()
        self.assertEqual(version["sha256"], [snapshot_bench.tables_hash(direct["tables"])])

        again, _ = self.run_bench("HEAD", "--index-copy", str(copy), "--now-ms", str(NOW),
                                  "--runs", "1", "--cold", "0")
        self.assertEqual(again["versions"][0]["sha256"], version["sha256"])

    def test_relative_directories(self):
        here = os.getcwd()
        os.chdir(self.root); self.addCleanup(os.chdir, here)
        result, _ = self.run_bench("HEAD", "--copy-to", "copy", "--state-dir", "obs",
                                   "--now-ms", str(NOW), "--runs", "1", "--cold", "0")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["method"]["index_copy"], str(self.root / "copy" / "index.sqlite"))
        again, _ = self.run_bench("HEAD", "--index-copy", "copy", "--now-ms", str(NOW),
                                  "--runs", "1", "--cold", "0")
        self.assertEqual(again["versions"][0]["sha256"], result["versions"][0]["sha256"])

    def test_a_failed_section_is_not_accepted_though_tables_match(self):
        (self.state / "drift.json").write_text("{}")   # well-formed, wrong shape: KeyError
        result, log = self.run_bench("HEAD", "--copy-to", str(self.root / "copy"),
                                     "--state-dir", str(self.state), "--now-ms", str(NOW),
                                     "--runs", "1", "--cold", "0", status=1)
        self.assertTrue(result["tables_identical"])
        self.assertFalse(result["accepted"])
        self.assertTrue(result["failed_sections"])
        self.assertIn("not accepted", log)

    def test_a_statement_over_the_cursor_ceiling_is_not_accepted(self):
        conn = snapshot.db.open_index_readonly(self.state)
        try:
            recorder = snapshot_bench.Recorder(conn)
            recorder.step = "cost_rows"
            with patch.object(recorder, "_explain", return_value=(
                    [], {"columns": ["addr", "opcode", "p1"], "rows": [[0, "OpenRead", 900]]})):
                recorder.execute("SELECT 1 AS deep_cte_query")
        finally:
            conn.close()
        (synthetic,) = recorder.statements
        self.assertEqual(synthetic["cursors"], 901)

        real_launch = snapshot_bench.launch

        def launch_with_deep_statement(tree, state, now_ms, days, core, mode):
            result, timing = real_launch(tree, state, now_ms, days, core, mode)
            if mode == "plans":
                result["statements"].append(synthetic)
            return result, timing

        with patch.object(snapshot_bench, "launch", side_effect=launch_with_deep_statement):
            result, log = self.run_bench("HEAD", "--copy-to", str(self.root / "copy"),
                                         "--state-dir", str(self.state), "--now-ms", str(NOW),
                                         "--runs", "1", "--cold", "0", status=1)
        self.assertTrue(result["tables_identical"])
        self.assertEqual(result["failed_sections"], [])
        self.assertFalse(result["accepted"])
        (version,) = result["versions"]
        self.assertEqual(version["max_cursors"], 901)
        self.assertEqual(version["over_ceiling"], [
            {"step": "cost_rows", "cursors": 901, "sql": "SELECT 1 AS deep_cte_query"}])
        self.assertIn("not accepted", log)
        self.assertIn("HEAD", log)
        self.assertIn("cost_rows", log)
        self.assertIn("SELECT 1 AS deep_cte_query", log)
        self.assertIn("901", log)

    def second_commit(self):
        """A second fixture commit with the same tree, so HEAD~1 and HEAD are two versions."""
        subprocess.run(["git", "-C", str(self.root / "repo"), "commit", "-q", "--allow-empty",
                        "-m", "test: second version"], env=self.env, check=True)

    def run_with_shares(self, shares, *argv, status=0):
        """The bench with each worker's timing replaced, in launch order, by one second of
        process wall time with the next of `shares` spent on CPU (0.97 once they run out)."""
        real_launch = snapshot_bench.launch
        pending = list(shares)

        def launch(tree, state, now_ms, days, core, mode):
            result, _ = real_launch(tree, state, now_ms, days, core, mode)
            share = pending.pop(0) if pending else 0.97
            return result, {"process_seconds": 1.0, "cpu_user_seconds": share,
                            "cpu_system_seconds": 0.0}

        with patch.object(snapshot_bench, "launch", side_effect=launch):
            return self.run_bench(*argv, status=status)

    def test_a_one_sided_contended_round_is_left_out_of_the_unflagged_medians(self):
        self.second_commit()
        result, log = self.run_with_shares(
            [0.97, 0.96, 0.98, 0.49], "HEAD~1", "HEAD", "--copy-to", str(self.root / "copy"),
            "--state-dir", str(self.state), "--now-ms", str(NOW), "--runs", "2", "--cold", "0")
        self.assertTrue(result["accepted"])
        warm = [r for r in result["runs"] if r["kind"] == "warm"]
        self.assertEqual([r["round"] for r in warm], [0, 0, 1, 1])
        self.assertEqual([r["cpu_share"] for r in warm], [0.97, 0.96, 0.98, 0.49])
        for record in result["runs"]:
            self.assertEqual(record["process_seconds"], 1.0)
            self.assertIn("load_before", record)
            self.assertIn("cpu_user_seconds", record)
            self.assertIn("cpu_system_seconds", record)
        timing = result["timing"]
        self.assertEqual((timing["total_rounds"], timing["unflagged_rounds"]), (2, 1))
        self.assertEqual([r["flagged"] for r in timing["rounds"]], [False, True])
        self.assertEqual(timing["result"], "compared_on_unflagged_rounds")
        for version in result["versions"]:
            self.assertEqual(len(version["warm_seconds"]), 2)
            self.assertEqual(version["warm_median"], statistics.median(version["warm_seconds"]))
            self.assertEqual(version["warm_unflagged_seconds"], version["warm_seconds"][:1])
            self.assertEqual(version["warm_unflagged_median"], version["warm_seconds"][0])
        self.assertIn("flagged", log)

    def test_no_clean_round_is_reported_without_changing_acceptance(self):
        result, log = self.run_with_shares(
            [0.3], "HEAD", "--copy-to", str(self.root / "copy"), "--state-dir", str(self.state),
            "--now-ms", str(NOW), "--runs", "1", "--cold", "0")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["timing"]["result"], "insufficient_clean_evidence")
        self.assertEqual(result["timing"]["unflagged_rounds"], 0)
        (version,) = result["versions"]
        self.assertIsNotNone(version["warm_median"])
        self.assertEqual(version["warm_unflagged_seconds"], [])
        self.assertIsNone(version["warm_unflagged_median"])
        self.assertIn("insufficient clean evidence", log)

    def test_a_failed_section_is_refused_whatever_the_timing_evidence(self):
        (self.state / "drift.json").write_text("{}")   # well-formed, wrong shape: KeyError
        result, log = self.run_with_shares(
            [0.97], "HEAD", "--copy-to", str(self.root / "copy"), "--state-dir", str(self.state),
            "--now-ms", str(NOW), "--runs", "1", "--cold", "0", status=1)
        self.assertFalse(result["accepted"])
        self.assertTrue(result["failed_sections"])
        self.assertEqual(result["timing"]["result"], "compared_on_unflagged_rounds")
        self.assertIn("not accepted", log)

    def test_a_copy_target_that_exists_is_refused(self):
        (self.root / "taken").mkdir()
        with self.assertRaises(FileExistsError):
            self.run_bench("HEAD", "--copy-to", str(self.root / "taken"),
                           "--state-dir", str(self.state), "--now-ms", str(NOW))

    def test_uncommitted_snapshot_table_change_in_working_tree(self):
        source = Path(__file__).resolve().parents[2]
        dirty = self.root / "dirty"
        self.export_working_tree(source, dirty)
        usage = dirty / "src/obs/dashboard/sql/usage.sql"
        usage.write_text(usage.read_text().replace(
            "COUNT(*) AS turns", "COUNT(*) AS turns, 1 AS uncommitted_column", 1))
        driver = self.export_working_tree(dirty, self.root / "repo")
        copy = self.root / "copy"
        with patch.object(snapshot_bench, "__file__", str(driver)), \
             patch.object(snapshot, "SQL", dirty / "src/obs/dashboard/sql"):
            result, _ = self.run_bench("HEAD", "--copy-to", str(copy),
                                       "--state-dir", str(self.state), "--now-ms", str(NOW),
                                       "--runs", "1", "--cold", "0")
            conn = snapshot.db.open_index_readonly(copy)
            try:
                direct = snapshot.snapshot(conn, copy, NOW, 30, TZ, os.environ, "direct", declarations=DECLARATIONS)
            finally:
                conn.close()
        self.assertIn("uncommitted_column", direct["tables"]["usage"]["columns"])
        self.assertTrue(result["accepted"])
        self.assertEqual(result["versions"][0]["sha256"],
                         [snapshot_bench.tables_hash(direct["tables"])])


if __name__ == "__main__":
    unittest.main()
