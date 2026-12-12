-- reuse.session_copies from the index: each session copy's file, parent and subagent flag.
SELECT file_id, harness, session_id, parent_session, subagent FROM main.sessions
