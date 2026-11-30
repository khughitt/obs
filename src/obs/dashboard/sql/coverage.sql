-- Coverage per harness × project as (harness, project, metric, value) rows; dashboard/snapshot.py
-- pivots them. Unowned items take the project of the session holding their unique copy.
-- Join order is forced (obs-a2ebde): dash_params before each *_unique view so the window
-- filter runs before the view's per-row MIN(file_id) subquery, and response_owner before
-- turns_unique so each owner is looked up by key rather than every turn scanned.
WITH owned_sessions AS (
  SELECT harness, file_id, session_id FROM response_owner WHERE in_window = 1
  UNION SELECT harness, file_id, session_id FROM call_owner
  UNION SELECT harness, file_id, session_id FROM skill_owner
)
SELECT s.harness, s.project, 'sessions' AS metric, COUNT(DISTINCT s.session_id) AS value
FROM owned_sessions o
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
GROUP BY s.harness, s.project
UNION ALL
SELECT s.harness, s.project,
       CASE WHEN u.effort IS NULL THEN 'effort_unknown' ELSE 'effort_known' END, COUNT(*)
FROM response_owner o
CROSS JOIN turns_unique u ON u.harness = o.harness AND u.response_id = o.response_id
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
WHERE o.in_window = 1
GROUP BY 1, 2, 3
UNION ALL
SELECT s.harness, s.project, 'missing_files', COUNT(DISTINCT f.file_id)
FROM owned_sessions o
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
JOIN files f ON f.file_id = s.file_id
WHERE f.missing_since_ms IS NOT NULL
GROUP BY 1, 2
UNION ALL
SELECT u.harness, s.project, 'unowned_responses', COUNT(*)
FROM dash_params p CROSS JOIN turns_unique u
LEFT JOIN sessions s ON s.file_id = u.file_id AND s.harness = u.harness AND s.session_id = u.session_id
WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
  AND NOT EXISTS (SELECT 1 FROM response_owner o
                  WHERE o.harness = u.harness AND o.response_id = u.response_id AND o.in_window = 1)
GROUP BY 1, 2
UNION ALL
SELECT u.harness, s.project, 'unowned_calls', COUNT(*)
FROM dash_params p CROSS JOIN tool_calls_unique u
LEFT JOIN sessions s ON s.file_id = u.file_id AND s.harness = u.harness AND s.session_id = u.session_id
WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
  AND NOT EXISTS (SELECT 1 FROM call_owner o WHERE o.harness = u.harness AND o.call_id = u.call_id)
GROUP BY 1, 2
UNION ALL
SELECT u.harness, s.project, 'unowned_skill_calls', COUNT(*)
FROM dash_params p CROSS JOIN skill_calls_unique u
LEFT JOIN sessions s ON s.file_id = u.file_id AND s.harness = u.harness AND s.session_id = u.session_id
WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
  AND NOT EXISTS (SELECT 1 FROM skill_owner o
                  WHERE o.harness = u.harness AND o.call_id = u.call_id AND o.skill = u.skill)
GROUP BY 1, 2;
