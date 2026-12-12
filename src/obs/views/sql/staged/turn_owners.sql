-- One row per (response, owning task) under the ownership rule of
-- docs/reports.md. An owned response has
-- one row (sharers = 1); a shared one has one row per sharer (sharers = n, no owner).
-- Every CTE and stage table here is prefixed owner_: the dashboard reuse test detects the
-- resolution by these names, so a consumer must not declare one.
--
-- Not a view: views.apply.freeze_turn_owners runs these statements in order, each into a temp
-- table, and the last fills turn_owners_frozen. SQLite copies a CTE's whole subtree for
-- every reference to it, MATERIALIZED or not, so as one statement this resolution compiled
-- to ~13k cursors. SQLite 3.54 refuses to expand a CTE once a statement holds
-- SQLITE_LIMIT_EXPR_DEPTH cursors (1000 by default): 'VIEWs and/or subqueries nested too
-- deep'. Each statement here reads the stage tables before it instead, and
-- tests/views/test_depth.py pins each one well under that limit.
--
-- The first five stages depend on no set of sessions (apply.OWNER_INPUT_STAGES); the rest
-- resolve the responses whose canonical turn copy belongs to a session in owner_sessions.
-- That stage holds every session; apply.owner_rows replaces its rows to resolve a set, so a
-- set and the whole index run the same statements.

CREATE TEMP TABLE owner_windows AS SELECT * FROM task_windows;

CREATE TEMP TABLE owner_stage_intervals AS
WITH
owner_gates AS MATERIALIZED (
  SELECT task_id, note_index, at_ms, state,
         LEAD(at_ms) OVER (PARTITION BY task_id ORDER BY at_ms, note_index) AS next_gate_ms
  FROM task_events WHERE kind = 'gate'
), owner_closes AS (
  SELECT task_id, at_ms AS close_ms, note_index AS close_note FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY task_id ORDER BY at_ms DESC, note_index DESC) AS rank
    FROM task_events WHERE kind = 'close' AND detail IS NOT 'ambiguous'
  ) WHERE rank = 1
), owner_explicit_intervals AS (
  SELECT g.task_id, g.state, g.at_ms AS open_ms,
         COALESCE(g.next_gate_ms,
                  CASE WHEN c.close_ms > g.at_ms
                         OR (c.close_ms = g.at_ms AND c.close_note > g.note_index)
                       THEN c.close_ms END) AS close_ms,
         g.note_index AS open_note, 0 AS implicit
  FROM owner_gates g LEFT JOIN owner_closes c USING (task_id)
), owner_child_starts AS (
  SELECT p.task_id, MIN(w.open_ms) AS open_ms
  FROM task_records p JOIN task_records child ON child.parent = p.task_id
  JOIN owner_windows w ON w.task_id = child.task_id
  WHERE p.process = 'planned'
    AND NOT EXISTS (SELECT 1 FROM owner_gates g
                    WHERE g.task_id = p.task_id AND g.state = 'implementing')
  GROUP BY p.task_id
), owner_implicit_intervals AS (
  SELECT c.task_id, 'implementing' AS state, c.open_ms,
         (SELECT MIN(g.at_ms) FROM owner_gates g
          WHERE g.task_id = c.task_id AND g.state = 'verified' AND g.at_ms >= c.open_ms) AS close_ms,
         -1 AS open_note, 1 AS implicit
  FROM owner_child_starts c
)
SELECT * FROM owner_explicit_intervals
UNION ALL SELECT * FROM owner_implicit_intervals;

CREATE TEMP TABLE owner_ancestry AS
WITH RECURSIVE
owner_ancestry_walk(task_id, ancestor_id) AS (
  -- Every task with itself and each transitive parent; UNION stops a parent cycle.
  SELECT task_id, task_id FROM task_records
  UNION
  SELECT a.task_id, r.parent FROM owner_ancestry_walk a
  JOIN task_records r ON r.task_id = a.ancestor_id
  WHERE r.parent IS NOT NULL
)
SELECT * FROM owner_ancestry_walk;

-- Each session's key, parent and subagent flag, from any of its copies.
CREATE TEMP TABLE owner_session_keys AS
SELECT DISTINCT harness, session_id, harness || ':' || session_id AS session_key,
       parent_session, subagent
FROM sessions;

-- The sessions to resolve: every session here.
CREATE TEMP TABLE owner_sessions AS
SELECT DISTINCT harness, session_id FROM sessions;

CREATE TEMP TABLE owner_top AS
WITH
owner_expanded AS (
  -- A session's direct candidates: the windows on its own key.
  SELECT DISTINCT w.task_id, w.session_key, w.open_ms, w.close_ms, w.open_note,
         w.close_note, w.basis, k.harness, k.session_id, 1 AS direct
  FROM owner_sessions o
  JOIN owner_session_keys k ON k.harness = o.harness AND k.session_id = o.session_id
  JOIN owner_windows w ON w.session_key = k.session_key
  UNION ALL
  -- A subagent session's inherited candidates: the windows on its parent's key.
  SELECT DISTINCT w.task_id, w.session_key, w.open_ms, w.close_ms, w.open_note,
         w.close_note, w.basis, child.harness, child.session_id, 0 AS direct
  FROM owner_sessions o
  JOIN owner_session_keys child
    ON child.harness = o.harness AND child.session_id = o.session_id AND child.subagent = 1
  JOIN owner_session_keys parent
    ON parent.harness = child.harness AND parent.session_id = child.parent_session
  JOIN owner_windows w ON w.session_key = parent.session_key
), owner_candidates AS (
  -- Only the turn columns the output carries: t.* would drag `native` through every step.
  SELECT t.harness, t.response_id, t.file_id, t.session_id, t.at_ms, t.model, t.effort,
         t.context_tokens, t.cached_tokens, t.cache_write_tokens, t.uncached_tokens,
         t.output_tokens, t.thinking_tokens, e.task_id, e.session_key AS window_session_key,
         e.open_ms AS window_open_ms, e.close_ms AS window_close_ms,
         e.open_note AS window_open_note, e.close_note AS window_close_note, e.basis,
         e.direct, s.subagent,
         e.direct * 2 + (e.basis = 'window') AS class,
         -- One sort serves both step 1 and step 3: the cost-per-outcome order puts the best
         -- class first, so rank 1 is the plain owner and its class is the best class.
         ROW_NUMBER() OVER owner_order AS plain_pick,
         FIRST_VALUE(e.direct * 2 + (e.basis = 'window')) OVER owner_order AS best_class
  -- The windows drive the read of turns (obs-78a24e: fewer steps, identical rows).
  FROM owner_expanded e CROSS JOIN turns_unique t
    ON t.harness = e.harness AND t.session_id = e.session_id
   AND t.at_ms >= e.open_ms AND (e.close_ms IS NULL OR t.at_ms < e.close_ms)
  JOIN sessions s
    ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
  WINDOW owner_order AS (
    PARTITION BY t.harness, t.response_id
    ORDER BY e.direct DESC, (e.basis = 'window') DESC, e.open_ms DESC, e.task_id, e.open_note)
)
-- Step 1: the best precedence class only.
SELECT * FROM owner_candidates WHERE class = best_class;

CREATE TEMP TABLE owner_multi AS
SELECT harness, response_id FROM owner_top
GROUP BY harness, response_id HAVING MIN(task_id) <> MAX(task_id);

-- Responses whose best class holds two unrelated tasks.
CREATE TEMP TABLE owner_split AS
SELECT DISTINCT a.harness, a.response_id
FROM owner_multi m
JOIN owner_top a ON a.harness = m.harness AND a.response_id = m.response_id
JOIN owner_top b ON b.harness = a.harness AND b.response_id = a.response_id
 AND b.task_id > a.task_id
LEFT JOIN owner_ancestry x ON x.task_id = a.task_id AND x.ancestor_id = b.task_id
LEFT JOIN owner_ancestry y ON y.task_id = b.task_id AND y.ancestor_id = a.task_id
WHERE x.task_id IS NULL AND y.task_id IS NULL;

CREATE TEMP TABLE owner_split_top AS
SELECT t.* FROM owner_top t
JOIN owner_split s ON s.harness = t.harness AND s.response_id = t.response_id;

-- Split inherited responses whose subagent has a dispatch row. A direct response never
-- takes step 2, even in a subagent session that holds windows of its own.
CREATE TEMP TABLE owner_prompted AS
WITH
owner_dispatch AS (
  -- One dispatch row per child, the lowest file_id copy, as turns_unique.
  SELECT d.harness, d.child_session, d.task_ids FROM dispatch_prompts d
  WHERE d.file_id = (SELECT MIN(u.file_id) FROM dispatch_prompts u
                     WHERE u.harness = d.harness AND u.child_session = d.child_session)
)
SELECT DISTINCT t.harness, t.response_id, d.task_ids
FROM owner_split_top t
JOIN owner_dispatch d ON d.harness = t.harness AND d.child_session = t.session_id
WHERE t.direct = 0;

-- The known task ids each prompt names.
CREATE TEMP TABLE owner_named AS
SELECT DISTINCT p.harness, p.response_id, j.value AS named_id
FROM owner_prompted p JOIN json_each(p.task_ids) j
JOIN task_records r ON r.task_id = j.value;

CREATE TEMP TABLE owner_narrowed AS
WITH
owner_matched AS MATERIALIZED (
  -- Step 2: candidates whose task is named, or is an ancestor of a named task.
  SELECT DISTINCT t.harness, t.response_id, t.task_id
  FROM owner_named n
  JOIN owner_split_top t ON t.harness = n.harness AND t.response_id = n.response_id
  JOIN owner_ancestry x ON x.task_id = n.named_id AND x.ancestor_id = t.task_id
), owner_matched_any AS MATERIALIZED (
  SELECT DISTINCT harness, response_id FROM owner_matched
)
SELECT t.*, (a.response_id IS NOT NULL) AS narrowed
FROM owner_split_top t
LEFT JOIN owner_matched_any a ON a.harness = t.harness AND a.response_id = t.response_id
LEFT JOIN owner_matched m ON m.harness = t.harness AND m.response_id = t.response_id
 AND m.task_id = t.task_id
WHERE a.response_id IS NULL OR m.task_id IS NOT NULL;

CREATE TEMP TABLE owner_resolved AS
WITH
owner_still_split AS MATERIALIZED (
  -- Narrowed responses whose matched candidates still hold an unrelated pair.
  SELECT DISTINCT a.harness, a.response_id
  FROM owner_narrowed a
  JOIN owner_narrowed b ON b.harness = a.harness AND b.response_id = a.response_id
   AND b.task_id > a.task_id
  LEFT JOIN owner_ancestry x ON x.task_id = a.task_id AND x.ancestor_id = b.task_id
  LEFT JOIN owner_ancestry y ON y.task_id = b.task_id AND y.ancestor_id = a.task_id
  WHERE a.narrowed AND x.task_id IS NULL AND y.task_id IS NULL
)
SELECT n.*, NOT n.narrowed OR ss.response_id IS NOT NULL AS is_shared
FROM owner_narrowed n
LEFT JOIN owner_still_split ss ON ss.harness = n.harness AND ss.response_id = n.response_id;

CREATE TEMP TABLE owner_shared AS
WITH
owner_covered AS MATERIALIZED (
  -- Tasks that are a proper ancestor of another candidate of the same shared response.
  SELECT DISTINCT o.harness, o.response_id, x.ancestor_id AS task_id
  FROM owner_resolved o
  JOIN owner_ancestry x ON x.task_id = o.task_id AND x.ancestor_id <> o.task_id
  WHERE o.is_shared
), owner_sharer_tasks AS (
  -- Step 4: drop every task that is an ancestor of another remaining task.
  SELECT DISTINCT r.harness, r.response_id, r.task_id FROM owner_resolved r
  LEFT JOIN owner_covered c
    ON c.harness = r.harness AND c.response_id = r.response_id AND c.task_id = r.task_id
  WHERE r.is_shared AND c.task_id IS NULL
), owner_named_any AS MATERIALIZED (
  SELECT DISTINCT harness, response_id FROM owner_named
)
SELECT r.*, 'shared' AS ownership,
       COUNT(*) OVER (PARTITION BY r.harness, r.response_id) AS sharers,
       CASE WHEN r.direct = 1 THEN 'controller'
            -- Prompt availability comes from the pinned decoder declarations.
            WHEN obs_dispatch_prompts(r.harness) = 0 THEN 'prompt_unavailable'
            WHEN p.response_id IS NULL THEN 'no_prompt'
            WHEN r.narrowed THEN 'prompt_names_several'
            WHEN n.response_id IS NULL THEN 'prompt_names_none'
            ELSE 'prompt_names_unopened' END AS cause
FROM (
  SELECT r.*, ROW_NUMBER() OVER (
           PARTITION BY r.harness, r.response_id, r.task_id
           ORDER BY r.window_open_ms DESC, r.window_open_note) AS pick
  FROM owner_resolved r JOIN owner_sharer_tasks k
    ON k.harness = r.harness AND k.response_id = r.response_id AND k.task_id = r.task_id
) r
LEFT JOIN (SELECT DISTINCT harness, response_id FROM owner_prompted) p
  ON p.harness = r.harness AND p.response_id = r.response_id
LEFT JOIN owner_named_any n ON n.harness = r.harness AND n.response_id = r.response_id
WHERE r.pick = 1;

CREATE TEMP TABLE turn_owners_frozen AS
WITH
owner_plain AS (
  -- Responses without an unrelated pair keep the cost-per-outcome rule unchanged: latest
  -- open wins (step 3). Only split responses go through steps 2 to 4 above.
  SELECT t.*, CASE WHEN m.response_id IS NOT NULL THEN 'chain' ELSE 'sole' END AS ownership,
         1 AS sharers, NULL AS cause
  FROM owner_top t
  LEFT JOIN owner_split s ON s.harness = t.harness AND s.response_id = t.response_id
  LEFT JOIN owner_multi m ON m.harness = t.harness AND m.response_id = t.response_id
  WHERE s.response_id IS NULL
), owner_single AS (
  -- Step 3 after step 2: the matched candidates form one chain; latest open wins.
  SELECT r.*, 'prompt' AS ownership, 1 AS sharers, NULL AS cause,
         ROW_NUMBER() OVER (
           PARTITION BY r.harness, r.response_id
           ORDER BY r.window_open_ms DESC, r.task_id, r.window_open_note
         ) AS pick
  FROM owner_resolved r WHERE NOT r.is_shared
), owner_rows AS (
  SELECT harness, response_id, file_id, session_id, at_ms, model, effort, context_tokens,
         cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, thinking_tokens,
         subagent, task_id, window_session_key, window_open_ms, window_close_ms,
         window_open_note, window_close_note, basis, ownership, sharers, cause
  FROM owner_plain WHERE plain_pick = 1
  UNION ALL
  SELECT harness, response_id, file_id, session_id, at_ms, model, effort, context_tokens,
         cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, thinking_tokens,
         subagent, task_id, window_session_key, window_open_ms, window_close_ms,
         window_open_note, window_close_note, basis, ownership, sharers, cause
  FROM owner_single WHERE pick = 1
  UNION ALL
  SELECT harness, response_id, file_id, session_id, at_ms, model, effort, context_tokens,
         cached_tokens, cache_write_tokens, uncached_tokens, output_tokens, thinking_tokens,
         subagent, task_id, window_session_key, window_open_ms, window_close_ms,
         window_open_note, window_close_note, basis, ownership, sharers, cause
  FROM owner_shared
), owner_staged AS (
  SELECT o.*, i.state,
         i.open_ms AS stage_open_ms, i.close_ms AS stage_close_ms,
         i.open_note AS stage_note, i.implicit AS stage_implicit,
         ROW_NUMBER() OVER (
           PARTITION BY o.harness, o.response_id, o.task_id
           ORDER BY i.implicit DESC, i.open_ms DESC, i.open_note DESC
         ) AS stage_rank
  FROM owner_rows o LEFT JOIN owner_stage_intervals i
    ON i.task_id = o.task_id AND o.at_ms >= i.open_ms
   AND (i.close_ms IS NULL OR o.at_ms < i.close_ms)
)
SELECT task_id, harness, response_id, file_id, session_id, at_ms, model, effort,
       context_tokens, cached_tokens, cache_write_tokens, uncached_tokens,
       output_tokens, thinking_tokens, subagent, window_session_key,
       window_open_ms, window_close_ms, window_open_note, window_close_note,
       basis, COALESCE(state, 'unstaged') AS stage, stage_open_ms, stage_close_ms,
       -- The chosen interval's gate note: NULL for the implicit rule and for unstaged rows.
       CASE WHEN stage_implicit = 1 THEN NULL ELSE stage_note END AS stage_open_note,
       stage_implicit, ownership, sharers, cause
FROM owner_staged WHERE stage_rank = 1;
