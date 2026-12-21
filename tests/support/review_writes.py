"""A normalized write with the source bytes and session used by collection tests."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import socket

from obs.index import db
from support.dashboard_fixtures import add_call, add_event, add_file, add_session, add_task, add_turn

TASK = "demo-000001"
CLAUDE = "claude-code"
SID = "c0000000-0000-4000-8000-000000000099"
AT = 1700000003000


def transcript(path, tool="Write", result=None, error=None, at=AT, **fields):
    def stamp(ms):
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    if tool == "Write":
        args = dict(file_path=path, content="new\n")
    else:
        args = dict(file_path=path, old_string="old", new_string="new")
    result = result if result is not None else f"The file {path} has been updated successfully."
    block = dict(type="tool_result", tool_use_id="call", content=result)
    if error is not None:
        block.update(is_error=error)
    rows = [dict(type="assistant", timestamp=stamp(at), effort="high", sessionId=SID, uuid="one",
                 message=dict(id="response", model="m1", content=[dict(
                     type="tool_use", id="call", name=tool, input={**args, **fields})])),
            dict(type="user", timestamp=stamp(at+100), sessionId=SID, uuid="two", message=dict(content=[block]))]
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def seed(conn, root, *, harness=CLAUDE, task=TASK, existing=False, at=AT):
    path = str(root / "file")
    source = root / (SID + ".jsonl")
    add_file(conn, 1, harness, str(source))
    conn.execute("UPDATE files SET extractors=? WHERE file_id=1", (db.extractor_stamp(harness),))
    add_session(conn, 1, harness, SID, "demo", at-2000, at+5000)
    add_turn(conn, 1, harness, SID, "response", 1, at, effort="high")
    if not existing:
        add_task(conn, task, "demo")
        add_event(conn, task, 0, at-2000, "start", f"{harness}:{SID}")
    return path, source


def write(conn, path, source, tool="Write", at=AT, **kwargs):
    data = transcript(path, tool, at=at, **kwargs)
    Path(source).write_bytes(data)
    conn.execute("""UPDATE files SET size=?, byte_offset=?, span_sha256=?, span_stable=1, extractors=?,
                  index_host=?, store_origin='default' WHERE file_id=1""",
                 (len(data), len(data), sha256(data).hexdigest(), db.extractor_stamp(CLAUDE), socket.gethostname()))
    add_call(conn, 1, CLAUDE, SID, "response", "call", at, tool)
    conn.execute("UPDATE tool_calls SET duration_ms=100 WHERE file_id=1")
    conn.execute("INSERT INTO file_writes VALUES (1,?,?,'call',0,?,?,'ok')", (CLAUDE, SID, at, path))
