CREATE TEMP VIEW cache AS
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
), window_responses AS (
  SELECT DISTINCT s.project, t.harness, t.response_id
  FROM turns t JOIN window_sessions s
    ON s.file_id = t.file_id AND s.session_id = t.session_id
)
SELECT w.project, u.harness, u.model, COUNT(*) AS turns,
       SUM(u.context_tokens) AS context_tokens, SUM(u.cached_tokens) AS cached_tokens,
       1.0 * SUM(u.cached_tokens) / NULLIF(SUM(u.context_tokens), 0) AS cached_share,
       -- A harness that declares cache writes unrecorded stores 0: unmeasured, not none.
       CASE WHEN obs_usage_absent(u.harness, 'cache_write_tokens') THEN NULL
            ELSE SUM(CASE WHEN u.seq > 1 THEN u.cache_write_tokens ELSE 0 END) END AS cache_write_after_first,
       CASE WHEN obs_usage_absent(u.harness, 'cache_write_tokens') THEN NULL
            ELSE SUM(u.seq > 1 AND u.cache_write_tokens > u.cached_tokens) END AS bust_turns
FROM window_responses w JOIN turns_unique u
  ON u.harness = w.harness AND u.response_id = w.response_id
GROUP BY w.project, u.harness, u.model
ORDER BY context_tokens DESC, w.project, u.harness, u.model;
