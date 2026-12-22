# Execution environment

Type: guide, data model; document types 1. This covers sampling host tools, stamping a
session's own PATH, the `[environment]` configuration, the environment ledger (record
schema 1), its load into the index and the `obs env` queries. The configuration table,
command summaries, the index report's `environment` object and query outputs are
currently unversioned. Related: [evidence](evidence.md#execution-environment) (each
value's evidence class) and [operations](operations.md) (indexing and state).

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

## Configuration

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
value of the wrong type is an error. A missing `bin_dirs` or `skill_dirs` directory
errors. Without the table, `obs env sample` and `obs env stamp` fail with
`not_configured` and `obs index` reports `environment: not_configured`. Each record
carries `config_sha256`, the sha256 of the table as written.

## Host samples and session stamps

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

## Ledger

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
`session_key`, `path` and `cwd`. A line is invalid if any field above except
`declarations` is missing or mistyped, down to each `results` entry (a tool or declared
entry's `name`, `status`, `skipped`, `shadowed`, a found winner's `dir` and identity
fields; a skill's `namespace`, `dir`, `name` and identity) and each reflog event
(`checkout`, `new`, `at_s`, `message`). Readers skip invalid lines and report
`damaged_line` with its offset, never truncating or repairing the file. Bytes after the
last newline wait for a later read. A gap is the time between valid records.

`declarations` is `indexed` when the tool declarations could be read and `unavailable`
when they could not. A tool or declared entry's `status` is `found` or `not_found`. A
found entry's `winner` is an identity plus `dir`, the searched directory it was found
in as written, and `resolved_dir`, the absolute directory, when it differs from that
entry (for example an empty or relative entry, or one with a trailing slash). Otherwise
`winner` is null. `shadowed` lists later matches that could run. `skipped` lists every
candidate that could not run, before or after the winner, each with a `reason`:

| `reason` | Candidate |
| --- | --- |
| `dangling` | A link or path that leads nowhere. |
| `unreadable` | It could not be examined, or is executable but not readable. |
| `directory` | A directory. |
| `not_executable` | Not a regular file, or without execute permission. |

An identity's `kind` sets its other fields. The compared fields decide whether two
records show the same thing. A line is damaged when one of its identities has a `kind`
that is not in this table or lacks a compared field.

| `kind` | Compared fields | Shown, never compared |
| --- | --- | --- |
| `checkout` | `project`, `location` (`main`, `worktree:<name>` or `submodule:<path>`), `head`, `dirty`, `diff_sha256` (null unless a tracked path changed) | `realpath`, `untracked_only` |
| `file` | `realpath`, `sha256`, `size`, `mtime_ns`, `inode` | none |
| `dir` | `realpath`, `content` (always `unfingerprinted`) | none |
| `unknown` | `realpath`, `reason` | none |

An unknown identity's `reason` is `dangling`, `missing`, `unreadable`, `no_head`,
`unregistered_checkout`, `not_regular_file` or `wrapper_runtime_not_configured` (with a
null `realpath`). A wrapper's winner can carry `runtime`, the identity of the program
the wrapper starts.

## Index step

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

## Optional sampling timer

Ops ships `obs-env-sample.service` and `obs-env-sample.timer`, which run
`obs env sample` every 5 minutes. They are not installed: without them, host samples
come from `obs index` and manual runs. Installing the timer is a host change that
needs the user's approval. The install steps are in ops `docs/operations.md`.

## Queries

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
