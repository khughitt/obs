# Follow-up link rubric

Type: guide; document types 1. Apply this rubric to a candidate follow-up and
an earlier closed task. The serialized judgment label is `followup-rubric-v3`.
See [reports and outcome evidence](../reports.md) for export, import and record fields.

## Judge one pair

Read the follow-up's title, body, times and supplied notes, and the earlier task's
record: title, body, times (created, started, completed, closed), spec, plan and references,
and its notes with their times. Identify the follow-up's primary reason, even when
it does several things. A mention alone does not establish a link.

| Judgment | Use it when |
| --- | --- |
| defect | The earlier output was wrong, incomplete or broken against its own stated purpose or specification, and the follow-up repairs it. A finding from the earlier task's own review made before its work landed is none, whenever it was filed (see below). |
| change | The earlier output met its purpose when it closed; the follow-up revises it because requirements, surrounding code or taste changed. Name that cause. If another task's landing is the cause and the earlier output is only touched on the way, answer none. |
| extension | The follow-up builds new capability on the earlier output without repairing or revising what it delivered. Using it only as input, format or context is none. Planned sibling steps are none. |
| none | The mention is background, contrast, example, dependency, a working input/format/context, a planned sibling under a shared parent or source, collateral touch, or a finding of the earlier task's own review before its work landed. |

### The earlier task's own review

The earlier task's work lands when its branch is integrated, not when its record
closes. A task can close before its branch merges and keep reviewing and fixing
it; that review is still its own. A finding from the earlier task's own review
(a review note, a gate, a ruling or a corrective commit recorded on it) made
before its work landed is none, even when it was recorded after the close and
even when the follow-up files it. Read the landing from the earlier task's notes
(a merge or closeout note); without one, take the close.

### Weigh the earlier task's record

The follow-up's account of the earlier task is a claim. Check it against the
earlier task's own record before answering defect:

- A fault the follow-up attributes to the earlier task, but which the record
  shows existed before that task started (its times, notes or base commit),
  is not that task's defect: answer none. The exception is a fault the
  earlier task's own purpose was to remove; when it survives, the earlier
  task fell short of its purpose, which is defect.
- A requirement the follow-up says the earlier task missed, but which its
  approved spec or plan contradicts, is not a defect: answer change when the
  requirement is new, none when the follow-up is about something else. A
  requirement the task's own stated purpose carried stays a defect when it is
  missed, even if the plan left it out.

If the evidence does not settle defect versus change, choose change. This is
conservative for M4: it can undercount defects when a task describes the requested
change but leaves the earlier requirement unstated. If the evidence does not settle
any link, choose none. Do not infer quality or causation from the mention alone.

## Record the judgment

Retain the candidate's two canonical IDs and use the exact five fields the importer
expects. Name the actual judge. Example with fictional IDs and judge:

```json
{"followup":"demo-000002","concerned":"demo-000001","kind":"defect","rubric":"followup-rubric-v3","judge":"human"}
```

Export candidates with `obs outcomes candidates --out candidates.jsonl` and import
one JSON object per line with `obs outcomes judge --input judgments.jsonl`. An
invalid row is refused before append; check distinct IDs, the four judgment kinds,
the rubric label and a nonempty judge. An explicit none prevents re-export under
this rubric without contributing a link. A recorded concerns note remains the
claimed link when a judgment conflicts; the derivation records that disagreement.
