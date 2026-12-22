# Spend signals: the published file and its consumer contract

Type: data model; document types 1. This describes `spend-signals.json` schema 1. Related:
[findings](findings.md) (the reader rules it follows) and [operations](operations.md).

The obs spend producer atomically rewrites `spend-signals.json` in obs's private state
directory, mode 0600, every cycle (spec C). Consumers read it without running obs. A failed
producer leaves the file visibly aging. Field names are obs's choice within spec C.

## The file

```json
{"schema": 1, "generated_at": 0, "status": "ok|partial", "stale_after_ms": 600000,
 "baseline": {"id": "...", "computed_at": 0,
   "harnesses": {"claude-code": {"state": "ok|insufficient|stale|missing", "threshold": 0, "trees": 0},
                 "codex": {"state": "...", "threshold": 0, "trees": 0}}},
 "credits": {".codex": {"balance": 0.0, "drawn_24h": 0.0, "weekly_used_percent": 0.0,
             "weekly_used_change_24h": 0.0, "sampled_at": 0,
             "coverage": "ok|unknown", "ambiguous": false}},
 "coverage": {"files_seen": 0, "files_unfinished": 0,
              "files_starved": [{"path": "<path>", "reason": "cancelled|over_budget|record_too_large", "root": "codex:<id>|null"}],
              "files_malformed": [{"path": "<path>", "root": "codex:<id>|null", "codex_home": ".codex|null", "lines": 0}],
              "files_unparsed": [{"path": "<path>", "root": "codex:<id>|null", "codex_home": ".codex|null", "error": "<type>: <message> at offset <n>"}],
              "trees_unfinished": ["codex:<id>"]},
 "trees": [{"root": "codex:<id>", "harness": "codex", "root_session": "<id>", "root_resolved": true,
            "episode": "codex:<id>@<first_crossed_at>", "metric": "tokens", "window_hours": 72,
            "info_window_hours": 24, "value": 0, "threshold": 0, "ratio": 0.0, "value_info": 0,
            "first_crossed_at": 0, "measured_at": 0, "observed_at": 0, "complete": true,
            "children": 0, "last_context_tokens": 0, "responses_last_hour": 0,
            "codex_home": ".codex|null", "credits_drawn_24h": 0.0}]}
```

Other files in the state directory: `spend-baseline.json`, `spend-state.json` and `spend.lock`.

Times are UTC milliseconds. The fields below are those the shape does not explain; the
[reader rules](#reader-rules) cover the rest.

| Field | Meaning |
| --- | --- |
| `baseline.id`, `baseline.computed_at` | The baseline file in use. Both are null when there is none. |
| `baseline.harnesses.*.state` | `ok`: usable. `insufficient`: too few trees to set a threshold. `stale`: older than the configured `baseline_max_age_days`. `missing`: no entry for the harness. |
| `baseline.harnesses.*.threshold` | The trip value in tokens. Null when `missing` or `insufficient`; a `stale` entry keeps the value it had. |
| `baseline.harnesses.*.trees` | Trees the baseline was computed from; null when `missing`. |
| `credits` | One entry per Codex home with a credit sample in the last 25 hours, so it can be empty. |
| `credits.*.balance` | The lowest balance at the latest moment with a balance sample, which can be before `sampled_at`; null without balance samples. |
| `credits.*.drawn_24h` | Credits drawn in 24 hours; null without a balance sample in the hour before that window, such as after a quiet day. |
| `credits.*.weekly_used_percent` | Share of the weekly allowance used; null without weekly samples. |
| `credits.*.sampled_at` | Time of the latest sample. |
| `credits.*.coverage` | `unknown` exactly when `drawn_24h` is null, otherwise `ok`. |
| `coverage.files_seen` | Files discovery listed this cycle. |
| `coverage.files_unfinished` | Listed files not read to their end this cycle, never-read ones included. |
| `coverage.trees_unfinished` | Sorted roots of the trees whose measurement is not complete. |
| `trees[].metric` | Always `tokens`. |
| `trees[].ratio` | `value` divided by `threshold`. |
| `trees[].children` | Distinct sessions in the tree other than the root. |
| `trees[].observed_at` | Null while one of the tree's files has never been read. |
| `trees[].credits_drawn_24h` | The `drawn_24h` of the tree's `codex_home` as of `measured_at`: the whole home's draw, not the tree's. Null when `codex_home` is null, the home had no `credits` entry or its `drawn_24h` was null. An entry not measured this cycle keeps its last value. |

obs's own reader adds a `stale` flag to the file and to each entry in `trees`. For a missing or unreadable file it returns the
same keys with `baseline` and `coverage` null, `credits` empty and `trees` empty.

## Live reader budget

The producer discovers Claude Code and Codex files modified in the last 72 hours in one
decoder call. It reads admitted Codex slices through the same pinned decoder as the
index. The live Codex reader resumes at its checkpoint under the declared store root.
It assumes the file grows by appending. A changed identity or detectable truncation
starts a fresh read. A rewrite inside a same-inode prefix can go undetected by live
spend. The ordinary index still verifies the prefix. Replay requests historical
credit samples through the decoder's meters profile.

The default `codex_s_per_mb` is 0.155 seconds per MiB before the admission factor of
2. Payload mix and decoder startup affect individual reads.

## Reader rules

- The producer publishes `status` `ok` or `partial` only. A cycle that fails before publishing
  writes nothing, so the file ages to stale. `error` appears only in the view obs's own reader
  (`signals.read_view`) builds when the file is missing (`diagnostics` kind `no_view`) or
  unreadable (`unreadable_view`; an unknown schema or shape is also `unreadable_view`), with
  `generated_at` null and `stale` true.
- A missing or unreadable file, or one of an unknown schema, is reported as such, never read
  as all clear (spec anti-goal).
- Only a harness whose `baseline.harnesses.<harness>.state` is `ok` is evaluated. For a harness
  in any other state (`insufficient`, `stale`, `missing`), an empty `trees` list says nothing
  about its spend: `status: ok` with no trees is an all-clear only for the harnesses whose
  baseline is `ok`.
- `trees` lists only open episodes (spec C).
- Entries in a `partial` file are real findings; only absences there are inconclusive (spec C).
- Staleness (spec C): a file whose `generated_at` is older than 10 minutes (`stale_after_ms`,
  5 cycles) is stale, and so is an entry whose `measured_at` is older than that. A consumer
  reports both as stale and opens no new pause from them. A missing file or an unknown
  schema is likewise never a pause (spec E).
- `harness` uses obs names (`claude-code`, `codex`), the same ids turn-pause uses.
- `root_session` is the native root session id.
- `measured_at` is when the producer last evaluated the tree, with expiry applied at that
  time. `value` is then a true lower bound of the tree's trailing `window_hours` (72 h) spend
  at `measured_at`: every counted response is a real observation inside the window, and unread
  bytes can only add to it.
- Only `value` against `threshold` trips: the trailing 72 h sum over the baseline's metric.
  `value_info` is the trailing `info_window_hours` (24 h) sum, published as context only. The
  threshold is the harness's K (5 for Claude Code, 3.5 for Codex) times the p99 of the 72 h
  peaks; `spend-baseline.json`'s harness entry carries `k`, `p99` and `p99_info`.
- `last_context_tokens` is the context tokens of the root session's latest counted response
  (0 when it has none), and `responses_last_hour` the root session's counted responses in the
  last hour. Both count only responses owned from files of the root session itself, not its
  children's, and are diagnostics that never change `value`.
- `observed_at` is the oldest time any of the tree's files was last successfully read. It is
  a diagnostic only.
- `complete` says every file of the tree reached EOF in that evaluation, and no file of its
  harness that has not yet named a session was left unfinished (such a file may belong to any
  tree of its harness). Only a complete measurement closes an episode. An episode whose
  tree is no longer measured closes once its last measurement is `window_hours` old, and a
  seeded one once it was opened that long ago, but neither while such an unattributed file
  of its harness is unfinished. Two coverage lists (three conditions) hold their harness's
  episodes open this way while a file that has named no session is listed in them, and each
  alerts: `files_unparsed` (the parser stopped on it) and `files_starved` (`cancelled` or
  `over_budget` after `starve_cycles` reads, or `record_too_large`, whose next record no
  cycle could admit). Holding the episodes
  open is the conservative side: an episode closes late, never early.
- `coverage.files_starved` lists a file whose next record no cycle could admit
  (`record_too_large`), or one with `starve_cycles` (3) reads, and no progress between them,
  that the decoder's deadline cancelled (`cancelled`) or that did not fit even all a cycle
  had left for reads after discovery (`over_budget`, for both harnesses: a Codex read's first
  slice counts when its cost exceeds that allowance). A read skipped only because earlier
  reads used the cycle's budget neither counts nor resets the streak. `root` is null while the file
  has named no session. Each starved file is alerted once while it stays starved.
- `coverage.files_malformed` lists a Codex file holding `token_count` lines whose
  `rate_limits` has a shape the producer does not read (`lines` counts them). Each such line
  loses only its credit sample, so the file's tokens still count and its tree's `complete` is
  unaffected, but the `credits` of its `codex_home` may miss those samples. Each home with
  listed files is alerted once while any stay listed.
- `coverage.files_unparsed` lists a Codex file whose last read the parser stopped on a record
  it cannot read (a record that is not a JSON object, a timestamp that is not ISO 8601, a
  payload or nested field of the wrong shape). `error` names the exception (its message
  capped at 200 characters) and the offset of the slice it stopped in. That read is discarded
  whole: the file keeps its previous offset and contributions, and the next cycle retries from
  there. A listed file has not reached
  EOF, so its tree is incomplete and in `trees_unfinished`, and `status` is `partial`;
  `root` is null while the file has named no session, and such a file holds every tree of its
  harness open, as an unfinished unattributed file does. The file stays listed, through
  cycles that skip it, until a read progresses with no error. Each home with listed files is
  alerted once while any stay listed. The index is unchanged: `obs index` still stops on
  such a record.
- `codex_home` is `.codex` or `.codex-work`, the home directory in the file's path, and null
  for a Codex store outside both (an `OBS_CODEX_SESSIONS` override) and for Claude Code
  trees. Malformed or unparsed files with a null home are alerted together as
  `<unnamed Codex store>`; their samples feed no `credits` entry.
- `credits.*.drawn_24h` is the fall of the lowest balance observed over 24 h; it can
  overstate by a draw inside a snapshot lag (minutes) and understate by a top-up inside the
  window; a top-up inside the 25 h sample span hides an equal draw, so the undercount is
  bounded by the top-up's amount. A drop that a lagging snapshot shows twice counts once.
- `credits.*.weekly_used_change_24h` is the latest merged weekly point's `hi` minus the `hi` of
  the last merged point before `now - 24 h`, over the 25 h retained sample span: it is null
  without a weekly sample before `now - 24 h` (in that retained hour before the window), and
  `0.0` when the latest weekly sample is older than 24 h (`sampled_at` dates the latest
  sample). A negative value means the weekly allowance reset inside the window; it is published
  as is, never clamped.
- `credits.*.ambiguous: true` means same-time samples conflicted at a point the entry uses: any
  balance point before `now - 24 h` or inside the window, or the weekly points the change
  subtracts (the latest and the last before `now - 24 h`; the latest alone when none precedes).
- An entry with `root_resolved: false` names the top-most known ancestor, not a confirmed
  controller. A consumer must not treat it as that controller's root. The alert still names
  it.
- `episode` is opaque and stable: a key, never parsed for its root or time. An episode opened
  under an unresolved root moves when that root's session later resolves to another measured
  root R: its entry is published under `root` R, with R's `root_session` and `root_resolved`,
  while its `episode` id (which still names the old root) and `first_crossed_at` stay, and no
  second alert is sent. Of several episodes moving to one R, the earliest crossing moves and
  the others close; an episode moving to an R that already has an open episode closes and R's
  stands. The producer's history records every moved or closed one under R, so the baseline
  excludes R's tree.
- An unsent episode alert is dropped when its episode closes (or its record is gone). The cycle
  output lists the dropped keys, sorted, as `alerts_dropped`, and `obs spend watch` carries it in
  its payload and `--pretty` line. A seeded history episode whose root is open under another
  id is closed as a duplicate.

## Cycle limits

- Discovery runs inside the cycle's deadline, which starts before it, and its time comes out
  of what reads may use. The deadline does not interrupt it. A hung discovery is bounded by
  the unit's `TimeoutStartSec` (90 s). A discovery that overruns leaves no time for reads, so
  the cycle publishes `partial`.
- A cycle needs a readable index of the current schema whenever it resolves a session it has
  not cached (including the root session of an open episode with `root_resolved: false`,
  resolved every cycle until it resolves or closes), and whenever it queues a new episode
  alert (to read the session's cwd or project). A missing, unreadable or old-schema index
  fails the cycle: nothing is published and the file ages to stale, until the next `obs index`
  run (hourly) restores it. (Alert placement alone treats a missing index as no place; an
  old-schema one still fails.)

## Protected state

The spend files (`spend-signals.json`, `spend-baseline.json`, `spend-state.json`,
`spend.lock`) are protected state (spec E): turn-pause treats them as protected paths so no
agent write can suppress or acknowledge an episode. Validated reads stay allowed.
`obs index` backups copy the two published files.
