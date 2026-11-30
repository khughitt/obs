-- Owned tool calls at session × day × model × tool; the model is the issuing response's.
-- `cut` counts outputs the harness cut short among the `cut_known` calls with a reading
-- (obs-628349); a group with no reading has 0 of 0. A call's reading follows the outputs
-- view's rule, of its copies one with a reading, else the lowest file id (obs-964ed1), so
-- a first copy that saw no output does not hide a later copy's reading. Unlike the view,
-- which reads only live sessions' copies, every stored copy counts here, as the calls do.
WITH owned AS (
  SELECT o.harness, o.session_id, s.project, c.at_ms, c.response_id, c.tool, c.is_error,
         (SELECT u.truncation FROM tool_calls u
          WHERE u.harness = c.harness AND u.call_id = c.call_id
          ORDER BY u.truncation IS NULL, u.file_id LIMIT 1) AS truncation
  FROM call_owner o
  JOIN tool_calls_unique c ON c.harness = o.harness AND c.call_id = o.call_id
  JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
)
SELECT c.harness || ':' || c.session_id AS session, c.harness, c.project,
       obs_day(c.at_ms) AS day, t.model, c.tool,
       COUNT(*) AS calls, SUM(c.is_error) AS errors,
       COALESCE(SUM(c.truncation IN ('dropped', 'persisted')), 0) AS cut,
       COUNT(c.truncation) AS cut_known
FROM owned c
LEFT JOIN turns_unique t ON t.harness = c.harness AND t.response_id = c.response_id
GROUP BY c.harness, c.session_id, c.project, day, t.model, c.tool
ORDER BY session, day, t.model, c.tool;
