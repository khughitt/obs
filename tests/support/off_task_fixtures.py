"""Off-task call shapes rewritten onto synthetic roots: relay's main checkout `/w/relay`, another project's checkout
`/w/ops`, `HOME=/h`. Codex exec scripts, Codex plain `exec_command` function calls and Claude
Code Bash calls carry the same five shapes; each entry gives the row the adapters must emit."""

import datetime
import json

RELAY = "/w/relay"
TYPED = "/w/relay/.worktrees/typed"
SESSION = "relay-s"
FILE_ID = 1
LABELS = ("L134", "L139", "L147", "L154", "L163")

# label -> (command, directory the call runs in)
COMMANDS = {
    "L134": ("sed -n 1,40p ~/.agents/skills/tdd/SKILL.md; cat ~/.config/tasks/registry.toml", RELAY),
    "L139": ("cat /w/ops/identity-mirror.toml && /w/ops/bin/capture list", RELAY),
    "L147": ("/w/ops/bin/capture run", RELAY),
    # A script loop the parser cannot read.
    "L154": ('for t in "$@"; do /w/ops/bin/capture "$t"; done', RELAY),
    "L163": ("plan-check docs/plans/p.md", TYPED),
}
# The Codex exec script's version of L154: a template string.
EXEC_L154 = "for t in ${targets}; do /w/ops/bin/capture $t; done"

EXPECT = {
    "L134": {"parsed": True, "tasks": [], "paths": ["~/.agents/skills/tdd/SKILL.md", "~/.config/tasks/registry.toml"]},
    "L139": {"parsed": True, "tasks": [], "paths": ["/w/ops/bin/capture", "/w/ops/identity-mirror.toml"]},
    "L147": {"parsed": True, "tasks": [], "paths": ["/w/ops/bin/capture"]},
    "L154": {"parsed": False, "tasks": [], "paths": []},
    "L163": {"parsed": True, "tasks": [], "paths": ["/w/relay/.worktrees/typed/docs/plans/p.md"]},
}


def stamp(index):
    return f"2026-10-20T10:{index:02d}:00.000Z"


def ms(index):
    moment = datetime.datetime(2026, 10, 20, 10, index, tzinfo=datetime.timezone.utc)
    return int(moment.timestamp() * 1000)


def _codex_record(kind, payload, index):
    return json.dumps({"timestamp": stamp(index), "type": kind, "payload": payload}) + "\n"


def _codex_exec(label, index):
    command, cwd = COMMANDS[label]
    cmd = json.dumps({"cmd": command, "workdir": cwd}) if cwd != RELAY else json.dumps({"cmd": command})
    if label == "L154":
        cmd = "{cmd: `" + EXEC_L154 + "`}"
    script = f"const r = await tools.exec_command({cmd});"
    return _codex_record("response_item", {"type": "custom_tool_call", "status": "completed",
                                          "call_id": f"x{label}", "name": "exec", "input": script}, index)


def _codex_function(label, index):
    command, cwd = COMMANDS[label]
    arguments = {"cmd": command}
    if cwd != RELAY:
        arguments["workdir"] = cwd
    return _codex_record("response_item", {"type": "function_call", "call_id": f"f{label}",
                                          "name": "exec_command", "arguments": json.dumps(arguments)}, index)


def _claude(label, index):
    command, cwd = COMMANDS[label]
    # The call after a text block sits at content index 1.
    content = [{"type": "tool_use", "id": f"c{label}", "name": "Bash", "input": {"command": command}}]
    if label == "L154":
        content.insert(0, {"type": "text", "text": "looping"})
    return json.dumps({
        "type": "assistant", "timestamp": stamp(index), "sessionId": SESSION, "cwd": cwd,
        "entrypoint": "cli", "isSidechain": False, "uuid": f"u{label}", "requestId": f"req_{label}",
        "message": {"role": "assistant", "model": "claude-fable-5-1", "content": content,
                    "usage": {"input_tokens": 2, "output_tokens": 5}}}) + "\n"


HEADERS = {
    "codex": [_codex_record("session_meta", {"id": SESSION, "cwd": RELAY, "originator": "codex-tui",
                                             "thread_source": "user"}, 0),
              _codex_record("turn_context", {"model": "gpt-5.6-sol", "effort": "high", "cwd": RELAY}, 1)],
    "claude-code": [json.dumps({"type": "user", "timestamp": stamp(0), "sessionId": SESSION, "cwd": RELAY,
                                "entrypoint": "cli", "isSidechain": False, "uuid": "u0",
                                "message": {"role": "user", "content": [{"type": "text", "text": "go"}]}}) + "\n"],
}
HEADERS["codex-function"] = HEADERS["codex"]
BUILD = {"codex": _codex_exec, "codex-function": _codex_function, "claude-code": _claude}
CALL_ID = {"codex": "x", "codex-function": "f", "claude-code": "c"}

# Call i lands on minute 10 + i, after the header's records.
RELAY_CALLS = {
    key: [{"label": label, "call_id": CALL_ID[key] + label, "line": build(label, 10 + position),
           "at_ms": ms(10 + position), "seq": 1 if key == "claude-code" and label == "L154" else 0,
           "expect": EXPECT[label]}
          for position, label in enumerate(LABELS)]
    for key, build in BUILD.items()
}


def relay_lines(key):
    """The key's whole transcript: header records, then the five calls in order."""
    return HEADERS[key] + [call["line"] for call in RELAY_CALLS[key]]


def offsets(lines):
    out, at = [], 0
    for line in lines:
        out.append(at)
        at += len(line.encode("utf-8"))
    return out


def call_offsets(key):
    """Each call's record byte offset in `relay_lines(key)`."""
    return offsets(relay_lines(key))[len(HEADERS[key]):]


def _rows(key, harness):
    return [{"file_id": FILE_ID, "harness": harness, "session_id": SESSION, "call_id": call["call_id"],
             "record_offset": offset, "seq": call["seq"], "at_ms": call["at_ms"],
             "parsed": int(call["expect"]["parsed"]), "tasks": call["expect"]["tasks"],
             "paths": call["expect"]["paths"], "prefixes": []}
            for call, offset in zip(RELAY_CALLS[key], call_offsets(key), strict=True)]


# The Codex exec calls as `call_candidates` rows, lists decoded (Task 3's `off_task` input).
RELAY_ROWS = _rows("codex", "codex")
RELAY_FUNCTION_ROWS = _rows("codex-function", "codex")
L139_MS = RELAY_CALLS["codex"][1]["at_ms"]
L163_MS = RELAY_CALLS["codex"][4]["at_ms"]
# One session's single compact run, spanning every call's offset.
RELAY_RUNS = [{"file_id": FILE_ID, "harness": "codex", "session_id": SESSION,
               "start_offset": offsets(relay_lines("codex"))[0], "end_offset": call_offsets("codex")[-1],
               "start_ms": ms(0), "end_ms": ms(14)}]
