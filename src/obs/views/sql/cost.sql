CREATE TEMP VIEW cost AS
WITH RECURSIVE
gates AS MATERIALIZED (
  SELECT task_id, note_index, at_ms, state,
         LEAD(at_ms) OVER (PARTITION BY task_id ORDER BY at_ms, note_index) AS next_gate_ms,
         CASE state WHEN 'scoped' THEN 1 WHEN 'designed' THEN 2 WHEN 'planned' THEN 3
                    WHEN 'implementing' THEN 4 WHEN 'verified' THEN 5 END AS state_rank
  FROM task_events WHERE kind = 'gate'
), closes AS (
  SELECT task_id, at_ms AS close_ms, note_index AS close_note FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY task_id ORDER BY at_ms DESC, note_index DESC) AS rank
    FROM task_events WHERE kind = 'close' AND detail IS NOT 'ambiguous'
  ) WHERE rank = 1
), explicit_intervals AS (
  SELECT g.task_id, g.state, g.at_ms AS open_ms,
         COALESCE(g.next_gate_ms,
                  CASE WHEN c.close_ms > g.at_ms
                         OR (c.close_ms = g.at_ms AND c.close_note > g.note_index)
                       THEN c.close_ms END) AS close_ms,
         g.note_index AS open_note, 0 AS implicit, g.state_rank
  FROM gates g LEFT JOIN closes c USING (task_id)
), child_starts AS (
  SELECT p.task_id, MIN(w.open_ms) AS open_ms
  FROM task_records p JOIN task_records child ON child.parent = p.task_id
  JOIN task_windows w ON w.task_id = child.task_id
  WHERE p.process = 'planned'
    AND NOT EXISTS (SELECT 1 FROM gates g
                    WHERE g.task_id = p.task_id AND g.state = 'implementing')
  GROUP BY p.task_id
), implicit_intervals AS (
  SELECT c.task_id, 'implementing' AS state, c.open_ms,
         (SELECT MIN(g.at_ms) FROM gates g
          WHERE g.task_id = c.task_id AND g.state = 'verified' AND g.at_ms >= c.open_ms) AS close_ms,
         -1 AS open_note, 1 AS implicit, 4 AS state_rank
  FROM child_starts c
), raw_intervals AS (
  SELECT * FROM explicit_intervals
  UNION ALL SELECT * FROM implicit_intervals
), intervals AS MATERIALIZED (
  SELECT task_id, state, open_ms, close_ms, open_note, implicit,
         CASE WHEN state_rank < prior_rank THEN 1 ELSE 0 END AS back_edge
  FROM (
    SELECT *, MAX(state_rank) OVER (
             PARTITION BY task_id ORDER BY open_ms, open_note
             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior_rank
    FROM raw_intervals
  )
), selected AS MATERIALIZED (
  SELECT t.* FROM task_closes t, report_params p
  WHERE (p.task_id IS NOT NULL AND t.task_id = p.task_id
         OR p.task_id IS NULL AND (p.any_status OR t.status = 'done'
                                   OR (t.status = 'dropped' AND NOT t.decayed)))
    AND (p.project IS NULL OR t.project = p.project)
    AND (p.since_ms IS NULL OR t.closed_ms >= p.since_ms)
), descendants(root_id, member_id) AS (
  SELECT task_id, task_id FROM selected
  UNION
  SELECT d.root_id, child.task_id FROM descendants d
  JOIN task_records child ON child.parent = d.member_id
), scope_members AS MATERIALIZED (
  -- Materialized so a root's scopes are decided once per scope member, not once per turn
  -- row: inlined into the turn_owners join (now member_rows), the planner ran the lookup
  -- for children as a full task_records scan for every turn row of the tree branch
  -- (obs-370c73: the cost query went from 16 s to 52 s on the 2026-10-06 copy).
  SELECT d.root_id, d.member_id, k.scope FROM descendants d
  CROSS JOIN (SELECT 'own' AS scope UNION ALL SELECT 'tree') k
  -- Whether a root has children is a membership test in the set of parents, which SQLite
  -- reads once for the statement. task_records has no index on parent, so an EXISTS
  -- correlated on it scanned every task for each member row (37% of the view's work on
  -- the 2026-12-11 copy) and again for each selected task in scopes below: together two
  -- thirds of it, 2.49 against 0.82 billion VM steps (obs-81d100).
  WHERE (k.scope = 'own' AND d.root_id = d.member_id)
     OR (k.scope = 'tree'
         AND d.root_id IN (SELECT parent FROM task_records WHERE parent IS NOT NULL))
), member_rows AS MATERIALIZED (
  -- turn_owners is read once, here: every reader freezes it first, so a second read
  -- would only scan the frozen table again.
  SELECT m.root_id, m.scope, t.*
  FROM scope_members m JOIN turn_owners t ON t.task_id = m.member_id
  CROSS JOIN report_params p
  WHERE p.harness IS NULL OR t.harness = p.harness
), shared_hits AS MATERIALIZED (
  -- A response is owned by a row when every one of its sharers is a member, and shared
  -- there otherwise. An owned response (sharers = 1) has one
  -- turn_owners row, so its hits is 1 and only shared responses are counted: a window
  -- COUNT over every member row cost a sort of all of them (obs-370c73).
  SELECT root_id, scope, harness, response_id, COUNT(*) AS hits
  FROM member_rows WHERE sharers > 1
  GROUP BY root_id, scope, harness, response_id
), member_candidates AS (
  SELECT o.*, COALESCE(h.hits, 1) AS hits, COALESCE(i.state, 'unstaged') AS root_stage,
         ROW_NUMBER() OVER (
           PARTITION BY o.root_id, o.scope, o.harness, o.response_id
           ORDER BY i.implicit DESC, i.open_ms DESC, i.open_note DESC, o.task_id
         ) AS stage_rank
  FROM member_rows o
  LEFT JOIN shared_hits h ON h.root_id = o.root_id AND h.scope = o.scope
    AND h.harness = o.harness AND h.response_id = o.response_id
  LEFT JOIN intervals i ON i.task_id = o.root_id AND o.at_ms >= i.open_ms
    AND (i.close_ms IS NULL OR o.at_ms < i.close_ms)
), members AS (
  SELECT * FROM member_candidates WHERE stage_rank = 1 AND hits = sharers
), shared_members AS (
  SELECT * FROM member_candidates WHERE stage_rank = 1 AND hits < sharers
), calls AS (
  -- Counted only for the responses members hold, with every call of each, whatever its
  -- time: aggregating every canonical call cost the snapshot 9% (obs-6a38e5). The keys
  -- are members' (hits = sharers, as members selects), read from member_rows and
  -- shared_hits: naming members here copied its subtree into both readers of calls, 118
  -- more cursors, past test_view_depth's headroom. All member_rows keys, shared ones too,
  -- kept the cursors but lost most of the saving.
  SELECT harness, response_id, COUNT(*) AS tool_calls
  FROM tool_calls_unique WHERE response_id IS NOT NULL
    AND (harness, response_id) IN (
      SELECT r.harness, r.response_id FROM member_rows r
      LEFT JOIN shared_hits h ON h.root_id = r.root_id AND h.scope = r.scope
        AND h.harness = r.harness AND h.response_id = r.response_id
      WHERE COALESCE(h.hits, 1) = r.sharers
    )
  GROUP BY harness, response_id
), stage_metrics AS (
  SELECT root_id, scope, root_stage AS stage,
         COUNT(*) AS turns, SUM(basis = 'continuation') AS continuation_turns,
         SUM(COALESCE(c.tool_calls, 0)) AS tool_calls,
         SUM(context_tokens) AS context_tokens, SUM(cached_tokens) AS cached_tokens,
         SUM(uncached_tokens) AS uncached_tokens,
         CASE WHEN MAX(obs_usage_absent(harness, 'cache_write_tokens')) THEN NULL
              ELSE SUM(cache_write_tokens) END AS cache_write_tokens,
         SUM(output_tokens) AS output_tokens,
         COUNT(DISTINCT harness || ':' || session_id) AS sessions,
         SUM(subagent) AS subagent_turns,
         SUM(subagent IS NULL) AS role_unknown_turns,
         1.0 * SUM(CASE WHEN subagent = 1 THEN output_tokens ELSE 0 END)
           / NULLIF(SUM(CASE WHEN subagent IN (0, 1) THEN output_tokens ELSE 0 END), 0) AS subagent_share
  FROM members m LEFT JOIN calls c USING (harness, response_id)
  GROUP BY root_id, scope, root_stage
), star_metrics AS (
  SELECT root_id, scope, '*' AS stage,
         COUNT(*) AS turns, SUM(basis = 'continuation') AS continuation_turns,
         SUM(COALESCE(c.tool_calls, 0)) AS tool_calls,
         SUM(context_tokens) AS context_tokens, SUM(cached_tokens) AS cached_tokens,
         SUM(uncached_tokens) AS uncached_tokens,
         CASE WHEN MAX(obs_usage_absent(harness, 'cache_write_tokens')) THEN NULL
              ELSE SUM(cache_write_tokens) END AS cache_write_tokens,
         SUM(output_tokens) AS output_tokens,
         COUNT(DISTINCT harness || ':' || session_id) AS sessions,
         SUM(subagent) AS subagent_turns,
         SUM(subagent IS NULL) AS role_unknown_turns,
         1.0 * SUM(CASE WHEN subagent = 1 THEN output_tokens ELSE 0 END)
           / NULLIF(SUM(CASE WHEN subagent IN (0, 1) THEN output_tokens ELSE 0 END), 0) AS subagent_share
  FROM members m LEFT JOIN calls c USING (harness, response_id)
  GROUP BY root_id, scope
), shared_metrics AS (
  SELECT root_id, scope, root_stage AS stage, COUNT(*) AS shared_turns,
         SUM(uncached_tokens) AS shared_uncached_tokens,
         SUM(output_tokens) AS shared_output_tokens
  FROM shared_members GROUP BY root_id, scope, root_stage
  UNION ALL
  SELECT root_id, scope, '*', COUNT(*), SUM(uncached_tokens), SUM(output_tokens)
  FROM shared_members GROUP BY root_id, scope
), interval_stats AS (
  SELECT task_id, state, COUNT(*) AS visits, SUM(back_edge) AS back_edges,
         SUM((COALESCE(close_ms, (SELECT now_ms FROM report_params)) - open_ms) / 3600000.0)
           AS wall_hours
  FROM intervals GROUP BY task_id, state
), scopes AS (
  SELECT s.task_id AS root_id, k.scope FROM selected s
  CROSS JOIN (SELECT 'own' AS scope UNION ALL SELECT 'tree') k
  WHERE k.scope = 'own'
     OR s.task_id IN (SELECT parent FROM task_records WHERE parent IS NOT NULL)
), row_keys AS (
  SELECT root_id, scope, '*' AS stage FROM scopes
  UNION
  SELECT s.root_id, s.scope, i.state FROM scopes s JOIN intervals i ON i.task_id = s.root_id
  UNION
  SELECT DISTINCT m.root_id, m.scope, 'unstaged' FROM members m
  WHERE m.root_stage = 'unstaged'
    AND EXISTS (SELECT 1 FROM intervals i WHERE i.task_id = m.root_id)
  UNION
  SELECT DISTINCT s.root_id, s.scope, 'unstaged' FROM shared_members s
  WHERE s.root_stage = 'unstaged'
    AND EXISTS (SELECT 1 FROM intervals i WHERE i.task_id = s.root_id)
), star_walls AS (
  SELECT m.root_id, m.scope,
         SUM((COALESCE(w.close_ms, (SELECT now_ms FROM report_params)) - w.open_ms)
             / 3600000.0) AS wall_hours
  FROM scope_members m JOIN task_windows w ON w.task_id = m.member_id
  GROUP BY m.root_id, m.scope
), metrics AS (
  SELECT * FROM star_metrics UNION ALL SELECT * FROM stage_metrics
)
SELECT t.task_id, t.project, t.status, k.scope, k.stage,
       CASE WHEN k.stage = '*' THEN 0 ELSE COALESCE(i.visits, 0) END AS visits,
       CASE WHEN k.stage = '*' THEN 0 ELSE COALESCE(i.back_edges, 0) END AS back_edges,
       COALESCE(m.sessions, 0) AS sessions, COALESCE(m.turns, 0) AS turns,
       COALESCE(m.continuation_turns, 0) AS continuation_turns,
       COALESCE(m.tool_calls, 0) AS tool_calls,
       COALESCE(m.context_tokens, 0) AS context_tokens,
       COALESCE(m.cached_tokens, 0) AS cached_tokens,
       COALESCE(m.uncached_tokens, 0) AS uncached_tokens,
       -- No turns is a measured 0; a turn whose harness records no cache writes is not.
       CASE WHEN m.turns IS NULL THEN 0 ELSE m.cache_write_tokens END AS cache_write_tokens,
       COALESCE(m.output_tokens, 0) AS output_tokens,
       COALESCE(sm.shared_turns, 0) AS shared_turns,
       COALESCE(sm.shared_uncached_tokens, 0) AS shared_uncached_tokens,
       COALESCE(sm.shared_output_tokens, 0) AS shared_output_tokens,
       COALESCE(m.subagent_turns, 0) AS subagent_turns,
       COALESCE(m.role_unknown_turns, 0) AS role_unknown_turns, m.subagent_share,
       CASE WHEN k.stage = '*' THEN COALESCE(w.wall_hours, 0)
            WHEN k.stage = 'unstaged' THEN 0 ELSE COALESCE(i.wall_hours, 0) END AS wall_hours
FROM row_keys k JOIN selected t ON t.task_id = k.root_id
LEFT JOIN metrics m ON m.root_id = k.root_id AND m.scope = k.scope AND m.stage = k.stage
LEFT JOIN shared_metrics sm ON sm.root_id = k.root_id AND sm.scope = k.scope AND sm.stage = k.stage
LEFT JOIN interval_stats i ON i.task_id = k.root_id AND i.state = k.stage
LEFT JOIN star_walls w ON w.root_id = k.root_id AND w.scope = k.scope
ORDER BY t.closed_ms DESC, t.task_id, k.scope,
         CASE k.stage WHEN '*' THEN 0 WHEN 'unstaged' THEN 1 WHEN 'scoped' THEN 2
              WHEN 'designed' THEN 3 WHEN 'planned' THEN 4 WHEN 'implementing' THEN 5
              WHEN 'verified' THEN 6 ELSE 7 END;
