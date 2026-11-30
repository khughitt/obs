-- The owned responses of turn_owners, one row each: every reader of task_turns keeps
-- meaning "owned". Shared responses are in turn_owners only.
CREATE TEMP VIEW task_turns AS
SELECT task_id, harness, response_id, file_id, session_id, at_ms, model, effort,
       context_tokens, cached_tokens, cache_write_tokens, uncached_tokens,
       output_tokens, thinking_tokens, subagent, window_session_key,
       window_open_ms, window_close_ms, window_open_note, window_close_note,
       basis, stage, stage_open_ms, stage_close_ms, ownership
FROM turn_owners WHERE sharers = 1;
