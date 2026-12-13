-- File (spec §5.3): a file whose indexed_at_ms differs, or that is new or gone, reaches every
-- session id a session, turn or call row of it carries, as stored and as it is now.
SELECT s.harness, s.session_id FROM (SELECT DISTINCT file_id FROM temp.reuse_changed_files) c
CROSS JOIN reuse.file_sessions s ON s.file_id = c.file_id
UNION
SELECT harness, session_id FROM temp.reuse_changed_file_sessions
