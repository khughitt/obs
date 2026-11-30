-- Each CTE is read once where it can be: SQLite copies a CTE's whole subtree for every
-- reference, and past SQLITE_LIMIT_EXPR_DEPTH cursors (1000 by default) 3.54 refuses to
-- expand one (tests/views/test_depth.py).
CREATE TEMP VIEW context AS
-- @context_parts
, metrics AS (
  SELECT t.project, t.harness, k.metric,
         CASE k.metric WHEN 'turn_one' THEN t.context_tokens
                       WHEN 'attributed' THEN t.attributed
                       WHEN 'unattributed' THEN t.unattributed
                       ELSE 1.0 * t.unattributed / NULLIF(t.context_tokens, 0) END AS value
  FROM session_totals t
  CROSS JOIN (SELECT 'turn_one' AS metric UNION ALL SELECT 'attributed'
              UNION ALL SELECT 'unattributed' UNION ALL SELECT 'share') k
), ranked_metrics AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY project, harness, metric ORDER BY value) AS rn,
         COUNT(*) OVER (PARTITION BY project, harness, metric) AS n
  FROM metrics WHERE value IS NOT NULL
), medians AS (
  SELECT project, harness, metric, AVG(value) AS median FROM ranked_metrics
  WHERE rn IN ((n + 1) / 2, (n + 2) / 2) GROUP BY project, harness, metric
), groups AS (
  SELECT project, harness, COUNT(*) AS sessions,
         CASE MAX(ratio_rank) WHEN 0 THEN 'model' WHEN 1 THEN 'all' ELSE 'default' END AS ratio_source
  FROM session_totals GROUP BY project, harness
), summary AS (
  SELECT g.project, g.harness, g.sessions, g.ratio_source,
         MAX(CASE WHEN m.metric = 'turn_one' THEN m.median END) AS turn_one_tokens,
         MAX(CASE WHEN m.metric = 'attributed' THEN m.median END) AS attributed_tokens,
         MAX(CASE WHEN m.metric = 'unattributed' THEN m.median END) AS unattributed_tokens,
         MAX(CASE WHEN m.metric = 'share' THEN m.median END) AS unattributed_share
  FROM groups g JOIN medians m ON m.project IS g.project AND m.harness = g.harness
  GROUP BY g.project, g.harness
), piece_names AS (
  SELECT DISTINCT r.project, r.harness, p.piece FROM rated r JOIN pieces p
    ON p.file_id = r.file_id AND p.session_id = r.session_id
), ranked_pieces AS (
  SELECT n.project, n.harness, n.piece, COALESCE(p.estimated, 0) AS estimated,
         ROW_NUMBER() OVER (PARTITION BY n.project, n.harness, n.piece ORDER BY COALESCE(p.estimated, 0)) AS rn,
         COUNT(*) OVER (PARTITION BY n.project, n.harness, n.piece) AS n
  FROM piece_names n JOIN rated r ON r.project IS n.project AND r.harness = n.harness
  LEFT JOIN pieces p ON p.file_id = r.file_id AND p.session_id = r.session_id AND p.piece = n.piece
), piece_medians AS (
  SELECT project, harness, piece, AVG(estimated) AS estimated FROM ranked_pieces
  WHERE rn IN ((n + 1) / 2, (n + 2) / 2) GROUP BY project, harness, piece
), observed AS (
  SELECT DISTINCT s.project, s.harness, i.source FROM window_sessions s JOIN injections i
    ON i.file_id = s.file_id AND i.session_id = s.session_id
  WHERE i.kind = 'instructions' AND i.source IS NOT NULL
), intended AS (
  -- rated's (project, harness) pairs are summary's groups: every rated session reaches
  -- session_totals, and each group has an `attributed` median, never NULL
  SELECT DISTINCT r.project, r.harness, f.path FROM rated r JOIN context_files f
    ON f.harness = r.harness AND (f.project = r.project OR f.project = '')
), sources AS (
  -- Each piece with where it was seen: its median, observed loading, the sweep's intent.
  SELECT project, harness, piece, MAX(estimated) AS estimated,
         MAX(seen = 'median') AS median, MAX(seen = 'observed') AS observed,
         MAX(seen = 'intended') AS intended
  FROM (SELECT project, harness, piece, estimated, 'median' AS seen FROM piece_medians
        UNION ALL SELECT project, harness, source, NULL, 'observed' FROM observed
        UNION ALL SELECT project, harness, path, NULL, 'intended' FROM intended)
  GROUP BY project, harness, piece
), breakdown AS (
  -- Every median piece, flagged when loaded outside the sweep; every other piece loaded
  -- outside the sweep; and every intended piece never seen loading.
  SELECT s.project, s.harness, s.piece,
         CASE b.branch WHEN 'median' THEN s.estimated END AS estimated,
         CASE b.branch WHEN 'median' THEN CASE WHEN s.observed AND NOT s.intended
                                                THEN 'not_in_sweep' END
                       WHEN 'observed' THEN 'not_in_sweep'
                       ELSE 'not_seen_loading' END AS flag
  FROM sources s
  JOIN (SELECT 'median' AS branch UNION ALL SELECT 'observed' UNION ALL SELECT 'intended') b
    ON (b.branch = 'median' AND s.median)
    OR (b.branch = 'observed' AND s.observed AND NOT s.intended AND NOT s.median)
    OR (b.branch = 'intended' AND s.intended AND NOT s.observed)
), rows AS (
  -- The summary row of each group, then its breakdown.
  SELECT s.project, s.harness, COALESCE(b.piece, '*') AS piece, s.sessions,
         CASE WHEN k.star THEN s.turn_one_tokens END AS turn_one_tokens,
         CASE WHEN k.star THEN s.attributed_tokens END AS attributed_tokens,
         CASE WHEN k.star THEN s.unattributed_tokens END AS unattributed_tokens,
         CASE WHEN k.star THEN s.unattributed_share END AS unattributed_share,
         b.estimated AS median_est_tokens, s.ratio_source, b.flag,
         s.turn_one_tokens AS ordering
  FROM summary s
  CROSS JOIN (SELECT 1 AS star UNION ALL SELECT 0) k
  LEFT JOIN breakdown b ON NOT k.star AND b.project IS s.project AND b.harness = s.harness
  WHERE k.star OR b.harness IS NOT NULL
)
SELECT project, harness, piece, sessions, turn_one_tokens, attributed_tokens,
       unattributed_tokens, unattributed_share, median_est_tokens, ratio_source, flag
FROM rows ORDER BY ordering DESC, project, harness, piece <> '*', median_est_tokens DESC, piece;
