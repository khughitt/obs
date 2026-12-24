"""The real-archive rehearsal script on synthetic archives."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from index.test_db import codex_count, codex_fixture, codex_rec
from collect.test_replay import claude_lines
from support.tasks_stubs import tasks_stub

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "archive_replay_rehearsal.py"


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name)
        tasks_stub(self.archive)

    def rehearse(self, source, *args):
        env = {"PATH": str(self.archive / "bin") + os.pathsep + os.defpath, "HOME": str(self.archive),
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run([sys.executable, str(SCRIPT), str(self.archive), source, *args],
                              capture_output=True, text=True, env=env)

    def claude_archive(self, subagents=True):
        project = self.archive / "claude" / "-checkout"
        for n in range(6):
            (project / f"s{n}").mkdir(parents=True)
            (project / f"s{n}.jsonl").write_text(claude_lines(f"s{n}", f"u{n}", f"req_{n}"))
        (project / "s0" / "tool-results").mkdir()
        (project / "s0" / "tool-results" / "x.jsonl").write_text("{}\n")
        if subagents:  # only s0 has subagents, so a random sample would often miss it
            (project / "s0" / "subagents").mkdir()
            (project / "s0" / "subagents" / "agent-1.jsonl").write_text(
                claude_lines("s0", "sub", "req_9", agent="1"))

    def test_a_claude_sample_always_replays_a_subagent(self):
        self.claude_archive()
        for seed in range(4):
            with self.subTest(seed=seed):
                out = self.rehearse("claude", "--sample", "2", "--seed", str(seed))
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                result = json.loads(out.stdout)
                self.assertTrue(result["passed"])
                self.assertTrue(result["checks"]["pruned_subagents_replayed"])
                self.assertEqual((result["sample"], result["pruned_subagents"]), (3, 1))
                self.assertEqual((result["first"]["reparsed"], result["first"]["adopted"]), (2, 0))

    def test_a_claude_archive_without_subagents_is_a_usage_error(self):
        self.claude_archive(subagents=False)
        out = self.rehearse("claude", "--sample", "4")
        self.assertEqual(out.returncode, 2)
        self.assertIn("subagents", out.stderr)

    def test_a_codex_sample_with_a_fork_passes(self):
        day = self.archive / "codex" / "2026" / "10" / "01"
        day.mkdir(parents=True)
        threads = [f"019a0000-0000-7000-8000-00000000000{n}" for n in range(5)]
        for n, thread in enumerate(threads):
            (day / f"rollout-2026-10-01T00-00-0{n}-{thread}.jsonl").write_text(
                "".join(codex_fixture(thread)) + codex_count())
        # A fork holds its parent's session_meta as inherited history: the parent's session
        # id appears in two files, which correct replay must not count as a failure.
        fork = "019a0000-0000-7000-8000-000000000009"
        (day / f"rollout-2026-10-01T00-00-09-{fork}.jsonl").write_text(
            codex_rec("session_meta", {"id": fork, "cwd": "/checkout",
                                       "forked_from_id": threads[0]})
            + "".join(codex_fixture(threads[0])) + codex_count())
        for seed in range(3):
            with self.subTest(seed=seed):
                out = self.rehearse("codex", "--sample", "4", "--seed", str(seed))
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
                result = json.loads(out.stdout)
                self.assertTrue(result["passed"])
                self.assertEqual((result["sample"], result["pruned"], result["controls"]), (4, 2, 2))
                self.assertTrue(result["checks"]["sessions_per_file_equal_baseline"])
        odd = self.rehearse("codex", "--sample", "3", "--seed", "0")
        self.assertEqual(odd.returncode, 0, odd.stdout + odd.stderr)
        odd_result = json.loads(odd.stdout)
        self.assertTrue(odd_result["passed"])
        self.assertEqual((odd_result["sample"], odd_result["pruned"], odd_result["controls"]), (3, 1, 2))

    def test_failing_check_exits_one_with_json_and_replay_subprocess_failure_exits_three(self):
        import importlib.util
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        self.claude_archive()
        spec = importlib.util.spec_from_file_location("archive_replay_rehearsal", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        real_replay = mod.replay

        def bad_first(*args, **kwargs):
            res = real_replay(*args, **kwargs)
            return {**res, "reparsed": 0}

        out, err = io.StringIO(), io.StringIO()
        env = {"PATH": str(self.archive / "bin") + os.pathsep + os.defpath, "HOME": str(self.archive),
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(sys, "argv", [str(SCRIPT), str(self.archive), "claude", "--sample", "2", "--seed", "0"]), \
                patch.object(mod, "replay", side_effect=bad_first), \
                redirect_stdout(out), redirect_stderr(err):
            code = mod.main()
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["checks"]["first_reparsed_every_pruned_file"])

        # Replay subprocess failure exits 3 (distinct from exit 1 failed check) with stderr and no JSON.
        out, err = io.StringIO(), io.StringIO()
        bad_proc = subprocess.CompletedProcess(["obs"], 1, "", "replay boom\n")
        with patch.object(mod.subprocess, "run", return_value=bad_proc), \
                redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                mod.replay(self.archive, {}, self.archive, self.archive)
        self.assertEqual(caught.exception.code, 3)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("replay boom", err.getvalue())

    def test_a_sample_under_two_is_a_usage_error(self):
        (self.archive / "codex").mkdir()
        out = self.rehearse("codex", "--sample", "5")
        self.assertEqual(out.returncode, 2)
        self.assertIn("at least 2", out.stderr)

    def test_an_unknown_source_is_a_usage_error(self):
        self.assertEqual(self.rehearse("opencode").returncode, 2)

    def test_rehearsal_isolates_all_harnesses_and_records_complete_baseline_runs(self):
        from obs import decoder
        from support.agy_store import build
        self.claude_archive()
        default_agy = self.archive / "caller-agy"
        brain, paths, _ = build(default_agy, decoder.capabilities({"PATH": os.defpath, "HOME": str(self.archive)}, ROOT),
                                self.archive)
        os.chmod(paths[0], 0)
        self.addCleanup(os.chmod, paths[0], 0o600)
        not_a_store = self.archive / "caller-pi"
        not_a_store.touch()
        env = {"PATH": str(self.archive / "bin") + os.pathsep + os.defpath, "HOME": str(self.archive),
               "OBS_AGY_BRAIN": str(brain), "OBS_PI_SESSIONS": str(not_a_store),
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        out = subprocess.run([sys.executable, str(SCRIPT), str(self.archive), "claude", "--sample", "2", "--seed", "0"],
                             capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        payload = json.loads(out.stdout)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["checks"]["baseline_runs_complete"])


if __name__ == "__main__":
    unittest.main()
