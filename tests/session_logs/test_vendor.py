import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from support import session_logs_harness as harness


class VendorTests(unittest.TestCase):
    def tmp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_vendored_files_match_source(self):
        source = json.loads((harness.FIXTURES / "SOURCE.json").read_text())
        self.assertRegex(source["hq_commit"], r"^[0-9a-f]{40}$")
        found = {}
        for base, _dirs, names in os.walk(harness.FIXTURES):  # a walk that keeps dot entries
            for name in names:
                path = Path(base) / name
                rel = path.relative_to(harness.FIXTURES).as_posix()
                if rel != "SOURCE.json":
                    found[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(found, source["files"])
        self.assertTrue(any("/.codex/" in rel for rel in found))
        self.assertTrue(any("/.claude/" in rel for rel in found))

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-0 file")
    def test_materialize_makes_cu_unreadable(self):
        home = harness.materialize("degraded", self.tmp())
        cu = Path(harness.path_of("CU"))
        with self.assertRaises(PermissionError):
            (home / cu.relative_to("degraded")).open("rb")
        harness.materialize("home", self.tmp())  # plain copies stay readable

    def test_ref_of_forms(self):
        self.assertEqual(harness.ref_of("CA:4#0"),
                         "claude:projects/-w-alpha/c0000000-0000-4000-8000-00000000000a.jsonl#L4#0")
        self.assertTrue(harness.ref_of("XA:5").startswith("codex:archived_sessions/rollout-"))
        self.assertTrue(harness.ref_of("XA:5").endswith("0a2.jsonl#L5"))
        self.assertTrue(harness.ref_of("CW:1").startswith("claude-work:projects/"))
        self.assertTrue(harness.ref_of("XW:1").startswith("codex-work:sessions/"))
        self.assertEqual(harness.ref_of("SDK:4", given="captures/sdk-stream.jsonl"),
                         "file:captures/sdk-stream.jsonl#L4")
        with self.assertRaises(ValueError):
            harness.ref_of("SDK:4")
        with self.assertRaises(ValueError):
            harness.ref_of("CA:4", given="x")
        with self.assertRaises(KeyError):
            harness.ref_of("NOPE:1")

    def test_tasks_stub_answers_the_reader_and_the_index(self):
        state = self.tmp()
        fixture = harness.write_task_fixture(state / "tasks.json")
        env = harness.cli_env(harness.materialize("turns", self.tmp()), state, fixture)
        document = json.loads((harness.FIXTURES / "captures/tasks-show-zz-000021.json").read_text())
        for argv in (["show", "zz-000021", "--json"], ["show", "--json", "zz-000021"],
                     ["-C", "/w/alpha", "show", "zz-000021"]):
            done = subprocess.run(["tasks", *argv], env=env, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["task"], document["task"])
        done = subprocess.run(["tasks", "show", "zz-999999", "--json"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(len(done.stderr.splitlines()), 1)
        logged = [json.loads(line)["argv"] for line in Path(env["TASK_LOG"]).read_text().splitlines()]
        self.assertEqual(len(logged), 4)

    def test_build_index_over_turns_completes(self):
        home = harness.materialize("turns", self.tmp())
        state = self.tmp()
        harness.build_index(self, home, state, 1_000_000)
        conn = sqlite3.connect(state / "obs" / "index.sqlite")
        self.addCleanup(conn.close)
        rows = conn.execute("SELECT complete FROM index_runs").fetchall()
        self.assertEqual(rows, [(1,)])


if __name__ == "__main__":
    unittest.main()
