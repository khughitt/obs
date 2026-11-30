"""Synthetic index rows for the trace report: one task, its occurrence notes, and the
sessions, calls and responses around them. Builders compose per test; `index` lays the
task and one finished index run every test starts from."""

import json

from support.dashboard_fixtures import _insert, ms

TASK = "demo-00000a"
BASE = ms(2026, 10, 20, 11)


def at(seconds):
    return BASE + seconds * 1000


def task(conn, task_id=TASK, *, evidence=8, parent=None, process="direct", divergent=None,
         missing=None, body="BODY-MARKER"):
    _insert(conn, "task_records", project="demo", task_id=task_id, status="doing",
            title=f"{task_id} TITLE-MARKER {body}", parent=parent, process=process,
            created_ms=BASE, child_count=0, indexed_at_ms=at(9000), missing_since_ms=missing,
            divergent=None if divergent is None else json.dumps(divergent),
            evidence_version=evidence)


def run(conn, started, finished, complete=1):
    _insert(conn, "index_runs", started_ms=started, finished_ms=finished, complete=complete)


def index(conn):
    task(conn)
    run(conn, at(8000), at(8100))


def source(conn, file_id, harness, sid, *, parent=None, subagent=0, superseded_by=None,
           missing=None, read_path=None, usage_source="record", tasks_cmds=None,
           path=None):
    """A source file and its session row."""
    _insert(conn, "files", file_id=file_id, harness=harness,
            path=path or f"/PATH-MARKER/{file_id}.jsonl", inode=file_id, size=0, mtime_ms=0,
            byte_offset=0, indexed_at_ms=at(8050), missing_since_ms=missing,
            usage_source=usage_source, read_path=read_path)
    _insert(conn, "sessions", file_id=file_id, harness=harness, session_id=sid, project="demo",
            worktree=None, cwd="/c", entrypoint="cli", model_first="m", parent_session=parent,
            superseded_by=superseded_by, subagent=subagent, interactive=0 if subagent else 1,
            start_ms=at(0), end_ms=at(7000), human_turns=1, assistant_msgs=1, tool_calls=0,
            compactions=0, interruptions=0, active_seconds=60.0, questions=0,
            questions_with_rec=0, rec_accepted=0, rec_free_text=0,
            tasks_cmds=json.dumps(tasks_cmds or {}), commits=0, test_runs=0, waits="[]")


def occurrence(conn, note, seconds, state, key=None, detail=None, task_id=TASK):
    _insert(conn, "task_events", task_id=task_id, note_index=note, at_ms=at(seconds),
            kind="occurrence", session_key=key, state=state,
            detail=json.dumps(detail or {}, sort_keys=True), evidence_class="observed")


def note(conn, note_index, seconds, key=None, task_id=TASK):
    """A discussion note: indexed as a plain note, never an occurrence."""
    _insert(conn, "task_events", task_id=task_id, note_index=note_index, at_ms=at(seconds),
            kind="note", session_key=key, state=None, detail=None, evidence_class="claimed")


def lifecycle(conn, task_id, note_index, seconds, kind, key):
    _insert(conn, "task_events", task_id=task_id, note_index=note_index, at_ms=at(seconds),
            kind=kind, session_key=key, state=None, detail=None, evidence_class="observed")


def gate(conn, task_id, note_index, seconds, stage):
    _insert(conn, "task_events", task_id=task_id, note_index=note_index, at_ms=at(seconds),
            kind="gate", session_key=None, state=stage, detail=None, evidence_class="claimed")


def turn(conn, file_id, harness, sid, response, seq, seconds, *, prompt=0, uncached=80,
         output=10, offset_ms=0):
    _insert(conn, "turns", file_id=file_id, harness=harness, session_id=sid,
            response_id=response, seq=seq, at_ms=at(seconds) + offset_ms, model="m",
            context_tokens=uncached, cached_tokens=0, cache_write_tokens=0,
            uncached_tokens=uncached, output_tokens=output, thinking_tokens=0,
            after_compaction=0, output_text_bytes=0, prompt_bytes=prompt, native="{}",
            effort=None)


def call(conn, file_id, harness, sid, response, call_id, seconds, *, tool="Bash", offset_ms=0):
    _insert(conn, "tool_calls", file_id=file_id, harness=harness, session_id=sid,
            response_id=response, call_id=call_id, at_ms=at(seconds) + offset_ms, tool=tool,
            input_bytes=10, result_bytes=10, is_error=0, interrupted=0, truncation="none")
