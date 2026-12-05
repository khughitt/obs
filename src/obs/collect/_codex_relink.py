"""Find possible native Codex moves before the per-file writer proves them."""

from collections import defaultdict
from pathlib import Path

from obs import decoder
from obs.harness import stores


def _root_pairs(env, roots):
    if stores.store_origin(env, "codex") == "override":
        pairs = {archive: archive.with_name("sessions") for archive in roots
                 if archive.name == "archived_sessions"}
    else:
        homes = defaultdict(dict)
        for store in stores.declared_roots(env, ("codex",)):
            homes[store.home, store.home_path][store.kind] = store.path
        pairs = {pair["archived"]: pair["live"] for pair in homes.values()}
    return {archive: live for archive, live in pairs.items() if live in roots and archive in roots
            and all(not other.is_relative_to(root) and not root.is_relative_to(other)
                    for root in (archive, live) for other in roots if other != root)}


def _group_paths(paths, live_roots):
    by_name = defaultdict(set)
    for path in paths:
        live = next((live_roots[parent] for parent in path.parents if parent in live_roots), None)
        if live is not None:
            by_name[live, path.name].add(path)
    return by_name


def candidates(conn, env, checkout, discovered, found, selected):
    """Use the whole discovered population to reject competing locations."""
    roots = [row for row in discovered if row["object"] == "root" and row["harness"] == "codex"]
    if not selected or len(roots) < 2:
        return {}
    pairs = _root_pairs(env, {Path(root["path"]) for root in roots})
    if not pairs:
        return {}

    indexed = {Path(path) for (path,) in conn.execute("SELECT path FROM files WHERE harness = 'codex'")}
    aliases = {Path(alias["path"]) for root in roots for alias in root.get("aliases", ())}
    selected = set(selected) - indexed
    if not selected:
        return {}
    observed = set(found) | aliases
    archive_names = _group_paths(observed, pairs)
    live_names = _group_paths(indexed | observed, {live: live for live in pairs.values()})
    originals = {}
    for key, destinations in archive_names.items():
        sources = live_names.get(key, ())
        if len(destinations) != 1 or len(sources) != 1:
            continue
        (destination,), (original,) = destinations, sources
        if destination in selected and original in indexed and original not in aliases:
            originals[destination] = original
    if not originals:
        return {}

    claims = decoder.filename_claims(
        env, checkout, [{"path": str(path), "harness": "codex"} for path in sorted(originals)],
        roots=roots, harnesses=("codex",))
    return {path: (original, claim["index_thread"])
            for path, original in originals.items()
            if (claim := claims[str(path)]) and claim["index_thread"]}
