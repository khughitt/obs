-- One owner per response and per call, chosen before any filter: among the
-- non-superseded sessions holding it, the earliest start, then the lowest file id, then
-- the lowest session id. Items with no live holder get no row (they are "unowned").
-- The rule never looks at the window; the window only decides which responses need an
-- owner: those whose turn is in it, and those a call or skill call in it names, so a
-- call's owner is the same whatever window is built.
-- Plan notes (obs-9aae52): dash_params comes first through CROSS JOIN so the window
-- filter runs before each *_unique view's per-row MIN(file_id) subquery, not after it
-- over every stored row; and the twice-used CTEs are MATERIALIZED so the anti-joins
-- read them instead of re-deriving them per holder row.
DROP TABLE IF EXISTS temp.response_owner;
CREATE TEMP TABLE response_owner AS
WITH referenced AS (
  SELECT u.harness, u.response_id, 1 AS in_window FROM dash_params p CROSS JOIN turns_unique u
  WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
  UNION ALL
  SELECT c.harness, c.response_id, 0 FROM dash_params p CROSS JOIN tool_calls_unique c
  WHERE c.response_id IS NOT NULL AND c.at_ms >= p.start_ms AND c.at_ms <= p.end_ms
  UNION ALL
  SELECT k.harness, k.response_id, 0 FROM dash_params p CROSS JOIN skill_calls_unique k
  WHERE k.response_id IS NOT NULL AND k.at_ms >= p.start_ms AND k.at_ms <= p.end_ms
), responses AS (
  SELECT harness, response_id, MAX(in_window) AS in_window
  FROM referenced GROUP BY harness, response_id
), holders AS (
  SELECT w.harness, w.response_id, w.in_window, s.file_id, s.session_id,
         ROW_NUMBER() OVER (PARTITION BY w.harness, w.response_id
           ORDER BY s.start_ms IS NULL, s.start_ms, s.file_id, s.session_id) AS rank
  FROM responses w
  JOIN turns t ON t.harness = w.harness AND t.response_id = w.response_id
  JOIN sessions s ON s.file_id = t.file_id AND s.harness = t.harness
                 AND s.session_id = t.session_id
  WHERE s.superseded_by IS NULL
)
SELECT harness, response_id, file_id, session_id, in_window FROM holders WHERE rank = 1;
CREATE UNIQUE INDEX temp.response_owner_key ON response_owner(harness, response_id);

DROP TABLE IF EXISTS temp.call_owner;
CREATE TEMP TABLE call_owner AS
WITH window_calls AS MATERIALIZED (
  SELECT u.harness, u.call_id, u.response_id FROM dash_params p CROSS JOIN tool_calls_unique u
  WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
), by_response AS MATERIALIZED (
  SELECT w.harness, w.call_id, o.file_id, o.session_id
  FROM window_calls w
  JOIN response_owner o ON o.harness = w.harness AND o.response_id = w.response_id
), holders AS (
  SELECT w.harness, w.call_id, s.file_id, s.session_id,
         ROW_NUMBER() OVER (PARTITION BY w.harness, w.call_id
           ORDER BY s.start_ms IS NULL, s.start_ms, s.file_id, s.session_id) AS rank
  FROM window_calls w
  JOIN tool_calls c ON c.harness = w.harness AND c.call_id = w.call_id
  JOIN sessions s ON s.file_id = c.file_id AND s.harness = c.harness
                 AND s.session_id = c.session_id
  WHERE s.superseded_by IS NULL
    AND NOT EXISTS (SELECT 1 FROM by_response b
                    WHERE b.harness = w.harness AND b.call_id = w.call_id)
)
SELECT harness, call_id, file_id, session_id FROM by_response
UNION ALL
SELECT harness, call_id, file_id, session_id FROM holders WHERE rank = 1;
CREATE UNIQUE INDEX temp.call_owner_key ON call_owner(harness, call_id);

DROP TABLE IF EXISTS temp.skill_owner;
CREATE TEMP TABLE skill_owner AS
WITH window_skills AS MATERIALIZED (
  SELECT u.harness, u.call_id, u.skill, u.response_id FROM dash_params p CROSS JOIN skill_calls_unique u
  WHERE u.at_ms >= p.start_ms AND u.at_ms <= p.end_ms
), by_response AS MATERIALIZED (
  SELECT w.harness, w.call_id, w.skill, o.file_id, o.session_id
  FROM window_skills w
  JOIN response_owner o ON o.harness = w.harness AND o.response_id = w.response_id
), holders AS (
  SELECT w.harness, w.call_id, w.skill, s.file_id, s.session_id,
         ROW_NUMBER() OVER (PARTITION BY w.harness, w.call_id, w.skill
           ORDER BY s.start_ms IS NULL, s.start_ms, s.file_id, s.session_id) AS rank
  FROM window_skills w
  JOIN skill_calls k ON k.harness = w.harness AND k.call_id = w.call_id AND k.skill = w.skill
  JOIN sessions s ON s.file_id = k.file_id AND s.harness = k.harness
                 AND s.session_id = k.session_id
  WHERE s.superseded_by IS NULL
    AND NOT EXISTS (SELECT 1 FROM by_response b
                    WHERE b.harness = w.harness AND b.call_id = w.call_id AND b.skill = w.skill)
)
SELECT harness, call_id, skill, file_id, session_id FROM by_response
UNION ALL
SELECT harness, call_id, skill, file_id, session_id FROM holders WHERE rank = 1;
CREATE UNIQUE INDEX temp.skill_owner_key ON skill_owner(harness, call_id, skill);
