"""Off-task stretches inside a window: a call's candidates become task and project targets through
the resolver's answers, each call is own, foreign or neutral relative to the profiled
task's scope, and foreign-to-own spans of record offsets become excluded time per
activity run. Pure apart from `resolve`, which reads the names cache without writing it."""

import posixpath

from obs import intervals
from obs.work import names

# The answer fields that name a place the resolver put a path in: the project root, its
# records directory, the matched location (worktree storage, a linked checkout, records)
# and the worktree beneath storage.
LOCATIONS = ("root", "records", "location", "worktree")
KNOWN = frozenset({"resolved", "unregistered"})


def _spelled(path, home):
    """The candidate path as spelled, `~` and `~/…` expanded against `home`, lexically
    normalized. Candidate rows hold only absolute or home-anchored paths."""
    if path == "~" or path.startswith("~/"):
        path = home + path[1:]
    if not posixpath.isabs(path):
        raise ValueError(f"off_task: candidate path is neither absolute nor home-anchored: {path!r}")
    return posixpath.normpath(path)


def inputs(calls, home):
    """Every resolver input the parsed calls name: task ids, prefixes and expanded paths.
    An unparsed call has unknown targets whatever it names, so it asks nothing."""
    found = set()
    for call in calls:
        if call["parsed"]:
            found.update(call["tasks"], call["prefixes"], (_spelled(path, home) for path in call["paths"]))
    return found


def resolve(conn, inputs, env, stats):
    """The resolver's answers for `inputs`, through the names cache; never stores."""
    return names.lookup(conn, inputs, env, stats, store=False)


def _inside(path, answer):
    return any(path == place or path.startswith(place.rstrip("/") + "/")
               for place in (answer.get(field) for field in LOCATIONS) if place)


def targets(call, results, home):
    """{"tasks": canonical ids, "projects": prefixes}, or None when the call is unknown:
    unparsed, or any candidate answered other than resolved or unregistered (or not at
    all). A path is a project target only when its spelled path lies inside a location
    the answer returned; a link-reached path is no target."""
    if not call["parsed"]:
        return None
    tasks, projects = set(), set()
    candidates = ([("task", word) for word in call["tasks"]] + [("prefix", word) for word in call["prefixes"]]
                  + [("path", _spelled(path, home)) for path in call["paths"]])
    for kind, key in candidates:
        answer = results.get(key)
        if answer is None or answer["status"] not in KNOWN:
            return None
        if answer["status"] == "unregistered":
            continue
        if kind == "task":
            tasks.add(answer["id"])
        elif kind == "prefix":
            projects.add(answer["prefix"])
        elif _inside(key, answer):
            projects.add(answer["prefix"])
    return {"tasks": tasks, "projects": projects}


def classify(targets, scope_ids, project):
    """own when any target is in scope, foreign when there are targets and none is,
    neutral otherwise (no targets, or unknown)."""
    if targets is None:
        return "neutral"
    if targets["tasks"] & scope_ids or project in targets["projects"]:
        return "own"
    if targets["tasks"] or targets["projects"]:
        return "foreign"
    return "neutral"


def _ref(call):
    return {key: call[key] for key in ("file_id", "record_offset", "seq", "at_ms")}


def _within(call, run):
    return call["file_id"] == run["file_id"] and run["start_offset"] <= call["record_offset"] <= run["end_offset"]


def part(stretch, run):
    """The run's excluded ms range for one stretch, or None. The part starts at the opening
    call's time when that call lies in the run, else at the run's start; it ends at the
    closing call's time when that call lies in the run, else at the run's end."""
    opened, closed = stretch["open"], stretch["close"]
    if opened["file_id"] != run["file_id"] or opened["record_offset"] > run["end_offset"]:
        return None
    if closed is not None and closed["record_offset"] < run["start_offset"]:
        return None
    start = opened["at_ms"] if _within(opened, run) else run["start_ms"]
    end = closed["at_ms"] if closed is not None and _within(closed, run) else run["end_ms"]
    start, end = max(start, run["start_ms"]), min(end, run["end_ms"])
    return (start, end) if start < end else None


def _one_session(calls, runs):
    sessions = {(row["harness"], row["session_id"]) for row in (*calls, *runs)}
    files = {row["file_id"] for row in (*calls, *runs)}
    if len(sessions) > 1 or len(files) > 1:
        raise ValueError(f"off_task.excluded: calls and runs must come from one file of one session, "
                         f"got sessions {sorted(sessions)} and files {sorted(files)}")
    order = [(call["record_offset"], call["seq"]) for call in calls]
    if order != sorted(order):
        raise ValueError("off_task.excluded: calls must be in (record_offset, seq) order")


def excluded(calls, runs, scope_ids, project, results, home):
    """One session's excluded time: a stretch opens at a foreign call when none is open
    and closes at the next own call; neutral and unknown calls do neither, and a stretch
    still open at the end of the calls runs to the end. Parts stay keyed by run,
    (file_id, run start_offset); `parts` is their union, for metrics only."""
    _one_session(calls, runs)
    stretches, unknown, own_ms, current = [], 0, [], None
    for call in calls:
        found = targets(call, results, home)
        unknown += found is None
        verdict = classify(found, scope_ids, project)
        if verdict == "own":
            own_ms.append(call["at_ms"])
            if current is not None:
                current["close"] = _ref(call)
                current = None
        elif verdict == "foreign" and current is None:
            current = {"open": _ref(call), "close": None}
            stretches.append(current)
    by_run = {}
    for run in runs:
        parts = [found for found in (part(stretch, run) for stretch in stretches) if found is not None]
        if parts:
            by_run[(run["file_id"], run["start_offset"])] = intervals.union(parts)
    return {"by_run": by_run, "parts": intervals.union(part for parts in by_run.values() for part in parts),
            "stretches": stretches, "calls": len(calls), "unknown_calls": unknown, "own_call_ms": own_ms}
