"""Bounded incremental live readers over the readers obs's index already uses.

Codex rollouts and Claude Code transcripts go through the pinned decoder (`IndexClient`) and `IndexAdapter`. Nothing
here parses a harness layout: `next_newline` is a raw byte search for `b"\\n"`.

Every unit of work is admitted before it starts, against the caller's `Deadline` less a
publish reserve, because a slice's read, decode and parse cannot be interrupted. The one
interruptible step, a decoder request, also carries a whole-request `until`.
"""

import copy
from dataclasses import dataclass, field
import subprocess
from pathlib import Path
import time

from obs.decoder import DecoderError
from obs.harness import stores
from obs.decoder.index import DeadlineExceeded, IndexClient, SourceParseError
from obs.harness.index import IndexAdapter
from obs.index import db
from obs.observer.reconcile import Deadline

MB = 1_048_576
SCAN_CHUNK = 1 << 16
PARSE_ERROR_MAX = 200


def _error_message_text(text: str) -> str:
    return text if len(text) <= PARSE_ERROR_MAX else f"{text[:PARSE_ERROR_MAX - 1]}…"


@dataclass
class Increment:
    """What one read added. `responses` holds `(response_id, at_ms, tokens, context_tokens)`
    with `tokens = context_tokens + output_tokens`; a response read again (a Claude request
    flushed at the end of one read and continued in the next) carries the same id, and its
    later tuple supersedes the earlier one. `sessions` holds `(session_id, parent_session)`
    for every session the file's state knows. `state` and `end_offset` are the resume point;
    `at_eof` means every complete record has been read. `restart` asks the caller to drop
    the file's earlier output and read again from offset 0. Empty `state` means the
    checkpoint was replaced. Nonempty `state` seeds a producer-requested replay.
    `oversized` reports a record no cycle could admit (the caller lists the file as
    `record_too_large`); `cancelled` reports a decoder request ended at its deadline;
    `over_budget` reports a read the cycle's whole read allowance could not admit, though a
    full cycle could (the caller counts it toward `starve_cycles`). `parse_error` reports a
    Codex read stopped by invalid source facts (`"<type>: <message> at offset <slice offset>"`, `<message>` capped
    at `PARSE_ERROR_MAX` characters): the whole
    read is discarded, and `state` and `end_offset` are the caller's own."""
    responses: list[tuple[str, int, int, int]] = field(default_factory=list)
    sessions: list[tuple[str, str | None]] = field(default_factory=list)
    rate_samples: list[dict] = field(default_factory=list)
    state: dict = field(default_factory=dict)
    end_offset: int = 0
    at_eof: bool = False
    restart: bool = False
    oversized: bool = False
    cancelled: bool = False
    over_budget: bool = False
    parse_error: str | None = None


def next_newline(path: Path, start: int, limit: int, deadline: Deadline, reserve_s: float,
                 chunk: int) -> int | None | tuple[str, int]:
    """The offset just past the first `b"\\n"` in `[start, limit)`; None when none lies there
    (a partial final line when `limit` is the file size); or `("deadline", scanned_to)` when
    the deadline leaves no more than `reserve_s`, with `[start, scanned_to)` newline-free."""
    position = start
    with open(path, "rb", buffering=0) as handle:
        handle.seek(start)
        while position < limit:
            if deadline.remaining() <= reserve_s:
                return ("deadline", position)
            data = handle.read(min(chunk, limit - position))
            if not data:
                return None
            found = data.find(b"\n")
            if found >= 0:
                return position + found + 1
            position += len(data)
    return None


def _cost(n: int, s_per_mb: float, admit_factor: float) -> float:
    return n / MB * s_per_mb * admit_factor


def _turn(row: dict) -> tuple[str, int, int, int]:
    context = row["context_tokens"]
    return (row["response_id"], row["at_ms"], context + row["output_tokens"], context)


def _latest(responses: dict, row: dict) -> None:
    turn = _turn(row)
    responses[turn[0]] = turn


class _Bounded:
    """The client as `IndexAdapter` sees it, with every request bounded by `until`."""

    def __init__(self, client, until, *, append_only=False):
        self.client, self.until, self.append_only = client, until, append_only

    def events(self, source, *, harness=None):
        return self.client.events(source, until=self.until, harness=harness, append_only=self.append_only)

    @property
    def metadata(self):
        return self.client.metadata

    @property
    def checkpoint(self):
        return self.client.checkpoint

    @property
    def restart(self):
        return self.client.restart


class _DecoderSession:
    """One lazily started `IndexClient` reading transcripts incrementally from
    `state["decoder"]`, as the index does. A request the deadline ends kills the decoder;
    the next read starts a new one."""

    def __init__(self, env: dict, checkout: Path, revision: str, roots: list[dict]):
        self.env, self.checkout, self.revision, self.roots = env, Path(checkout), revision, roots
        self.client = None

    def close(self, exc_type=None, exc=None, traceback=None):
        client, self.client = self.client, None
        if client is not None:
            client.__exit__(exc_type, exc, traceback)

    def open(self):
        if self.client is None:
            self.client = IndexClient(self.env, self.checkout, self.revision, roots=self.roots, harnesses=stores.HARNESSES)
            self.client.__enter__()
        return self.client


class ClaudeReader:
    """Read a Claude Code transcript incrementally through the pinned decoder."""

    def __init__(self, env, checkout, revision, roots, *, declaration):
        self._session = _DecoderSession(env, checkout, revision, roots)
        self.declaration = declaration

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._session.close(*exc)

    def read(self, path: Path, source: dict, state: dict, deadline: Deadline, reserve_s: float,
             est_seconds: float) -> Increment:
        """Read `source` from its checkpoint, when the caller's `est_seconds` fits what the
        deadline leaves after `reserve_s`; otherwise return no progress. The returned state is
        never the caller's object."""
        if source["path"] != str(path):
            raise ValueError(f"source {source['path']} is not {path}")
        previous = (state.get("decoder") or {}).get("next_offset", 0)
        start = time.monotonic()
        allowance = deadline.remaining() - reserve_s
        if allowance <= 0 or est_seconds > allowance:
            return Increment(state=copy.deepcopy(state), end_offset=previous)
        working = copy.deepcopy(state)
        adapter = IndexAdapter(_Bounded(self._session.open(), start + allowance), source,
                               declaration=self.declaration, harness="claude-code")
        responses = {}
        try:
            for row in adapter.parse([], working):
                if row["table"] == "turns":
                    _latest(responses, row)
        except DeadlineExceeded as error:
            self._session.close(type(error), error, error.__traceback__)
            return Increment(state=copy.deepcopy(state), end_offset=previous, cancelled=True)
        except db.Restart as restart:
            return Increment(state={"restarted": True, **restart.state}, end_offset=0,
                             restart=True)
        except BaseException as error:
            self._session.close(type(error), error, error.__traceback__)
            raise
        return Increment(list(responses.values()),
                         [(row["session_id"], row["parent_session"])
                          for row in adapter.session_rows(working)],
                         [], working, working["decoder"]["next_offset"], True)


class CodexReader:
    """Read admitted Codex rollout slices through the pinned decoder."""

    def __init__(self, env, checkout, revision, roots, *, declaration):
        self._session = _DecoderSession(env, checkout, revision, roots)
        self.declaration = declaration

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._session.close(*exc)

    def read(self, path: Path, offset: int, state: dict, deadline: Deadline, slice_bytes: int,
             reserve_s: float, s_per_mb: float, admit_factor: float,
             cycle_seconds: float, *, allowance: float, info=None) -> Increment:
        """Read admitted newline-bounded spans with a single pinned decoder process."""
        if offset > 0 and "decoder" not in state:
            raise ValueError("Codex resume offset requires decoder state")
        full = cycle_seconds - reserve_s
        if _cost(slice_bytes, s_per_mb, admit_factor) > full:
            raise ValueError(f"a {slice_bytes}-byte slice cannot be admitted within one cycle")
        start_offset, caller_state = offset, state
        state = copy.deepcopy(state)
        scan = state.get("scan")
        if scan is not None and scan["offset"] != offset:
            raise ValueError(f"scan state is for offset {scan['offset']}, not {offset}")
        info = path.stat() if info is None else info
        size = info.st_size
        # A file shorter than where reading or a newline scan stopped was replaced: read it again.
        if size < offset or (scan is not None and size < scan["scanned_to"]):
            return Increment(restart=True)
        responses, samples = {}, []
        sessions = [(row["session_id"], row["parent_session"])
                    for row in state.get("consumer", {}).get("sessions", {}).values()]

        def done(at_eof, oversized=False, over_budget=False):
            return Increment(list(responses.values()), sessions, samples, state,
                             offset, at_eof, oversized=oversized,
                             over_budget=over_budget)

        while offset < size:
            scan = state.get("scan")
            found = next_newline(path, scan["scanned_to"] if scan else offset, size, deadline,
                                 reserve_s, SCAN_CHUNK)
            if found is None:
                if path.stat().st_size < size:
                    raise DecoderError("Codex source shrank during newline scan")
                state["scan"] = {"offset": offset, "scanned_to": size}
                return done(True)
            if isinstance(found, tuple):
                state["scan"] = {"offset": offset, "scanned_to": found[1]}
                return done(False)
            # [offset, found - 1) holds no newline; a later scan starts at the newline itself.
            state["scan"] = {"offset": offset, "scanned_to": found - 1}
            end = max(found, min(size, offset + slice_bytes))
            cost = _cost(end - offset, s_per_mb, admit_factor)
            if cost > full:
                return done(False, oversized=True)
            remaining = deadline.remaining() - reserve_s
            if cost > remaining:
                return done(False, over_budget=offset == start_offset and cost > allowance)
            source = {"path": str(path), "size": end,
                      "identity": {"device": info.st_dev, "inode": info.st_ino}}
            until = time.monotonic() + remaining
            adapter = IndexAdapter(_Bounded(self._session.open(), until, append_only=True), source,
                                   declaration=self.declaration, harness="codex")
            try:
                for row in adapter.parse([], state):
                    if row["table"] == "turns":
                        _latest(responses, row)
                sessions = [(row["session_id"], row["parent_session"]) for row in adapter.session_rows(state)]
            except db.Restart as restart:
                seed = {"restarted": True, **restart.state} if restart.state else {}
                return Increment(state=seed, restart=True)
            except SourceParseError as error:
                message = f"{error.error_type}: {_error_message_text(error.error_message)} at offset {offset}"
                return Increment(state=copy.deepcopy(caller_state), end_offset=start_offset, parse_error=message)
            except DeadlineExceeded as error:
                self._session.close(type(error), error, error.__traceback__)
                return Increment(state=copy.deepcopy(caller_state), end_offset=start_offset, cancelled=True)
            except (DecoderError, OSError, subprocess.SubprocessError):
                raise
            except Exception as error:
                self._session.close(type(error), error, error.__traceback__)
                message = f"{type(error).__name__}: {_error_message_text(str(error))} at offset {offset}"
                return Increment(state=copy.deepcopy(caller_state), end_offset=start_offset, parse_error=message)
            position = state["decoder"]["next_offset"]
            if position < found:
                raise DecoderError(f"Decoder checkpoint precedes a complete line at offset {offset}")
            samples.extend(adapter.rate_samples)
            state.pop("scan")
            offset = position
        return done(True)
