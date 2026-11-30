CREATE TEMP VIEW skills AS
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
), calls AS (
  SELECT k.*, s.project, s.model_first,
         ROW_NUMBER() OVER (PARTITION BY k.harness, k.call_id, k.skill ORDER BY k.file_id) AS copy
  FROM skill_calls k JOIN window_sessions s
    ON s.file_id = k.file_id AND s.session_id = k.session_id
), attributed AS (
  SELECT c.harness, c.skill, c.kind, c.project, c.session_id, c.at_ms,
         COALESCE(t.model, c.model_first) AS model,
         CASE WHEN t.model IS NOT NULL THEN 'turn'
              WHEN c.model_first IS NOT NULL THEN 'session_first'
              ELSE 'none' END AS model_source
  FROM calls c LEFT JOIN turns t
    ON t.file_id = c.file_id AND t.harness = c.harness AND t.response_id = c.response_id
  WHERE c.copy = 1
)
SELECT harness, skill, kind, project, model, model_source,
       COUNT(*) AS invocations, COUNT(DISTINCT session_id) AS sessions,
       MIN(at_ms) AS first_ms, MAX(at_ms) AS last_ms
FROM attributed
GROUP BY harness, skill, kind, project, model, model_source
ORDER BY invocations DESC, harness, skill, project, model;
