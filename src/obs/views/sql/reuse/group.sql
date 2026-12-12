-- The partner groups of the seed sessions (spec §5.3): the seeds and every session the
-- stored pairs connect them to, through any number of pairs. The one parameter is a JSON
-- array of [harness, session_id] pairs.
WITH RECURSIVE reuse_group(harness, session_id) AS (
  SELECT json_extract(j.value, '$[0]'), json_extract(j.value, '$[1]') FROM json_each(?) j
  UNION
  SELECT p.harness, p.session_b FROM reuse_group g
  JOIN reuse.partners p ON p.harness = g.harness AND p.session_a = g.session_id
  UNION
  SELECT p.harness, p.session_a FROM reuse_group g
  JOIN reuse.partners p ON p.harness = g.harness AND p.session_b = g.session_id
)
SELECT harness, session_id FROM reuse_group ORDER BY harness, session_id
