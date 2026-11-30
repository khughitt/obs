#!/usr/bin/env python3
"""A test-only `tasks resolve --stdin`: ids and prefixes resolve to themselves when the
prefix is a `[projects]` key; a path resolves to the deepest registered root it lies
under (via "root"), or to a root's `.worktrees` storage link target (via "storage").
Anything else is unregistered. FAKE_RESOLVE (a JSON file) overrides answers by input;
FAKE_RESOLVE_WARNINGS (a JSON list of strings) is the run's warnings."""
import json, os, re, sys, tomllib
from pathlib import Path

def main():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path(os.environ["HOME"]) / ".config")
    reg = config / "tasks" / "projects.toml"
    roots = {}
    if reg.is_file():
        roots = {k: Path(v).expanduser() for k, v in tomllib.loads(reg.read_text()).get("projects", {}).items()}
    overrides = json.loads(Path(os.environ["FAKE_RESOLVE"]).read_text()) if os.environ.get("FAKE_RESOLVE") else {}
    results = []
    for line in sys.stdin.read().splitlines():
        if line in overrides:
            results.append({"input": line, **overrides[line]}); continue
        if "/" in line or line.startswith((".", "~")):
            results.append(_path(line, roots)); continue
        m = re.fullmatch(r"([a-z][a-z0-9]{1,7})-([0-9a-f]{6})", line)
        if m:
            p = m.group(1)
            results.append({"input": line, "kind": "id", "status": "resolved", "id": line, "prefix": p, "root": str(roots[p])}
                           if p in roots else {"input": line, "kind": "id", "status": "unregistered", "prefix": p})
        elif re.fullmatch(r"[a-z][a-z0-9]{1,7}", line):
            results.append({"input": line, "kind": "prefix", "status": "resolved", "prefix": line, "root": str(roots[line])}
                           if line in roots else {"input": line, "kind": "prefix", "status": "unregistered", "prefix": line})
        else:
            results.append({"input": line, "kind": "invalid", "status": "invalid", "detail": "fake"})
    print(json.dumps({"results": results, "warnings": json.loads(os.environ.get("FAKE_RESOLVE_WARNINGS", "[]"))}))

def _path(text, roots):
    path = Path(os.path.normpath(text))
    best = None
    for prefix, root in roots.items():
        link = root / ".worktrees"
        if link.is_symlink():
            storage = Path(os.path.realpath(link))
            if path == storage or storage in path.parents:
                rel = path.relative_to(storage).parts
                found = {"via": "storage", "location": str(storage), "relpath": "/".join(rel[1:])}
                if rel:
                    found["worktree"] = str(storage / rel[0])
                else:
                    found["relpath"] = ""
                depth = len(storage.parts)
                if best is None or depth > best[0]:
                    best = (depth, prefix, root, found)
        if path == root or root in path.parents:
            depth = len(root.parts)
            if best is None or depth > best[0]:
                best = (depth, prefix, root, {"via": "root", "location": str(root),
                                              "relpath": "/".join(path.relative_to(root).parts)})
    if best is None:
        return {"input": text, "kind": "path", "status": "unregistered"}
    _, prefix, root, found = best
    return {"input": text, "kind": "path", "status": "resolved", "prefix": prefix, "root": str(root), **found}

if __name__ == "__main__":
    if sys.argv[1:] != ["resolve", "--stdin"]:
        sys.exit(f"fake_tasks_resolve: unsupported {sys.argv[1:]}")
    main()
