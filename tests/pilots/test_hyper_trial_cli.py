from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from obs.index.db import open_index
from support.hyper_trial import END, ROOT, SEATS, START, WORKERS, TrialFixture


class HyperTrialCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root/"index"
        self.state.mkdir(mode=0o700)
        self.fixture = TrialFixture(self.root)

    def snapshot(self):
        db = open_index(self.state)
        try:
            self.fixture.index(db)
        finally:
            db.close()
        self.path = self.fixture.write()

    def run_report(self, *args, state=None):
        cli = ROOT/"scripts"/"hyper_pi_trial.py"
        self.assertTrue(cli.is_file(), "trial CLI required")
        environment = {"PATH":os.defpath,"HOME":str(self.root),"PYTHONDONTWRITEBYTECODE":"1"}
        launch = """import runpy
import sys
from pathlib import Path

script = sys.argv.pop(1)
sys.path.insert(0, str(Path(script).parents[1] / "src"))
from obs.pilots import hyper_trial
hyper_trial.FROZEN_CASES_SHA256 = sys.argv.pop(1)
runpy.run_path(script, run_name="__main__")
"""
        return subprocess.run([sys.executable, "-c", launch, str(cli), self.fixture.data["cases_ref"]["sha256"],
                               "--dataset", str(self.path),
                               "--state-dir", str(state or self.state), *args],
                              env=environment, capture_output=True, text=True, timeout=15)

    def digests(self):
        files = [self.state/"index.sqlite", *self.root.glob("*.json"), *self.root.glob("*.txt")]
        return {file.name: sha256(file.read_bytes()).hexdigest() for file in files}

    def test_v2_cli_is_read_only(self):
        self.snapshot()
        before = self.digests()
        verify = self.run_report("--validate-only", "--json", state=self.root/"missing")
        self.assertEqual(verify.returncode, 0, verify.stderr)
        first = self.run_report("--json")
        second = self.run_report("--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual(report["schema_version"], 2)
        self.assertEqual(report["calibration"]["status"], "inconclusive")
        self.assertEqual(report["invoices"], [])
        self.assertEqual(self.digests(), before)
        self.assertEqual(self.run_report(state=self.root/"absent").returncode, 1)

    def test_v2_complete_fixture_rehearsal(self):
        f = self.fixture
        def worker(ident, config, case, **options):
            subject = f.worker(ident, config, case=case, **options)
            f.add_session(subject)
            for seat in f.cases["review_pairs"][case][config]:
                f.judgment(subject, seat)
            f.check(subject)
            return subject

        for config in WORKERS:
            for case in ("c01","i01","s01"):
                worker(f"{config}-{case}", config, case)
        original = worker("original", "hyper-kimi", "i03")
        f.data["checks"][-1]["result"] = "fail"
        worker("correction", "hyper-kimi", "i03", corrects=original["attempt_id"])
        worker("repeat", "hyper-kimi", "i03", cohort="repeat", repeats=original["attempt_id"])
        for packet in f.cases["calibration"]:
            for seat in SEATS:
                decision = "rejected" if packet["known_critical_defect"] else "accepted"
                f.judgment(packet,seat,decision)
        f.data["judgments"][-1]["scores"] = {}
        f.data["judgments"][-2]["decision"] = "unverified"
        window = f.window("w", "hyper-account")
        new_window = f.window("w2", "hyper-account")
        window["end"] = new_window["start"] = "2026-11-20T01:30:00Z"
        f.meter(window,"before-reset",START,1000,attempt="hyper-kimi-i01")
        f.meter(new_window,"after-reset",END,1190,attempt="hyper-kimi-i01")
        self.snapshot()
        before = self.digests()
        run = self.run_report("--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        output = json.loads(run.stdout)
        self.assertEqual(output["calibration"]["status"], "inconclusive")
        self.assertEqual({row["configuration_id"] for row in output["rows"]}, set(WORKERS))
        self.assertEqual({row["category"] for row in output["rows"]}, {"implementation","scoping","curation"})
        self.assertTrue(any(row["outcome_basis"] == "corrected" for row in output["rows"]))
        self.assertTrue(any(row["cohort"] == "repeat" for row in output["rows"]))
        self.assertTrue(all(row["U"] is None for row in output["rows"]))
        initial = next(row for row in output["controlled_reviews"] if row["attempt_id"] == "original")
        self.assertEqual(initial["decision"], "rejected")
        self.assertTrue(initial["check_conflict"])
        again = self.run_report("--json")
        self.assertEqual(run.stdout, again.stdout)
        self.assertEqual(self.digests(), before)
