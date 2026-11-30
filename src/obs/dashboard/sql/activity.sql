-- Tasks with a lifecycle event or a close inside the window.
SELECT DISTINCT e.task_id FROM task_events e, dash_params p
WHERE e.kind IN ('start', 'resume', 'park', 'close', 'gate')
  AND e.at_ms >= p.start_ms AND e.at_ms <= p.end_ms
UNION
SELECT t.task_id FROM task_records t, dash_params p
WHERE t.completed_ms >= p.start_ms AND t.completed_ms <= p.end_ms;
