# Outcome report data

Type: data model; document types 1. This gives the fields of four JSON outputs, all
currently unversioned: `obs outcomes report`, `obs outcomes overrides`,
`obs outcomes skill-exposure` and the `obs outcomes candidates` export.
[Outcome measures](outcomes.md) explains what each measure counts, how far to trust it
and which records it comes from.

Times ending in `_ms` are UTC milliseconds. A project filter and the window apply to
every output except the candidate export, unless a field says otherwise.

## Report

`obs outcomes report --json` prints one object. Attribution in it is inferred, which
`evidence` states for the report as a whole.

| Field | Contents |
| --- | --- |
| `evidence` | Always `inferred`. |
| `coverage` | What the measures could and could not read. |
| `measures` | The totals, keyed `m1` to `m7`. |
| `follow_up` | Which selected tasks M4 to M6 can count, and those still pending (below). |
| `limitations` | Known limits by measure, in words. |
| `unvalidated` | `version`, the validation that applies, and `measures`, each held-back measure mapped to the evidence class (`E1` or `E2`) that failed. |
| `comparisons` | Measures compared across the values of one factor. |
| `retained` | How many review rounds and tasks each factor could be attributed for. |
| `cross_check` | Agreement between the two attribution methods. |
| `contradicted` | The rounds where they disagree. |
| `units` | One row per task; only with `--units`. |

### Coverage

| Key | Meaning |
| --- | --- |
| `series` | Review series by source, `recorded` or `inferred`. Each has `complete` (a count) and `truncated`, counts by reason: `unmatched_arrival` (a note with no matching review message), `unmatched_candidate` (a review message with no note) or `numbering` (rounds not numbered from 1 in order). Inferred series are always complete. |
| `unplaced` | Inferred reviews that could not be tied to one task and artifact, by reason: `no_task`, `several_tasks` or `artifact_unknown`. The window narrows this count; the project filter cannot. |
| `rounds` | Review rounds by evidence class. |
| `verdict_unknown` | Rounds whose verdict could not be read. |
| `disagreements` | Review notes that differ from the matching review message, counted by field: `verdict`, `artifact` or `findings`. |
| `cohort_unknown_start` | Tasks left out because their start is unknown. Only with `--cohort`. |
| `links` | Follow-up links behind M4 and M5: each kind (`defect`, `change`, `extension`) mapped to counts by evidence, `claimed` or `inferred`. |
| `link_conflicts` | Recorded concerns that a judgment under the current rubric contradicts, by recorded kind. |
| `done_without_close` | Done tasks that no task measure can include, by cause (below). Not windowed. |

`done_without_close` causes are `no_done_marker` (the notes have no done marker),
`stale_record` (the task is gone from its store), `recurring` (a recurring completion)
and `not_derived` (closed since the last derivation; run `obs index`).

### Measures

| Measure | Fields |
| --- | --- |
| `m1` | `series` (complete ones), `censored` (never accepted, or an unreadable verdict came first) and `revisions`, one count per accepted series. |
| `m2` | First-round findings: `rank1`, `rank2`, `rank3` and `unknown`. |
| `m3` | The same four counts by round number, which is a string key in JSON. |
| `m4` | `tasks`, `with_defects` (tasks with at least one) and `defects` (links). |
| `m5` | `changes` and `extensions` (links). |
| `m6` | `tasks`, `reopened` (tasks) and `excluded` (reopens left out as commit recovery). |
| `m7` | `tasks`, `flow_tasks`, `with_dispositions`, and flow tasks without them by reason: `no_verdict`, `unparsed`, `review_deferred`, `review_covered`. Then the dispositions, present once a task records them: `important_addressed`, `important_deferred`, `minor_addressed`, `minor_deferred`. |

M4 to M6 count only tasks whose 30-day follow-up window is complete, so their `tasks`
can be lower than M7's. M4 and M5 count only follow-ups created within 30 days after
the task's first eligible close.

### Follow-up

`follow_up` splits the tasks M7 counts by that rule, under the same window, project and
cohort.

| Field | Meaning |
| --- | --- |
| `rule`, `days` | The rule in words, and its length in days. |
| `eligible` | Tasks whose follow-up is complete: the `tasks` of M4 and M6. |
| `pending` | One row per remaining task, the first to mature first: `task`, `first_close_ms` and `matures_ms`, when its follow-up ends. |
| `awaiting_index` | Pending tasks that have matured since the last derivation. They stay out of M4 to M6 until the next `obs index`. |

### Comparisons

Each comparison takes one factor and one measure within one stratum, so unlike tasks
are not mixed.

| Field | Meaning |
| --- | --- |
| `factor` | `harness`, `model` or `effort`, or `skill:<name>`, whose values are true when the session had loaded that skill and false when it had not. |
| `measure` | `m1_revisions`, `m2_rank1`, `m4_defective`, `m6_reopened` or `cost_output_tokens`. |
| `stratum` | `project`, `size`, `complexity`, `process` and `artifact`. `artifact` is `spec`, `plan` or `impl` for a review series and `task` for a task. |
| `units`, `unassigned` | Units in the stratum, and those with no known value or with several participants. |
| `suppressed`, `suppressed_reason` | Whether to leave the comparison out, and why: `unassigned` (more than half the units are), `low_retention` (some value keeps less than half its units), `unvalidated:E1` or `unvalidated:E2`, or null. |
| `cells` | One entry per value of the factor. |

A cell has `value`, `total` (units naming the value), `attributed` (units fully
attributed to it), `n` (attributed units with a measurement), `sum` and `mean`. `mean`
is null below five measurements or for an unvalidated measure. The counts stay, so do
not compute a mean from them for a suppressed comparison.

### Attribution

Both methods attribute a review round or a task to a factor's values. `writes` uses the
sessions seen writing. `claims` uses the sessions that held the task and wrote (or, when
nobody was seen writing, those whose commands could have), with any other session seen
writing. The states are:

| State | Meaning |
| --- | --- |
| `attributed` | One value, with nothing missing. |
| `mixed` | Several observed writers with different values (`writes` only). |
| `incomplete` | One known value, but another session may also have written (`writes` only). |
| `several` | More than one session took part, even with the same value (`claims` only). |
| `unknown` | Nobody was found, or a participant's value was not recorded. |

For `m1_revisions`, a series is `several` if any round is, else `unknown` if any round
is, else `mixed` when its rounds name different values.

In both tables below, `total` counts review rounds for `spec`, `plan` and `impl`,
whether or not the series is complete, and tasks for `task`.

`retained` has one row per `factor`, `method`, `value` and `artifact`, with `total` and
a count for each state. `incomplete` is split into `incomplete_unresolved` (a write
could not be resolved) and `incomplete_uncleared` (anything else). A null `value` holds
the unassigned units.

`cross_check` has one row per `factor`, `value` and `artifact`, with `total` and:

| Count | Meaning |
| --- | --- |
| `agree` | Both methods attribute the same value. |
| `write_unavailable` | Only claims attribute one. |
| `claim_unavailable` | Claims do not attribute one. |
| `contradicted` | A session that held no claim was seen writing, and its value differs from the claimant's. |

`contradicted` lists those rounds: `task`, `artifact`, `n` (the round, null for a task),
`locator` (the source record) and `factors`.

### Task rows

With `--units`, each entry in `units` is a task with a complete follow-up window:

| Field | Meaning |
| --- | --- |
| `task`, `first_start_ms`, `first_close_ms`, `stratum` | The task, its first start (or null), its first eligible close and its stratum. |
| `factors` | Each factor mapped to `state` and `values` from claims. |
| `defects`, `changes`, `extensions`, `reopens` | Counts for this task. |
| `links` | The follow-ups counted: `followup`, `kind` and `evidence`, `recorded` for a concern note or `inferred`. |
| `output_tokens` | The task's own output tokens, or null when it has no cost row. |

## Overrides

`obs outcomes overrides --json` prints one object. `evidence` is `inferred`.

| Field | Contents |
| --- | --- |
| `window` | `since` and `until`, the first and last UTC day included (null when open), `project` (or null) and `week_rule`, always `utc_monday`. |
| `coverage` | Counts described in the [guide](outcomes.md#outcome-sources-and-measures). `missing_records` are closed tasks gone from their store and left out. |
| `totals` | `blocked_overrides`, `ungated` and `start_overrides`, each with a count of projects that had one: `blocked_override_projects`, `ungated_projects` and `start_override_projects`. |
| `weeks` | One entry per week that has any, oldest first. |

A week has `week_start` and `week_end` (its Monday and Sunday), `partial` (true when the
window cuts it short), `counts` (the same keys as `totals`) and `projects`. A project
has `project`, `counts` (without the project counts) and three lists:
`blocked_overrides`, `ungated` and `start_overrides`.

Every listed task has `task_id`, `close_ms`, `closed_at` (the same time as text) and
`last_gate` (null when there is none). An override also has `override_at_ms`,
`override_at`, `reason` (the latest) and `reasons` (all of them, in order).

## Skill exposure

`obs outcomes skill-exposure --json` prints one object.

| Field | Contents |
| --- | --- |
| `evidence` | How each part is known: `stamp` (`observed`), `gate_session` (`claimed`) and `exposure` (`inferred`). |
| `skill` | Always `flow`. |
| `window` | `since` and `until`, the first and last UTC day included (null when open), and `project` (or null). |
| `coverage` | The counts below. |
| `revisions` | One entry per revision, oldest commit first and those without a commit last: `inputs` (the digest), `commit` and `committed_at` (null when no commit carries it), and the task IDs under `one` and `multiple`. A `multiple` task is listed under each of its revisions. |
| `unknown` | The task IDs with no revision. |
| `units` | One row per task. |

| Coverage key | Meaning |
| --- | --- |
| `closed_tasks`, `missing_records` | Tasks closed in the window, and closed tasks gone from their store and left out. |
| `units` | Closed tasks with a gate past `scoped`. `one`, `multiple` and `unknown` divide them. |
| `complete` | Units whose every gate has a revision. |
| `gates`, `gates_with_stamp`, `gates_missing` | The units' gates, those with a revision, and the rest by reason. |
| `sessions_read`, `missing_files` | Sessions whose transcripts were read, and indexed transcript files that no longer exist. |
| `undated_stamps`, `mixed_lines`, `other_stamps` | Transcript lines with a flow stamp but no time, with more than one flow revision, and with a stamp not shown to be the flow skill's. The first two are left out, and so is every stamp the third counts. |

A unit has `task_id`, `project`, `close_ms`, `closed_at`, `exposure` (`one`, `multiple` or
`unknown`), `revisions` (digests in gate order), `complete` and `gates`. A gate has
`state`, `at_ms`, `at`, `session`, `inputs`, `stamp_at_ms` and `missing`, the reason it
has no revision (null when it has one).

## Candidate export

`obs outcomes candidates --out FILE` writes one JSON object per line and prints
`{"candidates": <lines>, "out": <path>}`. `obs outcomes judge` prints
`{"judged": <rows>}`.

| Field | Contents |
| --- | --- |
| `followup`, `concerned` | The later and earlier task IDs. |
| `followup_text` | The later task: `title`, `body` and `notes`, the texts of its first three notes. |
| `concerned_text` | The earlier task: `title`, `body` and `notes`, each `{at, text}`, without lifecycle markers and bookkeeping. |

Both texts add `long_title`, `tldr`, `created`, `started`, `completed` and `closed` when
the task has them. The earlier task also adds `spec`, `plan` and `refs`, a list of
`{relation, reference, description}`.
