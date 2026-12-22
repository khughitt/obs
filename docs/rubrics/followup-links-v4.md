# Follow-up link rubric

Type: guide; document types 1. Apply this rubric to a candidate follow-up and
an earlier closed task. The serialized judgment label is `followup-rubric-v4`.
See [follow-up judgments](../outcomes.md#follow-up-judgments-and-failures) for export, import and record fields.

## Judge one pair

Read the follow-up's title, body, times and supplied notes, and the earlier task's
record: title, body, times (created, started, completed, closed), spec, plan and references,
and its notes with their times. Identify the follow-up's primary reason, even when
it does several things. A mention alone does not establish a link.

| Judgment | Use it when |
| --- | --- |
| defect | The earlier output was wrong, incomplete or broken against its own stated purpose or specification, and the follow-up repairs it. A finding from the earlier task's own review made before its work landed is none, whenever it was filed (see below). Record it only after the evidence check under [Confirm a defect](#confirm-a-defect). |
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
- What the earlier task documented about its own output, in the change that
  delivered it, is part of what it promised. An existing mode or view that the
  documentation covers without exception, and the change left out, is a defect.
- The earlier task did what its approved plan prescribed, and a check that
  arrived from other work during or after it then fails on that output: answer
  change and name the arriving check as the cause. A test or check that already
  existed when the task started is not an arriving one; see
  [What the follow-up repairs](#what-the-follow-up-repairs).

### What the follow-up repairs

A defect needs the follow-up to repair, redo or complete what the earlier task
delivered. Touching the same code is not enough:

- The earlier task made a correct, intended change and another task's test then
  failed. It is a defect when that test encodes the behaviour or contract the
  earlier task set out to change and its spec, plan or the project's rules
  covered the test: leaving it failing left the change incomplete. It is none
  when the test failed through an assumption unrelated to the earlier task's
  subject (a fixture or stub that rejects the new call before the test reaches
  what it checks), or when the earlier change only hid or exposed an instrument
  aimed at another component: the follow-up repairs that other task's test.
- A follow-up that only brings bookkeeping about the earlier task up to date
  (a status line, a stale cross-reference), or that audits another tool's
  output, is none. A correction or erratum to something the earlier task
  delivered, a wrong report or attachment included, is a repair, even when
  the result it reports still stands.
- Instructions or a documented route the earlier task delivered that fail when
  followed as written are a defect, even when another open task owns the wider
  problem.
- Several follow-ups that report one fault of one earlier task are each judged
  on their own; a duplicate or a moved copy of a defect report is a defect.
  Counting them is the measure's concern, not this rubric's.

If the evidence does not settle defect versus change, choose change. This is
conservative for M4: it can undercount defects when a task describes the requested
change but leaves the earlier requirement unstated. If the evidence does not settle
any link, choose none. Do not infer quality or causation from the mention alone.

## Confirm a defect

A defect is recorded only after an evidence check by a judge that can read the
earlier task's project: its repository history, its recorded review rounds
(`review:` and gate notes, rulings, attached review records and plan ledgers)
and, where those leave a question open, the session transcripts of its work.
A judge working from the exported pair alone passes each defect answer to that
check and records the checked result. Record the checker as the judge.

Answer the four questions in order and name the evidence for each (a commit, a
note with its time, a review record, a transcript line). The first answer in
the right-hand column ends the check.

| Question | Record instead of defect |
| --- | --- |
| 1. Does the follow-up repair, redo or complete the earlier task's output (see [What the follow-up repairs](#what-the-follow-up-repairs))? | No: none, or extension when it builds on the output. |
| 2. Did the earlier task introduce the fault, or set out to remove it? Compare the commit the task started from with the commits it landed. | The fault was already there and removing it was not the task's purpose: none. |
| 3. Did the earlier task's own review miss the fault before its work landed? | Its own review found it before landing: none. |
| 4. Did the earlier task's purpose, spec or plan, as approved, carry the requirement the follow-up says it missed? What the task documented about its own output, and instructions it delivered, count as carried (see [Weigh the earlier task's record](#weigh-the-earlier-tasks-record) and [What the follow-up repairs](#what-the-follow-up-repairs)). | The requirement is new, or the approved spec or plan contradicts it: change. |

When the repository or the transcripts cannot be read and the record leaves a
question open, the question is not settled: answer change for question 4 and
none for the others.

## Record the judgment

Retain the candidate's two canonical IDs and use the exact five fields the importer
expects. Name the actual judge; for a defect that is the evidence checker. Example
with fictional IDs and judge:

```json
{"followup":"demo-000002","concerned":"demo-000001","kind":"defect","rubric":"followup-rubric-v4","judge":"human"}
```

Export candidates with `obs outcomes candidates --out candidates.jsonl` and import
one JSON object per line with `obs outcomes judge --input judgments.jsonl`. An
invalid row is refused before append; check distinct IDs, the four judgment kinds,
the rubric label and a nonempty judge. An explicit none prevents re-export under
this rubric without contributing a link. A recorded concerns note remains the
claimed link when a judgment conflicts; the derivation records that disagreement.
