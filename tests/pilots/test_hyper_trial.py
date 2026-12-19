import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest

from support.hyper_trial import TrialFixture


class HyperTrialValidationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("obs.pilots.hyper_trial"), "v2 loader required")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = TrialFixture(Path(temporary.name))
        self.load = self.fixture.load

    def test_v2_review_bindings_and_slots(self):
        f = self.fixture
        worker = f.worker("first", "hyper-kimi")
        f.judgment(worker, "judge-astra", observed="different-served-version")
        self.assertEqual(self.load(f.write())["schema_version"], 2)
        scorer = f.data["attempts"][1]
        extra = copy.deepcopy(scorer)
        extra.update(attempt_id="duplicate", status="interrupted", output_ref=None,
                     coverage={"output_ref": "interrupted"})
        f.data["attempts"].append(extra)
        with self.assertRaisesRegex(ValueError, r"attempts.*slot"):
            self.load(f.write())
        f.data["attempts"].pop()
        scorer["configuration_id"] = "judge-opus"
        with self.assertRaisesRegex(ValueError, r"attempts.*seat"):
            self.load(f.write())

    def test_explicit_evidence_unknown_vs_malformed(self):
        f = self.fixture
        row = f.worker("failed", "hyper-kimi", status="failed")
        row["creator_models"] = row["creator_evidence_ref"] = None
        row["coverage"].update(output_ref="no saved output", creator_models="unknown creator",
                               creator_evidence_ref="unknown creator")
        self.load(f.write())
        del row["coverage"]["creator_models"]
        with self.assertRaisesRegex(ValueError, r"attempts.*creator_models"):
            self.load(f.write())
        del row["stop_reason"]
        with self.assertRaisesRegex(ValueError, r"attempts.*stop_reason"):
            self.load(f.write())

    def test_v2_hash_and_path_refusals(self):
        f = self.fixture
        original = f.data["run_manifest_ref"]
        f.data["run_manifest_ref"] = {**original, "sha256": "0"*64}
        with self.assertRaisesRegex(ValueError, r"run_manifest_ref.*hash"):
            self.load(f.write())
        f.data["run_manifest_ref"] = {**original, "path": "../evidence.txt"}
        with self.assertRaisesRegex(ValueError, r"run_manifest_ref.*path"):
            self.load(f.write())
        (f.root/"linked").symlink_to(f.root/"evidence.txt")
        f.data["run_manifest_ref"] = {**original, "path": "linked"}
        with self.assertRaisesRegex(ValueError, r"run_manifest_ref"):
            self.load(f.write())

    def test_runtime_manifest_requires_independent_trial_binding(self):
        from obs.pilots.hyper_trial import load_dataset
        with self.assertRaisesRegex(ValueError, r"cases_ref.*frozen"):
            load_dataset(self.fixture.write())

    def test_worker_must_use_the_bound_case_input(self):
        row = self.fixture.worker("worker", "hyper-kimi")
        row["input_ref"] = self.fixture.rubric
        with self.assertRaisesRegex(ValueError, r"attempts.*input_ref"):
            self.load(self.fixture.write())

    def test_disjoint_scorer_slots_still_require_fresh_sessions(self):
        f = self.fixture
        f.judgment(f.cases["calibration"][0], "judge-astra", "rejected")
        f.judgment(f.cases["calibration"][1], "judge-astra", "rejected")
        first, second = f.data["sessions"]
        start, end = "2026-11-20T03:00:00Z", "2026-11-20T04:00:00Z"
        second.update(session_id=first["session_id"], started_at=start, ended_at=end)
        f.data["attempts"][1].update(started_at=start, ended_at=end)
        with self.assertRaisesRegex(ValueError, r"sessions.*fresh"):
            self.load(f.write())

    def test_duplicate_json_key_and_nonfinite(self):
        for value in ('{"schema_version":2,"schema_version":2}', '{"schema_version":NaN}'):
            with self.subTest(value=value):
                self.fixture.file.write_text(value)
                with self.assertRaisesRegex(ValueError, r"\$"):
                    self.load(self.fixture.file)

    def test_v2_review_block_bindings(self):
        f = self.fixture
        packet = f.cases["calibration"][0]
        judge = f.judgment(packet, "judge-opus", "rejected")
        f.data["windows"].append(dict(window_id="w", account_id="claude-account", pool_id="p",
            kind="fixed", start="2026-11-20T00:00:00Z", end="2026-11-21T00:00:00Z", granted=100,
            unit="percentage_points", reset_ref=None, coverage={}))
        for label, hour in (("before", "01"), ("after", "02")):
            f.data["meters"].append(dict(reading_id=label, attempt_id=None, account_id="claude-account",
                pool_id="p", window_id="w", at=f"2026-11-20T{hour}:00:00Z", source="manual",
                value=0, unit="percentage_points", direction="used", precision=1, raw_ref=f.ref,
                intervening_activity="none", coverage={}))
        block = dict(block_id="review", account_id="claude-account", pool_id="p", window_id="w",
            attempt_ids=[judge["judge_attempt_id"]], start_reading_id="before", end_reading_id="after",
            isolation_ref=f.ref, coverage={})
        f.data["review_blocks"].append(block)
        self.load(f.write())
        block.update(start_reading_id="after", end_reading_id="before")
        with self.assertRaisesRegex(ValueError, r"review_blocks.*readings"):
            self.load(f.write())
        block.update(start_reading_id="before", end_reading_id="after", account_id="google-account")
        with self.assertRaisesRegex(ValueError, r"review_blocks.*account"):
            self.load(f.write())

    def test_convention_creator_basis_is_limited_to_pi_workers(self):
        f = self.fixture
        for config in ("hyper-kimi", "hyper-glm"):
            worker = f.worker(f"pi-{config}", config, cohort="ordinary", case=None)
            model = worker["creator_models"][0]
            worker["creator_evidence_ref"] = f.artifact(f"creator-{config}.json", {
                "basis": "convention", "model_response_counts": {model: 3}})
        self.load(f.write())
        bad_basis = f.data["attempts"][0]
        bad_basis["creator_evidence_ref"] = f.artifact("creator-claimed.json", {
            "basis": "claimed", "model_response_counts": {bad_basis["creator_models"][0]: 3}})
        with self.assertRaisesRegex(ValueError, r"attempts.*creator"):
            self.load(f.write())
        bad_basis["creator_evidence_ref"] = f.artifact("creator-pi-ok.json", {
            "basis": "convention", "model_response_counts": {bad_basis["creator_models"][0]: 3}})
        for config in ("claude", "codex", "gemini"):
            with self.subTest(config=config):
                other = f.worker(f"non-pi-{config}", config, cohort="ordinary", case=None)
                other["creator_evidence_ref"] = f.artifact(f"creator-{config}.json", {
                    "basis": "convention", "model_response_counts": {other["creator_models"][0]: 1}})
                with self.assertRaisesRegex(ValueError, r"attempts.*creator"):
                    self.load(f.write())
                f.data["attempts"].pop()
        f.cases["calibration"][0]["creator_evidence_ref"] = f.artifact("cal-convention.json", {
            "basis": "convention", "model_response_counts": {"gpt-6.2-sol": 22}})
        with self.assertRaisesRegex(ValueError, r"calibration.*creator"):
            self.load(f.write())
