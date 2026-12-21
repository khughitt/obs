# Reports and outcome evidence

Type: guide, data model; document types 1. This covers report selection, curation measurement,
attribution, clocks, review/concern notes and judgment records. Report payloads and note grammars
are currently unversioned; write/claim attribution uses authorship-v4/claims-v4,
and judgments use followup-rubric-v4. Related: [evidence](evidence.md),
[operations](operations.md) and [task profiles](postmortems.md).

## Choose a report

```sh
obs report context --json
obs report curation --project demo --pretty
obs report curation --json
obs report cost --task demo-000001 --json
obs report tests --project demo --since 7d --json
obs report failures --since 7d
obs report usage-trend --days 14 --project demo --json
obs report usage-trend --days 14 --compact
obs report trace --task demo-000001 --json
obs outcomes report --since 30d --json
obs outcomes overrides --since 2026-12-06 --until 2026-12-12 --json
```

For curation, read the [live records and Git history](#curation-runs)
directly. Run `obs index` to refresh indexed evidence for other views. Most report commands open the local
index with its normal create/upgrade behavior; `profile`, `usage-trend`, `failures` and `hooks` require a
current read-only index for indexed evidence; so does `trace`. Hooks can still show available hq
history when that index is unavailable. Outcomes reports read an existing index
without migration. Temporary views and report parameters do not persist as a
second editable data store. No report silently opens missing source transcripts.

| View | What it answers / limits |
| --- | --- |
| context | Session medians of observed turn-one tokens and estimated pieces, including unattributed remainder and sweep/observed loading coverage. |
| growth | Per-session context growth and largest estimated contributor; contributor share is a bytes-to-tokens estimate, not a cause. |
| cache, calibration | Unique-response caching and output-byte ratios; estimates say model/all/default ratio source, with four bytes/token as the default. |
| skills | Native Claude Skill calls and inferred Codex skill-file reads, with model-source coverage. A read does not prove application. |
| cost | Owned and shared response tokens by task/tree/stage, plus ownership diagnostics. |
| quiet | Expected idle-host recipes, observed or bounded execution intervals and claimed run notes, without splitting shared runs. |
| hooks | Main-thread hook outcomes/durations and block rounds, plus separately qualified hq turn-pause history. |
| tests | Logged tt invocation time, execution decisions, nonzero exits and inferred executor/task joins. |
| failures | Failed calls by harness, failure mode and kind, ranked by the distinct tasks that own them, with calls, shared and unattributed calls, sessions, first and last call, up to three example task ids, and per-harness label, classification and ownership coverage. Session association is not cause; see [Failure modes by task](#failure-modes-by-task). |
| recurrences | Claimed recurring tasks at least one day overdue, plus done tasks given recurrence after completion without a due timestamp. |
| revisits | Elapsed deferrals on indexed todo and blocked tasks, ranked by open dependents and then by days since the defer date. |
| doc_findings | Claimed documentation findings and unfiled counts aging beyond the configured local threshold, with absent owners still visible. |
| curation | Days since the last code, tasks and docs pass and how much has changed since. JSON includes every mode's coverage and activity, all verified run claims, partial work and automatic selection exclusions. |
| long_doing | Indexed age/recency and claimed park/wake evidence; no-start and done-on-branch are anomalies, not diagnoses of intent. |
| usage-trend | Task-associated session cohorts, raw mean/median, half-window median and top-tree concentration alongside mean changes, size/complexity-adjusted usage and metric-specific coverage; usage growth alone is not a quality regression. |
| profile | One canonical task subtree's activity and audit gaps; see the profile guide. |
| lore-context | Lore-delivered bytes per session in two dated UTC windows, from a private receipt; see [Lore context comparison](#lore-context-comparison). |
| trace | One task's report occurrences walked to their reporting session, temporal filing-call candidates, request position, owners, stage visit and visit cost, and `tasks` exposure; every edge is observed, claimed, inferred, ambiguous or unavailable. Filing calls are never matched or causal, shared visit cost is an unsplit owned-to-owned-plus-shared range, and no prompt, command, note text or host path is printed. Reader pointers are `session-logs` arguments for claude-code and codex only. |

`--project`, `--harness` and `--since` have view-specific populations. Ordinary
session reports exclude subagents and superseded copies and select session end
for `--since`. Cost selects tasks before narrowing owned responses by harness;
tests selects logged run start/project/harness before exact inferred `--task`.
Failures selects the call's time and harness, and the owning task's project (else the
session's).
Quiet selects the park time and the resumed window's harness. `--until` belongs
to hooks and lore-context. Recurrences, revisits, doc_findings, curation and long_doing accept project only. Profile
and trace require task and reject other scope filters. `--help` and usage errors keep
unsupported combinations explicit. Dates or `Nd`/`Nw` are accepted where offered.

`obs report revisits --project <prefix>` uses the claimed defer date from `tasks show`.
A deferral elapses at midnight UTC on its date, when the row shows zero days
elapsed. The date marks when the task can return to attention. The report
counts distinct open indexed tasks across projects whose `depends` name it.
It includes the parent and the latest recorded park's claimed actor and reason.
Stale-record diagnostics count records indexed before defer dates were collected.

Internal `outputs`, `sessions_summary` and `interruptions` views are Python reader
interfaces, not additional `obs report` choices. Output truncation keeps dropped,
persisted and unknown readings distinct; it is not a complete failure taxonomy.

## Curation activity

`obs report curation --pretty` prints one row per project with the columns
Code, Tasks and Docs. `7d (124)` means the last pass finished 7 days ago and
124 things have changed since. `never` means no pass, and `?` means unknown.

- Code and Docs count commits to maintained project content since the reviewed
  revision, or over all available history with no pass.
- Tasks counts open tasks that are new or whose content changed since the last
  unfiltered whole or organize pass, or in the last 30 days with no pass.
  Samples and tag-filtered passes do not reset it. An organize pass reads only
  tasks without a parent, so a low count after one does not mean the parented
  tasks were reviewed. Changes to a task's parent or tags alone do not count, because
  organizing produces them.

Color marks the backlog: dim below 10 changes, plain from 10, yellow from 50 and
bold red from 200. Ops
[CLI conventions](https://github.com/khughitt/ops/blob/main/docs/cli-conventions.md)
own the steps. An unknown count stays plain.

Retired projects are left out unless `--project` names one. A project whose
history cannot be read shows `?` and a warning above the table. Narrow terminals
label each reading on its own line. JSON has every mode, coverage, scope, limits,
window and the reason for an unknown count. See
[curation runs](#curation-runs) for the measurement rules.

Project names use Guild colors from `tasks projects --json` when available.
Curation defaults to `--color auto`, so a terminal gets color and a pipe
gets plain text. It uses the same [color controls](dashboard.md) as summary.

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

## Task-session usage trends

`usage-trend` requires exactly one of `--days N` or `--since WHEN`.
`--days` includes today so far and the preceding N - 1 local dates, using the
configured obs time zone (then TZ, then the host zone). `--since` retains the
shared parser and its UTC-midnight bound: `14d` is the date fourteen days before
the parser's current date, not an exact fourteen-local-date window. The payload
states resolved bounds and zone. Its `window` also carries `project` (null for
all projects), `harness` (null for both supported harnesses), and
`unresolved_project` (true selects unresolved projects instead of all projects).
These selection keys are present in JSON and the full text Window header even
when the selection has no sessions. `--bucket day|week` defaults to day; weeks start
Monday. Every bucket clipped by either window edge is partial, including a
leading local-evening sliver from a UTC `--since` bound. Other views reject
`--days` and `--bucket`; this view rejects task and until filters.

`--compact` selects a bounded terminal overview: one section per harness, showing
starting context, requests, active minutes, output tokens, cache-read tokens and
illustrative weighted tokens. It uses the same filtered report calculation as
the full view. Report output defaults to pretty; compact requires that resolved
mode and rejects JSON from either `--json` or `OBS_FORMAT=json`. An explicit
`--pretty` overrides the environment. Other report views reject `--compact`.
Omit `--compact` for the full half-window change table, daily/weekly tables, composition, skills, versions
and individual diagnostics. Human tables use 100 columns when the terminal
width is unknown and fall back to labelled rows. The compact key follows the
data. Color styling is independent of this layout (below).

The overview's raw mean covers the selected window and includes the raw change in parentheses when available. Raw, median (`Med chg`) and
adjusted changes compare its earlier and later halves of complete calendar
buckets: mean changes weight by observed and adjusted session counts, while
median changes compare pooled session values within each half; an odd extra bucket
belongs to the later half. `Top chg` (`top_change_share`) reports the heaviest
observed tree's leave-one-out share `(delta_all - delta_ex) / delta_all` of the
raw mean difference across the two halves (n/a when its half has fewer than two
observed sessions or the mean difference is zero; capped at `>+999%`/`<-999%` in
compact text). When a single tree shifts a displayed metric's mean change, the
comparison header names the metric with the largest percentage-point top-tree
shift (or largest `|top_change_share|` when percentage change is undefined, such
as a zero earlier mean) as `top <metric>: <id> (<task>)`, shortening UUID session
IDs to eight hex characters and naming the task with the earliest `start`/`resume`
event on that session first. Partial buckets stay in the raw mean and coverage but are
excluded from changes and top-tree selection. Adjustment keeps the same selected-window baselines;
a window-wide adjusted mean is not displayed because normalization makes it
largely uninformative. Fewer than two complete buckets gives an explicit
no-comparison reason and n/a changes: `--days 14 --bucket week` commonly does so.
An empty half or nonpositive earlier metric mean or median also cannot yield a percentage.
These changes describe session-start cohorts, not causal effects or daily
account consumption.

Each mean change's `[n]` is the smaller half's eligible count for that metric, separately
for raw (`Raw chg`, shared by `Med chg`) and adjusted (`Adj chg`) values. `obs/adj` are whole-window metric counts, with the
harness's session count as their denominator. `Unr %` (unrated share) is the share of summed
observed values from unrated sessions, not a percentage of sessions: 20/18 eligible
counts and a 12% value share can coexist. Starting-context shares are not shares
of consumed tokens. Missing values remain n/a; observed zero remains zero, and
a zero total has no defined unrated share. Diagnostics count distinct session
identities per reason within each harness, show at most three reasons and state
how many others were omitted. Synthetic weighting notices and the redundant
unrated-session reason use the existing metric notes/counts instead.
Orphan/cycle child diagnostics retain their unknown-root-project qualification;
their counts do not establish membership in a selected project.

Wide output uses a table from 80 columns; narrow output uses two lines per metric.
Shared legends print once, with `k`/`M` for thousands/millions, `tok` for tokens and
`ieq` for illustrative input-equivalent tokens. Codex's weighting basis remains
unestablished, so its weighted row is n/a. Active minutes cover the main session
only. Ordinary one/two-harness reports fit the documented 24/40 wide-line and
36/60 narrow-line bounds; long selection/zone labels wrap without losing identity,
and a word longer than the width (an unbroken project identifier) is hard-wrapped
rather than overflowing.

The full view opens with a title line (bounds, zone, bucket), the cohort line and a
`Window:` line naming the selected project, harness (`all` when unselected) and
`unresolved_project`. Changes, Usage, Composition, Skill summary, Skills, Versions and
Diagnostics follow as aligned tables; an empty section prints `none`, and nested
values keep their JSON form inside a cell except `Changes.top_tasks`, which
pretty output formats as up to three bare comma-separated task IDs plus `(+N)`
(`-` when empty) while JSON retains the full `top_tasks` list. Changes (`changes` in JSON) records
per-metric half spans, cohort/observed/adjusted half counts, earlier/later means
and medians, raw/median/adjusted-mean/adjusted-median percentage changes, and the
heaviest positive comparison tree (`top_session`, `top_tasks`, `top_half`, `top_value`,
`mean_change_ex_top_pct`, `top_change_share`). Diagnostics lead with harness, reason
and session, with other fields as sparse columns (`-` when a row lacks one).

`--color auto|always|never` styles both usage-trend layouts and curation.
Other report views reject it before the index opens. Precedence follows dashboard summary and
tasks: explicit `always` or `never` wins. With no flag, nonempty `NO_COLOR`
suppresses `OBS_COLOR`. Usage-trend defaults to `never`. Explicit or configured
`auto` requires terminal stdout and unset or empty `NO_COLOR`. JSON output
and errors carry no ANSI decoration.
Styles reuse tasks' roles: bold titles and harness headings, dim column headers,
`-`/`n/a` and legends, yellow diagnostic reasons. Harness labels reuse the
dashboard's copied hq hues (truecolor when COLORTERM is truecolor/24bit, else
256-color); models stay neutral until shared palette adoption. A
selected project takes its identity color from `tasks projects --json`; a project
without one stays unstyled, and a failed lookup fails the colored report. Color is
painted after padding and wrapping, so stripping it yields the uncolored text.

The cohort is main sessions starting in the window with a qualified task
start/resume naming that main session. It includes implementation, design,
review and scoping; no implementation-only classification is asserted.
Recorded child links roll recursively to the main session; missing parents and
cycles stay diagnostic. Responses and skill calls use the dashboard's
filter-independent earliest-starting live holder. Missing transcripts do not
remove indexed history; superseded holders are excluded. Each tree's usage is
assigned to its main session's start day, including later activity through the
report clock. These are session-start cohorts, not daily account consumption.

Token values are indexed observations. Task ratings are current snapshot claims;
cohort/tree ownership and adjustment are inferred. A session takes the maximum
size and maximum complexity among its associated tasks, possibly from different
tasks. Any missing task or rating leaves it unrated. Adjustment uses the selected
window/project/harness population: use a size/complexity cell at eight rated
sessions, otherwise its full size group at eight, otherwise all rated sessions.
Each value is divided by the observed metric mean in that population, including
sessions that use a finer baseline themselves. Zero denominators are unavailable,
never replaced with one. Missing metric values are excluded from metric means,
not converted to zero. Session, rated, observed and adjusted counts remain visible.

Each metric also reports its unrated observed value and share of the observed
total. Starting-context and context-per-request shares refer to sums of observed
per-session values, rather than shares of token consumption. Unknown omitted
usage is not included in these shares; missing-metric counts stay alongside them.
Active minutes are the main session's indexed active_seconds, without adding
possibly overlapping child time or claiming tree wall time.

Field eligibility uses the indexed applied usage-input presence per holder and
UTC day: each dependent input must have present = seen > 0. Application counts
may exceed response rows. Present zero remains zero, including Codex cache
writes. Partial or missing evidence nulls dependent token aggregates because it
cannot identify the missing response. Request eligibility is independent of
optional token fields: a tree member without a usable usage source/response
identity makes the request count unknown, while known owned-row counts remain
diagnostic. Absence of usage rows never proves zero actual provider calls.

Composition uses the same calibrated bytes-to-tokens arithmetic and first-by-seq
response as the context report, including its model/all/default calibration,
unattributed remainder and sweep flags. Selected windows and projects recalibrate
captured distinct-response samples without another index read. Instruction scope
comes from indexed sweep metadata joined to observed sources; intended loading
is not proof of observed loading. Missing pieces and unclassified scope remain
explicit. Distinct recorded/inferred skill names per session tree are the primary
skill measure; repeated/ranged read calls remain secondary. A cohort-level skill
summary per harness and bucket carries the distinct-skill mean over the whole
cohort, the sessions with a recorded skill and the recorded calls, apart from the
per-skill rows: a cohort with no recorded skill has mean 0 and an empty bucket has
none. A missing recorded occurrence does not prove a skill was never loaded. All
observed main harness versions and unknown-version counts are retained per bucket.

Antigravity and Pi are indexed harnesses and report/usage-trend dimensions. Their
cache-write and thinking fields are declared absent: values remain unmeasured, with
`token_input_not_recorded` diagnostics, while recorded input, output, cache-read
and composed context stay eligible. The same holds outside usage-trend: `cache`
shows `-` for `cache_write_after_first` and `bust_turns`, `cost` and `profile` show
`-` for a cache-write (and, in `profile`, thinking) total that includes such a turn,
and `calibration` samples only harnesses that record thinking, which also keeps
those turns out of the ratios `context` and `growth` estimate with. Unknown roles do not qualify as cohort roots;
cost reports retain their turns separately as `role_unknown_turns`. Skill loads
are inferred; recommendation scoring is unavailable without option labels.

The illustrative Claude weighted proxy uses input + 1.25 * cache write +
0.1 * cache read + 5 * output, where input excludes cache writes. It is distinct
from the cost report's uncached input + output billing proxy (which includes
writes in uncached input). Neither is a currency invoice or provider plan meter.
Codex, Antigravity and Pi weighting stay unavailable until a basis is established; this says
nothing about its observed cache-write field support. Comparisons are historical
associations and do not establish that instruction or context growth caused a
regression in quality.

## Lore context comparison

```sh
obs report lore-context --since 2026-11-16 --until 2026-11-29 --capture-input INPUT --write-receipt BEFORE
obs report lore-context --receipt BEFORE
obs report lore-context --receipt BEFORE --seal-input SEAL_INPUT --write-seal SEAL
obs report lore-context --since D --until D --capture-input INPUT --write-receipt AFTER \
  --before-receipt BEFORE --seal SEAL
obs dashboard build --out PAGE_DIR --lore-context-receipt BEFORE --lore-context-seal SEAL
obs dashboard build --out PAGE_DIR --lore-context-receipt AFTER
```

A capture reads sessions starting in the closed UTC window (`--until` is the last
day included) from the read-only index, plus one pinned-decoder pass over each
selected Claude Code and Codex file for delivery facts. It writes a
private `lore-context-receipt/1` of pseudonymous per-session numeric rows: no text,
command line or native path. The capture input (`lore-context-input/1`) names the
route set, sources, dated cutovers (`harness`, home directory name, `selected` or
`reverted`, evidence), Band attempt root, projection status and proposed threshold;
the receipt keeps it without the Band path, plus the digest of the input as given.
It cannot declare a verdict; completeness comes from the index's latest complete run
(it must start at or after the window end) and the files. A file the decoder cannot
read leaves its harness incomplete rather than ending the capture. Each row carries
its harness home, task size and complexity (when every task the session started is
rated) and its exposure: `static` before its home's first cutover, `selected` or
`reverted` after one, `mixed` when a cutover falls inside the session. A before window
cannot contain a cutover; an after capture must name its cutovers and repeat the
sealed routes and threshold.

Replay reads only the receipt. Receipts and seals are canonical JSON published
atomically to a new path; a different document at that path is refused, an edited
file no longer matches its digest, and a correction names its predecessor's digest.
A seal binds a verified before receipt's digest, route set, a supported projection
(or an `unsupported` projection carrying an explicit user `decision` and `reason`,
while `unknown` and `inconclusive` remain refused) and the final threshold. An
after capture requires that seal and embeds the exact before receipt, so one receipt
reproduces both windows on the report and the dashboard panel. Without a seal the
threshold is shown as provisional.

Per named project, harness and role the launch verdict uses integers: K measured
of N eligible launches; evaluable with a fresh, complete inventory, K ≥ 5 and
5K ≥ 4N; a breach when Σ(F + H) > threshold × K, where F is the initial global
file and H every initial hook additional-context string, in UTF-8 bytes of
native parts. Fewer launches or lower coverage is dormant; a stale or incomplete
inventory is unavailable. Neither clears a breach. Whole-session means use complete
sessions only, as exact Lore bytes (global file, verified Codex user-instructions
segment) and an upper bound adding mixed text (hooks, skill listings, Lore file
reads, configured Codex developer instructions, unsegmented AGENTS.md). A claimed reduction needs the after upper bound below
the before lower bound. Cells also split by exposure; the comparison pairs static
before cells with selected after cells of the same project, harness and role, and a
launch change appears only between two evaluable verdicts. A launch with no hook
additional-context piece is unmeasured: no hook record proves zero hook text.
Unassigned sessions, exclusions (crossing, unfinished, superseded) and unmeasured
reasons stay visible. Codex launch measurement uses the verified user-instructions
segment and native hook fragments at the first-response boundary. Later Codex hook
fragments go in the unknown-trigger bin because the transcript omits the event name.
Configured developer instructions count only toward the whole-session mixed bound.
A Codex session with no identifiable configured block has unknown coverage for that
channel. An unattributed developer-instructions block also makes this channel
unknown, even if the session contains attributed blocks. The whole-session record
is partial, and launch bytes can still be measured from the global file and hooks.
Antigravity and Pi are listed as unobservable.

A corrected Codex before receipt requires an index refreshed with the new decoder
pin and the original before-window transcripts. Replay preserves the original
receipt's recorded coverage.

Comparison-estimated tokens divide summed bytes by a fixed 4 bytes per token in
both windows. They differ from `context` and `usage-trend`, which divide by a
model ratio derived from output text: the same 88,444-byte file is 22,111
comparison-estimated tokens at 4:1 and about 42,934 at 2.06 bytes per output-derived
token. Neither is the native input-token cost of the file.

## Response ownership and clocks

Cost resolves globally unique responses against task lifecycle windows before
filtering. A stamped start/resume opens a half-open held window; later supporting
notes can establish weaker continuation through the last supported event. Direct
ownership beats inherited child ownership, and normal windows beat continuations.
For one parent chain the latest-opened window wins. With unrelated windows,
recorded Claude dispatch task IDs can disambiguate a child's response. Unavailable,
unopened or several named tasks leave it shared; controller work remains ambiguous
where the evidence cannot select one task. Codex dispatch prompts are unavailable.

Cost rows use own/tree scopes and stage `*` for totals; claimed gates identify
stage intervals. Visits count repeated stages and back-edges count returns to an
earlier stage. A planned parent can have implicit implementing while a child is
held. Whole-task and own/tree rows overlap: do not sum them into a portfolio total.

The billing proxy is uncached input + output tokens. Cache writes are already in
uncached input. Shared turns/tokens are unsplit upper-bound evidence beside owned
cost, not extra uniquely owned work. A goal's tree can own work shared only among
its descendants. Diagnostics partition owned, shared, unattributed and unjoined
responses and retain unknown joins. No token proxy here is a currency invoice.

Active time sums the adapters' short event gaps; elapsed task windows include
waiting. Quiet-hour masks apply only where documented. A tool execution may have
exact timestamps or lower/upper bounds. A wait's wall duration, a root session's
active time and a tree's descendant token/error totals answer different questions.

## Tests and hook evidence

Indexing reads the absolute TT_LOG, otherwise XDG_DATA_HOME/ops/runs.jsonl, otherwise
the HOME-local default. It mirrors the selected log; replacement/truncation removes
old rows. Fallback .tt logs are not harvested. Policy skips are execution decisions,
not successful test samples. A known zero-test success differs from an unknown count.
Invocation hours sum durations, including failures, and can overlap across nested
targets; retain target labels rather than summing them as unique elapsed time.
Nonzero invocation exits are not counts of individual failed tests.

Runs recorded by the claude, codex and agy agents carry a harness, and a session key
when the session joins; other agent labels count as unknown agent runs.

An exported session key establishes a search root. The containing canonical
execution envelope in its indexed tree supplies response/model and existing task
ownership; multiple matches are ambiguous, missing matches stay unknown. A child
can inherit a root key; this is not proof the controller executed the test.

Hook durations can be absent even when a run did not block. A blocking round runs
to the next main-thread turn end unless a human turn leaves it open. Missing Codex
hook records remain unavailable. Turn-pause history separately records observed
snapshots/terminal counters and inferred activity; counters or generic stop blocks
alone do not prove why a task parked. OBS_HQ_PAUSE_FILE can supply an explicit
absolute hq history handoff. Source coverage and index age qualify every result.

## Failure modes by task

`failures` reads each failed call once across transcript copies and attributes it
through the response ownership cost uses (see [Response ownership and
clocks](#response-ownership-and-clocks)). An owned call names its task; a shared call
(several tasks own its response) and an unattributed call (no task owns it: no task
window holds its response, or it has no recorded response) are counted beside the
tasks, never spread across them, so `tasks` is a lower bound on how widely a mode
recurs. A row whose `mode` is null (`unlabelled` in text) holds failed calls no label
explains: calls read before labels, from a transcript now gone, or of a harness whose
failure text is not decoded. `unclassified` is a label that explains nothing (no rule
recognised the failure, see [evidence](evidence.md)), so coverage counts
`labelled_calls` and, apart, `classified_calls`, whose mode is neither null nor
`unclassified`; the text's percentage is the classified share. Kind `expected` marks
failures that are ordinary outcomes, such as a search with no match. Labels come from
the index's failure classification; this report adds none. `--since` is the shared
UTC-midnight bound; without it the report covers the whole index. The text groups
modes under each harness's coverage line and shows two example tasks per mode; JSON
carries three, with sessions and first and last call times.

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
| M4 | Tasks with post-close defects and their linked defect counts, without task-to-commit exposure adjustment. The defect count is defect follow-up links, so several reports of one fault each count; the task count takes a task once. |
| M5 | Post-close changes and extensions, kept separate. |
| M6 | Reopened tasks and reopen counts in the observation window. |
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
cohort when both bounds are supplied; until includes the entire UTC day. It reports
per-unit evidence and incomplete observation windows rather than treating them as
finished. A stale derivation fails and requests `obs index`.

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
  child's last gate). Unverified closes carrying only a non-`flow-default` override
  increment `coverage.other_trial_overrides` and remain visible by task id under
  `ungated`.

Multiple eligible `done` closes of one task in the same UTC week collapse to its
latest in-window close in that week, preserving all override reasons in order.
Open, dropped, recurring and ambiguous closes are excluded. Coverage reports
`closed_tasks`, `flow_run_closes`, `covered_by_parent`, `document_closes`,
`other_trial_overrides`, `missing_records` and `stale_records` (present in-scope
closed records indexed before `evidence_version` 12, which lack indexed override
and document-closeout events until `obs index` refreshes them).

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

Pinned harness declarations supply shell tool kinds for test-run attribution, native
usage-input dependencies and declared-absent token counters for usage completeness,
and dispatch-prompt availability for shared-response causes. Commands load this view
once and pass it through their pure report/view helpers; `context`, `growth`,
`cache`, `calibration`, `cost`, `tests`, `profile` and `usage-trend` require
declarations to run. As described
for Antigravity above, `cache`, `cost` and `profile` expose declared-absent counters
as null rather than `0`, and `calibration` excludes harnesses whose thinking counter
is unrecorded; normalized coverage keys, recorded-counter arithmetic and
shared-response policy remain unchanged, and Codex keeps explicit native
declarations until its separate decoder migration.
