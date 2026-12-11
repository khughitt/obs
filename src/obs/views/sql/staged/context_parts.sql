WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
), first_turns AS (
  SELECT t.* FROM turns t JOIN window_sessions s
    ON s.file_id = t.file_id AND s.session_id = t.session_id
  WHERE t.seq = (SELECT MIN(seq) FROM turns u
                WHERE u.harness = t.harness AND u.file_id = t.file_id AND u.session_id = t.session_id)
-- Named once and kept: each reference to the calibration view would evaluate it again.
), ratios AS MATERIALIZED (
  SELECT model, bytes_per_token FROM calibration
), rated AS MATERIALIZED (
  SELECT t.*, s.project, COALESCE(m.bytes_per_token, a.bytes_per_token, 4.0) AS ratio,
         CASE WHEN m.bytes_per_token IS NOT NULL THEN 0
              WHEN a.bytes_per_token IS NOT NULL THEN 1 ELSE 2 END AS ratio_rank
  FROM first_turns t JOIN window_sessions s
    ON s.file_id = t.file_id AND s.session_id = t.session_id
  LEFT JOIN ratios m ON m.model = t.model
  LEFT JOIN ratios a ON a.model = '*'
), pieces AS (
  SELECT r.file_id, r.session_id,
         CASE WHEN i.kind = 'instructions' THEN COALESCE(i.source, i.kind) ELSE i.kind END AS piece,
         SUM(obs_context_tokens(i.bytes, r.ratio)) AS estimated, SUM(i.bytes) AS bytes,
         MAX(i.kind) AS kind
  FROM rated r JOIN injections i ON i.file_id = r.file_id AND i.response_id = r.response_id
  GROUP BY r.file_id, r.session_id, piece
  UNION ALL
  SELECT file_id, session_id, 'prompt', obs_context_tokens(prompt_bytes, ratio), prompt_bytes, 'prompt' FROM rated
), session_totals AS (
  SELECT r.*, COALESCE(SUM(p.estimated), 0) AS attributed,
         context_tokens - COALESCE(SUM(p.estimated), 0) AS unattributed
  FROM rated r LEFT JOIN pieces p ON p.file_id = r.file_id AND p.session_id = r.session_id
  GROUP BY r.file_id, r.session_id
)
