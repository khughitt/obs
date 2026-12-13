-- Stage intervals (spec §5.3): a task whose stage intervals differ reaches, as Windows does,
-- the sessions of every window of that task, stored or current.
WITH reuse_tasks AS MATERIALIZED (
  SELECT DISTINCT task_id FROM temp.reuse_changed_stage_intervals
), reuse_keys AS (
  SELECT w.session_key FROM reuse_tasks t CROSS JOIN temp.owner_windows w ON w.task_id = t.task_id
  UNION
  SELECT w.session_key FROM reuse_tasks t CROSS JOIN reuse.windows w ON w.task_id = t.task_id
), reuse_reached AS MATERIALIZED (
  SELECT DISTINCT substr(session_key, 1, instr(session_key, ':') - 1) AS harness,
         substr(session_key, instr(session_key, ':') + 1) AS session_id
  FROM reuse_keys
)
SELECT harness, session_id FROM reuse_reached
UNION
SELECT c.harness, c.session_id FROM reuse_reached r
CROSS JOIN reuse.session_copies c ON c.harness = r.harness AND c.parent_session = r.session_id
WHERE c.subagent = 1
