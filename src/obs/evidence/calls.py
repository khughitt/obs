"""What a tool call wrote, ran, and did to tasks, read from normalized calls and shell commands.
Pure; builds adapter rows that hold paths, classes, ids and outcomes, never command text.
Lifecycle commands come only from executed positions of parsed shell commands."""

import json
import posixpath
import re

from obs.evidence import shell_clear

PLACE_VERSION = "place-v3"
STATUSES = ("ok", "failed", "unknown", "resolved")
# A `cd` target the shell would expand (home, parameters, globs) is not read.
UNREAD_TARGET = re.compile(r"^~|[$*?\[]")
TASK_ID = re.compile(r"[a-z0-9]+-[0-9a-f]{6}")
LIFECYCLE = ("start", "park", "done", "drop")
# each lifecycle verb's own value-taking options (from `tasks <verb> --help`), skipped
# together with their value before the task id positional; a flag with no value
# (--force, --json, --pretty, -h) is skipped alone, whatever the verb.
TASKS_VERB_VALUED = {
    "start": frozenset({"-C", "--color"}),
    "note": frozenset({"-C", "--color"}),
    "park": frozenset({
        "-C", "--color", "--waiting-on", "--reason", "--complexity",
        "--needs", "--require", "--pin", "--minutes",
        "--decision", "--decision-kind", "--decision-origin", "--decision-text",
        "--artifact-repo", "--artifact-path", "--artifact-commit", "--artifact-sha256",
        "--by", "--source", "--on-decision",
    }),
    "done": frozenset({"-C", "--color"}),
    "drop": frozenset({"-C", "--color"}),
}


def _after_cd(words, current):
    """The directory current after a `cd` segment: its target resolved lexically against
    `current`, or None when the target cannot be read (a `~`, `$` or glob, a bare or
    optioned `cd`) or is relative and `current` is unknown."""
    target = words[1] if len(words) == 2 else None
    if target is None or target.startswith("-") or UNREAD_TARGET.search(target):
        return None
    if not posixpath.isabs(target):
        if current is None:
            return None
        target = posixpath.join(current, target)
    return posixpath.normpath(target)


def walk(command, cwd):
    """Each executed segment of a parsed shell command with the directory current there:
    the call's working directory (when absolute) first, then each readable `cd` target
    applied after its own segment; None while unknown. None when the command cannot be
    parsed. Never touches the filesystem."""
    parsed = shell_clear.chain(command) if command is not None else None
    if not parsed:
        return None
    current = posixpath.normpath(cwd) if isinstance(cwd, str) and posixpath.isabs(cwd) else None
    out = []
    for words in parsed["segments"]:
        out.append((words, current))
        if words[0] == "cd":
            current = _after_cd(words, current)
    return out


def places(command, cwd):
    """The directories a shell call acted in: its working
    directory when absolute, then the target of each `cd <dir>` segment of the parsed
    command, resolved lexically against the directory current there. A target that
    cannot be read (a `~`, `$` or glob, a bare or optioned `cd`) is skipped and leaves
    the current directory unknown, so a relative target after it is skipped too.
    Only consecutive duplicates are dropped, so the directory a call ends in is always
    the last. Never touches the filesystem."""
    current = cwd if isinstance(cwd, str) and posixpath.isabs(cwd) else None
    found = [posixpath.normpath(current)] if current else []
    for words, here in walk(command, cwd) or ():
        if words[0] != "cd":
            continue
        current = _after_cd(words, here)
        if current is not None and (not found or found[-1] != current):
            found.append(current)
    return found


def _positionals(args, valued):
    """`args` with every option removed; a valued option's following value is dropped
    with it, so a task id right after `--reason review` is never mistaken for a
    dropped option's value."""
    positionals, index = [], 0
    while index < len(args):
        arg = args[index]
        if arg.startswith("-"):
            index += 2 if arg in valued else 1
        else:
            positionals.append(arg)
            index += 1
    return positionals


def lifecycle(command):
    parsed = shell_clear.chain(command) if command is not None else None
    if parsed is None:
        return []
    found = []
    for words in parsed["segments"]:
        if not words or words[0] != "tasks":
            continue
        verb, rest = shell_clear.tasks_verb(words[1:])
        if verb not in TASKS_VERB_VALUED:
            continue
        args = _positionals(rest, TASKS_VERB_VALUED[verb])
        if not args or not TASK_ID.fullmatch(args[0]):
            continue
        task_id = args[0]
        if verb == "note":
            text = args[1] if len(args) > 1 else ""
            verb = next((kind for kind in ("review", "concerns") if text.startswith(kind + ":")), None)
        if verb in (*LIFECYCLE, "review", "concerns"):
            found.append({"verb": verb, "task_id": task_id, "certain": parsed["all_and"]})
    return found


def _check(status):
    if status not in STATUSES:
        raise ValueError(f"unknown call status {status!r}")


def write_rows(session_id, key, at_ms, paths, status, seqs=None):
    _check(status)
    seqs = range(len(paths)) if seqs is None else seqs
    return [{"table": "file_writes", "session_id": session_id, "call_id": key, "seq": seq,
             "at_ms": at_ms, "path": path, "status": status}
            for seq, path in zip(seqs, paths, strict=True)]


def shell_rows(session_id, call_id, at_ms, commands, directories):
    """One row per command; `directories` holds the directory current for each."""
    out = []
    for seq, (command, cwd) in enumerate(zip(commands, directories, strict=True)):
        result = shell_clear.clearance(command)
        out.append({"table": "shell_calls", "session_id": session_id, "call_id": call_id, "seq": seq,
                    "at_ms": at_ms, "cleared": result["cleared"],
                    "destinations": json.dumps(result["destinations"]), "extractor": shell_clear.VERSION,
                    "places": json.dumps(places(command, cwd))})
    return out


def lifecycle_rows(session_id, call_id, at_ms, found, statuses):
    out = []
    for entries, status in zip(found, statuses, strict=True):
        _check(status)
        for entry in entries:
            out.append({"table": "task_commands", "session_id": session_id, "call_id": call_id,
                        "seq": len(out), "at_ms": at_ms, "verb": entry["verb"], "task_id": entry["task_id"],
                        "status": status if entry["certain"] else "unknown"})
    return out
