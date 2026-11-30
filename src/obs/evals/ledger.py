"""Locked private append-only ledger (`eval-verdicts.jsonl`) for eval verdicts."""

import fcntl
import hashlib
import os
from pathlib import Path
import stat
import subprocess

from obs import state
from obs.evals import _verdicts as verdicts
from obs.evals import cases
from obs.work import names

FILE = "eval-verdicts.jsonl"
LOCK = "eval-verdicts.lock"
MAX_LINE = verdicts.MAX_LINE


class RecordError(ValueError):
    """Refusal of a verdict batch; names the offending line without echoing input values."""


def _check_private_regular(fd: int, label: str) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"{label}: must be a regular file with one link")
    state.private(info, 0o600)


def _open_private_dir_readonly(path: Path) -> int | None:
    path = path.absolute()
    if not path.exists():
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        state.private(os.fstat(fd), 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _split_jsonl(text: str) -> list[str]:
    """Split JSONL text strictly on LF (stripping optional CR), never on U+2028/U+0085."""
    if not text:
        return []
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [part[:-1] if part.endswith("\r") else part for part in parts]


def _read_ledger_fd(dir_fd: int, path: Path) -> list[dict]:
    try:
        fd = os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "rb") as stream:
        _check_private_regular(stream.fileno(), str(path))
        raw = stream.read()
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        line_no = raw.count(b"\n") + 1
        raise ValueError(f"{path}:{line_no}: last line is torn (no final newline); repair it before reading")
    rows: list[dict] = []
    for number, raw_line in enumerate(raw[:-1].split(b"\n"), 1):
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line.strip():
            continue
        try:
            obj = verdicts._strict_json_loads(raw_line, f"{path}:{number}")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        findings = verdicts.validate_verdict(obj)
        if findings:
            raise ValueError(f"{path}:{number}: {findings[0]}")
        rows.append(obj)
    return rows


def _read_regular_file(path_str: str, loc: str) -> bytes:
    """Open `path_str` via O_NOFOLLOW directory handles and O_NONBLOCK; require S_ISREG before reading."""
    path = Path(path_str)
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise RecordError(f"{loc}: file path must be normalized and absolute")
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise RecordError(f"{loc}: file ref must be a regular file")
            return stream.read()
    except RecordError:
        raise
    except OSError:
        raise RecordError(f"{loc}: file ref unavailable, symlinked, or not a regular file") from None
    finally:
        os.close(directory)


def _resolve_inputs(parsed_lines: list[tuple[int, dict]], env: dict, run) -> dict[str, dict]:
    needed: set[str] = set()
    for _line_no, obj in parsed_lines:
        needed.add(obj["case"]["project"])
        for ref in obj["evidence"]["refs"]:
            if ref["kind"] == "task":
                needed.add(ref["ref"])
            elif ref["kind"] == "commit":
                repo = ref["ref"].split("@", 1)[0]
                if repo != "records":
                    needed.add(repo)
    try:
        resolved, _warnings = names.resolve(needed, env, run=run)
    except names.NamesError as error:
        raise RecordError(f"tasks resolve failed: {error}") from error
    return resolved


def _check_resolved(parsed_lines: list[tuple[int, dict]], resolved: dict[str, dict]) -> dict[str, str]:
    checkouts: dict[str, str] = {}
    for line_no, obj in parsed_lines:
        project = obj["case"]["project"]
        answer = resolved.get(project, {})
        if answer.get("status") != "resolved" or answer.get("kind") != "prefix":
            raise RecordError(f"line {line_no}: case.project '{project}' is not a registered project")
        if answer["prefix"] != project:
            raise RecordError(
                f"line {line_no}: case.project '{project}' is an alias; use canonical prefix '{answer['prefix']}'")
        entry = answer.get("entry")
        checkout = entry.get("checkout") if isinstance(entry, dict) else None
        if not isinstance(checkout, str) or not checkout.strip():
            raise RecordError(f"line {line_no}: case.project '{project}' has no registered checkout")
        checkouts[project] = checkout

        for idx, ref in enumerate(obj["evidence"]["refs"]):
            if ref["kind"] == "task":
                tid = ref["ref"]
                ans = resolved.get(tid, {})
                if ans.get("status") != "resolved" or ans.get("kind") != "id":
                    raise RecordError(f"line {line_no}: evidence.refs[{idx}].ref '{tid}' is not a registered task id")
                if ans["id"] != tid:
                    raise RecordError(
                        f"line {line_no}: evidence.refs[{idx}].ref '{tid}' is an alias; "
                        f"use canonical id '{ans['id']}'")
            elif ref["kind"] == "commit":
                repo = ref["ref"].split("@", 1)[0]
                if repo == "records":
                    continue
                ans = resolved.get(repo, {})
                if ans.get("status") != "resolved" or ans.get("kind") != "prefix":
                    raise RecordError(f"line {line_no}: evidence.refs[{idx}].ref repo '{repo}' is not registered")
                if ans["prefix"] != repo:
                    raise RecordError(
                        f"line {line_no}: evidence.refs[{idx}].ref repo '{repo}' is an alias; "
                        f"use canonical prefix '{ans['prefix']}'")
    return checkouts


def _read_case_blob(checkout: str, revision: str, env: dict, run, line_no: int, project: str) -> bytes:
    try:
        done = run(["git", "--no-replace-objects", "-C", checkout, "cat-file", "blob", revision],
                   capture_output=True, env=env, timeout=60)
    except (OSError, subprocess.SubprocessError):
        raise RecordError(f"line {line_no}: git cat-file failed for {project} case.revision {revision}") from None
    if done.returncode != 0:
        raise RecordError(f"line {line_no}: case.revision {revision} not found in {project} checkout")
    return done.stdout


def load(state_dir: Path) -> list[dict]:
    """Read every verdict in ledger order under a shared lock on the lock file."""
    dir_fd = _open_private_dir_readonly(state_dir)
    if dir_fd is None:
        return []
    try:
        lock_fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
        try:
            _check_private_regular(lock_fd, str(state_dir / LOCK))
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
            try:
                return _read_ledger_fd(dir_fd, state_dir / FILE)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    finally:
        os.close(dir_fd)


def record(state_dir: Path, text: str, env: dict, *, run=subprocess.run) -> dict:
    """Validate, bind against cases/files, deduplicate, and append a JSONL batch under an exclusive lock."""
    dir_fd = state.state_directory(state_dir)
    try:
        lock_fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
        try:
            _check_private_regular(lock_fd, str(state_dir / LOCK))
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                existing_rows = _read_ledger_fd(dir_fd, state_dir / FILE)

                parsed_lines: list[tuple[int, dict]] = []
                for line_no, raw_line in enumerate(_split_jsonl(text), 1):
                    if not raw_line.strip():
                        continue
                    raw_bytes = raw_line.encode("utf-8")
                    if len(raw_bytes) > MAX_LINE:
                        raise RecordError(f"line {line_no}: line exceeds {MAX_LINE}-byte limit")
                    try:
                        obj = verdicts._strict_json_loads(raw_bytes, f"line {line_no}")
                    except ValueError:
                        raise RecordError(f"line {line_no}: invalid JSON") from None
                    findings = verdicts.validate_verdict(obj)
                    if findings:
                        raise RecordError(f"line {line_no}: {findings[0]}")
                    parsed_lines.append((line_no, obj))

                if not parsed_lines:
                    return {"appended": 0, "duplicates": 0}

                resolved = _resolve_inputs(parsed_lines, env, run)
                checkouts = _check_resolved(parsed_lines, resolved)

                blob_cache: dict[tuple[str, str], bytes] = {}
                file_cache: dict[str, bytes] = {}
                for line_no, obj in parsed_lines:
                    project = obj["case"]["project"]
                    revision = obj["case"]["revision"]
                    checkout = checkouts[project]
                    cache_key = (checkout, revision)
                    if cache_key not in blob_cache:
                        blob_cache[cache_key] = _read_case_blob(checkout, revision, env, run, line_no, project)
                    parsed_case, case_findings = cases.parse_case(blob_cache[cache_key], obj["case"]["id"])
                    if parsed_case is None:
                        raise RecordError(f"line {line_no}: case blob invalid: {case_findings[0]}")
                    case_mismatches = verdicts.check_against_case(obj, parsed_case)
                    if case_mismatches:
                        raise RecordError(f"line {line_no}: {case_mismatches[0]}")

                    for idx, ref in enumerate(obj["evidence"]["refs"]):
                        if ref["kind"] != "file":
                            continue
                        loc = f"line {line_no}: evidence.refs[{idx}]"
                        ref_path = ref["ref"]
                        if ref_path not in file_cache:
                            file_cache[ref_path] = _read_regular_file(ref_path, loc)
                        raw = file_cache[ref_path]
                        if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
                            raise RecordError(f"{loc}.sha256: file digest mismatch")
                        if obj["judge"]["kind"] == "check" and ref["role"] == "run":
                            try:
                                run_obj = verdicts.parse_run(raw)
                            except ValueError as error:
                                raise RecordError(f"line {line_no}: {error}") from error
                            run_findings = verdicts.check_run(obj, run_obj)
                            if run_findings:
                                raise RecordError(f"line {line_no}: {run_findings[0]}")

                seen = {verdicts.canonical(row) for row in existing_rows}
                to_append: list[str] = []
                duplicates = 0
                for _line_no, obj in parsed_lines:
                    canon = verdicts.canonical(obj)
                    if canon in seen:
                        duplicates += 1
                    else:
                        seen.add(canon)
                        to_append.append(canon)

                if to_append:
                    ledger_path = state_dir / FILE
                    fd = os.open(FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 0o600, dir_fd=dir_fd)
                    try:
                        _check_private_regular(fd, str(ledger_path))
                        size = os.fstat(fd).st_size
                        if size and os.pread(fd, 1, size - 1) != b"\n":
                            line = os.pread(fd, size, 0).count(b"\n") + 1
                            raise ValueError(
                                f"{ledger_path}:{line}: last line is torn (no final newline); repair it before appending")
                        os.fchmod(fd, 0o600)
                        payload = "".join(line + "\n" for line in to_append).encode("utf-8")
                        while payload:
                            payload = payload[os.write(fd, payload):]
                        os.fsync(fd)
                    finally:
                        os.close(fd)

                return {"appended": len(to_append), "duplicates": duplicates}
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    finally:
        os.close(dir_fd)
