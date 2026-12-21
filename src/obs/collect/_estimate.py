"""One observed model across every qualifying writer's complete window."""

import posixpath
import sqlite3

from obs.collect._writers import group_id
from obs.decoder import proof
from obs.index import db


def unknown(reason):
    return {"status": "unknown", "reason": reason}


def label(value):
    return value if value and value.strip() and len(value.splitlines()) == 1 and not value.endswith(("\r", "\n")) else None


def completed(row):
    return (row["start"] == row["at_ms"] and row["duration_ms"] is not None and row["duration_ms"] >= 0
            and row["result_bytes"] is not None and row["truncation"] in (None, "none")
            and not row["is_error"] and not row["interrupted"] and row["exit_code"] in (None, 0)
            and not row["failure_mode"])


def unlinked(row):
    return (db.DECODER_EXTRACTOR == f"decoder:{proof.PIN}" and not row["has_call"]
            and row["harness"] == "codex" and row["status"] == "ok" and row["tool"] is None
            and row["call_id"].startswith("exec-") and len(row["call_id"]) > 5)


def eligible(index, selected, row):
    at = row["at_ms"]
    end = at + (row["duration_ms"] or 0)
    return not row["duplicate"] and index.owners.eligible(selected.scope, row["session"], at, end)


def _paths(group):
    paths = {w["path"] for w in group}
    if (len(paths) != len(group) or len({w["at_ms"] for w in group}) != 1
            or any(not p or not p.startswith("/") or p.startswith("//") or posixpath.normpath(p) != p for p in paths)):
        return None
    return paths


def _commands(conn, key):
    try:
        return any(conn.execute(f"SELECT 1 FROM {table} WHERE file_id=? AND harness=? AND session_id=? AND call_id=?",
                                key).fetchone() for table in ("shell_calls", "tool_commands"))
    except sqlite3.OperationalError:
        return True


def _shadow(index, attempt):
    """An unknown supplies no credit. Drop it only alongside a unique, strictly contained item."""
    key = group_id(attempt)
    group = index.group(attempt)
    paths = _paths(group)
    if (not paths or attempt["harness"] != "codex" or attempt["tool"] != "exec"
            or not completed(attempt) or not attempt["duration_ms"] or attempt["command_count"] not in (0, None)
            or not all(w["status"] == "unknown" for w in group) or _commands(index.conn, key)):
        return False
    start = attempt["start"]
    end = start + attempt["duration_ms"]
    matches = set()
    for path in paths:
        for other in index.paths[path]:
            rival = group_id(other)
            if rival == key or rival[:3] != key[:3]:
                continue
            at = other["at_ms"]
            if other["tool"] is not None:
                duration = other["duration_ms"]
                if min(at, other["start"]) <= end and (duration is None or duration < 0
                                                        or max(at, other["start"]) + duration >= start):
                    return False
            elif start <= at <= end:
                if not start < at < end:
                    return False
                matches.add(rival)
    if len(matches) != 1:
        return False
    item = index.operations[next(iter(matches))]
    return _paths(item) == paths and all(unlinked(w) and not w["duplicate"] for w in item)


def evaluate(index, selections):
    models = set()
    incomplete = missing = includes_unlinked = False
    for selected in selections:
        writers = set()
        for row in selected.writes:
            if row["status"] == "resolved":
                continue
            if not eligible(index, selected, row):
                incomplete = True
            elif row["status"] == "unknown" and _shadow(index, row):
                continue
            elif unlinked(row):
                includes_unlinked = True
                writers.add(row["session"])
            elif row["status"] == "ok" and completed(row):
                writers.add(row["session"])
            else:
                incomplete = True
        if not writers:
            missing = True
        for writer in writers:
            values = [label(model) for at, model in index.turns(writer)
                      if selected.scope.start <= at < selected.scope.cutoff and model != "<synthetic>"]
            if not values or None in values:
                incomplete = True
            models.update((writer.split(":", 1)[0], value) for value in values if value)
    if len(models) > 1:
        return unknown("ambiguous")
    if incomplete or missing or not models:
        return unknown("incomplete" if incomplete else "no-match")
    (harness, model), = models
    return {"status": "inferred", "source": "obs-write-window-v1", "harness": harness,
            "model": model, "includes_unlinked_changes": includes_unlinked}
