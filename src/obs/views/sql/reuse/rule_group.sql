-- Group (spec §5.3): as File, every session in the partner group of a session a changed file
-- carries, through any number of stored pairs (this build's new pairs included). The seeds
-- are the File rule's sessions; a seed that no pair reaches is the File rule's alone, so
-- removing either rule leaves the other's sessions unreached.
WITH RECURSIVE reuse_seeds AS MATERIALIZED (
  SELECT DISTINCT harness, session_id FROM temp.reuse_changed_sessions
), reuse_reached(harness, session_id) AS (
  SELECT p.harness, p.session_b FROM reuse_seeds s
  CROSS JOIN reuse.partners p ON p.harness = s.harness AND p.session_a = s.session_id
  UNION
  SELECT p.harness, p.session_a FROM reuse_seeds s
  CROSS JOIN reuse.partners p ON p.harness = s.harness AND p.session_b = s.session_id
  UNION
  SELECT p.harness, p.session_b FROM reuse_reached r
  JOIN reuse.partners p ON p.harness = r.harness AND p.session_a = r.session_id
  UNION
  SELECT p.harness, p.session_a FROM reuse_reached r
  JOIN reuse.partners p ON p.harness = r.harness AND p.session_b = r.session_id
)
SELECT harness, session_id FROM reuse_reached
