# Metric drift

Type: guide, data model; document types 1. This describes the metric catalog,
daily cells, deterministic detectors and publication. Catalog and cell formats
are currently unversioned; published drift and publication state use schema 1.
Related: [reports](reports.md) and [collection procedures](operations.md).

## Run and diagnose

```sh
obs drift catalog --json
obs drift replay --since 2026-01-01 --json
obs drift --json
```

All read an existing current index; none runs index or belongs in a harness hook.
Catalog lists the classified series. Replay derives episodes without reading or
writing publication state. The default command holds drift.lock and writes private
obs state. A complete evaluation replaces drift_state.json, then drift.json, each
atomically on its own; the pair is not one transaction. An incomplete evaluation
leaves drift_state.json untouched and writes a drift.json with `complete: false` and
no episodes or resolutions, so it never publishes a new complete result. `busy`
means another publisher holds the lock; `drift_failed` reports invalid catalog,
unavailable index, state, filesystem, SQL or source failures. Inspect
diagnostics/coverage before interpreting an empty view. No eligible day produces
incomplete coverage.

The evaluation begins at catalog evaluate_from. Its last UTC day must have ended
at least 24 hours before a complete index run began. Recent/incomplete collection
is deliberately outside that boundary, not evidence of normal behavior.

## Catalog records

The repository's metrics.toml classifies every column in sessions, turns,
tool_calls, skill_calls, injections, turn_ends, hook_runs, record_counts and
field_presence. An unclassified column or a named column absent from the index
fails loading. Catalog values are authored configuration, not observed metrics.

| Top-level field | Meaning |
| --- | --- |
| evaluate_from | YYYY-MM-DD first date to evaluate. |
| min_denominator | Required numeric minimum for every denominator unit. |
| min_share_rows | Integer threshold for independent categorical shares, default 20. |
| columns | Table-to-column classifications, each an exclusion or series rule. |
| expect | Optional array of explicit expected series bounds. |
| break | Optional array of acknowledged changes and reset dates. |

Each column entry either has exclude with one of id, timestamp, dimension,
population filter, raw source, ordinal, model constant, provenance label or weight;
or it has a rule. Rules are rate, median, share, transform, kind_share and presence.
Rate/median/share/transform entries name denominator and inputs. Both harnesses name
normalized decoded fields, such as `response.usage.output`, or exact scoped selectors,
such as `{ field = "message.joined_bytes", where = { "message.channel" = "user" } }`.
The command reads the pinned decoder's declarations once and resolves each field's
provenance to the existing raw `kind/input:name` or effective `applied:site/input:name`
coverage keys. Scoped selectors must match exactly one declared scope. An empty map explicitly names no inputs.
Unknown fields, scopes, harnesses, unwatched keys, rules/transforms/units and
denominators from another table fail loading. The resolved per-metric/per-harness
input sets and series keys preserve the original catalogue, including all 34 Claude
and 31 Codex entries; changing them is a measurement change, not a decoder relocation.

The same explicit declaration mapping supplies watched fields, applied extraction
sites and feeds for source-field/input-loss annotation. Pure catalogue/evaluation
APIs take that mapping as a required keyword; they never load capabilities per family.

Denominator units are sessions, human_turns, questions, questions_with_rec,
active_hours, turns, tool_calls, skill_calls, injections, turn_ends, hook_runs,
records and seen. A transform must match its declared table/column: command_rates,
long_waits or bytes_by_kind. Baseline is an optional Boolean, default true; false
turns off the learned-range detector while retaining coverage/expectation checks.

Nullable ordinary columns additionally produce null_share(table.column), unless
null_share is false or the rule is share (where NULL is a category). Categorical
families share a denominator; low-volume categories can pool into (other), while
NULL and (unrecognized) remain separate. Pool membership is fixed while a candidate
or episode is active so a changing category mix cannot rewrite its baseline.

An expect entry names series, harness, reason and at least one of min/max. A shared-
denominator family must name a category with family[category], rather than an
unspecified aggregate. A break entry names series, harness, reason and day; day
is YYYY-MM-DD. Unknown series/harnesses, missing reasons and malformed dates fail.
A break acknowledges evidence and resets learned history; it is not a collection fix.

## Daily cells and detectors

A cell is keyed by family, harness, model and category and carries numerator,
denominator, value (possibly null) and evaluable. Values use current indexed
main-line live sessions with unique response/call/turn-end rows; record/field
coverage spans every file. UTC days and the appropriate current turn/session model
keep numerators and denominators aligned. Missing model uses an explicit unknown
cell; coverage families are harness-level. A value is evaluable only when it exists
and its unit's configured minimum denominator is met. Insufficient is not zero.

| Detector | Trigger and recovery |
| --- | --- |
| baseline | At least 14 evaluable reference days among the previous 28; three same-direction out-of-range days within a seven-day candidate window confirm movement. |
| zero-collapse | Zero after at least seven evaluable prior days, all nonzero in the plain 28-day window since the latest reset. Intermittent zeros do not repeatedly qualify. |
| expectation | An evaluable value outside an explicit min/max bound. |

Learned ranges exclude this series' candidate/episode days. Zero-collapse's
nonzero test deliberately includes those days; it cannot manufacture an always-
nonzero history by hiding its earlier zeros. Episodes recover after two evaluable
in-range days (nonzero for zero-collapse), or resolve when acknowledged. Replay
and incremental publication derive the same episodes for the same indexed evidence.

## Causes and publication

Value changes are observed movement unless coincident input loss qualifies the
input_lost annotation. Coverage changes distinguish kind loss/gain, source-field
loss/gain and input loss/gain; related input-held evidence qualifies a source-field
change.

A record kind's cell is its share of all the harness's records that day, so it falls
when other kinds grow or the kind's own event becomes rarer, not only when its records
go missing. Such a fall is a kind_loss only when no records of the kind are written:

- a zero-collapse, the first day without one after a window that always had some; or
- a stop: at least three evaluable days in a row without one, longer than any such run in
  the 28 days before it. This covers a kind that already had an empty day, which keeps
  zero-collapse silent. It must hold on the episode's last day outside its range, so an
  open fall turns into a kind_loss when its kind stops.

Both mark the values read from that kind input_lost on the days they cover. Any other
fall is kind_share_fall: movement, direction down, which marks no input lost. The limits:

- If only some sessions stop writing a kind, it is a kind_share_fall until the last of
  them stops. The values it carried can then move as observed, while a nullable column's
  NULL share reports input_loss; compare the kind's records per session to tell the cases
  apart.
- The pooled `(other)` kind is a kind_loss only when every member stops. One member that
  stops still marks its own inputs lost, but its pool reads as a kind_share_fall.
- A stop names only episodes a detector opened. A kind whose window holds an empty day,
  with no episode open, can stop without an episode of its own.
- A kind written only on an event of its own (compaction, for one) can collapse to zero
  on a quiet day, and recovers when the event returns.

Context commits and harness changes are co-occurring evidence, not causal proof. Lost
coverage can explain why a number changed; it cannot establish that agent behavior
improved or worsened.

### The published view

`obs drift` writes drift.json (schema 1) in private obs state. Consumers read the file;
reading never runs an evaluation.

```json
{"schema": 1, "evaluated_at": 1789760000000, "complete": true,
 "window": {"from": "2026-08-01", "to": "2026-09-21"},
 "episodes": [], "resolved": [], "diagnostics": [],
 "coverage": {"series": 120, "evaluable_cells": 5400, "insufficient_cells": 300,
              "history_without_coverage": 0, "cold_start": false}}
```

`complete` is `false`, `window.to` null and both lists empty when no day is eligible for
evaluation yet. Each entry in `diagnostics` has a `kind`:

- `no_eligible_day`: the reason the view is incomplete.
- `context_unavailable`: a lookup behind `possible_explanations` failed. `source` is
  `instruction_roots`, `instruction_paths` or `instruction_commit`, `project` the project
  it concerns or null, and `error` the failure. It leaves `complete` as it is.

`episodes` are the open findings and `resolved` the ones resolved within the last
24 hours. A finding in either list looks like this:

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
 "possible_explanations": [{"kind": "harness_version", "harness": "codex",
                            "day": "2026-09-05", "text": "codex 0.153.2 → 0.153.4"}],
 "explanations_complete": true,
 "evidence": ["index:sessions.questions/human_turns:codex:2026-09-05"]}
```

- `series` names the family, optional category, harness and nullable model. `category` is
  the categorical value (`"high"`, `"(other)"`, `"(unrecognized)"`, …) or `null`, and the
  `index:` entry in `evidence` qualifies it the same way, as `name[category]`. A finding
  on a pooled `"(other)"` cell also carries `members`, the frozen list of categories
  folded into it.
- `detector` is baseline, zero-collapse or expectation; `direction` is up/down for value
  movement or loss/gain for coverage. `cause` is described above.
- `first_day` is the triggering UTC day and `detected_day` when the detector confirmed it.
  `first_seen` is the start of `first_day`. `last_seen` is the `evaluated_at` of the last
  run that published the finding open, or of the run that resolved it. `observed` holds the trigger value and counts,
  with optional watched-input coverage; `baseline` carries the range and optional window
  and sample count. Coverage findings can add `unrecognized` or `input_held`.
- `evidence_class` is always `inferred`: the values are observed, that they form a shift
  is the detector's inference. `owner` and `next_action` are always `null`; obs never
  assigns the decision.
- `possible_explanations` are co-occurring records, not causal proof. Each has a `kind`
  (`harness_version`, `model` or `instruction_commit`), the `harness` (null for an
  instruction commit), a `day` and a `text`. `explanations_complete` is `false` on every
  finding of an evaluation in which any context lookup (git log, the tasks registry)
  failed, whichever finding it would have served; detection is unaffected.
- `derived_id` is a SHA-256 over the series, detector and `first_day`, the same on every
  run. The first time an episode is published its `id` equals its `derived_id`. A
  published `id` is never reopened: a reopened episode gets a fresh `id`, with `reopens`
  naming the one it reopens, and the earlier resolved entry stays as it was.

`resolution`, `resolved_at` (when the resolution was published) and `resolved_day` are
null while the finding is open.

| `resolution` | Meaning | `resolved_day` | `superseded_by` |
| --- | --- | --- | --- |
| `recovered` | The series had two evaluable days in a row back in range. For `zero-collapse`, any nonzero day counts as in range. | The second of those days. | null |
| `acknowledged` | A configured break accounts for the change. | The break's day, or the detection day when the break came before the change was confirmed. | null |
| `revised` | The evaluation no longer yields this episode, because the indexed evidence or the drift configuration changed. | null | The `id` of an open episode with the same series and detector, or null when there is none. |

A consumer follows these rules:

- The view is stale three hours after `evaluated_at` (an hourly timer, a 45-minute run
  limit and margin). A missing or unreadable file is reported as such, never as no drift.
- Key state on `id`. Clear an item only when its `id` appears in `resolved`, or when it is
  absent from a view that is fresh and `complete`. Otherwise keep the items already shown
  and mark them stale.
- When `coverage.cold_start` is `true`, publication history was lost: treat every `id` as
  new rather than matching it against ones seen resolved before.
- Drift is a notice about the measurements, never an alert about an agent.

### Publication state

`drift_state.json` (schema 1) is private state that `obs drift` keeps between runs so a
published ID stays stable. Consumers read `drift.json`, never this file; within obs, `obs dashboard review` counts
publications and resolutions from it. It is one
object, `{"schema": 1, "records": {…}}`, with one record per derived ID:

| Record field | Meaning |
| --- | --- |
| `derived_id` | The record's own key. |
| `published_id` | The ID in the published view: the derived ID at generation 0, then the SHA-256 of `<derived id>:<generation>`. |
| `generation` | 0 when first published, one more at each reopening. |
| `status` | `open` or `resolved`. |
| `first_day` | The episode's first UTC day. |
| `first_published_ms` | When this generation was first published. |
| `resolved_at` | When this generation was published as resolved; null while open. |
| `display_until` | When the resolved finding leaves the view (24 hours after `resolved_at`); null while open and after it has left. |
| `reopens` | The previous generation's published ID, or null. |
| `finding` | The finding as last published; removed once its display ends. |
| `previous` | Resolved findings of earlier generations still on display, each `{finding, display_until}`. |

Times are UTC milliseconds. Only an episode that is open when first seen creates a
record. A resolved record outlives its display, so a later reopening still gets a new
generation. Reopening sets the record to `open`, restarts `first_published_ms` and moves
a resolution still on display into `previous` unchanged. Records whose `first_day` is
before the configured `evaluate_from` are deleted. An incomplete evaluation leaves the
file as it was.

A missing file means no earlier publication: the run starts empty and reports
`cold_start` true under `coverage`. Invalid JSON fails with `unreadable
drift_state.json`, and anything but an object with schema 1 fails with `unsupported
drift_state.json schema`. The fields of a record are not checked. Deleting the file
restarts every generation at 0, so an episode that had reopened returns under its
derived ID.

Publication is local state, not a new task workflow or a repair of source evidence. To
investigate, compare the affected cell's denominator and coverage, its watched
raw/effective inputs, the baseline dates and applicable breaks, then co-occurring
changes. Refresh the index explicitly when collection is stale; replay before drawing
conclusions from a changed catalog. Do not call acknowledged or unavailable data
performance-verified.
