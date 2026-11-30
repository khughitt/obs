-- Every owned event falls on its own local day, including headless and child work.
WITH events AS (
  SELECT obs_day(u.at_ms) AS day, o.harness,
         u.uncached_tokens + u.output_tokens AS tokens, 0 AS calls, 0 AS errors
  FROM response_owner o JOIN turns_unique u
    ON u.harness=o.harness AND u.response_id=o.response_id
  WHERE o.in_window=1
  UNION ALL
  SELECT obs_day(u.at_ms), o.harness, 0, 1, u.is_error
  FROM call_owner o JOIN tool_calls_unique u
    ON u.harness=o.harness AND u.call_id=o.call_id
)
SELECT day, harness, SUM(tokens) AS tokens, SUM(calls) AS calls, SUM(errors) AS errors
FROM events WHERE day >= ? GROUP BY day, harness ORDER BY day, harness;
