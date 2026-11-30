# Cleanup evidence

Type: guide, data model; document types 1. This covers cleanup report contract 1
and obs's interpretation of retention-1 records, checkpoints and operations, with
historical unversioned records/prose kept distinct. Related: [evidence](evidence.md),
[operations](operations.md) and the producer-owned
[retained lifecycle contract](https://github.com/khughitt/tasks/blob/main/docs/retention.md).

## Inspect without changing resources

```sh
obs cleanup --project demo --json
obs cleanup --pretty
```

Cleanup collects fresh Git/tasks evidence independently of the obs index. Project
selection resolves registered aliases; omission visits the captured project catalog.
The comparison checkout and its current branch are excluded from findings. Other
linked worktrees, local branches and recorded absent resources remain visible.

This command does not fetch, prune, harvest, unlock, delete, terminate processes,
repoint host configuration, refresh an index or modify a harness store. No assessment
is permission to remove a resource. Begin with one project: full task reads and
proofs can take tens of seconds, and unscoped collection can take minutes. There is
no total-run deadline or parallel collection option.

## Report contract 1

| Top-level field | Meaning |
| --- | --- |
| contract, host | Integer 1 and inspected host. |
| started_at_ms, finished_at_ms | Collection times, separate from recorded note dates. |
| complete | False when any source coverage diagnostic prevents complete collection. |
| projects | Captured roots, comparison refs, coverage and collection counters. |
| rows | Resource evidence and assessment, sorted by project/kind/identity. |
| retention_checkpoints | Dated checkpoint evidence, including tasks with no resource row. |
| retention_operations | Every parsed lifecycle phase and its source/proof status. |
| open_integrated_tasks | Unclaimed open leaf doing tasks with integrated post-start work but no associated present resource row. |
| diagnostics | Scoped collection/record/evidence diagnostics. |

A row has project, resource, tasks, claims, parks, retention, assessment, confidence,
finding, reasons, unknowns, removal_preconditions, next_owner, next_action and evidence.
Resource identifies kind/path/ref/head and present/absent/unknown observations,
comparison/status flags and integration reachability. Tasks/claims/parks retain
source facts or claims; retention carries parsed histories. Finding is a reporting
flag. Reasons/unknowns qualify the assessment; next owner/action are recommendations.
Evidence entries explicitly carry class, source, time and value.
Removal preconditions include ignored entries with unknown disposition, rather
than treating caches as automatically disposable.

| Assessment | Meaning |
| --- | --- |
| active | Associated open work or a verified live claim uses the resource. |
| review | Clean, unclaimed resource associated with open leaf doing work integrated after its latest lifecycle transition. |
| retained | Consistent affirmative recorded retention; owner responsibility alone does not prove use. |
| blocked_cleanup | Completed work has a present resource and an unresolved explicit cleanup blocker. |
| blocked_then_resolved | Claimed blocker/resolution history paired with observed absence. |
| suspected_omission | Completed integrated implementation with an unexplained clean present resource; low-confidence inference, unknown intent. |
| ambiguous | Contradictory evidence, unknown status, unverifiable claim, instability or invalid retention prevents judgment. |
| no_current_resource | Observed absence without a supported blocker/resolution sequence. |
| unknown | Insufficient proof, including record-only scratch/evidence or missing integration evidence. |

Confidence labels keep observed, claimed, inferred low/medium confidence and unknown
judgments distinguishable. Integration_evidence_missing and comparison_not_reachable
are actionable unknowns, not suspected omissions.

## Integration evidence and source failures

Ancestry alone is insufficient. A task-associated implementation witness must be
common to resource/comparison history, at or after an exact started note, with an
explicit integration claim. A no-ff carrier can identify the witness; record-only
tips need a named implementation commit or bounded span. Squash/rebase equivalence,
missing starts and insufficient timestamp precision remain unknown.

Effective comparison can use the matching origin-tracking branch when it is a
descendant of local comparison HEAD; otherwise local HEAD applies. A uniquely
supported post-start witness can associate an otherwise unowned divergent resource.
Locks alone do not establish retention intent. Tracked modifications or untracked
files prevent omission inference; ignored files remain unclassified obligations.
Submodule contents are not executed and leave a status coverage gap.

Git metadata, task/claim/resolution and status subprocesses have separate 10-, 30-
and 5-second deadlines, without retries. Exit 0 means successful requested source
collection, even with findings or no rows. Partial coverage exits 1; fatal errors
use cleanup_failed, and conflicting output flags exit 2. Scoped failures suppress
dependent inferences; a global claim failure affects every dependent row.
A retirement advisory is accepted only as the sole warning matching the catalog's
retirement record. Other task warnings remain coverage gaps.

## Retained records are dated claims

The [record schema](../vendor/lore/schemas/record.schema.json) and producer's
[operation](../vendor/tasks/schemas/retained-operation.schema.json),
[checkpoint](../vendor/tasks/schemas/retained-checkpoint.schema.json) and
[state](../vendor/tasks/schemas/retained-state.schema.json) schemas govern shapes.
Obs's vendored copies and its source-proof reader do not supersede their owners.

Identity is host/kind/path within a task. Format is historical-unversioned,
retention-1, unsupported-version or unknown. Strict JSON rejects duplicate keys
and non-JSON constants. V1 rejects unknown fields/versions and invalid conditional
fields; Boolean/string versions are not integer 1. Historical interpretation is
preserved without silently stamping a new version. Raw JSON is retained alongside
scalar projection and nested-field diagnostics; decoder recursion is invalid evidence.

A later malformed note blocks reliance on a predecessor it could supersede.
Unplaceable invalid notes create task-scope uncertainty. Current selects the latest
record per task/identity, not fresh inspection. Verification is the dated claim's
status; note time and collection time differ. Retention freshness remains unknown.
A verified-kept refresh preserves continuity only without an intervening release,
invalid or unverified record. Transfer/alias matching requires an earlier valid
receiver/successor and strict receiver-before-release ordering, including future
timestamps. It never establishes physical removal.

Scratch/evidence paths, hashes and manifests are not traversed or inspected by
cleanup. Their filesystem presence stays unknown. Container membership creates no
per-file observation here; independent exceptions retain their own histories.
Host pointers and process use are explicitly uninspected.

## Checkpoints, operations and acceptance

Historical checkpoint prose stays opaque claimed evidence, including any blocker
or cleanup assertion inside it. Write an ordinary cleanup blocker separately for
classification. Neither one host's checkpoint nor another task's container release
refreshes independent records. Missing provenance is never inferred from the by field.

V1 JSON checkpoints and operations require the closed producer schema and exact
logical note ordinal through tasks retained state --at. Named-ref reachability,
participant roles and complete counts must match their pinned bases. Missing or
unsupported reader output and unavailable/corrupt history remain unvalidated;
checkpoint_basis_unvalidated or retention_operation_unvalidated blocks reliance.
Pending operations block cleanup. Reconciliation validates the original coordinator
ref and exact ready publications before reporting a recorded reservation ended.
These are dated history/accounting checks, never current payload verification.

Ordinary tests use explicitly synthetic structural vectors. Producer acceptance
requires an explicit real binary and runs fresh histories inside test-owned Git,
HOME/XDG/registry/configuration boundaries:

```sh
TASKS_RETAINED_PRODUCER=/path/to/tasks just test-one cleanup.test_retained_live cleanup.test_retained_review_regressions
```

Without that override the producer cases skip; a skip is not release acceptance.
The live cases cover exact transfer/checkpoint sources, receiver publication then
reconciliation to unknown custody, separate/shared-records cross-project transfer
and wrong committed request-digest rejection. No captured host bundle is needed.
