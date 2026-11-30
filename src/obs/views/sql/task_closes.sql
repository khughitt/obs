-- A done task's close time is completed_ms; a dropped task's is its last close event.
CREATE TEMP VIEW task_closes AS
SELECT t.*,
       CASE WHEN t.status = 'dropped'
            THEN (SELECT MAX(e.at_ms) FROM task_events e
                  WHERE e.task_id = t.task_id AND e.kind = 'close')
            ELSE t.completed_ms END AS closed_ms
FROM task_records t;
