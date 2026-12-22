# Findings: the published view and its consumer contract

Type: data model; document types 1. This describes the published findings schema 1,
including live episodes and schema-1 drift entries. Related: [evidence](evidence.md),
[reconciliation](operations.md) and [drift](drift.md).

`obs reconcile` atomically publishes findings.json in private obs state. `obs findings
--json` only reads it. Consumers read that view without invoking its publisher. Timer
cadence and delivery belong to the deployment, separate from this data contract.

## The view

```json
{"schema": 1, "generated_at": 1789753202475, "complete": true,
 "findings": [], "resolved": [], "diagnostics": [], "coverage": {}}
```

- `generated_at` is the reconciler's UTC epoch-millisecond clock at the run that wrote the
  file. A consumer treats a view older than **120 seconds** as stale and says so; it
  never clears or invents findings from a stale view. `findings` adds `stale: true` and a
  `stale` diagnostic with `age_ms`, and exits 1, when it reads one; a missing or
  undecodable JSON view is reported the same way, exit 1 included, with a
  `no_view` / `unreadable_view` diagnostic and no findings. Any other read failure (an
  `OSError` such as a permission error, or a view without an integer `generated_at`)
  prints a `findings_failed` error instead of a view, and also exits 1.
- `complete: false` means the run published a partial result: the run budget expired
  (`deadline_exceeded`, with the count of unprocessed candidates), the event log has a
  trailing partial line (`partial_event`) or more than one run's budget of new data
  (`event_backlog`), or a new stall could not be rechecked before the budget ran out
  (`recheck_skipped`). Findings in a partial view are real; absences are not conclusive.
- A run that fails outright leaves the previous file untouched and exits 1, so the
  consumer sees the old `generated_at` age past the freshness bound rather than an empty
  view.
- `findings` are the current episodes. `resolved` holds live episodes resolved within
  the last 10 minutes, plus the drift resolutions drift.json publishes, which stay on
  display for 24 hours under drift's own rule (see [drift findings](#drift-findings)).
  Both are sorted by `first_seen` then `id`.
- `coverage` reports `cold_start` (no prior state), `registry` (whether relay had a
  snapshot), `generation_resets`, `candidates`, `coverage_lost_sessions`, and the
  per-harness `provenance` rows described below.

## Episodes

Every entry in `findings` and `resolved` is one episode:

```json
{"id": "stable-episode-id", "task_id": "demo-000001", "session_key": "codex:session-a",
 "kind": "stalled", "wait": null, "evidence_class": "inferred", "owner": "agent",
 "next_action": null, "first_seen": 2000, "last_seen": 3000, "resolved_at": null,
 "evidence": ["claims:...:claims.demo-000001", "relay:codex:session-a", "events:512"],
 "origin": "events:512", "host": "host-a", "worktree": "/checkout",
 "corroboration": {"status": "unknown", "last_activity": null, "complete": null, "source": null}}
```

- `id` is stable across runs: it hashes the task, session key, kind and the originating
  transition (`origin`: the captured stop event, the park entry, the wait and its start
  time), never the latest heartbeat. Stalls and waits continue only for the same
  transition. A second stop after a resume or a user park during a harness wait
  starts a new episode and resolves the old one. A stop already
  overtaken by a resume never anchors a later episode, a resolved episode is never
  reopened under its old id, and a historical stop is attributed to a task only when the
  task's record shows the stopping session owned unparked work at that time. **One alert per episode**: a consumer keys its notification on
  `id`, updates it while `last_seen` advances, and clears it when the episode appears in
  `resolved` or disappears from a fresh complete view.
- `first_seen` records when the condition began. `last_seen` marks the latest
  observation and `resolved_at` the resolution. For a reconstructed stop,
  `last_seen` and `resolved_at` both record the resume time.
- `session_key` is `harness:id` (`claude-code`, `codex`, `opencode`, `agy`, `pi`)
  or `null` if the join failed.
- `owner` and `next_action` are the next owner and action, or explicit `null`. obs never
  invents review ownership: a declared park carries the park's `next_step`; a harness wait
  names the harness state to answer; a stall has no known next action.
- `evidence` lists source references into private records (claim store entries, task
  notes, `events:<byte offset>`, relay rows, transcript windows). Transcript content never
  enters the view.

### Kinds

| kind | wait | evidence_class | owner | meaning |
| --- | --- | --- | --- | --- |
| `stalled` | `null` | `inferred` | `agent` | Outstanding agent-owned work whose execution stopped: turn ended, idle, error, confirmed process death, or a row removed after a captured session end or reap. A park-before-stopping violation. |
| `user-wait` | `declared` | `observed` | `user` | A current park waiting on the user. Published immediately; not a violation. |
| `user-wait` | `harness` | `observed` | `user` | The harness itself is waiting for input or approval. Published only after the wait has persisted **60 seconds**; repeated wait events do not restart it. Not a violation. |
| `unknown` | `null` | `inferred` | `null` | An evidence gap: unresolved identity, a row absent without terminal evidence, a coverage loss, a task record that could not be read or rechecked, or a transcript that contradicts the stop. |
| `drift` | absent | `inferred` | `null` | A step in an observed metric; see the drift reference. A notice about the measurements, never an alert about an agent. |

**Wait versus violation:** only `stalled` is a violation. Both `user-wait` forms are
declared or harness-visible waits and should be presented as waiting on the person, not
as an alert about the agent. `unknown` is a coverage statement, not a verdict.

Reserved for a later child-evidence slice, without implementation here:
`lost-child` (a parked child wait whose child produced no result) and
`missing-dispatch` (a claimed dispatch that never started). Consumers must tolerate
unknown kinds by ignoring them.

### Corroboration

When time permits, obs checks a current stall against the indexed transcript's
last 256 KiB, skipping a partial first line (`complete: false` if truncated).
`corroboration.status` is `unknown` without timed activity or a stop time.
Activity over five seconds after the stop gives `contradicted` and changes the
finding to `unknown`. Otherwise the status is `corroborated`. Run `obs index` to
map transcripts. The timer never discovers them.

## Drift findings

`reconcile` reads drift.json, written by `obs drift`, on every run and merges its
`episodes` into `findings` and its `resolved` into `resolved`, unchanged:

```json
{"id": "…", "kind": "drift", "evidence_class": "inferred", "owner": null,
 "next_action": null, "first_seen": 1788566400000, "last_seen": 1789760000000,
 "resolved_at": null, "resolution": null, "resolved_day": null, "superseded_by": null,
 "derived_id": "…", "reopens": null,
 "series": {"name": "sessions.questions/human_turns", "category": null, "harness": "codex",
            "model": null},
 "detector": "zero-collapse", "direction": "down", "cause": "observed",
 "first_day": "2026-09-05", "detected_day": "2026-09-05",
 "observed": {"day": "2026-09-05", "value": 0.0, "numerator": 0, "denominator": 106,
              "inputs": {"applied:text_block/input:text": 1.0,
                         "applied:tool_call/input:name": 1.0}},
 "baseline": {"from": "2026-08-08", "to": "2026-09-04", "days": 28, "min": 0.08, "max": 0.31},
 "possible_explanations": [{"kind": "harness_version", "day": "2026-09-05",
                            "text": "codex 0.153.2 → 0.153.4"}],
 "explanations_complete": true,
 "evidence": ["index:sessions.questions/human_turns:codex:2026-09-05"]}
```

`series.category` is the categorical value (`"high"`, `"(other)"`, `"(unrecognized)"`, …)
for a categorical family and `null` for a non-categorical one; `evidence`'s
`index:` entry qualifies it the same way, as `name[category]`, when it is not null. A
finding on a pooled `"(other)"` cell also carries `members`, the frozen list of
categories currently folded into it, e.g. `"members": ["low", "medium-low"]` — present
only while that cell is a pool, absent otherwise.

`series` names the family, optional category, harness and nullable model. `detector` is
baseline, zero-collapse or expectation; direction is up/down for value movement or
loss/gain for coverage. `cause` classifies observed movement or its input/kind/
source-field context; `kind_loss` means that no records of the kind are written, and
`kind_share_fall`, with direction down, that its share fell without that ([causes and
limits](drift.md#causes-and-publication)). `first_day` is the triggering UTC day;
`detected_day` is when the detector confirmed it. `observed` holds that trigger value
and counts, with optional watched-input coverage; `baseline` carries the range and
optional window and sample count. Coverage findings can add `unrecognized` or
`input_held`; context explanations are descriptive records, not causal proof.

`derived_id` is a SHA-256 over the series (name, category, harness and model), detector
and `first_day`, so it is the same for the same episode on every run, reopened or not. The first time an episode is published its `id` equals its `derived_id`; each
reopening gets a fresh `id`.

`resolution` is null while the finding is open, with `resolved_at` and `resolved_day`
null too. `resolved_at` is when the resolution was published. The other values are:

| `resolution` | Meaning | `resolved_day` | `superseded_by` |
| --- | --- | --- | --- |
| `recovered` | The series had two evaluable days in a row back in range. For `zero-collapse`, any nonzero day counts as in range. | The second of those days. | null |
| `acknowledged` | A configured break accounts for the change. | The break's day, or the detection day when the break came before the change was confirmed. | null |
| `revised` | The evaluation no longer yields this episode, because the indexed evidence or the drift configuration changed. | null | The `id` of an open episode with the same series and detector, or null when there is none. |

`first_seen` is the start of `first_day`; `evidence_class` is `inferred` (the values are
observed, that they form a shift is the detector's inference); `owner` and `next_action`
are always `null` — obs never assigns the decision. `id` is the published id: a
**published id is never reopened**. A reopened episode (a late file undoes a recovery
after it was published resolved) is published under a fresh id, with `reopens` naming
the id it reopens; the earlier resolved entry is left untouched under its own id.
`superseded_by` names the replacement id when a revision closes this one in favor of
another. `explanations_complete` is `false` when a context lookup (git log, the tasks
registry) failed for this finding; detection results are unaffected.

### The `sources` block

The view contains `sources`, reporting `live` and `drift` freshness separately:

```json
"sources": {
  "live":  {"evaluated_at": 1789760050000, "stale_after_ms": 120000},
  "drift": {"status": "fresh", "evaluated_at": 1789760000000, "stale_after_ms": 10800000,
            "window": {"from": "2026-08-01", "to": "2026-09-21"}, "complete": true,
            "cold_start": false}
}
```

`evaluated_at` is the last successful evaluation; `window` is the observation window
drift evaluated; the two are reported separately from the view's own `generated_at`.
`live` freshness is the existing 120-second rule. Drift is stale three hours after its
`evaluated_at` (an hourly timer, a 45-minute run limit and margin). `sources.drift.status`
is `fresh`, `stale`, `missing` or `unreadable`; anything but `fresh` also adds a
`source_stale` / `no_source` / `unreadable_source` diagnostic naming `drift`, and
publishes no drift findings — never old ones. The live kinds are unaffected, and the
`findings` exit code keeps following the live freshness alone.

## Diagnostics and coverage

`diagnostics` carries run-level kinds (`cold_start`, `generation_reset`,
`malformed_event` with byte `offset` and `length`, `partial_event`, `event_backlog`,
`event_log_truncated`, `deadline_exceeded`, `clock_skew`) and, with a `task_id`,
`task_detail_failed` (the record could not be read; the task is published as
`unknown`, never classified from its claim alone), `recheck_failed` and
`recheck_skipped` (a new stall could not be confirmed against the record and is
published as `unknown`; a skipped recheck also marks the view incomplete),
`transcript_unavailable`, and the join's
per-task kinds (`missing_provenance`, `unstamped_transition`, `session_conflict`,
`unrecognized_gate`, `worktree_missing`).

`coverage.provenance` has one row per populated bucket plus `all`.

```json
{"harness": "codex", "unresolved": 1, "population": 3,
 "window": {"from": 1789700000000, "to": 1789753202475}}
```

`population` counts candidates with outstanding work, including the `unresolved`
tasks whose session identity could not be joined. For a missing key, obs uses
the sole distinct harness among relay rows matching the worktree. No matches
or multiple harnesses put the task in `unknown`. The window runs from the first
recorded evidence (or the first run) to this run. Lost session variables can
raise `all.unresolved` without changing `all.population`.

## Consumer requirements

**Presentation:** read relay for liveness and this view for derived
findings. Show current episodes grouped by kind, mark the view stale past 120 seconds,
keep `unknown` visibly distinct from `stalled`, and key state on `id` so a heartbeat is
an update rather than a new item.

**Notifications:** raise at most one alert per episode `id`; raise
`stalled` as an alert, both `user-wait` forms as a waiting notice, and never alert on
`unknown`. Clear the alert when the id appears in `resolved` or is absent from a fresh
complete view. Do not clear on a stale or incomplete view.

**Drift-aware consumers:** absence of a drift finding is judged against
`sources.drift`, never against the view's own `generated_at` or `complete` — those say
nothing about drift. Clear a drift item only when its id appears in `resolved`, or when
it is absent from the view while `sources.drift.status` is `fresh` and
`sources.drift.complete` is `true`. When the drift source is stale, missing, unreadable
or incomplete, keep the items already shown and mark them stale rather than clearing
them. When `sources.drift.cold_start` is `true`, publication history was lost: treat
every drift id in that view as new rather than matching it against ids seen resolved
before. The existing clearing rule for live kinds is unchanged, and a consumer that
ignores drift entirely stays correct. Drift is a notice, never an alert: it is about the
measurements, not about an agent waiting.

Deployment latency depends on the actual timer and consumer delivery. The reconciler's
run budget is 10 seconds; harness waits add a 60-second persistence threshold.
Verify installed timing separately before claiming an end-to-end bound.
