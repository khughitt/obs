"""Live tree measurement: which files changed recently, what each file contributed, and the exact
trailing-window sum of every session tree at the measurement clock.

Each file owns its own contributions (`responses`), so a file that is truncated or replaced is
rebuilt from its reread alone and no global seen-set exists. Deduplication across the files of a
tree, and expiry at the evaluation time `t` (`t - window < at_ms <= t`), both happen in
`tree_sums`, for every known contribution whether or not its file was read this cycle. Unread
bytes can only add responses, so each value is a lower bound at `t`.
"""

import os
from collections.abc import Iterable
from pathlib import Path

from obs.harness import stores
from obs.index import db
from obs.spend._trees import parent_map, resolve_root
from obs.spend.credits import codex_home
from obs.spend.readers import MB, Increment

HOUR_MS = 3_600_000
# The fields of a file's entry in `spend-state.json` `files`: `update_file`'s, and those
# `cycle_measure` sets after each read. `parse_error` is optional (a state written before it
# existed has none): a missing one reads as None.
FILE_FIELDS = ("device", "inode", "size", "offset", "reader_state", "observed_at", "eof_at",
               "starve_streak", "starve_reason", "oversized", "responses", "sessions", "harness",
               "codex_home")


def discovered_rows(env, since_ms: int) -> list[dict]:
    """Discover recent sources once for both live readers and the cycle's file list."""
    return stores.discover(env, stores.CHECKOUT, harnesses=("claude-code", "codex"), since_ms=since_ms)


def discover(env, now_ms: int, window_hours: int, *, discovered: list[dict]) -> list[tuple[str, Path, str | None]]:
    """Project the producer's time-filtered discovery onto the live measurement population."""
    return [(row["harness"], path, codex_home(path) if row["harness"] == "codex" else None)
            for path, row in sorted(stores.discovered_files(discovered).items()) if row["state"] == "listed"]


def _progressed(increment: Increment, offset: int) -> bool:
    """The read moved the file forward, or confirmed there was nothing new."""
    return increment.at_eof or increment.end_offset != offset or bool(increment.responses)


def update_file(entry: dict | None, path: Path, increment: Increment, now_ms: int, *,
                info: os.stat_result | None = None) -> dict:
    """The file's state after `increment`. `entry=None` starts the file over: a new file, or the
    caller's reread from 0 after an identity change, a shrink or a reader restart, whose
    `responses` come from that reread alone. Otherwise a response id already held is replaced
    (an update, not a duplicate) and new ids are appended. `info` is the stat taken before the
    read; without it the path is stat'ed now. `parse_error` is set by a read that reports one,
    cleared by a read that progresses, and kept by a read that does neither."""
    info = path.stat() if info is None else info
    old = entry or {"offset": 0, "observed_at": None, "eof_at": None, "starve_streak": 0,
                    "starve_reason": None, "oversized": False, "responses": [], "sessions": []}
    progressed = _progressed(increment, old["offset"])
    responses = {item[0]: list(item) for item in old["responses"]}
    for item in increment.responses:
        responses[item[0]] = list(item)
    return {**old, "device": info.st_dev, "inode": info.st_ino, "size": info.st_size,
            "offset": increment.end_offset, "reader_state": increment.state,
            "observed_at": now_ms if progressed else old["observed_at"],
            "eof_at": now_ms if increment.at_eof else old["eof_at"],
            **({"starve_streak": 0, "starve_reason": None} if progressed else _starve(old, increment)),
            "oversized": increment.oversized or (old["oversized"] and not progressed),
            "responses": list(responses.values()),
            # A reader lists every session its state knows; skipped and cancelled reads list none.
            "sessions": ([list(pair) for pair in increment.sessions] if increment.sessions
                         else old["sessions"]),
            "parse_error": _parse_error(old, increment, progressed)}


def _parse_error(entry: dict, increment: Increment, progressed: bool) -> str | None:
    """The increment's error when it has one; none after a read that progressed; else the
    entry's (a skipped or cancelled read)."""
    if increment.parse_error is not None:
        return increment.parse_error
    return None if progressed else entry.get("parse_error")


def _starve(entry: dict, increment: Increment) -> dict:
    """The starvation streak after a read that made no progress. A read the decoder cancelled
    at its deadline, or one that even the cycle's whole read allowance could not admit
    (`over_budget`), counts; a read skipped because earlier reads used the budget does not,
    and leaves the streak as it was. The reason is the latest counted read's."""
    reason = ("cancelled" if increment.cancelled else "over_budget" if increment.over_budget
              else None)
    if reason is None:
        return {"starve_streak": entry["starve_streak"], "starve_reason": entry["starve_reason"]}
    return {"starve_streak": entry["starve_streak"] + 1, "starve_reason": reason}


def _attempt(entry: dict, increment: Increment) -> dict:
    """A reread from 0 that made no progress: the old contributions stay until one does. A
    parse error at offset 0 is recorded."""
    return {**entry, **_starve(entry, increment),
            "oversized": entry["oversized"] or increment.oversized,
            "parse_error": _parse_error(entry, increment, False)}


def _reset(entry: dict, info: os.stat_result) -> bool:
    """A different file at the path, or one shorter than where reading stopped."""
    scanned = (entry["reader_state"].get("scan") or {}).get("scanned_to", 0)
    return ((entry["device"], entry["inode"]) != (info.st_dev, info.st_ino)
            or info.st_size < entry["offset"] or info.st_size < scanned
            or entry["offset"] > 0 and "decoder" not in entry["reader_state"])


def _file_root(entry: dict, roots: dict) -> tuple[str, str, bool] | None:
    """`(root key, root session, resolved)` from the file's own (first) session; None before the
    file has named one."""
    if not entry["sessions"]:
        return None
    root, resolved = roots[f"{entry['harness']}:{entry['sessions'][0][0]}"]
    return f"{entry['harness']}:{root}", root, resolved


def _is_root_file(entry: dict, root: str) -> bool:
    """Whether `entry`'s own (first) session is the tree's `root` session."""
    return entry["sessions"][0][0] == root


def tree_sums(files: dict[str, dict], roots: dict[str, tuple[str, bool]], now_ms: int,
              window_hours: int, info_hours: int, stale_ms: int) -> dict[str, dict]:
    """Per root key, the exact trailing-window sums at `now_ms` over every file of the tree.

    Each `(harness, response_id)` counts once across all files and trees, as `turns_unique`
    does: in the tree of its owning file, the holder first seen by the producer (smallest
    `first_seen_ms`, then smallest path), with the time and tokens of that owner's own copy, as
    `turns_unique` takes one file's row. A file that has named no session owns nothing, so a
    copy there never hides one a tree can count. When the owner loses the id, the next holder
    in that order owns it. `complete` holds only when every file reached EOF at `now_ms`; `observed_at`
    is the oldest file observation (None while a file was never read) and `stale` says it is
    older than `stale_ms`. Both are diagnostics that never change `value`."""
    window_from = now_ms - window_hours * HOUR_MS
    info_from = now_ms - info_hours * HOUR_MS
    hour_from = now_ms - HOUR_MS
    trees: dict[str, list[tuple[str, dict]]] = {}
    for path, entry in sorted(files.items()):
        owner = _file_root(entry, roots)
        if owner is not None:
            trees.setdefault(owner[0], []).append((path, entry))
    owners: dict[tuple[str, str], tuple] = {}
    for key, members in trees.items():
        root = key[len(members[0][1]["harness"]) + 1:]
        for path, entry in members:
            owner_rank = (entry["first_seen_ms"], path)
            is_root = _is_root_file(entry, root)
            for response_id, at_ms, tokens, context in entry["responses"]:
                response = (entry["harness"], response_id)
                if response not in owners or owner_rank < owners[response][0]:
                    owners[response] = (owner_rank, key, (at_ms, tokens, context), is_root)
    owned: dict[str, list[tuple]] = {key: [] for key in trees}
    for _, key, item, is_root in owners.values():
        owned[key].append((*item, is_root))
    out = {}
    for key, members in trees.items():
        harness = members[0][1]["harness"]
        root = key[len(harness) + 1:]
        counted = [item for item in owned[key] if window_from < item[0] <= now_ms]
        controller = [item for item in counted if item[3]]
        latest = max(controller, default=None, key=lambda item: (item[0], item[2]))
        sessions = {session for _, entry in members for session, _ in entry["sessions"]
                    if roots[f"{harness}:{session}"][0] == root}
        observed = [entry["observed_at"] for _, entry in members]
        observed_at = None if None in observed else min(observed)
        root_files = [entry for _, entry in members if _is_root_file(entry, root)]
        homes = sorted({entry["codex_home"] for _, entry in members if entry["codex_home"]})
        home = (root_files[0]["codex_home"] if root_files and root_files[0]["codex_home"]
                else homes[0] if homes else None)
        out[key] = {
            "root": key, "harness": harness, "root_session": root,
            "root_resolved": all(_file_root(entry, roots)[2] for _, entry in members),
            "value": sum(item[1] for item in counted),
            "value_info": sum(item[1] for item in counted if item[0] > info_from),
            "window_hours": window_hours, "info_window_hours": info_hours,
            "measured_at": now_ms, "observed_at": observed_at,
            "stale": observed_at is None or now_ms - observed_at > stale_ms,
            "complete": all(entry["eof_at"] == now_ms for _, entry in members),
            "children": len(sessions - {root}),
            "last_context_tokens": 0 if latest is None else latest[2],
            "responses_last_hour": sum(1 for item in controller if item[0] > hour_from),
            "codex_home": home}
    return out


def resolve_roots(files: dict, conn, cached: dict,
                  unresolved: Iterable[tuple[str, str]] = ()) -> dict[str, tuple[str, bool]]:
    """`"<harness>:<session>" -> (root session, resolved)` for every session the files name and
    every `(harness, session)` pair in `unresolved` (the root sessions of open episodes whose
    root was not resolved, which may be in no file).

    A session's parent is the non-null one any live `sessions` pair or the index
    (`parent_map`) gives it, so a null parent in one file never makes a worker a root. The
    index is read whenever a session is not cached (dormant ancestors resolve through it); a
    resolved root is cached and reused without the index while it holds. A cached root is
    dropped and resolved again when a live pair, or an index read this call, shows the cached
    root has a parent; an unresolved chain is retried next call. Cached sessions neither a
    file nor `unresolved` names any more are dropped."""
    live: dict[tuple[str, str], str | None] = {}
    for entry in files.values():
        for session, parent in entry["sessions"]:
            key = (entry["harness"], session)
            if live.get(key) is None:
                live[key] = parent
    wanted = set(live) | {tuple(pair) for pair in unresolved}

    def stale(name, parents):
        harness, session = name.split(":", 1)
        return (harness, session) not in wanted or parents.get((harness, cached[name][0])) is not None

    for name in [name for name in cached if stale(name, live)]:
        del cached[name]
    pending = sorted(key for key in wanted if f"{key[0]}:{key[1]}" not in cached)
    out = {name: tuple(root) for name, root in cached.items()}
    if pending:
        parents = parent_map(conn)
        for key, parent in live.items():
            if parents.get(key) is None:
                parents[key] = parent
        for name in [name for name in cached if stale(name, parents)]:
            del cached[name]
            pending.append(tuple(name.split(":", 1)))
        for harness, session in pending:
            name = f"{harness}:{session}"
            root, resolved = resolve_root(parents, harness, session)
            out[name] = (root, resolved)
            if resolved:
                cached[name] = [root, True]
    return out


class _Index:
    """The read-only index, opened on first use."""

    def __init__(self, state_dir: Path):
        self.state_dir, self.conn = state_dir, None

    def execute(self, *args):
        if self.conn is None:
            self.conn = db.open_index_readonly(self.state_dir)
        return self.conn.execute(*args)

    def close(self):
        if self.conn is not None:
            self.conn.close()


def _read(harness, path, info, offset, state, deadline, readers, cfg, est_rates,
          allowance) -> Increment:
    """`allowance` is what the cycle left for reads when its first read began: the most any
    one read could have had this cycle."""
    reserve = cfg["publish_reserve_seconds"]
    if harness == "codex":
        return readers["codex"](path, offset, state, deadline, cfg["slice_bytes"], reserve,
                                est_rates["codex"], cfg["admit_factor"], cfg["cycle_seconds"],
                                allowance=allowance, info=info)
    if harness != "claude-code":
        raise ValueError(f"no live reader for harness {harness}")
    est_seconds = max(0, info.st_size - offset) / MB * est_rates["claude-code"]
    if est_seconds > cfg["cycle_seconds"] - reserve:
        # No cycle could admit this read: the reported coverage gap, never a silent skip.
        return Increment(state=state, end_offset=offset, oversized=True)
    if est_seconds > allowance:
        # Even as this cycle's first read it would not fit what discovery left: it counts
        # toward starvation, so a file no cycle reads is listed and alerted, never silent.
        return Increment(state=state, end_offset=offset, over_budget=True)
    source = {"path": str(path), "size": info.st_size,
              "identity": {"device": info.st_dev, "inode": info.st_ino}}
    return readers["claude-code"](path, source, state, deadline, reserve, est_seconds)


def _measure_file(harness, path, info, entry, deadline, readers, cfg, est_rates, now_ms, allowance):
    """Read one file and return its new entry and the increment that produced it."""
    fresh = entry is None or _reset(entry, info)
    offset, state = (0, {}) if fresh else (entry["offset"], entry["reader_state"])
    increment = _read(harness, path, info, offset, state, deadline, readers, cfg, est_rates, allowance)
    if increment.restart and not increment.state:
        # Read a replaced file from scratch. Its new contents may still need one usage replay.
        fresh = True
        increment = _read(harness, path, info, 0, {}, deadline, readers, cfg, est_rates, allowance)
    if increment.restart and increment.state:
        fresh = True
        increment = _read(harness, path, info, 0, increment.state, deadline, readers, cfg, est_rates,
                          allowance)
    if increment.restart:
        raise ValueError(f"{path}: repeated reader restart")
    if fresh and entry is not None and not _progressed(increment, 0):
        return _attempt(entry, increment), increment
    return update_file(None if fresh else entry, path, increment, now_ms, info=info), increment


def _retain_listed_files(files, first_seen, listed):
    """Carry a native Codex entry stored under a relative override to its discovered path."""
    for key in sorted(files.keys() - listed.keys()):
        prior = files.pop(key)
        seen = first_seen.pop(key, prior.get("first_seen_ms"))
        if os.path.isabs(key) or prior["harness"] != "codex":
            continue
        path = Path(key).absolute()
        target = str(path)
        if target not in listed or listed[target][0] != "codex":
            continue
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        identity = (info.st_dev, info.st_ino)
        if (prior["device"], prior["inode"]) != identity:
            continue

        # Prefer the absolute checkpoint when both spellings describe the current file.
        current = files.get(target)
        if current is None:
            files[target] = prior
        elif current["harness"] != "codex" or (current["device"], current["inode"]) != identity:
            files[target] = prior
            first_seen.pop(target, None)
        elif "first_seen_ms" in current:
            first_seen.setdefault(target, current["first_seen_ms"])
        if seen is not None:
            first_seen[target] = min(first_seen.get(target, seen), seen)


def cycle_measure(env, state: dict, now_ms: int, cfg: dict, deadline, readers, est_rates: dict, *,
                  index_dir: Path, discovered: list[dict],
                  unresolved: Iterable[tuple[str, str]] = ()) -> tuple[dict, dict, set, dict]:
    """One measurement: discovery; reads, oldest observation first, while the deadline leaves more
    than the publish reserve; roots; then sums at `now_ms`. Mutates `state` (`files`, the root
    cache `roots`, `first_seen` per listed path, and the new Codex rate samples appended under
    `samples[codex_home]`).

    `readers` maps `"codex"` to a `CodexReader.read`-shaped callable and `"claude-code"` to a
    `ClaudeReader.read`-shaped one; `est_rates` gives seconds per MiB for each. `index_dir` is
    the obs state directory holding the index, opened read-only only when a root needs it.
    `discovered` is the cycle's time-filtered discovery. `unresolved` holds
    the `(harness, root session)` pairs of open episodes whose root was not resolved: they are
    resolved with the files' sessions, so the root map returned names them too.

    A file is listed in `files_starved` when no cycle could admit its next record
    (`record_too_large`), or after `starve_cycles` reads without progress that were cancelled
    (`cancelled`) or that the cycle's whole read allowance could not admit (`over_budget`).
    A Codex file is listed in `files_malformed` while its reader state counts `rate_limits`
    lines it skipped (`rate_malformed`): only their credit samples are lost, so the tree's
    sum and completeness are untouched. A file whose persisted entry holds a `parse_error` is
    listed in `files_unparsed`: it has not reached EOF, so its tree is incomplete.
    A file that has named no session belongs to no tree yet; while one is unfinished or
    unparsed, every tree of its harness is incomplete, so none of them closes an episode; the
    harnesses so held are returned with the sums and coverage, so an episode whose tree was not
    measured cannot close either. Returns `(sums, coverage, held, roots)`, `roots` being
    `resolve_roots`'s map."""
    reserve = cfg["publish_reserve_seconds"]
    files = state.setdefault("files", {})
    listed = {str(path): (harness, path, home)
              for harness, path, home in discover(env, now_ms, cfg["window_hours"], discovered=discovered)}
    # When the producer first saw each file: it decides which holder owns a shared response.
    first_seen = state.setdefault("first_seen", {})
    _retain_listed_files(files, first_seen, listed)
    for key in [key for key in first_seen if key not in listed]:
        del first_seen[key]
    for key in listed:
        first_seen.setdefault(key, files[key].get("first_seen_ms", now_ms) if key in files else now_ms)
        if key in files:
            files[key]["first_seen_ms"] = first_seen[key]

    def age(key):
        observed = files[key]["observed_at"] if key in files else None
        return (-1 if observed is None else observed, key)

    samples = state.setdefault("samples", {})
    allowance = deadline.remaining() - reserve
    for key in sorted(listed, key=age):
        if deadline.remaining() <= reserve:
            break
        harness, path, home = listed[key]
        try:
            info = path.stat()
        except FileNotFoundError:
            continue  # gone since discovery; the next discovery drops it
        files[key], increment = _measure_file(harness, path, info, files.get(key), deadline,
                                              readers, cfg, est_rates, now_ms, allowance)
        files[key].update(harness=harness, codex_home=home, first_seen_ms=first_seen[key])
        if home is not None and increment.rate_samples:
            samples.setdefault(home, []).extend(increment.rate_samples)
    keep_from = now_ms - (cfg["window_hours"] + 1) * HOUR_MS
    for entry in files.values():
        entry["responses"] = [item for item in entry["responses"] if item[1] > keep_from]

    index = _Index(index_dir)
    try:
        roots = resolve_roots(files, index, state.setdefault("roots", {}), unresolved)
    finally:
        index.close()
    sums = tree_sums(files, roots, now_ms, cfg["window_hours"], cfg["info_window_hours"],
                     cfg["stale_ms"])

    starved = []
    for key in sorted(listed):
        entry = files.get(key)
        if entry is None:
            continue
        reason = ("record_too_large" if entry["oversized"]
                  else entry["starve_reason"] if entry["starve_streak"] >= cfg["starve_cycles"]
                  else None)
        if reason is not None:
            owner = _file_root(entry, roots)
            starved.append({"path": key, "reason": reason, "root": None if owner is None else owner[0]})
            if owner is not None:
                sums[owner[0]]["complete"] = False
    malformed = []
    for key in sorted(listed):
        entry = files.get(key)
        lines = 0 if entry is None else (entry["reader_state"] or {}).get("rate_malformed", 0)
        if lines:
            owner = _file_root(entry, roots)
            malformed.append({"path": key, "root": None if owner is None else owner[0],
                              "codex_home": entry["codex_home"], "lines": lines})
    unparsed = []
    for key in sorted(listed):
        entry = files.get(key)
        error = None if entry is None else entry.get("parse_error")
        if error is not None:
            owner = _file_root(entry, roots)
            unparsed.append({"path": key, "root": None if owner is None else owner[0],
                             "codex_home": entry["codex_home"], "error": error})
            # Restates the eof_at != now_ms rule here and in held, independent of that invariant.
            if owner is not None:
                sums[owner[0]]["complete"] = False
    held = {listed[key][0] for key in listed
            if key not in files or (not files[key]["sessions"]
                                    and (files[key]["eof_at"] != now_ms
                                         or files[key].get("parse_error") is not None))}
    for tree in sums.values():
        if tree["harness"] in held:
            tree["complete"] = False
    coverage = {"files_seen": len(listed),
                "files_unfinished": sum(1 for key in listed
                                        if key not in files or files[key]["eof_at"] != now_ms),
                "files_starved": starved,
                "files_malformed": malformed,
                "files_unparsed": unparsed,
                "trees_unfinished": sorted(key for key, tree in sums.items() if not tree["complete"])}
    return sums, coverage, held, roots
