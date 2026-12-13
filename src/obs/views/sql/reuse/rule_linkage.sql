-- Linkage (spec §5.3): a session copy whose parent or subagent flag differs, or that is new or
-- gone, reaches that session and its children. A child whose own copy is unchanged is in the
-- stored copies; one whose copy changed is reached as that session itself.
WITH reuse_linked AS MATERIALIZED (
  SELECT DISTINCT harness, session_id FROM temp.reuse_changed_session_copies
)
SELECT harness, session_id FROM reuse_linked
UNION
SELECT c.harness, c.session_id FROM reuse_linked l
CROSS JOIN reuse.session_copies c ON c.harness = l.harness AND c.parent_session = l.session_id
