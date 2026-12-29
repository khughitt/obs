"""Typed approval requests in the task records, and which of them ask again.

Reads the `## Entries` lines of each project's main record files. `tasks show` gives the same
entries one task at a time, which is too slow for every record on the host.
"""

from dataclasses import dataclass
import datetime as dt
import json
import re

from obs.work import task_records

__all__ = ["Request", "read", "mark_repeats"]

ENTRY = re.compile(r'^([0-9a-f]{8}-[0-9a-f-]{27}) (\{"type":"(?:decision|resolution)".*\})$', re.M)
FIELD = re.compile(r"^(status|source|closed): (.*)$", re.M)
TASK_ID = re.compile(r"[a-z][a-z0-9]*-[0-9a-f]{6}")
BOUNDARY = re.compile(r"^\s*new boundary:\s*([\w-]+)", re.M | re.I)
DESIGN_DIRECTORIES = {"specs", "plans"}


@dataclass
class Request:
    """One typed decision. Times are epoch ms; `outcome` is `pending` until it is answered."""
    id: str
    task: str
    kind: str
    asked_ms: int
    asked_by: str | None
    design: bool            # its subject is a spec or plan, which grants no run
    boundary: str | None    # the class a `New boundary:` line claims
    outcome: str = "pending"
    answered_ms: int | None = None
    answered_by: str | None = None
    repeats: str | None = None   # the accepted request it follows, see mark_repeats

    @property
    def harness(self):
        return self.asked_by.split(":", 1)[0] if self.asked_by else "unknown"


@dataclass
class _Task:
    source: str | None
    closed_ms: int | None
    dropped: bool


def _ms(text):
    return int(dt.datetime.fromisoformat(text).timestamp() * 1000)


def _session(entry):
    return (entry.get("provenance") or {}).get("harness_session")


def _request(entry_id, task_id, entry):
    subject, data = entry["subject"], entry["data"]
    directories = (subject.get("path") or "").split("/")[:-1]
    claimed = BOUNDARY.search(data["text"])
    return Request(id=entry_id, task=task_id, kind=data["kind"], asked_ms=_ms(entry["at"]),
                   asked_by=_session(entry), design=not DESIGN_DIRECTORIES.isdisjoint(directories),
                   boundary=claimed[1].lower() if claimed else None)


def _task(text):
    fields = {}
    for name, value in FIELD.findall(text.split("\n---\n", 1)[0]):
        fields.setdefault(name, value.strip().strip("\"'"))
    source = fields.get("source")
    return _Task(source=source if source and TASK_ID.fullmatch(source) else None,
                 closed_ms=_ms(fields["closed"]) if fields.get("closed") else None,
                 dropped=fields.get("status") in ("dropped", "moved"))


def _record(task_id, text):
    asked, answers = {}, []
    for entry_id, body in ENTRY.findall(text):
        entry = json.loads(body)
        if entry["type"] == "decision":
            asked[entry_id] = _request(entry_id, task_id, entry)
        else:
            answers.append(entry)
    for entry in answers:
        request = asked.get(entry["subject"].get("entry"))
        if request is not None:
            request.outcome = entry["data"]["outcome"]
            request.answered_ms, request.answered_by = _ms(entry["at"]), _session(entry)
    return _task(text), list(asked.values())


def read(env):
    """Every typed decision by ask time, the tasks they name, and what could not be read."""
    requests, tasks, unreadable, projects = {}, {}, [], 0
    for prefix, (records, _) in sorted(task_records.layouts(env).items()):
        try:
            paths = sorted(path for path in (records / "tasks").iterdir() if path.suffix == ".md")
        except OSError:
            unreadable.append(prefix)
            continue
        projects += 1
        for path in paths:
            try:
                task, found = _record(path.stem, path.read_text(encoding="utf-8"))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                unreadable.append(path.stem)
                continue
            tasks[path.stem] = task
            # A moved task leaves a copy of its entries behind; the live record wins.
            for request in found:
                if request.id not in requests or not task.dropped:
                    requests[request.id] = request
    ordered = sorted(requests.values(), key=lambda request: (request.asked_ms, request.id))
    return ordered, tasks, {"projects": projects, "unreadable": unreadable}


def _gone(task, at_ms):
    """Whether the task had been dropped or moved by then; one with no closing time always was."""
    return task.dropped and (task.closed_ms is None or task.closed_ms <= at_ms)


def _same_work(task_id, other_id, tasks):
    source, other = tasks[task_id].source, tasks[other_id].source
    return other == task_id or source == other_id or (source is not None and source == other)


def mark_repeats(requests, tasks):
    """Set `repeats` on each run approval asked while an accepted one for the same work stood.

    The rule is the tracker's own refusal (tasks `src/decisions/repeat.rs`), applied as of the
    ask: the same work is the task, the task its `source` names, and the tasks filed from either.
    A later decline ends an acceptance, and so does the close of the source task. Reviews of a
    spec or plan and withdrawn requests neither repeat nor stand. It differs from the tracker
    twice: it sees related tasks in every project, and an unanswered request does not count."""
    runs = [r for r in requests if r.kind == "approval" and not r.design and r.outcome != "withdraw"]
    for request in runs:
        source = tasks.get(tasks[request.task].source)
        expired = source is not None and source.closed_ms is not None and source.closed_ms <= request.asked_ms
        answered = [
            prior for prior in runs
            if prior.answered_ms is not None and prior.answered_ms <= request.asked_ms and prior is not request
            and (prior.task == request.task
                 or not expired and not _gone(tasks[prior.task], request.asked_ms)
                 and _same_work(request.task, prior.task, tasks))]
        latest = max(answered, key=lambda prior: prior.answered_ms, default=None)
        request.repeats = latest.id if latest is not None and latest.outcome == "accept" else None
