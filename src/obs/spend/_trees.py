"""Session trees: the parent map from the index and the walk from a session to its root."""


def parent_map(conn) -> dict[tuple[str, str], str | None]:
    """Every `(harness, session_id) -> parent_session` pair in `sessions`; a session indexed from
    several files keeps its non-null parent."""
    parents: dict[tuple[str, str], str | None] = {}
    for harness, session, parent in conn.execute(
            "SELECT harness, session_id, parent_session FROM sessions"):
        key = (harness, session)
        if parents.get(key) is None:
            parents[key] = parent
    return parents


def resolve_root(parents, harness: str, session: str) -> tuple[str, bool]:
    """Walk to the top. `(root, True)` ends at a session with no parent; `(top_most_known, False)`
    when the chain leaves the map; on a cycle the first repeated id with False."""
    current = session
    seen = {current}
    while True:
        parent = parents.get((harness, current))
        if parent is None:
            return current, (harness, current) in parents
        if (harness, parent) not in parents:
            return current, False
        if parent in seen:
            return parent, False
        seen.add(parent)
        current = parent
