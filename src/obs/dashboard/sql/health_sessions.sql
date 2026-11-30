-- Owned event totals per session, before descendant folding. Attributes use the same
-- earliest live holder as the ordinary session dimension.
-- Attribute ancestry includes sessions without an owned event: both a quiet parent
-- and an unsettled child still define the tree and its observation horizon.
WITH chosen AS (
  SELECT s.*, ROW_NUMBER() OVER (PARTITION BY s.harness, s.session_id
    ORDER BY s.start_ms IS NULL, s.start_ms, s.file_id) AS rank
  FROM sessions s
  WHERE s.superseded_by IS NULL
), responses AS (
  SELECT o.harness, o.session_id, COUNT(*) AS turns,
         SUM(u.uncached_tokens + u.output_tokens) AS tokens
  FROM response_owner o JOIN turns_unique u
    ON u.harness=o.harness AND u.response_id=o.response_id
  WHERE o.in_window=1 GROUP BY o.harness, o.session_id
), compaction_owners AS (
  SELECT e.harness, e.session_id,
         MAX(e.class='idle_observed') OVER copies AS observed,
         MAX(e.class='idle_inferred') OVER copies AS gap,
         MAX(e.class='pressure_inferred') OVER copies AS pressure,
         ROW_NUMBER() OVER (copies ORDER BY e.at_ms, e.file_id, e.record_offset) AS rank
  FROM compaction_events e JOIN sessions s USING (file_id, harness, session_id)
  WHERE s.superseded_by IS NULL
  WINDOW copies AS (PARTITION BY e.harness, e.event_id,
      CASE WHEN e.event_id IS NULL THEN e.file_id END,
      CASE WHEN e.event_id IS NULL THEN e.record_offset END)
), classified AS (
  SELECT harness, session_id,
         MAX(observed) AS idle_observed,
         MAX(NOT observed AND gap AND NOT pressure) AS idle_inferred,
         MAX(NOT observed AND pressure AND NOT gap) AS pressure_inferred,
         MAX(NOT observed AND gap=pressure) AS unknown
  FROM compaction_owners WHERE rank=1 GROUP BY harness, session_id
), unclassified AS (
  SELECT DISTINCT s.harness, s.session_id
  FROM sessions s JOIN files f USING (file_id)
  WHERE s.superseded_by IS NULL AND s.compactions > 0 AND f.indexed_schema < ?
), calls AS (
  SELECT o.harness, o.session_id, COUNT(*) AS calls, SUM(u.is_error) AS errors
  FROM call_owner o JOIN tool_calls_unique u
    ON u.harness=o.harness AND u.call_id=o.call_id
  GROUP BY o.harness, o.session_id
)
SELECT c.harness || ':' || c.session_id AS session, c.harness,
       CASE WHEN c.parent_session IS NULL THEN NULL
            ELSE c.harness || ':' || c.parent_session END AS parent,
       c.subagent, c.interactive, c.model_first, c.start_ms, c.end_ms,
       c.active_seconds, c.interruptions, c.compactions,
       COALESCE(p.idle_observed,0) AS compact_idle_observed,
       COALESCE(p.idle_inferred,0) AS compact_idle_inferred,
       COALESCE(p.pressure_inferred,0) AS compact_pressure_inferred,
       CASE WHEN p.unknown=1 OR n.session_id IS NOT NULL THEN 1 ELSE 0 END AS compact_unknown,
       COALESCE(r.turns,0) AS turns, COALESCE(r.tokens,0) AS tokens,
       COALESCE(k.calls,0) AS calls, COALESCE(k.errors,0) AS errors
FROM chosen c
LEFT JOIN classified p ON p.harness=c.harness AND p.session_id=c.session_id
LEFT JOIN unclassified n ON n.harness=c.harness AND n.session_id=c.session_id
LEFT JOIN responses r ON r.harness=c.harness AND r.session_id=c.session_id
LEFT JOIN calls k ON k.harness=c.harness AND k.session_id=c.session_id
WHERE c.rank=1 ORDER BY session;
