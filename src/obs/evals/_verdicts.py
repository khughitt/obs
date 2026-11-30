"""Validate `eval-verdict` 1 objects, case bindings, evidence classes and `eval-run` 1 files."""

from datetime import datetime
import json
import math
import re

from obs.evals import cases

MAX_LINE = 16384

ALLOWED_JUDGES: dict[str, set[str]] = {
    "check": {"check", "recorded"},
    "question": {"model", "human", "recorded"},
    "human": {"human", "recorded"},
}

VERDICT_JUDGE_KINDS: tuple[str, ...] = ("check", "model", "human", "recorded")
EVIDENCE_CLASSES: tuple[str, ...] = ("observed", "inferred", "claimed")
REF_ROLES: tuple[str, ...] = ("run", "target", "context")
REF_KINDS: tuple[str, ...] = ("session", "file", "commit", "task", "record", "fixture", "query", "note")

_TOP_KEYS = frozenset(("schema", "kind", "case", "subject", "expected", "answer", "detail",
                       "judge", "evidence", "judged_at"))
_CASE_KEYS = frozenset(("project", "id", "revision", "digest"))
_SUBJECT_KEYS = frozenset(("kind", "name", "version", "version_at"))
_JUDGE_KEYS = frozenset(("kind", "identity"))
_RECORDED_JUDGE_KEYS = frozenset(("kind", "identity", "recorded_at"))
_EVIDENCE_KEYS = frozenset(("class", "refs"))
_REF_KEYS = frozenset(("role", "kind", "ref"))
_FILE_REF_KEYS = frozenset(("role", "kind", "ref", "sha256"))
_RUN_KEYS = frozenset(("schema", "kind", "command", "cwd", "version", "exit",
                       "started_at", "ended_at", "stdout", "stderr"))

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PREFIX = re.compile(r"^[a-z][a-z0-9]{1,7}$")
_COMMIT_REF = re.compile(r"^(records|[a-z][a-z0-9]{1,7})@[0-9a-f]{40}$")
_TASK_ID = re.compile(r"^[a-z][a-z0-9]{1,7}-[0-9a-f]{6}$")
_UTC_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_finite_score(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def valid_utc_time(value: object) -> bool:
    """Whole-second UTC ISO-8601 timestamp (`YYYY-MM-DDTHH:MM:SSZ`), valid calendar instant."""
    if not isinstance(value, str) or not _UTC_TIME.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _check_unknown(table: dict, allowed: frozenset[str], prefix: str, findings: list[str]) -> None:
    for key in sorted(set(table) - allowed):
        label = f"{prefix}.{key}" if prefix else key
        findings.append(f"{label}: unknown key")


def canonical(verdict: dict) -> str:
    """Canonical JSON string (sorted keys, compact separators, UTF-8 characters preserved)."""
    return json.dumps(verdict, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _validate_version_list(version: object, loc: str, findings: list[str]) -> None:
    if not isinstance(version, list) or not version:
        findings.append(f"{loc}: must be a nonempty list of distinct nonempty strings")
        return
    if not all(_nonempty_str(item) for item in version):
        findings.append(f"{loc}: every entry must be a nonempty string")
        return
    if len(set(version)) != len(version):
        findings.append(f"{loc}: duplicate version entries")
    if any("@HEAD" in item for item in version):
        findings.append(f"{loc}: unresolved @HEAD version is forbidden in verdicts")


def _validate_case_ref(case_ref: object, findings: list[str]) -> None:
    if not isinstance(case_ref, dict):
        findings.append("case: must be an object")
        return
    _check_unknown(case_ref, _CASE_KEYS, "case", findings)
    project = case_ref.get("project")
    if not isinstance(project, str) or not _PREFIX.fullmatch(project):
        findings.append("case.project: must be a lowercase project prefix")
    case_id = case_ref.get("id")
    if not isinstance(case_id, str) or not cases.ID_PATTERN.fullmatch(case_id):
        findings.append("case.id: must match ^[a-z0-9][a-z0-9-]{0,63}$")
    rev = case_ref.get("revision")
    if not isinstance(rev, str) or not _HEX40.fullmatch(rev):
        findings.append("case.revision: must be a 40-hex git blob id")
    digest = case_ref.get("digest")
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        findings.append("case.digest: must be a 64-hex sha256 digest")


def _validate_subject(subject: object, judge_kind: object, findings: list[str]) -> None:
    if not isinstance(subject, dict):
        findings.append("subject: must be an object")
        return
    _check_unknown(subject, _SUBJECT_KEYS, "subject", findings)
    if not _nonempty_str(subject.get("kind")):
        findings.append("subject.kind: must be a nonempty string")
    if not _nonempty_str(subject.get("name")):
        findings.append("subject.name: must be a nonempty string")
    if "version" not in subject:
        findings.append("subject.version: required")
    elif subject["version"] is None:
        if judge_kind != "recorded":
            findings.append("subject.version: null is allowed only for recorded verdicts")
    else:
        _validate_version_list(subject["version"], "subject.version", findings)
    if "version_at" in subject and not valid_utc_time(subject["version_at"]):
        findings.append("subject.version_at: must be whole-second UTC YYYY-MM-DDTHH:MM:SSZ")


def _validate_answer(answer: object, expected: object, findings: list[str]) -> None:
    if not isinstance(answer, dict):
        findings.append("answer: must be an object")
        return
    keys = set(answer)
    if keys == {"insufficient"}:
        if not _nonempty_str(answer["insufficient"]):
            findings.append("answer.insufficient: must be a nonempty reason string")
        return
    if keys != {"value"}:
        findings.append("answer: must have exactly one of 'value' or 'insufficient'")
        return
    value = answer["value"]
    expected_type = expected.get("type") if isinstance(expected, dict) else None
    if expected_type == "boolean":
        if type(value) is not bool:
            findings.append("answer.value: must be a boolean")
    elif expected_type == "choice":
        choices = expected.get("choices") if isinstance(expected, dict) else None
        if not _nonempty_str(value) or (isinstance(choices, list) and value not in choices):
            findings.append("answer.value: must be one of expected.choices")
    elif expected_type == "score":
        if not _is_finite_score(value):
            findings.append("answer.value: must be a finite number (not boolean)")


def _valid_model_identity(identity: str) -> bool:
    if any(ch.isspace() for ch in identity):
        return False
    harness, sep, rest = identity.partition("/")
    if not sep or harness not in cases.HARNESSES or not rest:
        return False
    model, at, effort = rest.partition("@")
    if not model:
        return False
    if at and (not effort or "@" in effort):
        return False
    return True


def _validate_judge(judge: object, findings: list[str]) -> str | None:
    if not isinstance(judge, dict):
        findings.append("judge: must be an object")
        return None
    kind = judge.get("kind")
    if not isinstance(kind, str) or kind not in VERDICT_JUDGE_KINDS:
        findings.append(f"judge.kind: must be one of {', '.join(VERDICT_JUDGE_KINDS)}")
        return None
    allowed = _RECORDED_JUDGE_KEYS if kind == "recorded" else _JUDGE_KEYS
    _check_unknown(judge, allowed, "judge", findings)
    identity = judge.get("identity")
    if not _nonempty_str(identity):
        findings.append("judge.identity: must be a nonempty string")
    elif kind == "model" and not _valid_model_identity(identity):
        findings.append(
            "judge.identity: model identity must be <harness>/<model>[@<effort>] "
            f"with harness in {', '.join(cases.HARNESSES)}")
    if kind == "recorded" and not valid_utc_time(judge.get("recorded_at")):
        findings.append("judge.recorded_at: required whole-second UTC YYYY-MM-DDTHH:MM:SSZ")
    return kind


def _validate_ref(item: object, loc: str, findings: list[str]) -> None:
    if not isinstance(item, dict):
        findings.append(f"{loc}: must be an object")
        return
    kind = item.get("kind")
    allowed = _FILE_REF_KEYS if kind == "file" else _REF_KEYS
    _check_unknown(item, allowed, loc, findings)
    role = item.get("role")
    if not isinstance(role, str) or role not in REF_ROLES:
        findings.append(f"{loc}.role: must be one of {', '.join(REF_ROLES)}")
    if not isinstance(kind, str) or kind not in REF_KINDS:
        findings.append(f"{loc}.kind: must be one of {', '.join(REF_KINDS)}")
        return
    ref = item.get("ref")
    if not _nonempty_str(ref):
        findings.append(f"{loc}.ref: must be a nonempty string")
        return
    if kind == "session":
        harness, sep, session_id = ref.partition(":")
        if not sep or harness not in cases.HARNESSES or not session_id.strip():
            findings.append(
                f"{loc}.ref: session ref must be qualified <harness>:<id> "
                f"with harness in {', '.join(cases.HARNESSES)}")
    elif kind == "file":
        if not ref.startswith("/"):
            findings.append(f"{loc}.ref: file ref must be an absolute path")
        sha = item.get("sha256")
        if not isinstance(sha, str) or not _HEX64.fullmatch(sha):
            findings.append(f"{loc}.sha256: required 64-hex sha256 for file ref")
    elif kind == "commit":
        if not _COMMIT_REF.fullmatch(ref):
            findings.append(f"{loc}.ref: commit ref must be <repo>@<40-hex> with lowercase prefix or 'records'")
    elif kind == "task":
        if not _TASK_ID.fullmatch(ref):
            findings.append(f"{loc}.ref: task ref must match <prefix>-<6-hex>")
    elif kind == "record":
        dataset, sep, rec_id = ref.partition("#")
        if not sep or not dataset.strip() or not rec_id.strip():
            findings.append(f"{loc}.ref: record ref must be <dataset>#<id>")


def _validate_evidence(evidence: object, judge_kind: str | None, findings: list[str]) -> None:
    if not isinstance(evidence, dict):
        findings.append("evidence: must be an object")
        return
    _check_unknown(evidence, _EVIDENCE_KEYS, "evidence", findings)
    ev_class = evidence.get("class")
    if not isinstance(ev_class, str) or ev_class not in EVIDENCE_CLASSES:
        findings.append(f"evidence.class: must be one of {', '.join(EVIDENCE_CLASSES)}")
    elif judge_kind == "model" and ev_class != "inferred":
        findings.append("evidence.class: model verdicts must be 'inferred'")
    elif judge_kind in ("human", "recorded") and ev_class != "claimed":
        findings.append(f"evidence.class: {judge_kind} verdicts must be 'claimed'")
    elif judge_kind == "check" and ev_class == "claimed":
        findings.append("evidence.class: check verdicts cannot be 'claimed'")

    refs = evidence.get("refs")
    if not isinstance(refs, list) or not refs:
        findings.append("evidence.refs: must be a nonempty list of references")
        return
    for index, item in enumerate(refs):
        _validate_ref(item, f"evidence.refs[{index}]", findings)

    valid_dicts = [item for item in refs if isinstance(item, dict)]
    if judge_kind == "check":
        run_refs = [item for item in valid_dicts if item.get("role") == "run"]
        if len(run_refs) != 1 or run_refs[0].get("kind") != "file":
            findings.append("evidence.refs: check verdicts require exactly one run ref of kind 'file'")
    elif judge_kind == "model":
        if not any(item.get("role") == "run" and item.get("kind") in ("session", "file") for item in valid_dicts):
            findings.append("evidence.refs: model verdicts require a run ref of kind 'session' or 'file'")
    elif judge_kind == "recorded":
        if not any(item.get("role") == "context" and item.get("kind") == "commit" for item in valid_dicts):
            findings.append("evidence.refs: recorded verdicts require a context ref of kind 'commit'")


def validate_verdict(verdict: object) -> list[str]:
    """Validate `eval-verdict` 1 shape (no IO) and 16384-byte canonical UTF-8 size limit."""
    if not isinstance(verdict, dict):
        return ["verdict: must be a JSON object"]
    findings: list[str] = []
    _check_unknown(verdict, _TOP_KEYS, "", findings)
    if type(verdict.get("schema")) is not int or verdict.get("schema") != 1:
        findings.append("schema: must be integer 1")
    if verdict.get("kind") != "eval-verdict":
        findings.append("kind: must be 'eval-verdict'")

    judge_kind = _validate_judge(verdict.get("judge"), findings)
    _validate_case_ref(verdict.get("case"), findings)
    _validate_subject(verdict.get("subject"), judge_kind, findings)
    cases._validate_expected(verdict.get("expected"), findings)
    _validate_answer(verdict.get("answer"), verdict.get("expected"), findings)
    if "detail" in verdict and not _nonempty_str(verdict["detail"]):
        findings.append("detail: must be a nonempty string")
    _validate_evidence(verdict.get("evidence"), judge_kind, findings)

    if "judged_at" not in verdict:
        findings.append("judged_at: required")
    elif verdict["judged_at"] is None:
        if judge_kind != "recorded":
            findings.append("judged_at: null is allowed only for recorded verdicts")
    elif not valid_utc_time(verdict["judged_at"]):
        findings.append("judged_at: must be whole-second UTC YYYY-MM-DDTHH:MM:SSZ")

    try:
        encoded = canonical(verdict).encode("utf-8")
    except (TypeError, ValueError):
        findings.append("verdict: not canonically JSON-serializable")
    else:
        if len(encoded) > MAX_LINE:
            findings.append(f"verdict: canonical UTF-8 encoding exceeds {MAX_LINE}-byte limit")
    return findings


def expected_class(verdict: dict, case: cases.Case) -> str:
    """Evidence class required by spec §6 for `verdict` judged against `case`."""
    kind = verdict["judge"]["kind"]
    if kind == "check":
        has_query = any(item.get("kind") == "query" for item in case.data["inputs"])
        return "inferred" if has_query else "observed"
    if kind == "model":
        return "inferred"
    return "claimed"


def check_against_case(verdict: dict, case: cases.Case) -> list[str]:
    """Verify verdict matches its case id, revision, digest, subject kind, expected copy, judge kind and class."""
    findings: list[str] = []
    if verdict["case"]["id"] != case.id:
        findings.append("case.id: does not match case file id")
    if verdict["case"]["revision"] != case.revision:
        findings.append("case.revision: does not match case blob id")
    if verdict["case"]["digest"] != case.digest:
        findings.append("case.digest: does not match case frontmatter digest")
    if verdict["subject"]["kind"] != case.data["subject"]["kind"]:
        findings.append("subject.kind: does not match case subject.kind")
    if (verdict["expected"] != case.data["expected"]
            or canonical(verdict["expected"]) != canonical(case.data["expected"])):
        findings.append("expected: must be an exact copy of case expected")
    case_judge_kind = case.data["judge"]["kind"]
    verdict_judge_kind = verdict["judge"]["kind"]
    if verdict_judge_kind not in ALLOWED_JUDGES[case_judge_kind]:
        findings.append(
            f"judge.kind: '{verdict_judge_kind}' is not allowed for a '{case_judge_kind}' case")
    wanted_class = expected_class(verdict, case)
    if verdict["evidence"]["class"] != wanted_class:
        findings.append(f"evidence.class: expected '{wanted_class}' for this judge and case")
    return findings


def _strict_json_loads(raw: bytes, label: str) -> object:
    def no_dups(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"{label}: duplicate JSON key")
            obj[key] = value
        return obj

    def reject_constant(token):
        raise ValueError(f"{label}: invalid JSON constant {token}")

    try:
        text = raw.decode("utf-8")
        return json.loads(text, object_pairs_hook=no_dups, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label}: invalid JSON") from error


def parse_run(data: bytes) -> dict:
    """Parse and validate an `eval-run` 1 JSON document; raise ValueError on any violation."""
    parsed = _strict_json_loads(data, "eval-run")
    if not isinstance(parsed, dict):
        raise ValueError("eval-run: must be a JSON object")
    if set(parsed) != _RUN_KEYS:
        missing = sorted(_RUN_KEYS - set(parsed))
        extra = sorted(set(parsed) - _RUN_KEYS)
        parts = []
        if missing:
            parts.append(f"missing keys: {', '.join(missing)}")
        if extra:
            parts.append(f"unknown keys: {', '.join(extra)}")
        raise ValueError(f"eval-run: {'; '.join(parts)}")
    if type(parsed["schema"]) is not int or parsed["schema"] != 1:
        raise ValueError("eval-run.schema: must be integer 1")
    if parsed["kind"] != "eval-run":
        raise ValueError("eval-run.kind: must be 'eval-run'")
    if not _nonempty_str(parsed["command"]):
        raise ValueError("eval-run.command: must be a nonempty string")
    if not _nonempty_str(parsed["cwd"]):
        raise ValueError("eval-run.cwd: must be a nonempty string")
    version_findings: list[str] = []
    _validate_version_list(parsed["version"], "eval-run.version", version_findings)
    if version_findings:
        raise ValueError(version_findings[0])
    if parsed["exit"] is not None and type(parsed["exit"]) is not int:
        raise ValueError("eval-run.exit: must be an integer or null")
    if not valid_utc_time(parsed["started_at"]):
        raise ValueError("eval-run.started_at: must be whole-second UTC YYYY-MM-DDTHH:MM:SSZ")
    if not valid_utc_time(parsed["ended_at"]):
        raise ValueError("eval-run.ended_at: must be whole-second UTC YYYY-MM-DDTHH:MM:SSZ")
    if not isinstance(parsed["stdout"], str):
        raise ValueError("eval-run.stdout: must be a string")
    if not isinstance(parsed["stderr"], str):
        raise ValueError("eval-run.stderr: must be a string")
    return parsed


def check_run(verdict: dict, run: dict) -> list[str]:
    """Verify an `eval-run` 1 object matches the verdict's command, version set and end time."""
    findings: list[str] = []
    if run["command"] != verdict["judge"]["identity"]:
        findings.append("eval-run.command: does not match verdict judge.identity")
    if set(run["version"]) != set(verdict["subject"]["version"]):
        findings.append("eval-run.version: does not match verdict subject.version set")
    if run["ended_at"] != verdict["judged_at"]:
        findings.append("eval-run.ended_at: does not match verdict judged_at")
    return findings
