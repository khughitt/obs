CREATE TEMP VIEW quiet_claims AS
SELECT q.task_id, q.park_note, e.note_index, e.state AS outcome, e.detail
FROM quiet_parks q
JOIN task_events e ON e.task_id = q.task_id AND e.kind = 'run'
 AND (e.at_ms > q.parked_ms OR (e.at_ms = q.parked_ms AND e.note_index > q.park_note))
 AND (q.stop_ms IS NULL OR e.at_ms < q.stop_ms
      OR (e.at_ms = q.stop_ms AND e.note_index < q.stop_note));
