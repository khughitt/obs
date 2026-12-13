-- reuse.partners from the index (spec §5.3): two session ids of one harness are partners
-- when both hold a turn of the same response, when both hold a call with the same call id,
-- or when one holds a call naming a response the other holds a turn of. Each pair once,
-- the lower session id first. The unary plus keeps the planner from searching turns by a
-- session range (turns_by_session), which compares each turn with every later session's
-- turns of its harness: each partner is found by its shared id instead.
SELECT a.harness, a.session_id, b.session_id FROM main.turns a
JOIN main.turns b ON b.harness = a.harness AND b.response_id = a.response_id
 AND +b.session_id > +a.session_id
UNION
SELECT a.harness, a.session_id, b.session_id FROM main.tool_calls a
JOIN main.tool_calls b ON b.harness = a.harness AND b.call_id = a.call_id
 AND b.session_id > a.session_id
UNION
SELECT c.harness, MIN(c.session_id, t.session_id), MAX(c.session_id, t.session_id)
FROM main.tool_calls c
JOIN main.turns t ON t.harness = c.harness AND t.response_id = c.response_id
WHERE t.session_id <> c.session_id
