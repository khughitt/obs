"""Bounded local collection of relay observer envelopes."""

import json
import os
from pathlib import Path
import re
import select
import stat
import time

from obs.state import private, state_directory


MAX_RECORD_BYTES = 16 * 1024
KINDS = {"session-start", "prompt", "before-tool", "activity", "idle",
         "needs-input", "needs-approval", "turn-end", "turn-error", "session-end"}
HARNESSES = {"claude-code", "codex", "opencode"}


def read_envelope(fd: int) -> dict:
    """Read one EOF-terminated envelope, with a 100 ms total input budget."""
    deadline = time.monotonic() + 0.1
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise TimeoutError("observer stdin did not finish within 100 ms")
        chunk = os.read(fd, MAX_RECORD_BYTES + 1 - len(data))
        if not chunk:
            return json.loads(data.decode("utf-8"))
        data.extend(chunk)
        if len(data) > MAX_RECORD_BYTES:
            raise ValueError("observer input exceeds 16 KiB")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _integer(value):
    return type(value) is int and 0 <= value <= 9007199254740991


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError("invalid observer fields")


def _qualified(value):
    if not _text(value):
        return False
    harness, separator, session = value.partition(":")
    return bool(separator) and harness in HARNESSES and _text(session)


def validate_envelope(envelope: dict) -> None:
    """Allow only relay's reduced observer fields, never raw tool input."""
    _fields(envelope, ("schema", "type", "subscriber", "event", "registry", "changed", "reaped"))
    if (type(envelope["schema"]) is not int or envelope["schema"] != 1
            or envelope["type"] not in ("event", "reconcile")
            or not _text(envelope["subscriber"]) or type(envelope["changed"]) is not bool
            or not isinstance(envelope["reaped"], list)
            or not all(_qualified(item) for item in envelope["reaped"])):
        raise ValueError("invalid observer envelope")
    registry = envelope["registry"]
    _fields(registry, ("generation", "revision"))
    generation, revision = registry["generation"], registry["revision"]
    if generation is None:
        if revision is not None:
            raise ValueError("invalid registry revision")
    elif (not isinstance(generation, str)
          or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", generation, re.I)
          or not _integer(revision)):
        raise ValueError("invalid registry identity")
    event = envelope["event"]
    if envelope["type"] == "reconcile":
        if event is not None:
            raise ValueError("reconcile must have no event")
        return
    _fields(event, ("schema", "kind", "harness", "nativeEvent", "agentId", "sessionId", "cwd", "tool"), ("stopHookActive",))
    if (type(event["schema"]) is not int or event["schema"] != 1
            or not _text(event["kind"]) or event["kind"] not in KINDS
            or not _text(event["harness"]) or event["harness"] not in HARNESSES
            or not _text(event["sessionId"]) or not _text(event["nativeEvent"])
            or event["agentId"] != f'{event["harness"]}:{event["sessionId"]}'
            or not _text(event["cwd"]) or not os.path.isabs(event["cwd"])
            or ("stopHookActive" in event and type(event["stopHookActive"]) is not bool)):
        raise ValueError("invalid event identity or metadata")
    if event["kind"] == "before-tool":
        _fields(event["tool"], ("name",))
        if not _text(event["tool"]["name"]):
            raise ValueError("invalid tool name")
    elif event["tool"] is not None:
        raise ValueError("unexpected tool")


def append_event(state_dir: Path, envelope: dict, received_at: int) -> None:
    validate_envelope(envelope)
    if not _integer(received_at):
        raise ValueError("invalid receipt timestamp")
    record = {"schema": 1, "received_at": received_at, "envelope": envelope}
    data = (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError("event record exceeds 16 KiB")
    directory = state_directory(state_dir)
    try:
        fd = os.open("events.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        private(info, 0o600)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("event log must be a regular file with one link")
        # One local append; short writes remain evidence gaps for the reader.
        if os.write(fd, data) != len(data):
            raise OSError("short event write")
    finally:
        os.close(fd)
