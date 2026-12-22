# Hyper/Pi trial evidence

Type: guide; document types 1. This covers running the offline trial report, preparing
its evidence, and interpreting quota and yield. It uses the v2 snapshot, the v2 case
manifest and the `schema_version` 2 report, whose fields and validation rules are in
[Hyper/Pi trial data](hyper-pi-trial-data.md). Related: [evidence](evidence.md) and
[operations](operations.md).

The offline report reads a private, immutable v2 snapshot and one obs index
snapshot. The operator captures evidence with the native harnesses under the
applicable trial approvals and admission rules. The report has no model,
network or checkout operation.

## Run the report

Use a checkout hydrated with `just setup` and an index produced by its pinned
decoder. The report reads the existing index at the explicit state path (or the
normal obs state directory). Validation works before an index exists.

```sh
python3 scripts/hyper_pi_trial.py --dataset /path/to/trial.json --validate-only
python3 scripts/hyper_pi_trial.py --dataset /path/to/trial.json --state-dir /path/to/obs-state --json
```

The default format is human-readable. Exit 0 indicates valid input and a valid
report, which can contain unknown or inconclusive evidence. Invalid input,
missing index, or incompatible evidence returns exit 1. Use a new named
snapshot revision to add evidence. Keep the earlier bytes.

## Snapshot and evidence

Place `trial.json`, `cases-v2.json` and all referenced assets below one
portable root. Each reference contains a relative `path` and `sha256`.
The report accepts the frozen v2 case manifest approved for this trial. Its
digest is pinned independently of the runtime snapshot. The manifest freezes
worker order, two reviewer seats for each controlled cell, rubric, calibration
packets and a private inferred author key. Export worker and judge copies
separately and bind each initial and repeat attempt to the frozen case input.

The runtime snapshot records attempts, sessions, output packets, checks,
judgments, ordinary reviews, meter readings, windows, manual review blocks
and invoices. An attempt records its role, configuration, cohort and exact
target or correction/repeat relationship. A session binds
`(harness, session_id)`, UTC times, observed identity and `source_ref` with
a source pointer, decoder revision and indexed span digest. The report joins matching unsuperseded indexed file spans, including bound child
sessions. It reports conflicting response copies and incomplete or
declared-absent usage instead of treating stored zero as a measurement.
Non-Pi harnesses use per-day `field_presence` coverage (`applied:usage`). Pi
uses a per-turn rule for non-absent counters: positive stored counters are
measured when the indexed file passes the partial-tail, malformed-line,
usage-source and fork-origin checks, and stored zeros are unknown. A Pi session
with any unknown turn stays `incomplete` with a `lower_bound` summed over its
measured turns; declared-absent counters (`cache_write_tokens`,
`thinking_tokens`) remain `declared_absent`. Unresolved Pi fork origins leave
the affected charge incomplete. Fresh controlled attempts and scorer slots use
distinct sessions. Resume keeps the original slot.

The report records each worker route's model, `model_basis` (`observed`,
`convention` or `null`) and effort, keeping drift and unknown routes out of the
matched comparison for the planned configuration. In the index `turns.model`
stays null when Pi has no observed `responseModel`; in this report only, Pi
turns without an observed `turns.model` take `turns.native.requestedModel` as
model identity labelled `convention` (rendered with `[convention]`). Pi effort
stays unobserved, so Pi worker routes still read `unknown` (or `drifted` when
the model disagrees with the planned model). Gemini's frozen high model variant
supplies the comparison identity when the served model matches and Antigravity
has no separate effort observation.

Creator artifacts claim their basis and name the model response counts.
Calibration packets, non-Pi workers and all reviewer identities (controlled
judges and ordinary reviewers) require `basis: "observed"` backed by observed
indexed `turns.model`. For Pi workers only, `creator_evidence_ref` may carry
`basis: "convention"` verified against indexed Pi turns without relabelling them
`observed` (an `"observed"` creator claim does not verify against
convention-only Pi turns). A saved ordinary reviewer identity artifact includes
its observed basis, harness, session ID, times, model and normalized source
pointer. Include the observed paying `account_id` when available. The report
verifies the source against the index and preserves an unknown paying account
when that attribution is missing. It counts captured ordinary review responses
once, including records that cannot provide a quality verdict. Charge shared
responses with no unique task attribution in the unallocated review total.

A qualifying ordinary review needs complete criteria and required checks for
the final artifact. In a review chain, each `review_ref` receipt binds its
`output_ref`. For earlier artifacts include indexed `creator_evidence_refs`
with the same identity shape as reviewer evidence; for Pi workers only, an
earlier-revision creator entry may use `basis: "convention"` with
`model_requested` (and `model_observed` null or omitted). In the full receipt
record `open_finding_ids`. Each scoped receipt binds `reviewed_delta_ref`, and its
closure accounts for the findings still open from the previous member. The
delta is a unified diff of the saved base and output artifact bytes with headers
`base` and `output`, three context lines and unchanged line endings in the
artifact contents. Save the reviewed delta and use the same digest in the
closure. Each reviewer must be independent of the authors of the reviewed
artifact and the final artifact.

The report preserves model judgments as inferred and independent checks as
observed. For each controlled check set `criterion` to the exact command or
requirement in the frozen verifier and mark it required. Record both command
results separately and each remaining requirement. For a Markdown verifier
use each check bullet's text without the bullet marker. Controlled acceptance
needs two eligible reviews and all required checks. A failed required check
rejects the output. A missing review, missing check or unresolved material
disagreement leaves acceptance unverified.

Preserve the original verdict when evaluating a correction. Its findings
artifact lists the primary's corroborating `failed_checks` by check ID or
`material_finding_ids` present in both eligible reviewers' saved finding
artifacts. Every listed finding needs corroboration. Keep the packet's
actionable criteria and references. Calibration
reports paired agreement, criterion differences, critical false accepts and
diagnostic author-key disagreement. An accepted judgment is consistent when
every score is 2 and the review reports neither a defect nor an evidence gap.
A rejected judgment is consistent when it reports a material or critical
defect, even if it also names gaps. Without a reported defect, a rejection
requires a score below 2 and no named gaps. An unverified judgment is
consistent when it names a gap or has a score below 2. An internally
inconsistent judgment remains visible with its raw labels and is unusable. Raw
disagreements use the identity-eligible pair count. Complete-pair statistics
use only pairs with two usable verdicts.

## Interpret quota and yield

Use the paying account, pool, unit and reset window of each meter. Exact
bracketed consumption requires isolation and precise readings, with neither
reset nor unrelated activity between readings. Reconcile intermediate and
co-timed readings from episode and account captures in the same pool and
window. Rounded readings can support bounds.
Review blocks can establish reviewer usage for a closed, isolated interval on a
paying account. Shared totals with unknown role attribution stay on the account
once. A full workflow vector keeps original, correction and reviewer components
under their own accounts. Work done during a calibration-only snapshot can
appear as preparation overhead before any Hyper invoice. Invoice allocation
uses all known grants for the invoice period, including idle windows. Per-case
time and usage distributions include both original and correction costs. Record
unknown attention or blocked time as null with its coverage reason.

The ordinary-work yield uses the observed Hyper invoice period and distinct
accepted ordinary tasks attributable to that subscription. Attempt and
review-coverage counts retain earlier attempts and their unknown outcomes.
The controlled comparisons show assigned pairs and paired
disagreements. The reviewers differ across worker configurations and the same
pair can see a correction, which limits interpretation.
