"""Normalized transcript index: schema, private state, per-file cursors and provenance."""

import contextlib
import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat

from obs.decoder import pinned_revision
from obs.evidence import calls
from obs.evidence import call_targets
from obs.evidence import coverage
from obs.state import private, state_directory
from obs.evidence import review_text
from obs.evidence import session_labels
from obs.evidence import failures
from obs.evidence import shell_clear


TT_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tt_runs (
  source_id INTEGER NOT NULL REFERENCES tt_source(source_id),
  record_offset INTEGER NOT NULL, at_ms INTEGER NOT NULL,
  project TEXT, target TEXT NOT NULL, seconds REAL NOT NULL,
  exit_code INTEGER, tests INTEGER, rev TEXT, dirty INTEGER,
  agent TEXT, session TEXT, selection TEXT, harness TEXT, session_key TEXT,
  execution TEXT NOT NULL DEFAULT 'ran',
  execution_reason TEXT NOT NULL DEFAULT 'default',
  content TEXT,
  PRIMARY KEY (source_id, record_offset));
"""


CURRENT_SCHEMA = 22
COMPACTION_SCHEMA = 20
# Database-only migrations need not change already decoded file evidence.
FILE_SCHEMA = 20
ACTIVITY_SCHEMA = 18
SKILL_SCHEMA = 2
EFFORT_SCHEMA = 4
COVERAGE_SCHEMA = 5
RUNS_SCHEMA = 6
OUTCOMES_SCHEMA = 7
SOURCE_SCHEMA = 9
TURN_ENDS_SCHEMA = 11
NOTICE_SCHEMA = 12
TRUNCATION_SCHEMA = 16
DAY_MS = 86_400_000
DECODER_EXTRACTOR = f"decoder:{pinned_revision(Path(__file__).resolve().parents[3])}"
_SHARED_EXTRACTORS = ",".join((shell_clear.VERSION, review_text.VERSION, session_labels.VERSION,
                              calls.PLACE_VERSION, "truncation-v2", "activity-runs-v1", "index-mapping-v2",
                              call_targets.VERSION, failures.VERSION, DECODER_EXTRACTOR))
# Add a token here when an extractor change affects only the named harness.
_HARNESS_EXTRACTORS: dict[str, tuple[str, ...]] = {}


def extractor_stamp(harness: str) -> str:
    """Current extractor versions for a file written by this harness."""
    return ",".join((_SHARED_EXTRACTORS, *_HARNESS_EXTRACTORS.get(harness, ())))


@contextlib.contextmanager
def pinned_harness_extractors(harness: str, versions: tuple[str, ...]):
    """Temporarily pin a harness's extractor tokens, restoring them afterwards.

    Rehearsal scripts pin a stable stamp so their baseline differs from the live one
    for exactly the named harness.
    """
    saved = dict(_HARNESS_EXTRACTORS)
    _HARNESS_EXTRACTORS[harness] = versions
    try:
        yield
    finally:
        _HARNESS_EXTRACTORS.clear()
        _HARNESS_EXTRACTORS.update(saved)


# Columns added to tables an older index already has, in their fresh order: schema 10's
# (outcome measures), without a version bump, outcome_tasks.first_start_ms and
# task_records' recurrence schedule (obs-d0554f; join.EVIDENCE_VERSION 4 refills
# it), files.mtime_ns (obs-688369) and tt_runs.content (obs-a356b4; tt_runs.PARSER_VERSION 3
# refills it), schema 14's indexed-span evidence and schema 15's
# replay source on `files`, and schema 16's output truncation on
# `tool_calls` (obs-628349), injections.text_parts (obs-baf924; changing the decoder
# pin reparses every file to fill it) and files.store_origin (obs-baf924; written on
# every index of a file, so the next `obs index` fills it), files.index_host (the same
# admission context), and env_records.full_digest (derived from canonically stored bodies).
# Schema 9
# (the hook injection source) added none of them, but pre-release outcome-measures builds
# also stamped 9, so an index's version alone cannot say whether they are present:
# `open_index` checks them all.
OUTCOME_COLUMNS = {
    "files": {"extractors": "TEXT NOT NULL DEFAULT ''", "device": "INTEGER",
              "span_sha256": "TEXT", "span_stable": "INTEGER NOT NULL DEFAULT 0",
              "read_path": "TEXT", "mtime_ns": "INTEGER", "side_inputs": "TEXT",
              # Where the file was admitted from in its latest index: 'default' (the
              # harness's declared root, its OBS_* override unset), 'override' or 'replay';
              # NULL when indexed before obs recorded it, or by a caller that names none.
              "store_origin": "TEXT", "index_host": "TEXT"},
    "task_records": {"spec": "TEXT", "plan": "TEXT",
                     "evidence_version": "INTEGER NOT NULL DEFAULT 0",
                     "every": "TEXT", "last_done_ms": "INTEGER", "due_ms": "INTEGER",
                     "source": "TEXT", "lane": "INTEGER NOT NULL DEFAULT 0",
                     "root_status": "TEXT", "depends": "TEXT NOT NULL DEFAULT '[]'", "defer_ms": "INTEGER",
                     "decayed": "INTEGER NOT NULL DEFAULT 0"},
    "shell_calls": {"places": "TEXT NOT NULL DEFAULT '[]'"},
    # Schema 22's failure labels follow schema 16's truncation. A file read before them has
    # NULL (unlabelled), distinct from 'unclassified'.
    "tool_calls": {"truncation": "TEXT", "original_tokens": "INTEGER", "original_bytes": "INTEGER",
                   **{name: "INTEGER" if name in failures.INTEGERS else "TEXT"
                      for name in failures.CALL_COLUMNS}},
    "tool_commands": {name: "INTEGER" if name in failures.INTEGERS else "TEXT"
                      for name in failures.COMMAND_COLUMNS},
    # NULL when no start is known. Rows derived before the column hold NULL too: the
    # derivation's `tasks` version tells them apart (obs.outcomes.report.check_derivation).
    "outcome_tasks": {"first_start_ms": "INTEGER"},
    "tt_runs": {"content": "TEXT"},
    "env_records": {"full_digest": "TEXT"},
    # Decoder 26's per-part {sha256, utf8_bytes} list as compact JSON; NULL for a non-text piece.
    "injections": {"text_parts": "TEXT"},
    # session_labels' intent and outcome; NULL until the file is reparsed, which the
    # extractor stamp's session_labels.VERSION forces.
    "sessions": {"intent": "TEXT", "outcome": "TEXT"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  file_id INTEGER PRIMARY KEY, harness TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
  inode INTEGER NOT NULL, size INTEGER NOT NULL, mtime_ms INTEGER NOT NULL,
  byte_offset INTEGER NOT NULL DEFAULT 0, indexed_at_ms INTEGER NOT NULL,
  missing_since_ms INTEGER, usage_source TEXT NOT NULL DEFAULT 'none',
  parser_state TEXT NOT NULL DEFAULT '{}', partial_tail INTEGER NOT NULL DEFAULT 0,
  malformed_lines INTEGER NOT NULL DEFAULT 0, indexed_schema INTEGER NOT NULL DEFAULT 1,
  extractors TEXT NOT NULL DEFAULT '', device INTEGER, span_sha256 TEXT,
  span_stable INTEGER NOT NULL DEFAULT 0, read_path TEXT, mtime_ns INTEGER, side_inputs TEXT,
  store_origin TEXT, index_host TEXT);
CREATE TABLE IF NOT EXISTS file_relocations (
  file_id INTEGER NOT NULL REFERENCES files(file_id),
  old_path TEXT NOT NULL, new_path TEXT NOT NULL,
  old_missing_since_ms INTEGER, relinked_at_ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS file_relocations_by_old_path ON file_relocations(old_path);
CREATE TABLE IF NOT EXISTS sessions (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, project TEXT, worktree TEXT, cwd TEXT, entrypoint TEXT,
  model_first TEXT, parent_session TEXT, superseded_by TEXT, subagent INTEGER,
  interactive INTEGER, start_ms INTEGER, end_ms INTEGER,
  human_turns INTEGER NOT NULL, assistant_msgs INTEGER NOT NULL, tool_calls INTEGER NOT NULL,
  compactions INTEGER NOT NULL, interruptions INTEGER NOT NULL, active_seconds REAL NOT NULL,
  questions INTEGER NOT NULL, questions_with_rec INTEGER NOT NULL, rec_accepted INTEGER NOT NULL,
  rec_free_text INTEGER NOT NULL, tasks_cmds TEXT NOT NULL, commits INTEGER NOT NULL,
  test_runs INTEGER NOT NULL, waits TEXT NOT NULL, harness_version TEXT,
  intent TEXT, outcome TEXT,
  PRIMARY KEY (file_id, session_id));
CREATE TABLE IF NOT EXISTS compaction_events (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, record_offset INTEGER NOT NULL, event_id TEXT,
  at_ms INTEGER NOT NULL, class TEXT NOT NULL CHECK(class IN
    ('idle_observed','idle_inferred','pressure_inferred','unknown')),
  PRIMARY KEY (file_id, record_offset));
CREATE INDEX IF NOT EXISTS compaction_events_by_session
  ON compaction_events(harness, session_id, file_id);
CREATE TABLE IF NOT EXISTS activity_intervals (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
  start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
  PRIMARY KEY (file_id, session_id, start_offset));
CREATE INDEX IF NOT EXISTS activity_intervals_by_session
  ON activity_intervals(harness, session_id, start_ms);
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
  truncation TEXT, original_tokens INTEGER, original_bytes INTEGER,
  failure_mode TEXT, failure_kind TEXT, failure_basis TEXT, exit_code INTEGER,
  first_binary TEXT, last_binary TEXT, command_count INTEGER, empty_result INTEGER,
  PRIMARY KEY (file_id, call_id));
CREATE TABLE IF NOT EXISTS injections (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, record_offset INTEGER NOT NULL, piece_index INTEGER NOT NULL,
  response_id TEXT, at_ms INTEGER NOT NULL, kind TEXT NOT NULL, source TEXT,
  bytes INTEGER NOT NULL, text_parts TEXT, PRIMARY KEY (file_id, record_offset, piece_index));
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
  checkout TEXT, divergent TEXT, copies TEXT, spec TEXT, plan TEXT,
  evidence_version INTEGER NOT NULL DEFAULT 0, every TEXT, last_done_ms INTEGER,
  due_ms INTEGER, source TEXT, lane INTEGER NOT NULL DEFAULT 0,
  root_status TEXT, depends TEXT NOT NULL DEFAULT '[]', defer_ms INTEGER,
  decayed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS review_attribution (
  task_id TEXT NOT NULL, artifact TEXT NOT NULL, round INTEGER NOT NULL, digest TEXT NOT NULL,
  version TEXT NOT NULL, dependency TEXT, attempted INTEGER, result TEXT NOT NULL,
  PRIMARY KEY (task_id,artifact,round,digest));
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
  failure_mode TEXT, failure_kind TEXT, failure_basis TEXT,
  first_binary TEXT, last_binary TEXT, command_count INTEGER, empty_result INTEGER,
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
CREATE TABLE IF NOT EXISTS file_writes (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, call_id TEXT NOT NULL, seq INTEGER NOT NULL, at_ms INTEGER NOT NULL,
  path TEXT, status TEXT NOT NULL, PRIMARY KEY (file_id, call_id, seq));
CREATE TABLE IF NOT EXISTS shell_calls (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, call_id TEXT NOT NULL, seq INTEGER NOT NULL, at_ms INTEGER NOT NULL,
  cleared INTEGER NOT NULL, destinations TEXT NOT NULL, extractor TEXT NOT NULL,
  places TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (file_id, call_id, seq));
CREATE TABLE IF NOT EXISTS task_commands (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, call_id TEXT NOT NULL, seq INTEGER NOT NULL, at_ms INTEGER NOT NULL,
  verb TEXT NOT NULL, task_id TEXT NOT NULL, status TEXT NOT NULL,
  PRIMARY KEY (file_id, call_id, seq));
CREATE TABLE IF NOT EXISTS call_candidates (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, call_id TEXT NOT NULL, record_offset INTEGER NOT NULL,
  seq INTEGER NOT NULL, at_ms INTEGER NOT NULL, parsed INTEGER NOT NULL,
  tasks TEXT NOT NULL, paths TEXT NOT NULL, prefixes TEXT NOT NULL,
  PRIMARY KEY (file_id, call_id));
CREATE INDEX IF NOT EXISTS call_candidates_by_session
  ON call_candidates(harness, session_id, record_offset, seq);
CREATE INDEX IF NOT EXISTS file_writes_by_session ON file_writes(harness, session_id, at_ms);
CREATE INDEX IF NOT EXISTS shell_calls_by_session ON shell_calls(harness, session_id, at_ms);
CREATE INDEX IF NOT EXISTS task_commands_by_task ON task_commands(task_id, at_ms);
CREATE TABLE IF NOT EXISTS review_candidates (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, record_offset INTEGER NOT NULL, at_ms INTEGER NOT NULL,
  form TEXT NOT NULL, verdict TEXT NOT NULL, artifact TEXT NOT NULL, artifact_path TEXT,
  rubric TEXT NOT NULL, labels TEXT NOT NULL, extractor TEXT NOT NULL,
  PRIMARY KEY (file_id, record_offset));
CREATE INDEX IF NOT EXISTS review_candidates_by_session ON review_candidates(harness, session_id, at_ms);
CREATE TABLE IF NOT EXISTS outcome_series (
  task_id TEXT NOT NULL, artifact TEXT NOT NULL, source TEXT NOT NULL, complete INTEGER NOT NULL,
  reason TEXT, rounds INTEGER NOT NULL, PRIMARY KEY (task_id, artifact));
CREATE TABLE IF NOT EXISTS outcome_rounds (
  task_id TEXT NOT NULL, artifact TEXT NOT NULL, seq INTEGER NOT NULL, n INTEGER NOT NULL,
  at_ms INTEGER NOT NULL, verdict TEXT NOT NULL, rubric TEXT NOT NULL, findings TEXT NOT NULL,
  evidence TEXT NOT NULL, recipient TEXT, locator TEXT NOT NULL, authorship TEXT NOT NULL,
  PRIMARY KEY (task_id, artifact, seq));
CREATE TABLE IF NOT EXISTS outcome_unplaced (
  locator TEXT PRIMARY KEY, at_ms INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outcome_disagreements (
  task_id TEXT NOT NULL, note_index INTEGER NOT NULL, field TEXT NOT NULL,
  PRIMARY KEY (task_id, note_index, field));
CREATE TABLE IF NOT EXISTS outcome_tasks (
  task_id TEXT PRIMARY KEY, first_close_ms INTEGER NOT NULL, window_complete INTEGER NOT NULL,
  reopens INTEGER NOT NULL, reopens_excluded INTEGER NOT NULL, dispositions TEXT,
  authorship TEXT NOT NULL, defects INTEGER NOT NULL DEFAULT 0, changes INTEGER NOT NULL DEFAULT 0,
  extensions INTEGER NOT NULL DEFAULT 0, first_start_ms INTEGER);
CREATE TABLE IF NOT EXISTS task_mentions (
  task_id TEXT NOT NULL REFERENCES task_records(task_id), mentioned TEXT NOT NULL, field TEXT NOT NULL,
  PRIMARY KEY (task_id, mentioned, field));
CREATE TABLE IF NOT EXISTS outcome_links (
  followup TEXT NOT NULL, concerned TEXT NOT NULL, kind TEXT NOT NULL, evidence TEXT NOT NULL,
  conflict INTEGER NOT NULL, PRIMARY KEY (followup, concerned));
CREATE TABLE IF NOT EXISTS turn_ends (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, turn_end_id TEXT NOT NULL, at_ms INTEGER NOT NULL,
  hooks INTEGER NOT NULL, blocked INTEGER NOT NULL, reason_bytes INTEGER NOT NULL,
  PRIMARY KEY (file_id, turn_end_id));
CREATE TABLE IF NOT EXISTS hook_runs (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, turn_end_id TEXT NOT NULL, seq INTEGER NOT NULL,
  at_ms INTEGER NOT NULL, command TEXT, duration_ms INTEGER, blocked INTEGER NOT NULL,
  reason_bytes INTEGER, PRIMARY KEY (file_id, turn_end_id, seq));
CREATE VIEW IF NOT EXISTS turn_ends_unique AS
  SELECT * FROM turn_ends t WHERE file_id = (SELECT MIN(file_id) FROM turn_ends u
    WHERE u.harness = t.harness AND u.turn_end_id = t.turn_end_id);
CREATE VIEW IF NOT EXISTS hook_runs_unique AS
  SELECT h.* FROM hook_runs h JOIN turn_ends_unique t
    ON t.harness = h.harness AND t.file_id = h.file_id AND t.turn_end_id = h.turn_end_id;
CREATE INDEX IF NOT EXISTS turn_ends_by_id ON turn_ends(harness, turn_end_id, file_id);
CREATE INDEX IF NOT EXISTS turn_ends_by_session ON turn_ends(harness, session_id, at_ms);
CREATE TABLE IF NOT EXISTS outcome_derivations (
  derived_at_ms INTEGER PRIMARY KEY, versions TEXT NOT NULL, counts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dispatch_prompts (
  file_id INTEGER NOT NULL REFERENCES files(file_id), harness TEXT NOT NULL,
  session_id TEXT NOT NULL, call_id TEXT NOT NULL, child_session TEXT NOT NULL,
  at_ms INTEGER NOT NULL, task_ids TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (file_id, call_id));
CREATE INDEX IF NOT EXISTS dispatch_prompts_by_child
  ON dispatch_prompts(harness, child_session, file_id);
CREATE TABLE IF NOT EXISTS tt_source (
  source_id INTEGER PRIMARY KEY CHECK (source_id = 1), path TEXT NOT NULL,
  device INTEGER, inode INTEGER, size INTEGER, mtime_ns INTEGER,
  byte_offset INTEGER NOT NULL DEFAULT 0, parser_version INTEGER NOT NULL,
  indexed_at_ms INTEGER NOT NULL, missing_since_ms INTEGER,
  partial_tail INTEGER NOT NULL DEFAULT 0, counts TEXT NOT NULL DEFAULT '{}');
""" + TT_RUNS_SCHEMA + """
CREATE TABLE IF NOT EXISTS tt_slowest (
  source_id INTEGER NOT NULL REFERENCES tt_source(source_id),
  record_offset INTEGER NOT NULL, rank INTEGER NOT NULL,
  test TEXT NOT NULL, seconds REAL NOT NULL,
  PRIMARY KEY (source_id, record_offset, rank));
CREATE TABLE IF NOT EXISTS names (
  input TEXT PRIMARY KEY, result TEXT NOT NULL, registry TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tt_runs_by_session ON tt_runs(harness, session_key, at_ms);
CREATE INDEX IF NOT EXISTS tt_runs_by_project ON tt_runs(project, at_ms);
CREATE TABLE IF NOT EXISTS env_records (
  offset INTEGER PRIMARY KEY, kind TEXT NOT NULL, host TEXT NOT NULL,
  observed_at_ms INTEGER NOT NULL, session_key TEXT, body TEXT NOT NULL, full_digest TEXT);
CREATE TABLE IF NOT EXISTS env_entries (
  offset INTEGER NOT NULL, namespace TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
  identity_key TEXT, identity TEXT, PRIMARY KEY (offset, namespace, name));
CREATE TABLE IF NOT EXISTS env_reflog (
  offset INTEGER NOT NULL, checkout TEXT NOT NULL, new TEXT NOT NULL, at_s INTEGER NOT NULL,
  message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS env_cursor (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1), device INTEGER NOT NULL,
  inode INTEGER NOT NULL, offset INTEGER NOT NULL, prefix_sha256 TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS env_records_by_session ON env_records(session_key, observed_at_ms);
CREATE INDEX IF NOT EXISTS env_host_samples_by_time ON env_records(observed_at_ms)
  WHERE kind = 'host_sample';
CREATE INDEX IF NOT EXISTS env_entries_by_name ON env_entries(namespace, name, offset);
CREATE INDEX IF NOT EXISTS env_reflog_by_event ON env_reflog(checkout, at_s);
"""

SUPERSEDE_UPDATE = """
WITH turn_counts AS MATERIALIZED (
  SELECT harness, file_id, session_id, COUNT(*) AS turn_count
  FROM turns GROUP BY harness, file_id, session_id
), overlaps AS MATERIALIZED (
  SELECT a.harness, a.file_id, a.session_id,
         b.file_id AS other_file, b.session_id AS other_session,
         COUNT(*) AS overlap
  FROM turns a
  JOIN turns b INDEXED BY turns_by_response
    ON b.harness = a.harness AND b.response_id = a.response_id
   AND b.file_id <> a.file_id
  GROUP BY a.harness, a.file_id, a.session_id, b.file_id, b.session_id
), missing_sessions AS MATERIALIZED (
  SELECT a.harness, a.file_id, a.session_id, a.human_turns
  FROM files fa JOIN sessions a ON a.file_id = fa.file_id
  WHERE fa.missing_since_ms IS NOT NULL
), present_matches AS MATERIALIZED (
  SELECT b.harness, b.file_id, b.session_id, b.human_turns
  FROM sessions b JOIN files fb ON fb.file_id = b.file_id
  WHERE fb.missing_since_ms IS NULL
    AND (b.harness, b.session_id) IN (SELECT harness, session_id FROM missing_sessions)
), missing_pairs AS MATERIALIZED (
  SELECT a.harness, a.file_id, a.session_id, b.file_id AS other_file
  FROM missing_sessions a
  JOIN present_matches b ON b.harness = a.harness AND b.session_id = a.session_id
                        AND b.file_id <> a.file_id
  WHERE a.human_turns <= b.human_turns
), unshared_calls AS MATERIALIZED (
  SELECT DISTINCT p.harness, p.file_id, p.session_id, p.other_file
  FROM missing_pairs p
  JOIN tool_calls ca ON ca.file_id = p.file_id AND ca.harness = p.harness
                    AND ca.session_id = p.session_id
  LEFT JOIN tool_calls cb INDEXED BY tool_calls_by_call
    ON cb.harness = p.harness AND cb.call_id = ca.call_id AND cb.file_id = p.other_file
   AND cb.session_id = p.session_id
  WHERE cb.file_id IS NULL
), unshared_turn_ends AS MATERIALIZED (
  SELECT DISTINCT p.harness, p.file_id, p.session_id, p.other_file
  FROM missing_pairs p
  JOIN turn_ends ta ON ta.file_id = p.file_id AND ta.harness = p.harness
                   AND ta.session_id = p.session_id
  LEFT JOIN turn_ends tb INDEXED BY turn_ends_by_id
    ON tb.harness = p.harness AND tb.turn_end_id = ta.turn_end_id
   AND tb.file_id = p.other_file AND tb.session_id = p.session_id
  WHERE tb.file_id IS NULL
), superset_raw AS MATERIALIZED (
  SELECT overlaps.harness, overlaps.file_id, overlaps.session_id,
         overlaps.other_file, overlaps.other_session,
         overlaps.other_session <> overlaps.session_id AS cross_session
  FROM overlaps
  JOIN turn_counts own
    ON own.harness = overlaps.harness AND own.file_id = overlaps.file_id
   AND own.session_id = overlaps.session_id
  JOIN turn_counts other
    ON other.harness = overlaps.harness AND other.file_id = overlaps.other_file
   AND other.session_id = overlaps.other_session
  WHERE overlaps.overlap = own.turn_count AND other.turn_count > own.turn_count
), superseded_holders AS MATERIALIZED (
  SELECT DISTINCT harness, file_id, session_id FROM superset_raw
), superset_candidates AS (
  SELECT sr.harness, sr.file_id, sr.session_id,
         sr.other_file, sr.other_session,
         0 AS kind,
         sh.file_id IS NOT NULL AS other_superseded,
         sr.cross_session
  FROM superset_raw sr
  LEFT JOIN superseded_holders sh
    ON sh.harness = sr.harness AND sh.file_id = sr.other_file
   AND sh.session_id = sr.other_session
), moved_candidates AS (
  SELECT p.harness, p.file_id, p.session_id,
         p.other_file, p.session_id AS other_session,
         1 AS kind,
         sh.file_id IS NOT NULL AS other_superseded,
         0 AS cross_session
  FROM missing_pairs p
  LEFT JOIN turn_counts own
    ON own.harness = p.harness AND own.file_id = p.file_id AND own.session_id = p.session_id
  LEFT JOIN overlaps ov
    ON ov.harness = p.harness AND ov.file_id = p.file_id AND ov.session_id = p.session_id
   AND ov.other_file = p.other_file AND ov.other_session = p.session_id
  LEFT JOIN unshared_calls uc
    ON uc.harness = p.harness AND uc.file_id = p.file_id AND uc.session_id = p.session_id
   AND uc.other_file = p.other_file
  LEFT JOIN unshared_turn_ends ut
    ON ut.harness = p.harness AND ut.file_id = p.file_id AND ut.session_id = p.session_id
   AND ut.other_file = p.other_file
  LEFT JOIN superseded_holders sh
    ON sh.harness = p.harness AND sh.file_id = p.other_file AND sh.session_id = p.session_id
  WHERE COALESCE(ov.overlap, 0) = COALESCE(own.turn_count, 0)
    AND uc.file_id IS NULL AND ut.file_id IS NULL
), candidates AS (
  SELECT *,
         ROW_NUMBER() OVER (
           PARTITION BY harness, file_id, session_id
           ORDER BY kind, other_superseded, cross_session, other_file) AS choice
  FROM (SELECT * FROM superset_candidates UNION ALL SELECT * FROM moved_candidates)
)
UPDATE sessions AS session
SET superseded_by = candidates.other_session
FROM candidates
WHERE candidates.choice = 1 AND candidates.harness = session.harness
  AND candidates.file_id = session.file_id
  AND candidates.session_id = session.session_id
"""


class Restart(Exception):
    """Ask the driver to drop this file's rows and re-read from zero."""

    def __init__(self, reason, state=None):
        super().__init__(reason)
        self.state = dict(state or {})


class RelinkUnproven(Exception):
    """The proposed location lacks proof of a native move."""


def open_index(state_dir: Path) -> sqlite3.Connection:
    state_dir = state_dir.absolute()
    directory = state_directory(state_dir)
    try:
        fd = os.open("index.sqlite", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
        try:
            info = os.fstat(fd)
            private(info, 0o600)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("index must be a regular file with one link")
            conn = sqlite3.connect(f"/proc/self/fd/{fd}", isolation_level=None)
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > CURRENT_SCHEMA:
            raise ValueError(f"index schema version {version} is newer than this obs")
        conn.executescript(SCHEMA)
        if version < CURRENT_SCHEMA or _missing_columns(conn) or _tt_needs_migration(conn):
            _migrate(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS env_records_by_full_digest ON env_records(full_digest) "
                     "WHERE full_digest IS NOT NULL")
    except BaseException:
        conn.close()
        raise
    return conn


def _missing_columns(conn):
    """The schema-10 columns this index lacks, as `(table, column, declaration)`: all of
    them in a schema-9 index, `places` alone in one a pre-release outcome-measures build
    stamped 9 before place-v1, none once migrated. `SCHEMA` has already created any table that was absent."""
    missing = []
    for table, columns in OUTCOME_COLUMNS.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing += [(table, column, declaration) for column, declaration in columns.items()
                    if column not in present]
    return missing


def _tt_needs_migration(conn):
    columns = {r[1]: r for r in conn.execute("PRAGMA table_info(tt_runs)")}
    return ("execution" not in columns or "execution_reason" not in columns
            or bool(columns["exit_code"][3]))


def _migrate_tt(conn):
    if not _tt_needs_migration(conn):
        return
    old = {r[1] for r in conn.execute("PRAGMA table_info(tt_runs)")}
    conn.execute(TT_RUNS_SCHEMA.replace("tt_runs", "tt_runs_next", 1))
    columns = [r[1] for r in conn.execute("PRAGMA table_info(tt_runs_next)")]
    defaults = {"execution": "'ran'", "execution_reason": "'default'", "content": "NULL"}
    values = [name if name in old else defaults[name] for name in columns]
    conn.execute(f"INSERT INTO tt_runs_next ({', '.join(columns)}) "
                 f"SELECT {', '.join(values)} FROM tt_runs")
    conn.execute("DROP TABLE tt_runs")
    conn.execute("ALTER TABLE tt_runs_next RENAME TO tt_runs")
    conn.execute("CREATE INDEX tt_runs_by_session ON tt_runs(harness, session_key, at_ms)")
    conn.execute("CREATE INDEX tt_runs_by_project ON tt_runs(project, at_ms)")


def _migrate_roles(conn):
    if not any(row[3] for row in conn.execute('PRAGMA table_info(sessions)')
               if row[1] in ('subagent', 'interactive')):
        return
    conn.execute('DROP VIEW live_sessions')
    statement = SCHEMA[SCHEMA.index('CREATE TABLE IF NOT EXISTS sessions ('):]
    statement = statement[:statement.index(';') + 1]
    conn.execute(statement.replace('sessions (', 'sessions_next (', 1))
    columns = ', '.join(row[1] for row in conn.execute('PRAGMA table_info(sessions)'))
    conn.execute(f'INSERT INTO sessions_next ({columns}) SELECT {columns} FROM sessions')
    conn.execute('DROP TABLE sessions')
    conn.execute('ALTER TABLE sessions_next RENAME TO sessions')
    conn.execute('CREATE VIEW live_sessions AS SELECT * FROM sessions '
                 'WHERE superseded_by IS NULL AND subagent = 0')


def _migrate(conn):
    """Bring an older or half-migrated index to CURRENT_SCHEMA in one transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        if "indexed_schema" not in columns:
            conn.execute("ALTER TABLE files ADD COLUMN indexed_schema INTEGER NOT NULL DEFAULT 1")
        if "effort" not in {row[1] for row in conn.execute("PRAGMA table_info(turns)")}:
            conn.execute("ALTER TABLE turns ADD COLUMN effort TEXT")
        if "harness_version" not in {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}:
            conn.execute("ALTER TABLE sessions ADD COLUMN harness_version TEXT")
        _migrate_roles(conn)
        task_columns = {row[1] for row in conn.execute("PRAGMA table_info(task_records)")}
        for column in ("checkout", "divergent", "copies"):
            if column not in task_columns:
                conn.execute(f"ALTER TABLE task_records ADD COLUMN {column} TEXT")
        # The defaults mark what predates them for renewal: an empty `extractors` re-parses
        # a present file, `evidence_version` 0 re-reads a task record.
        for table, column, declaration in _missing_columns(conn):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            if (table, column) == ("env_records", "full_digest"):
                # env_records.body was stored as canonical JSON, including on old indexes.
                conn.executemany(
                    "UPDATE env_records SET full_digest = ? WHERE offset = ?",
                    ((hashlib.sha256(body.encode("utf-8")).hexdigest(), offset)
                     for offset, body in conn.execute(
                         "SELECT offset, body FROM env_records WHERE json_type(body, '$.results') = 'object'")))
        conn.execute("UPDATE files SET indexed_schema = 3 "
                     "WHERE harness = 'claude-code' AND indexed_schema = 2")
        # Schema 8 changed only the Codex parser state's layout (obs-b638e7).
        conn.execute("UPDATE files SET indexed_schema = 8 "
                     "WHERE harness = 'claude-code' AND indexed_schema = 7")
        # Schema 9 changed only the Claude adapter's injection source (obs-c6db17).
        conn.execute("UPDATE files SET indexed_schema = 9 "
                     "WHERE harness = 'codex' AND indexed_schema = 8")
        # Schema 10 adds the outcome-measures columns, whose rows the extractors stamp and
        # the task evidence version renew. Claude files a pre-release outcome-measures build
        # stamped 9 lack the hook injection source, so only Codex files carry over.
        conn.execute("UPDATE files SET indexed_schema = 10 "
                     "WHERE harness = 'codex' AND indexed_schema = 9")
        # Schema 11 adds the turn ends Claude transcripts record (obs-e65c56).
        conn.execute("UPDATE files SET indexed_schema = 11 "
                     "WHERE harness = 'codex' AND indexed_schema = 10")
        # Schema 12 adds the child notices Claude transcripts deliver (obs-d281c4).
        conn.execute("UPDATE files SET indexed_schema = 12 "
                     "WHERE harness = 'codex' AND indexed_schema = 11")
        # Schema 13 adds the dispatch prompts Claude transcripts record (obs-a2d95f). Any
        # Claude file may hold one, root or subagent, so only Codex files carry over.
        conn.execute("UPDATE files SET indexed_schema = 13 "
                     "WHERE harness = 'codex' AND indexed_schema = 12")
        # Schema 14 adds the indexed span's digest (obs-0bc168); only a reparse can prove
        # one, so no file carries over.
        # Schema 15 adds the replay source (obs-de84cb); no row's meaning changes.
        conn.execute("UPDATE files SET indexed_schema = 15 WHERE indexed_schema = 14")
        # Schema 16 adds output truncation (obs-628349); any call may carry one, so no
        # file carries over.
        # Schema 17 changes only tt outcomes; transcript evidence needs no reparse.
        _migrate_tt(conn)
        conn.execute("UPDATE files SET indexed_schema = 17 WHERE indexed_schema = 16")
        # Schema 18 adds compact activity runs (obs-3b3533); any file may hold one, and the
        # extractor stamp changes with it, so no file carries over.
        # Schema 19 adds call candidates (obs-8caca7); any file may hold calls, and
        # call_targets.VERSION joins the extractor stamp, so no file carries over.
        # Schema 20 records compaction events. Reparse to classify old counts.
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def effort_coverage(conn, harness):
    """Turns with and without a recorded reasoning effort, and missing files whose rows
    predate effort parsing. Unknown effort is NULL, never a default value."""
    # `+harness` forces a sequential table scan instead of random lookups through turns_by_session.
    known, unknown = conn.execute(
        "SELECT COUNT(effort), COUNT(*) - COUNT(effort) FROM turns WHERE +harness = ?",
        (harness,)).fetchone()
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, EFFORT_SCHEMA)).fetchone()[0]
    return {"effort_known": known, "effort_unknown": unknown, "history_without_effort": history}


def coverage_history(conn, harness):
    """Missing files whose rows predate record counts and field presence (schema 5)."""
    return conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, COVERAGE_SCHEMA)).fetchone()[0]


def begin_run(conn, started_ms):
    conn.execute("INSERT INTO index_runs (started_ms, finished_ms, complete) VALUES (?, NULL, 0)",
                 (started_ms,))


def finish_run(conn, started_ms, finished_ms, complete):
    conn.execute("UPDATE index_runs SET finished_ms = ?, complete = ? WHERE started_ms = ?",
                 (finished_ms, int(bool(complete)), started_ms))


def latest_eligible_day(conn):
    """The last UTC day that ended at least 24 hours before a complete run started."""
    started = conn.execute(
        "SELECT MAX(started_ms) FROM index_runs WHERE complete = 1").fetchone()[0]
    if started is None:
        return None
    anchor = datetime.datetime.fromtimestamp((started - DAY_MS) / 1000, datetime.timezone.utc)
    return anchor.date() - datetime.timedelta(days=1)


def open_index_readonly(state_dir: Path) -> sqlite3.Connection:
    """The index for reading only; refuses a missing or differently versioned index."""
    path = state_dir.absolute() / "index.sqlite"
    if not path.is_file():
        raise ValueError(f"no index in {state_dir}; run `obs index` first")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != CURRENT_SCHEMA:
            raise ValueError(f"index schema {version} is not {CURRENT_SCHEMA}; run `obs index` first")
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def transaction(conn):
    """An immediate write transaction, or one savepoint inside its caller's transaction."""
    nested = conn.in_transaction
    conn.execute("SAVEPOINT obs_write" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("RELEASE obs_write" if nested else "COMMIT")
    except BaseException:
        conn.execute("ROLLBACK TO obs_write" if nested else "ROLLBACK")
        if nested:
            conn.execute("RELEASE obs_write")
        raise


@contextlib.contextmanager
def read_snapshot(conn):
    """One read transaction: every statement inside sees the same committed index, however
    `obs index` writes meanwhile (WAL readers keep their snapshot). Temp tables made inside
    are discarded with it."""
    conn.execute("BEGIN")
    try:
        conn.execute("SELECT COUNT(*) FROM index_runs").fetchone()
        yield conn
    finally:
        conn.execute("ROLLBACK")


def run_coverage(conn, harness):
    """Indexed shell runs, and missing files whose rows predate run parsing (schema 5)."""
    total = conn.execute("SELECT COUNT(*) FROM tool_runs WHERE harness = ?",
                         (harness,)).fetchone()[0]
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, RUNS_SCHEMA)).fetchone()[0]
    return {"runs_total": total, "history_without_runs": history}


# Declared top-level parser metadata, independent of the opaque decoder resume state.
COMMAND_DIAGNOSTICS = ("commands_unattributed", "commands_ambiguous", "late_event_unmatched")


def command_coverage(conn, harness):
    """Indexed shell commands, missing files whose rows predate outcome parsing (schema 7),
    and the parser's attribution counters summed over the harness's files."""
    total = conn.execute("SELECT COUNT(*) FROM tool_commands WHERE harness = ?",
                         (harness,)).fetchone()[0]
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, OUTCOMES_SCHEMA)).fetchone()[0]
    # Summed in SQLite: decoding every file's whole parser state here costs seconds.
    sums = ", ".join(f"COALESCE(SUM(json_extract(parser_state, '$.command_diagnostics.{name}')), 0)"
                     for name in COMMAND_DIAGNOSTICS)
    values = conn.execute(
        f"SELECT {sums} FROM files WHERE harness = ? AND instr(parser_state, 'command_diagnostics') > 0",
        (harness,)).fetchone()
    counters = dict(zip(COMMAND_DIAGNOSTICS, values))
    return {"commands_total": total, "history_without_outcomes": history, **counters}


def truncation_coverage(conn, harness):
    """Calls whose output the harness cut short, by kind; calls whose output was never
    seen (NULL); and missing files whose rows predate truncation parsing (schema 16)."""
    # CROSS JOIN + `+c.harness` drives from `files` into `tool_calls`'s (file_id, call_id) primary
    # key even under ANALYZE skew, avoiding tool_calls_by_call scans with random lookups into `files`.
    dropped, persisted, unknown = conn.execute(
        "SELECT COUNT(*) FILTER (WHERE c.truncation = 'dropped'), "
        "COUNT(*) FILTER (WHERE c.truncation = 'persisted'), "
        "COUNT(*) FILTER (WHERE c.truncation IS NULL) FROM files f CROSS JOIN tool_calls c "
        "ON c.file_id = f.file_id WHERE f.harness = ? AND f.indexed_schema >= ? AND +c.harness = ?",
        (harness, TRUNCATION_SCHEMA, harness)).fetchone()
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, TRUNCATION_SCHEMA)).fetchone()[0]
    return {"truncated_dropped": dropped, "truncated_persisted": persisted,
            "truncation_unknown": unknown, "history_without_truncation": history}


def injection_coverage(conn, harness):
    """Hook injections whose source is the hook's command or NULL, and missing files
    whose rows predate hook source parsing (schema 9)."""
    total, nulls = conn.execute(
        "SELECT COUNT(*), SUM(source IS NULL) FROM injections WHERE harness = ? "
        "AND kind IN ('hook_blocking_error', 'hook_success', 'hook_additional_context', "
        "'hook_non_blocking_error')", (harness,)).fetchone()
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, SOURCE_SCHEMA)).fetchone()[0]
    return {"hook_injections_total": total,
            "hook_injections_without_source": nulls or 0,
            "history_without_source": history}


def turn_end_coverage(conn, harness):
    """Indexed turn ends, and missing files whose rows predate turn-end parsing (schema 11)."""
    total = conn.execute("SELECT COUNT(*) FROM turn_ends WHERE harness = ?",
                         (harness,)).fetchone()[0]
    history = conn.execute(
        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
        "AND indexed_schema < ?", (harness, TURN_ENDS_SCHEMA)).fetchone()[0]
    return {"turn_ends_total": total, "history_without_turn_ends": history}


def replace_task(conn, record, events, mentions):
    """Atomically replace one normalized task record, its event rows and the task ids it
    mentions (`(mentioned, field)` pairs): a record stored under the current
    evidence version always has its mentions."""
    columns = tuple(record)
    assignments = ", ".join(f"{column} = excluded.{column}"
                            for column in columns if column != "task_id")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"INSERT INTO task_records ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)}) "
            f"ON CONFLICT(task_id) DO UPDATE SET {assignments}", tuple(record.values()))
        conn.execute("DELETE FROM task_events WHERE task_id = ?", (record["task_id"],))
        if events:
            event_columns = tuple(events[0])
            conn.executemany(
                f"INSERT INTO task_events ({', '.join(event_columns)}) "
                f"VALUES ({', '.join('?' for _ in event_columns)})",
                (tuple(event[column] for column in event_columns) for event in events))
        conn.execute("DELETE FROM task_mentions WHERE task_id = ?", (record["task_id"],))
        conn.executemany("INSERT INTO task_mentions VALUES (?, ?, ?)",
                         [(record["task_id"], mentioned, field) for mentioned, field in mentions])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def mark_tasks_missing(conn, present_ids, now_ms):
    """Update task availability after a complete listing and return absent rows."""
    present_ids = set(present_ids)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if present_ids:
            marks = ", ".join("?" for _ in present_ids)
            values = tuple(sorted(present_ids))
            conn.execute(f"UPDATE task_records SET missing_since_ms = NULL "
                         f"WHERE task_id IN ({marks})", values)
            conn.execute(f"UPDATE task_records SET missing_since_ms = COALESCE(missing_since_ms, ?) "
                         f"WHERE task_id NOT IN ({marks})", (now_ms, *values))
        else:
            conn.execute("UPDATE task_records SET missing_since_ms = "
                         "COALESCE(missing_since_ms, ?)", (now_ms,))
        missing = conn.execute(
            "SELECT COUNT(*) FROM task_records WHERE missing_since_ms IS NOT NULL"
        ).fetchone()[0]
        conn.execute("COMMIT")
        return missing
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def read_lines(path, offset, *, handle=None, size=None, hasher=None):
    """Return complete lines, their ending offset, and whether a partial tail remains. A
    `hasher` is fed exactly the bytes of the complete lines returned, never the tail."""
    if handle is None:
        with open(path, "rb") as opened:
            return read_lines(path, offset, handle=opened, size=size, hasher=hasher)
    handle.seek(offset)
    data = handle.read() if size is None else handle.read(size - offset)
    lines, pos, partial = [], offset, False
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            partial = True
            break
        lines.append((pos, raw.decode("utf-8", errors="replace")))
        pos += len(raw)
    if hasher is not None:
        hasher.update(data[:pos - offset])
    return lines, pos, partial


PREFIX_CHUNK = 1 << 20


def _prefix_hasher(handle, length, expected):
    """A SHA-256 fed the first `length` bytes read through `handle`, or None when those
    bytes no longer hash to `expected`: the indexed prefix was rewritten."""
    hasher = hashlib.sha256()
    handle.seek(0)
    remaining = length
    while remaining:
        chunk = handle.read(min(PREFIX_CHUNK, remaining))
        if not chunk:
            return None
        hasher.update(chunk)
        remaining -= len(chunk)
    return hasher if hasher.hexdigest() == expected else None


def _stable(handle, path, before):
    """Whether the file stayed one version while it was read: the held handle's identity,
    size and mtime unchanged, and the path still naming it."""
    after = os.fstat(handle.fileno())
    try:
        named = os.stat(path)
    except OSError:
        return False
    return ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            == (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            and (named.st_dev, named.st_ino) == (before.st_dev, before.st_ino))


def _open_relink_source(path, flags):
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise RelinkUnproven("archive path is a symlink") from error
        raise


def _check_relink_locations(original, path, info):
    """Require unaliased parents, an absent original and a directly named archive."""
    try:
        for parent in (original.parent, path.parent):
            if parent.resolve(strict=True) != parent or not parent.is_dir():
                raise RelinkUnproven("relocation parent is not a directly named directory")
        named = path.lstat()
    except (OSError, RuntimeError) as error:
        raise RelinkUnproven("could not establish relocation locations") from error
    if not stat.S_ISREG(named.st_mode) or (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino):
        raise RelinkUnproven("archive path does not name the held file directly")
    try:
        original.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise RelinkUnproven("could not establish absence of original path") from error
    raise RelinkUnproven("original path still exists")


def _codex_identity_matches(state, thread):
    identity = state.get("identity")
    return (bool(thread) and isinstance(identity, dict)
            and identity.get("thread_id") == thread and identity.get("conflicts") == [])


def _recheck_relocation(original, path, handle, info):
    _check_relink_locations(original, path, info)
    if not _stable(handle, path, info) or os.fstat(handle.fileno()).st_ctime_ns != info.st_ctime_ns:
        raise RelinkUnproven("archive changed while proving the move")


def _record_relocation(conn, saved, original, path, now_ms):
    conn.execute(
        "INSERT INTO file_relocations (file_id, old_path, new_path, old_missing_since_ms, relinked_at_ms) "
        "VALUES (?, ?, ?, ?, ?)", (saved[0], str(original), str(path), saved[13], now_ms))
    conn.execute("UPDATE files SET path = ?, missing_since_ms = NULL WHERE file_id = ?",
                 (str(path), saved[0]))


def _delete_file_rows(conn, file_id):
    for table in ("turns", "tool_calls", "injections", "skill_calls", "tool_runs", "tool_commands",
                  "file_writes", "shell_calls", "task_commands", "review_candidates", "turn_ends",
                  "hook_runs", "sessions", "record_counts", "field_presence", "dispatch_prompts",
                  "activity_intervals", "call_candidates", "compaction_events"):
        conn.execute(f"DELETE FROM {table} WHERE file_id = ?", (file_id,))


def _insert_adapter_row(conn, file_id, harness, row):
    data = {"file_id": file_id, "harness": harness,
            **{key: value for key, value in row.items() if key != "table"}}
    table = row["table"]
    if table not in {"turns", "tool_calls", "injections", "skill_calls", "tool_runs",
                     "tool_commands", "file_writes", "shell_calls", "task_commands",
                     "review_candidates", "turn_ends", "hook_runs", "dispatch_prompts", "activity_intervals",
                     "call_candidates", "compaction_events"}:
        raise ValueError(f"unknown adapter table {table!r}")
    if table == "turns":
        data["native"] = json.dumps(data["native"])
    columns = ", ".join(data)
    placeholders = ", ".join("?" for _ in data)
    conn.execute(f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({placeholders})",
                 tuple(data.values()))


def _insert_sessions(conn, file_id, harness, rows):
    for row in rows:
        data = {"file_id": file_id, "harness": harness, **row,
                "project": None, "worktree": None}
        data["tasks_cmds"] = json.dumps(data["tasks_cmds"])
        data["waits"] = json.dumps(data["waits"])
        columns = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        conn.execute(f"INSERT OR REPLACE INTO sessions ({columns}) VALUES ({placeholders})",
                     tuple(data.values()))


def _insert_coverage(conn, file_id, harness, state):
    """Replace the file's coverage rows with the totals its parser state has accumulated."""
    conn.execute("DELETE FROM record_counts WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM field_presence WHERE file_id = ?", (file_id,))
    records, fields = coverage.rows(state)
    conn.executemany(
        "INSERT INTO record_counts (file_id, harness, session_id, day, record_kind, known, records) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ((file_id, harness, row["session_id"], row["day"], row["record_kind"], row["known"],
          row["records"]) for row in records))
    conn.executemany(
        "INSERT INTO field_presence (file_id, harness, session_id, day, record_kind, field, seen, present) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ((file_id, harness, row["session_id"], row["day"], row["record_kind"], row["field"],
          row["seen"], row["present"]) for row in fields))


def _stats(rows=0, bytes_read=0, partial_tail=False, malformed=0, restarted=False,
           unowned_injections=0, *, unchanged=False, prefix_changed=False, unstable=False,
           replay=None, side_input_redecoded=False):
    return {"rows": rows, "bytes": bytes_read, "partial_tail": bool(partial_tail),
            "malformed": malformed, "restarted": restarted,
            "unowned_injections": unowned_injections, "unchanged": unchanged,
            "prefix_changed": prefix_changed, "unstable": unstable, "replay": replay,
            "side_input_redecoded": side_input_redecoded}


STORE_ORIGINS = ("default", "override", "replay")


def index_file(conn, harness, path: Path, adapter, now_ms: int, full=False,
               initial_state=None, read_path: Path | None = None, *, adapter_factory=None, side_inputs=None,
               store_origin: str | None = None,
               relink_from: tuple[Path, str] | None = None) -> dict:
    """Index one transcript through a single held handle: the
    version recorded is the handle's stat before reading, and the digest covers exactly the
    bytes parsed. With `read_path`, replay: read the archive copy
    as the file at `path`, prove it holds the row's indexed span before any write to an
    existing row, and keep the row's missing mark. A factory is called once for a changed
    file with this held source's fixed span; its adapter survives the bounded retry.
    `store_origin` (one of STORE_ORIGINS, or None for unrecorded) and its indexing host
    are written on every call, the unchanged path included. A proposed native move
    reuses an old file ID only after full indexed-span and current identity proof."""
    if (adapter is None) == (adapter_factory is None):
        raise ValueError("Supply exactly one adapter or adapter_factory")
    if store_origin is not None and store_origin not in STORE_ORIGINS:
        raise ValueError(f"unknown store origin {store_origin!r}")
    if store_origin is not None and (read_path is not None) != (store_origin == "replay"):
        raise ValueError("a replay read is store origin 'replay', and only a replay read is")
    if relink_from is not None and (harness != "codex" or read_path is not None
                                    or store_origin not in ("default", "override")):
        raise ValueError("a native relink requires ordinary Codex indexing")
    original, claimed_thread = relink_from if relink_from is not None else (None, None)
    index_host = socket.gethostname() if store_origin is not None else None
    extractors = extractor_stamp(harness)
    expected_side_inputs = json.dumps(side_inputs, sort_keys=True, separators=(',', ':')) if side_inputs is not None else None
    path_text = str(path)
    replay = read_path is not None
    source = read_path if replay else path
    source_text = str(read_path) if replay else None
    opener = _open_relink_source if original is not None else None
    with open(source, "rb", opener=opener) as handle:
        info = os.fstat(handle.fileno())
        mtime_ns = info.st_mtime_ns
        mtime_ms = mtime_ns // 1_000_000
        conn.execute("BEGIN IMMEDIATE")
        try:
            saved = conn.execute(
                "SELECT file_id, device, inode, size, mtime_ms, byte_offset, parser_state, "
                "partial_tail, indexed_schema, extractors, span_sha256, span_stable, read_path, "
                "missing_since_ms, mtime_ns, side_inputs, store_origin, index_host, harness "
                "FROM files WHERE path = ?", (str(original) if original is not None else path_text,)).fetchone()
            current = bool(saved and saved[8] >= FILE_SCHEMA and saved[9] == extractors
                           and saved[15] == expected_side_inputs)
            same_file = bool(saved and (saved[1], saved[2]) == (info.st_dev, info.st_ino))
            same_source = bool(saved and saved[12] == source_text)
            proven = bool(saved and saved[10] is not None and saved[11])
            same_mtime = bool(saved and (saved[14] == mtime_ns if saved[14] is not None
                                         else saved[4] == mtime_ms))
            if original is not None:
                if (not proven or not same_source or saved[16:] != (store_origin, index_host, harness)
                        or original.name != path.name
                        or not 0 < saved[5] <= min(saved[3], info.st_size)
                        or not _codex_identity_matches(json.loads(saved[6]), claimed_thread)):
                    raise RelinkUnproven("original row lacks a matching stable span or identity")
                _check_relink_locations(original, path, info)
                if conn.execute("SELECT 1 FROM files WHERE path = ?", (path_text,)).fetchone():
                    raise RelinkUnproven("archive path already has an indexed row")
                if _prefix_hasher(handle, saved[5], saved[10]) is None:
                    raise RelinkUnproven("archive does not match the entire indexed span")

            exact_move = (original is not None and current and not full and not saved[7]
                          and saved[3] == saved[5] == info.st_size)
            unchanged = (saved and not full and current and proven and same_file and same_source
                         and saved[3] == info.st_size and same_mtime)
            if exact_move or (original is None and unchanged):
                if exact_move:
                    _record_relocation(conn, saved, original, path, now_ms)
                    conn.execute("UPDATE files SET device = ?, inode = ?, mtime_ms = ?, "
                                 "mtime_ns = ?, indexed_at_ms = ? WHERE file_id = ?",
                                 (info.st_dev, info.st_ino, mtime_ms, mtime_ns, now_ms, saved[0]))
                elif saved[14] is None:
                    conn.execute("UPDATE files SET mtime_ns = ? WHERE file_id = ?",
                                 (mtime_ns, saved[0]))
                # An unchanged file still records the context it was admitted from this time.
                conn.execute("UPDATE files SET store_origin = ?, index_host = ? WHERE file_id = ?",
                             (store_origin, index_host, saved[0]))
                unowned = conn.execute(
                    "SELECT COUNT(*) FROM injections WHERE file_id = ? AND response_id IS NULL",
                    (saved[0],)).fetchone()[0]
                if exact_move:
                    _recheck_relocation(original, path, handle, info)
                conn.execute("COMMIT")
                return _stats(partial_tail=saved[7], unowned_injections=unowned, unchanged=True,
                              replay="unchanged" if replay else None)

            if adapter_factory is not None:
                span = {"path": path_text, "size": info.st_size,
                        "identity": {"device": info.st_dev, "inode": info.st_ino}}
                if replay:
                    span["read_path"] = source_text
                adapter = adapter_factory(span)

            fresh = saved is None
            hasher, prefix_changed = None, False
            if replay and saved:
                if saved[10] is None:
                    conn.execute("ROLLBACK")
                    return _stats(replay="unverified")
                proof = _prefix_hasher(handle, saved[5], saved[10])
                if proof is None:
                    conn.execute("ROLLBACK")
                    return _stats(replay="diverged")
                appending = (current and same_source and same_file and not full
                             and info.st_size > saved[3])
                replaced = not appending
                hasher = proof if appending else None
                outcome = "appended" if appending else "reparsed"
            else:
                # A native move changes the decoder's path binding even when the inode matches.
                replaced = bool(saved and (original is not None or full or not current or not same_file
                                           or not same_source or saved[3] >= info.st_size
                                           or saved[10] is None))
                if saved and not replaced:
                    hasher = _prefix_hasher(handle, saved[5], saved[10])
                    prefix_changed = replaced = hasher is None
                outcome = "adopted" if replay else None
            if replay:
                missing = saved[13] if saved and saved[13] is not None else now_ms
            else:
                missing = None
            if fresh:
                cursor = conn.execute(
                    "INSERT INTO files (harness, path, device, inode, size, mtime_ms, mtime_ns, indexed_at_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (harness, path_text, info.st_dev, info.st_ino, info.st_size, mtime_ms,
                     mtime_ns, now_ms))
                file_id = cursor.lastrowid
                offset = 0
                state = dict(initial_state or {})
            else:
                file_id = saved[0]
                if replaced:
                    _delete_file_rows(conn, file_id)
                    offset = 0
                    state = dict(initial_state or {})
                else:
                    offset = saved[5]
                    state = json.loads(saved[6])
            if hasher is None:
                hasher = hashlib.sha256()

            lines, new_offset, partial = read_lines(source, offset, handle=handle,
                                                    size=info.st_size, hasher=hasher)
            malformed_before = int(state.get("malformed", 0))
            row_count = 0
            restarted = False
            try:
                for row in adapter.parse(lines, state):
                    _insert_adapter_row(conn, file_id, harness, row)
                    row_count += 1
            except Restart as restart:
                _delete_file_rows(conn, file_id)
                state = {"restarted": True, **restart.state, **(initial_state or {})}
                malformed_before = int(state.get("malformed", 0))
                hasher = hashlib.sha256()
                lines, new_offset, partial = read_lines(source, 0, handle=handle,
                                                        size=info.st_size, hasher=hasher)
                row_count = 0
                restarted = True
                if replay and not fresh:
                    outcome = "reparsed"  # the rows were replaced, whatever was planned
                for row in adapter.parse(lines, state):
                    _insert_adapter_row(conn, file_id, harness, row)
                    row_count += 1

            if original is not None:
                if not _codex_identity_matches(state, claimed_thread):
                    raise RelinkUnproven("archive decoder metadata has a different or conflicting identity")
                _record_relocation(conn, saved, original, path, now_ms)
                stable = True
            else:
                stable = _stable(handle, source, info)
            _insert_sessions(conn, file_id, harness, adapter.session_rows(state))
            _insert_coverage(conn, file_id, harness, state)
            malformed_total = int(state.get("malformed", 0))
            conn.execute(
                "UPDATE files SET harness = ?, device = ?, inode = ?, size = ?, mtime_ms = ?, "
                "mtime_ns = ?, byte_offset = ?, indexed_at_ms = ?, missing_since_ms = ?, "
                "usage_source = ?, parser_state = ?, partial_tail = ?, malformed_lines = ?, "
                "indexed_schema = ?, extractors = ?, span_sha256 = ?, span_stable = ?, "
                "read_path = ?, side_inputs = ?, store_origin = ?, index_host = ? WHERE file_id = ?",
                (harness, info.st_dev, info.st_ino, info.st_size, mtime_ms, mtime_ns, new_offset,
                 now_ms, missing, state.get("usage_source", "none"), json.dumps(state),
                 int(partial), malformed_total, FILE_SCHEMA, extractors, hasher.hexdigest(),
                 int(stable), source_text,
                 json.dumps(state['side_inputs'], sort_keys=True, separators=(',', ':'))
                 if state.get('side_inputs') is not None else None, store_origin, index_host, file_id))
            unowned = conn.execute(
                "SELECT COUNT(*) FROM injections WHERE file_id = ? AND response_id IS NULL",
                (file_id,)).fetchone()[0]
            if original is not None:
                _recheck_relocation(original, path, handle, info)
            conn.execute("COMMIT")
            return _stats(row_count, new_offset - (0 if restarted or fresh or replaced else offset),
                          partial, malformed_total - malformed_before, restarted, unowned,
                          prefix_changed=prefix_changed, unstable=not stable, replay=outcome,
                          side_input_redecoded=bool(saved and saved[15] != expected_side_inputs))
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def mark_missing(conn, harness, present: set[str], now_ms) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT file_id, path, missing_since_ms FROM files WHERE harness = ?",
            (harness,)).fetchall()
        reappeared = [(file_id,) for file_id, path, missing in rows
                      if missing is not None and path in present]
        vanished = [(now_ms, file_id) for file_id, path, missing in rows
                    if missing is None and path not in present]
        if reappeared:
            conn.executemany("UPDATE files SET missing_since_ms = NULL WHERE file_id = ?", reappeared)
        if vanished:
            conn.executemany("UPDATE files SET missing_since_ms = ? WHERE file_id = ?", vanished)
        conn.execute("COMMIT")
        return len(vanished)
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def supersede_sessions(conn) -> int:
    with transaction(conn):
        conn.execute("UPDATE sessions SET superseded_by = NULL")
        conn.execute(SUPERSEDE_UPDATE)
        count = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE superseded_by IS NOT NULL").fetchone()[0]
        return count
