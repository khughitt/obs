# Metric drift

Type: guide, data model; document types 1. This describes the metric catalog,
daily cells, deterministic detectors and publication. Catalog and cell formats
are currently unversioned; published drift and publication state use schema 1.
Related: the [published findings model](findings.md), [reports](reports.md) and
[collection procedures](operations.md).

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

The findings model defines each published series/detector/baseline/observed/cause
field. Derived IDs depend on series identity, detector and first day. Publication
keeps a separate generation and published ID: reopened episodes receive a fresh ID
and reopens points to the previous one. Resolved findings remain displayed for
24 hours; a visible prior resolution can coexist with a reopening. Recalculation
can resolve an old finding as revised and link its replacement through superseded_by.
These transitions retain their evidence class as inferred.

### Publication state

`drift_state.json` (schema 1) is private state that `obs drift` keeps between runs so a
published ID stays stable. Consumers read `drift.json`, never this file. It is one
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

Malformed or unsupported drift_state.json fails visibly. Publication is local
state, not a new task workflow or a repair of source evidence. To investigate,
compare the affected cell's denominator and coverage, its watched raw/effective
inputs, the baseline dates and applicable breaks, then co-occurring changes.
Refresh the index explicitly when collection is stale; replay before drawing
conclusions from a changed catalog. Do not call acknowledged or unavailable data
performance-verified.
