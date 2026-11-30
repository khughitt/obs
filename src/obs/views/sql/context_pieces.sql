-- Shared composition CTEs expand here without adding a nested view to context.
CREATE TEMP VIEW context_pieces AS
-- @context_parts
SELECT r.file_id,r.harness,r.session_id,r.project,r.model,r.context_tokens,r.ratio_rank,r.ratio,
       p.piece,p.kind,p.bytes,p.estimated,t.attributed,t.unattributed
FROM rated r JOIN pieces p ON p.file_id=r.file_id AND p.session_id=r.session_id
JOIN session_totals t ON t.file_id=r.file_id AND t.session_id=r.session_id;
