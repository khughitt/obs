CREATE TEMP VIEW calibration AS
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
    -- Text tokens are output minus thinking: unrecorded thinking gives no sample.
    AND NOT obs_usage_absent(s.harness, 'thinking_tokens')
), window_responses AS (
  SELECT DISTINCT t.harness, t.response_id
  FROM turns t JOIN window_sessions s
    ON s.file_id = t.file_id AND s.session_id = t.session_id
-- Both selects below read the samples: kept once, the deduplicated turns are read once.
), samples AS MATERIALIZED (
  SELECT u.model, u.output_text_bytes, u.output_tokens, u.thinking_tokens
  FROM window_responses w JOIN turns_unique u
    ON u.harness = w.harness AND u.response_id = w.response_id
  WHERE u.output_text_bytes > 0 AND u.output_tokens > u.thinking_tokens
)
SELECT model, SUM(output_text_bytes) AS output_text_bytes,
       SUM(output_tokens - thinking_tokens) AS text_tokens,
       obs_context_ratio(SUM(output_text_bytes), SUM(output_tokens - thinking_tokens)) AS bytes_per_token,
       COUNT(*) AS sample_turns
FROM samples GROUP BY model
UNION ALL
SELECT '*', SUM(output_text_bytes), SUM(output_tokens - thinking_tokens),
       obs_context_ratio(SUM(output_text_bytes), SUM(output_tokens - thinking_tokens)), COUNT(*)
FROM samples HAVING COUNT(*) > 0
ORDER BY model;
