CREATE TEMP VIEW quiet_shared AS
SELECT DISTINCT q.task_id, q.park_note, o.task_id AS other
FROM quiet_parks q JOIN task_windows o
  ON o.session_key = q.session_key AND o.task_id <> q.task_id
 AND (q.close_ms IS NULL OR o.open_ms < q.close_ms)
 AND (o.close_ms IS NULL OR o.close_ms > q.open_ms);
