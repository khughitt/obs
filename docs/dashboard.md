# Dashboard use and evidence limits

Type: guide; document types 1. Build and read the static page, use the CLI
health and attention views, and investigate coverage. See the
[dashboard data model](dashboard-data.md) for snapshot packing and build reuse,
[operations](operations.md) for state, [evidence](evidence.md) for failure labels,
[reports](reports.md) for metrics and [metric drift](drift.md) for the drift findings.

## Build once, read in several ways

```sh
obs dashboard build --days 30 --out PAGE_DIR --json
obs dashboard summary --window 24h --out PAGE_DIR
obs dashboard tasks --out PAGE_DIR
obs dashboard attention --all
obs dashboard changes --window 7d --out PAGE_DIR
obs dashboard review --since 2026-12-01 --out PAGE_DIR
obs dashboard --pretty summary --graph-height 2 --color auto
```

`--lore-context-receipt PATH` adds the dated [Lore context comparison](lore-context.md)
panel, replayed from that receipt exactly as `obs report lore-context --receipt` shows
it, without its per-session rows; `--lore-context-seal PATH` applies a before receipt's
seal, as `--seal` does for the report. Without it the panel reads unavailable; an
invalid receipt fails the build and keeps the previous snapshot. A rebuild never turns
an old receipt into a current observation: the panel shows the receipt's window and
capture date.

Build reads the current index without migration. It writes snapshot.js and static
HTML, JavaScript and CSS under the given directory, or under dashboard in obs state.
Open index.html from disk; it needs no server or network. The static page supports
filtering and drill-down and freezes its attention source at build time. CLI
tasks and changes read the snapshot. CLI summary combines its saved health and
task rollups with the current drift count from the state directory.
When drift.json is complete, its count is available without a snapshot
and can change without a rebuild.
CLI attention also reads the current drift.json independently of the snapshot.
CLI review combines the snapshot with other published state; see
[Quick review](#quick-review).
None of those read commands queries the live index. JSON and pretty output are
both available.

Summary's `--graph-height 1|2|3` controls Unicode graph rows; its effective
default is two. Supplying this option explicitly with JSON output is invalid
usage (exit 2, one stderr JSON error with kind `invalid_usage` and no stdout).
An implicit graph-height default is harmless under JSON. Color is decoration
only and never adds ANSI to JSON.

Summary color defaults to **never**, including outlier colors that older
versions applied automatically on terminals. Opt in with `OBS_COLOR=auto`
or the summary-only `--color auto|always|never`. Explicit `always` and
`never` take precedence. With no flag, nonempty `NO_COLOR` (including `0`)
suppresses `OBS_COLOR`, whose default is `never`. Explicit or configured
`auto` paints only on a terminal with unset or empty `NO_COLOR`. Harness and model labels use HQ palette v1 from `tools/palette.toml`, with
truecolor when COLORTERM is truecolor/24bit and 256-color otherwise. Caution and
alert roles accompany the row's visible comparison arrows. Aggregate terminal
graphs use neutral normal, bold and dim styles.

Summary, `report usage-trend` and `report curation` read `OBS_COLOR`.
Curation defaults to `auto`. Other commands ignore the setting. A supplied invalid
or empty value is rejected even when outranked by a flag or NO_COLOR. Like
invalid global `OBS_FORMAT`, it uses the existing argparse plain-text usage
error on stderr, exit 2 and empty stdout, including under JSON. This scoped
configuration exception and existing parser errors are distinct from the
new structured graph-height/JSON conflict; no general JSON usage-error
migration is implied. Both new argparse/catalog defaults stay unset to
detect explicit flags; their effective defaults are applied after preflight.
Terminal dimensions come from stdout's actual terminal; without them width
is 100 and height is unknown, rather than an assumed 80×24 viewport.

The snapshot has build time, local zone/window, most recent complete index time,
coverage/measure availability, section status and per-table columns/rows. Observed,
claimed and inferred badges describe provenance. Unknown and pending measures are
separate from zero; filters the evidence cannot honor are called out. A snapshot
older than three hours is stale; the index age is measured at build time. Drift
findings have their own [freshness and completeness rules](drift.md#the-published-view).

`build` defaults to 30 local calendar days ending today for the page's fact tables.
Each response and call is assigned once to its earliest-starting live holder.
Health uses five compact tables for up to 62 calendar days without widening those
fact tables. The zone is the configured obs timezone, otherwise TZ, otherwise the
system zone. Missing index, invalid timezone and snapshots over 16 MiB fail before
replacing the prior snapshot. A failed section is marked in the new snapshot and
returns exit 1 while the successful sections remain readable. An older snapshot
without health tables asks for a rebuild rather than inventing values.

### Quick review

`obs dashboard review --since DATE` prints the numbers the `/obs` skill reports, for the
window from local midnight of the date to now. It only reads. Everything but `approvals`
comes from views obs already published. A number it cannot read is
null in JSON and `?` or `unknown` in pretty output, never zero, and one unreadable source
leaves the others as they are.

| Block | Source and meaning |
| --- | --- |
| `index` | The snapshot's status (`ok`, `missing`, `unreadable`), and the age now of its build and of the index run it read. |
| `timers` | `obs-index`, `obs-spend` and `obs-spend-baseline` as `systemctl --user list-timers` shows them: `listed`, and `last_ms`, null when never triggered. Null when systemctl does not answer. |
| `runs` | Failed `obs-index` runs in the user journal, and the longest streak of failures with no finished run between them. `unknown` says why both are null: journalctl failed, or it shows no run although the timer triggered in the window or its last trigger is not known. |
| `drift` | `status`, `complete` and `stale` of drift.json, and `open`. `new` and `resolved` count findings first published and resolved in the window, from the private `drift_state.json`, because drift.json lists a resolution for 24 hours only. `new` includes findings already resolved. A finding resolved and then reopened in the window counts as new, and its earlier resolution is not counted. `history_from_ms` is the earliest publication that file holds: both counts cover only the time after it, and after the file is lost every open finding is published, so counted, again. All are null unless the view is complete. |
| `drift.groups` | The new findings still open, by kind, harness and `first_day`. A `loss` lost measured input; any other finding is a `shift`. Each finding keeps the numerator and denominator behind its value. `markers` lists the harness's version and model markers within a day of `first_day`. |
| `changes` | Harness version and model markers dated in the window or yesterday, without instruction commits, and the marker inputs the snapshot lacks (`missing`). `marker_days` counts, per harness, the days among the last 30 within a day of one of its markers; a harness it does not name has none. When most days are, a marker near a shift is expected by chance and explains nothing. |
| `spend` | `status`, `stale` and open `trees` of spend-signals.json, and the Codex account with the highest weekly use, null when no account has a weekly sample. |
| `approvals` | Repeat approval requests per week and harness; see [Repeat approvals](reports.md#repeat-approvals). `status` is `unreadable`, with the reason, when the task records or the index cannot be read. Pretty output lists the newest 20 of each list. |

### Reuse between builds

A build resolves response ownership only for the sessions whose inputs changed since the
previous build and reads the rest from a disposable store, `dashboard-reuse.sqlite` in the
state directory, which only `obs dashboard build` writes. The snapshot it writes has the
tables a from-scratch build writes from the same index and clock. Only owners are reused;
the cost rows are still resolved in full on every build.

The store is valid for one key: a digest of the SQL that defines the ownership, window and
close results, the cost view and the reuse rules, the index schema version, the harness declarations those
texts read and the store's format. A store with another key (the first build after such a
change), no store, or an empty file is written anew from a full resolution. An index run
holding `index.lock` when the build starts makes the build resolve from scratch without
opening the store, so the store only ever records a state of the index read outside a run.

To see which work the build reused, read the
[reuse report](dashboard-data.md#reuse-report) in the build’s JSON output.
Save that output alongside the page if you need to investigate a build later.

The self-check runs on the first build at least 24 hours after the store's rows were last
rebuilt from scratch or checked. A due build runs the warm path, resolves owners from
scratch, compares the two, checks the stored bookkeeping against a full derivation,
publishes the from-scratch rows and writes the store anew. Its report is `from_scratch`
with the reason `verification_due`. The check detects a difference still present on the
index the due build reads, and the store is right afterwards. It does not report a wrong
row that an earlier build recomputed for another reason before the check, and when builds
are late or missed the check is late with them. A difference is a defect in a reuse rule:
the snapshot written is still correct, the counts and the first differing sessions and
tasks go to the result and stderr, and the build exits 1.

If the store cannot be read or a step fails between attachment and commit,
the build closes its connection and attempts to remove the store and its
journal. It then rebuilds from scratch with the same clock. Even if the new
page is published, the command reports the original error (`defect`) and
exits 1. Check stderr or the [reuse report](dashboard-data.md#reuse-report)
before retrying. If cleanup failed, the next build may hit the same defect.
After successful removal, the next build with access to the store initializes it.

To force a from-scratch build, remove `dashboard-reuse.sqlite` from the state directory (see
[operations](operations.md)); the build has no option for it. `scripts/snapshot_bench.py`
benchmarks a warm build with `--store FILE` and `--save-store FILE` (below).

## Task-associated usage trends

The Usage trends tables describe main sessions with a task start/resume, including
implementation, design, review and scoping. Descendants roll into each root once.
Buckets use the root's local start date, while usage covers its indexed lifetime
through the build time. Existing usage panels instead group response event dates;
those totals need not agree across different cohorts or bounds. Both reuse the
same earliest-starting holder resolution and first-response-by-sequence context.

Python precomputes each supported today/7/30-day span (clipped to build days),
all-project and each qualifying-project selection, retaining separate harness
series. The unknown-project selection is separate from all projects. A project
without qualifying roots has no cohort; the model filter is unsupported here.
Composition additionally precomputes each harness-filtered calibration population:
selection_harness distinguishes its all-harness calculation from a selected harness.
This preserves the context report's model/all/default calibration rules, including
model-name collisions and all-model fallback. Other series already have separate
harness baselines. The browser selects these summaries without renormalizing or pooling project means.
Spend bars, usage-trend lines and dots, and their legends use the same HQ harness
colours in both themes. The snapshot carries the harness and alias mapping.
An unknown harness keeps its label and uses the browser's neutral series colour.
See [usage-trend reporting](reports.md#task-session-usage-trends) for metrics, maximum task ratings,
size/complexity adjustment, field-presence completeness and coverage rules.

Rebuild an older snapshot if this panel is missing. The build keeps every
selection. If the snapshot exceeds 16 MiB, the error names the three largest
[packed tables](dashboard-data.md#packed-tables) and their sizes in bytes.

A session's failed calls show each call's stored mode and kind; a dash for both
means unlabelled, and for kind alone that the mode does not settle it
(see [evidence](evidence.md)), and `failure_labels` is unavailable for Antigravity.
A harness whose declaration names no tool kinds has no tool calls indexed, so its
tool, skill, question, failed-call, truncation and failure-label measures are
unavailable rather than zero; Pi is such a harness at the current decoder pin.

The panel defaults to first-response context. Its metric selector changes the raw
mean plot (labelled in the metric's units) and a separate dimensionless adjusted
index plot. Point gaps represent missing values, and zero remains an observation.
The numeric table includes raw mean/median, adjusted index, cohort/rated/observed/
adjusted/missing counts, metric-specific unrated shares and fallback counts.
Every clipped bucket is labelled partial. Native expandable tables retain
calibrated composition, the cohort's distinct recorded skills per session (shown
for cohorts with no recorded skill too), per-skill occurrences with secondary
reads/invocations, harness
versions including unknown, and coverage diagnostics. Context growth alone does
not establish a quality regression. The model filter leaves this panel unchanged
and displays its unsupported-filter note.

## Health population and normal range

Summary groups interactive root sessions from Claude Code, Codex and Antigravity
by harness and root model. Unknown roles are excluded from roots and inferred
descendant membership; known top-level Antigravity sessions are interactive by convention. Descendants
contribute their turns, uncached-plus-output tokens, tool calls/errors and
compactions; active time and interruption incidence belong to the root. A pooled
error rate divides known errors by the calls with that reading. Median turns,
tokens and active seconds differ from the mean interruption flag. Compaction incidence
is the share of session trees containing at least one event of a given class: idle
observed, idle inferred, pressure inferred, or unknown. A tree can appear in more
than one class. Copies with a shared event ID count once. Their explicit reason
takes precedence over inference. Conflicting inferences resolve to unknown.
Older snapshots with only a compaction total report those compactions as unknown.
Root active seconds are not the elapsed wall-clock or the descendant work total.

The 24h, 7d and 30d windows are fixed-length intervals ending at snapshot build;
24h is the default. The structured summary includes every harness/model cohort
with at least one root in that window, without a folded `other` field; historical-
only groups remain available for normals but have no current row. A displayed
cell with fewer than ten roots is dim. Its normal uses up to 30 full local days
before the window's start day; a day needs at least three samples, and at least
seven eligible days establish the median and inclusive p10–p90 band. A value
outside the band is marked, and more than one band-width away is marked stronger.
Non-color output uses arrows. Missing inputs, including words per reply and
unrecorded Codex hook measures, remain unavailable. The snapshot's measure list
says which harnesses record hook runs (`hook_runs`) and cache-write tokens
(`cache_write_tokens`); the usage tables carry null where a harness does not record
them. The page shows failure labels where available. Loops, test runs and CI
remain pending. `obs report tests` shows collected test timings.

Pretty summary uses four full-width panels in one vertical column: sessions,
hooks, 30-day trend with recent changes, and elsewhere/freshness. Rounded borders
separate adjacent panels without blank lines. Each has one space of padding per
side, leaving terminal width minus four cells for content. Overlong titles and
labelled dividers wrap inside a plain border. Borders, dividers and keys are dim
when color is enabled; titles stay unstyled. Each panel names its own missing
snapshot tables with the build command. A missing session table has no key.

Readings keep anomaly colors and directional arrows. Eligible differences appear
in parentheses beside their readings, such as `47 (+5.5)`, using the unrounded
normal and the metric's units (percentage points for rates/incidence). Five to
nine roots show dimmed differences; one to four roots have no comparison.
An unavailable reading stays `–`; an unavailable comparison has no parentheses.
`low n`, `no normal` and `partial` qualify sample size and historical support.
Nonzero changes smaller than display precision use signed less-than values.
Turns differences round half-even to at most one decimal, without trailing `.0`;
`+<0.1` and `−<0.1` distinguish small changes from exact `0`. Active time shows
seconds until it rounds to a minute (`9s`, `+6s`, `+<1s`). The pretty `words` column
appears only when a displayed, unfolded cohort has a reading; JSON retains it.

Hook tables apply the same rules to their shared turn-end sample cohort, not
session counts. A zero-sample hook row has no `low n`: its notes say `not recorded`
(and count `–`) when the harness records no hook runs, `no samples` (count `0`)
when none fall in the window, or `coverage unknown` (count `0`) when the snapshot
predates that measure entry.

Each table independently uses one line per cohort when all its natural-width
columns fit: harness, model (sessions only), `n`, metrics and notes. Otherwise it
uses a shared metric heading indented four cells, then each cohort's identity
line and indented metric line. Identities read `harness · model · n sessions`
or `harness · n samples`, followed by notes when present, and wrap at word
boundaries. Numeric readings never clip: irreducible lines overflow without a
right border. Columns have two-space gaps and left-aligned metric headings.
Values align on their right edges; each metric reserves its widest arrow slot
(zero, one or two cells), followed by aligned, left-justified parentheses.
All geometry is computed before color; SGR changes no visible spacing.

Below the session table, a labelled divider introduces the per-class compaction
incidence table, with the same cohorts and layout rules. The key follows below a
second divider, with any `other:` fold line above it. Key lines wrap to the content width:

```text
medians: turns/tokens/active; pooled rate: tool err; incidence: interr/compaction
Δ in ( ): difference from normal, the median of the preceding 30 full local days (n ≥5)
↑ ↓: outside the p10–p90 normal band; ↑↑ ↓↓: more than one band-width outside (n ≥10)
low n: <10; partial/no normal: history support; –: unavailable; sign is not good/bad
```

Summary also shows main-thread hook block share/duration, 30 local days of trend
and recent change markers. Graphs span zero to each series' labeled maximum,
with distinct `·` recorded-zero and `×` none-recorded marks. For tokens/errors,
no event rows do not distinguish inactivity from unavailable coverage. Change
markers use v/m/l for a single version/model/instruction event, ? for an unknown
kind and a blank for none. A date with several entries shows its most significant
kind, ranked v > m > l > ?, uppercased (`V`, `M`, `L`; several unknown entries
stay `?`). The key reads `changes: v version; m model; l instructions; ? unknown;
V M L: several that day, most significant`. Dated changes are
separated by a labelled divider below the graphs and their divided-off key;
proximity does not imply causation. Recent-change text still clips to the
content width, and the details command follows it. The recent-change divider
appears only with changes or their not-built line.

Pretty folding is a read-time choice for cohorts with one to four roots. It
folds all small cohorts totaling at least ten sessions when that saves space;
otherwise it folds the smallest suffix of at least two small cohorts needed to
fit a known terminal height, reserving one line for the prompt. A single cohort
is never replaced with an other line. Without a known height, only population
folding applies. Actual physical lines, including panel borders, dividers, both cohort lines,
wrapped identities and keys, the other line, hooks, graph height and footer count
toward that budget; large-cohort/fixed-section overflow
can remain. JSON is always unfolded. Build/index freshness is last, inside the elsewhere panel's bottom border when
it fits; otherwise it follows the plain border, wrapped to the terminal width.
Freshness warnings take priority on the first line: the complete sessions title
fits in the top border first, then only `obs · STALE · index age unknown` (as
applicable) with the descriptive title inside. If even that warning title cannot
fit, a compact warning line precedes the plain border. At 24 columns it can show
`STALE; index age unknown`; below that, warnings wrap at the semicolon, STALE
first. At least one warning remains on the first line, and at 24 columns or more
all applicable warnings do.

`tasks` lists missed recurrences, elapsed deferrals, aged documentation findings
and long-doing tasks as of the snapshot build. The `revisits` table ranks elapsed
deferrals by open dependents and days elapsed, with the claimed defer date,
parent and latest park. Long-doing rows show their inferred shape and the
claimed waiting actor and reason. These tables also appear in the web Attention
section, and the summary includes their counts. Run `obs index` before building
to populate defer dates on records indexed by earlier versions.

`attention --all` prints each drift finding; otherwise
pretty output groups drift by harness, series and cause. `changes` lists markers
and integrated tooling feat/fix commits (7d default, 30d optional).

In the obs configuration file described in [operations](operations.md),
`[dashboard]` marker_projects defaults to dots, lore and hq; commit_projects defaults
to band, flows, hq, lore, ops and tasks. Unavailable projects yield diagnostics;
linked projects use their configured code checkout for tooling commits. A marker
near a change is context, not proof of its cause.

## Bounded calibration and benchmark

```sh
python3 scripts/health_calibration.py --state-dir INDEX_COPY --out NEW_DIR --days 1
python3 scripts/snapshot_bench.py COMMIT --index-copy INDEX_COPY --runs 1 --cold 0
```

Health calibration reads a fixed index copy and writes health facts and sample/color
counts at local 18:00 for each chosen day. `--now-ms` fixes the observation clock;
`--end-day` selects the final local date. The output must be new and outside the input
state. The script detects input changes and leaves the report incomplete on failure.
Settled historical trees have known indexed ends at/before the cutoff; later or
unknown ends are counted separately, without a claim of permanent closure.
Its `rows` counts all nonempty current harness/model cohorts, and `sessions`
sums their roots. The report's method states this population; older saved reports
may count only cohorts with at least five roots and are not rewritten.

Snapshot benchmark compares one or more commits against the same copy and clock.
`--copy-to` uses SQLite backup, not a copy of the live database file, and keeps
published view inputs for reuse. `--index-copy` reuses that state. A schema mismatch
refuses the run. Each commit runs in a fresh process on one allowed CPU; warm and
optional file-cold runs precede profiling and query-plan collection. `--analyze`
adds a separate run on another copy and can be expensive. Start with the bounded
example, inspect its verdict, then widen only when needed.

A warm build is benchmarked against a reuse store. `--save-store FILE` keeps the store the
last run leaves (an establishing run leaves one); `--store FILE` makes every run build
against its own private copy of FILE, so FILE is never modified and every run starts from
the same stored state. Each run's record carries the build's `reuse` report. A `--store`
run is accepted only when its report is `warm`, or `from_scratch` with the reason
`verification_due` and the outcome `equal` (a due build continues with the from-scratch
rows); any other report lists the run under `reuse_not_accepted` and fails the verdict, since
a fallback to from scratch gives the same tables hash by design. A store run takes the index
lock in the copy's directory, so that directory must be private (mode 700): `--copy-to`
makes it so, and a store run on an `--index-copy` directory that is not private is refused.
A tree whose `snapshot` takes no `store` parameter refuses both options. The profile and
plans runs file the reuse steps under `reuse.freeze`, so the owner phase's seconds and
virtual-machine steps can be read.

The benchmark uses Linux CPU affinity. It times the snapshot computation,
excluding the static page write.
Acceptance requires identical table hashes, no failed section and every explained
statement at or below the 900-cursor headroom ceiling. A failed verdict exits 1
and retains its JSON evidence.

Each run also records its worker's user and system CPU seconds, waited-for children
included, beside process wall seconds over the same interval (startup and decoder
preparation included), and their ratio as `cpu_share`. Warm runs are numbered into
interleaved rounds. A round is `complete` when every version ran once in it and
`flagged` as contended when any version's worker has a share strictly below 0.75, the
cutoff obs-ea70a1 measured on warm, pinned fixture runs; file-cold, analyzed, profile
and plans runs are not judged. Each version keeps `warm_seconds` and `warm_median`
over every round and adds `warm_unflagged_seconds` and `warm_unflagged_median` over
complete unflagged rounds. `timing` gives the total and unflagged round counts, each
round's `complete`, `flagged` and per-version shares, and `result`:
`compared_on_unflagged_rounds`, or `insufficient_clean_evidence` when none remain.
Timing never changes acceptance or the exit status. The flag marks substantial
off-CPU time; I/O waits can also trip it, and frequency, memory or milder
interference can slow a run whose share stays high.

The profile run times each dashboard step exclusively: every table producer of the
snapshot, the health producers (`health_sessions`, `health_hooks`, `health_daily`,
`health_markers`, `health_commits`), `resolve`, the one owner resolution the build's
windows read, `prepare:health`, the health window's owner tables read from it inside
the health build, and `apply_views` wherever the view definitions are applied.
A step that runs inside another is reported as `<step>:<caller>`
(`apply_views:cost_rows`, `prepare:usage_trend_tables`) and its seconds are taken out
of its caller's, so the steps add up to the time they cover and `other` is what no step
covers. A `nested` block beside it reports `health_tables` in total, the SQL of each
`_health` query (`health_query:<view>`), and the trend stage's cohort load and
per-selection normalization (`usage_trend_collect`, `usage_trend_summarize`); these are
contained in the steps above and stay out of the `other` residual. The plans run files
each statement under the innermost running step among the snapshot's table producers and
`apply_views`, by the step's own name without the caller suffix, so the three `prepare`
calls share one key. It does not step the health producers: their statements are filed
under `snapshot`.

`test.html` beside the page exercises aggregation; code changes use the
repository's protected focused test route. Neither benchmark
nor calibration changes a live timer, launches a service or establishes efficacy.

The build command loads pinned harness declarations once. Each snapshot derives
question-label availability and observed/inferred skill evidence from that mapping;
OBS keeps its existing measure publication choices and unavailable reasons. Missing
capability data fails visibly rather than being treated as an unsupported feature.

For snapshots whose interface requires declarations, the benchmark worker loads the
selected tree's pinned metadata once before its snapshot timer. Historical snapshot
interfaces keep their existing call. Snapshot seconds exclude this preparation;
process wall seconds include it, so neither is a total-command performance claim.
