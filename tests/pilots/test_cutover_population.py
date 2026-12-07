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


def _job(tmp):
    dependency = Path(tmp) / "dependency"
    dependency.write_bytes(b"x")
    entry = {"path": str(dependency), "sha256": hashlib.sha256(b"x").hexdigest()}
    return {"state": tmp, "checkout": tmp, "files": [], "roots": [],
            "dependencies": {"tt": entry, "judgments": entry}}


class CutoverPopulation(unittest.TestCase):
    def test_worker_and_window_pilot_share_the_frozen_population(self):
        self.assertEqual(worker.WINDOW_HARNESSES, ("claude-code", "codex", "agy"))
        self.assertEqual(worker.WINDOW_HARNESSES, index_window.WINDOW_HARNESSES)
        self.assertNotIn("pi", worker.WINDOW_HARNESSES)

    def test_discovery_uses_the_frozen_population_under_a_build_without_the_constant(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = _job(tmp)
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

    def test_discovery_runs_under_a_three_harness_build_whose_discover_takes_no_population(self):
        # The cutover pilot's pinned old build (7a2804ce) has HARNESSES equal to the window
        # population and a discover(env, checkout, *, roots=None) without `harnesses`.
        seen = {}

        def discover(env, checkout, *, roots=None):
            seen["called"] = True
            raise Stop

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(stores, "HARNESSES", ("claude-code", "codex", "agy")), \
                patch.object(stores, "store_roots", lambda env, harnesses: {h: [] for h in harnesses}), \
                patch.object(stores, "discover", discover), \
                self.assertRaises(Stop):
            worker._pipeline(_job(tmp))
        self.assertTrue(seen["called"])
