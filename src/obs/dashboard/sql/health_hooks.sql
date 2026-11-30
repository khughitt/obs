-- One main-thread turn end, blocked by either its summary or an individual hook.
SELECT t.harness, t.at_ms,
       MAX(t.blocked OR COALESCE(h.blocked,0)) AS blocked,
       SUM(h.duration_ms) AS hook_ms
FROM turn_ends_unique t JOIN sessions s
  ON s.file_id=t.file_id AND s.harness=t.harness AND s.session_id=t.session_id
LEFT JOIN hook_runs_unique h
  ON h.harness=t.harness AND h.turn_end_id=t.turn_end_id
WHERE s.subagent=0 AND t.at_ms >= ? AND t.at_ms <= ?
GROUP BY t.harness, t.turn_end_id, t.at_ms
ORDER BY t.harness, t.at_ms, t.turn_end_id;
