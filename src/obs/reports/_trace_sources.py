"""The trace's source joins: grouped sessions, their files and exposure, claimed origins, and
(below) filing candidates, request positions and reader pointers. Values are indexed metadata;
no transcript is opened and no host path is emitted."""

import json

from obs.harness import stores
from obs.reports._trace_edges import edge
from obs.work import join


def key(harness, session_id):
    return f"{harness}:{session_id}"


def group_edge(session_key, canon):
    """The canonical session a reporting or claimed key groups under."""
    if session_key not in canon:
        return edge("unavailable", {"rule": "canonical_sessions"}, reason="not_indexed")
    return edge("inferred", {"rule": "canonical_sessions"}, value=canon[session_key])


def claims(detail, canon):
    """The occurrence's claimed origin fields, each kept as written; session values are
    normalized here, at read time, and looked up in the index without a filing inference."""
    out = {"origin": None, "origin_session": None, "root_session": None}
    if "origin" in detail:
        origin = detail["origin"]
        out["origin"] = (edge("claimed", {"field": "origin"}, value=origin) if isinstance(origin, str) and origin
                         else edge("claimed", {"field": "origin", "claimed": origin}, reason="empty_claim"))
    for name in ("origin_session", "root_session"):
        if name not in detail:
            continue
        raw = detail[name]
        normalized = join.normalize_session(raw, None) if isinstance(raw, str) and raw else None
        if normalized is None:
            lookup = {"status": "unavailable", "reason": "unjoinable"}
        elif normalized in canon:
            lookup = {"status": "observed", "group": canon[normalized]}
        else:
            lookup = {"status": "unavailable", "reason": "not_indexed"}
        out[name] = edge("claimed", {"field": name, "lookup": lookup},
                         value={"claimed": raw, "key": normalized})
    return out


def sessions(conn, groups, canon):
    """Each grouped session in `groups`: its original keys, files, parent and exposure."""
    out = {}
    members = {}
    for original, grouped in canon.items():
        if grouped in groups:
            members.setdefault(grouped, set()).add(original)
    for grouped in sorted(groups):
        keys = sorted(members.get(grouped, ()))
        rows = []
        for original in keys:
            harness, _, sid = original.partition(":")
            rows += conn.execute(
                "SELECT s.file_id, s.harness, s.session_id, s.parent_session, s.subagent, "
                "s.superseded_by, s.tasks_cmds, f.missing_since_ms, f.read_path "
                "FROM sessions s JOIN files f ON f.file_id = s.file_id "
                "WHERE s.harness = ? AND s.session_id = ? ORDER BY s.file_id", (harness, sid)).fetchall()
        if not rows:
            continue
        surviving = [r for r in rows if r[5] is None]
        parent = next((r[3] for r in surviving if r[3]), None)
        parent_key = None if parent is None else canon.get(key(rows[0][1], parent), key(rows[0][1], parent))
        out[grouped] = {
            "keys": keys,
            "files": [{"file_id": r[0], "harness": r[1],
                       "availability": "indexed" if r[7] is None else "missing",
                       "missing_since_ms": r[7], "replayed": r[8] is not None} for r in rows],
            "parent": parent_key,
            "subagent": next((r[4] for r in surviving), None),
            "exposure": _exposure(surviving)}
    return out


def _exposure(surviving):
    """`sessions.tasks_cmds` over the group's surviving rows: equal maps dedupe, differing maps
    stay alternatives with no merged count."""
    basis = {"source": "sessions.tasks_cmds", "scope": "full_session", "rows": "superseded_by IS NULL"}
    if not surviving:
        return edge("unavailable", basis, reason="no_surviving_row")
    maps = []
    for row in surviving:
        counts = json.loads(row[6])
        if counts not in maps:
            maps.append(counts)
    if len(maps) == 1:
        return edge("observed", basis, refs=[{"file_id": r[0]} for r in surviving], value=maps[0])
    return edge("ambiguous", {**basis, "alternatives": maps},
                refs=[{"file_id": r[0]} for r in surviving], reason="counter_maps_differ")


SHOWN = 3
DISTANT_MS = 120_000
LATE_MS = 999          # note stamps have second precision


def members(canon, group):
    """The original session keys that group under `group`."""
    return sorted(k for k, g in canon.items() if g == group)


def scope(conn, group, canon):
    """The (harness, session_id) pairs searched for filing calls: the reporting group and its
    direct subagent children (the child rule turn_owners uses), under the same grouping."""
    pairs = {tuple(k.split(":", 1)) for k in members(canon, group)}
    children = set()
    for harness, sid in pairs:
        for (child,) in conn.execute("SELECT session_id FROM sessions WHERE harness = ? AND "
                                     "parent_session = ? AND subagent = 1", (harness, sid)):
            children.update(tuple(k.split(":", 1)) for k in
                            members(canon, canon.get(key(harness, child), key(harness, child))))
    return pairs | children


def candidates(conn, occurrence_at_ms, group, canon, files_per_group):
    """Temporal filing-call candidates for one occurrence, with their request positions and
    reader pointers. `group` is the reporting group key, or None when it is unavailable."""
    basis = {"rule": "temporal_candidate", "window_ms": [None, LATE_MS], "scope": "group_and_direct_subagents"}
    if group is None:
        return {"edge": edge("unavailable", basis, reason="no_reporting_group"), "count": 0, "omitted": 0,
                "items": []}
    rows = []
    for harness, sid in sorted(scope(conn, group, canon)):
        rows += conn.execute("SELECT harness, session_id, file_id, response_id, call_id, at_ms "
                             "FROM tool_calls_unique WHERE harness = ? AND session_id = ? AND at_ms <= ?",
                             (harness, sid, occurrence_at_ms + LATE_MS)).fetchall()
    rows.sort(key=lambda r: (-r[5], r[0], r[4]))
    if not rows:
        return {"edge": edge("unavailable", basis, reason="no_calls"), "count": 0, "omitted": 0, "items": []}
    shown = [r for r in rows if r[5] >= rows[min(SHOWN, len(rows)) - 1][5]]
    nearest = [r for r in rows if r[5] == rows[0][5]]
    top = (edge("inferred", basis, value={"harness": rows[0][0], "call_id": rows[0][4]}) if len(nearest) == 1
           else edge("ambiguous", {**basis, "tied": [{"harness": r[0], "call_id": r[4]} for r in nearest]},
                     reason="tied_nearest"))
    items = [_candidate(conn, r, occurrence_at_ms, canon, files_per_group) for r in shown]
    return {"edge": top, "count": len(rows), "omitted": len(rows) - len(shown), "items": items}


def _candidate(conn, row, occurrence_at_ms, canon, files_per_group):
    harness, sid, file_id, response_id, call_id, at_ms = row
    session_key = key(harness, sid)
    ref = {"harness": harness, "call_id": call_id, "file_id": file_id}
    request = request_position(conn, harness, response_id, at_ms)
    copies = files_per_group.get(canon.get(session_key, session_key), 0) > 1
    return {"harness": harness, "call_id": call_id, "session_key": session_key, "file_id": file_id,
            "response_id": response_id, "at_ms": at_ms, "offset_ms": at_ms - occurrence_at_ms,
            "distant": at_ms < occurrence_at_ms - DISTANT_MS,
            "filing": edge("inferred", {"rule": "temporal_candidate"}, refs=[ref],
                           value={"harness": harness, "call_id": call_id}),
            "request": request, "reader": reader(harness, sid, call_id, request, copies)}


def request_position(conn, harness, response_id, call_at_ms):
    """The response carrying the human request behind a call, by response order in the
    anchor's file: response time can follow call time, so time is never the filter."""
    basis = {"rule": "own_response"}
    if response_id is None:
        return edge("unavailable", basis, reason="no_response_anchor")
    anchor = conn.execute("SELECT file_id, seq, at_ms, prompt_bytes FROM turns_unique "
                          "WHERE harness = ? AND response_id = ?", (harness, response_id)).fetchone()
    if anchor is None:
        return edge("unavailable", basis, reason="no_response_anchor")
    file_id, seq, at_ms, prompt = anchor
    if not prompt:
        basis = {"rule": "earlier_response_in_file"}
        earlier = conn.execute("SELECT response_id, seq, at_ms FROM turns WHERE file_id = ? AND seq < ? "
                               "AND prompt_bytes > 0 ORDER BY seq DESC LIMIT 1", (file_id, seq)).fetchone()
        if earlier is None:
            return edge("unavailable", basis, refs=[{"file_id": file_id, "response_id": response_id}],
                        reason="no_prompt_in_file")
        response_id, seq, at_ms = earlier
    return edge("inferred", basis, refs=[{"file_id": file_id, "response_id": response_id}],
                value={"response_id": response_id, "file_id": file_id, "seq": seq, "at_ms": at_ms,
                       "gap_ms": call_at_ms - at_ms})


def reader(harness, sid, call_id, request, copies):
    """session-logs arguments for deliberate retrieval; the reader supplies content and its
    coverage, and a pointer claims nothing was retrieved."""
    if harness not in stores.READER_HARNESSES:
        missing = edge("unavailable", {"harness": harness}, reason="reader_unsupported")
        return {"call": missing, "request": missing}
    tail = ["--all-time"] + (["--copies"] if copies else [])
    head = ["session-logs", "search", "--harness", harness, "--session", sid]
    call = edge("observed", {"tool": "session-logs", "harness": harness}, value=head + ["--call", call_id] + tail)
    if request["status"] == "unavailable":
        return {"call": call, "request": edge("unavailable", {"tool": "session-logs"}, reason="no_request_position")}
    found = request["value"]
    # The reader has no response selector: the human turn before `at_ms` is the request.
    pointer = edge("observed", {"tool": "session-logs", "harness": harness,
                                "response_id": found["response_id"], "at_ms": found["at_ms"]},
                   value=head + ["--role", "human"] + tail)
    return {"call": call, "request": pointer}


def files_per_group(conn, canon):
    """How many indexed files each grouped session spans."""
    counts = {}
    for harness, sid in conn.execute("SELECT harness, session_id FROM sessions"):
        grouped = canon.get(key(harness, sid), key(harness, sid))
        counts[grouped] = counts.get(grouped, 0) + 1
    return counts
