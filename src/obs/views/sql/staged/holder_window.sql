-- The owner tables of the window in dash_params, read from the resolution holders.sql
-- left over a span that contains it and ends with it. An item is in a window when its
-- time is at or after the window's start; a response also when a call or skill call at
-- or after the start names it, and in_window says whether its own turn is. Rows keep the
-- resolution's order, so the tables are the ones a resolution over the window alone gives.
DROP TABLE IF EXISTS temp.response_owner;
CREATE TEMP TABLE response_owner AS
SELECT o.harness, o.response_id, o.file_id, o.session_id,
       COALESCE(o.turn_at_ms >= p.start_ms, 0) AS in_window
FROM dash_params p CROSS JOIN holder_responses o
WHERE o.turn_at_ms >= p.start_ms OR o.named_at_ms >= p.start_ms
ORDER BY o.rowid;
CREATE UNIQUE INDEX temp.response_owner_key ON response_owner(harness, response_id);

DROP TABLE IF EXISTS temp.call_owner;
CREATE TEMP TABLE call_owner AS
SELECT o.harness, o.call_id, o.file_id, o.session_id
FROM dash_params p CROSS JOIN holder_calls o WHERE o.at_ms >= p.start_ms ORDER BY o.rowid;
CREATE UNIQUE INDEX temp.call_owner_key ON call_owner(harness, call_id);

DROP TABLE IF EXISTS temp.skill_owner;
CREATE TEMP TABLE skill_owner AS
SELECT o.harness, o.call_id, o.skill, o.file_id, o.session_id
FROM dash_params p CROSS JOIN holder_skills o WHERE o.at_ms >= p.start_ms ORDER BY o.rowid;
CREATE UNIQUE INDEX temp.skill_owner_key ON skill_owner(harness, call_id, skill);
