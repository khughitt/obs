---
name: obs
description: Use when asked what obs is showing, for a quick obs review or health check (`/obs`), whether anything in the agent tooling evidence needs attention, or when the recurring "Weekly obs review" task is due. Not for the deep review that compares report batteries and samples session logs.
---

# obs

A quick read of what obs has already published. It changes no obs state and ends in
one short report: what is new since the last review, what is still showing, the task
behind each item, and one offer to act. Invoke deliberately:

    /obs [--dry-run]

Under `--dry-run` nothing is written: where a step says to start, note, file or close,
list what you would have written instead.

Run obs as `obs` when it is on `PATH`, otherwise as `bin/obs` in the obs checkout
(`tasks resolve obs --json` names its root). Dates are local, `YYYY-MM-DD`. Signals,
timers and the journal belong to one host: name it (`uname -n`) and compare only with
that host's earlier reviews.

## 1. Find the last review

    tasks list --periodic --project obs --source skill:obs

names the review log, a recurring task. When the list is empty, create it:

    tasks add "Weekly obs review" --project obs --every 7d -p 2 --size xs --complexity low --process direct --source skill:obs --origin agent -b "Follow the obs skill; close each occurrence with its one-line 'obs review:' result."

Each review closes the log with one `obs review:` line (step 6), which `tasks` keeps as
a note. Read the log with `tasks show <id>` and take the latest such note for this
host: the window `<from>` is the `<to>` date of that line, and its numbers are the
baseline. With no such note this is the first review: `<from>` is seven days ago and
every delta is written `?`. `<to>` is today. The two windows share the day `<from>`,
so an entry detected that day can appear in both reviews; that overlap is accepted.
Then `tasks start <id>`.

## 2. Collect

Every command here only reads. The hourly timer owns `obs index`, `obs drift` and
`obs dashboard build`, and the spend timer owns `obs spend watch`; a stale or missing
view is a signal to report, and this review leaves it as it found it. When a command
fails, record that as a signal and carry on.

**Health.** `obs dashboard summary --pretty`. Take every `↑↑` or `↓↓` mark with its
panel, row and column, and from the "elsewhere" box the counts of missed recurrences,
elapsed deferrals, aged doc findings and long-doing tasks. Read `obs dashboard tasks --pretty` for the rows behind those
counts. For an elapsed deferral, note the date and what it unblocks. For long
doing, use the inferred shape and the claimed waiting actor and reason.

**Everything else.** One command, with the window's start:

    obs dashboard review --since <from> --pretty

It prints the index age, the failed runs, the three timers, drift, spend, credits, the
harness markers and the approval requests that repeat. `--json` holds the same numbers in
full. `?`, `unknown` and `null` mean the number could not be read: write `?` for it in the log line and the stats line, never 0, and
raise one `Unread number` signal for it. The `?` inside a finding's own values, a `?` 24 h
change and `none sampled` credits are not that: obs has no such value.

- `drift`: `open` is now; `new` and `resolved` are what obs published since `<from>`, `new`
  including findings that have already resolved and ones that reopened, whose earlier
  resolution is not counted. When the line says the publication history starts inside the
  window, the counts cover only the time after that: say so. The groups are the new ones still open.
  When you call out a change, give its numerator and denominator as well as the value: a
  share that fell is not a record that disappeared.
- `index runs`: a streak is failed runs with no finished run between them.
- Each group's `markers` line names the version and model markers of its harness within a
  day of it. The last line under `changes` says, for each harness, on how many of the last
  30 days a marker is that near; a harness it does not name has none.
- Take the values once; the spend file is rewritten every two minutes.
- `approvals` lists candidates, so judge each one. For a line under `repeats to judge`, read the
  request and the accepted one after `follows`: `tasks show` on each of the two tasks, then the
  decision whose id starts with the eight characters given. For a line under `approvals no typed
  decision records`, use `bin/session-logs` in the obs checkout (`session-logs` is not on `PATH`):
  for a `question` line run `bin/session-logs show "<ref>"`; for a `reply` line drop `#L<n>` from
  `<ref>` and run `bin/session-logs show "file:<path>" --lines A-B` with `B = n` and
  `A = max(1, n - 50)` (widening `A` earlier if the preceding assistant text is still before `A`),
  since a typed reply starts its own turn and `show "<ref>"` omits the ask before it. A case is
  **avoidable** when the user was asked again for authority over a goal they had already approved,
  and the request names no new spend, external or live effect, changed goal, new data access or
  stop the user set. First approvals, design and plan reviews, and pushes do not count. A
  `New boundary` line is a claim to check, not a verdict.
  Judge at most 15: up to 5 unrecorded ones, newest first, and the rest repeats, from the sessions
  with the most repeats first (`--json` has every case; pretty output only the newest 20). Say
  how many were left. The worst chain is the most avoidable cases in one asking session.
  An `unreadable:` line means some cases may be missing: raise `Unread number` for it and keep the
  counts. Keep transcript text out of the report and the log.

## 3. Sort each signal

The signals, and the term to search obs's open tasks with:

    tasks search "<term>" --project obs --status idea --status todo --status doing --status blocked

| Signal | When | Search term |
| --- | --- | --- |
| Stale index | the review's `index` line is not `ok`, shows the index or the build older than 3 hours, or a marker input is not built | `hourly` |
| Missing timer | a timer is `absent` or `never ran` | `timer` |
| Stale drift | the `drift` line does not begin `ok, complete, fresh` | `obs drift` |
| Spend status | the `spend` line does not begin `ok, fresh`, or the spend timer last ran more than 10 minutes ago | `spend` |
| Spend tree | `trees` is above 0 | the tree's session id |
| Credits | the weekly use is 80% or more, or it plus its 24 h change is 100 or more | `weekly usage` |
| Failed runs | longest streak is 3 or more | `hourly` |
| Drift loss | each `loss` group (harness and day) | each category in the group (in brackets), then each series name |
| Drift shifts | all `shift` groups together, as one signal | none: it gets no task |
| Mark | each `↑↑` or `↓↓`, in any panel | the column's subject in words (`compaction`, `interruption`, `tool errors`, `hooks`) |
| Repeat approvals | one or more cases judged avoidable | `repeat approval` |
| Task health | a count more than a fifth above the last review's; never on a first review | none: its rows already are tasks |
| Failed command | a collection command failed | the command name |
| Unread number | the `index`, `index runs`, `timers`, `drift`, `spend`, `changes` or `approvals` line, or a line under it, has a `?`, `unknown`, `missing` or `unreadable`, and no signal above already reports that view | the command or view it names |

Give each signal one verdict, testing in this order:

| Verdict | Test |
| --- | --- |
| `explained` | a `shift` group or a mark, and both hold: a version or model marker of the same harness falls within a day of it (for a mark, of today), and the last `changes` line gives that harness at most 6 of 30 days. On more days than that a nearby marker is expected by chance, so it explains nothing. A `loss` group is never `explained`: a harness change that removes input is the finding. |
| `known` | the search returns an open task whose title or tldr names this signal. A task that triages a backlog of many entries does not cover a new one. |
| `new` | neither |

Drop `explained` groups from the drift shifts signal; if none remain, it is gone.
Drift published before the window is backlog: it appears only in the open total.

## 4. Record

- **`new`, with a task-worthy cause** (everything except drift shifts and task
  health): file one idea in obs.

      tasks add "<outcome in 2-5 words>" --project obs --status idea --tldr "<what the view shows, one line>" --tag obs --origin agent -b "<the command; the value and its baseline; since when; what would settle it>"

  When the evidence already shows another project's tool at fault, file it there
  with `tasks feedback --project <owner>` instead.
- **`known`**: when the last review's line carries this signal's number (failed
  runs, spend trees, credits, avoidable approvals) and it is higher now, add
  `tasks note <id> "<date>: <signal> now <value>, was <value>"`. Otherwise write
  nothing.
- **Drift shifts and task health**: reported, never filed.
- **A mark on a share of sessions** (interruptions, compactions) that rests on fewer than
  five of them, its percentage times the row's session count: reported as `unfiled` with
  that count, such as "3 of 15 sessions".

File at most three ideas in one review, the most consequential first: lost input, then
stale views, then spend, then repeat approvals, then marks. The rest are reported as `unfiled`.

## 5. Reflect

Two questions about the tooling, answered before the report:

1. Did this review need something obs does not show: a number computed by hand, an
   alarm that should have fired before anyone looked, a view that cannot say
   "nothing new"?
2. Did this skill, the CLI or a metric make the review slower or noisier than it had
   to be?

Report at most two issues in total, the ones that cost this review the most. For
each, `tasks search "<term>" --project obs --status idea --status todo --status doing --status blocked`
first: on a hit, add a `tasks note` to
that task; otherwise
`tasks feedback --project obs "<one line about the tool>" --category <gap|friction|idea|positive>`.

## 6. Close the log

    tasks done <log id> "obs review: <all good|nothing new|k new>; host <name>; window <from>..<to>; drift <open> (+<new>/-<resolved>); failed runs <n>/<streak>; spend trees <n>; credits <p>%; missed recurrences <n>; elapsed deferrals <n>; doc findings <n>; long doing <n>; avoidable approvals <n> of <judged>/<cases>, worst chain <n>; filed <ids|none>; noted <ids|none>"

Use one line with these fields in order and separate ids by commas. The next
review parses it. Use `?` for a count absent from an older log or unavailable
from the current build. `filed` includes the feedback ids from step 5.

## 7. Report

The final message, after the log is closed. The headline is one of three:

    obs (<host>, <from>..<to>): all good.
    obs (<host>, <from>..<to>): nothing new.
    obs (<host>, <from>..<to>): <k> new.

`all good` means no signal at all; `nothing new` means every signal is `known` or
`explained`. Then, in this order, only the parts that apply:

    - **<signal>**: <observed value and its baseline> (<task id> | unfiled)
    still showing: <task id> <signal and its number>; <task id> ...
    stats: drift <open> (+<new>/-<resolved>), failed runs <n>, credits <p>%, avoidable approvals <n> of <judged>, index <age> old
    task attention: missed recurrences <n>, elapsed deferrals <n>, aged doc findings <n>, long doing <n>
    tooling: <feedback ids from step 5>

One `-` line per `new` signal, five at most. `still showing` lists every `known`
signal with its current number. Each line states what was observed; what it might
mean belongs in the task.

## 8. Offer to act

When a `new` line has a task, end with one question, the recommendation first: have an
agent scope and investigate the first such task now, or leave it for later. Otherwise
make no offer.

## Common mistakes

| Mistake | Instead |
| --- | --- |
| Reporting the open drift total as that many findings | Only groups published in the window are signals |
| Treating a backlog triage task as covering a new entry | `known` needs a task that names this signal |
| Calling lost input `explained` because a harness version changed that day | A `loss` group is always `known` or `new` |
| Running `obs index` or `obs dashboard build` to freshen a stale view | Report the staleness; the timers own those commands |
| Calling a shift `explained` because a release landed that day | Check how many days have one: near-daily releases explain nothing |
| Searching task text for every series in a shift group | Shift groups are one signal and get no search |
