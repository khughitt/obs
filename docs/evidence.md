# Evidence ownership and limits

Type: guide; document types 1. This describes what obs observes, how it joins
sources and which conclusions those sources support. Related: the published
[findings contract](findings.md), [operations](operations.md) and
[task profiles](postmortems.md).

## Purpose

Obs joins local agent execution evidence across registered projects. It helps a
person find stopped work, understand costs and review the outstanding action and
its owner. Its current tools record bounded observer events, index transcripts
and task records, report historical evidence, publish findings and build a dashboard.

An observation is evidence for a decision. It does not authorize execution,
transfer workflow responsibility or certify that an agent completed good work.
The task tracker remains the authority for task status, claims, parks and gates.
Obs reuses those records rather than creating another workflow.

## Source ownership

| Source or responsibility | Owner and obs's use |
| --- | --- |
| Harness transcripts | Harness-owned stores; obs reads them and keeps derived local index rows. |
| Task records, claims and parks | Tasks owns their meaning and writes; obs reads their timestamps and provenance. |
| Live sessions and normalized events | Relay owns adapters, liveness and the registry; obs records its reduced observer envelope. |
| Workflow expectations and gates | The applicable instructions and workflow own obligations; a claimed gate is recorded evidence. |
| Permission enforcement | The execution policy owns authorization; obs supplies evidence rather than enforcing permissions. |
| Installation, timers and host configuration | Operator-managed integration; this checkout installs none automatically. |
| Presentation | Obs supplies CLI reports and a static dashboard; other consumers may read its published findings. |
| Eval cases and verdicts | Projects own `eval-case` files beside code; obs validates them, appends verdicts to its private ledger and folds history ([Eval records](evals.md)). |
| Installed tools and the environment ledger | Installs belong to their projects and the operator; obs observes them with git and file reads and appends the observations to its own ledger, which is primary evidence ([Execution environment](#execution-environment)). |

Correlation, indexing, reporting and notification decisions run outside harness
hooks. The observer does only one bounded append. Obs never deletes or modifies
harness stores, repairs a producer transcript or infers permission to clean it up.

## Reviewed bytes

Collection checks pinned review inputs even on unchanged tasks. Documents
need an exact Git blob. Implementation reviews need a pinned base, reviewed
commit, covered tree and matching checkout. Count the entire projected delta
of 1–64 regular file additions or content edits. An unsupported change withholds
both answers. A historical implementation without a base stays unsupported.

For each file follow the unique parent carrying the same blob until its
introduction. A merge can carry an earlier edit from either side. Ties,
missing history and crossing into the base history withhold credit. Use the
observed task claim at introduction. Exclude the opening and commit seconds,
check every writer and require a unique eligible worker lineage. Unobserved
edits, incorrect Git clocks and missing local stores limit these observations.

**Exact author** requires one session and successful writes reproducing all
reviewed bytes. This identifies a writer in the available evidence. It cannot
establish sole intellectual authorship. At the current decoder pin, byte proof
supports Claude Code Write or a single unambiguous Edit against a pinned
implementation base. Read only verified indexed prefixes, up to 32 MiB per
subject. Allow five seconds per lookup and 30 seconds of decoder work per
collection. Queue unexamined work before retries.

**Model estimate** requires one observed harness and model across all eligible
writing sessions' turns in every relevant window. A completed unlinked Codex
FileChange can qualify. Set aside an unknown exec attempt only for one
strictly contained completion with the same complete normalized path set,
no overlapping contender and no command evidence in either table or the call.
The completion supplies no byte proof. Other unknown attempts block inference.

Each run clears published credit before changing inputs. A complete run
rechecks the evidence and publishes both answers with the success marker.
Verified byte proof can survive raw expiry while the indexed span and its
supporting facts still agree. The private cache is rebuildable. A partial or
interrupted run leaves both answers unknown until a complete refresh.

## Read the evidence class

| Class | What it establishes | Limit |
| --- | --- | --- |
| observed | A source event, indexed response, process probe or freshly read filesystem property | Only the property that source measures, at its recorded time. |
| claimed | A task note, park, gate or attributed statement | What was recorded; its speaker and source do not independently prove delivery. |
| inferred | A relationship, cost allocation, classification or episode derived from evidence | Depends on the named method, joins and available coverage. |
| expected | An obligation or next action under the applicable rules | What should happen, rather than proof that it happened. |

A matching tree fingerprint identifies a tree; it does not itself prove tests
ran or a reviewer was independent. A live process can accompany progress but is
not proof of progress. Missing evidence is unknown when collection or identity is
incomplete. Preserve source diagnostics beside counts.

## Qualified identities and joins

The durable session key includes the harness, such as `codex:<native-id>` or
`claude-code:<native-id>`. Tasks lifecycle notes can carry `harness_session` and
`harness_session_source`; those are provenance, separate from a claim's identity.
Historical `claude:` keys normalize to `claude-code:`. Antigravity task/session
reads use `agy:`. The transcript index covers Claude Code, Codex, Antigravity
and Pi CLI/RPC. Pi attempt bindings use `pi:<native-id>` and a timestamp span.
The task tracker currently supplies no native Pi lifecycle-note stamp.
The reduced observer also accepts OpenCode identities. Those are different coverage
surfaces, rather than a promise that every harness has every extractor.

An unqualified native ID needs known harness provenance. A conflicting qualified
key, arbitrary claim override or `sid:<pid>` alone does not establish a join.
Unknown model or effort stays unknown: the current host's settings are not history.
Task joins use the producer's canonical lifecycle evidence and current parks;
resume supersedes an old park. Ambiguous or incomplete relationships remain explicit.

### Park notes

The importer reads the parenthetical of a
`parked (waiting on <who>[, <reason>][; <recipe>][, decision <uuid>]): <next step>`
note the task tracker writes. The recipe is the declared run requirements, then the
estimate, then optional pin text, or dependency-wait clauses (`open deps: ...`,
`on decision <task>:<uuid>`), ending at the first `): `:

```text
parked (waiting on user, quiet; idle, tty, 40 min): <next step>
parked (waiting on user, quiet; idle, 35 min; pin main@e5feb249[src/(b).rs,src/a.rs]): <next step>
parked (waiting on user, review, decision 0451668e-c216-4339-873e-703205d87453): <next step>
parked (waiting on agent, dependency; open deps: aa-faedb2; on decision aa-faedb2:ea926ac3-2143-49fa-8766-332303564ef0): <next step>
```

- Requirements are the tracker's badges: `idle`, one of `tty`, `tty-preferred` or `wayland`,
  `user-present`, `records-exclusive`, `sessions-exited=<harnesses>`, `sessions-idle=<harnesses>`,
  `stop:<service>` and `host:<name>`. An unknown requirement, or a duration that is not last,
  makes the recipe `unrecognized_recipe`, as before, and leaves the estimate empty.
- `minutes` is the trailing `<n> min`. `needs` is set only where the requirements equal a
  historical recipe: `idle` gives `idle`, and `idle, tty` or the historical `headless` give
  `headless`. Any other requirement list reports no `needs`; the estimate is kept.
- Pin text follows the first `; pin ` (or is the whole recipe when the park has no
  requirements) and is read as opaque text. Dependency-wait clauses (`open deps: ...`,
  `on decision <task>:<uuid>`) and trailing `, decision <uuid>` links are likewise read
  as opaque metadata: never parsed, stored or reported, and never `unrecognized_recipe`.
  A watched path may hold `)`.
- The lifecycle command reader treats every value-taking option of `park` (including
  `--require`, `--pin`, `--on-decision`, `--decision`, `--decision-kind`, `--decision-origin`,
  `--decision-text`, `--artifact-repo`, `--artifact-path`, `--artifact-commit`,
  `--artifact-sha256`, `--by`, `--source`, and the historical `--needs`) as value-taking,
  so the task id after them still associates the command with the park.

## Transcripts, calls and responses

`obs index --help` describes incremental indexing, replay and source selection.
`obs join --help` describes the normalized task/session read. `obs ingest --help`
describes the bounded recorder. All are available through `bin/obs` without an
installed launcher.

`bin/session-logs` reads native transcripts through the pinned harness evidence
decoder. The reader applies its published role and turn policy to normalized
evidence; the `session-logs/1` format and classifier version remain unchanged.
The default index selects Claude Code, Codex, Antigravity and Pi and honors
their store overrides; `--harness` selects any one of them, and `stores.HARNESSES`
is the one list obs keeps. The reader requests the same harnesses at their declared
default roots, using the caller's `HOME` or the account home when it is unset.
The index's store overrides do not apply to the reader. Only Claude Code and
Codex roots become reader sources. Discovered Antigravity IDs let the reader
refuse those sessions even without an index entry. The pinned decoder publishes no
filename identity for Pi files, so the reader refuses a Pi session only once it is
indexed; before that, a Pi session id finds no candidate. The decoder client rejects
discovery responses outside the caller's accepted harness set.

The Claude Code, Codex, Antigravity and Pi index routes consume the pinned decoder's discovery,
path facts, headers and index events. HQ owns native layouts and filename/parent
conventions; obs selects projects and maps normalized evidence into its existing
tables. Archive bytes keep their original logical identity. A source failure and
a broken decoder protocol fail visibly rather than silently reducing the selected
population; complete-file transactions keep an interrupted file's prior checkpoint.
Each command owns one lazily started pinned decoder process and closes it on success or failure.
The shared extractor token `index-mapping-v2` invalidates unchanged native
checkpoints through normal file reparsing.
Supplied decoder dependencies remain a verification seam. The supported index routes
all use the common IndexClient and IndexAdapter, including postmortem calibration.
A caller that names a harness refuses a file
the decoder places elsewhere. The calibration roots an external Codex input at its
parent directory so the decoder can place it. Spend reads normalized Codex index
events and historical meters. The inventory in `tests/fixtures/codex_test_inventory.json`
maps the original native parser cases to frozen mapper assertions and meter tests.
The offline context-exposure study retired after it deferred live adoption.
Codex keeps its own session-role rule: a later subagent fact turns a known
top-level role into a subagent role, as Claude's does, rather than failing as a
conflict.

Failed Claude Code and Codex calls, and Codex commands with a nonzero exit, carry an
inferred `failure_mode`, `failure_kind` (agent, expected, environment, guard or user)
and `failure_basis` (diagnostic, harness, command_semantics or aggregate). The decoder
hands obs the failed text in memory; `obs.evidence.failures` reads it and drops it. No
command or output text reaches the index or its parser state. `unclassified` means no
rule recognised the failure: the rules abstain rather than guess, and a NULL kind means
the mode does not settle who was at fault: `path_not_found` never carries one, because a
probe for an optional path and a wrong guess read the same. A NULL mode on a failed call means it was not
labelled: a file read before the labels, a transcript now gone, or Antigravity or Pi,
whose failure text is not decoded. Shell calls and commands also carry `first_binary`
and `last_binary` (a fixed vocabulary, else `other`), `command_count` and, where the
harness states it, `exit_code`; `empty_result` says whether a result printed nothing.
A script's failed commands give its call one shared mode, `multiple`, or `unclassified`
when any part is. Codex text split over earlier output chunks is not carried, so such
commands can abstain, as can Codex's older `shell` tool, whose exit code the decoder
does not give as a command. Only the two ends of a very long line are read. A label is an inference with a measured error rate, published in
the failure-label report; it is not an adjudicated cause.

Codex message observations and terminal usage are independent: only usage closes a
turn. Human prompt bytes accumulate within that turn, and EOF publishes provisional
calls and injections without closing it. Explicit context-window observations can
backfill recent recorded turns; count-local snapshots keep their own nulls. Codex
question calls and assistant question suffixes contribute counts, without Claude's
recommendation scoring or dispatch-prompt rows. Generic shell, lifecycle, task and
review measurement remain consumer policy over declared normalized facts.

The checked client publishes Codex identity, usage-source and diagnostic metadata
only after both file and request terminals validate. The mapper keeps this metadata
in the existing top-level state keys and treats decoder checkpoints as opaque.
Completed execution calls release operation classifications; foreground late-run
roles retain the original 256-entry window. Session roles remain for the native
algorithm's uncapped late-launch associations, containing only role classifications.

Set `OBS_PI_SESSIONS` to replace the discovered Pi CLI/RPC store. Pi-durable
is outside this index route. Indexed response IDs name the owning session and
physical entry. Copies with verified ancestry share the parent's response ID.
Conflicting or unverified fork entries keep separate IDs and appear in
`unresolved_response_origins` and the indexed `applied:fork_origin` coverage.
Disagreements in indexed usage, identity time or effective selection under the
same response ID appear in `conflicting_response_ids`. The individual file rows
remain available for inspection.
Auxiliary usage and summaries can carry charges without adding assistant messages.

Pi context and uncached totals retain the decoder's normalized values and their
`applied:usage` presence. Cache-write and thinking breakdowns remain unrecorded
for aggregate metrics and calibration. The native counters survive as opaque
evidence. Requested model and effort stay in native evidence when effective
selection is unknown. Partial lines, missing counters and unresolved ancestry must enter
attempt comparisons as coverage gaps. Use explicit qualified session bindings
with the indexed file span and response times for trial joins.

HQ declares the Antigravity store root. `OBS_AGY_BRAIN` replaces that declaration
for an index run. The pinned decoder enumerates and parses the files. Mirror files
are excluded by the decoder's generic `copy`
label. A file's `side_inputs` fingerprint is part of its unchanged-file identity:
a changed summary fact starts decoding again from no checkpoint, even when the
transcript itself has not changed. Missing or unreadable summaries leave the role
and cwd unknown; a later summary update can recover them.

Measurement decisions over normalized Antigravity events are:

- Human turns require a nonempty user body and `user_typed` in the decoder's
  `origin_kinds` declaration (native evidence). Split wrappers do not remove human
  credit. Other user events receive no prompt or review credit and are counted
  by origin class. Claude's marker policy remains unchanged.
- A response-bearing checkpoint contributes usage and one compaction, with no
  assistant-message credit. The next response is after compaction. Its compaction
  event keeps the class unknown: no idle or pressure proxy is calibrated for it.
- A nonzero exit code or transport error marks a command failure. Preview
  truncation remains `tool_preview`; missing truncation remains unknown.
- Questions count, while recommendation scoring requires declared option labels.
  A non-response skill event contributes an inferred skill load, with no tool-call
  credit; any other non-response call is a protocol error.
- A known top-level Antigravity conversation is interactive by convention: the CLI
  does not distinguish headless entrypoints. Unknown role stays NULL, and root
  cohorts exclude it. Cost shares exclude unknown roles from both numerator and
  denominator and report `role_unknown_turns` separately.
- Cache-write and thinking counters are declared absent, rather than measured zero.
  Storage zeros never establish measurement. Every report takes the declared-absent
  set from the pinned declarations: the usage cohort shows the value as null with
  `token_input_not_recorded`; the cache report leaves its cache-write columns null; the
  cost report and the task profile leave a total null when it includes such a turn;
  calibration takes no text-token sample from a harness whose thinking is unrecorded,
  so those turns do not move any bytes-per-token ratio; the dashboard lists
  cache-write as a measure the harness does not record and nulls its cells. A report
  whose views read this set refuses to run without declarations. Declared composed
  context remains measured. Illustrative weighted usage remains Claude-only.

The index run report exposes unknown roles, skipped mirrors, side-input re-decodes,
and (for harnesses that declare `origin_kinds`; null otherwise) nonhuman user events
for each decoded harness. These diagnostics describe coverage, not a claim that
unknown events were human work.

Antigravity and Pi have no decoder reader profile yet, so `session-logs` refuses
their selection, harness stamps and sessions through one rule for every harness
outside the reader set; each message cites the maintainer's private tracking task
(Antigravity obs-b09712, with producer prerequisite hq-4f12db; Pi obs-cf54d7, with
hq-a58b1d). An explicit Pi file reads as an unknown format, because the pinned
decoder's format detection does not recognize Pi. Index coverage therefore does not
imply transcript-reader coverage. Antigravity spend is not yet qualified (privately
tracked as obs-7cd8ba); spend monitoring keeps its separate Claude Code/Codex
population.

Each session row carries two rule-based labels from `evidence/session_labels.py`,
which reads text during indexing and keeps only the label. `sessions.intent` comes from
the opening: the first human turn, or a Claude command record such as `/scope`, after
any configuration commands (`/clear`, `/model`, `/effort` and the like). Its values
are `take`, `pair`, `brief` (a prompt another agent wrote), `review`, `scope`, `next`,
`execute`, `question`, `idea`, `relayed-status`, `reply`, `quiet-window`,
`other-skill`, `other`, `test` (a probe, by working directory or prompt shape) and
`none` (no opening). These extend the 28-day first-prompt inspection's buckets
(hq-83c787) with the phrasing variants since. `sessions.outcome` comes from the first
two sentences, within 300 characters, of the last nonempty assistant text: `done`, `review-accept`,
`review-revise`, `scoped`, `filed`, `dropped`, `recorded`, `parked`,
`recommend-next`, `running`, `question` (the text ends with one), `other` and `none`.
`parked` also covers a request for the user's approval or decision, which is checked
before the review verdicts; `done` is skipped when the lead negates it.
The labels are only as good as these patterns. Their rule order settles a text that
matches several labels. A rule change bumps `session_labels.VERSION`, which is part of
the extractor stamp, so every file is reparsed. Rows from files not yet reparsed hold
NULL. A session restored from reader state saved before the labels (the spend readers
keep theirs across runs) keeps a NULL intent, and its outcome stays NULL until its next
assistant text. The labels mean the same for every harness, but only
interactive sessions open with a person's prompt.

The index keeps compaction evidence per event. It counts a Claude summary once and
joins its explicit idle notice by the decoder's boundary ID. A manual Claude trigger
remains unknown for idle/pressure reporting. Codex compactions set
`sessions.compactions` and `turns.after_compaction` and produce `compaction_events`
rows through the decoder route. Frozen native fixtures pin their classification.
The decoder publishes the facts (the event's own-session flag, turn
starts and turn contexts, each token count's occupancy, and the compaction's id and
embedded usage record); the index keeps the turn, its model, the last occupancy and one
pending row in its consumer state across incremental runs, and applies the thresholds
through `harness/_compactions.py`. Only the rollout's own session counts: inherited
parent records are excluded from those measurements. When a reason is missing, a gap of at least 30 minutes between responses
that bracket the event can indicate idle. Codex can infer pressure when the preceding
token count reaches 60% of its recorded context window. On resume, Codex can use
the usage attached to the compaction if it can match the recorded window to the
same turn and model. A pressure reading takes precedence over the gap proxy.
Other harnesses need their own calibration before applying a proxy. Missing or
insufficient evidence stays unknown.
Older indexed counts enter the unknown class until their sources are reindexed.

Indexing retains response and tool-call ownership separately. Codex can repeat a
response across rollout segments; live-session views and owner selection prevent
counting the same response as independent work. A session row from a missing file whose present moved copy holds the same session ID
and covers its turns, calls, turn ends and human turns is marked superseded by that
copy; strict turn-superset supersession takes precedence over an equal-turn moved
copy, and an unsuperseded continuation of the same session takes precedence over a
side-branch fork. Continuation and child relationships need their own evidence. Unresolved overlap remains a diagnostic,
not an invented parent or duplicated cost.

A tool's transport, process exit, returned error and truncation are distinct signals.
A wait or poll result does not inherit the final outcome of the operation it awaits.
Some harness calls do not record a truncation reading; a missing reading is not an
uncut output. Unsupported recommendation labels, failure classifications and other
pending measures remain unavailable where the producer does not record them.

## Curation runs

`obs report curation [--project PREFIX] --json` builds a read-only index at
query time. It needs Tasks and the registered Ops checkout with
`bin/curation last --include-runs` and `bin/doc-review --activity --json`.
The local session index need not exist. Pretty output shows three of these
measurements: `code.review`, `docs.review` and `tasks`. `as_of` is the UTC
observation time. A report reads one committed task tip per records checkout.
Projects sharing that checkout reuse tree listings and a batch of changed
task blobs. Each invocation reads fresh evidence. The live task lists, Git
history and Ops results can still reflect different moments.

**Claimed evidence.** Each row of `projects` preserves the Ops result.
`runs` contains one verified claim per project and run ID, including
superseded results and imports. A grouped invocation can have several rows.
Use `latest` for completion times and read each result’s scope, filters,
coverage and limits. A selection, partial pass or later recording date
cannot advance completion. The five keys are `tasks.whole`, `tasks.sample`,
`tasks.organize`, `docs.review` and `code.review`. A sample gives no whole
sweep credit. A filtered pass speaks only for its filter. The linked final
documentation note still supplies finding and resolution evidence to
`doc_findings`. Adding it to these runs would double count a review.

**Inferred activity.** For a readable history, each matching key in
`activity` gives a count, unit and observation window or a null count and
reason. Check `history` first. Missing records or failed verification leave
activity empty. `none` means no log. Inspect warnings, retirement, checkout
availability and automatic selection exclusions separately.

- For docs and code, count first-parent commits affecting maintained
  project content from the reviewed revision (exclusive) to the observed
  head. The Ops reader applies global and project path exclusions. This
  project-wide measure can include changes outside a review’s scope. With
  no completed pass the window spans available history. A missing,
  ambiguous or divergent reviewed revision or an unavailable checkout
  leaves the count unknown.
- For tasks, count currently eligible IDs that are new or materially
  different in committed records. Use the recorded revision or estimate
  it from the last first-parent commit at the snapshot time. With neither
  baseline a completed pass has unknown activity. With no pass, compare
  the previous 30 days or available history if shorter. Exclude arrivals
  created before the window, including imported old records.
- Start with open ideas, todo and blocked tasks. Exclude live or unknown
  claims, the curation log and documentation review bookkeeping. Samples
  use the current `curate` action. Organization counts unparented leaves
  outside parks and human waits, respecting a recorded tag. Unsupported
  filters return unknown. Changes to title, summary, body, status, priority,
  size, complexity, process, parent, dependencies, pieces or tags count
  once per task. Mass edits to these fields can dominate the count. Notes,
  receipts, stamps and review dates alone do not count. Closed tasks and
  reverted changes are absent from this net measure.

- `activity.tasks` has no matching key in `latest`. It counts the whole-sweep
  candidates since the newest unfiltered `tasks.whole` or `tasks.organize` pass,
  and leaves out tasks where only the parent or tags changed.

Counts overlap across modes. Compare like windows and units separately.
Pretty output colors a count by its size. The report schedules no work.

## Collection and validation limits

The index schema describes storage, while readiness describes whether a recorded
indexed span matches fresh file metadata. A readiness result is not a fresh hash of
the entire live or archived file and never authorizes deletion. [Cleanup reports](cleanup.md)
likewise distinguish recorded retention from current byte inspection.

Outcome comparisons are attribution proxies, not causal estimates. Measures whose
validation target is unmet stay suppressed, including the current review
measures; the follow-up defect measures show only while the index's links were
derived under the hand-checked rubric. Trial efficacy, reviewer independence, collection
completeness and installed-hook timing each require their own evidence. Curated
documentation does not establish any of those outcomes.

## Execution environment

`obs env show` reports one session's execution environment in four sections:
`harness`, `instructions`, `tools` and `declared`. `obs env diff` groups a window's
sessions by one component. [Operations](operations.md#execution-environment) covers
the commands, configuration and ledger. Every value is a leaf
`{value, class, basis, at_ms, reason}`. A known value has the class `observed`,
`claimed` or `inferred` and a null `reason`. An unknown value has class `unknown`, a
`value` naming the outcome (`unknown`, `not_observed`, `unbound`, `unstamped`,
`association_unknown`, `association_ambiguous` or `declared_unobserved`) and a
`reason`. Environment capture is groundwork for evals and replays; a difference
between two sessions is not a verdict on either.

### Evidence classes

| Value | Class and basis | Unknown when |
| --- | --- | --- |
| Harness, harness version | observed, `first_observed`, at the session's start | The decoder records no version: `not_recorded` (Pi and Antigravity) |
| Models and efforts | observed, `turns`: the distinct `(model, effort)` pairs with response counts, over `turns_unique`, so a response copied into a later file counts only in the first file that holds it | No response: `no_response` |
| Initial instruction pieces | observed, `first_response_anchor:assistant_record` (Claude Code) or `first_response_anchor:terminal_usage` (Codex) | See [Instruction pieces](#instruction-pieces) |
| Later instruction deliveries | observed, `later_delivery`, each with its record offset | As for initial pieces |
| Host binding | claimed `default_store`, `store_location_claim` | `unbound`, with the reasons under [Host baseline](#host-baseline) |
| Session stamp entries | observed, `session_stamp`, with the stamp's time and its distance from the session's start | The resolver's own reason (`missing`, `dangling`, `unreadable`, `unregistered_checkout`, `no_head`, `not_regular_file`), or `runtime_<reason>` for a runtime |
| Host baseline entries | observed, `host_baseline`, with the sample's time | See [Host baseline](#host-baseline) |
| Events during the session | observed, `host_sample` or `retained_reflog` | As for the host baseline, or `end_unknown` |
| Declared tools | claimed, `tools_note+activity_attribution` | See [Declared external tools](#declared-external-tools) |

A name the resolver could not find is the observed value `not_found`, not an unknown.
An index last written by an older build lacks the environment tables, and its tool
values read `not_loaded`.

### Instruction pieces

The decoder gives each injected piece `text_parts`: one `{sha256, utf8_bytes}` entry
per native text part, in native order, hashed over the part's exact UTF-8 bytes with
no normalization. A native text part is a string the record holds as one unit, such
as an instructions file's content, a skill listing, each string of a hook's
additional-context list, or each `input_text` block of a Codex message. A piece whose
value is neither a string nor a list of strings has null `text_parts`; the decoder
never hashes a JSON serialization. The piece's `bytes` column keeps its own domain, so
it can differ from the sum of its parts' `utf8_bytes`.

From decoder 27 a Claude or Codex piece also carries hq's `delivery/1` facts: its
native record identity, a Claude hook's event and, for a Codex `# AGENTS.md` message,
verified segments separating the user instructions from project documents. The client
accepts all four keys or none (an older pin) and requires the segments to cover each
part exactly. The index does not store them; only the Lore context capture reads them,
in one bounded decoder pass over its selected files.

Only an allowlist of `(harness, kind)` pairs is measured:

- Claude Code `instructions` (keyed by path), `skill_listing` and
  `hook_additional_context`;
- Codex `base_instructions` and `user_injection:# AGENTS.md`.

Claude Code's `prompt_snapshot` sections embed per-session values such as the working
directory and date, so their hashes could not group sessions; they and every other
kind are outside the environment. Antigravity and Pi sessions report the section as
`harness_not_allowlisted`.

A component key is `instruction:<kind>:<source>`, with a source under `$HOME`
written `~/…` (relative to the querying `HOME`). A piece without a source is
`<kind>:#<n>`, numbered among that kind's sourceless pieces in the session. Codex
sources give keys such as `instruction:base_instructions:session_meta`. A key's
value is the ordered list of its initial deliveries' part hash lists.

Initial pieces are those attached to the session's first response, or every piece in
a session with no response. The anchor that attaches pending pieces differs by
harness:

- **Claude Code:** the first assistant record of the first response. Each later
  assistant record of that response also attaches pending pieces to it.
- **Codex:** the terminal usage record that closes the first turn.

For both, a piece recorded between the first assistant output and the anchor's last
attachment reads as initial. For Claude Code, that is any piece before the first
response's last assistant record. For Codex, it is any piece before the first usage
record. The index keeps no offset for the record that opens a response, so these
cannot be told apart.

Unknown instruction values:

- `non_text`: a null `text_parts` in a file read under this build's decoder pin.
- `not_backfilled`: a null `text_parts` from an older decoder pin or an index without
  the column. A full reindex fills transcripts still on disk; the rest stay unknown.
- `boundary_unknown`, with detail `missing_seq`, `duplicate_first_seq` or
  `response_not_in_session`: the first response cannot be determined.
- `not_observed`, with reason `kind_absent` or `no_initial_piece` (and, in `diff`,
  `key_absent` or `other_harness`). An absent kind is not observed, never "not
  delivered".

**Decision: the hashes are kept as delivered-text identity; source attribution is
deferred.** They are the only per-session observation of the exact text an agent
received. Size cannot tell two same-size edits apart, and an installed revision says
what was available rather than what was delivered. Each part costs about 70 bytes.
Delivered bytes differ from source bytes: Claude Code strips HTML comments from
`CLAUDE.md` and `AGENTS.md` before delivery, so a delivered hash matches neither the
file nor its manifest digest. Matching a hash to a source revision needs a verified,
version-bound model of the harness's transformation. That model is harness format
knowledge, so it belongs to hq's decoder, and obs adds no `body_sha256` or
`source_sha256`. In the configuration-exposure contract's terms, a part's `sha256`
and `utf8_bytes` are a native piece's `delivered_sha256` and `delivered_bytes`.
A piece whose native boundaries could not be recovered is non-text, not partial.
`obs env show` prints hashes and sampled tool revisions side by side and claims no
link between them.

### Tool identity

A tool's identity is what the resolver observed, never a version string, and nothing
it resolves is executed. Sampling runs git, `tasks projects --paths --json` and, for a
stamp, `relay whoami --json`. Git itself runs a sampled checkout's own
repository-configured filters, such as hq's required `harness-state` clean filter,
because they are part of how it computes the checkout's diff; a failing required
filter makes that sample report `error`. A filesystem monitor, external diff or
textconv driver is never run. A checkout install is its registered project, location
(`main`, `worktree:<name>` or `submodule:<path>`), `head`, `dirty` and, when tracked
files changed, `diff_sha256` over `git diff --binary HEAD`. Untracked files set
`dirty` without being hashed (`untracked_unfingerprinted`). A file outside a
registered checkout is identified by realpath, sha256, size, `mtime_ns` and inode. A
configured runtime's identity is recorded beside its launcher. An executable listed in
`[environment].wrappers` with no configured runtime has an unknown runtime with reason
`wrapper_runtime_not_configured`. HEAD, dirty state and
resolution are dated observations. A retained reflog entry is shown as an event and
never used to fill the time between observations; a reflog can expire entries, so it
is not proof of continuity.

**Session stamps.** `obs env stamp` runs in a session's own tool shell. It observes
what that shell's PATH resolved each name to at that moment, keyed by the session
`relay whoami` reports. A stamp covers that one invocation only: not the session's
start state, and not other shells the session opened. A session may hold several
stamps. Nothing runs the stamp automatically, so a session that never ran it has no
session-bound tool identity; its stamps section reads `unstamped`.

### Host baseline

The host baseline uses the indexing host's samples around the session's start: the last at or
before it (`S₋`) and the first after it (`S₊`), each labelled `host_baseline`. It is
never the session's own environment and never counts as one. Nothing is asserted
about state between samples. Endpoint equality is unset if either endpoint has an
unknown identity.
Host samples and retained reflog events between the session's start and end are
listed as events.

A baseline applies only when all of these hold:

- the session's file was admitted from its harness's default store, recorded at index
  time as `files.store_origin = default` by the latest `obs index` run that read it;
- the file is not replayed;
- `S₋` exists and its host matches `files.index_host` from the latest index run that
  read the session's file.

Otherwise the baseline is `unknown` with one reason:

| Reason | Meaning |
| --- | --- |
| `root_override` | The file was indexed through an `OBS_*` store override. |
| `replayed` | The file was read from a replay archive. |
| `root_context_unrecorded` | The index holds no store origin for the file. Files indexed before store origins were recorded read this until an `obs index` run reads them again. |
| `index_host_unrecorded` | The file has a default-store claim but no indexing host. The next `obs index` that reads that file records it. |
| `start_unknown` | The session has no start time. |
| `no_sample_before_start` | No host sample precedes the start; nothing is backfilled. |
| `other_host` | `S₋` was taken on another host. An `S₊` on another host is shown with this reason and no entries. |

### Declared external tools

A task declares the external tools it uses with a note, `tools: jq, rg`, or clears
them with `tools: none`. A name matches `[A-Za-z0-9][A-Za-z0-9._+-]*`. The latest
valid `tools:` note at a given time is the declaration in effect, a claimed value with
history. A note that does not parse is indexed as `tools_malformed` and leaves the
previous declaration in effect. A spec declares tools through the task that links it.

A declaration binds to a session only through activity attribution. A stretch of the
session counts for task T only when it is the session's own active window on T
(between a start and its park, close or handoff, never a post-park continuation), has
T as its only candidate, and is not off-task. Off-task stretches are cut out, keeping
the window on either side. The postmortem coverage masks are not applied: they are
postmortem accounting of what a window's evidence covers, not evidence about which
task a stretch served, so a masked stretch can still carry a declaration. The
declarations in effect cut each counted interval into slices. For each declared name, the session gets every
observation of that name made inside a slice: its own stamps first, then this host's
samples labelled `host_baseline` (only when the baseline applies). A name with no
observation in its slices is `declared_unobserved`.

The `declared` section's outcome is one of:

- `declared`: at least one stretch counts.
- `association_unknown`: a source gap. Its reason is `session_unavailable`,
  `session_not_indexed`, `task_blocked`, `activity_snapshot_unavailable` or
  `call_targets_unresolved`.
- `association_ambiguous` (`several_candidate_tasks`): the session's windows have
  several candidate tasks.
- `no_association`: nothing counts.

### Comparing sessions

`obs env diff` compares values for equality only; unknown values form their own
groups. For `tool:<name>`, the compared value is the whole identity `show` displays,
including the runtime's, never one field of it. Two checkouts at the same HEAD differ
when only one is dirty or their `diff_sha256` values differ; two dirty only through
untracked files compare equal. Stamped sessions group by their earliest stamp, and
later stamps that differ are listed. Sessions without stamps are listed as
`unstamped`.

For `declared:<name>`, the value is the sorted set of identities stamped inside the
session's slices. A session that declared the name with only baseline observations is
listed as `declared_unstamped`. Other values are `not_declared` (claimed), the
inferred `no_association`, or an unknown association or `declared_unobserved`.
An unknown stamped identity keeps the comparison unknown, including when another
stamp has a known identity in the same slice.

Stamped and baseline values are never merged. `--baseline` adds a separate section,
labelled `host_baseline`. It groups the unstamped `tool:` sessions by their `S₋` entry,
and the `declared:` sessions without stamped observations by their baseline
observations inside the slices.
With `--from SESSION`, a `tool:` or `declared:` difference counts only when both
sessions have stamped values. Unstamped, unknown or baseline-only evidence on either
side is listed under `not_comparable` with its reason, never counted as a difference.
For other components, an unknown value on either side is also `not_comparable`.

### Deferred

- **Automatic coverage of every session.** It needs either a bounded session-start
  producer fact, which is relay's to design and may not become hook work in obs, or an
  instruction that has every session run the stamp, which changes shared instructions.
  Until then, the host baseline is kept and always labelled.
- **Version strings.** Getting one means executing the tool or trusting a package
  database's claim about a path. File identities stand in for them.
- **Source attribution of instruction hashes**, as decided above.
- **Out of scope:** tools run by explicit path; shell aliases, functions and command
  caches; other hosts' sessions and replayed archives, which get unknown with a
  reason; Pi and Antigravity harness versions; a typed tools field in tasks or flows.

## Normalized index decoding

The normalized index stream uses `defaults/1`: each file declares checked proof
attributes once, and each event carries only checked replacements. `IndexClient`
exposes recursively read-only defaults and sparse proof metadata (arrays are tuples),
with fresh declarations for each file/request. Normal iteration and index mapping
never expand the full proof table. Explicit diagnostics may call
`obs.decoder.index.expand_provenance(event, defaults)` to obtain fresh full proof
dicts and lists, preserving optional source attributes, literal refs and the pinned
decoder revision. Native field names and coverage keys remain opaque data.

The normalized mapping has one production copy in `obs.harness.index`. The default
constructs its adapter from `index_file`'s held source span after the unchanged-file
check, reusing it for the bounded restart retry. The extractor stamp combines
shared tokens with any tokens for the file's harness. Bump a harness-specific
token for a change confined to that harness. Bump a shared token when the change
affects all harnesses. The validated decoder pin is a shared token. The database
schema and file evidence version are separate: database-only migrations preserve
`files.indexed_schema`.
Discovery owns every decoded harness's default roots and filename conventions, and Claude
parent conventions; OBS applies explicit store overrides before enumeration and
keeps project selection as consumer policy. Both header profiles preserve the
historical early CWD stop within 50 lines. `obs.decoder.header` checks the complete ordered batch, retaining
source status, error and original file position. Decoder failures stop the command;
there is no native Claude fallback.

The stateful execution profile declares `index.execution_origin_tools`, the native
call identities that originate execution envelopes. OBS validates that required
list and uses it for its existing Codex command-envelope timing population;
`tool_kinds` remains descriptive rather than an admission policy. Claude timing
continues to use the declared shell kind. Prompt provenance likewise remains a
producer fact: OBS still does not measure Codex dispatch-prompt rows.

## Real-index trial window

The real-index trial check uses `scripts/index_trial_window.py`. Each build
declares its `route` (`old` adapter or `decoder`) and decoder revision in the
window manifest, and decoder builds use their own hydrated pin and declarations.
The window binds runtime source, scripts and test helpers to exact Git blobs.
Its S guard binds all store-file stats and producer-resolved side fingerprints.
Its R guard hashes record/config/registry/tt/judgment bytes and link/removed
observations, including absent paths. It waits for the existing main index timer;
it never starts that service. A read-only SQLite backup supplies one common
baseline (including committed WAL facts), and the worker binds updates and
reports to its last derivation clock, resetting only that fixed clock's
`index_runs` row. Every blind census and report stdout stream goes directly to
`sha256sum`; failed producers or hashers are execution failures even when both
hash empty stdout. An old-code null update must first preserve the blind census
and outcomes digests. Any S/R change voids the window; valid unequal candidate
digests prevent integration until readout. The live index and harness stores
remain untouched by these scratch checks.
