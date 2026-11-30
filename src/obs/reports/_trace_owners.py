"""The trace's ownership joins over the frozen `turn_owners`: who owned a filing response, the
sharers' nearest common ancestor, each owner's stage anchor, and the cost of the stage visits
those owners reference, charged once per response."""

from obs.reports._trace_edges import edge

OWNER_COLUMNS = ("task_id", "ownership", "sharers", "cause", "basis", "window_session_key",
                 "window_open_ms", "window_close_ms", "window_open_note", "window_close_note",
                 "stage", "stage_open_ms", "stage_close_ms", "stage_open_note", "stage_implicit")


def rows_for(conn, harness, response_id):
    cursor = conn.execute(f"SELECT {', '.join(OWNER_COLUMNS)} FROM turn_owners "
                          "WHERE harness = ? AND response_id = ? ORDER BY task_id", (harness, response_id))
    return [dict(zip(OWNER_COLUMNS, row)) for row in cursor]


def ownership(rows, response_known):
    """The ownership edge of one response and its owner rows; rows that break the
    turn_owners contract (two owners, or owned beside shared) raise ValueError."""
    basis = {"source": "turn_owners", "join": "(harness, response_id)"}
    if not response_known:
        return edge("unavailable", basis, reason="no_response_anchor"), []
    if not rows:
        return edge("inferred", {**basis, "rule": "no_window"}, value="none"), []
    shared = [r for r in rows if r["ownership"] == "shared"]
    if shared and len(shared) != len(rows):
        raise ValueError("turn_owners mixes shared and owned rows for one response")
    if not shared and len(rows) > 1:
        raise ValueError("turn_owners gives one response two owners")
    if shared:
        return edge("inferred", {**basis, "sharers": len(rows)}, value="shared"), rows
    return edge("inferred", {**basis, "rule": rows[0]["ownership"]}, value="owned"), rows


def common_ancestor(parents, task_ids):
    """The sharers' nearest common ancestor in the recorded parent tree. `parents` maps every
    known task to its parent (None at a root); a chain that leaves it or loops is unavailable."""
    basis = {"rule": "nearest_common_ancestor", "sharers": sorted(task_ids)}
    chains = []
    for task_id in task_ids:
        chain, seen, current = [], set(), parents.get(task_id)
        while current is not None:
            if current in seen:
                return edge("unavailable", basis, reason="parent_cycle")
            if current not in parents:
                return edge("unavailable", basis, reason="missing_parent")
            seen.add(current)
            chain.append(current)
            current = parents[current]
        chains.append(chain)
    common = set(chains[0]).intersection(*chains[1:]) if chains else set()
    nearest = next((task for task in chains[0] if task in common), None) if chains else None
    return edge("observed", basis, value=nearest or "none")


def stage_anchor(row):
    if row["stage"] == "unstaged":
        return None
    if row["stage_implicit"]:
        return edge("inferred", {"rule": "implicit_implementing"}, value={"task_id": row["task_id"]})
    return edge("claimed", {"source": "gate note"},
                value={"task_id": row["task_id"], "note_index": row["stage_open_note"]})


def visit_key(conn, row):
    if row["stage"] == "unstaged":
        return None
    out = f"{row['task_id']}:{row['stage']}:{row['stage_open_ms']}"
    gates = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'gate' AND at_ms = ?",
                         (row["task_id"], row["stage_open_ms"])).fetchone()[0]
    return f"{out}:{row['stage_open_note']}" if gates > 1 and not row["stage_implicit"] else out


def owner(conn, row):
    return {"task_id": row["task_id"], "rule": row["ownership"], "basis": row["basis"], "cause": row["cause"],
            "window": {"session_key": row["window_session_key"], "open_ms": row["window_open_ms"],
                       "close_ms": row["window_close_ms"], "open_note": row["window_open_note"],
                       "close_note": row["window_close_note"]},
            "stage": row["stage"], "stage_open_ms": row["stage_open_ms"], "stage_close_ms": row["stage_close_ms"],
            "stage_anchor": stage_anchor(row), "visit": visit_key(conn, row)}


def visits(conn, keyed):
    """Each referenced visit's attributed spend over its full interval: own-scope turn_owners
    rows of that task and stage interval, unique by response, owned through owned-plus-shared."""
    out = {}
    for name, (task_id, stage, open_ms, open_note, implicit) in sorted(keyed.items()):
        rows = conn.execute(
            "SELECT o.harness, o.response_id, o.ownership, o.uncached_tokens, o.output_tokens, "
            "o.stage_close_ms, f.usage_source FROM turn_owners o JOIN files f ON f.file_id = o.file_id "
            "WHERE o.task_id = ? AND o.stage = ? AND o.stage_open_ms = ? AND o.stage_open_note IS ? "
            "AND o.stage_implicit = ?", (task_id, stage, open_ms, open_note, implicit)).fetchall()
        unique = {(r[0], r[1]): r for r in rows}.values()
        owned = [r for r in unique if r[2] != "shared"]
        shared = [r for r in unique if r[2] == "shared"]
        out[name] = {"task_id": task_id, "stage": stage, "stage_open_ms": open_ms,
                     "stage_close_ms": next((r[5] for r in unique), None),
                     "stage_open_note": open_note, "stage_implicit": implicit,
                     "owned_responses": len(owned), "shared_responses": len(shared),
                     "owned": _tokens(owned), "owned_plus_shared": _tokens([*owned, *shared]),
                     "usage_unrecorded_responses": sum(r[6] == "none" for r in unique)}
    return out


def _tokens(rows):
    uncached, output = sum(r[3] for r in rows), sum(r[4] for r in rows)
    return {"uncached_tokens": uncached, "output_tokens": output, "billing": uncached + output}
