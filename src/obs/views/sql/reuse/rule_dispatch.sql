-- Dispatch (spec §5.3): a subagent whose canonical dispatch row is new, gone or different
-- reaches that subagent session.
SELECT DISTINCT harness, child_session FROM temp.reuse_changed_dispatch
