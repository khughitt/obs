-- Owned turns in the window at session × day × model grain.
SELECT o.harness || ':' || o.session_id AS session, o.harness, s.project,
       obs_day(u.at_ms) AS day, u.model,
       COUNT(*) AS turns, SUM(u.context_tokens) AS context_tokens,
       SUM(u.cached_tokens) AS cached_tokens, SUM(u.cache_write_tokens) AS cache_write_tokens,
       SUM(u.uncached_tokens) AS uncached_tokens, SUM(u.output_tokens) AS output_tokens
FROM response_owner o
JOIN turns_unique u ON u.harness = o.harness AND u.response_id = o.response_id
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
WHERE o.in_window = 1
GROUP BY o.harness, o.session_id, s.project, day, u.model
ORDER BY session, day, u.model;
