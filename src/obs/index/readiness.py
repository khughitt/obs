"""obs index-state: each indexed transcript's retention readiness under contract 2
(docs/operations.md). Reads one snapshot of the index
and fresh path metadata; never writes, migrates, reindexes or backfills."""

from contextlib import nullcontext
import errno
import json
import os
import stat

from obs.index import db


CONTRACT = 2
REASONS = ("index_schema_stale", "extractors_stale", "missing", "unavailable", "replaced",
           "modified", "fingerprint_missing", "observation_unstable", "partial_tail",
           "unread_bytes", "identity_missing", "identity_conflict", "identity_mismatch")
NO_IDENTITY = {"thread_id": None, "ancestors": [], "conflicts": []}

SELECT = """
SELECT f.path, f.harness, f.size, f.mtime_ms, f.device, f.inode, f.byte_offset,
       f.partial_tail, f.indexed_schema, f.missing_since_ms, f.extractors, f.span_sha256,
       f.span_stable, f.malformed_lines, json_extract(f.parser_state, '$.identity') AS identity,
       COALESCE(u.records, 0) AS unrecognized,
       EXISTS (SELECT 1 FROM sessions s WHERE s.file_id = f.file_id AND s.subagent IS NULL) AS role_unknown
FROM files f LEFT JOIN (
  SELECT file_id, SUM(records) AS records FROM record_counts WHERE known = 0 GROUP BY file_id
) u ON u.file_id = f.file_id
ORDER BY f.path
"""


def read(conn):
    """Every file row, from one snapshot."""
    with nullcontext() if conn.in_transaction else db.read_snapshot(conn):
        cursor = conn.execute(SELECT)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]


def observe(path):
    """A fresh stat of `path`, following symlinks, or its OSError."""
    try:
        return os.stat(path)
    except OSError as error:
        return error


def _symlink(path):
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return None


def _identity(row, filename_claim):
    if row["harness"] != "codex":
        return None
    claimed = json.loads(row["identity"]) if row["identity"] else NO_IDENTITY
    return {"thread_id": claimed["thread_id"], "filename_id": filename_claim["index_thread"] if filename_claim else None,
            "ancestors": claimed["ancestors"], "conflicts": claimed["conflicts"]}


def evaluate(row, observed, *, filename_claim):
    """Evaluate retention readiness with reason codes in REASONS order."""
    failed = isinstance(observed, OSError)
    identity = _identity(row, filename_claim)
    reasons = []
    if row["indexed_schema"] != db.FILE_SCHEMA:
        reasons.append("index_schema_stale")
    if row["extractors"] != db.extractor_stamp(row["harness"]):
        reasons.append("extractors_stale")
    if row["missing_since_ms"] is not None:
        reasons.append("missing")
    if failed:
        reasons.append("unavailable")
    else:
        if (observed.st_dev, observed.st_ino) != (row["device"], row["inode"]):
            reasons.append("replaced")
        if (observed.st_size, observed.st_mtime_ns // 1_000_000) != (row["size"], row["mtime_ms"]):
            reasons.append("modified")
    if row["span_sha256"] is None:
        reasons.append("fingerprint_missing")
    elif not row["span_stable"]:
        reasons.append("observation_unstable")
    if row["partial_tail"]:
        reasons.append("partial_tail")
    if row["byte_offset"] != row["size"]:
        reasons.append("unread_bytes")
    if identity is not None:
        if identity["thread_id"] is None:
            reasons.append("identity_missing")
        if identity["conflicts"]:
            reasons.append("identity_conflict")
        if identity["filename_id"] is None or identity["filename_id"] != identity["thread_id"]:
            reasons.append("identity_mismatch")
    elif row.get("role_unknown"):
        reasons.append("identity_missing")
    return {
        "path": row["path"], "harness": row["harness"], "size": row["size"],
        "mtime_ms": row["mtime_ms"], "device": row["device"], "inode": row["inode"],
        "byte_offset": row["byte_offset"], "partial_tail": bool(row["partial_tail"]),
        "indexed_schema": row["indexed_schema"], "missing_since_ms": row["missing_since_ms"],
        "indexed_span": ({"length": row["byte_offset"], "sha256": row["span_sha256"]}
                         if row["span_sha256"] is not None else None),
        "observed": None if failed else {
            "device": observed.st_dev, "inode": observed.st_ino, "size": observed.st_size,
            "mtime_ms": observed.st_mtime_ns // 1_000_000},
        "observed_error": errno.errorcode[observed.errno] if failed else None,
        "malformed_lines": row["malformed_lines"], "unrecognized_records": row["unrecognized"],
        "identity": identity, "ready": not reasons, "not_ready": reasons,
    }


def state(conn, now_ms, *, filename_claims):
    """The whole contract-2 object. Paths are stat'ed after the snapshot, so a file indexed
    in between reads as modified: the error falls on the side of not ready."""
    rows = read(conn)
    files = []
    for row in rows:
        path = row["path"]
        claim = filename_claims[path] if row["harness"] == "codex" else None
        record = evaluate(row, observe(path), filename_claim=claim)
        record["symlink"] = _symlink(path)
        files.append(record)
    # `schema` is the stamp a current file carries, the value `index_schema_stale` compares.
    return {"contract": CONTRACT, "schema": db.FILE_SCHEMA, "observed_at_ms": now_ms, "files": files}


def render(payload):
    lines = ["ready  harness      reasons  path"]
    for record in payload["files"]:
        lines.append(f"{'ready' if record['ready'] else '-':5}  {record['harness']:11}  "
                     f"{','.join(record['not_ready']) or '-'}  {record['path']}")
    ready = sum(record["ready"] for record in payload["files"])
    lines.append(f"ready {ready}/{len(payload['files'])}")
    return "\n".join(lines)
