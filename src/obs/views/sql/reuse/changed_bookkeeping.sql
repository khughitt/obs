-- The warm build's update of the bookkeeping for the changed files (spec §5.3, §5.5 step 5),
-- before the rules run, so pairs apply in the build that finds them. Every statement starts
-- from the changed files' rows and reaches the rest of the index through its indexes.

-- The changed files' calls without a turn in their own file give way to what the files hold
-- now (a gone file holds none).
DELETE FROM reuse.dangling_calls
WHERE file_id IN (SELECT file_id FROM temp.reuse_changed_files);
INSERT INTO reuse.dangling_calls (file_id, harness, session_id, call_id, response_id)
SELECT c.file_id, c.harness, c.session_id, c.call_id, c.response_id
FROM (SELECT DISTINCT file_id FROM temp.reuse_changed_files) f
CROSS JOIN main.tool_calls c ON c.file_id = f.file_id
WHERE c.response_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM main.turns t
                  WHERE t.file_id = c.file_id AND t.response_id = c.response_id);

-- New partner pairs, found from either side. For a turn of a changed file: the other files'
-- turns of its response, and the stored calls naming it that have no turn in their own file
-- (the index has no path from a response to the calls naming it; a call whose response has a
-- turn in its own file is reached through that turn). For a call of a changed file: the other
-- files' copies of its call id, and the turns of the response it names. Pairs are never
-- removed here: a file's earlier rows cannot be read once it is rewritten, so a pair stays
-- until the store is next written from scratch.
INSERT OR IGNORE INTO reuse.partners (harness, session_a, session_b)
WITH reuse_files AS MATERIALIZED (
  SELECT DISTINCT file_id FROM temp.reuse_changed_files
), reuse_turns AS MATERIALIZED (
  SELECT t.harness, t.session_id, t.response_id FROM reuse_files f
  CROSS JOIN main.turns t ON t.file_id = f.file_id
), reuse_calls AS MATERIALIZED (
  SELECT c.harness, c.session_id, c.call_id, c.response_id FROM reuse_files f
  CROSS JOIN main.tool_calls c ON c.file_id = f.file_id
), reuse_shared(harness, one, other) AS (
  SELECT n.harness, n.session_id, o.session_id FROM reuse_turns n
  CROSS JOIN main.turns o ON o.harness = n.harness AND o.response_id = n.response_id
  UNION ALL
  SELECT n.harness, n.session_id, d.session_id FROM reuse_turns n
  CROSS JOIN reuse.dangling_calls d ON d.harness = n.harness AND d.response_id = n.response_id
  UNION ALL
  SELECT k.harness, k.session_id, o.session_id FROM reuse_calls k
  CROSS JOIN main.tool_calls o ON o.harness = k.harness AND o.call_id = k.call_id
  UNION ALL
  SELECT k.harness, k.session_id, o.session_id FROM reuse_calls k
  CROSS JOIN main.turns o ON o.harness = k.harness AND o.response_id = k.response_id
)
SELECT DISTINCT harness, MIN(one, other), MAX(one, other) FROM reuse_shared WHERE one <> other;
