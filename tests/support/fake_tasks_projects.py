#!/usr/bin/python3
"""A test-only `tasks projects`: every `[projects]` key as an in-tree project whose
records and checkout are its root. FAKE_PROJECTS (a JSON file) overrides fields by prefix."""
import json, os, sys, tomllib
from pathlib import Path

def main():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path(os.environ["HOME"]) / ".config")
    reg = config / "tasks" / "projects.toml"
    roots = tomllib.loads(reg.read_text()).get("projects", {}) if reg.is_file() else {}
    overrides = json.loads(Path(os.environ["FAKE_PROJECTS"]).read_text()) if os.environ.get("FAKE_PROJECTS") else {}
    rows = [{"prefix": prefix, "root": root, "records": root, "checkout": root, "kind": "in-tree",
             "reachable": True, **overrides.get(prefix, {})} for prefix, root in sorted(roots.items())]
    print(json.dumps({"projects": rows, "warnings": []}))

if __name__ == "__main__":
    if sys.argv[1:] != ["projects"]:
        sys.exit(f"fake_tasks_projects: unsupported {sys.argv[1:]}")
    main()
