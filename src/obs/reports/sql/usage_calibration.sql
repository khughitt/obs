-- Preserve calibration's distinct-response samples and the holders which admit
-- each sample to a project/harness/end-time window. No native payload fields.
SELECT DISTINCT u.harness,u.response_id,u.model,u.output_text_bytes,
       u.output_tokens-u.thinking_tokens AS text_tokens,s.project,s.end_ms
FROM sessions s JOIN turns t ON t.file_id=s.file_id AND t.session_id=s.session_id
JOIN turns_unique u ON u.harness=t.harness AND u.response_id=t.response_id
WHERE s.superseded_by IS NULL AND s.subagent=0 AND s.end_ms>=?
  AND u.at_ms<=? AND u.output_text_bytes>0 AND u.output_tokens>u.thinking_tokens
  AND NOT obs_usage_absent(s.harness,'thinking_tokens');
