CREATE TEMP VIEW sessions_summary AS
WITH window_sessions AS (
  SELECT s.* FROM live_sessions s, report_params p
  WHERE (p.project IS NULL OR s.project = p.project)
    AND (p.harness IS NULL OR s.harness = p.harness)
    AND (p.since_ms IS NULL OR s.end_ms >= p.since_ms)
)
SELECT s.*,
       active_seconds / 3600.0 AS active_hours,
       CASE WHEN start_ms IS NULL THEN 0.0 ELSE (end_ms - start_ms) / 3600000.0 END AS span_hours,
       CASE WHEN start_ms IS NULL THEN 0 ELSE
         CAST(julianday(date(end_ms / 1000.0, 'unixepoch')) -
              julianday(date(start_ms / 1000.0, 'unixepoch')) AS INTEGER) + 1 END AS calendar_days,
       strftime('%Y-%m-%dT%H:%M:%SZ', start_ms / 1000.0, 'unixepoch') AS start_iso
FROM window_sessions s ORDER BY project, harness, start_ms, file_id, session_id;
