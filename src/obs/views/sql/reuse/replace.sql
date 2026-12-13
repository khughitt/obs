-- The warm build's update of the store (spec §5.5 step 8), inside the build's transaction:
-- the dirty sessions' owner rows give way to their recomputed rows, and the changed files'
-- session ids to the current ones (changed_bookkeeping.sql updated their calls without a local
-- turn and the pairs before the rules ran). views.reuse then replaces every other stored input
-- whole.
DELETE FROM reuse.turn_owner_rows
WHERE (harness, session_id) IN (SELECT harness, session_id FROM temp.reuse_dirty);
INSERT INTO reuse.turn_owner_rows SELECT * FROM temp.turn_owners_frozen;
DELETE FROM reuse.file_sessions
WHERE file_id IN (SELECT file_id FROM temp.reuse_changed_files);
INSERT INTO reuse.file_sessions (file_id, harness, session_id)
SELECT file_id, harness, session_id FROM temp.reuse_changed_file_sessions;
