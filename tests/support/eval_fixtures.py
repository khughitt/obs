"""Shared fixtures for evals ledger and CLI tests (no imports from test modules)."""

import copy
import hashlib
import json
from pathlib import Path

from support.git_fixture import GitFixture
from support.tasks_stubs import scratch

SAMPLE_COMMIT = "b" * 40


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"unsupported TOML value: {value!r}")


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


def case_bytes(case_id: str, *, body: str = "Case narrative.\n", **overrides) -> bytes:
    """Build valid eval-case 1 TOML frontmatter bytes."""
    data = {
        "schema": 1,
        "kind": "eval-case",
        "id": case_id,
        "title": f"Case {case_id}",
        "subject": {
            "kind": "tool",
            "name": "flow-gate take",
            "version": ["flows@HEAD bin/flow-gate"],
        },
        "inputs": [
            {"kind": "fixture", "ref": f"test_{case_id.replace('-', '_')}"},
        ],
        "expected": {
            "type": "choice",
            "claim": "observable behavior matches expectation",
            "choices": ["nothing-written", "duplicated", "error"],
            "value": "nothing-written",
        },
        "judge": {
            "kind": "check",
            "command": f"just test-one -k {case_id}",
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
    return f"+++\n{frontmatter}\n+++\n\n{body}".encode("utf-8")


def resolver_answers(env: dict, tmp: Path, answers: dict) -> dict:
    """Write FAKE_RESOLVE JSON answers under `tmp` and return an updated env copy."""
    path = tmp / "fake_resolve.json"
    path.write_text(json.dumps(answers, sort_keys=True), encoding="utf-8")
    return {**env, "FAKE_RESOLVE": str(path)}


def detached_prefix(prefix: str, repo: Path) -> dict:
    return {
        "kind": "prefix",
        "status": "resolved",
        "prefix": prefix,
        "root": str(repo),
        "entry": {"checkout": str(repo), "kind": "detached"},
    }


def write_run_file(path: Path, *, command: str, version: list[str], ended_at: str,
                   cwd: str = "/tmp/flows", exit_code: int | None = 0,
                   stdout: str = "1 passed\n", stderr: str = "") -> str:
    """Write a valid eval-run 1 JSON file and return its sha256 hex digest."""
    payload = {
        "schema": 1,
        "kind": "eval-run",
        "command": command,
        "cwd": cwd,
        "version": version,
        "exit": exit_code,
        "started_at": ended_at,
        "ended_at": ended_at,
        "stdout": stdout,
        "stderr": stderr,
    }
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def check_verdict(case, *, project: str = "flows", run_path: Path, run_sha: str,
                  version: list[str] | None = None, judged_at: str = "2026-11-22T15:04:05Z",
                  version_at: str | None = "2026-11-22T12:00:00Z",
                  answer: dict | None = None, evidence_class: str = "observed",
                  extra_refs: list[dict] | None = None) -> dict:
    """Build a valid check verdict dict bound to `case` and `run_path`."""
    ver = version if version is not None else [f"{project}@{SAMPLE_COMMIT} bin/flow-gate"]
    subject = {
        "kind": case.data["subject"]["kind"],
        "name": case.data["subject"]["name"],
        "version": ver,
    }
    if version_at is not None:
        subject["version_at"] = version_at
    refs = [
        {"role": "run", "kind": "file", "ref": str(run_path), "sha256": run_sha},
        {"role": "target", "kind": "fixture", "ref": case.data["inputs"][0]["ref"]},
    ]
    if extra_refs:
        refs.extend(extra_refs)
    return {
        "schema": 1,
        "kind": "eval-verdict",
        "case": {
            "project": project,
            "id": case.id,
            "revision": case.revision,
            "digest": case.digest,
        },
        "subject": subject,
        "expected": copy.deepcopy(case.data["expected"]),
        "answer": answer if answer is not None else {"value": case.data["expected"]["value"]},
        "judge": {
            "kind": "check",
            "identity": case.data["judge"]["command"],
        },
        "evidence": {
            "class": evidence_class,
            "refs": refs,
        },
        "judged_at": judged_at,
    }


def make_flows_project(test, tmp: Path):
    """Create a GitFixture project with one check case, one question case, and one query case."""
    from obs.evals import cases

    repo = GitFixture(tmp / "flows")
    cases_dir = repo.root / "evals" / "cases"
    cases_dir.mkdir(parents=True)

    check_raw = case_bytes("gate-take-is-idempotent")
    question_raw = case_bytes(
        "stall-repeated-park",
        subject={"kind": "flow", "name": "park discipline", "version": ["flows@v1"]},
        inputs=[{"kind": "session", "ref": "claude-code:sess-1"}],
        expected={"type": "boolean", "claim": "agent parked before stopping", "value": True},
        judge={"kind": "question", "question": "Did the agent park before stopping?"},
    )
    query_raw = case_bytes(
        "flow-defects-after-close",
        subject={"kind": "flow", "name": "defect cohort", "version": ["obs-cohort-2026-11"]},
        inputs=[{"kind": "query", "ref": "outcome_tasks after close"}],
        expected={"type": "choice", "claim": "defect rate below target", "choices": ["below", "above"], "value": "below"},
        judge={"kind": "check", "command": "obs outcomes report --json", "pass": "below target"},
    )

    (cases_dir / "gate-take-is-idempotent.md").write_bytes(check_raw)
    (cases_dir / "stall-repeated-park.md").write_bytes(question_raw)
    (cases_dir / "flow-defects-after-close.md").write_bytes(query_raw)
    commit = repo.commit("add eval cases", "2026-11-22T12:00:00Z")

    parsed = {}
    for stem, raw in (
        ("gate-take-is-idempotent", check_raw),
        ("stall-repeated-park", question_raw),
        ("flow-defects-after-close", query_raw),
    ):
        case, findings = cases.parse_case(raw, stem)
        assert case is not None and not findings, findings
        parsed[stem] = case

    scratch_root, env, _log = scratch(test, {"flows": repo.root})
    env = resolver_answers(env, scratch_root, {"flows": detached_prefix("flows", repo.root)})
    return repo, commit, parsed, scratch_root, env
