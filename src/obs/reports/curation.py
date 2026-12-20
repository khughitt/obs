"""Index verified curation claims on demand and measure subsequent development."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cache
from io import BytesIO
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


def _material(blob):
    """Compare the task brief, ignoring evidence, lifecycle stamps and note storage.
    Keep parent and tags separate so both comparisons can use the same parse."""
    header, body = blob.replace(b"\r\n", b"\n").split(b"\n---\n", 1)
    fields = (b"title:", b"long_title:", b"tldr:", b"status:", b"priority:", b"size:",
              b"complexity:", b"process:", b"depends:", b"pieces:")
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
    metadata = header.splitlines()
    content = sorted(line for line in metadata if line.startswith(fields)), brief
    filing = sorted(line for line in metadata if line.startswith((b"parent:", b"tags:")))
    return content, filing


def _materials(root, env, ids):
    """Read each distinct blob once. A missing or malformed task affects only its users."""
    if not ids:
        return {}
    data = b"".join(oid + b"\n" for oid in ids)
    stream = BytesIO(_read(["git", "-C", str(root), "cat-file", "--batch"], env, data=data))
    materials = {}
    for oid in ids:
        header = stream.readline().split()
        if header == [oid, b"missing"]:
            # Keep the diagnostic from the single-blob command in the report.
            materials[oid] = f"fatal: git cat-file {oid.decode()}: bad file"
            continue
        if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
            raise ValueError("unexpected git cat-file header")
        size = int(header[2])
        blob = stream.read(size)
        if len(blob) != size or stream.read(1) != b"\n":
            raise ValueError("truncated git cat-file response")
        try:
            materials[oid] = _material(blob)
        except ValueError as error:
            materials[oid] = str(error)
    if stream.read(1):
        raise ValueError("unexpected trailing git cat-file data")
    return materials


def _blobs(root, env, revision, measures):
    """One tree listing for the task directories that need this revision."""
    folders = {m.folder: {} for m in measures}
    command = ["git", "-C", str(root), "ls-tree", "-z", revision, "--", *("./" + name for name in folders)]
    for entry in _read(command, env).split(b"\0"):
        if entry.startswith(b"100") and entry.endswith(b".md"):
            meta, name = entry.split(b"\t", 1)
            directory, _, filename = os.fsdecode(name).rpartition("/")
            folders[directory + "/"][filename[:-3]] = meta.split()[2]
    return folders


@dataclass
class _TaskMeasure:
    """One mode's window and eligible pairs of task blobs in a records checkout."""
    folder: str
    pool: list
    item: dict | None
    mode: str
    filing: bool
    result: dict = field(init=False, default_factory=lambda: dict(unit="tasks", count=None))
    pairs: list[tuple[bytes, bytes]] = field(init=False, default_factory=list)
    new: int = field(init=False, default=0)
    tags: set[str] = field(init=False)
    cutoff: datetime = field(init=False)
    window: str = field(init=False)

    def baseline(self, git, tip, as_of):
        item = self.item
        filters = item["filters"] if item else []
        if filters and (self.mode != "organize" or any(not re.fullmatch("tag:[^ ]+", f) for f in filters)):
            raise ValueError("unsupported task filter")
        self.tags = {f[4:] for f in filters}
        self.cutoff = as_of - timedelta(days=30)
        if not item:
            self.window = "last 30 days or available history"
            return git("rev-list", "-1", "--first-parent", "--before=" + self.cutoff.isoformat(), tip) or None
        if revision := item["records_revision"]:
            revision = revision.lower()
            if not re.fullmatch("[0-9a-f]{4,64}", revision):
                raise ValueError("invalid records revision")
            base = git("rev-parse", "--verify", revision + "^{commit}")
            if not base.startswith(revision) or git("merge-base", base, tip) != base:
                raise ValueError("divergent records revision")
            self.window = "revision"
        elif item["snapshot_at"]:
            base = git("rev-list", "-1", "--first-parent", "--before=" + item["snapshot_at"], tip)
            self.window = "estimated from snapshot"
        else:
            raise ValueError("missing records baseline")
        if not base:
            raise ValueError("missing records baseline")
        self.cutoff = datetime.fromisoformat(item["snapshot_at"] or git("show", "-s", "--format=%cI", base))
        return base

    def compare(self, current, old):
        if self.item and not old:
            raise ValueError("no comparable task records at baseline")
        if not self.item:
            self.result["since"] = self.cutoff.isoformat()
        for task in self.pool:
            if not _eligible(task, self.mode, self.tags):
                continue
            key = task["id"]
            if key not in current:
                raise ValueError("uncommitted task or unavailable records")
            if key not in old:
                # Moving older records into this repository is not new work.
                if not task.get("created") or datetime.fromisoformat(task["created"]) >= self.cutoff:
                    self.new += 1
            elif old[key] != current[key]:
                self.pairs.append((old[key], current[key]))

    def finish(self, materials, base, tip):
        changed = 0
        for before, after in self.pairs:
            left, right = materials[before], materials[after]
            for value in (left, right):
                if isinstance(value, str):
                    self.result["reason"] = value
                    return
            changed += left != right if self.filing else left[0] != right[0]
        self.result.update(count=self.new + changed, new=self.new, changed=changed,
                           base=base, head=tip, window=self.window)


def _measure_tasks(root, measures, env, as_of):
    """Share revision lookups, trees and a blob batch for one checkout in one report."""
    @cache
    def git(*args):
        return _read(["git", "-C", str(root), *args], env).decode().strip()

    try:
        tip = git("rev-parse", "--verify", "HEAD")
        current = _blobs(root, env, tip, measures)
    except (OSError, ValueError) as error:
        for measure in measures:
            measure.result["reason"] = str(error)
        return

    by_base = defaultdict(list)
    for measure in measures:
        try:
            base = measure.baseline(git, tip, as_of)
            by_base[base].append(measure)
        except (OSError, ValueError) as error:
            measure.result["reason"] = str(error)

    pending = []
    for base, group in by_base.items():
        try:
            old = current if base == tip else {}
            if base and base != tip:
                old = _blobs(root, env, base, group)
        except (OSError, ValueError) as error:
            for measure in group:
                measure.result["reason"] = str(error)
            continue
        for measure in group:
            try:
                measure.compare(current[measure.folder], old.get(measure.folder, {}))
            except (ValueError, StopIteration) as error:
                measure.result["reason"] = str(error) or "missing curate action"
                continue
            if measure.pairs:
                pending.append((measure, base))
            else:
                measure.finish({}, base, tip)

    ids = dict.fromkeys(oid for m, _ in pending for pair in m.pairs for oid in pair)
    try:
        materials = _materials(root, env, ids)
    except (OSError, ValueError) as error:
        for measure, _ in pending:
            measure.result["reason"] = str(error)
        return
    for measure, base in pending:
        measure.finish(materials, base, tip)


def _last_task_pass(runs):
    """The newest completed, unfiltered whole or organize pass. Organize reads only
    unparented tasks, so tasks under a parent may have had no pass at all.
    `latest` cannot answer this: a newer tag-filtered organize pass replaces the full one."""
    passes = [item for item in runs if item["target"] == "tasks" and item["mode"] in ("whole", "organize")
              and item["status"] == "completed" and not item["filters"]]
    return max(passes, key=lambda item: datetime.fromisoformat(item["completed_at"]), default=None)


def _task_counts(rows, layouts, env, as_of):
    """Group task comparisons by actual Git checkout, including shared records stores."""
    groups = defaultdict(list)
    for row in rows:
        if row["history"] == "unavailable":
            continue
        records = layouts[row["project"]][0]
        items = {name: item for name, item in row["latest"].items() if name.startswith("tasks.")}
        items["tasks"] = _last_task_pass(row["runs"])
        try:
            listing = json.loads(_read(["tasks", "-C", str(records), "list", "--actions", "--json"], env))
            if listing["warnings"]:
                raise ValueError(", ".join(listing["warnings"]))
            top = _read(["git", "-C", str(records), "rev-parse", "--show-toplevel"], env)
            root = Path(os.fsdecode(top.removesuffix(b"\n")))
            folder = str(records.resolve().relative_to(root) / "tasks") + "/"
        except (OSError, ValueError) as error:
            row["activity"] = {name: dict(count=None, unit="tasks", reason=str(error)) for name in items}
            continue
        for name, item in items.items():
            # Organize changes filing itself, so the summary ignores parent and tags.
            measure = _TaskMeasure(folder, listing["tasks"], item, name.partition(".")[2] or "whole",
                                   filing=name != "tasks")
            row["activity"][name] = measure.result
            groups[root].append(measure)
    for root, measures in groups.items():
        _measure_tasks(root, measures, env, as_of)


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
        row["activity"] = {}
        if row["history"] == "unavailable":
            continue
        requests[prefix] = [(row["latest"][name] or {}).get("code_revision") for name in activities]
    _task_counts(report["projects"], layouts, env, as_of)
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
