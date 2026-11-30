"""The retention probe isolates child credentials and Git configuration."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "retention_readiness", Path(__file__).resolve().parents[2] / "scripts" / "retention_readiness.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProbeEnvironmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_parent_credentials_and_git_overrides_are_not_inherited(self):
        parent_secret = "synthetic-parent-secret"
        with patch.dict(os.environ, {"OPENAI_API_KEY": parent_secret, "GIT_DIR": "/parent-repository"}):
            result = subprocess.run(
                [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                env=probe.probe_environment(self.root), capture_output=True, text=True, check=True)
        child_env = json.loads(result.stdout)
        self.assertEqual(child_env["HOME"], str(self.root))
        self.assertEqual(child_env["XDG_CONFIG_HOME"], str(self.root / ".config"))
        self.assertEqual(child_env["XDG_DATA_HOME"], str(self.root / ".local" / "share"))
        self.assertEqual(child_env["XDG_STATE_HOME"], str(self.root / ".local" / "state"))
        self.assertEqual(child_env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(child_env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertNotIn("GIT_DIR", child_env)
        self.assertNotIn(parent_secret, json.dumps(child_env))
        self.assertEqual(child_env["OPENAI_API_KEY"], "test-invalid")
        self.assertEqual(child_env["ANTHROPIC_API_KEY"], "test-invalid")
        self.assertIsNotNone(shutil.which("tasks", path=child_env["PATH"]))


class CodexRouteTests(unittest.TestCase):
    """The probe's Codex rehearsals index through the index's own route, not a native reader."""

    # "moved" is left out: its own expectation (two live sessions after a move) fails on
    # the native oracle too, so it cannot certify either route; follow-up obs-972dea.
    CASES = ("equal", "extended", "divergent")

    def test_duplicate_rehearsals_run_on_the_shared_route_as_on_the_native_oracle(self):
        equal = dict(files=2, sessions=2, live_sessions=2, turns=2, turns_unique=1,
                     provenance=[(1, None), (2, None)], raw_tokens=[10, 10], unique_tokens=[10],
                     tiebreak_live_sessions=1, archive_only_missing=4)
        expected = {"equal": equal, "divergent": {**equal, "raw_tokens": [10, 99]},
                    "extended": {**equal, "live_sessions": 1, "turns": 3, "turns_unique": 2,
                                 "raw_tokens": [10, 10, 20], "unique_tokens": [10, 20]}}
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "shared").mkdir()
            with patch.object(probe, "IndexAdapter", wraps=probe.IndexAdapter) as adapter, \
                    probe.codex_index(root / "decoder-home", root / "shared") as index:
                results = {case: probe.duplicates(root / "shared", case, index) for case in self.CASES}
        # Two index_file calls per case, each through one IndexAdapter over the decoder.
        self.assertEqual(adapter.call_count, 2 * len(self.CASES))
        self.assertEqual(results, expected)
        self.assertEqual(results["extended"]["turns_unique"], 2)


if __name__ == "__main__":
    unittest.main()
