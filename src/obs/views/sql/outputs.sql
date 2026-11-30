CREATE TEMP VIEW outputs AS
-- Tool outputs the harness cut short, per harness, project and tool (obs-628349).
-- `unknown` calls have no truncation reading: no output was seen, or the row predates
-- schema 16; of a call's copies, one with a reading counts. A cut skill read is a cut
-- call that also read a skill file (skill_calls).
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
), calls AS (
  SELECT c.*, s.project,
         EXISTS (SELECT 1 FROM skill_calls k WHERE k.file_id = c.file_id
                 AND k.call_id = c.call_id) AS skill_read,
         ROW_NUMBER() OVER (PARTITION BY c.harness, c.call_id
                            ORDER BY c.truncation IS NULL, c.file_id) AS copy
  FROM tool_calls c JOIN window_sessions s
    ON s.file_id = c.file_id AND s.session_id = c.session_id
)
SELECT harness, project, tool, COUNT(*) AS calls,
       COUNT(*) FILTER (WHERE truncation IS NULL) AS unknown,
       COUNT(*) FILTER (WHERE truncation = 'dropped') AS dropped,
       COUNT(*) FILTER (WHERE truncation = 'persisted') AS persisted,
       COUNT(*) FILTER (WHERE truncation IN ('dropped', 'persisted') AND skill_read) AS cut_skill_reads,
       SUM(original_tokens) AS original_tokens, MAX(original_tokens) AS max_original_tokens,
       SUM(original_bytes) AS original_bytes,
       COUNT(*) FILTER (WHERE truncation = 'persisted' AND original_bytes IS NULL) AS persisted_without_size,
       SUM(result_bytes) AS result_bytes
FROM calls
WHERE copy = 1
GROUP BY harness, project, tool
ORDER BY dropped + persisted DESC, harness, project, tool;
