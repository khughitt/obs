-- Windows (spec §5.3): a task_windows row new, gone or different reaches the session its key
-- names and that session's subagent children. A key is harness:session_id, and no harness
-- name holds a colon (dashboard/sql/diagnostics.sql splits keys the same way).
WITH reuse_reached AS MATERIALIZED (
  SELECT DISTINCT substr(session_key, 1, instr(session_key, ':') - 1) AS harness,
         substr(session_key, instr(session_key, ':') + 1) AS session_id
  FROM temp.reuse_changed_windows
)
SELECT harness, session_id FROM reuse_reached
UNION
SELECT c.harness, c.session_id FROM reuse_reached r
CROSS JOIN reuse.session_copies c ON c.harness = r.harness AND c.parent_session = r.session_id
WHERE c.subagent = 1
