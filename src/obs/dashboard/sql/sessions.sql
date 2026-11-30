-- One row per session key with owned events in the window, main or subagent. A key
-- held by several live files takes the earliest-starting file's attributes.
WITH keys AS (
  SELECT harness, session_id FROM response_owner WHERE in_window = 1
  UNION SELECT harness, session_id FROM call_owner
  UNION SELECT harness, session_id FROM skill_owner
), chosen AS (
  SELECT s.*, ROW_NUMBER() OVER (PARTITION BY s.harness, s.session_id
           ORDER BY s.start_ms IS NULL, s.start_ms, s.file_id) AS rank
  FROM sessions s JOIN keys k ON k.harness = s.harness AND k.session_id = s.session_id
  WHERE s.superseded_by IS NULL
)
SELECT c.harness || ':' || c.session_id AS session, c.harness, c.project,
       CASE WHEN c.parent_session IS NULL THEN NULL
            ELSE c.harness || ':' || c.parent_session END AS parent,
       c.subagent, c.entrypoint, c.model_first, c.start_ms, c.end_ms,
       obs_day(c.start_ms) AS start_day, f.path AS transcript,
       c.active_seconds, c.human_turns, c.interruptions, c.compactions, c.questions,
       c.questions_with_rec, c.rec_accepted, c.waits,
       (SELECT t.context_tokens FROM turns t
        WHERE t.file_id = c.file_id AND t.harness = c.harness AND t.session_id = c.session_id
        ORDER BY t.seq LIMIT 1) AS turn_one_context
FROM chosen c JOIN files f ON f.file_id = c.file_id
WHERE c.rank = 1
ORDER BY session;
