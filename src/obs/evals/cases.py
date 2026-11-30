"""Parse and validate `eval-case` 1 files (TOML frontmatter between `+++` fences)."""

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import tomllib

HARNESSES: tuple[str, ...] = ("claude-code", "codex", "agy", "pi", "opencode")
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
INPUT_KINDS: tuple[str, ...] = ("session", "task", "fixture", "note", "query")
INPUT_OPTIONAL_KEYS: tuple[str, ...] = ("window", "value", "role", "agent", "session_cwd")
EXPECTED_TYPES: tuple[str, ...] = ("boolean", "choice", "score")
JUDGE_KINDS: tuple[str, ...] = ("check", "question", "human")

_TOP_KEYS = frozenset(("schema", "kind", "id", "title", "subject", "inputs", "expected", "judge", "source"))
_SUBJECT_KEYS = frozenset(("kind", "name", "version"))
_INPUT_KEYS = frozenset(("kind", "ref", *INPUT_OPTIONAL_KEYS))
_EXPECTED_KEYS = frozenset(("type", "claim", "value", "choices", "rubric", "reason"))
_CHECK_JUDGE_KEYS = frozenset(("kind", "command", "pass", "cwd"))
_PROMPT_JUDGE_KEYS = frozenset(("kind", "question"))


@dataclass(frozen=True)
class Case:
    id: str
    data: dict
    revision: str
    digest: str


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_finite_score(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _check_unknown(table: dict, allowed: frozenset[str], prefix: str, findings: list[str]) -> None:
    for key in sorted(set(table) - allowed):
        label = f"{prefix}.{key}" if prefix else key
        findings.append(f"{label}: unknown key")


def git_blob_id(data: bytes) -> str:
    """Git blob sha1 computed directly from raw bytes."""
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def frontmatter_digest(frontmatter: dict) -> str:
    """SHA-256 of canonical JSON for parsed frontmatter (independent of body edits)."""
    encoded = json.dumps(frontmatter, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_frontmatter(data: bytes) -> tuple[dict | None, list[str]]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, ["frontmatter: invalid UTF-8"]
    if text.startswith("\ufeff"):
        text = text[1:]
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0] != "+++":
        return None, ["frontmatter: expected +++ TOML frontmatter fences"]
    try:
        close = lines.index("+++", 1)
    except ValueError:
        return None, ["frontmatter: missing closing +++ fence"]
    body = "\n".join(lines[1:close])
    try:
        parsed = tomllib.loads(body)
    except tomllib.TOMLDecodeError as error:
        return None, [f"frontmatter: invalid TOML: {error}"]
    if not isinstance(parsed, dict):
        return None, ["frontmatter: expected a TOML table"]
    return parsed, []


def _validate_subject(subject: object, findings: list[str]) -> None:
    if not isinstance(subject, dict):
        findings.append("subject: must be a table")
        return
    _check_unknown(subject, _SUBJECT_KEYS, "subject", findings)
    if not _nonempty_str(subject.get("kind")):
        findings.append("subject.kind: must be a nonempty string")
    if not _nonempty_str(subject.get("name")):
        findings.append("subject.name: must be a nonempty string")
    version = subject.get("version")
    if not isinstance(version, list) or not version:
        findings.append("subject.version: must be a nonempty list of distinct nonempty strings")
    elif not all(_nonempty_str(item) for item in version) or len(set(version)) != len(version):
        findings.append("subject.version: must contain distinct nonempty strings")


def _validate_inputs(inputs: object, findings: list[str]) -> None:
    if not isinstance(inputs, list) or not inputs:
        findings.append("inputs: must be a nonempty list of tables")
        return
    for index, item in enumerate(inputs):
        loc = f"inputs[{index}]"
        if not isinstance(item, dict):
            findings.append(f"{loc}: must be a table")
            continue
        _check_unknown(item, _INPUT_KEYS, loc, findings)
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in INPUT_KINDS:
            findings.append(f"{loc}.kind: must be one of {', '.join(INPUT_KINDS)}")
        ref = item.get("ref")
        if not _nonempty_str(ref):
            findings.append(f"{loc}.ref: must be a nonempty string")
        elif kind == "session":
            harness, sep, session_id = ref.partition(":")
            if not sep or harness not in HARNESSES or not session_id.strip():
                findings.append(
                    f"{loc}.ref: session ref must be qualified <harness>:<id> "
                    f"with harness in {', '.join(HARNESSES)}")
        for optional in INPUT_OPTIONAL_KEYS:
            if optional in item and not _nonempty_str(item[optional]):
                findings.append(f"{loc}.{optional}: must be a nonempty string")


def _validate_expected(expected: object, findings: list[str]) -> None:
    if not isinstance(expected, dict):
        findings.append("expected: must be a table")
        return
    _check_unknown(expected, _EXPECTED_KEYS, "expected", findings)
    kind = expected.get("type")
    if not isinstance(kind, str) or kind not in EXPECTED_TYPES:
        findings.append(f"expected.type: must be one of {', '.join(EXPECTED_TYPES)}")
    if not _nonempty_str(expected.get("claim")):
        findings.append("expected.claim: must be a nonempty string")
    if "reason" in expected and not isinstance(expected["reason"], str):
        findings.append("expected.reason: must be a string")

    if kind == "choice":
        choices = expected.get("choices")
        choices_ok = (isinstance(choices, list) and len(choices) >= 2
                      and all(_nonempty_str(item) for item in choices)
                      and len(set(choices)) == len(choices)
                      and "insufficient" not in choices)
        if not choices_ok:
            findings.append(
                "expected.choices: must be at least two distinct nonempty strings, never 'insufficient'")
        if "rubric" in expected and not _nonempty_str(expected["rubric"]):
            findings.append("expected.rubric: must be a nonempty string")
        value = expected.get("value")
        if not _nonempty_str(value) or (isinstance(choices, list) and value not in choices):
            findings.append("expected.value: must be one of expected.choices")
    elif kind == "boolean":
        if "choices" in expected:
            findings.append("expected.choices: forbidden unless expected.type is choice")
        if "rubric" in expected and not _nonempty_str(expected["rubric"]):
            findings.append("expected.rubric: must be a nonempty string")
        if type(expected.get("value")) is not bool:
            findings.append("expected.value: must be a boolean")
    elif kind == "score":
        if "choices" in expected:
            findings.append("expected.choices: forbidden unless expected.type is choice")
        if not _nonempty_str(expected.get("rubric")):
            findings.append("expected.rubric: required nonempty string for score")
        if not _is_finite_score(expected.get("value")):
            findings.append("expected.value: must be a finite number (not boolean)")


def _validate_judge(judge: object, findings: list[str]) -> None:
    if not isinstance(judge, dict):
        findings.append("judge: must be a table")
        return
    kind = judge.get("kind")
    if not isinstance(kind, str) or kind not in JUDGE_KINDS:
        findings.append(f"judge.kind: must be one of {', '.join(JUDGE_KINDS)}")
        _check_unknown(judge, _CHECK_JUDGE_KEYS | _PROMPT_JUDGE_KEYS, "judge", findings)
        return
    if kind == "check":
        _check_unknown(judge, _CHECK_JUDGE_KEYS, "judge", findings)
        if not _nonempty_str(judge.get("command")):
            findings.append("judge.command: must be a nonempty string")
        if not _nonempty_str(judge.get("pass")):
            findings.append("judge.pass: must be a nonempty string")
        if "cwd" in judge and not _nonempty_str(judge["cwd"]):
            findings.append("judge.cwd: must be a nonempty string")
    else:
        _check_unknown(judge, _PROMPT_JUDGE_KEYS, "judge", findings)
        if not _nonempty_str(judge.get("question")):
            findings.append("judge.question: must be a nonempty string")


def parse_case(data: bytes, stem: str) -> tuple[Case | None, list[str]]:
    """Parse and validate `eval-case` 1 bytes against `stem`; return (Case, []) or (None, findings)."""
    fm, findings = _extract_frontmatter(data)
    if fm is None:
        return None, findings

    _check_unknown(fm, _TOP_KEYS, "", findings)
    if type(fm.get("schema")) is not int or fm.get("schema") != 1:
        findings.append("schema: must be integer 1")
    if fm.get("kind") != "eval-case":
        findings.append("kind: must be 'eval-case'")
    case_id = fm.get("id")
    if not isinstance(case_id, str) or not ID_PATTERN.fullmatch(case_id):
        findings.append("id: must match ^[a-z0-9][a-z0-9-]{0,63}$")
    elif case_id != stem:
        findings.append("id: must equal the file stem")
    if not _nonempty_str(fm.get("title")):
        findings.append("title: must be a nonempty string")

    _validate_subject(fm.get("subject"), findings)
    _validate_inputs(fm.get("inputs"), findings)
    _validate_expected(fm.get("expected"), findings)
    _validate_judge(fm.get("judge"), findings)

    if "source" in fm:
        source = fm["source"]
        if not isinstance(source, list) or not all(_nonempty_str(item) for item in source):
            findings.append("source: must be a list of nonempty strings")

    if findings:
        return None, findings
    return Case(id=case_id, data=fm, revision=git_blob_id(data), digest=frontmatter_digest(fm)), []


def check_paths(paths: list[Path]) -> list[dict]:
    """Validate each case file path in order, returning revision and digest for valid files."""
    rows = []
    for path in paths:
        try:
            raw = path.read_bytes()
        except OSError as error:
            rows.append({"path": str(path), "findings": [f"file: {error}"]})
            continue
        parsed, findings = parse_case(raw, path.stem)
        row: dict = {"path": str(path), "findings": findings}
        if parsed is not None:
            row["revision"] = parsed.revision
            row["digest"] = parsed.digest
        rows.append(row)
    return rows
