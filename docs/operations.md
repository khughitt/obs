# Operating obs

Type: guide, data model; document types 1. This covers local collection, indexing,
readiness and investigation. Observer envelopes and readiness accept versions 1
and 2 respectively; the current index storage schema is 22 (file schema 20). Other command reports
are currently unversioned unless stated. Related: [evidence](evidence.md),
[findings](findings.md) and [task profiles](postmortems.md).

## Setup and state

Use Linux with procfs mounted: the index writer opens SQLite through
`/proc/self/fd`. Use Python 3.11+, Git, `just` and the tasks CLI; Node.js is
needed for dashboard tests and the relay listing used by reconciliation. There
are no third-party Python packages. From a checkout, run `just setup` to check
Python, configure Git hooks and extract the runtime decoder pinned in
`harness-evidence.toml` from local hq Git objects. The [fixture quick start](../README.md#usage) shows how to
supply an hq clone and use a temporary home and state directory.
`bin/obs --help` works without installation.
In the main checkout only, `just install` links the `obs` launcher under `~/.local/bin`.
It refuses worktrees and an existing destination that is not a symlink.

`obs --state-dir PATH ...` selects private local state; otherwise it uses
`$XDG_STATE_HOME/obs`, or `~/.local/state/obs`. An explicitly set XDG state root
must be absolute. Keep the state directory owned by the current user in mode
0700 and private files in mode 0600 on a local filesystem. State writers that
use the private directory helper, including indexing, reject a symlinked path
component or a state directory with unsafe ownership or permissions. The index
writer also checks that the database is a private regular file with one link.
Read-only index commands such as `index-state` check for an existing file and
the expected SQLite schema. They can follow symlinks and do not apply the
writer's ownership and permission checks.

`OBS_FORMAT=json|pretty` chooses output unless an explicit format flag overrides it.
Subcommand `--help` lists its flags; `--state-dir` belongs before the subcommand.
Task/project reads use the tasks registry. Reports needing tasks or relay require
those legitimate sources; they do not acquire substitutes from private history.

State directory files beyond the index:

- `index.lock`: held exclusive by one index run; a dashboard build holds it shared and
  without waiting while it fixes the index state it reads, and resolves from scratch when
  a run holds it.
- `dashboard-build.lock`: held exclusive by one `obs dashboard build` from before it
  touches the reuse store until its page is published. A build that cannot take it is
  refused with `busy`, naming the holder's pid, publishes nothing and exits 1. Builds on
  different state directories are not serialized, even when they share an output directory.
- `dashboard-reuse.sqlite`: the dashboard build's reuse store, mode 0600, one file (a
  rollback journal, `-journal`, exists only during a commit). It is disposable: it is never
  the only copy of anything. Removing it, with no build running, makes the next build resolve
  everything from scratch and write a new one; that is how to force a from-scratch build.
  The build removes it itself after a defect. See [dashboard](dashboard.md#reuse-between-builds).

`obs dashboard build` exits 0 on success. It exits 1 when a section failed, when another
build holds the build lock, when the reuse store failed (the snapshot written was built from
scratch and the store removed) and when the store's daily self-check found a difference (the
snapshot written is correct and the store was rewritten). A non-zero exit with a published
snapshot therefore does not mean the snapshot is wrong: stderr and the result's `reuse`
object say which case it was.

## Bounded observer collection

```sh
obs ingest < reduced-envelope.json
```

The recorder reads one UTF-8 JSON envelope through EOF, within 100 ms and 16 KiB.
The appended JSONL record is also capped at 16 KiB including its newline.
It writes `<state dir>/events.jsonl` with one `O_APPEND` write, no writer lock, repair write
or per-event fsync. This gives local append visibility, not power-loss durability.
Success is silent with exit 0; failure is exit 1 with an `obs-ingest-failed` JSON
stderr record naming exception category and errno, without echoing input.

The envelope has exactly `schema`, `type`, `subscriber`, `event`, `registry`,
`changed`, `reaped`. Unknown fields are rejected. Schema is integer 1; type is
`event` or `reconcile`; subscriber is nonblank; changed is Boolean. Reaped is a
list of qualified IDs for `claude-code`, `codex` or `opencode`.

Registry has exactly `generation` and `revision`. A null generation requires a
null revision; otherwise generation is a UUID and revision is a nonnegative safe
integer. Reconcile envelopes require a null event. Event envelopes require:

| Event field | Meaning and allowed values |
| --- | --- |
| schema | Integer 1. |
| kind | session-start, prompt, before-tool, activity, idle, needs-input, needs-approval, turn-end, turn-error or session-end. |
| harness | claude-code, codex or opencode. |
| nativeEvent, sessionId | Nonblank producer event name and native session ID. |
| agentId | Exactly harness + `:` + sessionId. |
| cwd | Nonblank absolute directory path. |
| tool | Before-tool: exactly an object with nonblank name; otherwise null. |
| stopHookActive | Optional Boolean. |

The log wrapper has `schema: 1`, `received_at` (receiver epoch milliseconds,
nonnegative safe integer) and the validated `envelope`. The recorder rejects raw
tool input, full guard envelopes, invalid identity and oversized output. A short
write is an error and remains partial evidence for readers. No hooks or timers
are installed by obs, and observer failure changes no guard decision.

## Index and replay

```sh
obs index --json
obs index --harness codex --project demo --json
obs index --harness agy --json
obs index --harness pi --json
obs index --full --json
obs index --replay ARCHIVE_DIR ORIGINAL_ROOT --json
```

Indexing incrementally writes `index.sqlite` from Claude Code, Codex, Antigravity
and Pi CLI/RPC transcripts, registered task records and local test-run evidence.
It reads no symlinked transcript file and never modifies a store. Missing files keep their indexed
history and a missing timestamp; when a moved project directory re-indexes the
same session ID from a present file that covers its turns, tool calls, turn ends
and human turns, the missing row is marked superseded so session reports do not
count it twice. A stale file schema or extractor stamp triggers a reparse of a
present file. Each file's stamp combines shared versions with versions for its
harness. Archive replay uses the same stamp for the original file's harness.

Default transcript roots come from `hq homes --json` schema 1 on `PATH`, including
declared work homes and Codex archives. A missing command, invalid registry, or missing
declaration for a selected default harness fails discovery. The pinned decoder enumerates
files under those roots. `OBS_CLAUDE_PROJECTS`, `OBS_AGY_BRAIN` and `OBS_PI_SESSIONS`
each replace a harness's roots with one directory. `OBS_CODEX_SESSIONS` accepts one
directory or an OS-path-separated list. Setting an override for every selected harness
lets the index run without HQ store discovery.
For a full isolated run, set `OBS_CLAUDE_PROJECTS`, `OBS_CODEX_SESSIONS`,
`OBS_AGY_BRAIN` and `OBS_PI_SESSIONS` to explicit test-owned directories.
An absent or empty override selects defaults.
When a Codex rollout moves from a configured live root to its paired archive
root, obs can keep its file ID and record the former path in the index's
relocation history. The original path must be absent. Obs checks the recorded
thread identity and hashes the entire previously indexed span at the new path.
An unchanged rollout keeps its existing rows. An extending rollout is decoded
at its new location and keeps its file ID. For overrides, select both sibling
roots named `sessions` and `archived_sessions`. Unproved moves and copies
already indexed separately stay visible in the duplicate-thread count. The
index summary also reports overlapping live responses. Session-ID lookup can find the archive path. Saved direct record references
keep their original paths and can report them missing.

Repeatable replay pairs read an archive mirror using original logical paths,
keeping file identity and missing marks. A live original wins and is skipped.
Replay of a retired path can find its relocated file. If the archive location
is still present, replay skips it as live. When it is missing, the mirror must
prove the relocated file's indexed span. Multiple historical owners or a path
whose absence cannot be established cause a replay refusal. Before rewriting an existing indexed span, the archived prefix must hash to the
recorded digest. Divergence is refused; missing old digests remain unverified.
Archive/store overlap and an unknown original store root are invalid; an
Antigravity `ARCHIVE_DIR` must be named `brain`. Replay
excludes `--harness` and `--project`. Try it against a copy with `--state-dir`.

Only one index writer holds `<state dir>/index.lock`. `busy` names a competing holder;
`index_failed` covers a failed index read/write; `replay_invalid` rejects a pair
before indexing, `replay_diverged` reports differing archive bytes, and
`replay_unresolved` reports paths with unresolved relocation evidence. The latter
two report per-file refusals after indexing other eligible files. Inspect
partial tails, malformed records, missing usage, attribution and stale-extractor
counts before relying on totals. A failed source is not zero activity. Broken decoder
transport is also an index failure; it cannot finish the run as an empty success.

Indexing uses the pinned decoder for every harness. The command owns one persistent
client, starts it only for changed files and closes it on success or failure. Tests
may supply a caller-owned client and checked discovery together.
The project filter batches headers before decoding, preserving the first truthy CWD
in the first 50 physical lines or side-input header evidence. Invalid CWD values,
unreadable sources and incomplete listings fail visibly; transcripts that disappear
remain in vanished/missing accounting. Archives are enumerated through the decoder and
decoded with original logical paths, logical-root side inputs and separate read paths.
Text output prints an
`evidence <harness> role_unknown=… mirrors_skipped=… side_input_redecodes=… nonhuman_user_events=…`
line per decoded harness (`nonhuman_user_events` is `null` when the harness declares
no `origin_kinds`). HQ supplies every harness's default
locations, path facts and side-input fingerprints. Codex and Antigravity are indexed
through the same pinned decoder. Spend uses its discovery, append-only Codex index
events for live usage, and bounded historical meter scans for credit replay.

## Readiness contract 2

```sh
obs index-state --json
```

This reads a current index snapshot and fresh file stats. It neither migrates nor
reindexes; missing/old indexes fail with `index_unavailable`, and other read failures
use `index_state_failed`. Top-level fields are `contract: 2`, `schema` (the file
schema: the `indexed_schema` a current file carries, which can trail the database's
own schema after a database-only migration), `observed_at_ms` and ordered `files`.

| File field | Meaning |
| --- | --- |
| path, harness | Recorded logical path and transcript adapter. |
| size, mtime_ms, device, inode | Indexed file metadata; mtime is epoch milliseconds. |
| byte_offset, partial_tail | Parsed byte position and whether the final record is incomplete. |
| indexed_schema, missing_since_ms | Schema used to parse the file and missing timestamp or null. |
| indexed_span | `{length, sha256}` of parsed bytes, or null without a fingerprint. |
| observed, observed_error | Fresh `{device, inode, size, mtime_ms}` from stat following symlinks, or null plus errno name when stat fails. |
| symlink | Whether the recorded path is a symlink, or null when lstat fails. |
| malformed_lines, unrecognized_records | Parser coverage counts; these are reported separately from readiness. |
| identity | Codex `{thread_id, filename_id, ancestors, conflicts}`; null for other adapters. |
| ready, not_ready | Boolean conjunction of readiness checks and ordered reason-code list. |

The pinned decoder supplies filename conventions through a zero-byte batch over
explicit harness roots. The batch covers the reader-profile harnesses (Claude Code
and Codex); Antigravity rows carry no filename claim and a null identity. Historical paths outside today's configured roots get a
neutral parent root for their recorded harness, without enumerating a store. The
strict `filename_identity.index_thread` claim preserves the lowercase rollout-name
rule; it remains separate from recorded identity, including on missing paths and
archive read-path aliases. Fresh source failures still appear in `observed_error`.

The five metadata consumers read published top-level `identity`, `usage_source`,
`run_diagnostics` and `command_diagnostics` as applicable, never opaque decoder
resume data. Historical missing or null metadata remains unknown; no backfill or
migration is required. Store defaults come from HQ. The pinned decoder selects project
headers. Project CWD
selection stops at its first applicable record within 50 lines; session-log recorded
identity retains its independent 50-line window.

Reasons are `index_schema_stale`, `extractors_stale`, `missing`, `unavailable`,
`replaced`, `modified`, `fingerprint_missing`, `observation_unstable`, `partial_tail`,
`unread_bytes`, `identity_missing`, `identity_conflict`, `identity_mismatch`.
`extractors_stale` compares each file's stamp against the current stamp for its
harness. A row marked `missing` is outside the indexer's selected population.
Its stale reasons persist while it remains excluded. A row with `missing` and
`symlink: true` identifies an excluded historical alias, even when the link's
target contributes fresh `observed` metadata. The symlink fact is diagnostic.
Ready also requires current schema, matching metadata, stable
digest-backed complete bytes, no unresolved session role (`role_unknown` reports
`identity_missing`) and, for Codex, matching unconflicted filename/content thread
identity.
A rewrite preserving all checked metadata can still appear ready: before any
external prune, its operator must freshly hash live and archived bytes against
the recorded indexed span. After a proved native Codex move, the readiness
record follows the current archive path. The retired path and its earlier
missing mark remain in relocation history. Obs provides no deletion permission.

## Other local procedures

- `obs sweep --json` replaces the static-context snapshot from existing configured
  instruction, rule, skill-description and startup-hook sources. Missing files are
  skipped; dynamically loaded tool definitions stay transcript-derived.
- `obs join demo-000001 --worktree CHECKOUT --json` reads one normalized task/session
  join. `--claims FILE` overrides the shared claim store; missing stores are empty.
  It resolves canonical task aliases first; lookup/read failure is `join_failed`.
  A claimed gate or next step remains claimed evidence.
- `obs reconcile --json` folds at most 1 MiB of new events, reads the registered
  relay listing and task/claim evidence, and publishes derived state and findings.
  A shared 10-second deadline yields incomplete coverage. A failure before view
  publication leaves the previous findings visibly aging. It never runs index or
  discovers a transcript store.
- `obs findings --json` reads the published view, including its stale/error verdict.
  See the linked findings contract for kinds, fields and consumer obligations.
- `obs baseline --input episodes.jsonl --summary summary.json --window-minutes 10`
  counts the status-question proxy from explicit prepared episodes. It writes
  baseline.json and reads index population; it does not open transcripts or label
  human intent. Unknown join, incomplete window, no next human turn and missing
  label are excluded in that order. The input hash and extraction summary qualify
  its denominator; this proxy alone establishes no trial effect.

## Live spend signals

`obs spend` detects agent trees whose token spend is far outside normal and publishes
`spend-signals.json` for consumers; [spend signals](spend.md) is its contract.

- `obs spend baseline --json` computes each harness's trip threshold from the index (K times
  the p99 of 72 h tree peaks over `history_days` of history, excluding past episodes) and
  writes `spend-baseline.json`. It needs a current index.
- `obs spend watch --json` runs one bounded producer cycle: it reads new transcript bytes,
  keeps episodes, computes Codex credits, publishes the signals file, then sends desktop
  alerts (`notify-send`) with what is left of the cycle.
- `obs spend replay --from DATE --to DATE [--expect ROOT] [--lead ROOT] --json` replays the
  detector day by day over the index and reports crossings, transients and an acceptance
  verdict.
- `obs spend seed-history --from-replay FILE --sha256 HEX --json` imports an accepted
  replay's episodes into a `spend-state.json` with no episode history (it keeps the file's
  other state), so the baseline excludes known runaways from the start.

Tune them in the `[spend]` table of `$XDG_CONFIG_HOME/ops/obs.toml` (else
`~/.config/ops/obs.toml`; with neither variable set, an error). An unknown key, a wrong type,
or a value that is not positive and finite is an error. Keys and defaults:
`k_claude_code` 5.0, `k_codex` 3.5, `window_hours` 72, `info_window_hours` 24,
`history_days` 30, `min_trees` 200, `close_ratio` 0.8, `cycle_seconds` 20.0,
`publish_reserve_seconds` 4.0, `slice_bytes` 8388608, `starve_cycles` 3, `stale_ms` 600000,
`baseline_max_age_days` 7, `timer_interval_s` 120, `timer_accuracy_s` 15, `admit_factor` 2.0,
`codex_s_per_mb` 0.155, `claude_s_per_mb` 0.38. A Codex slice is admitted when its size
times `codex_s_per_mb` times `admit_factor` fits what the cycle has left; the factor also
absorbs the second decode of each line for its rate-limits sample, which the measured rate
does not include. A Claude Code read is admitted on its size times `claude_s_per_mb`. The
two timer keys must match ops's `obs-spend.timer`. Ops ships the `obs-spend` and `obs-spend-baseline` timer units and their
install order (ops `docs/operations.md`).

## Execution environment

```sh
obs env sample --json
obs env stamp --json
obs env show claude-code:SESSION_ID --pretty
obs env diff tool:obs --since 7d --baseline
obs env diff instruction:instructions:~/.claude/CLAUDE.md --from codex:SESSION_ID
obs env components --since 2026-01-01 --until 2026-01-31
```

`obs env sample` and `obs env stamp` append observations of the installed tools to
the environment ledger; `show`, `diff` and `components` read the index.
[Evidence](evidence.md#execution-environment) gives each value's evidence class and
the limits of the host baseline and the stamp. Each `obs env` subcommand also accepts
`--state-dir` after its name.

### Configuration

The `[environment]` table of `$XDG_CONFIG_HOME/ops/obs.toml` (else
`~/.config/ops/obs.toml`; with neither variable set, an error) names what is
resolved. There is no built-in default.

```toml
[environment]
bin_dirs = ["~/.local/bin", "~/.cargo/bin", "~/.agents/bin"]
skill_dirs = ["~/.agents/skills"]
system_dirs = ["/usr/bin"]
wrappers = ["wrapper"]

[environment.runtimes]
wrapper = "~/opt/wrapper/lib"
```

| Key | Type | Meaning |
| --- | --- | --- |
| `bin_dirs` | list of strings, required, may be empty | Ordered executable directories. A host sample resolves every entry name found in them, in this order. The order is the sample's stated precedence, never an observation of a session's PATH. |
| `skill_dirs` | list of strings, required, may be empty | Skill roots. Every entry is inventoried; skills carry no name-resolution meaning and are never `diff` components. |
| `system_dirs` | list of strings, required, may be empty | Searched after `bin_dirs` by host samples, for declared external tools only. |
| `wrappers` | list of executable names, optional | A resolved launcher listed here with no runtime path has an unknown runtime with reason `wrapper_runtime_not_configured`. |
| `runtimes` | table of `name = "path"` strings, optional | The path whose identity is recorded as the runtime beside the launcher. A runtime path also identifies a wrapper on its own. With neither setting, the launcher identity alone is recorded. |

Each directory and runtime path must be absolute after expanding a leading `~` or
`~/` from `HOME`; `~user` is refused. An unknown key, a missing directory key, or a
value of the wrong type is an error. A directory that does not exist at sampling time
is an error. Without the table, `obs env sample` and `obs env stamp` fail with
`not_configured` and `obs index` reports `environment: not_configured`. Each record
carries `config_sha256`, the sha256 of the table as written.

### Host samples and session stamps

```sh
obs env sample [--state-dir DIR] [--json|--pretty]
obs env stamp [--state-dir DIR] [--json|--pretty]
```

`obs env sample` resolves every entry name of `bin_dirs` over `bin_dirs`,
inventories `skill_dirs`, and resolves the declared external tools over `bin_dirs`
then `system_dirs`. The declared names are the union of the latest `tools:`
declaration of each task that is not done or dropped, read from the index in the
state directory, which is opened read-only. Without an index, nothing declared is
resolved and the record says `declarations: "unavailable"`. The sample also records,
per checkout, the HEAD reflog entries git retains since the last host sample that
read that checkout. Reflog times are whole seconds, so the window starts at the start of
that sample's second, and an entry from that second can appear in both samples. The
first sample to read a checkout records every retained entry.
When the results equal the last full host sample's, the record stores `same_as`
with that record's digest instead. Sampling reads backwards from the end of the ledger
until it has the last full sample and the relevant checkout history.

`obs env stamp` is opt-in session-bound identity. Run it in a session's own tool
shell; nothing runs it automatically. It runs `relay whoami --json` and writes nothing
unless that returns `status: resolved` with an agent id and a host. The record is
keyed by the qualified agent id, such as `claude-code:<id>`. It then resolves the same
names as a host sample, declared names included, on the shell's own PATH in its order.
An empty or relative PATH entry is resolved against the working directory. The record
keeps the PATH as written and the working directory. Each name's winner, `skipped`
entries (with their reason) and `shadowed` entries carry the directory as written in
`dir` and, when the absolute directory differs, that directory in `resolved_dir`. A
stamp covers that one invocation, and a session may hold several.

Both commands run git, `tasks projects --paths --json` and, for a stamp,
`relay whoami --json`; no resolved tool is executed. Git itself runs each sampled
checkout's own repository-configured filters, because that is how it computes the
checkout's status and diff. hq's required `harness-state` clean filter is a known
case: every sample that reads a dirty hq checkout runs it, and a failing required
filter makes that sample report `error`. Git runs with `core.fsmonitor=false`, and its
diff with `--no-ext-diff --no-textconv`, so a repository's filesystem monitor,
external diff and textconv drivers are not run. Git gets an environment built key by
key, and `tasks` and `relay` get the caller's environment without its `GIT_*`
variables, so no inherited `GIT_*` variable reaches any of them. Paths under `$HOME`
are stored as `~/…`.

Success exits 0. JSON output is a summary, never the record itself:
`{"status": "sampled"|"stamped", "kind", "offset", "digest"}`, plus `same_as` when the
record names an earlier full one. `digest` is the appended record's own digest, as a
later `same_as` would name it. Pretty output is one summary line. Failure exits 1 with
an error kind: `not_configured`, `lock_timeout`, `no_session` (stamp only) or `error`,
with detail `<exception type>: <message>`.

### Ledger

Both commands append to `<state dir>/environment.jsonl` (by default
`$XDG_STATE_HOME/obs/environment.jsonl`, or `~/.local/state/obs/environment.jsonl`).
It is append-only primary evidence. Obs cleanup never removes or rewrites it, and the
index's environment tables are rebuilt from it. The file is private (mode 0600, one
link, in the 0700 state directory). Writers and readers both lock the `.jsonl` file
itself: an exclusive lock to append, a shared lock to read, each waiting up to
10 seconds before `lock_timeout`. A writer appends a newline first if the file does not
end in one, writes one line and calls `fsync`. A reader never creates or writes the
file.

Each line is one JSON record with `schema` 1, `kind` (`host_sample` or
`session_stamp`), `host`, `observed_at_ms`, `sampler` (the obs checkout's `revision`
and `dirty`), `config_sha256`, `declarations`, and either `results` (`tools`,
`skills`, `declared`) or `same_as`. A host sample adds `reflog`; a stamp adds
`session_key`, `path` and `cwd`. A line is invalid when any of these is missing or
mistyped, down to each `results` entry (a tool or declared entry's `name`, `status`,
`skipped`, `shadowed` and a found entry's winner with its `dir` and identity fields; a
skill's `namespace`, `dir`, `name` and identity) and each reflog event (`checkout`,
`new`, `at_s`, `message`). Readers skip an invalid line and report it as
`damaged_line` with its offset, never truncating or repairing the file. Bytes after
the last newline wait for a later read. A gap is the time between valid records.

### Index step

Each `obs index` run, replay and filtered runs included, takes one host sample after
its task phase, so this run's `tools:` notes are declared. It then loads the ledger
incrementally into the `env_records`, `env_entries`, `env_reflog` and `env_cursor`
tables; `--full` clears them and reloads from the start. A reflog event already stored
for the same host, with the same checkout, `new`, `at_s` and message, is stored once,
so overlapping or same-second samples do not list it twice. A failed sample or load
never fails the index. The JSON report carries:

```json
"environment": {"status": "sampled", "reason": null, "offset": 52817,
  "load": {"status": "loaded", "records": 1, "diagnostics": [], "pending_tail": false}}
```

`status` is `sampled`, `not_configured`, `lock_timeout` or `error`; `reason` is null
or `<exception type>: <message>`; `offset` is the appended record's ledger offset, or
null. `diagnostics` lists `damaged_line` entries. A failed load is `"load": {"status": "error", "reason": "<exception type>: <message>"}`.
It keeps the previous rows and cursor. A ledger replaced, truncated or rewritten
behind the cursor fails every load until `obs index --full`. Any status other than
`sampled` also prints `obs index: environment <status>: <reason>` on stderr, and a
failed load prints `obs index: environment load error: <reason>`. A host without the
`[environment]` table therefore prints the `not_configured` line on every run. Pretty
output adds `environment status=<status> load=<status>`, with `records=<n>` after a
successful load.

Incremental loads hash the ledger prefix to verify the cursor, then decode only complete
lines after it. A `same_as` must name an earlier full record, found in the current batch
or by digest in the index.

The index records each transcript file's `store_origin` (`default`, `override` or
`replay`) and `index_host` from the latest run that read it. The host baseline uses
the recorded host for `default` files. Older rows without an indexing host have
an unknown baseline until a run reads them again.

### Optional sampling timer

Ops ships `obs-env-sample.service` and `obs-env-sample.timer`, which run
`obs env sample` every 5 minutes. They are not installed: without them, host samples
come from `obs index` and manual runs. Installing the timer is a host change that
needs the user's approval. The install steps are in ops `docs/operations.md`.

### Queries

```sh
obs env show SESSION [--state-dir DIR] [--json|--pretty]
obs env diff COMPONENT [--from SESSION] [--baseline] [--project PREFIX]
    [--harness claude-code|codex|agy|pi] [--since WHEN] [--until WHEN]
    [--state-dir DIR] [--json|--pretty]
obs env components [--since WHEN] [--until WHEN] [--state-dir DIR] [--json|--pretty]
```

All three read the index read-only, in one snapshot. `SESSION` is
`<harness>:<session id>`; subagent rows are included.

- `show` prints the `session` (with its `host_binding` and `index_host`), `harness`,
  `instructions`, `tools` and `declared` sections. `tools` holds the session's
  stamps, the host baseline with its limit stated, the skills inventoried by those
  records, and the events during the session.
- `diff` takes `harness`, `harness_version`, `model`, `effort`,
  `instruction:<kind>:<key>`, `tool:<name>` or `declared:<name>`. Without `--from`,
  it prints `groups`, each `{value, class, basis, reason, sessions}`. A `tool:`
  component adds `unstamped`, and a group can carry `later_differing` and
  `untracked_unfingerprinted`. A `declared:` component adds `declared_unstamped`.
  `--baseline` adds a separate `baseline` section; it is accepted only with `tool:`
  and `declared:` and has no effect with `--from`. With `--from SESSION`, the output
  is `ref`, `differs`, `same` and `not_comparable`. A non-comparable reference puts
  every session under `not_comparable` with reason `reference_<why>`.
- `components` lists the sorted components present in the window: the four harness
  components when it holds a session, each initial instruction key, the tool and
  declared names stamped by its sessions or sampled in it, and names declared by a
  `tools:` note before its end.

A session is in the window when its start lies in `[--since, --until]`, where
`--until` names the last calendar day included (days are UTC); without them, the window is
unbounded. `--project` and `--harness` filter `diff`. A session with several current
rows is listed under `ambiguous` with its file ids. `model` and `effort` compare the
sorted distinct values over the session's responses.

Success exits 0. Failure exits 1 with an error kind: `invalid_session_key`,
`not_indexed` or `ambiguous_session` for `SESSION` or `--from`, or `env_query_failed`
for a missing index, a schema mismatch, an unknown component, or `--baseline` with a
component other than `tool:` or `declared:`. An `--until` before `--since` is a
usage error, exit 2.

## Session investigation and diagnosis

The reader searches the HQ-declared Claude Code and Codex stores. It uses the declared
home key, profile and store name in coverage and references. Ref paths are relative to the
declared home directory. The pinned decoder still applies its native filename and copy
rules. It reserves the `archived_sessions` basename for a Codex archive when labelling
duplicate records. Index overrides do not change what the reader searches. Standalone file
reads skip HQ unless asked to follow links. Their outside-root count is unknown without
the registry.

`bin/session-logs search --task demo-000001 --pretty` finds local session records;
`bin/session-logs show SESSION_ID --turn --pretty` reads turns.
`bin/session-logs show SESSION_ID --skeleton --pretty` reads a session at a glance:
each turn's span, call count and token totals, then one line per human or dispatch
input, assistant text (reasoning left out) and tool call. A call shows its wall time
(its result's record time less its own; `-` when the file holds no result) and its
exit (`ok`, `error`, `interrupted`, `no result` or `unknown`). The exit and the
tokens draw on the index as well as the file, and each value names its basis: token
totals sum the index's responses timed inside the turn, and are `partial` while the
index lags the file and `not_indexed` without it. Codex records carry no error flag,
so a Codex call's exit comes from the index alone. Injected context is left out unless `--injected` is given;
`--limit` counts turns. Search defaults to
30 days; `--all-time` removes that window. Role filters distinguish human,
assistant, tool calls/output, injected context, dispatch, metadata and unknown.
`--file` reads an explicit input; copies are excluded unless requested. Exact
record refs can use `--expect-sha256` to refuse changed evidence. This reader does
not index or rewrite stores. Its sources and coverage still determine what is found.

Quiet-hour and timezone configuration is optional at
`$XDG_CONFIG_HOME/ops/obs.toml` (or `~/.config/ops/obs.toml`): `tz` names an IANA
zone and `quiet` lists local `HH:MM-HH:MM` windows, including overnight windows.
Reports subtract configured quiet overlap only for measures that say so. Invalid
configuration is an error; a dashboard without a resolvable timezone needs `TZ`.
