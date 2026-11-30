"""The append-only environment ledger (`<state_dir>/environment.jsonl`): host samples and
session stamps, appended one canonical JSON line at a time under an exclusive lock and read
back by complete lines from a resumable cursor. It is never rewritten, truncated or
repaired; a damaged line is reported, never fixed.

Both sides lock the ledger file itself (an append holds `LOCK_EX`, a read `LOCK_SH`), so a
read excludes an append without creating a lock file of its own. Records arrive built:
`append` validates their shape but never rewrites their contents, so the producer stores
paths under `$HOME` home-relative."""

import contextlib
import dataclasses
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import time

from obs.environment._resolver import KEY_FIELDS
from obs.state import private, state_directory

FILE = "environment.jsonl"
SCHEMA = 1
KINDS = ("host_sample", "session_stamp")
_POLL_S = 0.01
_BLOCK_SIZE = 1 << 20
_SHA256 = re.compile(r"[0-9a-f]{64}")


class LockTimeout(RuntimeError):
    """The ledger's lock was not acquired within the timeout."""


class LedgerReplaced(RuntimeError):
    """The ledger is not the file, or no longer has the prefix, a cursor was taken from."""


@dataclasses.dataclass(frozen=True)
class Cursor:
    """A position after a complete line: the file's identity, the offset and a digest of
    every byte before it."""
    device: int
    inode: int
    offset: int
    prefix_sha256: str


@dataclasses.dataclass(frozen=True)
class Batch:
    """The complete lines after a cursor: `records` as ((offset, record), ...),
    `diagnostics` as ({"kind": "damaged_line", "offset"}, ...), and the cursor to resume
    from. `pending_tail` says bytes after the last newline were left for a later read;
    `next` is None only when there is no ledger."""
    records: tuple
    diagnostics: tuple
    next: Cursor | None
    pending_tail: bool


def path(state_dir: Path) -> Path:
    return Path(state_dir) / FILE


def _canonical(record) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(record) -> str:
    """The sha256 of the record's canonical JSON, as `same_as` names it."""
    return hashlib.sha256(_canonical(record)).hexdigest()


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _identity_error(identity, where):
    """Why `identity` is not a resolver identity: a known kind with every field its comparison
    uses, and a runtime, when present, that is one too."""
    if not isinstance(identity, dict) or identity.get("kind") not in KEY_FIELDS:
        return f"{where} must be an identity with a known kind"
    missing = [field for field in KEY_FIELDS[identity["kind"]] if field not in identity]
    if missing:
        return f"{where} lacks {', '.join(missing)}"
    if "runtime" in identity:
        return _identity_error(identity["runtime"], f"{where}.runtime")
    return None


def _resolved_error(entry, where):
    """Why `entry` is not a resolved name: {name, status, winner, skipped, shadowed}, with a
    winner, carrying the `dir` it was found in, exactly when the status is `found`."""
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"]:
        return f"{where} entries need a non-empty name"
    if entry.get("status") not in ("found", "not_found"):
        return f"{where} entries need a status of found or not_found"
    if not isinstance(entry.get("skipped"), list) or not isinstance(entry.get("shadowed"), list):
        return f"{where} entries need skipped and shadowed lists"
    winner = entry.get("winner")
    if entry["status"] == "not_found":
        return None if winner is None else f"{where} entries not found carry no winner"
    if not isinstance(winner, dict) or not isinstance(winner.get("dir"), str):
        return f"{where} entries found need a winner with its dir"
    return _identity_error(winner, f"{where} winner")


def _skill_error(entry):
    if not isinstance(entry, dict) or entry.get("namespace") != "skill" \
            or not isinstance(entry.get("dir"), str) or not isinstance(entry.get("name"), str):
        return "skills entries need namespace skill, dir and name"
    return _identity_error(entry.get("identity"), "skills identity")


def _results_error(results):
    if not isinstance(results, dict) or not all(isinstance(results.get(key), list)
                                                for key in ("tools", "skills", "declared")):
        return "results must carry tools, skills and declared lists"
    errors = (*(_resolved_error(entry, key) for key in ("tools", "declared") for entry in results[key]),
              *(_skill_error(entry) for entry in results["skills"]))
    return next((error for error in errors if error is not None), None)


def _reflog_error(reflog):
    if not isinstance(reflog, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("checkout"), str)
            and isinstance(entry.get("new"), str) and type(entry.get("at_s")) is int
            and isinstance(entry.get("message"), str) for entry in reflog):
        return "reflog must be a list of {checkout, new, at_s, message}"
    return None


def _shape_error(record):
    """Why `record` is not a schema 1 record, or None: every field a reader or the index load
    uses is checked, down to each results entry and reflog event. Fields beyond the required
    ones are allowed."""
    if not isinstance(record, dict):
        return "not an object"
    if type(record.get("schema")) is not int or record["schema"] != SCHEMA:
        return f"schema must be {SCHEMA}"
    if record.get("kind") not in KINDS:
        return f"kind must be one of {', '.join(KINDS)}"
    if not isinstance(record.get("host"), str) or not record["host"]:
        return "host must be a non-empty string"
    if type(record.get("observed_at_ms")) is not int:
        return "observed_at_ms must be an integer"
    sampler = record.get("sampler")
    if not isinstance(sampler, dict) or not isinstance(sampler.get("revision"), str) \
            or type(sampler.get("dirty")) is not bool:
        return "sampler must be {revision: string, dirty: boolean}"
    if not isinstance(record.get("config_sha256"), str) or not _SHA256.fullmatch(record["config_sha256"]):
        return "config_sha256 must be a sha256 hex digest"
    if ("results" in record) == ("same_as" in record):
        return "exactly one of results and same_as is required"
    if "results" in record:
        error = _results_error(record["results"])
        if error is not None:
            return error
    elif not isinstance(record["same_as"], str) or not _SHA256.fullmatch(record["same_as"]):
        return "same_as must be a sha256 hex digest"
    if record["kind"] == "host_sample" or "reflog" in record:
        error = _reflog_error(record.get("reflog"))
        if error is not None:
            return error
    if record["kind"] == "session_stamp":
        if not isinstance(record.get("session_key"), str) or not record["session_key"]:
            return "session_key must be a non-empty string"
        if not _strings(record.get("path")):
            return "path must be a list of strings"
        if not isinstance(record.get("cwd"), str):
            return "cwd must be a string"
    return None


def _check_file(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError(f"{FILE} must be a regular file with one link")
    private(info, 0o600)


def _lock(fd: int, operation: int, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockTimeout(f"the {FILE} lock was not acquired within {timeout_s}s") from None
            time.sleep(_POLL_S)


def append(state_dir: Path, record: dict, *, timeout_s: float = 10) -> int:
    """Append one record and return the offset of its line; a shape failure raises
    ValueError before anything is opened."""
    error = _shape_error(record)
    if error is not None:
        raise ValueError(f"environment record: {error}")
    line = _canonical(record) + b"\n"
    directory = state_directory(Path(state_dir))
    try:
        fd = os.open(FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                     dir_fd=directory)
    finally:
        os.close(directory)
    try:
        _check_file(fd)
        _lock(fd, fcntl.LOCK_EX, timeout_s)
        offset = os.fstat(fd).st_size
        if offset and os.pread(fd, 1, offset - 1) != b"\n":
            line = b"\n" + line
            offset += 1
        while line:
            line = line[os.write(fd, line):]
        os.fsync(fd)
        return offset
    finally:
        os.close(fd)


def _open_existing(state_dir: Path):
    """The ledger opened read-only, or None when it or its directory is absent; creates
    nothing on the way."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    state_dir = Path(state_dir).absolute()
    directory = os.open(state_dir.anchor, flags)
    try:
        for part in state_dir.parts[1:]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        private(os.fstat(directory), 0o700)
        return os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    finally:
        os.close(directory)


@contextlib.contextmanager
def _reader(state_dir, timeout_s):
    fd = _open_existing(state_dir)
    try:
        if fd is not None:
            _check_file(fd)
            _lock(fd, fcntl.LOCK_SH, timeout_s)
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def _parse(raw: bytes):
    """The shape-valid record on one line, or None when it is damaged."""
    try:
        record = json.loads(raw.decode("utf-8"), parse_constant=_refuse_constant)
    except ValueError:
        return None
    if _shape_error(record) is not None:
        return None
    return record


def read(state_dir: Path, cursor: Cursor | None, *, known_full=None, timeout_s: float = 10) -> Batch:
    """The complete lines after `cursor` (from the start when None), under a shared lock.
    Raises LedgerReplaced when the cursor's file or prefix is gone, LockTimeout when the
    lock is held past `timeout_s`. `known_full` looks up digests loaded before the cursor."""
    with _reader(state_dir, timeout_s) as fd:
        if fd is None:
            if cursor is not None:
                raise LedgerReplaced(f"{FILE} is gone")
            return Batch((), (), None, False)
        info = os.fstat(fd)
        offset = cursor.offset if cursor is not None else 0
        if cursor is not None and ((cursor.device, cursor.inode) != (info.st_dev, info.st_ino)
                                   or not 0 <= offset <= info.st_size):
            raise LedgerReplaced(f"{FILE} is not the file the cursor was taken from")
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while handle.tell() < offset:
                chunk = handle.read(min(_BLOCK_SIZE, offset - handle.tell()))
                if not chunk:
                    raise LedgerReplaced(f"{FILE} is not the file the cursor was taken from")
                hasher.update(chunk)
            if cursor is not None and hasher.hexdigest() != cursor.prefix_sha256:
                raise LedgerReplaced(f"{FILE} is not the file the cursor was taken from")
            if offset and os.pread(fd, 1, offset - 1) != b"\n":
                raise ValueError("the cursor is not at the start of a line")
            data = handle.read()
    records, diagnostics, full = [], [], set()
    for raw in io.BytesIO(data):
        if not raw.endswith(b"\n"):
            break
        record = _parse(raw[:-1])
        if record is not None and "same_as" in record:
            name = record["same_as"]
            if name not in full and (known_full is None or known_full(name) is None):
                record = None
        if record is None:
            diagnostics.append({"kind": "damaged_line", "offset": offset})
        else:
            records.append((offset, record))
            if "results" in record:
                full.add(digest(record))
        hasher.update(raw)
        offset += len(raw)
    return Batch(tuple(records), tuple(diagnostics),
                 Cursor(info.st_dev, info.st_ino, offset, hasher.hexdigest()), offset < info.st_size)


def _reverse_lines(fd):
    """Complete lines newest first. The rightmost fragment has no terminating newline."""
    end, tail, complete = os.fstat(fd).st_size, b"", False
    while end:
        start = max(0, end - _BLOCK_SIZE)
        block = os.pread(fd, end - start, start) + tail
        tail, *lines = block.split(b"\n")
        offset = start + len(block)
        for raw in reversed(lines):
            offset -= len(raw) + 1
            if complete:
                yield offset + 1, raw
            complete = True
        end = start
    if complete:
        yield 0, tail


def reverse_records(state_dir, *, timeout_s=10):
    """Shape-valid records from the tail under a shared lock. The caller resolves aliases."""
    with _reader(state_dir, timeout_s) as fd:
        if fd is not None:
            for offset, raw in _reverse_lines(fd):
                record = _parse(raw)
                if record is not None:
                    yield offset, record
