"""Stand-in `tasks` CLIs for tests: a scratch registry whose `tasks` answers `resolve` through
the fake resolver, a `tasks` that lists nothing, and the ingest stub that serves `list` and
`show` from a JSON fixture."""
import os
from pathlib import Path
import sys
import tempfile

from support.hq_homes import hq_path

SUPPORT = Path(__file__).resolve().parent
FAKE = SUPPORT / "fake_tasks_resolve.py"


def scratch(test, projects):
    """A scratch config with the given {prefix: root} projects and a `tasks` on PATH
    that answers `resolve` through the fake and logs each call."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    (root / "cfg" / "tasks").mkdir(parents=True)
    (root / "cfg" / "tasks" / "projects.toml").write_text(
        "[projects]\n" + "".join(f'{k} = "{v}"\n' for k, v in projects.items()))
    bin_dir = root / "bin"
    bin_dir.mkdir()
    log = root / "calls.log"
    (bin_dir / "tasks").write_text(
        f"#!/bin/sh\necho \"$@\" >> {log}\nexec {FAKE} \"$@\"\n")
    (bin_dir / "tasks").chmod(0o755)
    env = {"PATH": hq_path(f"{bin_dir}:{os.environ['PATH']}"), "XDG_CONFIG_HOME": str(root / "cfg"),
           "HOME": str(root), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return root, env, log


INGEST_STUB = """#!/usr/bin/python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ["resolve", "--stdin"]:
    os.execv(FAKE_RESOLVE_PATH, [FAKE_RESOLVE_PATH, "resolve", "--stdin"])
if sys.argv[1:] == ["projects"]:
    os.execv(FAKE_PROJECTS_PATH, [FAKE_PROJECTS_PATH, "projects"])
data = json.loads(Path(os.environ["TASK_FIXTURE"]).read_text())
with Path(os.environ["TASK_LOG"]).open("a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
args = sys.argv[1:]
if "list" in args:
    if "raw_list" in data:
        print(data["raw_list"])
    else:
        print(json.dumps({"tasks": data["list"], "warnings": data.get("warnings", [])}))
elif "show" in args:
    task_id = args[-1]
    if task_id in data.get("fail", []):
        print("show failed", file=sys.stderr)
        raise SystemExit(1)
    children = [item for item in data["show"].values()
                if item.get("parent") == task_id]
    shown = {"task": data["show"][task_id], "children": children, "warnings": []}
    if task_id in data.get("periodic", {}):
        shown["periodic"] = data["periodic"][task_id]
    print(json.dumps(shown))
else:
    raise SystemExit(2)
""".replace("FAKE_RESOLVE_PATH", repr(str(SUPPORT / "fake_tasks_resolve.py"))) \
    .replace("FAKE_PROJECTS_PATH", repr(str(SUPPORT / "fake_tasks_projects.py")))


def tasks_stub(root: Path) -> dict:
    """A PATH whose `tasks` lists nothing, so stores.run needs no real tracker."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "tasks"
    fake = str(SUPPORT / "fake_tasks_resolve.py")
    projects = str(SUPPORT / "fake_tasks_projects.py")
    stub.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    f"if sys.argv[1:] == ['resolve', '--stdin']:\n"
                    f"    os.execv({fake!r}, [{fake!r}, 'resolve', '--stdin'])\n"
                    f"if sys.argv[1:] == ['projects']:\n"
                    f"    os.execv({projects!r}, [{projects!r}, 'projects'])\n"
                    "print(json.dumps({'tasks': [], 'warnings': []}))\n")
    stub.chmod(0o755)
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": hq_path(f"{bin_dir}:{os.environ['PATH']}"), "HOME": str(root),
            "XDG_CONFIG_HOME": str(root / "cfg"),
            "OBS_CLAUDE_PROJECTS": str(root / "claude"), "OBS_CODEX_SESSIONS": str(root / "codex"),
            "OBS_AGY_BRAIN": str(root / "agy" / "brain")}
    return env
