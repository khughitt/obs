# Eval records

Type: guide, data model; document types 1. This describes three formats, `eval-case` 1,
`eval-verdict` 1 and `eval-run` 1, with the private verdict ledger, the CLI commands
and their interpretive limits. The JSON output of `obs eval check`, `record` and `list`
is currently unversioned. Related: [Evidence ownership and limits](evidence.md)
and [Operating obs](operations.md).

## Purpose

Projects keep eval cases beside their own code, and obs holds the private verdict
ledger where results accumulate over time. obs validates cases, validates and
appends verdicts outside harness hooks, and folds the ledger on demand to show
verdicts by case and subject across versions. Each project keeps its own runner.

## Case record (`eval-case` 1)

By convention a case file lives at `evals/cases/<id>.md` in the owning project.
`obs eval check` accepts any path. The file opens with a `+++` line (an optional
leading UTF-8 BOM and CRLF line endings are accepted), holds TOML frontmatter up
to the next `+++` line, and then free Markdown narrative. The body is not
validated.

| Key | Rule |
| --- | --- |
| `schema` | Integer `1`. |
| `kind` | `"eval-case"`. |
| `id` | `^[a-z0-9][a-z0-9-]{0,63}$`, equal to the file stem. |
| `title` | Nonempty string. |
| `subject` | Table `{kind, name, version}`. `kind` (open; documented values: `skill`, `flow`, `rule`, `hook`, `parser`, `tool`, `model`, `configuration`) and `name` are nonempty strings. `version` is a nonempty list of distinct nonempty strings; a string containing `@HEAD` is a moving version that each verdict resolves, and every other string is fixed. |
| `inputs` | Nonempty list of tables. Required keys: `kind` (`session`, `task`, `fixture`, `note` or `query`) and nonempty `ref`. Optional nonempty string keys: `window`, `value`, `role`, `agent`, `session_cwd`. A `session` ref must be qualified `<harness>:<id>` with harness in `claude-code`, `codex`, `agy`, `pi` or `opencode`. |
| `expected` | Table. `type` is `boolean`, `choice` or `score`; `claim` is a nonempty string. `value` matches `type`: a boolean; one of `choices`; or a finite number (never a boolean, `nan` or `inf`). `choices` is required for `choice` (at least two distinct nonempty strings, never `"insufficient"`) and forbidden otherwise. `rubric` is required for `score` and optional otherwise. `reason` is an optional string. Score `value` is matched by equality. |
| `judge` | Table. `kind` is `check`, `question` or `human`. `check` requires `command` and `pass` with optional `cwd`. `question` and `human` require `question`. |
| `source` | Optional list of nonempty strings. |

obs checks that the optional input keys and a check's `pass` and `cwd` are nonempty
strings and does not interpret them. They tell whoever runs or reads the case what to
use:

| Key | Meaning |
| --- | --- |
| `inputs[].window` | The time span the input covers, such as `2026-09-30..2026-10-02` for a `query`. |
| `inputs[].value` | The content or value the input supplies, when `ref` only names where it comes from. |
| `inputs[].role` | The part this input plays in the case, when several inputs need telling apart. |
| `inputs[].agent` | The agent within a `session` input that the case is about, such as one subagent. |
| `inputs[].session_cwd` | The working directory that session ran in. |
| `judge.pass` | What the command must do for the check to pass, in words, such as `prints "1 passed"`. |
| `judge.cwd` | Where to run the command, in words, such as `flows checkout`. |

Any unknown key at any level is an error. For a valid file, `obs eval check --json`
computes:

- `revision`: the Git blob SHA-1 of the raw file bytes;
- `digest`: the SHA-256 of the parsed frontmatter serialized as canonical JSON
  (sorted keys, compact separators, UTF-8). Body edits leave `digest` unchanged.

## Verdict record (`eval-verdict` 1)

Verdicts are JSONL objects, one per line, at most 16,384 UTF-8 bytes both as
written and in canonical form (sorted keys, compact separators, `ensure_ascii=False`).
Unknown keys at any level are refused.

| Key | Rule |
| --- | --- |
| `schema` | Integer `1`. |
| `kind` | `"eval-verdict"`. |
| `case` | `{project, id, revision, digest}`. `project` is a canonical live tasks prefix (aliases are refused). `revision` is a 40-hex Git blob id; `digest` is the 64-hex frontmatter SHA-256. |
| `subject` | `{kind, name, version, version_at?}`. `kind` matches the case's `subject.kind`; `name` may narrow the case's subject name (for example a specific model configuration). `version` is a nonempty list of distinct nonempty strings with no `@HEAD`, compared as a set; `null` is allowed only for `recorded` verdicts. Optional `version_at` is a whole-second UTC time (`YYYY-MM-DDTHH:MM:SSZ`) declaring when the version came to exist. |
| `expected` | Exact copy of the case's `expected` table. |
| `answer` | Either `{"value": ...}` matching `expected.type` (finite non-boolean for `score`), or `{"insufficient": "<nonempty reason>"}`. |
| `detail` | Optional nonempty string. |
| `judge` | `{kind, identity, recorded_at?}`. `kind` is `check`, `model`, `human` or `recorded`; `identity` is a nonempty string (`<harness>/<model>[@<effort>]` for `model`, with `<harness>` from the allowed harness set). `recorded` requires whole-second UTC `recorded_at`; other judge kinds forbid it. |
| `evidence` | `{class, refs}`. `class` is `observed`, `inferred` or `claimed`. `refs` is a nonempty list of typed references `{role, kind, ref, sha256?}`. |
| `judged_at` | Whole-second UTC time (`YYYY-MM-DDTHH:MM:SSZ`), or `null` only for `recorded` verdicts. |

### Judge compatibility and evidence class

Evidence classes are determined by judge kind and case inputs and are never
promoted:

| Case `judge.kind` | Allowed verdict `judge.kind` |
| --- | --- |
| `check` | `check`, `recorded` |
| `question` | `model`, `human`, `recorded` |
| `human` | `human`, `recorded` |

| Verdict `judge.kind` | Required `evidence.class` |
| --- | --- |
| `check` | `inferred` if any case input has `kind = "query"`, `observed` otherwise |
| `model` | `inferred` |
| `human` | `claimed` |
| `recorded` | `claimed` |

### Evidence references

Each entry in `evidence.refs` carries `role`, `kind`, `ref`, and `sha256` (required for
`file`, forbidden for all other kinds). `role` is `run` for the judge's own execution,
`target` for what was judged, or `context` for anything else the judgment used, such as
a rubric, findings or the source of a recorded result. The kinds are:

- `session`: qualified `<harness>:<id>` from the allowed harness set;
- `file`: normalized absolute path to a regular, non-symlinked file with matching
  64-hex `sha256`;
- `commit`: `<repo>@<40-hex>`, where `<repo>` is a canonical live project prefix
  or `records`;
- `task`: canonical live task id (`<prefix>-<6-hex>`); aliases are refused;
- `record`: `<dataset>#<id>`;
- `fixture`, `query`, `note`: nonempty string.

Required references by verdict `judge.kind`:

- `check`: exactly one `run` reference, of kind `file`, pointing to an `eval-run` 1 file;
- `model`: at least one `run` reference of kind `session` or `file`;
- `recorded`: at least one `context` reference of kind `commit`;
- `human`: no judge-specific reference beyond the nonempty `refs` list.

### Run capture (`eval-run` 1)

A check verdict's `run` file is one JSON object with exact keys:
`schema` (`1`), `kind` (`"eval-run"`), `command`, `cwd`, `version` (nonempty list
of distinct resolved strings), `exit` (integer or `null`), `started_at` and
`ended_at` (whole-second UTC), `stdout` and `stderr` (strings). `obs eval record`
verifies that `command == judge.identity`, `set(version) == set(subject.version)`,
and `ended_at == judged_at`.

## Ledger and commands

Verdicts live in `<state dir>/eval-verdicts.jsonl` beside `eval-verdicts.lock`
(private mode `0600`, regular files with one link). `obs eval record` holds an
exclusive lock while reading the ledger, validating the whole batch, checking
case blobs via `git cat-file` in each project's registered checkout (`entry.checkout`),
verifying file checksums and run bindings, deduplicating canonically, and
appending with `O_APPEND`. `obs eval list` holds the shared lock. Neither command
runs from a harness hook, and cleanup never prunes the ledger.

- `obs eval check <paths...> [--json|--pretty]`: validates every given case file
  and reports all findings. Exits `0` when every file is clean (printing nothing
  in default pretty mode) and `1` when any file has findings. With `--json`,
  prints `{"files": [...]}` including `revision` and `digest` for valid files.
- `obs eval record --input <file.jsonl> [--json|--pretty]`: validates the entire
  batch before appending. On refusal, appends nothing, exits `1`, and names the
  offending line, quoting input keys or identifiers where relevant. On success,
  exits `0` and prints `appended=<n> duplicates=<n>` (or JSON with those counts).
  Identical retries and duplicates within one batch count as duplicates.
- `obs eval list [--project <prefix>] [--case <id>] [--subject <name>] [--json|--pretty]`:
  folds the ledger on read using exact filters and prints one table block per
  series (default) or one JSON object (`{"lines", "series"}`). Exits `0` on
  success and `1` if the ledger is damaged or torn.

### Listing series and flags

A series is keyed by `(project, case id, case digest, subject name, evidence class)`.
Evidence classes never compare across series, different subject names show side
by side, and a later frontmatter digest for the same case starts a consecutive
series marked `case changed`. A digest counts as later when it differs from the
first digest the ledger holds for that `(project, case id)`, whatever the subject
name or evidence class it was recorded under.

Within each series, verdicts group by `subject.version` set (`null` groups under
`version unknown` and never enters comparisons). Rows inside a version sort by
`judged_at` (undated first, ledger order breaking ties), and the version's answer
is the latest answered row. `insufficient` verdicts appear with their reason but
take part in no comparison.

- `no answer`: every verdict at that version is `insufficient`.
- `disagreement`: two answered verdicts at the same version differ.
- `version unknown`: `subject.version` is `null`.
- `unordered`: the version has no `version_at`, conflicting `version_at` values
  across its verdicts, or shares an agreed `version_at` with another version in
  the same series. Judgment time never orders versions.
- `changed`: an ordered version's answer differs from the previous ordered
  version that had an answer.
- `regression`: a `changed` ordered version where the previous answered version
  matched `expected.value` and this version does not.

With `--json`, `lines` counts the ledger's verdicts before the filters apply. Each
entry in `series` has `project`, `case` (the case ID), `digest`, `subject` (its name),
`class` (the evidence class), `versions`, and `case_changed`, which is present (and
true) only on a series marked `case changed`. Ordered versions come first, by date, then unordered
ones, then the unknown version. Each has:

| Field | Meaning |
| --- | --- |
| `version` | Sorted list of the version's strings, or null when unknown. |
| `date` | The `version_at` its verdicts agree on, or null. A version that shares its date with another keeps it here but is unordered. |
| `ordered` | Whether the version takes part in comparisons. |
| `answer` | The latest answered value, or null when there is none. |
| `matches` | Whether `answer` equals `expected.value`; null without an answer. |
| `flags` | List of the flags above. |
| `rows` | One entry per verdict: `answer` (`{"value": …}` or `{"insufficient": …}`), `matches`, `judge` (its identity), `judged_at` (or null) and `targets` (the `ref` of each reference with role `target`). |

## Limits

- **Host-local ledger.** `eval-verdicts.jsonl` is private, host-local, and
  neither synced nor backed up by obs. Listings cover only verdicts recorded on
  this host.
- **Recording requires local checkouts and files.** Recording resolves projects
  and task ids through `tasks resolve`, reads case blobs from each registered
  checkout, and verifies every referenced file on disk.
- **Judged cases only.** Unjudged cases do not appear in `obs eval list`.
- **Frontmatter edits split series.** Any frontmatter edit changes `digest` and
  starts a new series; body edits do not.
- **Declared version order.** Version ordering relies on the runner's
  `version_at`; obs does not independently verify release or commit times.
- **Evidence, not authority.** Verdicts grant no workflow gate and close no task.
- **Regression is not causation.** A `regression` flag reports an answer moving
  away from `expected.value` between ordered versions; causal attribution stays
  with the case and investigation.
