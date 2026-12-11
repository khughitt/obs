# Dashboard health build profile

Owner: obs-4f054a. Fixed-input per-step profile of the snapshot build, health tables included.

## Input and method

- Code: obs revision 1a4e10041124 (`scripts/snapshot_bench.py` extended to time the health producers; `HEAD` of branch `feat/obs-4f054a-health-profile`).
- Input: SQLite backup of the live index taken 2026-12-10 19:41 UTC on the benchmark host, 8,672,931,840 bytes, schema as read by that revision; published `drift.json` copy beside it. The live file was never opened for writing.
- Clock and zone: now_ms 1796949658463 (2026-12-10), zone US/Eastern, 30-day window 2026-11-11 to 2026-12-10, 62-day health owner window. Python 3.14.10, SQLite 3.55.0, 32 CPUs, process pinned to core 31.
- External Git heads read by markers and commits (2026-12-10 19:40): band 14e2dcfc, flows 95af8930, hq db8208a6, lore a0a10297, ops ad8b4738, tasks d21874c3, dots 549487b1.
- Run: `snapshot_bench.py HEAD --copy-to COPY --runs 1 --cold 0`: one warm, one profile, one plans run, fresh process each. No paid or live operation.
- Host load before runs: 10.97, 11.25 and 9.26 (1-minute). Worker CPU share 0.956, 0.951, 0.950, all above the 0.75 contention cutoff, so the timing is unflagged. One round only: single-sample, no variance estimate.
- Verdict: accepted. All three runs produced identical table hashes (7b937723...), no failed section, statement cursors at most 778 of the 900 ceiling.

## Elapsed time

| Run | Snapshot (s) |
|---|---:|
| warm (unprofiled) | 411.2 |
| profile (instrumented) | 423.0 |
| plans (every statement explained) | 415.3 |

Instrumentation adds about 12 s (2.9%) in the profile run; step times below come from that run. The earlier validation's 331 s full CLI build is not comparable: it timed a different tree, index size and clock and included page writing.

## Per-step profile (exclusive seconds, profile run)

| Step | Seconds | Share of 423.0 |
|---|---:|---:|
| cost_rows | 129.3 | 30.6% |
| other (not listed in the benchmark's step list) | 101.5 | 24.0% |
| outcome_tables | 35.0 | 8.3% |
| freeze_turn_owners | 32.3 | 7.6% |
| prepare (ordinary and task-tree windows, 2 calls) | 30.2 | 7.1% |
| **prepare:health (62-day owners)** | 28.5 | 6.7% |
| **health_sessions** | 17.8 | 4.2% |
| **health_daily** | 14.0 | 3.3% |
| facts:tools | 9.2 | 2.2% |
| coverage | 5.9 | 1.4% |
| task_diagnostics | 4.5 | 1.1% |
| **health_markers** | 3.7 | 0.9% |
| **health_commits** | 3.3 | 0.8% |
| **health_hooks** | 0.4 | 0.1% |
| remaining steps | about 7.3 | 1.7% |

## Health attribution

`health_tables` in total took 67.9 s (16.0% of the profile run); it contains the bold rows above with under 0.1 s of setup left over.

| Part | Seconds | Share of health |
|---|---:|---:|
| owner preparation (`prepare:health`) | 28.5 | 42% |
| `health_sessions`: SQL | 17.6 | 26% |
| `health_sessions`: Python folding | 0.2 | 0.3% |
| `health_daily`: SQL | 14.0 | 21% |
| markers (context events, Git) | 3.7 | 5% |
| commits (Git) | 3.3 | 5% |
| hooks SQL | 0.4 | 1% |

Session folding and the change-context Git work are not material. About 91% of health time is the 62-day owner build plus two SQL views. The profile, output sizes and failed sections: no section failed; the snapshot-size cap was not exercised by this run (the bench times computation, not the page write).

The health view therefore accounts for about 68 s of a 411 s build here, consistent in size with the earlier +90 s observation. The larger cost is elsewhere: `cost_rows` plus the 101.5 s outside every listed step. This note says nothing about those beyond their size; `other` includes `apply_views` and the trend-table stage, which the benchmark does not yet time separately.

## Recommended next action

Not a change to the health view. The smallest evidence-backed step is to extend the step list to the unattributed 101.5 s (apply_views, usage_trend_tables, calendar setup) and re-profile, since that block is larger than all of health. Within health, the only candidate worth scoping is reusing owner preparation across the ordinary and 62-day windows (28.5 s, 6.7% of the build), which overlaps obs-fd1d55's incremental design and needs its own task. Health SQL (31.6 s together) should be examined with the plans run's statement data only after that. Any follow-up must preserve every health and raw output and the 16 MiB cap; no numeric speed target is proposed.

The step list was extended by obs-9968cb; its re-profile, which attributes the block, is the
dashboard build attribution note of 2026-12-11 in the records directory.

## Limits

One sample per run kind; load on the host averaged 9 to 11 throughout. External Git heads and the clock were fixed only by recording them (markers and commits read live checkouts). Raw result: attached `snapshot-bench-pilot.json` (per-statement plans omitted for size).
