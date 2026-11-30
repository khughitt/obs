-- One row per problem, counted once. Shared-session kinds (unattributed_turns,
-- unjoined_session, shared_turns) are keyed by session and day and list every naming
-- task; task-specific kinds carry one task. The rules mirror
-- reports.runner.COST_DIAGNOSTICS so the sums equal the cost report's for the same window.
-- Sessions are keyed once (obs-422212): no index serves harness || ':' || session_id, so
-- comparing against it per row scanned every session; NOT IN reads the key list once
-- (both sides are non-null). dash_params comes before turns_unique so the window filter
-- runs before the view's per-row MIN(file_id) subquery.
WITH session_keys AS MATERIALIZED (
  SELECT harness || ':' || session_id AS session_key, harness, session_id FROM sessions
), owned AS MATERIALIZED (
  -- Owned or shared: a shared response is reported as shared_turns, not unattributed.
  SELECT DISTINCT harness, response_id FROM turn_owners
), shared_responses AS MATERIALIZED (
  SELECT DISTINCT harness, response_id FROM turn_owners WHERE sharers > 1
), shared_tasks AS (
  SELECT harness || ':' || session_id AS session, obs_day(at_ms) AS day,
         group_concat(DISTINCT task_id) AS tasks
  FROM turn_owners WHERE sharers > 1 GROUP BY 1, 2
), named_by AS MATERIALIZED (
  SELECT session_key, task_id FROM task_windows
  UNION
  SELECT child.harness || ':' || child.session_id, w.task_id
  FROM task_windows w
  JOIN session_keys parent ON parent.session_key = w.session_key
  JOIN sessions child ON child.subagent = 1 AND child.harness = parent.harness
                     AND child.parent_session = parent.session_id
), loose AS (
  -- Placed by the turns_unique copy's own session, not by response_owner, mirroring
  -- reports.runner.COST_DIAGNOSTICS so these sums equal the cost report's. A few turns'
  -- session therefore names a session key absent from `sessions`.
  SELECT t.harness || ':' || t.session_id AS session, t.harness, s.project,
         obs_day(t.at_ms) AS day, COUNT(*) AS turns,
         SUM(t.context_tokens) AS context_tokens, SUM(t.cached_tokens) AS cached_tokens,
         SUM(t.uncached_tokens) AS uncached_tokens, SUM(t.output_tokens) AS output_tokens
  FROM dash_params p CROSS JOIN turns_unique t
  JOIN sessions s ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
  WHERE t.at_ms >= p.start_ms AND t.at_ms <= p.end_ms
    AND NOT EXISTS (SELECT 1 FROM owned o WHERE o.harness = t.harness AND o.response_id = t.response_id)
  GROUP BY 1, 2, 3, 4
), shared AS (
  SELECT t.harness || ':' || t.session_id AS session, t.harness, s.project,
         obs_day(t.at_ms) AS day, COUNT(*) AS turns,
         SUM(t.context_tokens) AS context_tokens, SUM(t.cached_tokens) AS cached_tokens,
         SUM(t.uncached_tokens) AS uncached_tokens, SUM(t.output_tokens) AS output_tokens
  FROM dash_params p CROSS JOIN turns_unique t
  JOIN sessions s ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
  JOIN shared_responses r ON r.harness = t.harness AND r.response_id = t.response_id
  WHERE t.at_ms >= p.start_ms AND t.at_ms <= p.end_ms
  GROUP BY 1, 2, 3, 4
)
SELECT CASE WHEN EXISTS (SELECT 1 FROM named_by n WHERE n.session_key = l.session)
            THEN 'unattributed_turns' ELSE 'unjoined_session' END AS kind,
       NULL AS task,
       (SELECT group_concat(DISTINCT n.task_id) FROM named_by n WHERE n.session_key = l.session) AS tasks,
       l.session, l.project, l.harness, l.day, l.turns AS count, l.turns,
       l.context_tokens, l.cached_tokens, l.uncached_tokens, l.output_tokens
FROM loose l
UNION ALL
SELECT 'shared_turns', NULL, k.tasks, h.session, h.project, h.harness, h.day,
       h.turns, h.turns, h.context_tokens, h.cached_tokens, h.uncached_tokens, h.output_tokens
FROM shared h LEFT JOIN shared_tasks k ON k.session = h.session AND k.day = h.day
UNION ALL
SELECT 'unstamped_transition', e.task_id, NULL, NULL, t.project, NULL, obs_day(e.at_ms),
       COUNT(*), NULL, NULL, NULL, NULL, NULL
FROM task_events e JOIN task_records t ON t.task_id = e.task_id CROSS JOIN dash_params p
WHERE e.kind IN ('start', 'resume', 'park', 'close') AND e.session_key IS NULL
  AND e.at_ms >= p.start_ms AND e.at_ms <= p.end_ms
GROUP BY e.task_id, t.project, obs_day(e.at_ms)
UNION ALL
SELECT 'ambiguous_close', e.task_id, NULL, e.session_key, t.project,
       substr(e.session_key, 1, instr(e.session_key, ':') - 1), obs_day(e.at_ms),
       COUNT(*), NULL, NULL, NULL, NULL, NULL
FROM task_events e JOIN task_records t ON t.task_id = e.task_id CROSS JOIN dash_params p
WHERE e.kind = 'close' AND e.detail = 'ambiguous'
  AND e.at_ms >= p.start_ms AND e.at_ms <= p.end_ms
GROUP BY e.task_id, e.session_key, t.project, obs_day(e.at_ms)
UNION ALL
SELECT 'key_without_session', e.task_id, NULL, e.session_key, t.project,
       substr(e.session_key, 1, instr(e.session_key, ':') - 1), obs_day(e.at_ms),
       COUNT(*), NULL, NULL, NULL, NULL, NULL
FROM task_events e JOIN task_records t ON t.task_id = e.task_id CROSS JOIN dash_params p
WHERE e.session_key IS NOT NULL AND e.at_ms >= p.start_ms AND e.at_ms <= p.end_ms
  AND e.session_key NOT IN (SELECT session_key FROM session_keys)
GROUP BY e.task_id, e.session_key, t.project, obs_day(e.at_ms)
ORDER BY 1, 2, 4, 7;
