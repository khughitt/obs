# Hyper/Pi trial data

Type: data model; document types 1. This gives the fields and validation rules of the
trial's v2 snapshot (`trial.json`), its v2 case manifest (`cases-v2.json`) and the
`schema_version` 2 report. The [trial guide](hyper-pi-trial.md) explains how to run the
report, prepare evidence and interpret quota and yield.

## Notation

Every listed field is required. Extra fields are kept but not checked, except where a
rule below refuses one. A `?` after a type allows null.

| Type | Value |
| --- | --- |
| text | Nonblank string. |
| time | UTC `YYYY-MM-DDTHH:MM:SSZ`, with an optional fraction of a second. |
| count | Nonnegative integer. |
| number | Nonnegative finite number. |
| commit | 40 lowercase hex digits. |
| digest | 64 lowercase hex digits. |
| ref | Exactly `{path, sha256}`: a path below the snapshot's directory and the file's digest. |
| list, object, boolean | As in JSON. |

### Unknown values

Null means either "does not apply" or "not known", and `coverage` tells them apart. It
is an object that maps a field name to a nonblank reason. These fields need such a
reason when they are null:

| Record | Fields |
| --- | --- |
| attempt | `ended_at`, `output_ref`, `intervention_minutes`, `quota_blocked_seconds`; a worker also `creator_models` and `creator_evidence_ref`; a curation worker also `records_examined` |
| session | `ended_at`, `model_observed`, `effort_observed` |
| judgment | `reviewer`, `material_defect`, `critical_defect`, `same_family` |
| ordinary review | `material_defect` |
| review member | `reviewer_model`, `reviewer_evidence_ref`; a scoped one also `closure_ref` and `base_output_ref` |
| meter reading | `value`, `precision` |
| window | `granted` |
| review block | `isolation_ref` |

## Case manifest

| Field | Type |
| --- | --- |
| `schema_version`, `seed` | count; 2 and 53512 |
| `trial_id` | text; the snapshot's own |
| `cases`, `calibration`, `configurations` | list of the records below |
| `rubric_ref`, `author_key_ref` | ref |
| `worker_order` | object: case ID to the five workers in their seeded order |
| `review_pairs` | object: case ID to an object of worker to its two seats, in order |

The report accepts one manifest, whose digest is pinned in the code.

**Case:** `case_id`, `category` and `difficulty` (text); `input_ref`, `acceptance_ref`,
`environment_ref`, `verification_ref` and `allowed_actions_ref` (ref);
`repeat_selected` and `pilot_selected` (boolean). There are 6 `implementation`, 3
`scoping` and 3 `curation` cases. `difficulty` is `small` or `medium`. One case per
category is selected for the pilot. Two are repeated, exactly one of them
`implementation`.

**Calibration packet:** `packet_id` and `category` (text); `packet_ref` and
`creator_evidence_ref` (ref); `creator_models` (list); `known_critical_defect`
(boolean). There are five per category, and four in all have a known critical defect.
`human_label_ref` is refused.

**Configuration:** `configuration_id`, `harness`, `provider`, `model_requested`,
`effort_requested` and `account_id` (text); `manifest_ref` (ref). There is one for each
worker (`claude`, `codex`, `gemini`, `hyper-glm`, `hyper-kimi`) and each reviewer seat
(`judge-astra`, `judge-carbon`, `judge-opus`), each with its pinned model. The seats
share an account, harness and provider with `codex`, `gemini` and `claude` in that
order. The two Hyper workers share one account.

**Rubric and author key:** the rubric has a `criteria` object that maps each category to
its four criteria. The author key has `basis` `inferred`, the rubric's ref as
`rubric_ref`, and `labels`, one per packet: `packet_id`, `packet_ref`,
`known_critical_defect` and `decision`.

| Category | Criteria |
| --- | --- |
| `implementation` | Behavioral correctness; regression/verification adequacy; scope and project-rule compliance; maintainability |
| `scoping` | Fidelity to recorded human intent; evidence and explicit uncertainty; proportionate scope/dependencies; verifiable acceptance |
| `curation` | Evidence-backed disposition; preservation of unfinished work/authority; duplicate/staleness reasoning; actionable next state |

## Snapshot

| Field | Type |
| --- | --- |
| `schema_version` | count; 2 |
| `trial_id`, `revision` | text |
| `created_at` | time |
| `cases_ref`, `run_manifest_ref` | ref |
| `decoder_commit` | commit; must be the decoder this checkout pins |
| `obs_commit` | commit |
| `attempts`, `sessions`, `output_packets`, `checks`, `judgments`, `ordinary_reviews`, `meters`, `windows`, `review_blocks`, `invoices` | list of the records below |
| `coverage` | object |

`audits` is refused.

### Attempts

| Field | Type |
| --- | --- |
| `attempt_id`, `category`, `configuration_id`, `cohort`, `role`, `status`, `stop_reason`, `selection_reason` | text |
| `case_id`, `difficulty`, `corrects`, `repeats`, `judges`, `task_id` | text? |
| `input_ref` | ref |
| `output_ref`, `creator_evidence_ref`, `correction_findings_ref` | ref? |
| `started_at` | time |
| `ended_at` | time? |
| `intervention_minutes`, `quota_blocked_seconds` | number? |
| `records_examined` | count?; curation workers only |
| `creator_models` | list? |
| `coverage` | object |

`role` is `worker` or `judge`. `cohort` is `primary`, `repeat`, `pilot_only`,
`ordinary` or `calibration`. `status` is `complete`, `failed`, `abandoned`,
`interrupted`, `quota_blocked` or `unverified`.

- No attempt ends before it starts.
- `creator_models` and `creator_evidence_ref` are both given or both null.
- A worker uses a worker configuration, has `difficulty` `small` or `medium`, leaves
  `judges` null and is never in the `calibration` cohort. A controlled one (`primary`, `repeat` or `pilot_only`) has its
  case's category and difficulty and, unless it is a correction, its exact input.
- An `ordinary` worker leaves `case_id`, `corrects`, `repeats` and
  `correction_findings_ref` null.
- A case and configuration have at most one original primary attempt and one pilot
  attempt. A pilot attempt needs a case selected for the pilot, and a repeat needs one
  selected for repeats.
- A correction names its uncorrected primary in `corrects`, keeps that attempt's
  cohort, and gives `correction_findings_ref`. A repeat names its primary in `repeats`
  and has the `repeat` cohort. Each primary has at most one of each. Both use the
  primary's case and configuration and start no earlier.
- A judge uses a reviewer seat and names its target in `judges`: a calibration packet
  for the `calibration` cohort, otherwise a worker attempt whose review pair includes
  the seat. Its `input_ref` is the target's packet. Each seat judges a target once.
  It has the target's category and, for a worker attempt, its case, difficulty and
  cohort; for a packet, `case_id` and `difficulty` are null. It leaves `corrects`,
  `repeats`, `creator_models`, `creator_evidence_ref`, `correction_findings_ref` and
  `records_examined` null.

| Attempts | At most |
| --- | --- |
| Primary, pilot, repeat, correction | 60, 15, 10, 60 |
| Judges of calibration packets | 45 |
| Judges of worker attempts | 290 |

### Sessions

| Field | Type |
| --- | --- |
| `attempt_id`, `harness`, `session_id` | text |
| `parent_session_id`, `model_observed`, `effort_observed` | text? |
| `started_at` | time |
| `ended_at` | time? |
| `source_ref` | object: `ref` (text), `decoder_commit` (commit), `span_sha256` (digest) |
| `coverage` | object |

A session does not end before it starts, lies inside its attempt and uses its configuration's harness and the
snapshot's decoder. A parent session belongs to the same attempt. One session's
bindings cannot overlap. It can serve two attempts only when the later one corrects the
earlier, or when both are `ordinary`.

### Outputs, checks and judgments

**Output packet:** `attempt_id` and `packet_id` (text); `packet_ref` and `rubric_ref`
(ref). There is exactly one for each controlled worker attempt that has an output. No
`packet_id` is used twice, calibration packets included. `rubric_ref` is the manifest's,
here and in a judgment.

**Check:** `check_id`, `attempt_id`, `criterion` and `result` (text); `required`
(boolean); `evidence_ref` (ref). `result` is `pass`, `fail` or `unverified`, and the
attempt is a worker's.

**Judgment:**

| Field | Type |
| --- | --- |
| `judgment_id`, `target_kind`, `target_id`, `judge_attempt_id`, `basis`, `decision` | text |
| `reviewer` | text? |
| `rubric_ref`, `packet_ref`, `findings_ref` | ref |
| `scores` | object: criterion to 0, 1 or 2 |
| `material_defect`, `critical_defect`, `same_family` | boolean? |
| `unverified_requirements` | list of distinct texts |
| `coverage` | object |

`target_kind` is `calibration` or `attempt`. `basis` is `inferred`. `decision` is
`accepted`, `rejected` or `unverified`. A judge attempt has at most one judgment, on the
target and packet it was given.

### Ordinary reviews

| Field | Type |
| --- | --- |
| `review_id`, `attempt_id` | text |
| `final_output_ref`, `mapping_ref` | ref; the first is the attempt's own output |
| `scores`, `unverified_requirements` | as in a judgment |
| `material_defect` | boolean? |
| `unresolved_conflict`, `designated` | boolean |
| `members` | nonempty list, the review chain in order |
| `coverage` | object |

A member has:

| Field | Type |
| --- | --- |
| `kind` | text; `full` or `scoped` |
| `output_ref`, `review_ref`, `original_rubric_ref` | ref |
| `base_output_ref`, `closure_ref` | ref?; null for a full review |
| `reviewer_model` | text? |
| `reviewer_evidence_ref` | ref? |
| `reviewed_at` | time |
| `coverage` | object |

A closure file has `delta_ref` and `reviewed_delta_ref` (ref), and the lists
`closed_finding_ids`, `rechecked_criteria` and `remaining_finding_ids`, each of distinct
texts.

### Meters, windows, blocks and invoices

| Record | Fields |
| --- | --- |
| meter reading | `reading_id`, `account_id`, `pool_id`, `window_id`, `source`, `unit`, `direction`, `intervening_activity` (text); `attempt_id` (text?); `at` (time); `value`, `precision` (number?); `raw_ref` (ref); `coverage` (object) |
| window | `window_id`, `account_id`, `pool_id`, `kind`, `unit` (text); `start`, `end` (time); `granted` (number?); `reset_ref` (ref?); `coverage` (object) |
| review block | `block_id`, `account_id`, `pool_id`, `window_id`, `start_reading_id`, `end_reading_id` (text); `attempt_ids` (list); `isolation_ref` (ref?); `coverage` (object) |
| invoice | `account_id`, `currency`, `basis` (text); `period_start`, `period_end` (time); `amount` (number); `evidence_ref` (ref) |

| Field | Allowed values |
| --- | --- |
| reading `source` | `programmatic`, `manual` |
| reading `direction` | `remaining`, `used` |
| reading `intervening_activity` | `none`, `unrelated`, `unknown` |
| window `kind` | `fixed`, `rolling` |
| window and reading `unit` | `credits`, `percentage_points` |
| invoice `currency` | `USD` |
| invoice `basis` | `observed`, `claimed` |

A window and an invoice period end after they start and name an account from the
manifest. A reading has its window's account, pool and unit, and any attempt it names is
on that account. A block's two readings name no
attempt and are in time order, its attempts are judges on that account within those
readings, and blocks on one account and pool do not overlap. An account has one invoice
per period.

## What fails validation

An invalid snapshot is refused whole. The error is `<location>: <reason>`, where the
location is a path such as `$.attempts[3].status`. An error about an allowed value or a
relation usually names the list without an index, such as `$.attempts.status`. Besides the rules above, these are
refused:

- invalid JSON, a repeated key in one object, or a number that is not finite;
- a repeated ID in any list of records;
- an artifact that is missing, is not a regular file, is reached through a symlink, has
  a path outside the snapshot's directory, or does not match its digest. Refs inside
  JSON artifacts are checked too;
- creator evidence whose models differ from `creator_models`, or whose basis is not
  `observed` (Pi workers may use `convention`).

## Report

`--json` prints one object:

| Field | Contents |
| --- | --- |
| `schema_version` | 2. |
| `inputs` | `dataset_sha256`, `cases_sha256`, `obs_commit` and `decoder_commit`. |
| `calibration` | Reviewer calibration, below. |
| `rows` | Worker results and allowance, below. |
| `workflow_allowance` | The same groups split into `components` by account and role (`worker`, `correction` or `reviewer`), each with `attempts`, `usage` and `meters`. |
| `unallocated_ordinary_review_usage` | Review usage no task could be charged for, as components. |
| `paired_cases` | Per case, each worker's `first`, `corrected` and `repeat` decision, or null when there is no such attempt or its route is not `as_assigned`. |
| `worker_routes` | Per worker attempt: `configuration_id`, `status`, `observed` and `requested` (`model` and `effort`). |
| `controlled_review_coverage` | `rows`, `common_pair_cases`, `hyper_pairs` and `limitation`, a caution in words; [below](#review-records). |
| `controlled_reviews`, `ordinary_reviews` | One verdict per controlled or ordinary attempt, [below](#review-records). |
| `ordinary_review_coverage` | Counts of ordinary verdicts, [below](#review-records). |
| `ordinary_work_yield` | `cohort`, the Hyper `invoice`, the ordinary counts within its period and `invoice_per_accepted_task` (null when nothing was accepted). Without exactly one observed Hyper invoice the figures are null or absent and `coverage` says why. |
| `account_usage` | Per window: total use `U`, use by role in `roles`, `unallocated` and `coverage`. |
| `invoices`, `coverage` | Copied from the snapshot. |
| `overhead` | Judge attempts by `account_id` and `phase` (`calibration` or `controlled`): `attempts`, `outcomes` (counts by status), `elapsed_seconds`, `intervention_minutes`, `quota_blocked_seconds` and `usage`. |
| `attempt_usage` | Usage per attempt. |

**Usage** is an object keyed by token field. Each entry has `value`, or null, and
`coverage`: `measured`, `incomplete` or `declared_absent`. An incomplete one can carry
`lower_bound`, the part that was measured. In `attempt_usage`, an integer
`response_conflicts` is added when indexed copies of a response disagree; every measure
is then incomplete unless it is `declared_absent`.

**A measurement summary**, used for times, has `median`, `range` (lowest and highest),
`known` (values available) and `population` (values wanted).

**A worker route** has `status` and `observed`, a list of `{model, model_basis,
effort}`. `as_assigned` means the planned model and effort were seen, `drifted` that a
different one was, and `unknown` that neither could be shown.

### Calibration

`status` and each pair's `status` are `pass`, `fail` or `inconclusive`. A pair fails
when either seat accepted a packet with a known critical defect, or when their decisions
differ on more than one packet (`usable` minus `agreement`). It passes when it did not
fail and both verdicts are usable on every packet. Overall, calibration fails when any
pair fails, passes when all pass, and is otherwise inconclusive.

| Field | Contents |
| --- | --- |
| `seats` | Per seat: `usable`, `critical_false_accepts`, `author_key_agreement` (counts) and `author_key_disagreements` (packet IDs). |
| `pairs` | Per pair: `seats`, `usable`, `agreement` (packets with the same decision), `disagreements`, `criterion_differences` and `status`. `disagreements` lists packets with a different decision or defect flag, or scores two apart, so a passing pair can have several. |
| `eligible_configurations` | Per worker, the cases whose pair of seats passed. |
| `packet_reviews` | Per packet, each seat's review. |
| `coverage` | Empty on a pass, otherwise what it blocks. |

### Review records

A **controlled verdict** has:

| Field | Meaning |
| --- | --- |
| `attempt_id`, `episode_status` | The attempt and its status. |
| `review_decision` | The decision from reviews and checks alone. |
| `decision` | The decision to use. It is `unverified` without a passing calibration, unless a required check failed. A correction also needs a supported rejection of its primary. |
| `assigned`, `reviews` | The two seats, and each seat's review. |
| `judgeable` | Whether the attempt has an output. |
| `eligible_pair`, `complete_pair` | Whether both reviews come from verified, eligible reviewers, and whether both are also usable. |
| `agreement` | Whether a complete pair gave the same decision. |
| `raw_material_disagreement`, `material_disagreement` | Whether an eligible pair, or a complete pair, disagrees as `disagreements` above describes. |
| `check_conflict` | Whether an eligible reviewer accepted it although a required check failed. |
| `coverage` | Reasons the decision is not settled. |

A **seat's review**, here and in `packet_reviews`, has `judge_attempt_id`,
`judgment_id`, `model`, `decision`, `scores`, `material_defect`, `critical_defect`,
`unverified_requirements`, `same_family`, `eligible`, `usable`, and `coverage`, null when
it is usable.

An **ordinary verdict** has `attempt_id`, `task_id`, `category`, `configuration_id`,
`decision`, `episode_status`, `review_eligible`, `review_id` (the review used, or null)
and `coverage`.

**Ordinary counts** are in `ordinary_review_coverage` under `overall`, and per
configuration, category and route under `rows`, where null means all of them. They are
`attempted`, `review_eligible`, `accepted_episodes`, `rejected` and `unverified`
(attempts), `accepted` (distinct tasks, so it can be lower than `accepted_episodes`) and
`coverage`, the reasons for unverified ones with their counts.

**Controlled coverage** has three lists:

| List | Fields |
| --- | --- |
| `rows` | `category`, `configuration_id`, `cohort` (or `correction`), `worker_route`; counts `attempted`, `judgeable`, `eligible_pairs`, `complete_pairs`, `agreements`, `raw_material_disagreements`, `material_disagreements`; and `reviewers`, each seat's `assigned`, `completed`, `accepted`, `rejected`, `unverified`, `conflicting` and `missing`. |
| `common_pair_cases` | Cases where one pair of seats was assigned to several workers whose route is `as_assigned`, reviewed or not: `case_id`, `category`, `cohort`, `seats`, `configurations`, `outcomes` (decision by worker), `attempted` and `discordant` (whether the decisions differ). |
| `hyper_pairs` | Hyper attempts by pair: `seats`, `attempted`, `eligible_pairs`, `complete_pairs`, `raw_material_disagreements`, `material_disagreements` and `accepted_by_seat`. |

### Worker rows

There is one row per category, configuration, cohort, route, outcome basis and meter
pool.

| Field | Meaning |
| --- | --- |
| `category`, `configuration_id`, `cohort`, `worker_route` | The group. |
| `outcome_basis` | `first`, or `corrected` when a primary group has corrections; that row counts both attempts. |
| `attempted`, `accepted_first`, `unverified` | Counts of cases. |
| `accepted_after_correction` | Accepted cases once corrections count; null on a `first` row. |
| `episode_statuses` | Attempts by status. |
| `usage`, `usage_distribution` | Usage in total, and a summary per case for each token field. |
| `elapsed_seconds`, `intervention_minutes`, `quota_blocked_seconds` | Summaries per case. |
| `account_id`, `pool_id`, `unit`, `window_ids` | The meter; `pool_id` and `unit` are null when no window matches. |
| `U`, `U_bounds` | Allowance used. When it cannot be exact, `U` is null and `U_bounds` can give its lowest and highest value. |
| `Q` | Allowance granted; null when unknown or rolling. |
| `allowance_percentage_points` | `100 * U / Q`, or null. |
| `accepted_per_percentage_point` | Accepted cases divided by that, or null. |
| `allocated_subscription_dollars` | The invoice share that matches `U`, or null when invoice and windows do not line up. |
| `coverage` | The reason for each null among `U`, `Q` and `allocated_subscription_dollars`. |
