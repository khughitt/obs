# Lore context comparison

Type: guide, data model; document types 1. Compare the bytes Lore delivers per
session in two dated UTC windows, before and after a dated cutover. Accepted
formats are `lore-context-input/1`, `lore-context-receipt/1` and
`lore-context-seal/1`. See [reports](reports.md) for the other `obs report`
views, the [dashboard](dashboard.md) for the comparison panel,
[evidence](evidence.md) for how delivered pieces are measured and
[operations](operations.md) for indexing.

## Commands

```sh
obs report lore-context --since 2026-11-16 --until 2026-11-29 --capture-input INPUT --write-receipt BEFORE
obs report lore-context --receipt BEFORE
obs report lore-context --receipt BEFORE --seal-input SEAL_INPUT --write-seal SEAL
obs report lore-context --since D --until D --capture-input INPUT --write-receipt AFTER \
  --before-receipt BEFORE --seal SEAL
obs dashboard build --out PAGE_DIR --lore-context-receipt BEFORE --lore-context-seal SEAL
obs dashboard build --out PAGE_DIR --lore-context-receipt AFTER
```

## Capture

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
`reverted` after one, `mixed` when a cutover falls inside the session, `unverified`
when the session's end is unknown.

Capture needs exactly one registered project with the prefix `lore` in
`tasks projects --paths --json`. It counts session reads of files under that checkout,
or under `~/.agents/skills`, `~/.claude/skills` and `~/.codex/skills`, as Lore reads.

## Capture input

The capture input is one JSON object. `schema`, `role`, `routes`, `projection` and
`threshold` are required, and unknown keys are refused.

| Key | Rule |
| --- | --- |
| `schema` | `"lore-context-input/1"`. |
| `role` | `"before"` or `"after"`. |
| `routes` | List of the route names in the compared set, or `"unknown"`. |
| `sources` | Your own note of where the inputs came from. Kept as given, not checked. |
| `cutovers` | List of `{harness, home, kind, at_ms, evidence}`. `home` is a home directory name without a slash, `kind` is `selected` or `reverted` and `at_ms` is UTC milliseconds. `evidence` is what shows the change, and cannot be empty. |
| `band_root` | Path of the Band attempt root, or null. |
| `projection` | `{status}` with `unknown`, `supported`, `unsupported` or `inconclusive`. `unknown` also needs a `reason`. |
| `threshold` | `{bytes}`, a positive integer. |
| `corrects` | The SHA-256 of the receipt this capture corrects, or null. |

```json
{"schema": "lore-context-input/1", "role": "before", "routes": ["global-file", "hook"],
 "projection": {"status": "supported"}, "threshold": {"bytes": 60000}}
```

A before window cannot contain a cutover. An after capture needs at least one, needs
`routes` and `threshold.bytes` equal to the sealed values, and needs both
`--before-receipt` and `--seal`; its window starts after the last day of the before
window.

## Seal input and seal

The seal input has `projection`, `routes` (a nonempty list) and `threshold_bytes` (a
positive integer). It can name the routes for a before receipt that left them
`"unknown"`. Its projection is `supported`, or `unsupported` with a nonblank `decision`
and `reason`:

```json
{"projection": {"status": "supported"}, "routes": ["global-file", "hook"],
 "threshold_bytes": 60000}
```

The seal (`lore-context-seal/1`) holds `receipt_sha256`, `measure`, `revision`,
`routes`, `projection`, `threshold_bytes` and `sealed_at_ms`. Input files may use any
JSON formatting. Receipts and seals must keep their exact bytes: sorted keys, compact
separators and a final newline.

## Receipts, seals and replay

Replay reads only the receipt. Receipts and seals are canonical JSON published
atomically to a new path; a different document at that path is refused, an edited
file no longer matches its digest, and a correction names its predecessor's digest.
A seal binds a verified before receipt's digest, route set, a supported projection
(or an `unsupported` projection carrying an explicit user `decision` and `reason`,
while `unknown` and `inconclusive` remain refused) and the final threshold. An
after capture requires that seal and embeds the exact before receipt, so one receipt
reproduces both windows on the report and the dashboard panel. Without a seal the
threshold is shown as provisional.

A corrected Codex before receipt requires an index refreshed with the new decoder
pin and the original before-window transcripts. Replay preserves the original
receipt's recorded coverage.

## Launch verdict and session means

Per named project, harness and role the launch verdict uses integers: K measured of N
eligible launches; evaluable with a fresh, complete inventory, K ≥ 5 and 5K ≥ 4N; a
breach when Σ(F + H) > threshold × K, where F is the initial global file and H every
initial hook additional-context string, in UTF-8 bytes of native parts. Fewer launches
or lower coverage is dormant; a stale or incomplete inventory is unavailable. Neither
clears a breach. Whole-session means use complete sessions only, as exact Lore bytes
(global file, verified Codex user-instructions segment) and an upper bound adding mixed
text (hooks, skill listings, Lore file reads, configured Codex developer instructions,
unsegmented AGENTS.md). A claimed reduction needs the after upper bound below the before
lower bound. Cells also split by exposure; the comparison pairs static before cells with
selected after cells of the same project, harness and role, and a launch change appears
only between two evaluable verdicts. A launch with no hook additional-context piece is
unmeasured: no hook record proves zero hook text. Unassigned sessions, exclusions
(crossing, unfinished, superseded) and unmeasured reasons stay visible. Codex launch
measurement uses the verified user-instructions segment and native hook fragments at the
first-response boundary. Later Codex hook fragments go in the unknown-trigger bin
because the transcript omits the event name. Configured developer instructions count
only toward the whole-session mixed bound. A Codex session with no identifiable
configured block has unknown coverage for that channel. An unattributed
developer-instructions block also makes this channel unknown, even if the session
contains attributed blocks. The whole-session record is partial, and launch bytes can
still be measured from the global file and hooks. Antigravity and Pi are listed as
unobservable.

## Token estimates

Comparison-estimated tokens divide summed bytes by a fixed 4 bytes per token in both
windows. They differ from the `context` and `usage-trend` [reports](reports.md), which
divide by a model ratio derived from output text: the same 88,444-byte file is 22,111
comparison-estimated tokens at 4:1 and about 42,934 at 2.06 bytes per output-derived
token. Neither is the native input-token cost of the file.
