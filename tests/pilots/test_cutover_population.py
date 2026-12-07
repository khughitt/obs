"""The cutover worker keeps the frozen pilots' harness population whatever build it imports."""

import hashlib
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from obs.commands import _index_cutover_worker as worker
from obs.harness import stores
from obs.pilots import index_window


class Stop(Exception):
    pass


class CutoverPopulation(unittest.TestCase):
    def test_worker_and_window_pilot_share_the_frozen_population(self):
        self.assertEqual(worker.WINDOW_HARNESSES, ("claude-code", "codex", "agy"))
        self.assertEqual(worker.WINDOW_HARNESSES, index_window.WINDOW_HARNESSES)
        self.assertNotIn("pi", worker.WINDOW_HARNESSES)

    def test_discovery_uses_the_frozen_population_under_a_build_without_the_constant(self):
        with tempfile.TemporaryDirectory() as tmp:
            dependency = Path(tmp) / "dependency"
            dependency.write_bytes(b"x")
            entry = {"path": str(dependency), "sha256": hashlib.sha256(b"x").hexdigest()}
            job = {"state": tmp, "checkout": tmp, "files": [], "roots": [],
                   "dependencies": {"tt": entry, "judgments": entry}}
            old_build = types.ModuleType("obs.pilots.index_window")  # a frozen build predating the constant
            seen = {}

            def discover(env, checkout, *, harnesses=stores.HARNESSES, **_):
                seen["harnesses"] = tuple(harnesses)
                raise Stop

            with patch.dict(sys.modules, {"obs.pilots.index_window": old_build}), \
                    patch.object(stores, "store_roots", lambda env, harnesses: {h: [] for h in harnesses}), \
                    patch.object(stores, "discover", discover), \
                    self.assertRaises(Stop):
                worker._pipeline(job)
        self.assertEqual(seen["harnesses"], ("claude-code", "codex", "agy"))
