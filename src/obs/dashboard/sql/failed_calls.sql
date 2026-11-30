-- One row per owned failed call. mode and kind are NULL on a call read before labels, or
-- of a harness whose failure text is not decoded.
SELECT o.harness || ':' || o.session_id AS session, o.harness, s.project, c.response_id,
       obs_day(c.at_ms) AS day, t.model, c.at_ms, c.tool, c.failure_mode AS mode,
       c.failure_kind AS kind
FROM call_owner o
JOIN tool_calls_unique c ON c.harness = o.harness AND c.call_id = o.call_id
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
LEFT JOIN turns_unique t ON t.harness = c.harness AND t.response_id = c.response_id
WHERE c.is_error = 1
ORDER BY c.at_ms, c.call_id;
