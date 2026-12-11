# Dashboard build attribution

Owner: obs-9968cb. Fixed-input profile of the whole snapshot build after the benchmark learned to time
every stage. It attributes the 101.5 s that [the health profile](dashboard-health-build-profile.md)
left outside every step.

## Input and method

- Code: obs revision ab19bd138d0f (`scripts/snapshot_bench.py` timing `usage_trend_tables`, the
  task-record producers and `apply_views`, with a step inside another keyed by its caller and taken
  out of the caller's seconds).
- Input: SQLite backup of the live index taken 2026-12-11 09:06 UTC on the benchmark host,
  8,683,933,696 bytes, sha256 f28f6f9e…673dd, with the published `drift.json` beside it. The live
  file was never opened for writing.
- Clock and zone: now_ms 1796980283647 (2026-12-11), zone US/Eastern, 30-day window 2026-11-12 to
  2026-12-11. Python 3.14.10, SQLite 3.55.0, 32 CPUs, process pinned to core 31.
- Run: `snapshot_bench.py HEAD --index-copy COPY --now-ms 1796980283647 --runs 1 --cold 0`: one
  warm, one profile and one plans run, a fresh process each. No paid or live operation.
- Host load before the runs: 2.90, 4.28 and 1.99 (1-minute). Worker CPU share 0.990, 0.991 and
  0.935, all above the 0.75 contention cutoff. One round only: single samples, no variance estimate.
- External Git heads, read after the runs (2026-12-11 09:30 UTC): band 14e2dcfc, flows 63065064
  (committed during the profile run), hq db8208a6, lore a0a10297, ops 1a2fe47a, tasks d21874c3,
  dotfiles 549487b1.
- Verdict: accepted. All three runs produced identical table hashes (8087f562…), no failed
  section, statement cursors at most 778 of the 900 ceiling.

## Elapsed time

| Run | Snapshot (s) |
|---|---:|
| warm (unprofiled) | 341.4 |
| profile (instrumented) | 329.6 |
| plans (every statement explained) | 348.2 |

The profile run was faster than the warm run, so the timers' own cost is below the run-to-run
difference here. The health profile's 411 s came from another day's index, clock and a host load of
9 to 11; the two totals are not a before and after.

## Per-step profile (exclusive seconds, profile run)

| Step | Seconds | Share of 329.6 |
|---|---:|---:|
| cost_rows | 104.5 | 31.7% |
| usage_trend_tables | 73.0 | 22.1% |
| freeze_turn_owners | 28.8 | 8.7% |
| outcome_tables | 25.4 | 7.7% |
| prepare:health (62-day owners) | 21.9 | 6.7% |
| health_sessions | 13.2 | 4.0% |
| prepare:usage_trend_tables (trend cohort owners) | 12.4 | 3.7% |
| prepare (dashboard window owners) | 12.1 | 3.7% |
| health_daily | 11.3 | 3.4% |
| facts:tools | 6.9 | 2.1% |
| coverage | 4.5 | 1.4% |
| task_diagnostics | 3.8 | 1.1% |
| health_markers, health_commits | 5.4 | 1.6% |
| remaining 19 steps | 6.4 | 1.9% |
| other (no step) | 0.0 | 0.0% |

Every `apply_views` call (five, in the snapshot itself, `cost_rows`, `usage_trend_tables` and
`thaw_turn_owners`) took under 0.05 s together: applying the view definitions is not a cost. The
four task-record producers (`recurrences`, `revisits`, `doc_findings`, `long_doing`) took 0.2 s.

## Where the unattributed time was

The trend stage: `usage_trend_tables` and the owner preparation it runs take 85.4 s, 26% of the
build. Inside it (nested timings and the plans run's statements):

| Part | Seconds |
|---|---:|
| cohort load (`usage_trend_collect`), in total | 61.1 |
| of which owner preparation for the cohort's window | 12.4 |
| of which `SELECT MIN(at_ms)` over the members' turns, tool calls and skill calls | 20.6 |
| of which context pieces joined to their holders | 12.2 |
| of which owned responses of the members | 4.8 |
| of which calibration samples | 2.1 |
| per-selection normalization (`usage_trend_summarize`, 385 calls) | 23.0 |
| writing the six tables' rows | about 1.3 |

The single `MIN(at_ms)` statement runs 1.26 billion virtual-machine steps to return one number.

## The other large steps, from the plans run

- `cost_rows` is one statement, `SELECT * FROM cost`: 103.8 s.
- `freeze_turn_owners`: 28.7 s in 27 statements; `owner_top` 14.5 s and `turn_owners_frozen` 5.7 s.
- Owner preparation runs three times (dashboard window, 62-day health, trend cohort): 46.4 s in
  the profile. Its `call_owner` builds take 12.2, 6.9 and 6.8 s and `response_owner` 9.7, 4.4
  and 3.8 s in the plans run.
- `outcome_tables`: 25.4 s, of which its 11 statements take 0.7 s. The rest is Python in the
  outcome report.
- Health SQL: `health_sessions` 13.1 s and `health_daily` 11.3 s, one statement each.

## Recommended next action

Reductions that leave every table identical, largest first by expected return for effort:

1. The trend cohort's `MIN(at_ms)` statement (20.6 s for one value): a join-order or index
   question on one statement.
2. `outcome_tables`' Python (about 24.7 s outside SQL) and the 385 `summarize` calls (23.0 s):
   profile the Python before choosing.
3. `cost_rows` (104.5 s): the largest step, one deep view at 778 of 900 cursors, so the most
   return and the most care; obs-78a24e already records its bottleneck trace for the report path.
4. One owner preparation serving more than one window (46.4 s across three): the reuse the health
   profile named, overlapping obs-1407ad's persistent-reuse question.

Each needs identical table hashes on a fixed copy before its saving counts. No numeric target is
set here.

## Limits

One sample per run kind. The clock and index differ from the health profile's, so totals are not
comparable across the two notes. Markers and commits read live checkouts; their heads were recorded
after the runs, not pinned. Raw result: attached `snapshot-bench-attribution.json` on obs-9968cb
(per-statement plans and bytecode omitted for size).
