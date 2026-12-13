-- A done task's close time is completed_ms; a deliberate drop's is its last close event.
-- A decayed record (status = 'dropped' and decayed = 1) is not a deliberate close.
CREATE TEMP VIEW task_closes AS
SELECT t.*,
       CASE WHEN t.status = 'dropped' AND t.decayed = 1 THEN NULL
            WHEN t.status = 'dropped'
            THEN (SELECT MAX(e.at_ms) FROM task_events e
                  WHERE e.task_id = t.task_id AND e.kind = 'close')
            ELSE t.completed_ms END AS closed_ms
FROM task_records t;
