-- An elapsed deferral marks a todo or blocked task whose hide-until UTC date arrived.
-- The source date and latest park fields are claimed. Dependent counts use present
-- indexed records across projects, including those outside the selected project.
CREATE TEMP VIEW revisits AS
WITH selected AS MATERIALIZED (
  SELECT r.task_id, r.project, r.title, r.status, r.parent, r.defer_ms, q.now_ms
  FROM task_records r CROSS JOIN report_params q
  WHERE r.status IN ('todo', 'blocked') AND r.missing_since_ms IS NULL
    AND r.defer_ms <= q.now_ms
    AND (q.project IS NULL OR r.project = q.project)
), dependents AS (
  SELECT d.value AS task_id, COUNT(DISTINCT r.task_id) AS open_dependents
  FROM task_records r JOIN json_each(r.depends) d JOIN selected s ON s.task_id = d.value
  WHERE r.status IN ('idea', 'todo', 'blocked', 'doing', 'shelved')
    AND r.missing_since_ms IS NULL
  GROUP BY d.value
)
SELECT s.task_id, s.project, s.title, s.status, s.parent,
       date(s.defer_ms / 1000, 'unixepoch') AS defer,
       (s.now_ms - s.defer_ms) / 86400000 AS days_elapsed,
       COALESCE(d.open_dependents, 0) AS open_dependents,
       json_extract(e.detail, '$.waiting_on') AS claimed_waiting_on,
       json_extract(e.detail, '$.reason') AS claimed_reason
FROM selected s LEFT JOIN dependents d USING (task_id)
LEFT JOIN task_events e ON e.task_id = s.task_id AND e.note_index = (
  SELECT p.note_index FROM task_events p WHERE p.task_id = s.task_id AND p.kind = 'park'
    AND (p.detail IS NULL OR p.detail <> 'ambiguous')
  ORDER BY p.note_index DESC LIMIT 1
)
ORDER BY open_dependents DESC, days_elapsed DESC, s.task_id;
