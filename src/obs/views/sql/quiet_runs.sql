CREATE TEMP VIEW quiet_runs AS
WITH RECURSIVE tree(task_id, park_note, harness, session_id) AS (
  SELECT q.task_id, q.park_note, s.harness, s.session_id
  FROM quiet_parks q JOIN sessions s ON q.session_key = s.harness || ':' || s.session_id
  UNION
  SELECT t.task_id, t.park_note, c.harness, c.session_id
  FROM tree t JOIN sessions c
    ON c.subagent = 1 AND c.harness = t.harness AND c.parent_session = t.session_id
)
SELECT q.task_id, q.park_note, q.open_ms, r.harness, r.session_id, r.run_id, r.call_id,
       r.start_ms, r.start_hi_ms, r.end_lo_ms, r.end_ms, r.mode, r.end_basis, r.status,
       r.exit_code, f.path
FROM tree t
JOIN quiet_parks q ON q.task_id = t.task_id AND q.park_note = t.park_note
JOIN tool_runs_unique r ON r.harness = t.harness AND r.session_id = t.session_id
JOIN files f ON f.file_id = r.file_id
WHERE r.role = 'run' AND r.start_ms >= q.open_ms
  AND (q.close_ms IS NULL OR r.start_ms < q.close_ms);
