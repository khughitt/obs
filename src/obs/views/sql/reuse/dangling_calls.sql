-- reuse.dangling_calls from the index: calls whose named response has no turn in the call's
-- own file. A call naming no response names nothing to find.
SELECT c.file_id, c.harness, c.session_id, c.call_id, c.response_id FROM main.tool_calls c
WHERE c.response_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM main.turns t
                  WHERE t.file_id = c.file_id AND t.response_id = c.response_id)
