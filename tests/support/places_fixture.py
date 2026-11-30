"""A `place` callable for derivation tests: answers as `tasks resolve` does for plain
registered roots (the deepest root a path lies under, via "root") and, when given,
storage directories (via "storage", worktree = first component)."""
import json
import os
import subprocess

from obs.work import names


def fixed(roots, storage=None):
    answer = _answers(roots, storage or {})

    def place(paths):
        return names.Places({path: answer(path) for path in paths})
    return place


def resolve_run(roots, storage=None):
    """A `run=` for `names.resolve`: the same answers as `fixed`, as `tasks resolve --stdin` prints them."""
    answer = _answers(roots, storage or {})

    def run(argv, **kwargs):
        lines = sorted(set(kwargs["input"].splitlines()))
        body = {"results": [{"input": line, **answer(line)} for line in lines], "warnings": []}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
    return run


def _answers(roots, storage):
    def answer(path):
        normal = os.path.normpath(path)
        best = None
        for prefix, root in roots.items():
            if normal == root or normal.startswith(root.rstrip("/") + "/"):
                if best is None or len(root) > len(best[1]):
                    rel = os.path.relpath(normal, root)
                    best = (prefix, root, {"via": "root", "location": root, "relpath": "" if rel == "." else rel})
        for prefix, store in storage.items():
            if normal == store or normal.startswith(store.rstrip("/") + "/"):
                parts = os.path.relpath(normal, store).split("/") if normal != store else []
                found = {"via": "storage", "location": store, "relpath": "/".join(parts[1:])}
                if parts:
                    found["worktree"] = os.path.join(store, parts[0])
                if best is None or len(store) > len(best[1]):
                    best = (prefix, store, found)
        if best is None:
            return {"kind": "path", "status": "unregistered"}
        return {"kind": "path", "status": "resolved", "prefix": best[0], "root": roots.get(best[0], best[1]), **best[2]}
    return answer
