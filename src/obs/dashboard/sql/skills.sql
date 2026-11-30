-- Owned skill calls at session × day × model × skill, with native/inferred provenance.
SELECT o.harness || ':' || o.session_id AS session, o.harness, s.project,
       obs_day(k.at_ms) AS day, t.model, k.skill, k.kind, COUNT(*) AS calls
FROM skill_owner o
JOIN skill_calls_unique k ON k.harness = o.harness AND k.call_id = o.call_id AND k.skill = o.skill
JOIN sessions s ON s.file_id = o.file_id AND s.harness = o.harness AND s.session_id = o.session_id
LEFT JOIN turns_unique t ON t.harness = k.harness AND t.response_id = k.response_id
GROUP BY o.harness, o.session_id, s.project, day, t.model, k.skill, k.kind
ORDER BY session, day, t.model, k.skill;
