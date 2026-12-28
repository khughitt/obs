"""Index verified curation claims on demand and measure subsequent development."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cache
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess

import ops_terminal as terminal

from obs.reports import _curation_need
from obs.views import style, table
from obs.work import task_records

__all__ = ["SORTS", "collect", "render"]

SORTS = ("project", "need", "focus")
COLUMNS = {"Code": "code.review", "Tasks": "tasks", "Docs": "docs.review"}
_EVERY_STATUS = [arg for status in task_records.STATUSES for arg in ("--status", status)]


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
    action = next((a for a in task["actions"] if a["action"] == "curate"), None)
    if action is None:
        raise ValueError("missing curate action")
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
              b"complexity:", b"process:", b"depends:", b"pieces:", b"parent:", b"tags:")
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
            changed += left != right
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
            except ValueError as error:
                measure.result["reason"] = str(error)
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
    """The newest completed, unfiltered whole or organize pass, or sample that judged
    every task it could draw. Organize reads only unparented tasks, so tasks under a
    parent may have had no pass at all. `latest` cannot answer this: a newer tag-filtered
    organize pass replaces the full one."""
    def full(item):
        coverage = item["coverage"]
        return item["mode"] in ("whole", "organize") or (
            bool(coverage["eligible"]) and coverage["judged"] == coverage["eligible"])

    passes = [item for item in runs if item["target"] == "tasks" and item["status"] == "completed"
              and not item["filters"] and full(item)]
    return max(passes, key=lambda item: datetime.fromisoformat(item["completed_at"]), default=None)


def _passes(row):
    """The pass each pretty column dates."""
    return {key: _last_task_pass(row["runs"]) if key == "tasks" else row["latest"][key]
            for key in COLUMNS.values()}


def _task_counts(rows, registry, env, as_of):
    """Group task comparisons by actual Git checkout, including shared records stores."""
    groups = defaultdict(list)
    for row in rows:
        if row["history"] == "unavailable":
            continue
        records = Path(registry[row["project"]]["records"])
        items = {name: item for name, item in row["latest"].items() if name.startswith("tasks.")}
        try:
            listing = json.loads(_read(["tasks", "-C", str(records), "list", "--actions", "--json"], env))
            if listing["warnings"]:
                raise ValueError(", ".join(listing["warnings"]))
            top = _read(["git", "-C", str(records), "rev-parse", "--show-toplevel"], env)
            root = Path(os.fsdecode(top.removesuffix(b"\n")))
            folder = str(records.resolve().relative_to(root) / "tasks") + "/"
        except (OSError, ValueError) as error:
            row["activity"] = {name: dict(count=None, unit="tasks", reason=str(error))
                               for name in (*items, "tasks")}
            continue
        try:
            drawable = sum(_eligible(task, "sample", set()) for task in listing["tasks"])
            row["activity"]["tasks"] = dict(count=drawable, unit="tasks", window="now")
        except ValueError as error:
            row["activity"]["tasks"] = dict(count=None, unit="tasks", reason=str(error))
        for name, item in items.items():
            measure = _TaskMeasure(folder, listing["tasks"], item, name.partition(".")[2])
            row["activity"][name] = measure.result
            groups[root].append(measure)
    for root, measures in groups.items():
        _measure_tasks(root, measures, env, as_of)


def _first_tasks(rows, registry, env):
    """When each project's oldest task was created, None without one, and a warning for
    each project whose tasks could not be read."""
    warnings = []

    def first(row):
        records = registry[row["project"]]["records"]
        try:
            listing = json.loads(_read(["tasks", "-C", records, "list", *_EVERY_STATUS, "--sort", "created",
                                        "--reverse", "-n", "1", "--json"], env))
        except ValueError as error:
            warnings.append(f'{row["project"]} first task unknown, so need is understated: {error}')
            return None
        return next((task["created"] for task in listing["tasks"]), None)

    with ThreadPoolExecutor(4) as pool:
        return dict(zip((row["project"] for row in rows), pool.map(first, rows))), sorted(warnings)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _focus(env):
    """Project focus order, scores, coverage and warnings from `tasks projects --sort focus`."""
    try:
        payload = json.loads(_read(["tasks", "projects", "--sort", "focus", "--json"], env))
    except json.JSONDecodeError as error:
        raise ValueError(f"tasks projects --sort focus returned invalid JSON: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("tasks projects --sort focus returned a non-object JSON payload")
    rows = payload.get("projects")
    meta = payload.get("focus")
    warnings = payload.get("warnings", [])
    if (not isinstance(rows, list)
            or not isinstance(meta, dict) or not isinstance(meta.get("coverage"), str)
            or not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings)):
        raise ValueError("tasks projects --sort focus returned an unexpected document")
    order = {}
    for rank, item in enumerate(rows):
        if not isinstance(item, dict):
            raise ValueError("tasks projects --sort focus returned an unexpected project row")
        prefix = item.get("prefix")
        score, visits = item.get("score"), item.get("visits")
        sessions, unstamped = item.get("sessions"), item.get("unstamped")
        if (not isinstance(prefix, str) or not prefix or prefix in order
                or not _is_number(score) or not _is_number(visits)
                or not _is_count(sessions) or not _is_count(unstamped)):
            raise ValueError("tasks projects --sort focus returned an unexpected project row")
        order[prefix] = (rank, dict(score=score, visits=visits, sessions=sessions, unstamped=unstamped))
    return order, meta["coverage"], warnings


def _arrange(report, sort, reverse, limit, registry, env, as_of):
    """Order and cut the live projects. Need is measured on all of them before the cut."""
    rows = sorted(_live(report["projects"]), key=lambda row: row["project"])
    if sort == "need":
        unpassed = [row for row in rows if row["history"] != "unavailable" and None in _passes(row).values()]
        created, warnings = _first_tasks(unpassed, registry, env)
        report["warnings"] = [*report["warnings"], *warnings]
        largest = max((row["total_tasks"] or 0 for row in rows), default=0)
        for row in rows:
            passes = _passes(row) if row["history"] != "unavailable" else {}
            row["need"] = _curation_need.score(row, passes, created.get(row["project"]), largest, as_of)
        rows.sort(key=lambda row: (-row["need"]["score"], row["project"]))
        if reverse:
            rows.reverse()
    elif sort == "focus":
        order, coverage, warnings = _focus(env)
        report["focus"] = dict(coverage=coverage)
        report["warnings"] = [*report["warnings"], *(w for w in warnings if w not in report["warnings"])]
        ranked, unranked = [], []
        for row in rows:
            found = order.get(row["project"])
            if found is None:
                row["focus"] = None
                unranked.append(row)
            else:
                row["focus"] = found[1]
                ranked.append((found[0], row))
        ranked.sort(key=lambda item: item[0])
        if reverse:
            ranked.reverse()
        rows = [row for _, row in ranked] + unranked
    elif reverse:
        rows.reverse()
    report["omitted"] = max(0, len(rows) - limit) if limit is not None else 0
    report["projects"] = rows[:limit]


def _live(rows):
    """Retired projects show only when nothing else was asked for."""
    return [row for row in rows if not row["retired"]] or rows


def collect(project, env, *, sort=None, reverse=False, limit=None, overlays=True):
    """Every registered project, or one. Sorting, cutting or leaving out overlays also
    leaves out retired projects."""
    env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    env["TASKS_FORMAT"] = "json"
    owner, = json.loads(_read(["tasks", "resolve", "ops", "--json"], env))["results"]
    if owner["status"] != "resolved":
        raise ValueError("ops checkout unavailable")
    root = Path(owner["root"])
    command = [root / "bin/curation", "last", "--include-runs", "--json"]
    if project is not None:
        command.extend(["--project", project])
    report = json.loads(_read(command, env))
    try:
        registry = task_records.projects(env)
    except subprocess.CalledProcessError as error:
        raise ValueError("tasks projects failed") from error
    as_of = datetime.now(timezone.utc)
    for row in report["projects"]:
        known = registry[row["project"]]
        row.update(overlay=known.get("kind") == "linked", total_tasks=known.get("total"),
                   last_activity=known.get("last_activity"))
    if not overlays:
        report["projects"] = [row for row in _live(report["projects"]) if not row["overlay"]]
    arranged = sort is not None or reverse or limit is not None
    if arranged and sort != "need":
        _arrange(report, sort, reverse, limit, registry, env, as_of)
    requests = {}
    activities = ("docs.review", "code.review")
    for row in report["projects"]:
        prefix = row["project"]
        row["runs"] = list(index_runs(row["runs"]).values())
        row["activity"] = {}
        if row["history"] == "unavailable":
            continue
        requests[prefix] = [(row["latest"][name] or {}).get("code_revision") for name in activities]
    _task_counts(report["projects"], registry, env, as_of)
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
    if sort == "need":
        _arrange(report, sort, reverse, limit, registry, env, as_of)
    return dict(report, view="curation", as_of=as_of.isoformat(), evidence_class="claimed", activity_class="inferred")


def _cell(item, count, as_of):
    """Days since the pass and the backlog now, both `?` when unknown."""
    age = f'{(as_of - datetime.fromisoformat(item["completed_at"])).days}d' if item else "never"
    return age, f'({"?" if count is None else count})'


def _tall(rows, names, cell_style, painter, width):
    """Two terminal rows per project, its scaled name and its data centred on one line, or
    None when the columns do not fit. A block two rows tall needs its second row to exist first."""
    columns = ["Project", *COLUMNS]
    drawn = [[name, *(terminal.beside_scaled(row[column]) for column in COLUMNS)]
             for row, name in zip(rows, names, strict=True)]
    sizes = [max(len(column), *(cells[i][1] for cells in drawn)) for i, column in enumerate(columns)]
    if sum(sizes) + 2 * (len(sizes) - 1) > width:
        return None
    lines = ["  ".join(painter.paint(column, style.CHROME) + " " * (size - len(column))
                       for column, size in zip(columns, sizes)).rstrip()]
    for row, cells in zip(rows, drawn):
        line = "  ".join(painter.paint(text, cell_style(column, row)) + " " * (size - used)
                         for column, (text, used), size in zip(columns, cells, sizes)).rstrip()
        lines.append(f"\n\x1b[1A{line}\n")
    return "\n".join(lines)


def render(report, *, width=None, painter=style.PLAIN):
    """One row per project, with names scaled by task total where the terminal can."""
    if width is None:
        width = shutil.get_terminal_size((100, 0)).columns
    as_of = datetime.fromisoformat(report["as_of"])
    warnings = list(report["warnings"])
    projects = _live(report["projects"])
    rows, colors = [], {}
    for project in projects:
        prefix = project["project"]
        row = {"Project": prefix}
        if project["history"] == "unavailable":
            warnings.append(f'{prefix} history unavailable: {project["detail"]}')
            row.update(dict.fromkeys(COLUMNS, ("?", "")))
        else:
            passes = _passes(project)
            for column, key in COLUMNS.items():
                count = project["activity"][key]["count"]
                row[column] = _cell(passes[key], count, as_of)
                if count is not None:
                    colors[prefix, column] = painter.heat(_curation_need.backlog(count))
        rows.append(row)
    # Ages and counts each align right, so equal digits line up down a column.
    for column in COLUMNS:
        ages, counts = (max((len(row[column][i]) for row in rows), default=0) for i in (0, 1))
        for row in rows:
            age, count = row[column]
            row[column] = f"{age:>{ages}} {count:>{counts}}".rstrip()

    def cell_style(key, row):
        return painter.project(row[key]) if key == "Project" else colors.get((row["Project"], key))

    text = table.table(rows, painter=painter, cell_style=cell_style, width=width)
    if painter.sizing and rows:
        largest = max(project["total_tasks"] or 0 for project in projects)
        names = [terminal.scaled_name(project["project"], project["total_tasks"] or 0, largest)
                 for project in projects]
        text = _tall(rows, names, cell_style, painter, width) or text
    lines = [part for warning in warnings
             for part in table.wrap_display("Warning  " + " ".join(warning.split()), width)]
    if report.get("omitted"):
        shown = f'{len(rows)} of {len(rows) + report["omitted"]} projects'
        text += "\n" + painter.paint(shown, style.CHROME)
    return "\n".join([*lines, text])
