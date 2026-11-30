"""Tests for obs.evals.cases: eval-case 1 parsing, digests and validation rules."""

from pathlib import Path
import tempfile
import unittest

from support.git_fixture import GitFixture

from obs.evals import cases


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if value != value:
            return "nan"
        if value == float("inf"):
            return "inf"
        if value == float("-inf"):
            return "-inf"
        return repr(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"unsupported value: {value!r}")


def _render_table(table: dict, prefix: str = "") -> list[str]:
    lines = []
    subtables = []
    for key, value in table.items():
        if isinstance(value, dict):
            subtables.append((key, value))
        elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            subtables.append((key, value))
        else:
            lines.append(f"{key} = {_toml_value(value)}")
    for key, value in subtables:
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            lines.append("")
            lines.append(f"[{name}]")
            lines.extend(_render_table(value, name))
        else:
            for item in value:
                lines.append("")
                lines.append(f"[[{name}]]")
                lines.extend(_render_table(item, name))
    return lines


def case_text(*, body: str = "The record, not the artifact, says a question was taken.\n",
              newline: str = "\n", bom: bool = False, **overrides) -> bytes:
    """Build valid eval-case 1 TOML frontmatter bytes, applying top-level or nested overrides."""
    data = {
        "schema": 1,
        "kind": "eval-case",
        "id": "gate-take-is-idempotent",
        "title": "A second take writes nothing after an edit of the artifact",
        "subject": {
            "kind": "tool",
            "name": "flow-gate take (bin/flow-gate) and the derivation corpus (flow/gate-messages.jsonl)",
            "version": ["flows@HEAD bin/flow-gate", "flows@HEAD flow/gate-messages.jsonl"],
        },
        "inputs": [
            {"kind": "fixture", "ref": "the four outcomes of test_take_is_idempotent_for_every_outcome"},
        ],
        "expected": {
            "type": "choice",
            "claim": "the observable result of the named case, as the expected reason states it",
            "choices": ["nothing-written", "duplicated", "error"],
            "value": "nothing-written",
            "reason": "a second take writes no note, even after the artifact was edited",
        },
        "judge": {
            "kind": "check",
            "command": "just test-one bin/test_flow_gate.py -k test_take_is_idempotent_for_every_outcome",
            "cwd": "flows checkout",
            "pass": 'prints "1 passed"',
        },
        "source": ["flows-912ac5"],
    }
    for key, value in overrides.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    frontmatter = "\n".join(_render_table(data))
    text = f"+++\n{frontmatter}\n+++\n\n{body}"
    if newline != "\n":
        text = text.replace("\n", newline)
    raw = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if bom else raw


class EvalCases(unittest.TestCase):
    maxDiff = None

    def test_valid_case_parses_with_revision_and_digest(self):
        raw = case_text()
        parsed, findings = cases.parse_case(raw, "gate-take-is-idempotent")
        self.assertEqual(findings, [])
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.id, "gate-take-is-idempotent")
        self.assertEqual(parsed.revision, cases.git_blob_id(raw))
        self.assertEqual(len(parsed.digest), 64)
        with tempfile.TemporaryDirectory() as tmp:
            fixture = GitFixture(Path(tmp) / "repo")
            path = fixture.root / "gate-take-is-idempotent.md"
            path.write_bytes(raw)
            hashed = fixture.run("hash-object", str(path)).strip()
        self.assertEqual(parsed.revision, hashed)

    def test_body_edit_keeps_digest_frontmatter_edit_changes_it(self):
        base, base_findings = cases.parse_case(case_text(), "gate-take-is-idempotent")
        body_edited, body_findings = cases.parse_case(
            case_text(body="A completely different narrative body.\n"), "gate-take-is-idempotent")
        fm_edited, fm_findings = cases.parse_case(
            case_text(title="An edited title"), "gate-take-is-idempotent")
        self.assertEqual(base_findings, [])
        self.assertEqual(body_findings, [])
        self.assertEqual(fm_findings, [])
        self.assertEqual(base.digest, body_edited.digest)
        self.assertNotEqual(base.revision, body_edited.revision)
        self.assertNotEqual(base.digest, fm_edited.digest)

    def test_yaml_frontmatter_refused(self):
        yaml_raw = b"---\nid: gate-take-is-idempotent\n---\n\nbody\n"
        parsed, findings = cases.parse_case(yaml_raw, "gate-take-is-idempotent")
        self.assertIsNone(parsed)
        self.assertEqual(len(findings), 1)
        self.assertIn("+++", findings[0])

    def test_each_rule_has_a_finding(self):
        bad_cases = [
            ("unknown top-level key", case_text(extra="nope"), "gate-take-is-idempotent", "extra"),
            ("unknown nested key", case_text(subject={
                "kind": "tool", "name": "x", "version": ["v1"], "branch": "main"}),
             "gate-take-is-idempotent", "subject.branch"),
            ("id != stem", case_text(id="other-case"), "gate-take-is-idempotent", "id"),
            ("bad id pattern", case_text(id="Bad_ID"), "Bad_ID", "id"),
            ("schema = 2", case_text(schema=2), "gate-take-is-idempotent", "schema"),
            ("kind = case", case_text(kind="case"), "gate-take-is-idempotent", "kind"),
            ("empty subject.version", case_text(subject={"kind": "tool", "name": "x", "version": []}),
             "gate-take-is-idempotent", "subject.version"),
            ("duplicate version strings", case_text(subject={"kind": "tool", "name": "x", "version": ["v1", "v1"]}),
             "gate-take-is-idempotent", "subject.version"),
            ("input kind prompt", case_text(inputs=[{"kind": "prompt", "ref": "abc"}]),
             "gate-take-is-idempotent", "inputs[0].kind"),
            ("bare session ref", case_text(inputs=[{"kind": "session", "ref": "0193abcdef"}]),
             "gate-take-is-idempotent", "inputs[0].ref"),
            ("unknown harness session ref", case_text(inputs=[{"kind": "session", "ref": "gemini:abc"}]),
             "gate-take-is-idempotent", "inputs[0].ref"),
            ("choice value not in choices", case_text(expected={
                "type": "choice", "claim": "c", "choices": ["a", "b"], "value": "z"}),
             "gate-take-is-idempotent", "expected.value"),
            ("choices containing insufficient", case_text(expected={
                "type": "choice", "claim": "c", "choices": ["a", "insufficient"], "value": "a"}),
             "gate-take-is-idempotent", "expected.choices"),
            ("choices with one entry", case_text(expected={
                "type": "choice", "claim": "c", "choices": ["a"], "value": "a"}),
             "gate-take-is-idempotent", "expected.choices"),
            ("choices on a boolean", case_text(expected={
                "type": "boolean", "claim": "c", "choices": ["a", "b"], "value": True}),
             "gate-take-is-idempotent", "expected.choices"),
            ("score without rubric", case_text(expected={
                "type": "score", "claim": "c", "value": 2}),
             "gate-take-is-idempotent", "expected.rubric"),
            ("score value true", case_text(expected={
                "type": "score", "claim": "c", "value": True, "rubric": "0 to 2"}),
             "gate-take-is-idempotent", "expected.value"),
            ("score value nan", case_text(expected={
                "type": "score", "claim": "c", "value": float("nan"), "rubric": "0 to 2"}),
             "gate-take-is-idempotent", "expected.value"),
            ("score value inf", case_text(expected={
                "type": "score", "claim": "c", "value": float("inf"), "rubric": "0 to 2"}),
             "gate-take-is-idempotent", "expected.value"),
            ("check judge without pass", case_text(judge={"kind": "check", "command": "pytest"}),
             "gate-take-is-idempotent", "judge.pass"),
            ("question judge without question", case_text(judge={"kind": "question"}),
             "gate-take-is-idempotent", "judge.question"),
        ]
        for label, raw, stem, expected_key in bad_cases:
            with self.subTest(case=label):
                parsed, findings = cases.parse_case(raw, stem)
                self.assertIsNone(parsed)
                keys = [finding.split(":", 1)[0] for finding in findings]
                self.assertEqual(keys, [expected_key], f"{label}: {findings}")

    def test_invalid_judge_kind_still_reports_unknown_keys(self):
        raw = case_text(judge={"kind": "oracle", "bogus": "x"})
        parsed, findings = cases.parse_case(raw, "gate-take-is-idempotent")
        self.assertIsNone(parsed)
        keys = sorted(finding.split(":", 1)[0] for finding in findings)
        self.assertEqual(keys, ["judge.bogus", "judge.kind"])

    def test_invalid_judge_kind_accepts_keys_of_either_valid_shape(self):
        raw = case_text(judge={"kind": "oracle", "command": "x", "question": "q"})
        parsed, findings = cases.parse_case(raw, "gate-take-is-idempotent")
        self.assertIsNone(parsed)
        self.assertEqual([f.split(":", 1)[0] for f in findings], ["judge.kind"])

    def test_empty_expected_reason_is_allowed_and_nonstring_is_not(self):
        base = {"type": "boolean", "claim": "c", "value": True}
        parsed, findings = cases.parse_case(
            case_text(expected={**base, "reason": ""}), "gate-take-is-idempotent")
        self.assertEqual(findings, [])
        self.assertIsNotNone(parsed)
        parsed, findings = cases.parse_case(
            case_text(expected={**base, "reason": 3}), "gate-take-is-idempotent")
        self.assertIsNone(parsed)
        self.assertEqual([f.split(":", 1)[0] for f in findings], ["expected.reason"])

    def test_all_findings_reported_not_first(self):
        raw = case_text(schema=2, kind="case")
        parsed, findings = cases.parse_case(raw, "gate-take-is-idempotent")
        self.assertIsNone(parsed)
        keys = {finding.split(":", 1)[0] for finding in findings}
        self.assertEqual(keys, {"schema", "kind"})

    def test_crlf_and_bom_frontmatter_parse(self):
        lf_case, lf_findings = cases.parse_case(case_text(), "gate-take-is-idempotent")
        crlf_case, crlf_findings = cases.parse_case(case_text(newline="\r\n"), "gate-take-is-idempotent")
        bom_case, bom_findings = cases.parse_case(case_text(bom=True), "gate-take-is-idempotent")
        self.assertEqual(lf_findings, [])
        self.assertEqual(crlf_findings, [])
        self.assertEqual(bom_findings, [])
        self.assertEqual(lf_case.digest, crlf_case.digest)
        self.assertEqual(lf_case.digest, bom_case.digest)

    def test_check_paths_reports_each_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid = Path(tmp) / "gate-take-is-idempotent.md"
            invalid = Path(tmp) / "broken-case.md"
            valid.write_bytes(case_text())
            invalid.write_bytes(case_text(id="broken-case", schema=9))
            rows = cases.check_paths([valid, invalid])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["path"], str(valid))
        self.assertEqual(rows[0]["findings"], [])
        self.assertIn("revision", rows[0])
        self.assertIn("digest", rows[0])
        self.assertEqual(rows[1]["path"], str(invalid))
        self.assertTrue(rows[1]["findings"])
        self.assertNotIn("revision", rows[1])
        self.assertNotIn("digest", rows[1])

    def test_large_integer_score_does_not_overflow(self):
        huge = 10 ** 310
        raw = case_text(expected={"type": "score", "claim": "big int", "value": huge, "rubric": "exact"})
        parsed, findings = cases.parse_case(raw, "gate-take-is-idempotent")
        self.assertEqual(findings, [])
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.data["expected"]["value"], huge)


if __name__ == "__main__":
    unittest.main()
