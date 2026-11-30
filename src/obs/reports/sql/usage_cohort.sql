-- Rank all live physical holders; rank 1 supplies canonical session attributes.
-- Source expiry does not remove indexed historical evidence.
WITH ranked AS (
  SELECT s.*, ROW_NUMBER() OVER (
    PARTITION BY harness,session_id ORDER BY start_ms IS NULL,start_ms,file_id) AS holder_rank
  FROM sessions s WHERE superseded_by IS NULL
)
SELECT r.*,f.usage_source FROM ranked r JOIN files f USING(file_id)
;
