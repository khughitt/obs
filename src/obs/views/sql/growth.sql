CREATE TEMP VIEW growth AS
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
-- Named once and kept: each reference to the calibration view would evaluate it again.
), ratios AS MATERIALIZED (
  SELECT model, bytes_per_token FROM calibration
), rated AS (
  SELECT t.*, s.project, COALESCE(m.bytes_per_token, a.bytes_per_token, 4.0) AS ratio,
         CASE WHEN m.bytes_per_token IS NOT NULL THEN 0
              WHEN a.bytes_per_token IS NOT NULL THEN 1 ELSE 2 END AS ratio_rank,
         MIN(t.seq) OVER (PARTITION BY t.file_id, t.session_id) AS first_seq,
         MAX(t.seq) OVER (PARTITION BY t.file_id, t.session_id) AS final_seq
  FROM turns t JOIN window_sessions s ON s.file_id = t.file_id AND s.session_id = t.session_id
  LEFT JOIN ratios m ON m.model = t.model LEFT JOIN ratios a ON a.model = '*'
), trajectories AS (
  SELECT s.project, s.harness, s.file_id, s.session_id, s.end_ms, s.compactions, s.human_turns,
         MAX(CASE WHEN r.seq = r.first_seq THEN r.context_tokens END) AS turn_one_tokens,
         MAX(r.context_tokens) AS peak_tokens,
         MAX(CASE WHEN r.seq = r.final_seq THEN r.context_tokens END) AS final_tokens,
         COUNT(r.response_id) AS turns,
         CASE MAX(r.ratio_rank) WHEN 0 THEN 'model' WHEN 1 THEN 'all' ELSE 'default' END AS ratio_source
  FROM window_sessions s LEFT JOIN rated r ON r.file_id = s.file_id AND r.session_id = s.session_id
  GROUP BY s.file_id, s.session_id
), contributions AS (
  SELECT r.file_id, r.session_id, 'tool_result:' || c.tool AS contributor,
         SUM(c.result_bytes / r.ratio) AS estimated
  -- Scan each tool row once; rated has a temporary response lookup, unlike tool_calls.
  FROM tool_calls c CROSS JOIN rated r ON c.file_id = r.file_id AND c.response_id = r.response_id
  WHERE c.result_bytes IS NOT NULL GROUP BY r.file_id, r.session_id, c.tool
  UNION ALL
  SELECT r.file_id, r.session_id, 'injection:' || i.kind, SUM(i.bytes / r.ratio)
  FROM rated r JOIN injections i ON i.file_id = r.file_id AND i.response_id = r.response_id
  WHERE r.seq > r.first_seq GROUP BY r.file_id, r.session_id, i.kind
  UNION ALL
  SELECT file_id, session_id, 'output', SUM(output_text_bytes / ratio) FROM rated
  GROUP BY file_id, session_id
), ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY file_id, session_id ORDER BY estimated DESC, contributor) AS rn,
         SUM(estimated) OVER (PARTITION BY file_id, session_id) AS total FROM contributions
), project_totals AS (
  SELECT project, harness, SUM(turn_one_tokens) AS turn_one_tokens, SUM(peak_tokens) AS peak_tokens,
         SUM(final_tokens) AS final_tokens, SUM(turns) AS turns, SUM(compactions) AS compactions,
         SUM(human_turns) AS human_turns,
         CASE MAX(CASE ratio_source WHEN 'model' THEN 0 WHEN 'all' THEN 1 ELSE 2 END)
              WHEN 0 THEN 'model' WHEN 1 THEN 'all' ELSE 'default' END AS ratio_source
  FROM trajectories GROUP BY project, harness
), project_contributions AS (
  SELECT t.project, t.harness, c.contributor, SUM(c.estimated) AS estimated
  FROM trajectories t JOIN contributions c ON c.file_id = t.file_id AND c.session_id = t.session_id
  GROUP BY t.project, t.harness, c.contributor
), rows AS (
  SELECT t.project, t.harness, t.session_id, t.end_ms, t.turn_one_tokens, t.peak_tokens,
         t.final_tokens, t.turns, t.compactions, t.human_turns,
         1.0 * (t.final_tokens - t.turn_one_tokens) / NULLIF(t.human_turns, 0) AS tokens_per_human_turn,
         r.contributor AS top_contributor, r.estimated AS estimated_tokens,
         r.estimated / NULLIF(r.total, 0) AS contributor_share, t.ratio_source
  FROM trajectories t LEFT JOIN ranked r ON r.file_id = t.file_id AND r.session_id = t.session_id AND r.rn = 1
  UNION ALL
  SELECT t.project, t.harness, NULL, NULL, t.turn_one_tokens, t.peak_tokens, t.final_tokens,
         t.turns, t.compactions, t.human_turns,
         1.0 * (t.final_tokens - t.turn_one_tokens) / NULLIF(t.human_turns, 0), c.contributor,
         c.estimated, c.estimated / NULLIF(SUM(c.estimated) OVER (PARTITION BY t.project, t.harness), 0),
         t.ratio_source
  FROM project_totals t JOIN project_contributions c ON c.project IS t.project AND c.harness = t.harness
)
SELECT * FROM rows ORDER BY session_id IS NULL, peak_tokens DESC, project, harness, session_id, top_contributor;
