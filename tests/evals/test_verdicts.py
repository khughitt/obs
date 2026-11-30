"""Tests for obs.evals._verdicts: verdict shape, case binding, class rules and eval-run files."""

import copy
import json
import unittest

from evals.test_cases import case_text
from obs.evals import _verdicts as verdicts
from obs.evals import cases


SAMPLE_SHA = "a" * 64
SAMPLE_COMMIT = "b" * 40


def make_case(**overrides) -> cases.Case:
    stem = overrides.get("id", "gate-take-is-idempotent")
    parsed, findings = cases.parse_case(case_text(**overrides), stem)
    assert parsed is not None and not findings, findings
    return parsed


def verdict(case: cases.Case | None = None, **overrides) -> dict:
    """Build a valid check eval-verdict 1 dict matching `case`."""
    case = case or make_case()
    record = {
        "schema": 1,
        "kind": "eval-verdict",
        "case": {
            "project": "flows",
            "id": case.id,
            "revision": case.revision,
            "digest": case.digest,
        },
        "subject": {
            "kind": case.data["subject"]["kind"],
            "name": case.data["subject"]["name"],
            "version": [f"flows@{SAMPLE_COMMIT} bin/flow-gate", f"flows@{SAMPLE_COMMIT} flow/gate-messages.jsonl"],
            "version_at": "2026-11-22T12:00:00Z",
        },
        "expected": copy.deepcopy(case.data["expected"]),
        "answer": {"value": case.data["expected"]["value"]},
        "judge": {
            "kind": "check",
            "identity": case.data["judge"].get("command", "pytest"),
        },
        "evidence": {
            "class": "observed",
            "refs": [
                {"role": "run", "kind": "file", "ref": "/tmp/run.json", "sha256": SAMPLE_SHA},
                {"role": "target", "kind": "fixture", "ref": "test_take_is_idempotent_for_every_outcome"},
            ],
        },
        "judged_at": "2026-11-22T15:04:05Z",
    }
    for key, value in overrides.items():
        if value is None and key not in ("judged_at",):
            record.pop(key, None)
        else:
            record[key] = value
    return record


def run_bytes(v: dict, **overrides) -> bytes:
    payload = {
        "schema": 1,
        "kind": "eval-run",
        "command": v["judge"]["identity"],
        "cwd": "/tmp/flows",
        "version": list(v["subject"]["version"]),
        "exit": 0,
        "started_at": "2026-11-22T15:04:00Z",
        "ended_at": v["judged_at"],
        "stdout": "1 passed in 0.12s\n",
        "stderr": "",
    }
    payload.update(overrides)
    return json.dumps(payload).encode("utf-8")


class EvalVerdicts(unittest.TestCase):
    maxDiff = None

    def test_valid_check_verdict_has_no_findings(self):
        case = make_case()
        v = verdict(case)
        self.assertEqual(verdicts.validate_verdict(v), [])
        self.assertEqual(verdicts.check_against_case(v, case), [])

    def test_shape_rules_each_refused(self):
        base = verdict()

        def mutate(fn):
            item = copy.deepcopy(base)
            fn(item)
            return item

        bad_cases = [
            ("@HEAD in version", mutate(lambda v: v["subject"].__setitem__("version", ["flows@HEAD bin/flow-gate"]))),
            ("duplicate versions", mutate(lambda v: v["subject"].__setitem__("version", ["v1", "v1"]))),
            ("version null on check", mutate(lambda v: v["subject"].__setitem__("version", None))),
            ("judged_at fractional", mutate(lambda v: v.__setitem__("judged_at", "2026-11-22T15:04:05.500Z"))),
            ("judged_at offset", mutate(lambda v: v.__setitem__("judged_at", "2026-11-22T15:04:05+00:00"))),
            ("judged_at non-ascii digit", mutate(lambda v: v.__setitem__("judged_at", "2026-11-22T0\u0661:00:00Z"))),
            ("version_at non-ascii digit", mutate(lambda v: v["subject"].__setitem__(
                "version_at", "2026-11-22T0\u0661:00:00Z"))),
            ("judged_at null on check", mutate(lambda v: v.__setitem__("judged_at", None))),
            ("bare session ref", mutate(lambda v: v["evidence"]["refs"].append(
                {"role": "target", "kind": "session", "ref": "0193abcdef"}))),
            ("file ref without sha256", mutate(lambda v: v["evidence"]["refs"].append(
                {"role": "context", "kind": "file", "ref": "/tmp/a.txt"}))),
            ("short commit ref", mutate(lambda v: v["evidence"]["refs"].append(
                {"role": "context", "kind": "commit", "ref": "flows@abc"}))),
            ("uppercase commit repo", mutate(lambda v: v["evidence"]["refs"].append(
                {"role": "context", "kind": "commit", "ref": f"Records@{SAMPLE_COMMIT}"}))),
            ("recorded without recorded_at", mutate(lambda v: (
                v.__setitem__("judge", {"kind": "recorded", "identity": f"flows@{SAMPLE_COMMIT}:evals/cases/a.md"}),
                v["evidence"].__setitem__("class", "claimed"),
                v["evidence"].__setitem__("refs", [{"role": "context", "kind": "commit", "ref": f"flows@{SAMPLE_COMMIT}"}]),
            ))),
            ("recorded without context commit", mutate(lambda v: (
                v.__setitem__("judge", {
                    "kind": "recorded", "identity": f"flows@{SAMPLE_COMMIT}:evals/cases/a.md",
                    "recorded_at": "2026-11-22T12:00:00Z"}),
                v["evidence"].__setitem__("class", "claimed"),
                v["evidence"].__setitem__("refs", [{"role": "target", "kind": "fixture", "ref": "f1"}]),
            ))),
            ("check without run file ref", mutate(lambda v: v["evidence"].__setitem__(
                "refs", [{"role": "target", "kind": "fixture", "ref": "f1"}]))),
            ("check with two run file refs", mutate(lambda v: v["evidence"]["refs"].append(
                {"role": "run", "kind": "file", "ref": "/tmp/run2.json", "sha256": SAMPLE_SHA}))),
            ("model without run session or file", mutate(lambda v: (
                v.__setitem__("judge", {"kind": "model", "identity": "codex/gpt-6.2-sol@high"}),
                v["evidence"].__setitem__("class", "inferred"),
                v["evidence"].__setitem__("refs", [{"role": "target", "kind": "fixture", "ref": "f1"}]),
            ))),
            ("answer with both value and insufficient", mutate(lambda v: v.__setitem__(
                "answer", {"value": "nothing-written", "insufficient": "x"}))),
            ("answer empty insufficient", mutate(lambda v: v.__setitem__("answer", {"insufficient": ""}))),
            ("score answer bool", mutate(lambda v: (
                v.__setitem__("expected", {"type": "score", "claim": "c", "value": 2, "rubric": "0..2"}),
                v.__setitem__("answer", {"value": True}),
            ))),
            ("extra top-level key", mutate(lambda v: v.__setitem__("extra", 1))),
            ("extra nested key", mutate(lambda v: v["judge"].__setitem__("extra", 1))),
        ]
        for label, item in bad_cases:
            with self.subTest(case=label):
                findings = verdicts.validate_verdict(item)
                self.assertTrue(findings, f"expected finding for {label}")

    def test_null_version_and_time_allowed_only_for_recorded(self):
        case = make_case()
        rec = verdict(
            case,
            subject={"kind": "tool", "name": "flow-gate", "version": None},
            judge={
                "kind": "recorded",
                "identity": f"flows@{SAMPLE_COMMIT}:evals/cases/{case.id}.md",
                "recorded_at": "2026-11-22T12:00:00Z",
            },
            evidence={
                "class": "claimed",
                "refs": [
                    {"role": "context", "kind": "commit", "ref": f"flows@{SAMPLE_COMMIT}"},
                    {"role": "target", "kind": "fixture", "ref": "test_x"},
                ],
            },
            judged_at=None,
        )
        self.assertEqual(verdicts.validate_verdict(rec), [])
        self.assertEqual(verdicts.check_against_case(rec, case), [])

        human = copy.deepcopy(rec)
        human["judge"] = {"kind": "human", "identity": "keith"}
        findings = verdicts.validate_verdict(human)
        keys = {f.split(":", 1)[0] for f in findings}
        self.assertIn("subject.version", keys)
        self.assertIn("judged_at", keys)

    def test_class_rules(self):
        question_case = make_case(
            id="q-case",
            judge={"kind": "question", "question": "did it park?"},
            expected={"type": "boolean", "claim": "it parked", "value": True},
        )
        model_obs = verdict(
            question_case,
            judge={"kind": "model", "identity": "codex/gpt-6.2-sol@high"},
            evidence={
                "class": "observed",
                "refs": [{"role": "run", "kind": "session", "ref": "codex:abc123"}],
            },
        )
        self.assertTrue(verdicts.validate_verdict(model_obs))
        self.assertTrue(verdicts.check_against_case(model_obs, question_case))

        query_case = make_case(
            id="query-case",
            inputs=[{"kind": "query", "ref": "outcome_tasks cohort"}],
        )
        check_obs = verdict(query_case)
        self.assertTrue(verdicts.check_against_case(check_obs, query_case))

        check_inf = copy.deepcopy(check_obs)
        check_inf["evidence"]["class"] = "inferred"
        self.assertEqual(verdicts.validate_verdict(check_inf), [])
        self.assertEqual(verdicts.check_against_case(check_inf, query_case), [])

    def test_judge_kind_must_fit_case(self):
        question_case = make_case(
            id="q-case",
            judge={"kind": "question", "question": "did it park?"},
            expected={"type": "boolean", "claim": "it parked", "value": True},
        )
        check_on_question = verdict(
            question_case,
            judge={"kind": "check", "identity": "pytest"},
        )
        self.assertTrue(verdicts.check_against_case(check_on_question, question_case))

    def test_expected_must_be_exact_copy(self):
        case = make_case()
        altered = verdict(case)
        altered["expected"]["claim"] = "different claim"
        self.assertTrue(verdicts.check_against_case(altered, case))

    def test_run_file_binding(self):
        v = verdict()
        parsed = verdicts.parse_run(run_bytes(v))
        self.assertEqual(verdicts.check_run(v, parsed), [])

        reordered = verdicts.parse_run(run_bytes(v, version=list(reversed(v["subject"]["version"]))))
        self.assertEqual(verdicts.check_run(v, reordered), [])

        for field, bad_val in (
            ("command", "other command"),
            ("version", ["flows@other"]),
            ("ended_at", "2026-11-22T15:04:06Z"),
        ):
            with self.subTest(field=field):
                bad_run = verdicts.parse_run(run_bytes(v, **{field: bad_val}))
                findings = verdicts.check_run(v, bad_run)
                self.assertEqual(len(findings), 1)

    def test_canonical_counts_utf8_bytes(self):
        # Each 'é' is 1 char, 2 UTF-8 bytes; choose a length where len(str) < 16384 but utf-8 bytes > 16384.
        base = verdict()
        base_bytes = len(verdicts.canonical(base).encode("utf-8"))
        # Add detail of 9000 'é' chars -> ~10000 chars total (< 16384), > 18000 bytes (> 16384).
        over = copy.deepcopy(base)
        over["detail"] = "é" * 9000
        text = verdicts.canonical(over)
        self.assertLess(len(text), 16384)
        self.assertGreater(len(text.encode("utf-8")), 16384)
        self.assertGreater(base_bytes, 0)
        findings = verdicts.validate_verdict(over)
        self.assertTrue(any("16384" in f or "size" in f or "limit" in f for f in findings), findings)

        reordered = dict(reversed(list(base.items())))
        self.assertEqual(verdicts.canonical(base), verdicts.canonical(reordered))

    def test_check_against_case_refuses_revision_mismatch(self):
        case = make_case()
        wrong = verdict(case)
        wrong["case"]["revision"] = "c" * 40
        findings = verdicts.check_against_case(wrong, case)
        self.assertTrue(any(f.startswith("case.revision:") for f in findings), findings)

    def test_model_identity_requires_harness_and_model(self):
        question_case = make_case(
            id="q-case",
            judge={"kind": "question", "question": "did it park?"},
            expected={"type": "boolean", "claim": "it parked", "value": True},
        )
        for bad_identity in ("unknown", "codex/", "codex/gpt-6.2-sol@", "gemini/foo", "codex/a b"):
            with self.subTest(identity=bad_identity):
                item = verdict(
                    question_case,
                    judge={"kind": "model", "identity": bad_identity},
                    evidence={
                        "class": "inferred",
                        "refs": [{"role": "run", "kind": "session", "ref": "codex:sess-1"}],
                    },
                )
                findings = verdicts.validate_verdict(item)
                self.assertTrue(any(f.startswith("judge.identity:") for f in findings), (bad_identity, findings))
        for good_identity in ("codex/gpt-6.2-sol", "codex/gpt-6.2-sol@high", "pi/hyper/glm-5.3@default"):
            with self.subTest(identity=good_identity):
                item = verdict(
                    question_case,
                    judge={"kind": "model", "identity": good_identity},
                    evidence={
                        "class": "inferred",
                        "refs": [{"role": "run", "kind": "session", "ref": "codex:sess-1"}],
                    },
                )
                self.assertEqual(verdicts.validate_verdict(item), [])

    def test_large_integer_score_does_not_overflow(self):
        huge = 10 ** 310
        case = make_case(expected={"type": "score", "claim": "big", "value": huge, "rubric": "exact"})
        item = verdict(case)
        self.assertEqual(verdicts.validate_verdict(item), [])
        self.assertEqual(verdicts.check_against_case(item, case), [])


if __name__ == "__main__":
    unittest.main()
