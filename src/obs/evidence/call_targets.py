"""Content-free call candidates: the task-id words, paths and project prefixes a tool call
names. Pure; stores no command text.
Resolution to targets happens at report time, never here."""

import json
import posixpath
import re

from obs.evidence import calls

VERSION = "call-targets-v1"
NOT_A_PATH = re.compile(r"[$*?\[]")


def _result(parsed, tasks=(), paths=(), prefixes=()):
    return {"parsed": parsed, "tasks": sorted(set(tasks)), "paths": sorted(set(paths)),
            "prefixes": sorted(set(prefixes))}


def _join(path, cwd):
    """`path` lexically normalized against `cwd`; None when it is relative and `cwd` is
    not known."""
    if path.startswith("~/"):
        below = posixpath.normpath(path[2:])
        return None if below == ".." or below.startswith("../") else posixpath.join("~/", below).removesuffix("/.")
    if path.startswith("~"):
        return None
    if posixpath.isabs(path):
        return posixpath.normpath(path)
    if isinstance(cwd, str) and posixpath.isabs(cwd):
        return posixpath.normpath(posixpath.join(cwd, path))
    return None


def _candidate(word):
    """The path-shaped text of a word, or of a `key=value` word's value; else None."""
    if "=" in word:
        key, value = word.split("=", 1)
        if "/" not in key:
            word = value
    if "/" not in word or NOT_A_PATH.search(word) or "://" in word or re.search(r"\s", word):
        return None
    return word


def shell(command, cwd):
    segments = calls.walk(command, cwd)
    if segments is None:
        return _result(False)
    parsed, tasks, paths, prefixes = True, [], [], []
    for words, here in segments:
        for index, word in enumerate(words):
            if calls.TASK_ID.fullmatch(word):
                tasks.append(word)
            if words[0] == "tasks":
                if word == "--project" and index + 1 < len(words):
                    prefixes.append(words[index + 1])
                elif word.startswith("--project="):
                    prefixes.append(word.split("=", 1)[1])
            found = _candidate(word)
            if found is None:
                continue
            joined = _join(found, here)
            if joined is None:
                parsed = False
            else:
                paths.append(joined)
    prefixes = [prefix for prefix in prefixes if prefix and not prefix.startswith("-")]
    return _result(parsed, tasks, paths, prefixes)


def merge(parts):
    return _result(all(part["parsed"] for part in parts),
                   (task for part in parts for task in part["tasks"]),
                   (path for part in parts for path in part["paths"]),
                   (prefix for part in parts for prefix in part["prefixes"]))


def row(session_id, call_id, record_offset, seq, at_ms, result):
    """The `call_candidates` row of one call: JSON arrays, no command text."""
    return {"table": "call_candidates", "session_id": session_id, "call_id": call_id,
            "record_offset": record_offset, "seq": seq, "at_ms": at_ms, "parsed": int(result["parsed"]),
            "tasks": json.dumps(result["tasks"]), "paths": json.dumps(result["paths"]),
            "prefixes": json.dumps(result["prefixes"])}
