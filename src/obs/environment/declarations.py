"""Declared external tools: the names tasks' `tools:` notes declare, and the slices of a
session's attributed work during which each declaration is in effect.

A declaration is `claimed` evidence: the latest valid `tools:` note on a task at a given
time. A malformed note is indexed but never replaces the declaration before it. A session
is bound to a task only through obs's activity attribution, never by the note's own
session stamp."""
from collections import defaultdict
import json

from obs.intervals import union
from obs.work import activity

CLOSED_STATUSES = ("done", "dropped")


def declared_names(conn) -> list[str]:
    """The sorted union of the latest valid declaration of each task not done or dropped."""
    latest = {}
    for task_id, detail in conn.execute(
            "SELECT e.task_id, e.detail FROM task_events e JOIN task_records t USING (task_id) "
            "WHERE e.kind = 'tools' AND e.state = 'declared' AND t.status NOT IN (?, ?) "
            "ORDER BY e.task_id, e.at_ms, e.note_index", CLOSED_STATUSES):
        latest[task_id] = _names(detail)
    return sorted({name for names in latest.values() for name in names})


def for_session(snapshot, conn, session_key: str, *, fragments=None) -> dict:
    """The declarations in effect while `session_key` worked on each task.

    The caller prepares `snapshot`: `obs.work.activity.load(conn)` read after applying the
    report views, then `activity.resolve_calls(snapshot, conn, env)` (or its frozen
    answers). A snapshot without resolutions raises `scope_fragments`' ValueError as soon
    as the session has a candidate task; nothing falls back to unscoped fragments.

    A fragment counts for task T only when it is this session's, its basis is `window`, its
    `candidate_ids` is `[T]` and it is not `off_task`: the fragments of
    `activity.attribute`, split by `activity.scope_fragments` for T (an off-task stretch is
    dropped, the window either side kept), then filtered by `activity.eligible_fragments`
    with `{T}`. A post-park continuation never counts. A caller comparing many sessions
    can pass precomputed fragments for this session. Returns
    `{"outcome", "diagnostics", "slices"}`:

    - `association_unknown`: the session is unavailable or not indexed, or a task its
      fragments name is blocked; the diagnostics name which, and there are no slices.
    - `declared`: some fragment counts. `slices` holds, per task, each maximal
      sub-interval of its counted work during which one declaration is in effect:
      `{task_id, start_ms, end_ms, names, note_at_ms}`, ordered by start then task. Work
      with no declaration in effect has no slice.
    - `association_ambiguous`: no fragment counts and some window fragment has several
      candidates (each is also a diagnostic, whatever the outcome).
    - `no_association`: otherwise.
    """
    coverage = snapshot["coverage"]
    unavailable = {row["session_key"]: row for row in coverage["unavailable_sessions"]}
    if session_key in unavailable:
        return _unknown([{"kind": "session_unavailable", "session_key": session_key,
                          "reasons": unavailable[session_key]["reasons"]}])
    if session_key not in snapshot["sessions"]:
        return _unknown([{"kind": "session_not_indexed", "session_key": session_key}])
    if fragments is None:
        fragments = [f for f in activity.attribute(snapshot)["fragments"]
                     if f"{f['harness']}:{f['session_id']}" == session_key]
    blocked = sorted({task_id for f in fragments for task_id in f["candidate_ids"]}
                     & set(coverage["blocked_task_ids"]))
    if blocked:
        return _unknown([{"kind": "task_blocked", "task_id": task_id} for task_id in blocked])
    diagnostics = [{"kind": "association_ambiguous", "candidate_ids": f["candidate_ids"],
                    "start_ms": f["start_ms"], "end_ms": f["end_ms"]}
                   for f in fragments if f["basis"] == "window" and len(f["candidate_ids"]) > 1]
    work = {}
    for task_id in sorted({f["candidate_ids"][0] for f in fragments if len(f["candidate_ids"]) == 1}):
        scoped, _ = activity.scope_fragments(snapshot, fragments, task_id)
        counted = union((f["start_ms"], f["end_ms"])
                        for f in activity.eligible_fragments(scoped, frozenset({task_id})))
        if counted:
            work[task_id] = counted
    if not work:
        return {"outcome": "association_ambiguous" if diagnostics else "no_association",
                "slices": [], "diagnostics": diagnostics}
    declarations = _declarations(conn, sorted(work))
    slices = [piece for task_id, intervals in work.items()
              for piece in _slices(task_id, intervals, declarations[task_id])]
    slices.sort(key=lambda piece: (piece["start_ms"], piece["task_id"]))
    return {"outcome": "declared", "slices": slices, "diagnostics": diagnostics}


def _unknown(diagnostics):
    return {"outcome": "association_unknown", "slices": [], "diagnostics": diagnostics}


def _names(detail):
    names = json.loads(detail)
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError(f"invalid tools declaration {detail!r}")
    return names


def _declarations(conn, task_ids):
    """Each task's valid declarations, oldest first: (at_ms, names)."""
    found = defaultdict(list)
    marks = ", ".join("?" for _ in task_ids)
    for task_id, at_ms, detail in conn.execute(
            "SELECT task_id, at_ms, detail FROM task_events "
            f"WHERE kind = 'tools' AND state = 'declared' AND task_id IN ({marks}) "
            "ORDER BY task_id, at_ms, note_index", task_ids):
        found[task_id].append((at_ms, _names(detail)))
    return found


def _slices(task_id, intervals, declarations):
    """Cut each work interval where the declaration in effect changes; a note at the same
    millisecond as another replaces it."""
    pieces = []
    for start, end in intervals:
        current = None
        for declaration in declarations:
            if declaration[0] <= start:
                current = declaration
        cursor = start
        for declaration in [d for d in declarations if start < d[0] < end]:
            if current is not None and cursor < declaration[0]:
                pieces.append(_slice(task_id, cursor, declaration[0], current))
            current, cursor = declaration, declaration[0]
        if current is not None:
            pieces.append(_slice(task_id, cursor, end, current))
    return pieces


def _slice(task_id, start_ms, end_ms, declaration):
    return {"task_id": task_id, "start_ms": start_ms, "end_ms": end_ms,
            "names": declaration[1], "note_at_ms": declaration[0]}
