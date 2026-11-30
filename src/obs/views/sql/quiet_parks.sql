CREATE TEMP VIEW quiet_parks AS
WITH transitions AS MATERIALIZED (
  SELECT * FROM task_events
  WHERE kind IN ('start', 'resume', 'park', 'close')
    AND (kind <> 'close' OR detail IS NOT 'ambiguous')
), parks AS (
  SELECT task_id, note_index, at_ms,
         json_extract(detail, '$.needs') AS needs,
         json_extract(detail, '$.minutes') AS est_min
  FROM task_events
  WHERE kind = 'park'
    AND CASE WHEN kind = 'park' THEN json_extract(detail, '$.reason') END = 'quiet'
), bounds AS (
  SELECT p.*,
         (SELECT t.note_index FROM transitions t
          WHERE t.task_id = p.task_id
            AND (t.at_ms > p.at_ms OR (t.at_ms = p.at_ms AND t.note_index > p.note_index))
          ORDER BY t.at_ms, t.note_index LIMIT 1) AS next_note,
         (SELECT t.note_index FROM transitions t
          WHERE t.task_id = p.task_id AND t.kind IN ('park', 'close')
            AND (t.at_ms > p.at_ms OR (t.at_ms = p.at_ms AND t.note_index > p.note_index))
          ORDER BY t.at_ms, t.note_index LIMIT 1) AS stop_note
  FROM parks p
)
SELECT b.task_id, r.project, r.checkout, b.note_index AS park_note, b.at_ms AS parked_ms,
       b.needs, b.est_min, n.kind AS next_kind, n.session_key AS next_session,
       w.session_key, w.open_ms, w.close_ms,
       CASE WHEN w.open_ms IS NULL THEN NULL
            WHEN w.close_note IS NULL THEN 'open'
            ELSE (SELECT c.kind FROM transitions c
                  WHERE c.task_id = w.task_id AND c.note_index = w.close_note) END AS window_end,
       s.at_ms AS stop_ms, s.note_index AS stop_note
FROM bounds b
JOIN task_records r ON r.task_id = b.task_id
LEFT JOIN transitions n ON n.task_id = b.task_id AND n.note_index = b.next_note
LEFT JOIN task_windows w ON w.task_id = b.task_id AND w.basis = 'window'
  AND n.kind IN ('start', 'resume') AND w.open_note = n.note_index
LEFT JOIN transitions s ON s.task_id = b.task_id AND s.note_index = b.stop_note
CROSS JOIN report_params q
WHERE (q.task_id IS NULL OR b.task_id = q.task_id)
  AND (q.project IS NULL OR r.project = q.project)
  AND (q.since_ms IS NULL OR b.at_ms >= q.since_ms)
  AND (q.harness IS NULL OR w.session_key LIKE q.harness || ':%');
