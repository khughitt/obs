"""Index verified curation claims on demand and measure subsequent development."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess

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


def render(report):
    lines = [f"Warning  {w}" for w in report["warnings"]]
    for row in report["projects"]:
        lines.append("  ".join([row["project"], *row["exclusions"]]))
        if row["history"] == "unavailable":
            lines.append("  History unavailable  " + row["detail"])
            continue
        for name, item in row["latest"].items():
            change = row["activity"][name]
            activity = ("unknown  " + change["reason"] if change["count"] is None
                        else f'{change["count"]} {change["unit"]} ({change["window"]})')
            if change.get("new") is not None:
                activity += f'  {change["new"]} new, {change["changed"]} changed'
            if change.get("scope"):
                activity += "  " + change["scope"]
            when = item["completed_at"] if item else "no pass"
            lines.append(f"  {name:<15} {when:<20}  {activity}")
            if item:
                c = item["coverage"]
                judged, eligible = (c[k] if c[k] is not None else "?" for k in ("judged", "eligible"))
                lines.append(f'    {judged}/{eligible} {c["unit"]} judged  '
                             + "  ".join([item["scope"], *item["filters"], *c["limits"]]))
        for run in row.get("partial", []):
            lines.append(f'  Partial  {run["target"]}.{run["mode"]}  {run["run_id"]}')
    return "\n".join(lines)
