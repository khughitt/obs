"""Validate the pinned decoder's native-read coverage declarations."""


def covered(path, declared):
    """A read is covered by a declared path it equals, or by one it is a container of
    (read on the way to that path). A declared path never covers its descendants."""
    return any(path == item or item.startswith(path + ".") or item.startswith(path + "[]")
               for item in declared)


def declared(index, kind):
    spec = index['watched'].get(kind, {"sources": ()})
    return (*index['common_reads'], *spec["sources"], *index['unwatched'].get(kind, {}))


def feeds_valid(index):
    """Each `feeds` key is a source of its kind and each target an applied input."""
    targets = {f"applied:{site}/input:{name}" for site, names in index['applied'].items()
               for name in names}
    return [f"{kind} {path} -> {target}" for kind, spec in index['watched'].items()
            for path, feeds in spec.get("feeds", {}).items() for target in feeds
            if path not in spec["sources"] or target not in targets]


def reasons_valid(index):
    """Each unwatched read names a valid reason, or an array of them when the producer
    reads the path at more than one site."""
    allowed = {"dimension", "flag", *(f"applied:{site}" for site in index['applied'])}
    return [f"{kind} {path}: {reason}" for kind, paths in index['unwatched'].items()
            for path, reason in paths.items()
            if not set(reason if isinstance(reason, list) else (reason,)) <= allowed
            or reason == []]
