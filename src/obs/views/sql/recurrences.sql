-- Recurrences missed (obs-d0554f): a recurring task whose occurrence fell due at least a
-- day ago and has not started, or one due now that has never completed. The tasks CLI
-- gives a due time only to a `done` record with a last completion, and `done` anchors the
-- next cycle and writes the occurrence note: a due time in the past therefore means no
-- occurrence completed since, and an occurrence started or reopened (no longer `done`)
-- has none. A `done` record given a cadence afterwards has no last completion; the CLI
-- counts it due now with no due time (join._schedule checks that rule), so it is listed
-- with no due time and no days overdue, first. Cadence, anchor and due time are claimed:
-- the task record's fields as `tasks show` gives them.
CREATE TEMP VIEW recurrences AS
SELECT r.task_id, r.project, r.title, r.status, r.every,
       strftime('%Y-%m-%dT%H:%MZ', r.last_done_ms / 1000, 'unixepoch') AS last_done,
       strftime('%Y-%m-%dT%H:%MZ', r.due_ms / 1000, 'unixepoch') AS due,
       ROUND((q.now_ms - r.due_ms) / 86400000.0, 1) AS days_overdue
FROM task_records r CROSS JOIN report_params q
WHERE r.missing_since_ms IS NULL
  AND (q.now_ms - r.due_ms >= 86400000
       OR (r.every IS NOT NULL AND r.status = 'done' AND r.last_done_ms IS NULL
           AND r.due_ms IS NULL))
  AND (q.project IS NULL OR r.project = q.project)
ORDER BY r.due_ms IS NOT NULL, q.now_ms - r.due_ms DESC, r.task_id;
