"""Index verified curation claims on demand and measure subsequent development."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from obs.views import style, table
from obs.work import task_records

__all__ = ["collect", "render"]

COLUMNS = {"Code": "code.review", "Tasks": "tasks", "Docs": "docs.review"}
BACKLOG_STEPS = ((200, "alert"), (50, "caution"), (10, None))


def index_runs(runs):
    """An invocation may appear once per project, including in a grouped draw."""
    index = {}
    for run in runs:
        key = run["project"], run["run_id"]
        if index.setdefault(key, run) != run:
            raise ValueError(f"conflicting curation evidence for {key}")
    return index


def _read(command, env, *, cwd=None, data=None):
    try:
        result = subprocess.run(command, env=env, cwd=cwd, input=data or b"",
                                capture_output=True, timeout=180)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{command[0]} timed out") from error
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"{command[0]} failed")
    return result.stdout


def _eligible(task, mode, tags):
    if task["status"] not in ("idea", "todo", "blocked"):
        return False
    if task.get("source") in ("curation:log", "curate-docs"):
        return False
    action = next(a for a in task["actions"] if a["action"] == "curate")
    if mode == "sample":
        return action["available"]
    reasons = {reason["code"] for reason in action.get("reasons", [])}
    if reasons.intersection({"claim_held", "claim_unknown"}):
        return False
    if mode == "organize":
        return (not any(task.get(k) for k in ("parent", "child_count", "goal", "lane", "park", "awaiting_user"))
                and "decision_open" not in reasons
                and tags.issubset(task.get("tags", [])))
    return True


def _material(blob, *, filing=True):
    """Compare the task brief, ignoring evidence, lifecycle stamps and note storage.
    `filing=False` also ignores where the task is filed: its parent and tags."""
    header, body = blob.replace(b"\r\n", b"\n").split(b"\n---\n", 1)
    fields = (b"title:", b"long_title:", b"tldr:", b"status:", b"priority:", b"size:",
              b"complexity:", b"process:", b"depends:", b"pieces:")
    if filing:
        fields += (b"parent:", b"tags:")
    version = re.search(rb"^format: (\d+)$", header, re.M)
    headings = {b"## Notes", b"## References"}
    if version and int(version[1]) >= 2:
        headings.add(b"## Entries")
    lines = []
    for line in body.split(b"\n"):
        if line in headings:
            break
        lines.append(line)
    brief = b"\n".join(lines).removeprefix(b"\n").rstrip()
    return sorted(line for line in header.splitlines() if line.startswith(fields)), brief


def task_activity(records, pool, item, mode, env, *, as_of=None, filing=True):
    """Net material changes in the current candidate pool, at committed endpoints."""
    def git(*args):
        return _read(["git", "-C", str(records), *args], env)

    def blobs(revision):
        found = {}
        for entry in git("ls-tree", "-z", revision, "--", "tasks/").split(b"\0"):
            if entry.endswith(b".md"):
                meta, name = entry.split(b"\t", 1)
                if meta.startswith(b"100"):
                    found[Path(os.fsdecode(name)).stem] = meta.split()[2].decode()
        return found

    output = dict(unit="tasks", count=None)
    try:
        filters = item["filters"] if item else []
        if filters and (mode != "organize" or any(not re.fullmatch("tag:[^ ]+", f) for f in filters)):
            raise ValueError("unsupported task filter")
        tags = {f[4:] for f in filters}
        tip = git("rev-parse", "--verify", "HEAD").decode().strip()
        current = blobs(tip)
        base = None
        as_of = as_of or datetime.now(timezone.utc)
        cutoff = as_of - timedelta(days=30)
        window = "last 30 days or available history"
        if item:
            if revision := item["records_revision"]:
                revision = revision.lower()
                if not re.fullmatch("[0-9a-f]{4,64}", revision):
                    raise ValueError("invalid records revision")
                base = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
                if not base.startswith(revision) or git("merge-base", base, tip).decode().strip() != base:
                    raise ValueError("divergent records revision")
                window = "revision"
            elif item["snapshot_at"]:
                base = git("rev-list", "-1", "--first-parent", "--before=" + item["snapshot_at"],
                           tip).decode().strip()
                window = "estimated from snapshot"
            if not base:
                raise ValueError("missing records baseline")
        else:
            base = git("rev-list", "-1", "--first-parent", "--before=" + cutoff.isoformat(),
                       tip).decode().strip() or None
        old = blobs(base) if base else {}
        if item and not old:
            raise ValueError("no comparable task records at baseline")
        if not item:
            output["since"] = cutoff.isoformat()
        elif item["snapshot_at"]:
            cutoff = datetime.fromisoformat(item["snapshot_at"])
        else:
            cutoff = datetime.fromisoformat(git("show", "-s", "--format=%cI", base).decode().strip())
        new = changed = 0
        for task in pool:
            if not _eligible(task, mode, tags):
                continue
            key = task["id"]
            if key not in current:
                raise ValueError("uncommitted task or unavailable records")
            if key not in old:
                # Moving older records into this repository is not new work.
                if not task.get("created") or datetime.fromisoformat(task["created"]) >= cutoff:
                    new += 1
            elif old[key] != current[key]:
                before = _material(git("cat-file", "blob", old[key]), filing=filing)
                after = _material(git("cat-file", "blob", current[key]), filing=filing)
                changed += before != after
        output.update(count=new + changed, new=new, changed=changed,
                      base=base, head=tip, window=window)
    except (OSError, ValueError, StopIteration) as error:
        output["reason"] = str(error) or "missing curate action"
    return output


def _last_task_pass(runs):
    """The newest completed, unfiltered whole or organize pass. Organize reads only
    unparented tasks, so tasks under a parent may have had no pass at all.
    `latest` cannot answer this: a newer tag-filtered organize pass replaces the full one."""
    passes = [item for item in runs if item["target"] == "tasks" and item["mode"] in ("whole", "organize")
              and item["status"] == "completed" and not item["filters"]]
    return max(passes, key=lambda item: datetime.fromisoformat(item["completed_at"]), default=None)


def _task_counts(row, records, env, as_of):
    """Activity for each task mode, and `tasks`: every candidate since `_last_task_pass`.
    An organize pass files tasks under parents and tags, so `tasks` leaves filing out;
    otherwise a project would look busiest right after it was organized."""
    items = {name: item for name, item in row["latest"].items() if name.startswith("tasks.")}
    items["tasks"] = _last_task_pass(row["runs"])
    try:
        listing = json.loads(_read(["tasks", "-C", str(records), "list", "--actions", "--json"], env))
        if listing["warnings"]:
            raise ValueError(", ".join(listing["warnings"]))
    except (OSError, ValueError) as error:
        return {name: dict(count=None, unit="tasks", reason=str(error))
                for name in items}
    return {name: task_activity(records, listing["tasks"], item, name.partition(".")[2] or "whole",
                                env, as_of=as_of, filing=name != "tasks")
            for name, item in items.items()}


def collect(project, env):
    env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    env["TASKS_FORMAT"] = "json"
    registry = json.loads(_read(["tasks", "resolve", "ops", "--json"], env))
    owner, = registry["results"]
    if owner["status"] != "resolved":
        raise ValueError("ops checkout unavailable")
    root = Path(owner["root"])
    command = [root / "bin/curation", "last", "--include-runs", "--json"]
    if project is not None:
        command.extend(["--project", project])
    report = json.loads(_read(command, env))
    try:
        layouts = task_records.layouts(env)
    except subprocess.CalledProcessError as error:
        raise ValueError("tasks projects failed") from error
    as_of = datetime.now(timezone.utc)
    requests = {}
    activities = ("docs.review", "code.review")
    for row in report["projects"]:
        prefix = row["project"]
        row["runs"] = list(index_runs(row["runs"]).values())
        if row["history"] == "unavailable":
            row["activity"] = {}
            continue
        row["activity"] = _task_counts(row, layouts[prefix][0], env, as_of)
        requests[prefix] = [(row["latest"][name] or {}).get("code_revision") for name in activities]
    if requests:
        counts = json.loads(_read([root / "bin/doc-review", "--activity", "--json"], env,
                                  cwd=root, data=json.dumps(requests).encode()))["projects"]
        for row in report["projects"]:
            prefix = row["project"]
            if prefix not in requests:
                continue
            for name, result in zip(activities, counts[prefix], strict=True):
                item = row["latest"][name]
                if result["base"] != (item and item["code_revision"]):
                    raise ValueError(f"unexpected {prefix} activity baseline")
                if item and not result["base"]:
                    result.update(commits=None, reason="missing reviewed revision")
                result["count"] = result.pop("commits")
                result.update(unit="commits", window="revision" if item else "available history",
                              scope="maintained project content")
                row["activity"][name] = result
    return dict(report, view="curation", as_of=as_of.isoformat(), evidence_class="claimed", activity_class="inferred")


def _cell(item, change, as_of):
    """Days since the pass and the amount changed since, both `?` when unknown."""
    age = f'{(as_of - datetime.fromisoformat(item["completed_at"])).days}d' if item else "never"
    return age, f'({"?" if change["count"] is None else change["count"]})'


def _backlog_role(count):
    """The step ops docs/cli-conventions.md (Shared color sources) gives a backlog count."""
    if count is None:
        return None
    return next((role for floor, role in BACKLOG_STEPS if count >= floor), "muted")


def render(report, *, width=None, painter=style.PLAIN):
    """One row per project. Retired projects show only when nothing else was asked for."""
    if width is None:
        width = shutil.get_terminal_size((100, 0)).columns
    as_of = datetime.fromisoformat(report["as_of"])
    warnings = list(report["warnings"])
    rows, roles = [], {}
    for project in [p for p in report["projects"] if not p["retired"]] or report["projects"]:
        prefix = project["project"]
        row = {"Project": prefix}
        if project["history"] == "unavailable":
            warnings.append(f'{prefix} history unavailable: {project["detail"]}')
        for column, key in COLUMNS.items():
            if project["history"] == "unavailable":
                row[column] = "?", ""
                continue
            item = _last_task_pass(project["runs"]) if key == "tasks" else project["latest"][key]
            change = project["activity"][key]
            row[column] = _cell(item, change, as_of)
            roles[prefix, column] = _backlog_role(change["count"])
        rows.append(row)
    # Ages and counts each align right, so equal digits line up down a column.
    for column in COLUMNS:
        ages, counts = (max((len(row[column][i]) for row in rows), default=0) for i in (0, 1))
        for row in rows:
            age, count = row[column]
            row[column] = f"{age:>{ages}} {count:>{counts}}".rstrip()

    def cell_style(key, row):
        if key == "Project":
            return painter.project(row[key])
        role = roles.get((row["Project"], key))
        return painter.role(role) if role else None

    lines = [part for warning in warnings
             for part in table.wrap_display("Warning  " + " ".join(warning.split()), width)]
    return "\n".join([*lines, table.table(rows, painter=painter, cell_style=cell_style, width=width)])
