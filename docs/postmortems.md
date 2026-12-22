# Task activity and post-mortem profiles

Type: guide, data model; document types 1. This covers profile schema 1,
`obs postmortem` output schema 1, activity method 2, filing configuration schema 1 and
obs-postmortem/1 trigger metadata. It also covers three private files, each schema 1:
postmortem-results records, `resolver-map.json` and `audit.json`. Private study
procedures use the same activity method. Related:
[evidence](evidence.md), [reports](reports.md) and [operations](operations.md).

## Read one task profile

```sh
obs report profile --task demo-000001 --json
obs report profile --task demo-000001 --pretty
```

The task ID must be canonical and present in the latest complete indexed snapshot.
Other scope selectors are rejected. The reader resolves indexed call candidates
through tasks resolve; it does not read live task records, write the names cache,
refresh/migrate the index or file an investigation. A newer incomplete run cannot
borrow the identity of an older complete run.

| Profile fields | Meaning |
| --- | --- |
| schema, method_version, view | Integer 1, integer 2, and profile. |
| task, task_ids | Root ID/status/process/size/complexity/lane and exhaustive subtree IDs. |
| as_of_ms, index_run, index_age_ms | Frozen observation time, complete run identity and read-time age. |
| method | Inferred recorded-activity measurement, accepted gap range, no verified productive time, unclaimed cross-harness children globally unassigned. |
| measurement_availability | available, partial, unavailable or no_task_windows. |
| metrics | Union and per-agent hours, ordinary/continuation and off-task/eligible components. Unavailable measures are null. |
| session_tree, coverage, diagnostics | Participating session identities and availability, global source coverage and explicit gaps. |
| windows, off_task_stretches | Task lifecycle/diagnostic window evidence and bounded removed-stretch examples. |
| registry_fingerprint, source_anchors | Resolver basis and bounded file-offset source references. |
| responses, tests, rounds, tool_leads | Existing response ownership; distinct tt invocations; recorded/inferred reviews and global unplaced counts; bounded timing leads. |
| optional_studies | Unavailable fast/full comparison, repetition by round, revision-linked runtime and model/tool-time studies. Static private tracker links are omitted. |

`metrics` has `activity_estimate_hours`, `agent_hours`, `ordinary_activity_hours`,
`off_task_hours`, `continuation_only_hours` and `eligible_activity_hours`. The
[activity clock](#activity-clock-and-method-2) defines them. It also has `per_session`
(`{session_key, activity_estimate_hours, eligible_activity_hours}` for each session),
`shared_outside_scope_hours` (time shared with tasks outside the subtree) and
`global_unassigned_hours` (time in the whole snapshot that belongs to no task).

Each entry in `windows` has:

| Field | Meaning |
| --- | --- |
| `task_id`, `session_key` | The task and the session that held it. |
| `open_ms`, `close_ms`, `evaluation_bound_ms` | When the window opened and closed (null while open), and where this reading of it stops. |
| `open_note`, `close_note`, `basis` | The task notes that bound the window, and how it was derived. |
| `attributed_hours`, `off_task_hours` | Activity credited to the window, and the part of it in off-task stretches. |
| `longest_without_own_call_hours` | The longest credited time between calls about this task. |
| `unknown_target_share` | Share of calls whose target is unknown; null without calls. |
| `empty` | True when the window has neither activity nor source records. |
| `last_task_event` | `{at_ms, kind, note_index, session_key}` of the task's last event before the bound, or null. |
| `hours_since_last_task_event`, `missing_event_evidence` | Time from that event to the bound (null without one), and whether there is none. |
| `longest_gap` | `{start_ms, end_ms, duration_ms, attributed_hours}` of the longest time between task events. |
| `source_anchors` | Example source records, as described below. |

Source examples show rows/shown/total/truncated (ordinarily up to 20); IDs and
metrics remain exhaustive. No raw prompts, commands, outputs or source paths enter
the public profile. Known zero activity differs from missing, unstable, conflicting
or stale evidence. Agreeing native copies supply one source; conflicts, cyclic or
ambiguous parent links and inherited-only Codex ancestry can leave a component
unknown. Long tool spans are leads, not proof of wasted time or model compute.

## Activity clock and method 2

Each adapter compacts successive recorded gaps strictly between zero and 600,000 ms.
Equal timestamps advance offsets; backward or ten-minute-plus gaps end the run.
The cross-session union is activity_estimate_hours; agent_hours sums per-session
unions and can be higher when agents run in parallel. The ordinary component
excludes inferred continuations. This measures recorded activity, not useful work;
silent long tools can be missed and polling can count.

A native session's own window beats inherited windows, nearer ancestors beat
farther ones, and ordinary windows beat continuations at equal distance. Latest-open
wins only within one task ancestry chain. Shared fragments enter the common parent
once, never both leaves. The activity clock does not change response/token/cost or
outcome ownership. Review/tt sections use their existing resolvers and coverage.

Call-target candidates are IDs, paths and project prefixes, not command text. The
report resolves them against current registered locations; a later registration or
rename can change a match without reparse. Own means a target in the task, its
ancestors or descendants; foreign means targets with none in scope; neutral means
no known targets. Unparsed or unresolved targets stay unknown/neutral. A spelled
path through shared linked tooling is not automatically a project target.

A foreign call opens an off-task stretch until the next own call or end of records.
Exclusion is clipped to each compact run in the primary file: no backward gap,
other run or child inherits it. It removes ordinary and eligible hours and is
reported as unresolved, not proven unrelated. The window's off-task value can also
include continuations; the metrics' off-task value covers ordinary fragments only.
Continuation-only is the activity outside ordinary and off-task components. A
file predating call-target extraction makes the source unavailable.

Windows report last event before the evaluation bound, longest gap including the
boundaries (earliest on ties), credited hours in that gap, the longest credited
stretch without an own call and unknown target share (null without calls). Empty
windows stay visible. Stretch examples are the five longest removals from the
selected task's windows. Gap length is diagnostic, not a filing threshold.

## Compare or file

```sh
obs postmortem --hours 8 --project demo --json
obs postmortem --file --project demo --json
```

Comparison is read-only and requires explicit finite positive H; 8 is illustrative.
Without projects it considers indexed projects. A configured project uses its
activation cutoff C; otherwise the simulated cutoff starts the preceding 60 complete
UTC days. Live task reads resolve aliases and earlier investigation coverage. No
comparison creates tasks, result caches or locks.

File mode excludes --hours and needs explicit projects. Configuration is
obs/postmortem.toml under XDG_CONFIG_HOME or ~/.config. Exactly schema (integer 1),
filing_host (one nonblank hostname), hours (positive finite H) and projects are
required; each project entry has exactly activation_cutoff, a UTC timestamp ending
in Z. No implicit host, threshold, project or cutoff is supplied. Missing config
disables filing; malformed or future cutoffs fail the affected project. Set C at
actual approved activation and keep it stable across threshold or host changes.
Writing/configuring/activating an unattended filer remains a separate operator action.

The designated host holds a nonblocking private postmortem.lock and reads one
current SQLite snapshot. The latest run must be complete and finished within three
hours, with no future completion. Global preflight failures have no task effects
(`busy` or `postmortem_failed`). Later project failures are independent; a partial
result exits 1 with retained earlier effects. Projects resolve/deduplicate aliases.
No hook runs these commands, and file mode does not refresh the index or write config.

### Command output (schema 1)

Both modes print one object. Exit 0 means `complete` is true. File mode without
configuration fails with `postmortem_failed` and prints no such object.

| Field | Meaning |
| --- | --- |
| `schema`, `method_version` | Integers 1 and 2. |
| `complete` | True when every project was evaluated in full. |
| `mode` | `file` or `read_only`. |
| `filing_enabled` | Whether filing configuration exists; `mode` says whether this run could file. |
| `index_run`, `as_of_ms` | `{started_ms, finished_ms}` of the index run read, and the observation time. |
| `diagnostics` | Holds `filing_disabled` when a read-only run finds no filing configuration; otherwise empty. |
| `projects` | One entry per project, below. |

A project entry has `project` (`<invalid-project>` for a selector that is not a valid
prefix), its own `complete`, `diagnostics`, `index_run` and `as_of_ms`, then
`activation_cutoff_ms`, `threshold_hours`, `simulated_cutoff` (true when no configured
cutoff applied), `decisions` and `effects`. A project that fails early leaves out the
cutoff, threshold and simulation fields, and one whose selector did not resolve also
leaves out `as_of_ms`.

Each entry in `decisions` covers one task:

| Field | Meaning |
| --- | --- |
| `task_id`, `project`, `task_ids` | The task, its project and its whole subtree. |
| `state` | See the next table. |
| `ineligible_reason` | `lane`, `decayed`, `dropped`, `moved`, `generated_investigation`, `recurring`, `idea_without_windows`, `non_planned_parent`, or null. |
| `as_of_ms`, `activation_cutoff_ms`, `threshold_hours`, `method_version` | The bounds and method used. |
| the six `metrics` hours | The same measures as the profile, with `eligible_activity_hours` counted after the cutoff and earlier investigations. |
| `per_session` | `{session_key, activity_estimate_hours, eligible_activity_hours}` per session. |
| `initial_eligible_activity_hours` | Eligible hours before earlier investigations are taken off. |
| `eligible_off_task_hours` | Hours that off-task stretches removed from the eligible time. |
| `coverage_deductions` | Earlier investigations taken off, each `{investigation_id, source_task_id, activation_cutoff_ms, as_of_ms, deducted_activity_hours}`. |
| `existing_investigation_ids` | Investigations this task already has. |
| `threshold_crossed_ms`, `first_eligible_hour_ms`, `observation_hour_ms`, `catch_up_candidate` | When the threshold was crossed and seen; [below](#eligibility-and-coverage). |
| `eligible_source_anchors`, `profile` | Only on `would_file`: example source records and the task's profile. |

The first state that applies is the one reported:

| `state` | Meaning |
| --- | --- |
| `unknown` | Evidence is missing or conflicting, or an earlier filing in this run stopped the project. Eligible hours are then null. |
| `ineligible` | The task's kind or status rules it out; see `ineligible_reason`. |
| `already_investigated` | The task has an investigation. |
| `would_file` | Eligible activity is above the threshold. |
| `covered` | It had eligible activity, all of it covered by earlier investigations. |
| `below_limit` | Eligible activity is at or below the threshold. |

Only file mode fills `effects`, with one entry per attempted task: `task_id`, `outcome`
(`created`, `reused`, `unknown` or `error`) and `investigation_id` (null when there is
none). `metadata` holds the investigation's trigger metadata when it is known,
`fresh_updated` maps each rechecked task to its live `updated` time, once the add is
confirmed. `error` explains `unknown` and `error`.

## Eligibility and coverage

The trigger is ordinary-window activity after C, off-task exclusions and earlier
masks, **strictly greater than H**. Leaves and planned parents may qualify; lanes,
recurrences, dropped/decayed/moved records, generated investigations and ideas without
windows do not. Direct/unassessed parents remain report-only. Candidates are deepest
first, then canonical ID. Dry comparison simulates successful filings in that order.

An investigation masks its original membership and half-open [C,A) bounds. Only
fragments whose entire candidate set is inside that membership are covered, before
the cross-session union. The mask includes the candidate's off-task stretches so
parents cannot count them later. Reparenting/new children never expand old masks.
A source investigated in any status does not file again automatically; residual
later activity can still qualify an uninvestigated child or ancestor.

Decisions preserve threshold_crossed_ms (first integer millisecond above H),
first_eligible_hour_ms (UTC hour rounded up) and observed run hour. Catch-up means
later observed hour, not proof a timer missed a run. Eligible off-task hours compare
the masked/cutoff clock with and without stretches; lifetime removals are separate.

Before each file effect the source, subtree and ancestors are rechecked against
frozen evidence through as-of. Later notes/status can commute if projected windows,
ancestry and eligibility stay equal; a continuation extended into the old interval
cannot. Conflicting task copies and missing inputs remain unknown. Canonical ID
changes require reindexing. Unknown creation stops further effects for that project.

## Original trigger record and repair

Investigation source is obs:postmortem:<source-task-id> across all statuses. The
short title identifies the source task and the long title preserves the trigger
wording. Duplicate sources and task warnings block new effects.
The original body contains the trigger profile, decision, membership, index identity
and prior deductions, without raw transcript content. A body at or above 128 KiB
fails before creation. The single obs-postmortem/1 JSON fence requires exactly:

| Field | Allowed value |
| --- | --- |
| source_task_id | Canonical task ID agreeing with the task source. |
| covered_task_ids | Unique nonempty canonical IDs including the source. |
| activation_cutoff_ms, as_of_ms | Signed integer UTC milliseconds, cutoff strictly before as-of. |
| threshold_hours | Positive finite number, not Boolean. |
| method_version | Integer 2. |

A postmortem-results record (schema 1, one `<source-task-id>.json` per source task)
holds `source`, `title`, `metadata`, `initial_body`, `initial_body_sha256`, `index_run`,
`add_result` (null, or the `{id, source}` that `tasks add` returned) and `outcome`:
`prepared` before the add, then `created`, `unknown` or `error`. `reused` is accepted
when a record is read but never written. `error` is null or absent when there is none.

Malformed/duplicate fields, unsupported methods and ambiguous/missing blocks leave
coverage unknown. Before add, a private postmortem-results record preserves the
original body/hash/metadata. After add, the filer checks the task returned by
`tasks show` against the original source and metadata before recording the outcome.
A cache alone proves no task exists. Retries reconcile via authoritative source
lookup, keep the original body, and block on conflicting H/C.

Recover the exact block first from the unique creation commit (rename-aware SHA/path),
or a separately verified private original if creation history is unavailable.
An invalid fallback does not overrule valid creation history. Preserve conflicts;
two valid but different originals remain blocked. Restore just the exact block with
`tasks edit INVESTIGATION_ID --body RESTORED_BODY`, preserving the rest of the body
and source. The filer neither repairs records nor reconstructs bounds from today.

## Private calibration

```sh
python3 scripts/postmortem_calibrate.py --source-state STATE --output PILOT_DIR --pilot
python3 scripts/postmortem_calibrate.py --source-state STATE --output STUDY_DIR --calibrate \
  --baseline REVISION1_RESULTS.json.gz --baseline-sha256 EXPECTED_SHA256
```

Use separate private output directories. Pilot needs no baseline; full calibration
requires the exact revision-1 results hash. Source and output cannot overlap. The
script uses SQLite backup and frozen indexed byte prefixes, reparses selected inputs
only on its owned copy and records failed/missing inputs as unknown. It refuses
changed code, copied state, hashes or resolver map on reuse. Older-schema full
studies can refresh topology through live task reads and label that retrospectivity;
newer records cannot supply activity before the source clock.

`resolver-map.json` has exactly `schema` (1), `registry_fingerprint`, `home`, `results`
(each input mapped to its resolver answer) and `warnings`. Its SHA-256 is kept in the
study's `.postmortem-calibration.json`; classification uses only that exact checked map, not live registry
results. The pilot takes one median-size available activity file per study harness
(`claude-code`, `codex`, `agy`), reporting parity, coverage, size and timings. Run a
small check before a full study. The study compares H=2/4/8/12/16 over 60 UTC days and
checkpoints verified per-threshold simulations; resumption keeps study/resolver/baseline
bindings. Revision comparisons distinguish retained, dropped, added and unknown
candidates, and report eligible residual hours rather than duplicating child time.

An audit selects one candidate H. `audit.json` has `schema` (1), `study_sha256`,
`threshold_hours` (2, 4, 8, 12 or 16), `records` and `named_checks` (a list). Each
record repeats the candidate's exact `candidate_key`, `task_id`, `as_of_ms` and
`source_anchors`, then gives `attribution` (`confirmed`, `leakage` or `unresolved`),
`investigation` (`warranted`, `normal` or `uncertain`) and nonblank `evidence`. The
resulting verdict is `unvalidated`, `blocked_attribution` or `ready_for_human_review`.
Missing or mismatched judgments stay unresolved. Sampling is reproducible;
small populations are covered fully, larger ones retain longest open windows and
available strata with explicit gaps. Named historical/synthetic checks supplement it.

A real sampled leakage or unresolved attribution blocks the attribution gate;
synthetic visibility does not establish correct attribution. No useful cases leaves
read-only operation. A ready-for-review verdict still requires human review of H,
host, allowlist and burden, engineering review and separate activation approval.
The study always reports activation_approved false and writes no live config, task,
hook, service or harness store.
