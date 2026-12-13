-- reuse.dispatch from the index: each child session's dispatch rows in its lowest file, the
-- copy staged/turn_owners.sql's owner_dispatch reads.
SELECT DISTINCT d.harness, d.child_session, d.task_ids FROM main.dispatch_prompts d
WHERE d.file_id = (SELECT MIN(u.file_id) FROM main.dispatch_prompts u
                   WHERE u.harness = d.harness AND u.child_session = d.child_session)
