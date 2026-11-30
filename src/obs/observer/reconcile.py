"""Incremental reconciliation of observer evidence into task findings.

Each run consumes a bounded slice of `events.jsonl` into derived state, reads the
relay listing and the tasks shared stores once, classifies every candidate task,
and atomically replaces `state.json` (cursor plus derived state, together) and
`findings.json` (the public view). Candidates are the tasks the shared stores claim
or park now plus the associations retained from earlier runs; nothing here sweeps
session stores, and a transcript is opened only for a candidate that trips a rule,
through a path explicit indexing already mapped.
"""

from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time

from obs.work.join import claims_dir, classify, load_store, normalize_session, read_task, store_path
from obs.state import private, state_directory, write_private
from obs.work import names
from obs.work import registry

SCHEMA = 1
EVENT_BUDGET = 1024 * 1024
TAIL_BUDGET = 256 * 1024
RUN_SECONDS = 10.0
STALE_MS = 120_000
DRIFT_STALE_MS = 10_800_000
WAIT_MS = 60_000
RESOLVED_WINDOW_MS = 600_000
SESSION_RETENTION_MS = 30 * 86_400_000
STOPS_KEPT = 8
KINDS = ("stalled", "user-wait", "unknown")
LEVELS = {"session-start": "idle", "prompt": "working", "before-tool": "working",
          "activity": "working", "idle": "idle", "needs-input": "needs-input",
          "needs-approval": "needs-approval", "turn-end": "done", "turn-error": "error"}
STOP_STATES = {"done", "error", "removed"}
WAIT_STATES = {"needs-input", "needs-approval"}


class Busy(RuntimeError):
    """Another reconcile run holds the lock."""


class Deadline:
    """One monotonic budget shared by subprocesses and the checks between reads."""

    def __init__(self, seconds=RUN_SECONDS, clock=time.monotonic):
        self.clock = clock
        self.end = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self.end - self.clock())

    def expired(self) -> bool:
        return self.clock() >= self.end


def empty_state() -> dict:
    return {"schema": SCHEMA, "cursor": {"offset": 0, "window_start": None, "runs": 0},
            "registry": {"generation": None, "revision": None, "resets": 0},
            "sessions": {}, "associations": {}, "episodes": {}}


# --- event reduction -------------------------------------------------------------

def _session(state: dict, key: str) -> dict:
    return state["sessions"].setdefault(key, {
        "state": "absent", "at": None, "generation": None, "revision": None,
        "terminal": None, "wait_since": None, "wait_state": None, "stops": [],
        "resumed_at": None, "coverage_lost": False,
    })


def _transition(session: dict, level: str, at: int, source: str) -> None:
    previous = session["state"]
    if level == "idle":
        # OpenCode idle reduces against the prior state: error persists, active ends.
        level = "error" if previous == "error" else "done" if previous == "working" else "idle"
    if level in WAIT_STATES:
        if session.get("wait_state") != level:
            session["wait_since"] = at
        session["wait_state"] = level
    else:
        session["wait_since"] = session["wait_state"] = None
    if level in STOP_STATES and previous not in STOP_STATES:
        session["stops"] = (session["stops"] + [{"at": at, "state": level, "source": source}])[-STOPS_KEPT:]
    if level == "working" and previous in STOP_STATES:
        session["resumed_at"] = at
    session["state"] = level
    session["at"] = at


def _observe_registry(state: dict, generation: str, revision: int) -> bool:
    """Track the registry identity; True when a recreated registry lost its old rows unobserved."""
    identity = state["registry"]
    reset = identity["generation"] not in (None, generation)
    if reset:
        identity["resets"] += 1
        for session in state["sessions"].values():
            if session["generation"] == identity["generation"] and session["terminal"] is None:
                session["coverage_lost"] = True
        identity["revision"] = None
    identity["generation"] = generation
    if identity["revision"] is None or revision >= identity["revision"]:
        identity["revision"] = revision
    return reset


def reduce_record(state: dict, record: dict) -> dict:
    """Fold one observer record into derived state; the record's offset names its source."""
    envelope = record["envelope"]
    at = record["received_at"]
    source = f"events:{record['offset']}"
    generation, revision = envelope["registry"]["generation"], envelope["registry"]["revision"]
    if generation is not None:
        _observe_registry(state, generation, revision)
    if state["cursor"]["window_start"] is None:
        state["cursor"]["window_start"] = at
    for key in envelope["reaped"]:
        session = _session(state, key)
        session["terminal"] = {"kind": "reaped", "at": at, "source": source}
        _transition(session, "removed", at, source)
    event = envelope["event"]
    if event is None:
        return state
    key = event["agentId"]
    session = _session(state, key)
    stale = (generation is not None and session["generation"] == generation
             and session["revision"] is not None and revision < session["revision"])
    if generation is not None and not stale:
        session["generation"], session["revision"] = generation, revision
    if event["kind"] == "session-end":
        session["terminal"] = {"kind": "session-end", "at": at, "source": source}
        _transition(session, "removed", at, source)
    elif not stale:
        session["coverage_lost"] = False
        session["terminal"] = None
        _transition(session, LEVELS[event["kind"]], at, source)
    return state


def consume_events(state_dir: Path, state: dict, diagnostics: list) -> None:
    """Fold up to 1 MiB of new complete lines into `state`, advancing the cursor."""
    cursor = state["cursor"]
    path = state_dir / "events.jsonl"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(fd)
        private(info, 0o600)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("event log must be a regular file")
        size = info.st_size
        if cursor["offset"] > size:
            diagnostics.append({"kind": "event_log_truncated", "offset": cursor["offset"],
                                "size": size})
            cursor["offset"] = 0
        data = os.pread(fd, EVENT_BUDGET, cursor["offset"])
    finally:
        os.close(fd)
    start = cursor["offset"]
    complete = data.rfind(b"\n") + 1
    for line in data[:complete].split(b"\n")[:-1]:
        offset = start
        start += len(line) + 1
        try:
            record = json.loads(line)
            if (not isinstance(record, dict) or record.get("schema") != SCHEMA
                    or type(record.get("received_at")) is not int):
                raise ValueError("unexpected record shape")
            reduce_record(state, {**record, "offset": offset})
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            diagnostics.append({"kind": "malformed_event", "offset": offset,
                                "length": len(line) + 1, "error": type(error).__name__})
    cursor["offset"] = start
    pending = len(data) - complete
    backlog = size - start
    if pending:
        diagnostics.append({"kind": "partial_event", "offset": start, "length": pending})
    if backlog > pending:
        diagnostics.append({"kind": "event_backlog", "bytes": backlog})


# --- classification --------------------------------------------------------------

def _execution(state: dict, listing: dict, key, now: int, diagnostics: list) -> dict:
    if key is None:
        return {"state": "absent", "qualified": False}
    snapshot = listing.get("snapshot")
    session = state["sessions"].get(key)
    row = (snapshot or {}).get("agents", {}).get(key)
    if row is not None:
        liveness = listing.get("liveness", {}).get(key, {}).get("status", "unknown")
        execution = {"state": row["state"], "qualified": True, "liveness": liveness,
                     "terminal_evidence": False, "source": f"relay:{key}"}
        if type(row.get("updatedAt")) is int and row["updatedAt"] <= now:
            execution["updated_at"] = row["updatedAt"]
        elif row.get("updatedAt") is not None:
            diagnostics.append({"kind": "clock_skew", "session_key": key})
        return execution
    terminal = session["terminal"] if session else None
    return {"state": "removed" if session and session["at"] is not None else "absent",
            "qualified": True, "terminal_evidence": terminal is not None,
            "liveness": "dead" if terminal and terminal["kind"] == "reaped" else "unknown",
            "source": terminal["source"] if terminal else None}


def _harness(key, task: dict, listing: dict):
    """The bucket a task's provenance falls in: its key's harness, a unique live row's, or unknown."""
    if key is not None:
        return key.partition(":")[0]
    rows = (listing.get("snapshot") or {}).get("agents", {}).values()
    matches = {row["harness"] for row in rows if row.get("cwd") == task.get("worktree")}
    return next(iter(matches)) if len(matches) == 1 else "unknown"


def _episode_id(task_id, key, kind, origin) -> str:
    return hashlib.sha256(f"{task_id}|{key}|{kind}|{origin}".encode()).hexdigest()[:16]


def _current_stop(session, execution):
    """The captured stop this classification rests on, unless a resume already overtook it."""
    if not session or not session["stops"] or execution["state"] == "working":
        return None
    stop = session["stops"][-1]
    return stop if stop["at"] >= (session.get("resumed_at") or 0) else None


def _origin(kind, task, execution, session, park_source, now):
    if kind == "user-wait" and task.get("park") is not None:
        return f"{park_source}:{task['park'].get('at', now)}"
    if kind == "user-wait":
        since = session["wait_since"] if session and session["wait_since"] else now
        return f"{execution['source']}:wait:{since}"
    if kind == "stalled":
        stop = _current_stop(session, execution)
        if stop is not None:
            return stop["source"]
        if execution.get("liveness") == "dead":
            return f"relay:liveness:{task['session_key']}:{execution.get('updated_at', now)}"
        return f"{execution.get('source') or 'relay:' + task['session_key']}:{execution.get('updated_at', now)}"
    latest = task.get("associations") or []
    anchor = latest[-1]["source"] if latest else (task.get("evidence") or ["unknown"])[0]
    return f"{anchor}@{now}"


def _finding(task, key, kind, origin, now, evidence, extra=None) -> dict:
    park = task.get("park")
    if kind == "user-wait" and park is not None:
        owner, action, evidence_class = "user", park.get("next_step"), "observed"
    elif kind == "user-wait":
        state = (extra or {}).get("state", "wait")
        owner, action, evidence_class = "user", f"answer the harness {state}", "observed"
    elif kind == "stalled":
        owner, action, evidence_class = "agent", None, "inferred"
    else:
        owner, action, evidence_class = None, None, "inferred"
    wait = None if kind != "user-wait" else "declared" if park is not None else "harness"
    return {"id": _episode_id(task["id"], key, kind, origin), "task_id": task["id"],
            "session_key": key, "kind": kind, "wait": wait, "evidence_class": evidence_class,
            "owner": owner, "next_action": action, "first_seen": now, "last_seen": now,
            "resolved_at": None, "evidence": list(dict.fromkeys(evidence + [origin])),
            "origin": origin, "host": task.get("host"), "worktree": task.get("worktree")}


def _since(kind, task, execution, session, now) -> int:
    """When the finding's condition began, from evidence rather than this observation.

    A harness wait dates from the wait itself, so repeated wait events never restart
    it; a stall dates from the captured stop; a declared wait from its park.
    """
    park = task.get("park")
    if kind == "user-wait" and park is not None:
        since = park.get("at")
    elif kind == "user-wait":
        since = session["wait_since"] if session else None
    elif kind == "stalled" and _current_stop(session, execution) is not None:
        since = _current_stop(session, execution)["at"]
    elif kind == "stalled" and session and session["terminal"]:
        since = session["terminal"]["at"]
    else:
        since = None
    if since is None:
        since = execution.get("updated_at", now) if kind != "unknown" else now
    return min(since, now)


def _corroborate(events: list, stop_at) -> dict:
    window = next((item for item in events if item.get("kind") == "window"), None)
    activity = [item["at"] for item in events if item.get("kind") != "window"
                and type(item.get("at")) is int]
    result = {"status": "unknown", "last_activity": max(activity) if activity else None,
              "complete": window["complete"] if window else None,
              "source": window["source"] if window else None}
    if not activity or stop_at is None:
        return result
    result["status"] = "contradicted" if result["last_activity"] > stop_at + 5000 else "corroborated"
    return result


def _open_episode(state: dict, task_id, key, kind, origin=None):
    """The open episode this observation continues: same task, session and kind, and the
    same originating transition unless the kind has none (`unknown`) or none is asked for."""
    for episode in state["episodes"].values():
        if (episode["task_id"] == task_id and episode["session_key"] == key
                and episode["kind"] == kind and episode["resolved_at"] is None
                and (origin is None or kind == "unknown" or episode["origin"] == origin)):
            return episode
    return None


def _resolve(state: dict, task_id, now, keep=()) -> None:
    for episode in state["episodes"].values():
        if (episode["task_id"] == task_id and episode["resolved_at"] is None
                and episode["id"] not in keep):
            episode["resolved_at"] = now


def _owned(task: dict, key: str, at: int) -> bool:
    """Whether session `key` owned this task's work, unparked, at `at`.

    The last lifecycle transition before `at` decides, and its stamp must name `key`;
    an unstamped one names nobody. With no transition on record an ordinary start
    (which writes no note) counts from the record's `started` time for the session
    the task is joined to now.
    """
    current = None
    for association in task.get("associations") or []:
        if association.get("ambiguous") or association["at"] > at:
            continue
        current = association
    if current is None:
        started_at = task.get("started_at")
        return started_at is not None and started_at <= at and task.get("session_key") == key
    return current["action"] in ("start", "resume") and current["session_key"] == key


def _record_history(state: dict, task: dict, key, session: dict) -> None:
    """Stops in the log already overtaken by a resume are violations kept as resolved episodes."""
    resumed = session.get("resumed_at")
    if resumed is None:
        return
    for stop in session["stops"]:
        if stop["at"] >= resumed or not _owned(task, key, stop["at"]):
            continue
        episode_id = _episode_id(task["id"], key, "stalled", stop["source"])
        if episode_id in state["episodes"]:
            continue
        episode = _finding(task, key, "stalled", stop["source"], stop["at"],
                           list(task.get("evidence") or []) + [stop["source"]])
        episode["last_seen"] = episode["resolved_at"] = resumed
        state["episodes"][episode_id] = episode


def _classify_candidate(state, task, listing, now, sources, deadline, diagnostics, detail=True):
    """Classify one task, recheck it before a new stalled finding, and return the current episode.

    Without task detail (`detail=False`) the seed only proves ownership, so the task is
    an evidence gap: it is never classified from the seed's absent park or session.
    """
    key = task.get("session_key")
    for item in task.get("diagnostics") or []:
        diagnostics.append({**item, "task_id": task["id"]})
    execution = (_execution(state, listing, key, now, diagnostics) if detail
                 else {"state": "absent", "qualified": False})
    kind = classify(task, execution, now)
    session = state["sessions"].get(key) if key else None
    if session is not None and detail:
        _record_history(state, task, key, session)
    if kind == "stalled" and _open_episode(
            state, task["id"], key, kind, _origin(kind, task, execution, session, None, now)) is None:
        # Adjacent park/close evidence outranks a stop the log captured moments earlier;
        # a stall that cannot be rechecked is published only as an evidence gap.
        if deadline.expired():
            diagnostics.append({"kind": "recheck_skipped", "task_id": task["id"]})
            kind = "unknown"
        else:
            try:
                rechecked = sources["task_detail"](task)
            except (OSError, ValueError, subprocess.SubprocessError, names.NamesError) as error:
                diagnostics.append({"kind": "recheck_failed", "task_id": task["id"],
                                    "error": type(error).__name__})
                kind = "unknown"
            else:
                task = rechecked
                if task.get("session_key") != key:
                    key = task.get("session_key")
                    execution = _execution(state, listing, key, now, diagnostics)
                    session = state["sessions"].get(key) if key else None
                kind = classify(task, execution, now)
    if kind is None:
        _resolve(state, task["id"], now)
        return task, None
    evidence = list(task.get("evidence") or [])
    if execution.get("source"):
        evidence.append(execution["source"])
    park_source = next((item for item in evidence if ":parks." in item), None)
    if park_source is None and task.get("park") is not None:
        park_source = f"task:{task['id']}:park"
    origin = _origin(kind, task, execution, session, park_source, now)
    extra = {"state": execution["state"]}
    corroboration = None
    if kind == "stalled" and key is not None and not deadline.expired():
        try:
            tail = sources["transcript_tail"](task)
        except (OSError, ValueError, sqlite3.Error) as error:
            diagnostics.append({"kind": "transcript_unavailable", "task_id": task["id"],
                                "error": type(error).__name__})
            tail = []
        stop = _current_stop(session, execution)
        corroboration = _corroborate(tail, stop["at"] if stop else execution.get("updated_at"))
        if corroboration["status"] == "contradicted":
            kind = "unknown"
            origin = corroboration["source"] or origin
    episode = _open_episode(state, task["id"], key, kind, origin)
    if episode is None:
        if _episode_id(task["id"], key, kind, origin) in state["episodes"]:
            # The anchoring transition already closed an episode; this is a new one.
            origin = f"{origin}@{now}"
        episode = _finding(task, key, kind, origin, now, evidence, extra)
        episode["first_seen"] = _since(kind, task, execution, session, now)
        state["episodes"][episode["id"]] = episode
    else:
        episode["last_seen"] = now
        episode["evidence"] = list(dict.fromkeys(episode["evidence"] + evidence))
        episode["next_action"] = _finding(task, key, kind, origin, now, [], extra)["next_action"]
    if corroboration is not None:
        episode["corroboration"] = corroboration
    _resolve(state, task["id"], now, keep={episode["id"]})
    return task, episode


# --- the run ---------------------------------------------------------------------

def _load_state(state_dir: Path, diagnostics: list) -> dict:
    path = state_dir / "state.json"
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        diagnostics.append({"kind": "cold_start"})
        return empty_state()
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("unreadable state.json") from error
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError("unsupported state.json schema")
    base = empty_state()
    for table in base:
        state.setdefault(table, base[table])
    return state


def _prune(state: dict, now: int) -> None:
    live = {episode["session_key"] for episode in state["episodes"].values()
            if episode["resolved_at"] is None}
    live |= {item.get("session_key") for item in state["associations"].values()}
    for key in list(state["sessions"]):
        session = state["sessions"][key]
        last = max(session["at"] or 0, session["wait_since"] or 0,
                   session["terminal"]["at"] if session["terminal"] else 0)
        if key not in live and now - last > SESSION_RETENTION_MS:
            del state["sessions"][key]


def _provenance(candidates: list, listing: dict, state: dict, now: int) -> list:
    buckets = {}
    for task in candidates:
        if not (task.get("open") and task.get("started")):
            continue
        key = task.get("session_key")
        bucket = buckets.setdefault(_harness(key, task, listing), {"unresolved": 0, "population": 0})
        bucket["population"] += 1
        bucket["unresolved"] += key is None
    total = {"unresolved": sum(b["unresolved"] for b in buckets.values()),
             "population": sum(b["population"] for b in buckets.values())}
    window = {"from": state["cursor"]["window_start"], "to": now}
    rows = [{"harness": harness, **counts, "window": window}
            for harness, counts in sorted(buckets.items())]
    rows.append({"harness": "all", **total, "window": window})
    return rows


def _optional_text(value):
    return value is None or isinstance(value, str)


def _drift_series(value):
    return (isinstance(value, dict) and isinstance(value.get("name"), str)
            and isinstance(value.get("harness"), str)
            and _optional_text(value.get("category")) and _optional_text(value.get("model")))


def _drift_items(value):
    """Every field the view merge and the findings renderer read, with its type."""
    return isinstance(value, list) and all(
        isinstance(item, dict) and item.get("kind") == "drift"
        and isinstance(item.get("id"), str) and type(item.get("first_seen")) is int
        and _drift_series(item.get("series")) and _optional_text(item.get("cause"))
        and _optional_text(item.get("detector")) and _optional_text(item.get("first_day"))
        for item in value)


def drift_source(state_dir: Path, now: int):
    """drift.json as a findings source: its block, findings, resolved and diagnostics.
    A stale, missing or unreadable view (any read error, bad JSON, another schema, or a
    malformed entry) publishes no drift findings, never old ones, and never fails the run."""
    unreadable = ({"status": "unreadable", "stale_after_ms": DRIFT_STALE_MS}, [], [],
                  [{"kind": "unreadable_source", "source": "drift"}])
    try:
        raw = (state_dir / "drift.json").read_bytes()
    except FileNotFoundError:
        return ({"status": "missing", "stale_after_ms": DRIFT_STALE_MS}, [], [],
                [{"kind": "no_source", "source": "drift"}])
    except OSError:
        return unreadable
    try:
        view = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return unreadable
    if not (isinstance(view, dict) and view.get("schema") == 1
            and type(view.get("evaluated_at")) is int and isinstance(view.get("complete"), bool)
            and isinstance(view.get("window"), dict) and isinstance(view.get("coverage"), dict)
            and _drift_items(view.get("episodes")) and _drift_items(view.get("resolved"))):
        return unreadable
    block = {"status": "fresh", "evaluated_at": view["evaluated_at"],
             "stale_after_ms": DRIFT_STALE_MS, "window": view["window"],
             "complete": view["complete"],
             "cold_start": view["coverage"].get("cold_start") is True}
    age = now - view["evaluated_at"]
    if age > DRIFT_STALE_MS:
        block["status"] = "stale"
        return block, [], [], [{"kind": "source_stale", "source": "drift", "age_ms": age}]
    return block, list(view["episodes"]), list(view["resolved"]), []


def _view(state: dict, now: int, complete: bool, diagnostics: list, coverage: dict,
          drift: tuple) -> dict:
    block, drift_findings, drift_resolved, _ = drift
    findings, resolved = list(drift_findings), list(drift_resolved)
    for episode in state["episodes"].values():
        if episode["resolved_at"] is None:
            if episode["wait"] == "harness" and now - episode["first_seen"] < WAIT_MS:
                continue
            findings.append(episode)
        elif now - episode["resolved_at"] <= RESOLVED_WINDOW_MS:
            resolved.append(episode)
    order = lambda item: (item["first_seen"], item["id"])
    return {"schema": SCHEMA, "generated_at": now, "complete": complete,
            "findings": sorted(findings, key=order), "resolved": sorted(resolved, key=order),
            "diagnostics": diagnostics, "coverage": coverage,
            "sources": {"live": {"evaluated_at": now, "stale_after_ms": STALE_MS},
                        "drift": block}}


def reconcile(state_dir: Path, now: int, sources: dict, deadline: Deadline | None = None) -> dict:
    """One bounded run: consume events, read sources once, classify, publish the view.

    Raises Busy when another run holds the lock, and propagates a source failure after
    leaving both files untouched; the CLI then reports nonzero and the old view stays.
    """
    if type(now) is not int:
        raise ValueError("now must be an integer")
    deadline = deadline or Deadline()
    directory = state_directory(state_dir)
    try:
        lock = os.open("reconcile.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                       dir_fd=directory)
    finally:
        os.close(directory)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("reconcile is already running") from error
        return _run(state_dir, now, sources, deadline)
    finally:
        os.close(lock)


def _run(state_dir: Path, now: int, sources: dict, deadline: Deadline) -> dict:
    diagnostics = []
    state = _load_state(state_dir, diagnostics)
    consume_events(state_dir, state, diagnostics)
    if state["cursor"]["window_start"] is None:
        state["cursor"]["window_start"] = now
    listing = sources["relay"]()
    snapshot = listing.get("snapshot") if isinstance(listing, dict) else False
    if snapshot is not None and not (isinstance(snapshot, dict) and isinstance(snapshot.get("agents"), dict)
                                     and isinstance(snapshot.get("generation"), str)
                                     and type(snapshot.get("revision")) is int):
        raise ValueError("relay listing has no usable snapshot")
    if not isinstance(listing.get("liveness"), dict):
        raise ValueError("relay listing has no liveness table")
    if snapshot is not None:
        previous = state["registry"]["generation"]
        if _observe_registry(state, snapshot["generation"], snapshot["revision"]):
            diagnostics.append({"kind": "generation_reset", "from": previous,
                                "to": snapshot["generation"]})
        for key, row in snapshot["agents"].items():
            # A wait seen only in the listing dates from the row; other rows need no record.
            if row["state"] in WAIT_STATES:
                session = _session(state, key)
                if session.get("wait_state") != row["state"]:
                    session["wait_since"] = min(row.get("updatedAt", now), now)
                    session["wait_state"] = row["state"]
            elif key in state["sessions"]:
                state["sessions"][key]["wait_since"] = state["sessions"][key]["wait_state"] = None
    current = sources["tasks"]()
    if not isinstance(current, dict):
        raise ValueError("tasks source must return a mapping")
    seeds = dict(current)
    for task_id, association in state["associations"].items():
        seeds.setdefault(task_id, {"id": task_id, **association["task"]})
    complete = True
    candidates = []
    for task_id in sorted(seeds):
        if deadline.expired():
            complete = False
            diagnostics.append({"kind": "deadline_exceeded",
                                "unprocessed": len(seeds) - len(candidates)})
            break
        seed = seeds[task_id]
        detail = True
        try:
            task = sources["task_detail"](seed)
        except (OSError, ValueError, subprocess.SubprocessError, names.NamesError) as error:
            diagnostics.append({"kind": "task_detail_failed", "task_id": task_id,
                                "error": type(error).__name__})
            task, detail = seed, False
        task, _ = _classify_candidate(state, task, listing, now, sources, deadline, diagnostics,
                                      detail=detail)
        candidates.append(task)
        if task.get("open") and task.get("started"):
            state["associations"][task_id] = {
                "session_key": task.get("session_key"), "at": now,
                "task": {field: task.get(field) for field in
                         ("open", "started", "park", "session_key", "host", "worktree",
                          "evidence", "associations")},
            }
        else:
            state["associations"].pop(task_id, None)
    if complete and deadline.expired():
        complete = False
        diagnostics.append({"kind": "deadline_exceeded", "unprocessed": 0})
    if any(item["kind"] in ("partial_event", "event_backlog", "recheck_skipped")
           for item in diagnostics):
        complete = False
    coverage = {"cold_start": any(item["kind"] == "cold_start" for item in diagnostics),
                "registry": snapshot is not None, "generation_resets": state["registry"]["resets"],
                "candidates": len(candidates),
                "coverage_lost_sessions": sum(1 for s in state["sessions"].values()
                                              if s["coverage_lost"] and s["terminal"] is None),
                "provenance": _provenance(candidates, listing, state, now)}
    _prune(state, now)
    state["cursor"]["runs"] += 1
    drift = drift_source(state_dir, now)
    diagnostics.extend(drift[3])
    view = _view(state, now, complete, diagnostics, coverage, drift)
    write_private(state_dir, "state.json", state)
    write_private(state_dir, "findings.json", view)
    return view


def read_view(state_dir: Path, now: int) -> dict:
    """The published view, with a stale or error diagnostic instead of a guess."""
    path = state_dir / "findings.json"
    try:
        view = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {"schema": SCHEMA, "generated_at": None, "complete": False, "findings": [],
                "resolved": [], "diagnostics": [{"kind": "no_view"}], "stale": True}
    except (ValueError, UnicodeDecodeError):
        return {"schema": SCHEMA, "generated_at": None, "complete": False, "findings": [],
                "resolved": [], "diagnostics": [{"kind": "unreadable_view"}], "stale": True}
    if not isinstance(view, dict) or type(view.get("generated_at")) is not int:
        raise ValueError("findings.json has no integer generated_at")
    age = now - view["generated_at"]
    view["stale"] = age > STALE_MS
    if view["stale"]:
        view.setdefault("diagnostics", []).append({"kind": "stale", "age_ms": age})
    return view


# --- production sources ----------------------------------------------------------

def relay_listing(env: dict, deadline: Deadline, run=subprocess.run) -> dict:
    root = registry.registry(env).get("relay")
    if root is None:
        raise ValueError("relay is not a registered project")
    result = run(["node", str(root / "bin" / "relay.js"), "list", "--json"], text=True,
                 capture_output=True, timeout=max(0.1, min(deadline.remaining(), RUN_SECONDS)))
    if result.returncode != 0:
        raise ValueError(f"relay list failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout)


def current_tasks(env: dict) -> dict:
    """Seed candidates from every shared claim store the tasks CLI keeps."""
    seeds = {}
    for path in sorted(claims_dir(env).glob("*.toml")):
        store = load_store(path)
        for table in ("claims", "parks"):
            for task_id, entry in store.get(table, {}).items():
                if not isinstance(entry, dict):
                    raise ValueError(f"invalid {table} entry for {task_id} in {path}")
                session = entry.get("session")
                key = normalize_session(session, None) if isinstance(session, str) and session else None
                seeds.setdefault(task_id, {
                    "id": task_id, "open": True, "started": True, "park": None,
                    "session_key": key, "host": entry.get("host"),
                    "worktree": entry.get("worktree"),
                    "evidence": [f"claims:{path}:{table}.{task_id}"],
                })
    return seeds


def task_detail(env: dict, deadline: Deadline, run=subprocess.run):
    """Resolve a candidate through its owning worktree, or the registered root when that is gone."""
    roots = registry.registry(env)

    def bounded(argv, **options):
        return run(argv, **{**options, "timeout": max(0.1, deadline.remaining())})

    def resolve(task: dict) -> dict:
        if deadline.expired():
            raise TimeoutError("run budget exhausted before task detail")
        canonical = names.canonical_id(task["id"], env, run=bounded)
        worktree = Path(task["worktree"]) if task.get("worktree") else None
        missing = worktree is None or not worktree.is_dir()
        if missing:
            prefix = canonical.rpartition("-")[0]
            if prefix not in roots:
                raise ValueError(f"no checkout for {task['id']}")
            worktree = roots[prefix]
        detail = read_task(canonical, worktree, store_path(canonical, env), run=bounded, env=env)
        if missing:
            detail["diagnostics"] = detail["diagnostics"] + [{"kind": "worktree_missing"}]
        merged = {**task, **detail}
        for field in ("host", "worktree"):
            # A released claim leaves the record without a location; keep the retained one.
            if detail.get(field) is None and task.get(field) is not None:
                merged[field] = task[field]
        return merged
    return resolve


def _normalized_tail(data: bytes, complete: bool, source: str) -> list:
    events = [{"kind": "window", "complete": complete, "source": source}]
    lines = data.split(b"\n")
    if not complete:
        lines = lines[1:]
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        timestamp = record.get("timestamp") or payload.get("timestamp")
        if not isinstance(timestamp, str):
            continue
        try:
            at = int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            continue
        events.append({"kind": str(record.get("type")), "at": at, "source": source})
    return events


def transcript_tail(state_dir: Path, deadline: Deadline):
    """Read a bounded tail of the one transcript explicit indexing mapped to the task's session."""
    def read(task: dict) -> list:
        key = task.get("session_key")
        index_path = state_dir / "index.sqlite"
        if key is None or not index_path.is_file() or deadline.expired():
            return []
        harness, _, session_id = key.partition(":")
        conn = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT f.path FROM sessions s JOIN files f ON f.file_id = s.file_id "
                "WHERE s.harness = ? AND s.session_id = ? AND f.missing_since_ms IS NULL "
                "ORDER BY f.mtime_ms DESC LIMIT 1", (harness, session_id)).fetchone()
        finally:
            conn.close()
        if row is None:
            return []
        path = row[0]
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return []
        try:
            size = os.fstat(fd).st_size
            start = max(0, size - TAIL_BUDGET)
            data = os.pread(fd, TAIL_BUDGET, start)
        finally:
            os.close(fd)
        return _normalized_tail(data, start == 0, f"transcript:{harness}:{session_id}")
    return read


def production_sources(state_dir: Path, env: dict, deadline: Deadline) -> dict:
    return {"relay": lambda: relay_listing(env, deadline),
            "tasks": lambda: current_tasks(env),
            "task_detail": task_detail(env, deadline),
            "transcript_tail": transcript_tail(state_dir, deadline)}
