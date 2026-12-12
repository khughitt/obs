-- Task age and tree activity are observed metrics; park fields are claims, and shapes
-- are inferences. A shape never decides whether work was forgotten or met friction.
CREATE TEMP VIEW long_doing AS
WITH RECURSIVE children AS (
  SELECT parent, COUNT(*) AS indexed_children,
         SUM(missing_since_ms IS NOT NULL) AS missing_children,
         SUM(status NOT IN ('done', 'dropped') OR (status = 'dropped' AND decayed = 1)) AS open_children
  FROM task_records WHERE parent IS NOT NULL GROUP BY parent
), selected AS MATERIALIZED (
  SELECT r.*, q.now_ms,
         r.started_ms IS NULL AS no_start,
         r.status = 'done' AND r.root_status IN ('doing', 'todo') AS done_on_branch,
         r.child_count > 0 OR COALESCE(c.indexed_children, 0) > 0 AS has_children,
         CASE WHEN c.missing_children > 0 OR COALESCE(c.indexed_children, 0) < r.child_count
              THEN NULL ELSE COALESCE(c.open_children, 0) END AS open_children,
         json_array_length(r.depends) AS dependency_count
  FROM task_records r CROSS JOIN report_params q LEFT JOIN children c ON c.parent = r.task_id
  WHERE r.missing_since_ms IS NULL AND (q.project IS NULL OR r.project = q.project)
    AND (r.status = 'doing' OR (r.status = 'done' AND r.root_status IN ('doing', 'todo')))
), descendants(root_id, member_id) AS (
  SELECT task_id, task_id FROM selected
  UNION
  SELECT d.root_id, c.task_id FROM descendants d JOIN task_records c ON c.parent = d.member_id
  WHERE c.missing_since_ms IS NULL
), links AS (
  SELECT task_id, session_key FROM task_events WHERE session_key IS NOT NULL
  UNION
  SELECT task_id, harness || ':' || session_id FROM task_commands
), session_ends AS (
  SELECT harness || ':' || session_id AS session_key, MAX(end_ms) AS end_ms
  FROM sessions WHERE superseded_by IS NULL GROUP BY harness, session_id
), tree_activity AS (
  SELECT d.root_id, MAX(s.end_ms) AS last_session_ms
  FROM descendants d JOIN links l ON l.task_id = d.member_id
  JOIN session_ends s ON s.session_key = l.session_key GROUP BY d.root_id
), lifecycle AS (
  SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.task_id ORDER BY e.note_index DESC) AS ordinal
  FROM task_events e JOIN selected r USING (task_id)
  WHERE e.kind IN ('start', 'resume', 'park', 'close')
    AND (e.detail IS NULL OR e.detail <> 'ambiguous')
), facts AS (
  SELECT r.*, a.last_session_ms,
         MAX(0, (r.now_ms - COALESCE(r.started_ms, r.created_ms)) / 86400000.0) AS age_days,
         CASE WHEN r.has_children OR r.size IN ('l', 'xl') THEN 14
              WHEN r.size IN ('xs', 's') THEN 3 ELSE 7 END AS tier_floor_days,
         json_extract(e.detail, '$.waiting_on') AS claimed_waiting_on,
         json_extract(e.detail, '$.reason') AS claimed_reason,
         json_extract(e.detail, '$.not_before_ms') AS not_before_ms,
         CASE WHEN r.dependency_count = 0 THEN NULL
              WHEN EXISTS (SELECT 1 FROM json_each(r.depends) d
                           LEFT JOIN task_records t ON t.task_id = d.value
                           WHERE t.task_id IS NULL OR t.missing_since_ms IS NOT NULL) THEN NULL
              ELSE NOT EXISTS (SELECT 1 FROM json_each(r.depends) d
                               JOIN task_records t ON t.task_id = d.value
                               WHERE t.status NOT IN ('done', 'dropped')
                                  OR (t.status = 'dropped' AND t.decayed = 1)) END AS depends_closed,
         CASE WHEN r.has_children THEN r.open_children = 0 END AS children_closed
  FROM selected r LEFT JOIN tree_activity a ON a.root_id = r.task_id
  LEFT JOIN lifecycle e ON e.task_id = r.task_id AND e.ordinal = 1 AND e.kind = 'park'
), wake AS (
  SELECT *, CASE WHEN not_before_ms IS NOT NULL THEN now_ms >= not_before_ms END AS not_before_passed
  FROM facts
)
SELECT task_id, project, title, status, root_status, size,
       ROUND(age_days, 2) AS observed_age_days, tier_floor_days,
       ROUND(age_days / tier_floor_days, 4) AS age_over_floor,
       ROUND(MAX(0, (now_ms - last_session_ms) / 86400000.0), 2) AS observed_days_since_tree_session,
       claimed_waiting_on, claimed_reason, depends_closed, open_children, not_before_passed,
       no_start, done_on_branch,
       CASE WHEN done_on_branch THEN 'done-on-branch'
            WHEN no_start THEN 'no-start'
            WHEN (dependency_count > 0 OR has_children OR not_before_ms IS NOT NULL)
              AND COALESCE(depends_closed, dependency_count = 0)
              AND COALESCE(children_closed, NOT has_children)
              AND COALESCE(not_before_passed, 1) THEN 'wake-met'
            WHEN claimed_waiting_on = 'user' THEN 'user-wait'
            WHEN claimed_waiting_on = 'agent' THEN 'agent-wait'
            ELSE 'silent' END AS inferred_shape
FROM wake
WHERE (no_start OR done_on_branch OR age_days >= tier_floor_days)
  AND (last_session_ms IS NULL OR now_ms - last_session_ms >= 3 * 86400000)
ORDER BY age_days / tier_floor_days DESC, task_id;
