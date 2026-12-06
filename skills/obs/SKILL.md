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

**Health.** `obs dashboard summary --pretty`. Take the footer (build age, index age),
every `↑↑` or `↓↓` mark with its panel, row and column, and from the "elsewhere" box
the counts of missed recurrences, aged doc findings and long-doing tasks.

**Drift.** Entries detected in the window, grouped, plus the open total:

    obs dashboard attention --json | python3 -c '
    import collections, json, sys
    d, start = json.load(sys.stdin), sys.argv[1]
    e = d["drift"]["entries"]
    print("live", d["live"]["status"], "| drift stale", d["drift"]["stale"], "| open", len(e))
    g = collections.defaultdict(list)
    for x in e:
        if x["detected_day"] >= start:
            loss = "loss" if x["cause"].endswith(("_lost", "_loss")) else "shift"
            g[(loss, x["harness"], x["first_day"])].append(x["series"] + ":" + str(x["category"]))
    for k, v in sorted(g.items()): print(*k, len(v), "; ".join(v[:4]))' <from>

Resolved since the last review is `last open + new - open`.

**Changes.** Markers only, without the commit list, for the view's whole window
(`--window 30d` when a drift group's day is more than seven days back):

    obs dashboard changes --json | python3 -c '
    import json, sys
    for m in json.load(sys.stdin)["markers"] or []:
        print(m["day"], m["kind"], m["harness"] or "-", m["text"][:80])'

No output means the snapshot holds no markers: treat it as a stale index.

**Spend.** The file is `spend-signals.json` in the state directory, which is
`$XDG_STATE_HOME/obs`, or `.local/state/obs` under the home directory. Work out its
absolute path first, then read it with `cat <absolute path>` alone in its own call, or
with the harness's file-read tool. The turn-pause hook protects that file: it refuses
a path written with `~`, a variable or a glob, and any call that composes the read
with something else. Take `status`, `trees`, and from `credits`
the account with the highest `weekly_used_percent`, with its `weekly_used_change_24h`.
The values read here stand for the review; the file is rewritten every two minutes.

**Timers and failed runs.**

    systemctl --user list-timers 'obs-*' --no-pager
    set -o pipefail; journalctl --user -u obs-index.service --since "<from>" -o short-iso --no-pager | python3 -c '
    import sys
    n = cur = best = 0
    for line in sys.stdin:
        if "Failed with result" in line: n += 1; cur += 1; best = max(best, cur)
        elif ": Finished " in line: cur = 0
    print("failed", n, "longest streak", best)'; echo "exit $?"

Three timers are expected: `obs-index` hourly, `obs-spend` every two minutes,
`obs-spend-baseline` daily. A streak is failed runs with no finished run between them.
`exit` other than 0 means the journal could not be read: the counts are unknown, not
zero.

## 3. Sort each signal

The signals, and the term to search obs's open tasks with:

    tasks search "<term>" --project obs --status idea --status todo --status doing --status blocked

| Signal | When | Search term |
| --- | --- | --- |
| Stale index | the summary reports the snapshot missing, or its footer shows the index or the build older than 3 hours | `hourly` |
| Missing timer | an expected timer is absent from the list | `timer` |
| Stale drift | `drift stale True` | `obs drift` |
| Live view | `live` is not `ok` | `live findings` |
| Spend status | `status` is not `ok`, or the spend timer last ran more than 10 minutes ago | `spend` |
| Spend tree | `trees` is not empty | the tree's session id |
| Credits | highest `weekly_used_percent` is 80 or more, or it plus `weekly_used_change_24h` is 100 or more | `weekly usage` |
| Failed runs | longest streak is 3 or more | `hourly` |
| Drift loss | each `loss` group (harness and day) | each category in the group that is not `None`, then each series name |
| Drift shifts | all `shift` groups together, as one signal | none: it gets no task |
| Mark | each `↑↑` or `↓↓`, in any panel | the panel's subject (`compaction`, `hooks`), then the column name |
| Task health | a count more than a fifth above the last review's; never on a first review | none: its rows already are tasks |
| Failed command | a collection command failed | the command name |

Give each signal one verdict, testing in this order:

| Verdict | Test |
| --- | --- |
| `explained` | a `shift` group or a mark, and a harness version or model marker for the same harness falls within one day of it. Instruction commits land most days and explain nothing here. A `loss` group is never `explained`: a harness change that removes input is the finding. |
| `known` | the search returns an open task whose title or tldr names this signal. A task that triages a backlog of many entries does not cover a new one. |
| `new` | neither |

Drop `explained` groups from the drift shifts signal; if none remain, it is gone.
Drift detected before the window is backlog: it appears only in the open total.

## 4. Record

- **`new`, with a task-worthy cause** (everything except drift shifts and task
  health): file one idea in obs.

      tasks add "<outcome in 2-5 words>" --project obs --status idea --tldr "<what the view shows, one line>" --tag obs --origin agent -b "<the command; the value and its baseline; since when; what would settle it>"

  When the evidence already shows another project's tool at fault, file it there
  with `tasks feedback --project <owner>` instead.
- **`known`**: when the last review's line carries this signal's number (failed
  runs, spend trees, credits) and it is higher now, add
  `tasks note <id> "<date>: <signal> now <value>, was <value>"`. Otherwise write
  nothing.
- **Drift shifts and task health**: reported, never filed.

File at most three ideas in one review, the most consequential first: lost input, then
stale views, then spend, then marks. The rest are reported as `unfiled`.

## 5. Reflect

Two questions about the tooling, answered before the report:

1. Did this review need something obs does not show: a number computed by hand, an
   alarm that should have fired before anyone looked, a view that cannot say
   "nothing new"?
2. Did this skill, the CLI or a metric make the review slower or noisier than it had
   to be?

Report at most two issues in total, the ones that cost this review the most. For
each, `tasks search "<term>" --project obs` first: on a hit, add a `tasks note` to
that task; otherwise
`tasks feedback --project obs "<one line about the tool>" --category <gap|friction|idea|positive>`.

## 6. Close the log

    tasks done <log id> "obs review: <all good|nothing new|k new>; host <name>; window <from>..<to>; drift <open> (+<new>/-<resolved>); failed runs <n>/<streak>; spend trees <n>; credits <p>%; missed recurrences <n>; doc findings <n>; long doing <n>; filed <ids|none>; noted <ids|none>"

One line, these fields, this order, ids separated by commas: the next review parses
it. `filed` includes the feedback ids from step 5.

## 7. Report

The final message, after the log is closed. The headline is one of three:

    obs (<host>, <from>..<to>): all good.
    obs (<host>, <from>..<to>): nothing new.
    obs (<host>, <from>..<to>): <k> new.

`all good` means no signal at all; `nothing new` means every signal is `known` or
`explained`. Then, in this order, only the parts that apply:

    - **<signal>**: <observed value and its baseline> (<task id> | unfiled)
    still showing: <task id> <signal and its number>; <task id> ...
    stats: drift <open> (+<new>/-<resolved>), failed runs <n>, credits <p>%, index <age> old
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
| Reporting the open drift total as that many findings | Only groups detected in the window are signals |
| Treating a backlog triage task as covering a new entry | `known` needs a task that names this signal |
| Calling lost input `explained` because a harness version changed that day | A `loss` group is always `known` or `new` |
| Running `obs index` or `obs dashboard build` to freshen a stale view | Report the staleness; the timers own those commands |
| Reading the spend file inside a pipeline or script | `cat` alone, full path |
| Searching task text for every series in a shift group | Shift groups are one signal and get no search |
