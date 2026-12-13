-- The reuse store's own tables and every index on the store (views.reuse, spec §5.1).
-- views.reuse.establish runs these after it has copied turn_owner_rows, windows,
-- stage_intervals and ancestry from the resolution's temp tables, whose columns those copies
-- keep. The store is attached as the schema `reuse`; no name here starts with owner_, the
-- prefix staged/turn_owners.sql reserves for the resolution's own tables.

-- One row: the key the rows are valid for, the store's format, when the rows were last
-- rebuilt from scratch and when they were last verified (NULL: not since that rebuild).
CREATE TABLE reuse.meta (
  key TEXT NOT NULL, format INTEGER NOT NULL, rebuilt_ms INTEGER NOT NULL, verified_ms INTEGER);

-- Each file of the index and its stamp.
CREATE TABLE reuse.files (file_id INTEGER PRIMARY KEY, indexed_at_ms INTEGER NOT NULL);

-- Every session id a session, turn or call row of a file carries.
CREATE TABLE reuse.file_sessions (
  file_id INTEGER NOT NULL, harness TEXT NOT NULL, session_id TEXT NOT NULL,
  PRIMARY KEY (file_id, harness, session_id));

-- Each copy of a session: the file, its parent and its subagent flag.
CREATE TABLE reuse.session_copies (
  file_id INTEGER NOT NULL, harness TEXT NOT NULL, session_id TEXT NOT NULL,
  parent_session TEXT, subagent INTEGER, PRIMARY KEY (file_id, session_id));

-- Each subagent session's canonical dispatch row: the rows of its lowest file.
CREATE TABLE reuse.dispatch (harness TEXT NOT NULL, child_session TEXT NOT NULL, task_ids TEXT NOT NULL);

-- Calls whose named response has no turn in the call's own file.
CREATE TABLE reuse.dangling_calls (
  file_id INTEGER NOT NULL, harness TEXT NOT NULL, session_id TEXT NOT NULL,
  call_id TEXT NOT NULL, response_id TEXT NOT NULL, PRIMARY KEY (file_id, call_id));

-- Unordered pairs of session ids of one harness that share a response or a call (spec §5.3).
CREATE TABLE reuse.partners (
  harness TEXT NOT NULL, session_a TEXT NOT NULL, session_b TEXT NOT NULL,
  PRIMARY KEY (harness, session_a, session_b), CHECK (session_a < session_b));

-- Owner rows by session and by owning task.
CREATE INDEX reuse.turn_owner_rows_by_session ON turn_owner_rows(harness, session_id);
CREATE INDEX reuse.turn_owner_rows_by_task ON turn_owner_rows(task_id);
CREATE INDEX reuse.file_sessions_by_session ON file_sessions(harness, session_id);
CREATE INDEX reuse.session_copies_by_session ON session_copies(harness, session_id);
CREATE INDEX reuse.session_copies_by_parent ON session_copies(harness, parent_session);
CREATE INDEX reuse.dispatch_by_child ON dispatch(harness, child_session);
CREATE INDEX reuse.dangling_calls_by_response ON dangling_calls(harness, response_id);
-- partners' key finds a pair by its first session, this by its second.
CREATE INDEX reuse.partners_by_second ON partners(harness, session_b, session_a);
