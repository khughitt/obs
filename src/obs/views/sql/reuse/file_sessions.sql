-- reuse.file_sessions from the index: every session id a session, turn or call row of a file
-- carries, whether or not the file holds a session row for it.
SELECT file_id, harness, session_id FROM main.sessions
UNION SELECT file_id, harness, session_id FROM main.turns
UNION SELECT file_id, harness, session_id FROM main.tool_calls
