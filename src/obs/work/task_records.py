"""Task records as the tasks CLI lists and shows them, and their copies across checkouts."""

import hashlib
import json
import os
from pathlib import Path
import subprocess


STATUSES = ("idea", "todo", "doing", "blocked", "shelved", "done", "dropped")
# Kinds whose records live in one directory outside the code tree: their worktrees hold no
# copies of their own, so every worktree reads the same record.
ONE_COPY = ("detached", "linked")
LISTING_ERRORS = (KeyError, OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError)


def _tasks_json(command, env):
    result = subprocess.run(command, text=True, capture_output=True, check=False, env=env)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout,
                                            result.stderr)
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise ValueError(f"{command[0]} returned a non-object JSON payload")
    return payload


def _no_project(error):
    """Whether a `tasks list` failure is the harness's own "no tasks project here", not
    a real failure: `{"error": {"kind": "no_project", ...}}` on stderr."""
    try:
        return json.loads(error.stderr or "").get("error", {}).get("kind") == "no_project"
    except (AttributeError, json.JSONDecodeError):
        return False


def _benign_warning(warning, roots):
    """Whether a `tasks list` warning is a local/edge note rather than an omitted project."""
    if warning == "registry is empty" and not roots:
        return True
    if warning.startswith("current project ") and warning.endswith(" is not registered"):
        return True
    if ": dependency " in warning and warning.endswith(" is unreachable"):
        return True
    if ": wake target " in warning and " is unreachable" in warning:
        return True
    return False


def warned_projects(warnings, roots):
    """Map each warned registered prefix to its warning; raise ValueError on any other
    non-benign listing warning."""
    warned = {}
    for warning in warnings:
        if _benign_warning(warning, roots):
            continue
        parts = warning.split()
        if len(parts) >= 2 and parts[0] == "project" and parts[1].rstrip(":") in roots:
            warned[parts[1].rstrip(":")] = warning
            continue
        raise ValueError(warning)
    return warned


def listing(env, checkout=None):
    """Every task summary and warning a checkout lists; without one, every registered root's.

    A worktree checkout whose branch carries no tasks project lists no copies rather
    than failing: it has nothing to say about any task, not a listing gone wrong.
    """
    scope = ["-C", str(checkout)] if checkout is not None else []
    command = ["tasks", *scope, "list", *([] if checkout is not None else ["--all-projects"])]
    for status in STATUSES:
        command.extend(("--status", status))
    try:
        payload = _tasks_json(command, env)
    except subprocess.CalledProcessError as error:
        if checkout is not None and _no_project(error):
            return [], []
        raise
    listed = payload.get("tasks")
    if not isinstance(listed, list):
        raise ValueError("tasks list returned no task list")
    warnings = payload.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        raise ValueError("tasks list returned invalid warnings")
    return listed, warnings


def layouts(env):
    """Each registered prefix's records directory and kind from `tasks projects`; the kind
    is None for a project whose config could not be read."""
    rows = _tasks_json(["tasks", "projects"], env).get("projects")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("tasks projects returned no project list")
    return {row["prefix"]: (Path(row["records"]), row.get("kind")) for row in rows}


def show(env, checkout, task_id):
    show = _tasks_json(["tasks", "-C", str(checkout), "show", task_id], env)
    task = show.get("task")
    if not isinstance(task, dict) or task.get("id") != task_id:
        raise ValueError(f"tasks show returned the wrong id for {task_id}")
    return show


def choose(copies, root):
    """The copy to index: newest `updated`, then the registered root, then path order."""
    return min(copies, key=lambda copy: (-copy[1], copy[0] != root, str(copy[0])))


def removed(checkout):
    """Whether a worktree git listed is gone: its directory, or the `.git` file that makes it
    a worktree (removal can delete that first, leaving `tasks` a git error), no longer exists.
    An unreadable one is not gone, so a read that fails there still fails the run."""
    try:
        os.lstat(Path(checkout) / ".git")
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def record_bytes(records, task_id):
    try:
        return (Path(records) / "tasks" / f"{task_id}.md").read_bytes()
    except OSError:
        return None


def copies_digest(task_id, copies, homes):
    """A digest of every copy's checkout, `updated` and record bytes: when it changes, the
    divergence check reruns even if the winning copy did not change."""
    digest = hashlib.sha256()
    for checkout, updated_ms, _ in sorted(copies, key=lambda copy: str(copy[0])):
        data = record_bytes(homes[checkout], task_id)
        digest.update(f"{checkout}\0{updated_ms}\0".encode())
        digest.update(hashlib.sha256(data).digest() if data is not None else b"-")
    return digest.hexdigest()


def divergent(env, chosen, copies, checkout, homes):
    """Checkouts whose copy holds a note the chosen copy lacks, compared by (at, text).

    Equal `updated` is not equal content; only a byte-identical record file is.
    """
    task_id = chosen["task"]["id"]
    have = {(note["at"], note["text"]) for note in chosen["task"].get("notes") or []}
    mine = record_bytes(homes[checkout], task_id)
    lacking = []
    for other, _, _ in copies:
        if other == checkout:
            continue
        if mine is not None and record_bytes(homes[other], task_id) == mine:
            continue
        notes = show(env, other, task_id)["task"].get("notes") or []
        if any((note["at"], note["text"]) not in have for note in notes):
            lacking.append(str(other))
    return sorted(lacking)
