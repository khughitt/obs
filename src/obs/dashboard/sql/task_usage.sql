-- Turns task_turns attributes to a task and stage, placed in the owning session,
-- so task spend is a subset of usage by construction. Attribution is inferred.
SELECT tt.task_id AS task, tt.stage, o.harness || ':' || o.session_id AS session,
       o.harness, s.project, obs_day(tt.at_ms) AS day, tt.model,
       COUNT(*) AS turns, SUM(tt.context_tokens) AS context_tokens,
       SUM(tt.cached_tokens) AS cached_tokens, SUM(tt.cache_write_tokens) AS cache_write_tokens,
       SUM(tt.uncached_tokens) AS uncached_tokens, SUM(tt.output_tokens) AS output_tokens
FROM task_turns tt
JOIN response_owner o ON o.harness = tt.harness AND o.response_id = tt.response_id
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
WHERE o.in_window = 1
GROUP BY tt.task_id, tt.stage, o.harness, o.session_id, s.project, day, tt.model
ORDER BY task, tt.stage, session, day, tt.model;
