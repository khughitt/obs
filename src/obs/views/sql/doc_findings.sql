-- Aged documentation-review findings (obs-a3a83d): findings a curate-docs pass recorded
-- views.apply.DOC_FINDINGS_DAYS days or more ago that are still unresolved, apart from whether
-- a later review ran
-- (work/join.py's doc_review events; lore's curate-docs skill §5 defines the notes). Two kinds
-- of row, told apart by `state`:
-- * one per review task and owner task the review task's notes point a finding at (its
--   resolution notes, its ruling notes for the decisions the human turned into tasks, and
--   for the pilot backfills its rubric v1 review notes) while that owner is not done or
--   dropped: `open`, or `not indexed` when the owner is absent from the index or gone from
--   its store, since its resolution cannot be seen. Its age runs from the first note naming
--   that owner. `findings` and `finding` are those of the latest review or resolution
--   note naming it, which lists its findings afresh, and of the rulings after that note,
--   each of which adds its own.
-- * `unfiled`: the review task's latest review note counts more unresolved findings than
--   the resolution notes after it name owners for (the skill writes one resolution item
--   per counted finding; that count leaves decisions out, so the ruling notes that later
--   settle them are left out of the filed count too). The shortfall is a count, not
--   identified findings, so a pass that skips some re-listed findings can show them here
--   and under their earlier owners. It ages from the first review note since the last
--   resolution note before the latest review, so a re-review does not restart the clock but
--   a resolution, partial or not, does. v1 notes are left out of the check and its age:
--   their counts are per finding, not per pointer, and the pilot recorded no resolution
--   notes.
-- The age threshold is views.apply.DOC_FINDINGS_DAYS (14, ops's doc-review overdue_days
-- default), read from report_params: a selected review not run in that long is overdue,
-- and a finding left that long is aging rather than being resolved. Everything is claimed:
-- notes and task records as the tasks CLI gives them.
CREATE TEMP VIEW doc_findings AS
WITH pointers AS (
  SELECT e.task_id AS review_task, e.note_index, e.at_ms, e.state,
         json_extract(f.value, '$.owner') AS owner, json_extract(f.value, '$.text') AS finding,
         f.key AS item
  FROM task_events e, json_each(e.detail, '$.findings') f
  WHERE e.kind = 'doc_review' AND e.state IN ('review', 'resolution', 'ruling')
),
owners AS (
  SELECT review_task, owner, MIN(at_ms) AS first_ms,
         COALESCE(MAX(CASE WHEN state != 'ruling' THEN note_index END), -1) AS listed
  FROM pointers GROUP BY review_task, owner
),
latest_review AS (
  SELECT e.task_id AS review_task, e.note_index, json_extract(e.detail, '$.unresolved') AS unresolved,
         (SELECT COALESCE(MAX(r.note_index), -1) FROM task_events r
          WHERE r.task_id = e.task_id AND r.kind = 'doc_review' AND r.state = 'resolution'
            AND r.note_index < e.note_index) AS resolved_before,
         (SELECT COUNT(*) FROM task_events r, json_each(r.detail, '$.findings')
          WHERE r.task_id = e.task_id AND r.kind = 'doc_review' AND r.state = 'resolution'
            AND r.note_index > e.note_index) AS filed
  FROM task_events e
  WHERE e.kind = 'doc_review' AND e.state = 'review'
    AND json_extract(e.detail, '$.rubric') != 'v1'
    AND e.note_index = (SELECT MAX(l.note_index) FROM task_events l
                        WHERE l.task_id = e.task_id AND l.kind = 'doc_review' AND l.state = 'review')
),
unfiled AS (
  SELECT l.review_task, l.unresolved - l.filed AS findings,
         (SELECT MIN(p.at_ms) FROM task_events p
          WHERE p.task_id = l.review_task AND p.kind = 'doc_review' AND p.state = 'review'
            AND json_extract(p.detail, '$.rubric') != 'v1'
            AND p.note_index > l.resolved_before AND p.note_index <= l.note_index) AS first_ms
  FROM latest_review l
),
rows AS (
  SELECT o.review_task, o.owner, CASE WHEN t.status IS NULL THEN 'not indexed' ELSE 'open' END AS state,
         t.status AS owner_status, t.title AS owner_title, o.first_ms,
         (SELECT COUNT(*) FROM pointers p WHERE p.review_task = o.review_task
            AND p.owner = o.owner AND p.note_index >= o.listed) AS findings,
         (SELECT group_concat(finding, '; ')
          FROM (SELECT p.finding FROM pointers p WHERE p.review_task = o.review_task
                  AND p.owner = o.owner AND p.note_index >= o.listed
                ORDER BY p.note_index, p.item)) AS finding
  FROM owners o
  LEFT JOIN task_records t ON t.task_id = o.owner AND t.missing_since_ms IS NULL
  WHERE t.status IS NULL OR t.status NOT IN ('done', 'dropped')
  UNION ALL
  SELECT review_task, NULL, 'unfiled', NULL, NULL, first_ms, findings,
         'counted by the review note; no resolution note names their owners'
  FROM unfiled WHERE findings > 0
)
SELECT r.review_task, v.project, r.owner, r.state, r.owner_status, r.owner_title,
       strftime('%Y-%m-%dT%H:%MZ', r.first_ms / 1000, 'unixepoch') AS first_recorded,
       ROUND((q.now_ms - r.first_ms) / 86400000.0, 1) AS days_unresolved, r.findings, r.finding
FROM rows r
JOIN task_records v ON v.task_id = r.review_task
CROSS JOIN report_params q
WHERE v.missing_since_ms IS NULL
  AND q.now_ms - r.first_ms >= q.doc_findings_days * 86400000
  AND (q.project IS NULL OR v.project = q.project)
ORDER BY r.first_ms, r.review_task, r.owner;
