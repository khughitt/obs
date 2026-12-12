-- The File rule's current side (spec §5.3): every session id a session, turn or call row of
-- a changed file carries now, read by file from the changed files (file_sessions.sql's
-- derivation, limited to those files). It also replaces those files' stored entries.
WITH reuse_files AS (SELECT DISTINCT file_id FROM temp.reuse_changed_files)
SELECT s.file_id, s.harness, s.session_id FROM reuse_files c
CROSS JOIN main.sessions s ON s.file_id = c.file_id
UNION
SELECT t.file_id, t.harness, t.session_id FROM reuse_files c
CROSS JOIN main.turns t ON t.file_id = c.file_id
UNION
SELECT k.file_id, k.harness, k.session_id FROM reuse_files c
CROSS JOIN main.tool_calls k ON k.file_id = c.file_id
