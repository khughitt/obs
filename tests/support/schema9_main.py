"""The index schema as main's obs left it at schema 9 (34af57c): `index.SCHEMA` copied
verbatim, before outcome measures added `files.extractors`, `task_records.spec`, `plan`
and `evidence_version`, `shell_calls` (with `places`) and the evidence and outcome tables."""

import os
from pathlib import Path
import sqlite3

VERSION = 9

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  file_id INTEGER PRIMARY KEY, harness TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
  inode INTEGER NOT NULL, size INTEGER NOT NULL, mtime_ms INTEGER NOT NULL,
  byte_offset INTEGER NOT NULL DEFAULT 0, indexed_at_ms INTEGER NOT NULL,
  missing_since_ms INTEGER, usage_source TEXT NOT NULL DEFAULT 'none',
  parser_state TEXT NOT NULL DEFAULT '{}', partial_tail INTEGER NOT NULL DEFAULT 0,
  malformed_lines INTEGER NOT NULL DEFAULT 0, indexed_schema INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, project TEXT, worktree TEXT, cwd TEXT, entrypoint TEXT,
  model_first TEXT, parent_session TEXT, superseded_by TEXT, subagent INTEGER NOT NULL,
  interactive INTEGER NOT NULL, start_ms INTEGER, end_ms INTEGER,
  human_turns INTEGER NOT NULL, assistant_msgs INTEGER NOT NULL, tool_calls INTEGER NOT NULL,
  compactions INTEGER NOT NULL, interruptions INTEGER NOT NULL, active_seconds REAL NOT NULL,
  questions INTEGER NOT NULL, questions_with_rec INTEGER NOT NULL, rec_accepted INTEGER NOT NULL,
  rec_free_text INTEGER NOT NULL, tasks_cmds TEXT NOT NULL, commits INTEGER NOT NULL,
  test_runs INTEGER NOT NULL, waits TEXT NOT NULL, harness_version TEXT,
  PRIMARY KEY (file_id, session_id));
CREATE TABLE IF NOT EXISTS turns (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, response_id TEXT NOT NULL, seq INTEGER NOT NULL,
  at_ms INTEGER NOT NULL, model TEXT, context_tokens INTEGER NOT NULL,
  cached_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL,
  uncached_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
  thinking_tokens INTEGER NOT NULL, context_window INTEGER, after_compaction INTEGER NOT NULL,
  output_text_bytes INTEGER NOT NULL, prompt_bytes INTEGER NOT NULL, native TEXT NOT NULL,
  effort TEXT, PRIMARY KEY (file_id, response_id));
CREATE TABLE IF NOT EXISTS tool_calls (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, response_id TEXT, call_id TEXT NOT NULL, at_ms INTEGER NOT NULL,
  tool TEXT NOT NULL, input_bytes INTEGER NOT NULL, result_bytes INTEGER,
  is_error INTEGER NOT NULL, interrupted INTEGER NOT NULL, duration_ms INTEGER,
  PRIMARY KEY (file_id, call_id));
CREATE TABLE IF NOT EXISTS injections (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, record_offset INTEGER NOT NULL, piece_index INTEGER NOT NULL,
  response_id TEXT, at_ms INTEGER NOT NULL, kind TEXT NOT NULL, source TEXT,
  bytes INTEGER NOT NULL, PRIMARY KEY (file_id, record_offset, piece_index));
CREATE TABLE IF NOT EXISTS context_files (
  harness TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL,
  path TEXT NOT NULL, bytes INTEGER NOT NULL, swept_at_ms INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT '', PRIMARY KEY (harness, project, path, source));
CREATE TABLE IF NOT EXISTS skill_calls (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, response_id TEXT, call_id TEXT NOT NULL, at_ms INTEGER NOT NULL,
  skill TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (file_id, call_id, skill));
CREATE TABLE IF NOT EXISTS task_records (
  project TEXT NOT NULL, task_id TEXT PRIMARY KEY, status TEXT NOT NULL,
  title TEXT NOT NULL, parent TEXT, process TEXT, size TEXT, complexity TEXT,
  created_ms INTEGER, started_ms INTEGER, completed_ms INTEGER, updated_ms INTEGER,
  child_count INTEGER NOT NULL, indexed_at_ms INTEGER NOT NULL, missing_since_ms INTEGER,
  checkout TEXT, divergent TEXT, copies TEXT);
CREATE TABLE IF NOT EXISTS task_events (
  task_id TEXT NOT NULL REFERENCES task_records(task_id), note_index INTEGER NOT NULL,
  at_ms INTEGER NOT NULL, kind TEXT NOT NULL, session_key TEXT, state TEXT, detail TEXT,
  evidence_class TEXT NOT NULL, PRIMARY KEY (task_id, note_index));
CREATE TABLE IF NOT EXISTS tool_runs (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, run_id TEXT NOT NULL, call_id TEXT NOT NULL,
  start_ms INTEGER NOT NULL, start_hi_ms INTEGER NOT NULL, end_lo_ms INTEGER,
  end_ms INTEGER, mode TEXT NOT NULL, end_basis TEXT, role TEXT NOT NULL,
  status TEXT, exit_code INTEGER, PRIMARY KEY (file_id, run_id));
CREATE TABLE IF NOT EXISTS tool_commands (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, command_id TEXT NOT NULL, call_id TEXT,
  start_ms INTEGER, end_ms INTEGER NOT NULL, timing TEXT NOT NULL,
  exit_code INTEGER, source TEXT NOT NULL, attribution TEXT NOT NULL,
  PRIMARY KEY (file_id, command_id));
CREATE VIEW IF NOT EXISTS turns_unique AS
  SELECT * FROM turns t WHERE file_id = (SELECT MIN(file_id) FROM turns u
    WHERE u.harness = t.harness AND u.response_id = t.response_id);
CREATE VIEW IF NOT EXISTS tool_calls_unique AS
  SELECT * FROM tool_calls t WHERE file_id = (SELECT MIN(file_id) FROM tool_calls u
    WHERE u.harness = t.harness AND u.call_id = t.call_id);
CREATE VIEW IF NOT EXISTS injections_unique AS
  SELECT i.* FROM injections i JOIN turns_unique t
    ON t.harness = i.harness AND t.file_id = i.file_id AND t.response_id = i.response_id;
CREATE VIEW IF NOT EXISTS skill_calls_unique AS
  SELECT * FROM skill_calls k WHERE file_id = (SELECT MIN(file_id) FROM skill_calls u
    WHERE u.harness = k.harness AND u.call_id = k.call_id AND u.skill = k.skill);
CREATE VIEW IF NOT EXISTS live_sessions AS
  SELECT * FROM sessions WHERE superseded_by IS NULL AND subagent = 0;
CREATE VIEW IF NOT EXISTS tool_runs_unique AS
  SELECT * FROM tool_runs r WHERE file_id = (SELECT u.file_id FROM tool_runs u
    WHERE u.harness = r.harness AND u.run_id = r.run_id
    ORDER BY u.end_ms IS NULL, u.file_id LIMIT 1);
CREATE INDEX IF NOT EXISTS turns_by_response ON turns(harness, response_id, file_id);
CREATE INDEX IF NOT EXISTS tool_calls_by_call ON tool_calls(harness, call_id, file_id);
CREATE INDEX IF NOT EXISTS turns_by_session ON turns(harness, session_id, seq);
CREATE INDEX IF NOT EXISTS skill_calls_by_call ON skill_calls(harness, call_id, skill, file_id);
CREATE INDEX IF NOT EXISTS tool_runs_by_run ON tool_runs(harness, run_id, file_id);
CREATE INDEX IF NOT EXISTS tool_runs_by_session ON tool_runs(harness, session_id, start_ms);
CREATE VIEW IF NOT EXISTS tool_commands_unique AS
  SELECT * FROM tool_commands c WHERE file_id = (SELECT MIN(file_id) FROM tool_commands u
    WHERE u.harness = c.harness AND u.command_id = c.command_id);
CREATE INDEX IF NOT EXISTS tool_commands_by_command ON tool_commands(harness, command_id, file_id);
CREATE INDEX IF NOT EXISTS tool_commands_by_session ON tool_commands(harness, session_id, start_ms);
CREATE INDEX IF NOT EXISTS tool_commands_by_call ON tool_commands(harness, call_id);
CREATE INDEX IF NOT EXISTS task_events_by_task_time
  ON task_events(task_id, at_ms, note_index);
CREATE INDEX IF NOT EXISTS task_events_by_session ON task_events(session_key);
CREATE TABLE IF NOT EXISTS record_counts (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, day TEXT NOT NULL, record_kind TEXT NOT NULL,
  known INTEGER NOT NULL, records INTEGER NOT NULL,
  PRIMARY KEY (file_id, session_id, day, record_kind));
CREATE TABLE IF NOT EXISTS field_presence (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, day TEXT NOT NULL, record_kind TEXT NOT NULL,
  field TEXT NOT NULL, seen INTEGER NOT NULL, present INTEGER NOT NULL,
  PRIMARY KEY (file_id, session_id, day, record_kind, field));
CREATE TABLE IF NOT EXISTS index_runs (
  started_ms INTEGER PRIMARY KEY, finished_ms INTEGER, complete INTEGER NOT NULL);
"""


def create(state_dir: Path) -> sqlite3.Connection:
    """A private state directory holding an index of main's schema-9 shape."""
    state_dir.mkdir(mode=0o700, parents=True)
    path = state_dir / "index.sqlite"
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {VERSION}")
    return conn
