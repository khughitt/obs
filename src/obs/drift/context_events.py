"""Context events (docs/drift.md): harness versions,
first-seen models and instruction commits, offered with a drift as possible explanations.
They never hide, delay or resolve a finding, and failing to read one never fails a run."""

import datetime
from pathlib import Path
import subprocess

from obs.work import names
from obs.drift import sweep

INSTRUCTION_PROJECTS = ("dots", "lore", "tack")
DAY = datetime.timedelta(days=1)


def instruction_roots(env, run=subprocess.run, projects=INSTRUCTION_PROJECTS):
    """Each instruction project's live root, resolved here at the drift boundary: drift runs apart from indexing, and these names never become stored values."""
    try:
        found, _ = names.resolve(projects, env, run)
    except names.NamesError as error:
        return {}, [{"kind": "context_unavailable", "source": "instruction_roots", "project": None,
                     "error": str(error)[:200]}]
    roots, diagnostics = {}, []
    for name in projects:
        answer = found[name]
        if answer.get("status") == "resolved":
            roots[name] = Path(answer["root"])
        else:
            diagnostics.append({"kind": "context_unavailable", "source": "instruction_commit",
                                "project": name, "error": "not registered"})
    return roots, diagnostics


def day_bounds(first, last, tz):
    return tuple(datetime.datetime.combine(day, datetime.time.min, tzinfo=tz).isoformat()
                 .replace("+00:00", "Z") for day in (first, last + DAY))


def _day(at_ms, tz):
    return datetime.datetime.fromtimestamp(at_ms / 1000, tz).date().isoformat()


def _versions(conn, first, last, tz):
    events, previous = [], {}
    for harness, version, start in conn.execute(
            "SELECT harness, harness_version, MIN(start_ms) FROM live_sessions "
            "WHERE harness_version IS NOT NULL AND start_ms IS NOT NULL "
            "GROUP BY harness, harness_version ORDER BY harness, 3"):
        day = _day(start, tz)
        text = (f"{harness} {previous[harness]} → {version}" if harness in previous
                else f"{harness} {version} first seen")
        previous[harness] = version
        if first.isoformat() <= day <= last.isoformat():
            events.append({"kind": "harness_version", "harness": harness, "day": day, "text": text})
    return events


def _models(conn, first, last, tz):
    events = []
    for harness, model, at in conn.execute(
            "SELECT harness, model, MIN(at_ms) FROM turns WHERE model IS NOT NULL "
            "GROUP BY harness, model"):
        day = _day(at, tz)
        if first.isoformat() <= day <= last.isoformat():
            events.append({"kind": "model", "harness": harness, "day": day,
                           "text": f"{harness} {model} first seen"})
    return events


def _commits(conn, roots, first, last, env, run, run_names, projects, tz):
    intended = set(projects)
    events, diagnostics = [], []
    recorded = {}
    for path, project in conn.execute("SELECT DISTINCT path, project FROM context_files"):
        recorded.setdefault(path, set()).add(project)
    try:
        projects = {project for projects in recorded.values() for project in projects if project}
        found, _ = names.resolve(set(recorded) | set(roots) | projects, env, run_names)
    except names.NamesError as error:
        return [], [{"kind": "context_unavailable", "source": "instruction_paths", "project": None,
                     "error": str(error)[:200]}]
    paths = {}
    canonical = {found[name]["prefix"]: name for name in roots
                 if found[name]["status"] == "resolved"}
    intended |= {
        project for projects in recorded.values() for project in projects if project
        and found[project]["status"] == "resolved" and found[project]["prefix"] in canonical}
    for path, projects in recorded.items():
        answer = found[path]
        if answer["status"] == "resolved" and answer["kind"] == "path":
            if answer["prefix"] in canonical:
                project = canonical[answer["prefix"]]
                placed = names.placement(answer)
                if not placed or not placed[2]:
                    continue
                relpath = "/".join(placed[2])
                if answer.get("via") == "checkout":
                    repo = Path(answer["location"])
                elif answer.get("via") == "root":
                    repo = Path(roots[project])
                else:
                    repo = sweep._checkout(roots[project])
                paths.setdefault((project, repo), set()).add(relpath)
        elif projects & intended:
            diagnostics.append({"kind": "context_unavailable", "source": "instruction_commit",
                                "project": sorted(projects & intended)[0],
                                "error": f"{answer['status']}: {path}"})
    for (project, repo), relative in sorted(
            paths.items(), key=lambda item: (item[0][0], str(item[0][1]))):
        relative = sorted(relative)
        since, until = day_bounds(first, last, tz)
        command = ["git", "-C", str(repo), "log", f"--since={since}",
                   f"--until={until}",
                   "--date=format-local:%Y-%m-%d", "--format=%h%x09%ad%x09%s", "--", *relative]
        try:
            result = run(command, text=True, capture_output=True, timeout=30,
                         env={**env, "TZ": str(tz)})
        except (OSError, subprocess.SubprocessError) as error:
            diagnostics.append({"kind": "context_unavailable", "source": "instruction_commit",
                                "project": project, "error": type(error).__name__})
            continue
        if result.returncode:
            diagnostics.append({"kind": "context_unavailable", "source": "instruction_commit",
                                "project": project, "error": result.stderr.strip()[:200]})
            continue
        for line in result.stdout.splitlines():
            short, day, subject = line.split("\t", 2)
            events.append({"kind": "instruction_commit", "harness": None, "day": day,
                           "text": f"{project} {short} {subject}"})
    return events, diagnostics


def collect(conn, roots, first, last, env, run=subprocess.run, run_names=subprocess.run, *,
            projects=INSTRUCTION_PROJECTS, tz=datetime.timezone.utc):
    commits, diagnostics = _commits(conn, roots, first, last, env, run, run_names, projects, tz)
    events = _versions(conn, first, last, tz) + _models(conn, first, last, tz) + commits
    events.sort(key=lambda event: (event["day"], event["kind"], event["harness"] or "", event["text"]))
    return events, diagnostics


def attach(finding, events, diagnostics):
    start = finding["baseline"].get("to") or finding["first_day"]
    end, harness = finding["first_day"], finding["series"]["harness"]
    finding["possible_explanations"] = [
        event for event in events
        if start <= event["day"] <= end and event["harness"] in (None, harness)]
    finding["explanations_complete"] = not any(
        item["kind"] == "context_unavailable" for item in diagnostics)
    return finding
