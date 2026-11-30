"""An index in a temp directory built by obs's own schema, with row helpers."""

import tempfile
from pathlib import Path

from obs.index import db


def add_file(conn, file_id, harness, path):
    """One `files` row; `path` is the transcript path the index records."""
    insert(conn, "files", {
        "file_id": file_id, "harness": harness, "path": path, "inode": file_id, "size": 1,
        "mtime_ms": 1, "byte_offset": 1, "indexed_at_ms": 1, "missing_since_ms": None,
        "usage_source": "none", "parser_state": "{}", "partial_tail": 0, "malformed_lines": 0,
        "indexed_schema": db.FILE_SCHEMA, "extractors": ""})


def insert(conn, table, row):
    """One row of `table` by column name, so the helpers never depend on column order."""
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                 tuple(row.values()))


def insert_session(conn, harness, session, parent=None, file_id=1):
    """One `sessions` row with cwd `/c`; `file_id` names an existing `files` row."""
    insert(conn, "sessions", {
        "file_id": file_id, "harness": harness, "session_id": session, "project": "p",
        "worktree": "main", "cwd": "/c", "entrypoint": "cli", "model_first": "m",
        "parent_session": parent, "superseded_by": None, "subagent": 0, "interactive": 1,
        "start_ms": 0, "end_ms": 9999, "human_turns": 0, "assistant_msgs": 0, "tool_calls": 0,
        "compactions": 0, "interruptions": 0, "active_seconds": 0.0, "questions": 0,
        "questions_with_rec": 0, "rec_accepted": 0, "rec_free_text": 0, "tasks_cmds": "{}",
        "commits": 0, "test_runs": 0, "waits": "[]", "harness_version": None})


def index_conn(case, directory=None):
    """The index in `directory` (default: a new temp directory), with files 1 and 2."""
    if directory is None:
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        directory = Path(tmp.name) / "obs"
    conn = db.open_index(directory)
    case.addCleanup(conn.close)
    for file_id in (1, 2):
        add_file(conn, file_id, "h", f"/f{file_id}")

    def add_session(harness, session, parent=None, file_id=1):
        insert_session(conn, harness, session, parent, file_id)

    def add_turn(harness, session, response, at_ms, context, output, file_id=1):
        insert(conn, "turns", {
            "file_id": file_id, "harness": harness, "session_id": session, "response_id": response,
            "seq": 0, "at_ms": at_ms, "model": "m", "context_tokens": context, "cached_tokens": 0,
            "cache_write_tokens": 0, "uncached_tokens": context, "output_tokens": output,
            "thinking_tokens": 0, "context_window": None, "after_compaction": 0,
            "output_text_bytes": 0, "prompt_bytes": 0, "native": "{}", "effort": None})

    return conn, add_session, add_turn
