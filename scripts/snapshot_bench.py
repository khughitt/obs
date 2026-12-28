#!/usr/bin/env python3
"""Time `dashboard.snapshot` across commits on one index copy, at a fixed clock.

Benchmark procedure (see docs/dashboard.md):

- an index copy made with the SQLite backup API (never the live file), beside copies of
  the published drift.json so `attention` reads fixed inputs;
- each commit's code exported with `git archive` and imported by a fresh process per run;
- `snapshot` at a fixed now_ms, the process pinned to one core;
- versions interleaved, `--runs` warm runs each and `--cold` file-cold runs, cold meaning
  the copy is evicted from the page cache (posix_fadvise DONTNEED) just before the run;
- sha256 of json.dumps(tables, sort_keys=True) compared across every run;
- host load printed before each run;
- each worker's user and system CPU seconds (its waited-for children included) recorded
  beside its process wall seconds; a warm round in which any version's worker spent under
  0.75 of its wall time on CPU is flagged as contended, and each version's warm median is
  reported over every round and over the complete unflagged rounds;
- one extra profiled run per version that times the dashboard step functions;
- one plans run per version that records, for each statement of each step (bulk
  executemany included), its EXPLAIN QUERY PLAN, its full EXPLAIN listing with every
  column (what `.eqp full` prints), its time, rows, cursors and virtual-machine steps:
  the scan statistics this host's SQLite can give, since it is built without
  SQLITE_ENABLE_STMT_SCANSTATUS and so has no `.scanstats`;
- with --analyze, one run per version on a second copy that `ANALYZE` has been run on
  (timed), so the effect of planner statistics is measured, never applied to the shared
  copy. Opt-in: on 2026-10-04's index it made the snapshot 54 times slower (obs-50f8b3);
- with --store FILE, every run builds against its own private copy of the reuse store FILE
  (FILE is never modified, and every run starts from the same stored state); with
  --save-store FILE, the store a run leaves is kept there (the last run's), which is how a
  store is established. Without either, a run is stateless. A tree whose `snapshot` takes no
  `store` refuses both. Each run's record carries the build's `reuse` report, and a --store
  run is accepted only when it is `warm` or, when the daily self-check is due, `from_scratch`
  / `verification_due` with the outcome `equal`: a fallback to from scratch gives the same
  tables hash by design, so the hash alone cannot show that reuse ran. A store run needs the
  copy's directory to be private (mode 700): the build takes the index lock there.

A result is `accepted` only when every run's tables hash the same, no run failed a
section, and every explained statement stays at or under the 900-cursor view-depth
ceiling (`int(1000 * 0.9)`); otherwise the JSON is still printed and the exit status is 1.
Timing evidence is reported separately (`timing`) and never changes the verdict: when no
complete unflagged warm round remains its result is `insufficient_clean_evidence`.

    python3 scripts/snapshot_bench.py HEAD 153ff1f --copy-to DIR # back up the live index into DIR
    python3 scripts/snapshot_bench.py HEAD --index-copy DIR # reuse that copy

Prints one JSON object on stdout; progress goes to stderr.
"""
import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import sqlite3
import stat
import statistics
import subprocess
import sys
import tempfile
import time

DEFAULT_LIMIT = 1000
# A statement must leave this share of SQLite's default SQLITE_MAX_EXPR_DEPTH free,
# matching tests/views/test_depth.py so growth past the view-depth ceiling fails here too.
HEADROOM = 0.9
CURSOR_CEILING = int(DEFAULT_LIMIT * HEADROOM)
# Step functions `snapshot` resolves through the dashboard module's globals at call time,
# so wrapping the attribute times every call. A step that runs inside another (`prepare` in
# usage_trend_tables) is timed as `<step>:<caller>` and taken out of its caller's seconds.
# freeze_task_turns and thaw_task_turns are the names before obs-a2d95f; listing them lets the
# bench compare commits from before it (steps a commit lacks are skipped by hasattr).
STEPS = ("prepare", "resolve", "freeze_turn_owners", "freeze_task_turns", "cost_rows", "facts",
         "failed_calls", "sessions", "coverage", "task_diagnostics", "tasks", "task_stages",
         "recurrences", "revisits", "doc_findings", "long_doing", "outcome_tables", "attention",
         "usage_trend_tables", "thaw_turn_owners", "thaw_task_turns")
# The steps of the holders module: each window's owner tables (`prepare`) and, since
# obs-80268f, the one owner resolution the windows read (`resolve`, which a `prepare` whose
# window it does not hold runs again as `resolve:prepare`).
HOLDER_STEPS = ("prepare", "resolve")
# Steps of other modules, resolved through the module the dashboard imports (attribute, name):
# every caller's `apply.apply_views`, the snapshot's own and the ones inside its steps.
MODULE_STEPS = (("apply", "apply_views"),)
# The reuse steps (attribute of the dashboard module, name, key): a build with a store freezes the
# owners through reuse.freeze in place of freeze_turn_owners, so the owner phase (bookkeeping, diff,
# resolution, store update) is read under its own step.
REUSE_STEPS = (("reuse", "freeze", "reuse.freeze"),)
# Nested timings inside usage_trend_tables (attribute of the dashboard module, name, key): the
# one cohort load and the per-selection normalization, both contained in that step's seconds
# and in the `prepare` and `apply_views` steps the load calls.
TREND_STEPS = (("usage_trend", "collect", "usage_trend_collect"),
               ("usage_trend", "summarize", "usage_trend_summarize"))
KEYED = {"facts", "health_query"}   # timed per view name: facts:usage, facts:tools, ...
# The health tables (obs-4f054a) are built inside `snapshot` by health_tables. Their producers
# are timed as leaf steps beside STEPS (module, attribute); `prepare` inside health_tables is
# timed as prepare:health so the ordinary window preparation stays separate. health_tables
# itself and the SQL of each _health query (_query, keyed by view name, nested in its producer)
# are nested timings: reported under "nested" and left out of the "other" residual.
HEALTH_STEPS = (("_health", "health_sessions"), ("_health", "health_hooks"),
                ("_health", "health_daily"), ("_changes", "health_markers"),
                ("_changes", "health_commits"))
# obs-ea70a1 (the December 1 fixture measurement in the dashboard bottlenecks brief): a warm
# worker pinned to one CPU spent 0.958-0.986 of its process wall time on CPU alone or beside
# other-core load, and 0.488-0.501 beside a same-CPU competitor. A share strictly below this
# flags substantial off-CPU time; cold I/O and milder interference are not calibrated.
CONTENDED_CPU_SHARE = 0.75


def explain_cursors(rows):
    """The cursors one compiled statement allocates: an Open opcode's P1 is its cursor."""
    opened = [op[2] for op in rows if op[1].startswith("Open") or op[1] == "SorterOpen"]
    return 1 + max(opened, default=-1)


def live_state_dir(env):
    """obs's default state directory, as the obs command resolves it."""
    base = env.get("XDG_STATE_HOME")
    if base and not Path(base).is_absolute():
        raise ValueError("XDG_STATE_HOME must be absolute")
    return (Path(base) if base else Path.home() / ".local/state") / "obs"


def resolve(repo, commit):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"{commit}^{{commit}}"],
                          check=True, capture_output=True, text=True).stdout.strip()


def export(repo, sha, target):
    """The commit's tree, exported with git archive."""
    target.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", sha], check=True,
                             capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)


def evict(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def tables_hash(tables):
    return hashlib.sha256(json.dumps(tables, sort_keys=True).encode()).hexdigest()


def _timed(profile, key, function, nested=False, health=None, running=None):
    """Wrap `function` to add its seconds to profile[name], or profile["nested"][name]. With
    `health` (a one-item list holding whether health_tables is running), a call made while it
    runs is recorded as `key:health`. With `running` (the list every step shares, holding the
    steps in progress), a call made inside another step is recorded as `key:<caller>` and its
    seconds are taken out of that caller's, so the steps add up to the time they cover once."""
    def wrapper(*args, **kwargs):
        name = f"{key}:{args[1]}" if key in KEYED else key
        if health is not None and health[0]:
            name += ":health"
        elif running:
            name += f":{running[-1]['key']}"
        frame = {"key": key, "called": 0.0}
        if running is not None:
            running.append(frame)
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            seconds = time.perf_counter() - started
            if running is not None:
                running.pop()
                if running:
                    running[-1]["called"] += seconds
            target = profile.setdefault("nested", {}) if nested else profile
            entry = target.setdefault(name, {"seconds": 0.0, "calls": 0})
            entry["seconds"] += seconds - frame["called"]
            entry["calls"] += 1
    return wrapper


class Rows:
    """The rows a recorded statement returned, read like the cursor they came from."""

    def __init__(self, description, rows):
        self.description = description
        self._rows = iter(rows)

    def __iter__(self):
        return self._rows

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)


class Recorder:
    """A connection that explains and measures each statement before handing back its rows.
    The step functions set `step`, the innermost one while it runs; statements outside them
    count under "snapshot"."""

    TICK = 1000   # virtual-machine instructions per progress callback

    def __init__(self, conn):
        self._conn = conn
        self.step = "snapshot"
        self.statements = []
        self._ticks = 0
        conn.set_progress_handler(self._tick, self.TICK)

    def _tick(self):
        self._ticks += 1
        return 0

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def _explain(self, sql, parameters):
        """The query plan rows and the full EXPLAIN listing, every column kept (`.eqp full`).
        A statement with no query plan (CREATE INDEX, INSERT ... VALUES) still has bytecode."""
        plan = [list(row) for row in self._conn.execute("EXPLAIN QUERY PLAN " + sql, parameters)]
        cursor = self._conn.execute("EXPLAIN " + sql, parameters)
        return plan, {"columns": [column[0] for column in cursor.description],
                      "rows": [list(row) for row in cursor]}

    def _record(self, sql, plan, bytecode, seconds, **counts):
        cursors = explain_cursors(bytecode["rows"]) if bytecode else 0
        self.statements.append({"step": self.step, "sql": sql.strip(), "seconds": round(seconds, 4),
                                **counts, "cursors": cursors, "vm_steps": self._ticks * self.TICK,
                                "plan": plan, "bytecode": bytecode})

    def execute(self, sql, parameters=()):
        plan, bytecode = self._explain(sql, parameters)
        self._ticks = 0
        started = time.perf_counter()
        cursor = self._conn.execute(sql, parameters)
        rows = cursor.fetchall()
        seconds = time.perf_counter() - started
        self._record(sql, plan, bytecode, seconds, rows=len(rows))
        return Rows(cursor.description, rows)

    def executemany(self, sql, parameters):
        """Bulk execution, explained with its first parameter set (the program is the same for
        every set) and measured as one statement over all of them."""
        parameters = list(parameters)
        plan, bytecode = self._explain(sql, parameters[0]) if parameters else ([], None)
        self._ticks = 0
        started = time.perf_counter()
        cursor = self._conn.executemany(sql, parameters)
        seconds = time.perf_counter() - started
        self._record(sql, plan, bytecode, seconds, rows=0, executions=len(parameters))
        return cursor

    def executescript(self, script):
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError(f"incomplete statement at the end of a script: {statement.strip()[:80]}")


def _stepped(recorder, key, function):
    def wrapper(*args, **kwargs):
        caller = recorder.step
        recorder.step = f"{key}:{args[1]}" if key in KEYED else key
        try:
            return function(*args, **kwargs)
        finally:
            recorder.step = caller
    return wrapper


def layout(tree):
    """"package" for a commit with src/obs/, "flat" for one with modules at its root."""
    if (tree / "src" / "obs" / "__init__.py").exists():
        return "package"
    if (tree / "index.py").exists():
        return "flat"
    raise ValueError(f"{tree}: neither src/obs/ nor a root index.py")


def run_store(store, save_store, directory):
    """The path of this run's private store in `directory` (mode 700, made by mkdtemp): a copy
    of `store` when one is given, else none yet. Never the given file itself."""
    path = directory / "dashboard-reuse.sqlite"
    if store is not None:
        shutil.copyfile(store, path)
        path.chmod(0o600)
    return path


def keep_store(path, target):
    """Keep the store a run left at `target`, replacing it whole."""
    partial = target.with_name(target.name + ".partial")
    shutil.copyfile(path, partial)
    partial.chmod(0o600)
    os.replace(partial, target)


def worker(tree, state, now_ms, days, mode, store=None, save_store=None):
    """One snapshot with `tree`'s code on the copy in `state`; the result as a dict. `mode` is
    "time", "profile" (step functions timed) or "plans" (every statement explained). With
    `store` (a reuse store's file) the build runs against a private copy of it; with
    `save_store` the store the run leaves is kept there."""
    for name in ("obs", "dashboard", "index"):
        if name in sys.modules:
            raise ValueError(f"{name} is already imported; the worker must import {tree.name}'s "
                             f"code, not another tree's")
    era = layout(tree)
    # A tree from before vendor/ops/ imports nothing from it.
    sys.path[:0] = [str(tree / "src"), str(tree / "vendor/ops")] if era == "package" else [str(tree)]
    if era == "package":
        import obs.dashboard.snapshot as dashboard_module
        import obs.index.db as index_module
    else:
        import dashboard as dashboard_module
        import index as index_module
    for module in (dashboard_module, index_module):
        if not Path(module.__file__).resolve().is_relative_to(tree.resolve()):
            raise ValueError(f"{module.__name__} came from {module.__file__}, outside {tree}")
    with_store = store is not None or save_store is not None
    if with_store and "store" not in inspect.signature(dashboard_module.snapshot).parameters:
        raise ValueError(f"{tree.name}: snapshot takes no store parameter, so it cannot be "
                         f"benchmarked against a reuse store")
    scratch = tempfile.mkdtemp(prefix="obs-bench-store-") if with_store else None
    try:
        return _worker(tree, state, now_ms, days, mode, dashboard_module, index_module, era,
                       scratch and run_store(store, save_store, Path(scratch)), save_store)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _worker(tree, state, now_ms, days, mode, dashboard_module, index_module, era, store_path,
            save_store):
    conn = sqlite3.connect((state / "index.sqlite").as_uri() + "?mode=ro", uri=True,
                           isolation_level=None)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != index_module.CURRENT_SCHEMA:
            raise ValueError(f"index copy schema {version} is not {index_module.CURRENT_SCHEMA}, "
                             f"the schema this commit reads")
        profile, reader = {}, conn
        if mode == "plans":
            reader = Recorder(conn)
        in_health, stack = [False], []
        steps = [(dashboard_module.holders if name in HOLDER_STEPS and
                  hasattr(dashboard_module, "holders") else dashboard_module, name) for name in STEPS]
        steps += [(getattr(dashboard_module, attribute, None), name) for attribute, name in MODULE_STEPS]
        steps = [(module, name, name) for module, name in steps]
        steps += [(getattr(dashboard_module, attribute, None), name, key)
                  for attribute, name, key in REUSE_STEPS]
        for module, name, key in steps if mode != "time" else ():
            if hasattr(module, name):
                function = getattr(module, name)
                setattr(module, name, _stepped(reader, key, function) if mode == "plans"
                        else _timed(profile, key, function, running=stack,
                                    health=in_health if name == "prepare" else None))
        if mode == "profile":
            for attribute, name, key in TREND_STEPS:
                module = getattr(dashboard_module, attribute, None)
                if hasattr(module, name):
                    setattr(module, name, _timed(profile, key, getattr(module, name), nested=True))
            # Commits before the health view lack these; their steps are skipped.
            def health_module(name):
                return dashboard_module if name == "snapshot" else getattr(dashboard_module, name, None)
            running = _timed(profile, "health_tables", dashboard_module.health_tables, nested=True) \
                if hasattr(dashboard_module, "health_tables") else None
            if running is not None:
                def health_tables(*args, **kwargs):
                    in_health[0] = True
                    try:
                        return running(*args, **kwargs)
                    finally:
                        in_health[0] = False
                dashboard_module.health_tables = health_tables
            for module_name, name in HEALTH_STEPS:
                module = health_module(module_name)
                if module is not None and hasattr(module, name):
                    setattr(module, name, _timed(profile, name, getattr(module, name)))
            module = health_module("_health")
            if module is not None and hasattr(module, "_query"):
                module._query = _timed(profile, "health_query", module._query, nested=True)
        if (tree / "src/obs/views/calendar.py").is_file():
            from obs.views import calendar
            if not Path(calendar.__file__).resolve().is_relative_to(tree.resolve()):
                raise ValueError("calendar module resolved outside the benchmark tree")
            tz = calendar.zone(os.environ)
        else:
            tz = dashboard_module.zone(os.environ)
        options = {}
        # Historical snapshots have no declaration input; inspect that tree's interface.
        if "declarations" in inspect.signature(dashboard_module.snapshot).parameters:
            from obs.harness import metadata
            options["declarations"] = metadata.declarations(os.environ, tree)
        # Decoder preparation is process overhead; the existing timer measures snapshot only.
        report = {}
        if store_path is not None:
            options["store"], options["reuse_report"] = store_path, report
        started = time.perf_counter()
        snap = dashboard_module.snapshot(reader, state, now_ms, days, tz, os.environ, "bench", **options)
        seconds = time.perf_counter() - started
    finally:
        conn.close()
    if save_store is not None:
        keep_store(store_path, save_store)
    failed = sorted(name for name, section in snap["sections"].items() if section["status"] == "error")
    result = {"seconds": round(seconds, 3), "sha256": tables_hash(snap["tables"]),
              "failed_sections": failed, "tz": str(tz), "window": snap["window"],
              "sqlite": sqlite3.sqlite_version, "reuse": report if store_path is not None else None}
    if mode == "plans":
        result["statements"] = reader.statements
    if mode == "profile":
        nested = profile.pop("nested", {})
        exclusive = {name: {"seconds": round(entry["seconds"], 3), "calls": entry["calls"]}
                     for name, entry in sorted(profile.items(), key=lambda item: -item[1]["seconds"])}
        exclusive["other"] = {"seconds": round(seconds - sum(e["seconds"] for e in profile.values()), 3),
                              "calls": None}
        result["steps"] = exclusive
        result["nested"] = {name: {"seconds": round(entry["seconds"], 3), "calls": entry["calls"]}
                            for name, entry in sorted(nested.items(), key=lambda item: -item[1]["seconds"])}
    return result


def launch(tree, state, now_ms, days, core, mode, store=None, save_store=None):
    """Run the worker in a fresh process pinned to `core`; (result, timing). Timing holds the
    process wall seconds, startup and decoder preparation included, and the user and system
    CPU seconds over the same interval. `store` and `save_store` are the worker's store options.
    RUSAGE_CHILDREN counts the children this process has
    waited for and their waited-for descendants; the bench runs one worker at a time, so the
    difference across the run is that worker's."""
    command = [sys.executable, str(Path(__file__).resolve()), "_run", "--tree", str(tree),
               "--state", str(state), "--now-ms", str(now_ms), "--days", str(days),
               "--mode", mode]
    for option, file in (("--store", store), ("--save-store", save_store)):
        if file is not None:
            command += [option, str(file)]
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    done = subprocess.run(command, capture_output=True, text=True,
                          preexec_fn=lambda: os.sched_setaffinity(0, {core}))
    wall = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    if done.returncode != 0:
        raise RuntimeError(f"run of {tree.name} failed:\n{done.stderr.strip()}")
    return json.loads(done.stdout), {
        "process_seconds": round(wall, 3),
        "cpu_user_seconds": round(after.ru_utime - before.ru_utime, 6),
        "cpu_system_seconds": round(after.ru_stime - before.ru_stime, 6)}


def cpu_share(record):
    """The share of a run's recorded process wall time its worker spent on CPU."""
    return (record["cpu_user_seconds"] + record["cpu_system_seconds"]) / record["process_seconds"]


def contention(records, shas):
    """The warm rounds judged for contention, and each version's warm seconds over the rounds
    that compare: (timing, {sha: seconds}). A round is complete when every version ran once in
    it, and flagged when any member's CPU share is strictly below CONTENDED_CPU_SHARE. Other
    kinds of run are not judged."""
    members = {}
    for record in records:
        if record["kind"] == "warm":
            members.setdefault(record["round"], []).append(record)
    rounds = [{"round": number,
               "complete": sorted(r["commit"] for r in mine) == sorted(shas),
               "flagged": any(cpu_share(r) < CONTENDED_CPU_SHARE for r in mine),
               "cpu_shares": {r["commit"]: cpu_share(r) for r in mine}}
              for number, mine in sorted(members.items())]
    clean = {r["round"] for r in rounds if r["complete"] and not r["flagged"]}
    unflagged = {sha: [r["seconds"] for r in records
                       if r["commit"] == sha and r["kind"] == "warm" and r["round"] in clean]
                 for sha in shas}
    timing = {"threshold": CONTENDED_CPU_SHARE, "total_rounds": len(rounds),
              "unflagged_rounds": len(clean),
              "result": "compared_on_unflagged_rounds" if clean else "insufficient_clean_evidence",
              "rounds": rounds}
    return timing, unflagged


def schedule(shas, runs, cold, analyze):
    """(sha, kind) in order: warm rounds interleaved, then cold rounds, then one profiled, one
    plans and (with `analyze`) one analyzed run each. A cold run follows the warm ones so a
    version never inherits another's eviction."""
    order = [(sha, "warm") for _ in range(runs) for sha in shas]
    order += [(sha, "cold") for _ in range(cold) for sha in shas]
    order += [(sha, "profile") for sha in shas]
    order += [(sha, "plans") for sha in shas]
    order += [(sha, "analyzed") for sha in shas] if analyze else []
    return order


MODES = {"warm": "time", "cold": "time", "analyzed": "time", "profile": "profile", "plans": "plans"}


def checkout_backup():
    """obs.index.backup from this checkout's code, for the parent side only: a worker puts
    its own tree on the path and must find neither this checkout's src/ there nor any `obs`
    already imported."""
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from obs.index import backup
    return backup


def analyzed_copy(state, target):
    """A second copy of the index with ANALYZE run on it; the seconds ANALYZE took."""
    backup = checkout_backup()
    target.mkdir(mode=0o700)
    source = sqlite3.connect((state / "index.sqlite").as_uri() + "?mode=ro", uri=True)
    copy = sqlite3.connect(target / "index.sqlite", isolation_level=None)
    try:
        source.backup(copy)
        started = time.perf_counter()
        copy.execute("ANALYZE")
        seconds = time.perf_counter() - started
    finally:
        copy.close()
        source.close()
    for name in backup.PUBLISHED:
        if (state / name).is_file():
            (target / name).write_bytes((state / name).read_bytes())
    return round(seconds, 3)


def reuse_accepted(report):
    """Whether a --store run's `reuse` report shows reuse ran: warm, or a due self-check that
    found the store equal to a from-scratch resolution (the due build continues with the
    from-scratch rows, so that is what it reports)."""
    if report["mode"] == "warm":
        return True
    verification = report["verification"]
    return (report["mode"] == "from_scratch" and report["reason"] == "verification_due"
            and verification is not None and verification["outcome"] == "equal")


def bench(repo, commits, state, now_ms, days, runs, cold, analyze, core, work, log,
          store=None, save_store=None):
    shas = {commit: resolve(repo, commit) for commit in commits}
    trees = {}
    for sha in shas.values():
        if sha not in trees:
            trees[sha] = work / "trees" / sha[:12]
            export(repo, sha, trees[sha])
    unique = list(trees)
    analyzed, analyze_seconds = work / "analyzed", None
    if analyze:
        log("copying the index for the ANALYZE run")
        analyze_seconds = analyzed_copy(state, analyzed)
        log(f"ANALYZE took {analyze_seconds} s")
    records, warm_rounds = [], dict.fromkeys(unique, 0)
    for sha, kind in schedule(unique, runs, cold, analyze):
        load = os.getloadavg()
        log(f"{sha[:12]} {kind}: load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}")
        if kind == "cold":
            evict(state / "index.sqlite")
        result, timing = launch(trees[sha], analyzed if kind == "analyzed" else state, now_ms,
                                days, core, MODES[kind], store=store, save_store=save_store)
        share = cpu_share(timing)
        log(f"{sha[:12]} {kind}: {result['seconds']} s snapshot, "
            f"{timing['process_seconds']} s process, CPU share {share:.3f}")
        record = {"commit": sha, "kind": kind}
        if kind == "warm":
            record["round"] = warm_rounds[sha]
            warm_rounds[sha] += 1
        records.append({**record, "load_before": [round(v, 2) for v in load], **timing,
                        "cpu_share": share, **result})
    timing, unflagged = contention(records, unique)
    flagged = [r["round"] for r in timing["rounds"] if r["flagged"]]
    if flagged:
        log(f"warm rounds flagged as contended (CPU share < {CONTENDED_CPU_SHARE}): {flagged}")
    if timing["result"] == "insufficient_clean_evidence":
        log(f"timing: insufficient clean evidence, none of {timing['total_rounds']} warm rounds "
            f"is complete and unflagged")
    hashes = {record["sha256"] for record in records}
    failed = sorted({s for record in records for s in record["failed_sections"]})
    versions = []
    for sha in unique:
        mine = [r for r in records if r["commit"] == sha]
        warm = [r["seconds"] for r in mine if r["kind"] == "warm"]
        statements = next(r for r in mine if r["kind"] == "plans")["statements"]
        over_ceiling = [{"step": s["step"], "cursors": s["cursors"], "sql": s["sql"]}
                        for s in statements if s["cursors"] > CURSOR_CEILING]
        versions.append({
            "commit": sha, "names": [c for c, s in shas.items() if s == sha],
            "warm_seconds": warm, "warm_median": statistics.median(warm) if warm else None,
            "warm_unflagged_seconds": unflagged[sha],
            "warm_unflagged_median": statistics.median(unflagged[sha]) if unflagged[sha] else None,
            "cold_seconds": [r["seconds"] for r in mine if r["kind"] == "cold"],
            "profile": next(r for r in mine if r["kind"] == "profile")["steps"],
            "nested": next(r for r in mine if r["kind"] == "profile")["nested"],
            "plans": plans_by_step(statements),
            "max_cursors": max((s["cursors"] for s in statements), default=0),
            "over_ceiling": over_ceiling,
            "analyzed_seconds": [r["seconds"] for r in mine if r["kind"] == "analyzed"],
            "sha256": sorted({r["sha256"] for r in mine}),
            "failed_sections": sorted({s for r in mine for s in r["failed_sections"]})})
    first = records[0]
    unreused = [{"commit": r["commit"], "kind": r["kind"], "reuse": r["reuse"]} for r in records
                if store is not None and not reuse_accepted(r["reuse"])]
    accepted = (len(hashes) == 1 and not failed and not unreused
                and not any(v["over_ceiling"] for v in versions))
    return {"method": {"now_ms": now_ms, "days": days, "tz": first["tz"], "window": first["window"],
                       "core": core, "runs": runs, "cold": cold, "sqlite": first["sqlite"],
                       "cursor_ceiling": CURSOR_CEILING,
                       "analyze_seconds": analyze_seconds,
                       "python": platform.python_version(), "cpus": os.cpu_count(),
                       "index_copy": str(state / "index.sqlite"),
                       "store": None if store is None else str(store),
                       "save_store": None if save_store is None else str(save_store),
                       "index_bytes": (state / "index.sqlite").stat().st_size},
            "accepted": accepted, "tables_identical": len(hashes) == 1,
            "failed_sections": failed, "reuse_not_accepted": unreused,
            "timing": timing, "versions": versions,
            "runs": [{k: v for k, v in r.items() if k != "statements"} for r in records]}


def plans_by_step(statements):
    """The plans run's statements grouped by step, each step's statements slowest first."""
    steps = {}
    for statement in statements:
        steps.setdefault(statement["step"], []).append(statement)
    return {step: {"seconds": round(sum(s["seconds"] for s in rows), 3),
                   "statements": sorted(rows, key=lambda s: -s["seconds"])}
            for step, rows in sorted(steps.items(), key=lambda item: -sum(s["seconds"] for s in item[1]))}


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("commits", nargs="+", metavar="COMMIT", help="commits to compare, in order")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--copy-to", type=Path, metavar="DIR",
                        help="back up the live index into this new directory, kept for reuse")
    source.add_argument("--index-copy", type=Path, metavar="DIR",
                        help="reuse a directory --copy-to made earlier")
    parser.add_argument("--state-dir", type=Path, help="the live obs state dir --copy-to backs up "
                        "(default: obs's own default)")
    parser.add_argument("--now-ms", type=int, help="the fixed clock (default: now, printed)")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--runs", type=int, default=3, help="warm runs per version")
    parser.add_argument("--cold", type=int, default=1, help="file-cold runs per version")
    parser.add_argument("--analyze", action="store_true",
                        help="add one run per version on a second copy ANALYZE was run on "
                        "(can be substantially slower)")
    parser.add_argument("--store", type=Path, metavar="FILE",
                        help="build every run against its own private copy of this reuse store "
                        "(never modified); a run is accepted only when its report is warm, or "
                        "from_scratch / verification_due with the outcome equal")
    parser.add_argument("--save-store", type=Path, metavar="FILE",
                        help="keep the store the last run leaves here, replacing FILE")
    parser.add_argument("--core", type=int, default=max(os.sched_getaffinity(0)),
                        help="the CPU every run is pinned to (default: the highest allowed)")
    args = parser.parse_args(argv)
    if args.runs < 1 or args.cold < 0 or args.days < 1:
        parser.error("--runs and --days must be at least 1 and --cold at least 0")
    if args.index_copy and args.state_dir:
        parser.error("--state-dir names what --copy-to backs up; --index-copy reads no live state")
    if args.store is not None and not args.store.is_file():
        parser.error(f"--store {args.store} is not a file; --save-store makes one")
    if args.index_copy and (args.store or args.save_store):
        info = args.index_copy.absolute().stat()
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
            parser.error(f"{args.index_copy} is not private (mode 700, owned by this user), and a "
                         f"store run takes the index lock there; chmod 700 it or make the copy "
                         f"with --copy-to")
    for name in ("copy_to", "index_copy", "state_dir", "store", "save_store"):
        if getattr(args, name) is not None:
            setattr(args, name, getattr(args, name).absolute())
    return args


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_run"]:
        run = argparse.ArgumentParser()
        run.add_argument("_run")
        run.add_argument("--tree", type=Path, required=True)
        run.add_argument("--state", type=Path, required=True)
        run.add_argument("--now-ms", type=int, required=True)
        run.add_argument("--days", type=int, required=True)
        run.add_argument("--mode", choices=sorted(set(MODES.values())), required=True)
        run.add_argument("--store", type=Path)
        run.add_argument("--save-store", type=Path)
        args = run.parse_args(argv)
        print(json.dumps(worker(args.tree, args.state, args.now_ms, args.days, args.mode,
                                args.store, args.save_store)))
        return 0
    args = parse(argv)
    repo = Path(__file__).resolve().parent.parent
    now_ms = args.now_ms if args.now_ms is not None else time.time_ns() // 1_000_000

    def log(message):
        print(message, file=sys.stderr, flush=True)

    if args.index_copy:
        state = args.index_copy
    else:
        state = args.copy_to
        source = args.state_dir or live_state_dir(os.environ)
        log(f"backing up {source / 'index.sqlite'} into {state}")
        checkout_backup().copy_index(source, state)
        state.chmod(0o700)   # a store run takes the index lock here, which needs a private directory
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        log(f"now_ms {now_ms}, pinned to core {args.core}")
        result = bench(repo, args.commits, state, now_ms, args.days, args.runs, args.cold,
                       args.analyze, args.core, work, log, args.store, args.save_store)
    print(json.dumps(result, indent=1))
    if not result["accepted"]:
        over = [f"{'/'.join(v['names'])} ({v['commit'][:12]}) {s['step']} "
                f"({s['cursors']} > {CURSOR_CEILING} cursors): {s['sql']}"
                for v in result["versions"] for s in v["over_ceiling"]]
        log(f"not accepted: tables_identical {result['tables_identical']}, "
            f"failed sections {result['failed_sections']}"
            + (f", over_ceiling {over}" if over else "")
            + (f", reuse not shown by {[(r['kind'], r['reuse']['mode'], r['reuse']['reason']) for r in result['reuse_not_accepted']]}"
               if result["reuse_not_accepted"] else ""))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
