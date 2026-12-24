"""Walk local harness stores and resolve their sessions to registered projects."""

import json
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import time

from obs import decoder
from obs.collect import _attribution, _codex_relink
from obs.harness import stores
from obs.harness.index import IndexAdapter
from obs.decoder.index import IndexClient
from obs.environment import sample
from obs.evidence import followups
from obs.index import db
from obs.index import lock
from obs.work import join
from obs.outcomes import derive
from obs.work import names
from obs.work import registry
from obs.work import task_records
from obs.timing import tt_runs


CHECKOUT = Path(__file__).resolve().parents[3]


class ReplayInvalid(ValueError):
    """A --replay pair that fails validation, raised before the
    index opens."""


def replay_pairs(env, pairs, *, harnesses, discovered=None) -> list[tuple[Path, Path, str]]:
    """Check (archive dir, original root) pairs and return (archive dir resolved, the store
    root as store_roots spells it, harness): stored paths use that spelling, so replay must
    too. The archive is resolved so files.read_path is absolute and spelling-independent."""
    roots = [(root.resolve(), root, harness)
             for harness, harness_roots in stores.store_roots(
                 env, discovered=discovered, harnesses=harnesses).items()
             for root in harness_roots]
    checked = []
    for archive, original in pairs:
        archive = Path(archive)
        if not archive.is_dir():
            raise ReplayInvalid(f"archive directory {archive} is not a directory")
        target = Path(original).resolve()
        match = [(root, harness) for real, root, harness in roots if real == target]
        if not match:
            raise ReplayInvalid(f"{original} is not a transcript store root obs reads")
        real_archive = archive.resolve()
        for real, root, _ in roots:
            if real_archive.is_relative_to(real) or real.is_relative_to(real_archive):
                raise ReplayInvalid(f"archive directory {archive} overlaps store root {root}")
        if match[0][1] == "agy" and real_archive.name != "brain":
            raise ReplayInvalid(f"Antigravity archive directory {archive} must be named 'brain'")
        checked.append((real_archive, *match[0]))
    return checked


def _candidate_headers(env, discovered, files, vanished):
    sources = []
    for path, row in files.items():
        if row["state"] == "vanished":
            if os.path.lexists(path):
                raise decoder.DecoderError(f"Store source unavailable: {path}")
            vanished.add(path)
            continue
        sources.append({"path": str(path), "size": row["size"], "harness": row["harness"],
                        "identity": {"device": row["device"], "inode": row["inode"]}})
    if not sources:
        return {}
    headers = decoder.header(env, CHECKOUT, sources,
                             roots=[row for row in discovered if row["object"] == "root"], harnesses=stores.HARNESSES)
    peeked = {}
    for header in headers:
        path = Path(header["path"])
        if header["status"] == "vanished" and not os.path.lexists(path):
            vanished.add(path)
            continue
        if header["status"] != "ok":
            raise decoder.DecoderError(f"Store header failed for {path}: {header['error']}")
        cwd = header["header"]["cwd"]
        if cwd and not isinstance(cwd, str):
            raise decoder.DecoderError(f"Invalid project CWD for {path}: {cwd!r}")
        peeked[path] = cwd
    return peeked


def _location_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        try:
            return path.parent.resolve() == path.parent
        except (OSError, RuntimeError):
            return False
    except OSError:
        return False
    return False


def _replay_location(path, *, relocated):
    try:
        if path.is_file():
            return "live"
    except OSError:
        if not relocated:
            raise
        return "unavailable"
    return "missing" if relocated and _location_absent(path) else "unavailable"


def _replay(conn, archive, root, harness, full, now_ms, *, env=None, index_client=None, discovered=None, declarations) -> dict:
    """Read every transcript under `archive` as the file at its relative path under `root` and never marks a file missing; skips any file still on disk."""
    entry = {"archive": str(archive), "as": str(root), "harness": harness, "scanned": 0,
             "live": 0, "adopted": 0, "unchanged": 0, "reparsed": 0, "appended": 0,
             "rows": 0, "bytes": 0, "refused": []}
    files = stores.discovered_files(discovered)
    for physical in sorted(files):
        entry["scanned"] += 1
        logical = root / physical.relative_to(archive)
        owners = ()
        if harness == "codex":
            owners = conn.execute("""
                SELECT DISTINCT f.path FROM file_relocations r JOIN files f USING (file_id)
                WHERE r.old_path = ? AND f.harness = 'codex'
                AND NOT EXISTS (SELECT 1 FROM files WHERE path = r.old_path)
            """, (str(logical),)).fetchall()
        location = _replay_location(logical, relocated=bool(owners))
        if location == "live":
            entry["live"] += 1
            continue
        if len(owners) > 1:
            entry["refused"].append({"path": str(logical), "reason": "ambiguous_relocation"})
            continue
        current = logical
        if owners:
            current = Path(owners[0][0])
            destination = _replay_location(current, relocated=True) if location == "missing" else "unavailable"
            if destination == "live":
                entry["live"] += 1
                continue
            if destination != "missing":
                entry["refused"].append({"path": str(logical), "reason": "relocation_path_unavailable"})
                continue
        side_inputs = (decoder.logical_side_inputs(env or {}, CHECKOUT, logical, harness=harness, root=root)
                       if files[physical].get("side_inputs") is not None else None)
        stats = db.index_file(conn, harness, current, None,
                              now_ms, full=full, read_path=physical,
                              side_inputs=side_inputs, store_origin="replay",
                              adapter_factory=lambda source: IndexAdapter(
                                  index_client, {**source, "path": str(logical)},
                                  declaration=declarations[harness], harness=harness))
        if stats["replay"] in ("diverged", "unverified"):
            entry["refused"].append({"path": str(logical), "reason": stats["replay"]})
        else:
            entry[stats["replay"]] += 1
        entry["rows"] += stats["rows"]
        entry["bytes"] += stats["bytes"]
    return entry


def duplicate_threads(conn) -> int:
    """Count Codex thread ids held by more than one file row, present or missing."""
    return conn.execute("""
        SELECT COUNT(*) FROM (
          SELECT session_id FROM sessions WHERE harness = 'codex'
          GROUP BY session_id HAVING COUNT(DISTINCT file_id) > 1
        )
    """).fetchone()[0]


def overlaps(conn) -> int:
    """Count pairs of live sessions sharing at least one response."""
    return conn.execute("""
        WITH live_turns AS (
          SELECT t.* FROM turns t JOIN live_sessions s
            ON s.file_id = t.file_id AND s.session_id = t.session_id
        )
        SELECT COUNT(*) FROM (
          SELECT a.file_id, a.session_id, b.file_id, b.session_id
          FROM live_turns a JOIN live_turns b
            ON b.harness = a.harness AND b.response_id = a.response_id
           AND (a.file_id, a.session_id) < (b.file_id, b.session_id)
          GROUP BY a.file_id, a.session_id, b.file_id, b.session_id
        )
    """).fetchone()[0]


def _index_record(conn, env, now_ms, task_id, found, root, homes, failed_checkouts, prefix_failed,
                  counts, chosen_summaries):
    """Index the newest of one task's copies, unless held or unchanged. `homes` maps each
    copy's checkout to the directory its `tasks/` lives in."""
    checkout, updated_ms, summary = task_records.choose(found, root)
    chosen_summaries[task_id] = summary
    inputs = task_records.review_inputs(homes[checkout], task_id)
    copies_digest = task_records.copies_digest(task_id, found, homes, inputs)
    saved = conn.execute("SELECT updated_ms, checkout, copies, evidence_version "
                         "FROM task_records WHERE task_id = ?", (task_id,)).fetchone()
    if saved is not None and (saved[1] in failed_checkouts or prefix_failed):
        # The copy indexed last may still be the newest; compare again next run.
        # A failed prefix means the worktree listing cannot be trusted either, so
        # every saved record of that prefix is held, root-checked or not.
        counts["held"] += 1
        return
    if saved is not None and saved == (updated_ms, str(checkout), copies_digest,
                                       join.EVIDENCE_VERSION):
        counts["unchanged"] += 1
        return
    try:
        show = task_records.show(env, checkout, task_id)
        divergent = task_records.divergent(env, show, found, checkout, homes)
    except task_records.LISTING_ERRORS:
        # A required note segment can have vanished. Retain the last verdicts,
        # but lose their bindings until a complete reread, even on byte-identical repair.
        if saved is not None:
            conflicts = task_records.review_conflicts(homes[checkout], task_id, inputs)
            with db.transaction(conn):
                reviews = conn.execute("SELECT note_index, detail FROM task_events "
                                       "WHERE task_id = ? AND kind = 'review'", (task_id,)).fetchall()
                for index, raw in reviews:
                    detail = json.loads(raw)
                    key = detail["artifact"], detail["round"]
                    detail["revision"] = {"status": "conflict" if key in conflicts else "unknown"}
                    detail["review_evidence"] = dict(detail["revision"])
                    detail.pop("comparison", None)
                    conn.execute("UPDATE task_events SET detail = ? WHERE task_id = ? AND note_index = ?",
                                 (json.dumps(detail, sort_keys=True), task_id, index))
                conn.execute("UPDATE task_records SET copies = NULL WHERE task_id = ?", (task_id,))
        raise
    record, events, diagnostics = join.task_index_rows(show, now_ms, checkout, review_inputs=inputs)
    record["root_status"] = (record["status"] if checkout == root else
                             next((summary["status"] for path, _, summary in found if path == root), None))
    record["copies"] = copies_digest
    if divergent:
        record["divergent"] = json.dumps(divergent)
        diagnostics.append({"kind": "divergent_copies", "source": ", ".join(divergent)})
    db.replace_task(conn, record, events, followups.mentions(show["task"]))
    # Counted and reported once stored: a read that fails before this is retried.
    counts["divergent"] += bool(divergent)
    for diagnostic in diagnostics:
        print(f"tasks index diagnostic for {task_id}: "
              f"{diagnostic['kind']} ({diagnostic['source']})", file=sys.stderr)
    counts["reread"] += 1


def _index_tasks(conn, env, now_ms, checkouts, *, registered=None):
    """Index the newest copy of every task across registered roots and their worktrees.

    A detached or linked project's records live in one directory, read from its root;
    its worktrees are not listed, since each would list that same record.

    A worktree git listed but gone by the end of ingest (a merge cleaning up mid-run, or
    a prunable worktree git still lists) is read as if the listing had omitted it, and
    counted as `vanished`; a failed read from a worktree that is still there fails the run.
    """
    counts = {"listed": 0, "reread": 0, "unchanged": 0, "missing": 0, "failed": 0,
              "divergent": 0, "held": 0, "vanished": 0}
    roots = registry.registry(env)
    try:
        listed, warnings = task_records.listing(env)
        warned = task_records.warned_projects(warnings, roots)
        layouts = task_records.layouts(env)
        if omitted := sorted(set(roots) - set(layouts)):
            raise ValueError(f"tasks projects omits {', '.join(omitted)}")
    except task_records.LISTING_ERRORS as error:
        reason = getattr(error, "stderr", None) or str(error)
        print(f"tasks index failed: {reason.strip()}", file=sys.stderr)
        counts["failed"] = 1
        return counts
    if registered is not None:
        registered.update(layouts)
    homes = {roots[prefix]: layouts[prefix][0] for prefix in roots}
    failed_checkouts = {str(roots[prefix]) for prefix in warned}
    failed_prefixes = set(warned)
    for prefix, warning in warned.items():
        print(f"tasks index failed for {prefix}: {warning.strip()}", file=sys.stderr)
        counts["failed"] += 1
    copies = {}
    for summary in listed:
        try:
            if not isinstance(summary, dict):
                raise ValueError("task summary is not an object")
            task_id = summary["id"]
            if not isinstance(task_id, str):
                raise ValueError("task summary has no id")
            prefix, separator, _ = task_id.rpartition("-")
            if not separator or prefix not in roots:
                raise ValueError(f"unregistered task prefix for {task_id}")
            if prefix in warned:
                continue
            copies.setdefault(task_id, []).append(
                (roots[prefix], join.epoch_ms(summary["updated"]), summary))
        except task_records.LISTING_ERRORS as error:
            bad_id = summary.get("id", "<unknown>") if isinstance(summary, dict) else "<unknown>"
            print(f"tasks index failed for {bad_id}: "
                  f"{(getattr(error, 'stderr', None) or str(error)).strip()}", file=sys.stderr)
            counts["failed"] += 1
    vanished = set()
    for prefix, paths in checkouts.items():
        if prefix in warned:
            continue
        if paths is None:
            print(f"tasks index failed for {prefix}: git worktree list failed",
                  file=sys.stderr)
            counts["failed"] += 1
            failed_prefixes.add(prefix)
            continue
        if prefix in roots and layouts[prefix][1] in task_records.ONE_COPY:
            continue
        for checkout in paths:
            if prefix not in roots or checkout == roots[prefix]:
                continue
            homes[checkout] = checkout
            try:
                worktree_listed, worktree_warnings = task_records.listing(env, checkout)
                task_records.warned_projects(worktree_warnings, {})
                for summary in worktree_listed:
                    if not isinstance(summary, dict) or not isinstance(summary.get("id"), str):
                        raise ValueError("task summary is not an object")
                    if summary["id"].rpartition("-")[0] == prefix:
                        copies.setdefault(summary["id"], []).append(
                            (checkout, join.epoch_ms(summary["updated"]), summary))
            except task_records.LISTING_ERRORS as error:
                if task_records.removed(checkout):
                    vanished.add(checkout)
                    continue
                print(f"tasks index failed for {checkout}: "
                      f"{(getattr(error, 'stderr', None) or str(error)).strip()}", file=sys.stderr)
                counts["failed"] += 1
                failed_checkouts.add(str(checkout))
    counts["listed"] = len(listed) + sum(
        1 for found in copies.values() if all(checkout not in roots.values()
                                              for checkout, _, _ in found))
    chosen_summaries = {}

    def read(task_id):
        """Index a task from the copies whose worktree is still there; a failed read's
        error, or None. A copy found gone drops out and the task is read again."""
        prefix = task_id.rpartition("-")[0]
        while live := [copy for copy in copies[task_id] if copy[0] not in vanished]:
            try:
                _index_record(conn, env, now_ms, task_id, live, roots[prefix], homes, failed_checkouts,
                              prefix in failed_prefixes, counts, chosen_summaries)
            except task_records.LISTING_ERRORS as error:
                gone = {checkout for checkout, _, _ in live
                        if checkout != roots[prefix] and task_records.removed(checkout)}
                if not gone:
                    return error
                vanished.update(gone)
                continue
            return None
        return None

    errors = {task_id: error for task_id in copies if (error := read(task_id)) is not None}
    # Gone by now, though no read noticed: the next run's listing would omit it.
    vanished |= {checkout for found in copies.values() for checkout, _, _ in found
                 if checkout not in roots.values() and task_records.removed(checkout)}
    for task_id, error in errors.items():
        if any(checkout in vanished for checkout, _, _ in copies[task_id]):
            # A removal still deleting when the read failed (.git last) has finished.
            error = read(task_id)
        if error is not None:
            print(f"tasks index failed for {task_id}: "
                  f"{(getattr(error, 'stderr', None) or str(error)).strip()}", file=sys.stderr)
            counts["failed"] += 1
    for checkout in sorted(vanished):
        print(f"tasks index: {checkout} listed by git but gone; read as unlisted",
              file=sys.stderr)
    counts["vanished"] = len(vanished)
    present = {task_id for task_id, found in copies.items()
               if any(checkout not in vanished for checkout, _, _ in found)}
    chosen_summaries = {task_id: summary for task_id, summary in chosen_summaries.items()
                        if task_id in present}
    child_counts = dict.fromkeys(chosen_summaries, 0)
    for summary in chosen_summaries.values():
        if summary.get("parent") in child_counts:
            child_counts[summary["parent"]] += 1
    conn.executemany("UPDATE task_records SET child_count = ? WHERE task_id = ?",
                     ((count, task_id) for task_id, count in child_counts.items()))
    if counts["failed"]:
        for task_id, project, checkout in conn.execute(
                "SELECT task_id, project, checkout FROM task_records").fetchall():
            if task_id in present:
                continue
            root = str(roots[project]) if project in roots else None
            if checkout in failed_checkouts or (project in failed_prefixes and checkout != root):
                counts["held"] += 1
        counts["missing"] = conn.execute(
            "SELECT COUNT(*) FROM task_records WHERE missing_since_ms IS NOT NULL").fetchone()[0]
    else:
        counts["missing"] = db.mark_tasks_missing(conn, present, now_ms)
    return counts


def _environment(state_dir, env, conn, now_ms, full) -> dict:
    """The host sample, after task evidence is committed so it sees this run's declarations,
    then the ledger loaded into the index. Each reports its own status; neither fails the run."""
    step = sample.index_step(state_dir, env, conn, now_ms)
    if step["status"] != "sampled":
        print(f"obs index: environment {step['status']}: {step['reason']}", file=sys.stderr)
    try:
        step["load"] = sample.load(conn, state_dir, full=full)
    except sample.LOAD_FAILURES as error:
        step["load"] = {"status": "error", "reason": sample.reason(error)}
        print(f"obs index: environment load error: {step['load']['reason']}", file=sys.stderr)
    return step


def run(state_dir, env, harnesses, project, full, now_ms, clock=None, replay=None, *,
        index_client=None, discovered=None, declarations) -> dict:
    if (index_client is None) != (discovered is None):
        raise ValueError("Supply both index_client and discovered")
    owns_client = index_client is None
    if discovered is None:
        if harnesses:
            discovered = stores.discover(env, CHECKOUT, harnesses=harnesses)
        else:
            discovered = []
    pairs = None
    if replay:
        if project is not None:
            raise ReplayInvalid("--replay excludes --project")
        pairs = replay_pairs(env, replay, harnesses=harnesses, discovered=discovered)
        harnesses = sorted({harness for _, _, harness in pairs})
    if owns_client and harnesses:
        roots = [{key: row[key] for key in ("harness", "path")}
                 for row in discovered if row["object"] == "root"]
        index_client = IndexClient(env, CHECKOUT, decoder.pinned_revision(CHECKOUT), roots=roots, harnesses=stores.HARNESSES)
    with ExitStack() as owned:
        if owns_client and index_client is not None:
            owned.enter_context(index_client)
        return _run(state_dir, env, harnesses, project, full, now_ms, clock, pairs,
                    index_client=index_client, discovered=discovered, declarations=declarations,
                    close_client=owned.close)


def _run(state_dir, env, harnesses, project, full, now_ms, clock, pairs, *,
         index_client, discovered, declarations, close_client):
    clock = clock or (lambda: time.time_ns() // 1_000_000)
    tt_runs.source_path(env)
    with lock.hold(state_dir):
        conn = db.open_index(Path(state_dir))
        try:
            with db.transaction(conn):
                _attribution.invalidate(conn)
                db.begin_run(conn, now_ms)
            roots = registry.registry(env)
            checkouts = stores.worktrees(roots)
            stats = names.Stats()
            report = {"files": {}, "names": {"status": "ok"}}
            try:
                candidate_files = (stores.discovered_files([
                    row for row in discovered if row["harness"] in harnesses]) if not pairs else {})
                found = ({} if pairs else {harness: sorted(path for path, row in candidate_files.items()
                         if row["harness"] == harness) for harness in harnesses})
                selected = found
                # Paths gone since discovery: not present, so mark_missing marks them.
                vanished = {path for path, row in candidate_files.items()
                            if row["state"] == "vanished" and not os.path.lexists(path)}
                if project:
                    # The one pre-parse lookup a partial run makes.
                    peeked = _candidate_headers(env, discovered, candidate_files, vanished)
                    chosen = names.places(conn, {c for c in peeked.values() if c}, env, stats)
                    selected = {harness: [path for path in paths if path in peeked
                                          and chosen.resolve(peeked[path])[0] == project]
                                for harness, paths in found.items()}
                relinks = _codex_relink.candidates(
                    conn, env, CHECKOUT, discovered, found.get("codex", ()), selected.get("codex", ()))
                if pairs:
                    report["replay"] = []
                    for archive, root, harness in pairs:
                        archive_files = stores.discover(env, CHECKOUT, roots=[
                            {"harness": harness, "path": str(archive)}], harnesses=(harness,))
                        report["replay"].append(_replay(conn, archive, root, harness, full, now_ms,
                                                       env=env, index_client=index_client,
                                                       discovered=archive_files, declarations=declarations))
                for harness in ([] if pairs else harnesses):
                    counts = {
                        "indexed": 0, "unchanged": 0, "bytes": 0, "rows": 0,
                        "partial_tails": 0, "malformed": 0, "restarted": 0,
                        "missing_usage": 0, "unowned_injections": 0,
                        "prefix_changed": 0, "unstable": 0,
                    }
                    counts["mirrors_skipped"] = sum(row["object"] == "file" and row["harness"] == harness
                                                   and row.get("copy") is not None for row in discovered)
                    counts["side_input_redecodes"] = 0
                    for path in selected[harness]:
                        if path in vanished:
                            continue
                        try:
                            options = {
                                "full": full, "side_inputs": candidate_files[path].get("side_inputs"),
                                "store_origin": stores.store_origin(env, harness),
                                "adapter_factory": lambda source, h=harness: IndexAdapter(
                                    index_client, source, declaration=declarations[h], harness=h),
                            }
                            try:
                                file_stats = db.index_file(
                                    conn, harness, path, None, now_ms, relink_from=relinks.get(path), **options)
                            except db.RelinkUnproven:
                                file_stats = db.index_file(conn, harness, path, None, now_ms, **options)
                        except FileNotFoundError:
                            # Only the transcript itself going is a vanish; any other
                            # missing file is an error.
                            if os.path.lexists(path):
                                raise
                            vanished.add(path)
                            continue
                        counts["unchanged" if file_stats["unchanged"] else "indexed"] += 1
                        counts["prefix_changed"] += int(file_stats["prefix_changed"])
                        counts["unstable"] += int(file_stats["unstable"])
                        counts["side_input_redecodes"] += int(file_stats["side_input_redecoded"])
                        counts["bytes"] += file_stats["bytes"]
                        counts["rows"] += file_stats["rows"]
                        counts["partial_tails"] += int(file_stats["partial_tail"])
                        counts["malformed"] += file_stats["malformed"]
                        counts["restarted"] += int(file_stats["restarted"])
                        counts["unowned_injections"] += file_stats["unowned_injections"]
                        if harness == "codex":
                            usage = conn.execute(
                                "SELECT usage_source FROM files WHERE path = ?", (str(path),)
                            ).fetchone()[0]
                            counts["missing_usage"] += usage == "none"
                    present = {str(path) for path in found[harness] if path not in vanished}
                    counts["vanished"] = len(found[harness]) - len(present)
                    counts["missing"] = db.mark_missing(conn, harness, present, now_ms)
                    if harness == "codex":
                        counts["duplicate_threads"] = duplicate_threads(conn)
                    if harness == "pi":
                        counts["unresolved_response_origins"] = conn.execute(
                            "SELECT COALESCE(SUM(seen - present), 0) FROM field_presence "
                            "WHERE harness = ? AND record_kind = 'applied:fork_origin' "
                            "AND field = 'input:verified'", (harness,)).fetchone()[0]
                        counts["conflicting_response_ids"] = conn.execute("""
                            SELECT COUNT(*) FROM (
                              SELECT response_id FROM turns WHERE harness = 'pi'
                              GROUP BY response_id
                              HAVING COUNT(DISTINCT json_array(
                                at_ms, model, effort, context_tokens, cached_tokens,
                                uncached_tokens, output_tokens)) > 1
                            )
                        """).fetchone()[0]
                    counts["history_without_skills"] = conn.execute(
                        "SELECT COUNT(*) FROM files WHERE harness = ? AND missing_since_ms IS NOT NULL "
                        "AND indexed_schema < ?", (harness, db.SKILL_SCHEMA)).fetchone()[0]
                    counts.update(db.effort_coverage(conn, harness))
                    counts["history_without_coverage"] = db.coverage_history(conn, harness)
                    counts.update(db.run_coverage(conn, harness))
                    counts.update(db.command_coverage(conn, harness))
                    counts.update(db.injection_coverage(conn, harness))
                    counts.update(db.turn_end_coverage(conn, harness))
                    counts.update(db.truncation_coverage(conn, harness))
                    counts["skill_calls_total"] = conn.execute(
                        "SELECT COUNT(*) FROM skill_calls WHERE harness = ?", (harness,)).fetchone()[0]
                    counts["role_unknown"] = conn.execute(
                        "SELECT COUNT(*) FROM sessions WHERE harness = ? AND subagent IS NULL", (harness,)).fetchone()[0]
                    if declarations[harness].get("origin_kinds") is None:
                        counts["nonhuman_user_events"] = None
                    else:
                        nonhuman = {}
                        for (encoded,) in conn.execute(
                                "SELECT json_extract(parser_state, '$.consumer.nonhuman_user_events') "
                                "FROM files WHERE harness = ? AND parser_state IS NOT NULL", (harness,)):
                            if encoded:
                                for origin, count in json.loads(encoded).items():
                                    nonhuman[origin] = nonhuman.get(origin, 0) + count
                        counts["nonhuman_user_events"] = nonhuman
                    report["files"][harness] = counts
                layouts = {}
                report["tasks"] = _index_tasks(conn, env, now_ms, checkouts, registered=layouts)
                report['tt'] = tt_runs.ingest(conn, env, now_ms, full=full)
                selected = harnesses[0] if len(harnesses) == 1 else None
                report['tt'].update(tt_runs.root_coverage(conn, project, selected))
                if report["tasks"]["failed"]:
                    report["names"] = {"status": "error", "source": "tasks",
                                       "error": "tasks unavailable; retry after task sources recover"}
                    report["outcomes"] = {"skipped": "tasks unavailable"}
                else:
                    def canonical(ids):
                        # One prefix batch before any name mutations; the loader reads the ledger once.
                        names.lookup(conn, names.stale(conn, set(roots)) | {names.prefix(item) for item in ids},
                                     env, stats)
                        return names.canonical_ids(conn, ids, env, stats)

                    with db.transaction(conn):
                        judgments = followups.load_judgments(state_dir, canonical)
                        report["names"].update(names.canonicalize(conn, set(roots), env, stats))
                        report["superseded"] = db.supersede_sessions(conn)
                        report["names"]["sessions_placed"] = names.place_sessions(conn, env, stats)
                        report["outcomes"] = derive.derive(
                            conn, lambda paths: names.places(conn, paths, env, stats), now_ms, judgments)
            except names.NamesError as error:
                report["names"] = {"status": "error", "error": str(error)}
                report["outcomes"] = {"skipped": "names unavailable"}
                report.pop("superseded", None)
            report["names"].update(stats.as_dict())
            report["environment"] = _environment(state_dir, env, conn, clock(), full)
            report["overlapping_live_sessions"] = overlaps(conn)
            sessions = {"resolved": 0, "unresolved": 0}
            for resolved, count in conn.execute(
                    "SELECT project IS NOT NULL, COUNT(*) FROM sessions GROUP BY 1"):
                sessions["resolved" if resolved else "unresolved"] = count
            report["sessions"] = sessions
            report["skills"] = {"coverage": {h: "native" if declarations[h]["features"]["native_skill_events"] else "inferred" for h in harnesses}}
            complete = (set(harnesses) == set(stores.HARNESSES) and project is None and not pairs
                        and report["names"]["status"] == "ok")
            readings = None
            if complete and not report["tasks"]["held"]:
                sources = stores.store_roots(env, discovered=discovered, harnesses=("claude-code",))
                readings = _attribution.prepare(conn, roots, layouts, checkouts, sources["claude-code"], now_ms)
            # Verify owned decoder shutdown under the writer lock before publishing success.
            close_client()
            _finish(conn, readings, now_ms, clock(), complete)
            return report
        finally:
            conn.close()


def _finish(conn, readings, started, finished, complete):
    with db.transaction(conn):
        if readings is not None:
            _attribution.publish(conn, readings)
        db.finish_run(conn, started, finished, complete)
