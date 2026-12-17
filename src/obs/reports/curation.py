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


def _material(blob):
    """Compare the task brief, ignoring evidence, lifecycle stamps and note storage."""
    header, body = blob.replace(b"\r\n", b"\n").split(b"\n---\n", 1)
    fields = (b"title:", b"long_title:", b"tldr:", b"status:", b"priority:", b"size:",
              b"complexity:", b"process:", b"parent:", b"depends:", b"pieces:", b"tags:")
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


def task_activity(records, pool, item, mode, env, *, as_of=None):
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
                before = _material(git("cat-file", "blob", old[key]))
                after = _material(git("cat-file", "blob", current[key]))
                changed += before != after
        output.update(count=new + changed, new=new, changed=changed,
                      base=base, head=tip, window=window)
    except (OSError, ValueError, StopIteration) as error:
        output["reason"] = str(error) or "missing curate action"
    return output


def _task_counts(row, records, env, as_of):
    try:
        listing = json.loads(_read(["tasks", "-C", str(records), "list", "--actions", "--json"], env))
        if listing["warnings"]:
            raise ValueError(", ".join(listing["warnings"]))
    except (OSError, ValueError) as error:
        return {name: dict(count=None, unit="tasks", reason=str(error))
                for name in row["latest"] if name.startswith("tasks.")}
    return {name: task_activity(records, listing["tasks"], item, name.split(".")[1], env, as_of=as_of)
            for name, item in row["latest"].items() if name.startswith("tasks.")}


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


def _activity_row(name, item, change, notes):
    """Keep the measures in the row and key repeated qualifications once."""
    details = []
    if change["count"] is None:
        details.append("Activity unknown — " + change["reason"])
    elif change["window"] == "estimated from snapshot":
        details.append(change["window"])
    judged = ""
    if item:
        coverage = item["coverage"]
        counts = [coverage[k] if coverage[k] is not None else "?" for k in ("judged", "eligible")]
        judged = f"{counts[0]}/{counts[1]}"
        details.extend([f'Judged/eligible ({coverage["unit"]})', item["scope"],
                        *item["filters"], *coverage["limits"]])
    note = ""
    if details:
        text = " · ".join(details)
        note = notes.setdefault(text, f"[{len(notes) + 1}]")
    return (name, item["completed_at"] if item else "no pass",
            str(change["count"]) if change["count"] is not None else "?",
            change["unit"], str(change.get("new") or ""), str(change.get("changed") or ""),
            judged, note)


def _narrow(row, width, mode_width):
    mode, when, count, unit, new, changed, judged, note = row
    if mode_width + len(when) + 2 <= width:
        yield f"{mode:<{mode_width}}  {when}"
    else:
        yield mode
        yield "  " + when
    line = ""
    for reading in (f"{count} {unit}", new and f"{new} new", changed and f"{changed} changed",
                    judged and f"{judged} judged", note):
        if not reading:
            continue
        if line and len(line) + 2 + len(reading) > width:
            yield line
            line = ""
        line += "  " + reading
    yield line


def render(report, *, width=None, painter=style.PLAIN):
    """Size all project sections together, before painting project names."""
    if width is None:
        width = shutil.get_terminal_size((100, 0)).columns
    notes = {}
    sections = []
    header = ("Mode", "Last pass", "Count", "Unit", "New", "Changed", "Judged", "Note")
    sizes = list(map(len, header))
    for project in report["projects"]:
        rows = []
        if project["history"] != "unavailable":
            for name, item in project["latest"].items():
                row = _activity_row(name, item, project["activity"][name], notes)
                sizes = [max(size, len(value)) for size, value in zip(sizes, row)]
                rows.append(row)
        sections.append((project, rows))

    # Mode names, ISO timestamps, counts, units and note keys are ASCII.
    def aligned(row, *, heading=False):
        cells = [value.rjust(size) if not heading and i in (2, 4, 5, 6) else value.ljust(size)
                 for i, (value, size) in enumerate(zip(row, sizes))]
        return ("  ".join(cells[:3]) + " " + "  ".join(cells[3:])).rstrip()

    lines = []

    def wrap(text, indent=""):
        text = " ".join(text.splitlines()).replace("\t", " ")
        lines.extend(indent + part for part in table.wrap_display(text, max(1, width - len(indent))))

    for warning in report["warnings"]:
        wrap(f"Warning  {warning}")
    columns = aligned(header, heading=True)
    wide = len(columns) <= width
    has_activity = any(rows for _, rows in sections)
    if wide and has_activity:
        lines.append(painter.paint(columns, style.CHROME))
    for project, rows in sections:
        prefix = project["project"]
        for part in table.wrap_display(prefix, width):
            rule = "─" * max(0, min(width, len(columns)) - table.display_width(part) - 1)
            heading = painter.paint(part, painter.project(prefix))
            lines.append(heading + (" " + painter.paint(rule, style.CHROME) if rule else ""))
        for reason in project["exclusions"]:
            wrap(reason, "  ")
        if project["history"] == "unavailable":
            wrap("History unavailable  " + project["detail"], "  ")
            continue
        for row in rows:
            if wide:
                lines.append(aligned(row))
            else:
                lines.extend(_narrow(row, width, sizes[0]))
        for run in project.get("partial", []):
            wrap(f'Partial  {run["target"]}.{run["mode"]}  {run["run_id"]}', "  ")

    if notes:
        lines.extend(["", "Notes"])
        for text, key in notes.items():
            parts = table.wrap_display(" ".join(text.split()), max(1, width - len(key) - 1))
            lines.append(f"{key} {next(parts)}")
            lines.extend(" " * (len(key) + 1) + part for part in parts)
    if has_activity:
        lines.extend(["", "Activity windows"])
        wrap("Tasks — Since the records revision, or the last 30 days of available history if no pass.")
        wrap("Docs and code — Commits to maintained project content since review, or all available history if no pass.")
    return "\n".join(lines)
