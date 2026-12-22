# Dashboard snapshot tables and build results

Type: data model; document types 1. This covers table packing in snapshot
schema 2 and the currently unversioned JSON build result, including its
reuse report. The [dashboard guide](dashboard.md) explains how to build the
page, interpret the panels and investigate a failed check.

## Packed tables

`snapshot.js` assigns a JSON object to `window.OBS_SNAPSHOT`. The Python
reader expects the prefix `window.OBS_SNAPSHOT =` followed by one space,
then the object, a semicolon and a newline. Check `schema` before reading
`tables`. Both the page and Python reader require schema 2 and direct the
reader to rebuild on a version mismatch.

Each entry in `tables` is keyed by table name. For example, the usage trends
panel reads `usage_trends`, `usage_trend_composition`, `usage_trend_skills`,
`usage_trend_skill_summary`, `usage_trend_versions` and `usage_trend_diagnostics`.
Packing replaces the in-memory `rows` with two fields, `count` and `data`.
All other table fields pass through unchanged.

| Field | Meaning |
| --- | --- |
| `columns` | Ordered list of column names. |
| `count` | Nonnegative integer number of rows, including zero for an empty table. |
| `data` | One packed column per name, in the same order as `columns`. |

The writer rejects a row of the wrong width or an input table with a field
named `count` or `data`. It chooses the shortest compact JSON representation
for each column, preferring the first in this list on a tie.

1. A list of cells in row order.
2. An object with a list of distinct cells in `values` and a list of zero-based
   indexes into it in `codes`, one per row.
3. An object with `values` and a flat `runs` list alternating a zero-based
   index and the number of consecutive rows that use that cell.

The writer distinguishes cells by their JSON text, preserving object key
order and keeping `0`, `0.0` and `false` distinct. Readers must handle all three
forms. Both readers reject a column count mismatch, out-of-range indexes,
incomplete run pairs and any column that fails to expand to exactly `count`
cells. Indexes and run lengths must be nonnegative integers.

This decoder example uses all three forms to illustrate the same row order,
even where a plain list would be shorter.

```json
{"columns":["day","group","active"],"count":3,
 "data":[[1,2,3],{"values":["a","b"],"codes":[0,1,0]},
         {"values":[true,false],"runs":[0,2,1,1]}]}
```

The second row is `[2,"b",true]`. The final column assigns `true` to the first
two rows and `false` to the third.

## Build result

`obs dashboard build --json` prints this object after publishing the page.
The build can still exit 1 if a section failed or the reuse check found a
problem. A failure before publication can leave the previous snapshot in place.

| Field | Meaning |
| --- | --- |
| `built_at_ms` | Build clock in milliseconds since the Unix epoch. |
| `out` | Path to the directory containing the page and snapshot. |
| `bytes` | Size of the complete `snapshot.js` file in bytes, including its wrapper. The maximum is 16 MiB. |
| `days` | Positive number of local calendar days requested for the fact tables, default 30. |
| `errors` | Map of failed section names to maps of failed inputs and exception type names. Empty when no section failed. |
| `reuse` | Report on response ownership for this build. The snapshot omits it. |

## Reuse report

Read `mode` and `reason` together. A `warm` build updates stored owners and
has a null reason. A `from_scratch` build uses a full resolution and gives
one of the following reasons.

| Reason | What happened |
| --- | --- |
| `no_store` | The build initialized a missing or empty store. |
| `key_changed` | The stored key or format no longer matched, so the build replaced the stored data. |
| `index_run_active` | The index lock was busy and the build bypassed the store. |
| `verification_due` | The build compared a warm update with a full resolution and published the full result. |
| `defect` | A store failure triggered recovery and a fresh build. |

The following counts describe the warm update, including the one run during
verification. They are null for the other reasons. A measured zero is valid.

| Field | Meaning |
| --- | --- |
| `dirty_sessions` | Number of sessions selected for recomputation. |
| `recomputed_owner_rows` | Number of owner rows resolved for those sessions. |
| `largest_group` | Size of the largest partner group reached from sessions in changed files. A lone session counts as one. |

`verification` is null except for `verification_due`, when it holds the
[self-check result](#self-check-result). `error` is null except for `defect`,
when it holds the original error. Only a defect adds `removal_error`, null
on successful cleanup or an error describing why cleanup failed. Each error
object has two strings, the exception class name in `type` and its `message`.

## Self-check result

| Field | Meaning |
| --- | --- |
| `owner_rows` | Count of differing owner rows, including differences in multiplicity. |
| `bookkeeping` | Count of missing or extra file–session entries and calls without a local turn, plus one for each derived partner pair in different stored groups. |
| `outcome` | `equal` when both counts are zero, otherwise `different`. |
| `sessions` | Up to ten affected `[harness, session_id]` pairs from either comparison, in sorted order. |
| `tasks` | Up to ten task IDs from differing owner rows, in sorted order. |

Indirect connections suffice for the partner check. If A and B are each
linked to C, the check accepts the derived pair A–B even without a direct
link. The check ignores extra stored pairs.

Both a `different` result and a `defect` cause exit 1 even when the page
was rebuilt successfully. See [reuse between builds](dashboard.md#reuse-between-builds)
for the timing and recovery procedure.
