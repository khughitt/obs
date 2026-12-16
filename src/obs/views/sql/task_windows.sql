CREATE TEMP VIEW task_windows AS
WITH transitions AS MATERIALIZED (
  SELECT * FROM task_events
  WHERE kind IN ('start', 'resume', 'park', 'close')
    AND (kind <> 'close' OR detail IS NOT 'ambiguous')
), ordered AS (
  SELECT *,
         LEAD(at_ms) OVER (PARTITION BY task_id ORDER BY at_ms, note_index) AS next_ms,
         LEAD(note_index) OVER (PARTITION BY task_id ORDER BY at_ms, note_index) AS next_note
  FROM transitions
), windows AS (
  SELECT task_id, session_key, at_ms AS open_ms, next_ms AS close_ms,
         note_index AS open_note, next_note AS close_note, 'window' AS basis
  FROM ordered
  WHERE kind IN ('start', 'resume') AND session_key IS NOT NULL
), next_transition AS (
  SELECT *,
         LEAD(at_ms) OVER by_task AS task_ms,
         LEAD(note_index) OVER by_task AS task_note,
         FIRST_VALUE(at_ms) OVER next_session_group AS session_ms,
         FIRST_VALUE(note_index) OVER next_session_group AS session_note
  FROM transitions
  WHERE session_key IS NOT NULL
  WINDOW by_task AS (PARTITION BY task_id ORDER BY at_ms, note_index),
         -- A simultaneous transition with the same note index in another task
         -- is an equal peer, not a later transition.
         next_session_group AS (
           PARTITION BY session_key ORDER BY at_ms, note_index
           GROUPS BETWEEN 1 FOLLOWING AND 1 FOLLOWING
         )
), park_bounds AS (
  SELECT *,
         CASE WHEN session_ms IS NULL OR (task_ms, task_note) < (session_ms, session_note)
              THEN task_ms ELSE session_ms END AS bound_ms,
         CASE WHEN session_ms IS NULL OR (task_ms, task_note) < (session_ms, session_note)
              THEN task_note ELSE session_note END AS bound_note
  FROM next_transition
  WHERE kind = 'park'
), continuation_candidates AS (
  SELECT p.task_id, p.session_key, p.at_ms AS open_ms, e.at_ms AS close_ms,
         p.note_index AS open_note, e.note_index AS close_note,
         ROW_NUMBER() OVER (
           PARTITION BY p.task_id, p.note_index ORDER BY e.at_ms DESC, e.note_index DESC
         ) AS rank
  FROM park_bounds p JOIN task_events e
    ON e.task_id = p.task_id AND e.kind IN ('gate', 'note', 'run', 'occurrence', 'arm_override', 'closeout')
   -- Keep the time range usable by task_events_by_task_time, including at
   -- equal timestamps where the note indexes set the exact boundaries.
   AND e.at_ms BETWEEN p.at_ms AND COALESCE(p.bound_ms, 9223372036854775807)
   AND (e.at_ms, e.note_index) > (p.at_ms, p.note_index)
   AND (p.bound_ms IS NULL OR (e.at_ms, e.note_index) < (p.bound_ms, p.bound_note))
), continuations AS (
  SELECT task_id, session_key, open_ms, close_ms, open_note, close_note,
         'continuation' AS basis
  FROM continuation_candidates WHERE rank = 1
)
SELECT * FROM windows
UNION ALL
SELECT * FROM continuations;
