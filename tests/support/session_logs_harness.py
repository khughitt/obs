"""Shared test support for the session-logs reader: the vendored fixtures, a fake `tasks`,
an index builder and a CLI runner. Subprocess environments are built key by key."""
from support.harness_metadata import DECLARATIONS
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from obs.harness import stores
from obs.collect import pipeline
from obs.decoder import Client
from obs.session_logs import _read as reader
from obs.session_logs._lines import Place
from support import tasks_stubs
from support.hq_homes import hq_path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "session-logs"
OBS = Path(__file__).resolve().parents[2]

# fixture short name -> path under FIXTURES
PATHS = {
    "CA": "home/.claude/projects/-w-alpha/c0000000-0000-4000-8000-00000000000a.jsonl",
    "AG": "home/.claude/projects/-w-alpha/c0000000-0000-4000-8000-00000000000a/subagents/agent-a0000000000000b01.jsonl",
    "CW": "home/.claude-work/projects/-w-beta/c0000000-0000-4000-8000-00000000000b.jsonl",
    "CW2": "home/.claude-work/projects/-w-beta/c0000000-0000-4000-8000-00000000000c.jsonl",
    "XP": "home/.codex/sessions/2026/10/08/rollout-2026-10-08T10-00-00-01900000-0000-7000-8000-0000000000a1.jsonl",
    "XC": "home/.codex/sessions/2026/10/08/rollout-2026-10-08T10-00-11-01900000-0000-7000-8000-0000000000c1.jsonl",
    "XG": "home/.codex/sessions/2026/10/08/rollout-2026-10-08T10-00-32-01900000-0000-7000-8000-0000000000c2.jsonl",
    "XA": "home/.codex/archived_sessions/rollout-2026-09-20T09-00-00-01900000-0000-7000-8000-0000000000a2.jsonl",
    "XW": "home/.codex-work/sessions/2026/10/10/rollout-2026-10-10T08-00-00-01900000-0000-7000-8000-0000000000b1.jsonl",
    "CD": "degraded/.claude/projects/-w-delta/c0000000-0000-4000-8000-00000000000d.jsonl",
    "CU": "degraded/.claude-work/projects/-w-delta/c0000000-0000-4000-8000-00000000000e.jsonl",
    "XD": "degraded/.codex/sessions/2026/10/11/rollout-2026-10-11T10-00-00-01900000-0000-7000-8000-0000000000d1.jsonl",
    "CM": "turns/.claude/projects/-w-gamma/c0000000-0000-4000-8000-000000000021.jsonl",
    "CT1": "turns/.claude/projects/-w-gamma/c0000000-0000-4000-8000-000000000022.jsonl",
    "CT2": "turns/.claude/projects/-w-gamma/c0000000-0000-4000-8000-000000000023.jsonl",
    "CT3": "turns/.claude/projects/-w-gamma/c0000000-0000-4000-8000-000000000024.jsonl",
    "XE": "turns/.codex/sessions/2026/10/12/rollout-2026-10-12T10-00-00-01900000-0000-7000-8000-0000000000e1.jsonl",
    "XF": "turns/.codex/sessions/2026/10/12/rollout-2026-10-12T10-05-00-01900000-0000-7000-8000-0000000000f1.jsonl",
    "XK": "turns/.codex/sessions/2026/10/12/rollout-2026-10-12T11-00-00-01900000-0000-7000-8000-0000000000f2.jsonl",
}
# Explicit files: not in a store, so their ref carries the path as the test passes it.
CAPTURES = {
    "SDK": "captures/sdk-stream.jsonl",
    "ESC": "captures/escaped.jsonl",
    "ESM": "captures/escaped-malformed.jsonl",
}
TD = "captures/tasks-show-zz-000021.json"  # JSON, not JSONL: it has a path, not line refs

TASKS_STUB = '''#!/usr/bin/python3
import json, os, re, sys
from pathlib import Path
args = sys.argv[1:]
if "show" not in args:
    os.execv(str(Path(__file__).resolve().parent / "tasks-ingest"), ["tasks-ingest", *args])
data = json.loads(Path(os.environ["TASK_FIXTURE"]).read_text())
with Path(os.environ["TASK_LOG"]).open("a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\\n")
ids = [a for a in args if re.fullmatch(r"[a-z][a-z0-9]{1,7}-[0-9a-f]{6}", a)]
task_id = ids[0] if ids else None
if task_id is None or task_id in data.get("fail", []) or task_id not in data["show"]:
    print(f"tasks: show failed for {task_id}", file=sys.stderr)
    raise SystemExit(1)
print(json.dumps({"task": data["show"][task_id], "children": [], "warnings": []}))
'''


def path_of(short: str) -> str:
    """The fixture-relative path of a short name (store files and captures)."""
    return PATHS[short] if short in PATHS else CAPTURES[short]


def ref_of(short: str, given: str | None = None) -> str:
    """Acceptance notation ("CA:4#0", "XC:1", "SDK:4") to the reader's ref.

    A store file becomes `<home>:<path under the home directory>#L<n>[#<block>]`, with home
    the dot-directory's name without its dot. A capture (SDK, ESC, ESM) is an
    explicit file, so its ref is `file:<given>#L<n>`: `given` is the path exactly as the
    test passes it to the reader, required for captures and refused for store files."""
    name, _, rest = short.partition(":")
    if not rest:
        raise ValueError(f"{short!r} has no line number")
    line, _, block = rest.partition("#")
    suffix = f"#L{line}" + (f"#{block}" if block else "")
    if name in CAPTURES:
        if given is None:
            raise ValueError(f"{name} is an explicit file: pass given=<path as given>")
        return f"file:{given}{suffix}"
    if given is not None:
        raise ValueError(f"{name} is a store file: given applies to captures")
    _fixture, dot, under = PATHS[name].split("/", 2)
    return f"{dot[1:]}:{under}{suffix}"


def materialize(name: str, dest: Path) -> Path:
    """Copy fixture home `name` (home, degraded or turns) under dest and return the copy.
    For degraded, CU is made unreadable, as git cannot store that."""
    home = Path(dest) / name
    shutil.copytree(FIXTURES / name, home)
    if name == "degraded":
        (home / path_of("CU").split("/", 1)[1]).chmod(0)
    return home


def write_task_fixture(dest: Path) -> Path:
    """A TASK_FIXTURE file: no listed tasks, and `show` holding the captured document's task."""
    task = json.loads((FIXTURES / TD).read_text())["task"]
    dest = Path(dest)
    dest.write_text(json.dumps({"list": [], "show": {task["id"]: task}, "fail": []}))
    return dest


def install_stubs(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (("tasks-ingest", tasks_stubs.INGEST_STUB), ("tasks", TASKS_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)


def _config(cfg: Path) -> None:
    (cfg / "tasks").mkdir(parents=True, exist_ok=True)
    (cfg / "tasks" / "projects.toml").write_text('[projects]\nzz = "/w/alpha"\n')


def cli_env(home: Path, state: Path, tasks_fixture: Path | None) -> dict[str, str]:
    """The reader's subprocess environment, key by key; the stub `tasks` comes first on PATH.
    Stubs, config and the call log live under `state`, outside its `obs/` directory. Without
    a tasks_fixture the fake knows no task."""
    state = Path(state)
    install_stubs(state / "stub-bin")
    _config(state / "cfg")
    if tasks_fixture is None:
        tasks_fixture = state / "tasks.json"
        tasks_fixture.write_text(json.dumps({"list": [], "show": {}, "fail": []}))
    return {"PATH": hq_path(f"{state / 'stub-bin'}:/usr/bin:/bin"), "HOME": str(home),
            "XDG_STATE_HOME": str(state), "XDG_CONFIG_HOME": str(state / "cfg"),
            "TASK_FIXTURE": str(tasks_fixture), "TASK_LOG": str(state / "tasks.log")}


def build_index(test, home: Path, state: Path, now_ms: int) -> None:
    """Run the indexer over `home` into state/obs and assert the run was complete."""
    root, env, _log = tasks_stubs.scratch(test, {"zz": "/w/alpha"})
    env["HOME"] = str(home)
    install_stubs(root / "bin")
    env["TASK_FIXTURE"] = str(write_task_fixture(root / "tasks.json"))
    env["TASK_LOG"] = str(root / "tasks.log")
    state_dir = Path(state) / "obs"
    pipeline.run(state_dir, env, list(stores.INDEX_HARNESSES), None, False, now_ms, declarations=DECLARATIONS)
    from obs.index import db
    conn = db.open_index_readonly(state_dir)
    try:
        rows = conn.execute("SELECT complete FROM index_runs").fetchall()
    finally:
        conn.close()
    assert rows and all(complete == 1 for (complete,) in rows), f"index run incomplete: {rows}"


def run_cli(args: list[str], env: dict, cwd: Path, raw: bool = False) -> tuple[int, list[dict] | str, str]:
    """Run bin/session-logs in cwd; return the exit code, stdout's JSON lines and stderr.
    With `raw`, stdout comes back as text (for --pretty, which is not JSON lines)."""
    done = subprocess.run([sys.executable, str(OBS / "bin/session-logs"), *args], env=env,
                          cwd=cwd, capture_output=True, text=True)
    if raw:
        return done.returncode, done.stdout, done.stderr
    return done.returncode, [json.loads(line) for line in done.stdout.splitlines() if line], done.stderr


# -- inline Codex rollouts: record builders and the shared TestCase base (no tests of its own) -----

def no_parent(_inherited_id):
    raise AssertionError("an unforked rollout never looks up an inherited thread")


def meta(thread, parent=None, agent_path=None, thread_source=None, **extra):
    payload = {"id": thread, "session_id": thread, "cwd": "/w/x", "cli_version": "0.164.0",
               "base_instructions": {"provenance": {"type": "model", "model": "creation-model"}}}
    if parent is not None or agent_path is not None:
        spawn = {"depth": 1}
        if parent is not None:
            spawn["parent_thread_id"] = parent
        if agent_path is not None:
            spawn["agent_path"] = agent_path
        payload["source"] = {"subagent": {"thread_spawn": spawn}}
        payload["thread_source"] = "subagent"
    else:
        payload["source"] = "cli"
        payload["thread_source"] = "user"
    if thread_source is not None:
        payload["thread_source"] = thread_source
    payload.update(extra)
    return {"timestamp": "2026-10-12T10:00:00.000Z", "type": "session_meta", "payload": payload}


def event(kind, **payload):
    return {"timestamp": "2026-10-12T10:00:01.000Z", "type": "event_msg",
            "payload": {"type": kind, **payload}}


def started(turn):
    return event("task_started", turn_id=turn)


def complete(turn, last="done"):
    return event("task_complete", turn_id=turn, last_agent_message=last)


def item(kind, **body):
    return {"timestamp": "2026-10-12T10:00:02.000Z", "type": "response_item",
            "payload": {"type": kind, **body}}


def message(role, text, **extra):
    block = "output_text" if role == "assistant" else "input_text"
    return item("message", role=role, content=[{"type": block, "text": text}], **extra)


class InlineRollouts(unittest.TestCase):
    def write(self, rows, name="rollout-2026-10-12T10-00-00-01900000-0000-7000-8000-0000000000ff.jsonl"):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        sub = "sessions/2026/10/12"
        path = Path(d.name) / ".codex" / sub / name
        path.parent.mkdir(parents=True)
        data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        path.write_bytes(data)
        return Place("codex", "codex", "personal", "live", f"{sub}/{name}", path), len(data)

    def read_inline(self, rows, inherited=no_parent, **kw):
        place, size = self.write(rows, **kw)
        return read_place(place)


def read_places(places, cross_file=True, context=()):
    """Exercise the pinned decoder at the reader boundary, with logical fixture roots."""
    roots = []
    for place in places:
        if place.store == 'explicit':
            continue
        root = place.path
        for _part in Path(place.relpath).parts[1:]:
            root = root.parent
        value = {'harness': place.harness, 'path': str(root)}
        if value not in roots:
            roots.append(value)
    with tempfile.TemporaryDirectory() as home, Client({'PATH': '/usr/bin:/bin', 'HOME': home}, OBS, harnesses=('claude-code', 'codex')) as client:
        outputs = client.request([{'path': place.relpath if place.store == 'explicit' else str(place.path),
                                  'read_path': str(place.path.absolute()), 'size': place.path.stat().st_size}
                                  for place in places], roots=roots, context=context,
                                 cross_file=cross_file, raw=True)
    return [reader.decoded(outputs[n], place) for n, place in enumerate(places)]


def read_place(place):
    return read_places([place])[0]
