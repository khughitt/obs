# Outcome measures and review records

Type: guide, data model; document types 1. Use `obs outcomes` to measure
review rounds, follow-up work and reopens. Report payloads and note grammars
are currently unversioned; [outcome report data](outcomes-data.md) gives their
fields. Attribution uses `authorship-v4` and `claims-v4`.
Stored reviews use review-record v1 or v2, decisions use schema 1 and new
judgments use [followup-rubric-v4](rubrics/followup-links-v4.md). See
[evidence](evidence.md#reviewed-bytes) for authorship limits and
[reports](reports.md) for usage, cost and timing.

## Run an outcome report

Use [`obs index`](operations.md#index-and-replay) to refresh the local index.
Reports, overrides and skill exposure read an existing index without migrating it.

```sh
obs outcomes report --since 30d --json
obs outcomes overrides --since 2026-12-06 --until 2026-12-12 --json
obs outcomes skill-exposure --since 2026-12-14 --until 2026-12-20 --json
```

## Outcome sources and measures

| Evidence | Derivation and limit |
| --- | --- |
| E0 | Observed/unresolved writes and claim-based production proxies, per harness/model/effort; unknown configuration stays unknown. |
| E1 | Recorded review notes when available for a series, otherwise inferred relayed review/acceptance evidence; one source per series. |
| E2 | Recorded concerns or judged follow-up links, separating defect/change/extension and absent links. |
| E3 | Reopens within 30 days of a task's first eligible done; later lifecycle events do not reset that anchor. |

| Measure | Unit |
| --- | --- |
| M1 | Revisions before acceptance of a complete review series; unaccepted series are censored. |
| M2 | First-round findings by severity rank, with unknown labels separate. |
| M3 | Findings by review round and rank. |
| M4 | Tasks with post-close defects and their linked defect counts, from follow-ups created within 30 days after the task's first eligible close, without task-to-commit exposure adjustment. The defect count is defect follow-up links, so several reports of one fault each count; the task count takes a task once. |
| M5 | Post-close changes and extensions, kept separate, over the same 30 days as M4. |
| M6 | Reopened tasks and excluded commit-recovery reopens, over complete 30-day windows. |
| M7 | Claimed important/minor addressed/deferred dispositions at flow closure, with missing/unparsed verdict coverage and `review_deferred` planned children, whose verified gate defers their review to the parent's whole-branch review (counted apart: no review, so no dispositions). A gate counts as `review_deferred` only when flows' parser reads it as a deferral (exactly `review: deferred to <task-id>`, `reviewer: none`, fields `checks`, `review` and `reviewer` once each); any other deferral attempt is `unparsed`. `review_covered` likewise counts apart a consumer project's task whose gate relies on the combined review its primary task holds (exactly `review: covered by <task-id> impl <n> sha256:<hex>`, `reviewer: none`, the same fields, and a leading `tree:` token); the dispositions stay with the primary, so one combined review is counted once, and the primary is not read. Any other coverage attempt is `unparsed`. |

Claim attribution is an inferred execution proxy, cross-checked against write
attribution. Authorship-v4 screens placed/active sessions and unresolved writes;
absence of an observed write does not prove absence of a writer. The task's own
spec/plan and historical document exclusions remain outside implementation scope.
Several producers or incomplete evidence can leave a factor unassigned. Report
retained/total units, mixed/several/unknown classifications and cross-check agreement
beside comparisons, rather than treating all unattributed work as one model.

Comparison cells carry exact sum and n; fewer than five units carry no rate.
A compared value retaining less than half its units is suppressed, as are relevant
unassigned strata. Current M1–M3/E1 measures and comparisons remain unvalidated,
as the 2026-09-29 validation found. M4 and m4_defective show under
validation-2026-12-11: hand-checked followup-rubric-v4 defect links held for 23 of
25 predictions, with several reports of one fault of one task counted as one
prediction, a Wilson 95% lower bound of 0.750 against the required 0.7. The report
holds both back as unvalidated E2 whenever the index's latest derivation made its
links under another rubric label, a stale index and a later rubric included, until
that label's defect links are hand-checked to that bound. Recorded concerns were not part of the check; their precision and defect
recall remain unmeasured.
Historical validation evidence is private; removing it changes neither identifier
nor suppression map. These observational comparisons establish no causal effect.

`outcomes report --since DATE --until DATE --cohort --units` selects a frozen
cohort when both bounds are supplied; until includes the entire UTC day. M4–M6 and
the `--units` rows (JSON only) leave out tasks whose 30-day window is incomplete, so a
recent window can read `tasks=0` for them while M7 counts its closures. The report
states that rule with the number of tasks it admits, and lists the selected closures
still pending apart: by the UTC day they mature in text, one row each in JSON. An
empty M4 says nothing about quality.
A stale derivation fails and requests `obs index`.

`outcomes overrides [--project PREFIX] [--since WHEN] [--until WHEN]` counts
eligible `done` closes per UTC Monday week and project (linked projects included),
reading the index read-only:

- `blocked_overrides`: tasks with an `arm: flow-default <dash> override: <reason>`
  note (matching flows' `trial-arm` separators `—`, `–`, `--` or `-`) after at least
  one `gate:` note, with task ids, last gate and full override reason text.
- `start_overrides`: tasks with a `flow-default` override note and no prior `gate:`
  note (kept out of flow from the start), counted apart from blocked overrides.
- `ungated`: flow-run closes (having at least one gate past `scoped`) without a
  `flow-default` override covering the last gate whose last gate before close is
  not `verified`, excluding valid document closes (`closeout: document <ref> —
  revision: <40 hex>` after `designed`) and closes covered by a non-lane parent's
  combined review (`gate: verified` or accepted `review: impl` at or after the
  child's last gate). Closes carrying a non-`flow-default` override increment
  `coverage.other_trial_overrides`, which excuses no unverified close from `ungated`.

Multiple eligible `done` closes of one task in the same UTC week collapse to its
latest in-window close in that week, preserving all override reasons in order.
Open, dropped, recurring and ambiguous closes are excluded. Coverage reports
`closed_tasks`, `flow_run_closes`, `covered_by_parent`, `document_closes`,
`other_trial_overrides`, `missing_records` and `stale_records` (present in-scope
closed records indexed before `evidence_version` 12, which lack indexed override
and document-closeout events until `obs index` refreshes them).

`outcomes skill-exposure [--project PREFIX] [--since WHEN] [--until WHEN]` groups the
flow-run units closed `done` in the window by the revisions of the flow skill they ran
under. Use it to compare work before and after a skill change: a task that began before
the change can close after it, so the close date alone puts work in the wrong group.

- **Revision.** `SKILL.md` in the flows project's `skills/flow` carries a stamp, and a
  session that loads the skill keeps it in its transcript. The stamp's `inputs` digest
  identifies the text of the whole skill directory, apart from `steps/`. The history of
  the registered flows checkout names the first commit that carried each digest. A
  digest no commit there carries, such as an unmerged draft, stays listed without one.
  Other rendered skills carry the same kind of stamp. A stamp counts only where the text
  before it names the flow skill, and `other_stamps` counts the lines with any other.
- **Attribution.** Each `gate:` note names the session that wrote it. The latest stamp in
  that session at or before the gate is the gate's revision. The stamp and its time are
  observed, the note's session is claimed, and the match between them is inferred.
- **Grouping.** A unit is `one`, `multiple` or `unknown` by the distinct revisions of its
  gates up to the close. `complete` is false when any gate lacks a revision, so a `one`
  unit with a gap may have run under another revision too.
- **Gaps.** A gate without a revision keeps its reason and is never placed by date:
  `no_session`, `session_not_indexed`, `transcript_missing`, `no_stamp` or
  `stamp_after_gate`. `no_stamp` covers all work before 2026-12-06, when stamps began, and
  any later session that shows no flow stamp.

The digest is the revision at load time. A session reads the skill's step files later,
from the checkout as it then stands, so a skill change during a session is not seen
until the skill is loaded again. A session that prints another revision of `SKILL.md`,
which happens in the flows project itself, can be read as having loaded it. A line that
shows two revisions, such as a diff, is counted in `mixed_lines` and not used.

The command also reads the transcripts of the listed units' sessions. It takes only the
digests and times from them.

## Review and concern note records

A review note has exactly this parseable form (fictional reviewer shown):

```text
review: impl round 1 — verdict: accept; findings: P1 0, P2 2; reviewer: codex/example-model
concerns: demo-000001 defect — the earlier completed work missed its required case
```

Review fields are artifact (spec/plan/impl), positive round, verdict (revise/accept),
findings (`none` or unique alphanumeric labels with nonnegative counts) and nonblank
single-token reviewer identity. Concern fields are canonical earlier task ID, kind
(defect/change/extension) and a nonempty explanation. Malformed grammars stay
unrecognized rather than silently contributing a valid round or link. These notes
record claims; they do not independently establish review quality.

An optional companion adds the affected stages, effective process and rubric
version to that review event's JSON detail under `regime`:

```text
review regime: impl round 1 — stages: demo=experimental,ops=pre-release; process: planned; rubric: early-1
```

Match by source task, artifact and round. Prefixes are distinct and sorted.
Identical companions give one attribution. Missing, invalid, ambiguous or
conflicting data leaves the review regime unknown and preserves the review
count. Join the existing effort assignment on the original task identity and
compare arms within the recorded regimes. Keep unknown attribution separate.
Rubric versions change when grading rules change.

For a maturity rollout comparison, use the same early-stage prefixes in both
30-day UTC windows around activation. Select closed tasks from the task events
and use attributable activity from the existing work report for active time per
task. Count only reviews classified as independent. Report unmatched activity,
unclassified reviews and retained flow-trial units alongside each window. This
is a diagnostic comparison, with no rollout admission threshold.

### Which revision did a recorded review cover?

After a successful `obs index`, read the optional `revision` object in the
review event's `task_events.detail`. For reconciled outcomes, use
`obs.outcomes.report.review_revisions(conn, task_id)` on the same index.
It follows the claimed round's note locator, returns one reading per
(task, artifact, round) in note order, and counts `bound`, `unknown` and
`conflict` addresses. For example, with an open read-only connection,

```python
from obs.outcomes.report import review_revisions

for row in review_revisions(conn, "demo-000001")["rounds"]:
    print(row["artifact"], row["round"], row["revision"])
```

A `bound` reading carries the stored `ref`, the recording `mode` and UTC
instant `at`, plus `source.name` and `source.sha256` identifying the task
attachment and its exact observed bytes. These are claims about the review.

| Artifact or mode | What the record supplies |
| --- | --- |
| spec or plan | A bound file with repository, path, blob and SHA-256, plus repo and commit when supplied. |
| impl | A covered tree, including any secondary repository commits and trees and any attachment names and digests. The primary tree by itself gives no repository, coverage policy, commit or diff base. |
| relayed impl | The covered tree and a separate `relay.source` and `relay.commit` explicitly recorded by the producer. |

The selected task copy must list both `review-<kind>-<n>.json` and
`round-<kind>-<n>.json`. The stored review must pass the vendored flows
review-record v1 or v2 contract and match its address. The reservation must agree
on the address, review input digest and reserved revision (repository,
path and blob for files, the full reference for trees). The producer's
rendered review note must match exactly once across the verified history
returned by `tasks show`. Even a second round prefix with an unparseable
verdict prevents binding. A reservation alone creates no event.

Missing or unreadable evidence, an invalid review, or an absent revision
field leaves the revision unknown. A conflict also gives no revision.
When a complete listing loses a task, its events remain historical and
the outcome reader reports unknown until it returns. A failed history read
fails collection and withholds previously bound revisions. Rival prefixes
visible inline or in declared, hash-matching segments can still establish
conflict even if a count is wrong or another segment is missing. Partial
reads never add verdicts. Restore the declared segments and rerun the index
before using it. Attachment and segment bytes participate
in refresh even when the task timestamp is unchanged. Existing rounds,
verdicts and aggregate measures retain their definitions. Inferred matches
and historical reconstructions stay separate. A later verified gate cannot
supply a missing revision. The reader does not check out the referenced
objects or verify what the reviewer examined.

Use `obs.outcomes.report.review_evidence(conn, task_id)` for the same addresses
with a separate `review_evidence` reading. Only bound reviews supply findings.
Each includes its ID, kind, original severity and the last disposition in
attachment and event order. The source names the set, its SHA-256 and
zero-based event index. A null disposition is pending only if the set history
is readable. Missing evidence gives unknown and contradictions give conflict.
Either withholds all dispositions for the affected round. Neither removes
the reviewed revision. Decision files participate in refresh independently
of task timestamps.

The two [authorship measures](evidence.md#reviewed-bytes) in a bound reading
are independent. Use `review_coverage(review_evidence(conn, task_id)["rounds"])`
from the same module to count the same addresses under both labels. The
totals include unbound addresses as unknowns. Overlap counts rounds with
both results once.

- **Exact author** (`author`) identifies one observed writing session. Its
  per-call model or effort may be null. Each pointer identifies a path,
  resulting digest, call, transcript span digest and physical line pair.
- **Model estimate** (`model_estimate`) reports agreement across the writing
  sessions' turns. The `includes_unlinked_changes` flag and corresponding
  coverage count mark estimates that rely on a completed change without
  a linked call. Never count an estimate as an observed author.

Both readings describe the indexed snapshot. The reader never accesses a
working tree or transcript. Incomplete collection or an incompatible version
withholds credit. No result changes M1–M7 or interval attribution.

For a comparison of older labels use `obs.evidence.outcome_notes.canonical_severity`.
It trims outer whitespace and folds ASCII case. Critical includes High, P0
and P1. Important includes Medium, Moderate, P2 and must-fix. Minor includes Low
and P3. Other labels remain unknown. Counts retain their original labels.

To measure demand, record each distinct question once with its analysis or
decision, consumer, revision used, extra inputs needed (such as a diff base)
and whether the answer changed or remained unresolved. Repeated index builds
and the number of stored rounds measure no such demand.

## Follow-up judgments and failures

Export with `obs outcomes candidates --out candidates.jsonl`; apply the current
[rubric](rubrics/followup-links-v4.md), then import with
`obs outcomes judge --input judgments.jsonl`. Candidates contain both tasks' titles,
bodies and created/started/completed/closed times, the follow-up's first three notes, and the
concerned task's spec, plan, references and notes with their times (lifecycle markers
and retention or attachment bookkeeping left out). They contain private task text.
The rubric records a defect only after an evidence check against the earlier task's
repository history and review records, which the export does not carry.

A JSONL judgment has exactly followup, concerned, kind, rubric and judge. Both IDs
are canonical, distinct task IDs; kind is defect/change/extension/none; rubric on
new input is followup-rubric-v4; judge is a nonempty string. All five fields are
strings. Extra/missing fields, self-links and invalid kinds/IDs/rubrics fail before
any append. Latest judgment for a pair under the current rubric wins; none prevents
re-export but creates no link. Older stored rubric rows remain history.

Judgments append privately to followup-judgments.jsonl under state; the next index
run derives links. An edited or torn ledger fails candidates/judge/index until
repaired, preserving its path/line diagnostic. Candidate export is explicit and
refuses symlinks. `outcomes_failed` and `report_failed` name command failures;
a missing current index or stale derivation is a prerequisite problem, not zero work.
