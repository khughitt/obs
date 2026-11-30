# Follow-up link rubric

Type: guide; document types 1. Apply this rubric to a candidate follow-up and
an earlier closed task. The serialized judgment label is `followup-rubric-v2`.
See [reports and outcome evidence](../reports.md) for export, import and record fields.

## Judge one pair

Read the follow-up's title, body and supplied notes and the earlier task's title
and body. Identify the follow-up's primary reason, even when it does several things.
A mention alone does not establish a link.

| Judgment | Use it when |
| --- | --- |
| defect | The earlier output was wrong, incomplete or broken against its own stated purpose or specification, and the follow-up repairs it. A finding from the earlier task's own review made before it closed is none, whenever it was filed. |
| change | The earlier output met its purpose when it closed; the follow-up revises it because requirements, surrounding code or taste changed. Name that cause. If another task's landing is the cause and the earlier output is only touched on the way, answer none. |
| extension | The follow-up builds new capability on the earlier output without repairing or revising what it delivered. Using it only as input, format or context is none. Planned sibling steps are none. |
| none | The mention is background, contrast, example, dependency, a working input/format/context, a planned sibling under a shared parent or source, collateral touch, or an earlier pre-close review finding. |

If the evidence does not settle defect versus change, choose change. This is
conservative for M4: it can undercount defects when a task describes the requested
change but leaves the earlier requirement unstated. If the evidence does not settle
any link, choose none. Do not infer quality or causation from the mention alone.

## Record the judgment

Retain the candidate's two canonical IDs and use the exact five fields the importer
expects. Name the actual judge. Example with fictional IDs and judge:

```json
{"followup":"demo-000002","concerned":"demo-000001","kind":"defect","rubric":"followup-rubric-v2","judge":"human"}
```

Export candidates with `obs outcomes candidates --out candidates.jsonl` and import
one JSON object per line with `obs outcomes judge --input judgments.jsonl`. An
invalid row is refused before append; check distinct IDs, the four judgment kinds,
the rubric label and a nonempty judge. An explicit none prevents re-export under
this rubric without contributing a link. A recorded concerns note remains the
claimed link when a judgment conflicts; the derivation records that disagreement.
