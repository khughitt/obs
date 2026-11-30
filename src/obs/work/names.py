"""Names through the tasks resolver (docs/operations.md):
the one place obs runs `tasks resolve`, and the cache of its answers."""

import hashlib
import json
import os
import subprocess
import tomllib

from obs.index import db
from obs.work import registry


class NamesError(Exception):
    """`tasks resolve` failed as a whole; per-item statuses are data, never this."""


def resolve(inputs, env, run=subprocess.run):
    """One `tasks resolve --stdin` over the distinct inputs: ({input: result}, warnings)."""
    batch = sorted(set(inputs))
    if not batch:
        return {}, []
    try:
        done = run(["tasks", "resolve", "--stdin"], input="\n".join(batch) + "\n", text=True,
                   capture_output=True, env=env, timeout=600)
    except (OSError, subprocess.SubprocessError) as error:
        raise NamesError(f"tasks resolve: {error}") from error
    if done.returncode:
        raise NamesError(f"tasks resolve failed: {(done.stderr or done.stdout).strip()}")
    try:
        body = json.loads(done.stdout)
        if not isinstance(body, dict):
            raise ValueError("expected an object envelope")
        results, warnings = body["results"], body["warnings"]
        if not isinstance(results, list) or not isinstance(warnings, list):
            raise ValueError("results and warnings must be lists")
        if not all(isinstance(item, str) for item in warnings):
            raise ValueError("warnings must be strings")
        for item in results:
            if not isinstance(item, dict) or not isinstance(item.get("input"), str):
                raise ValueError("result must be an object with a string input")
            if item.get("kind") not in ("id", "prefix", "path", "invalid"):
                raise ValueError("result has no valid kind")
            if item.get("status") not in ("resolved", "unregistered", "ambiguous", "invalid"):
                raise ValueError("result has no valid status")
            if item["status"] == "resolved":
                fields = ["prefix", "root"]
                if item["kind"] == "id":
                    fields.append("id")
                if item["kind"] == "path":
                    fields.extend(("via", "location", "relpath"))
                if not all(isinstance(item.get(field), str) for field in fields):
                    raise ValueError("resolved result lacks name or location fields")
        if len(results) != len(batch) or {item["input"] for item in results} != set(batch):
            raise ValueError("results do not cover the exact inputs")
    except (ValueError, KeyError, TypeError) as error:
        raise NamesError(f"tasks resolve returned malformed results: {error}; "
                         f"{(done.stderr or '').strip()}") from error
    # A successful run's stderr is a warning too (review: plan round 1, finding 6).
    warnings += [line for line in (done.stderr or "").splitlines() if line.strip()]
    return {item["input"]: item for item in results}, warnings


def canonical_id(task_id, env, run=subprocess.run):
    """The canonical spelling of one task id, straight from the resolver (no cache)."""
    found, _ = resolve([task_id], env, run)
    answer = found[task_id]
    if answer.get("status") != "resolved" or answer.get("kind") != "id":
        raise ValueError(f"{task_id} does not resolve to a task id ({answer.get('status')})")
    return answer["id"]


def _link_target(directory):
    """The `.worktrees` link's text and where it resolves now: a retargeted anchor along a
    relative link changes the second and not the first."""
    link = directory / ".worktrees"
    return f"{os.readlink(link)}\0{os.path.realpath(link)}" if link.is_symlink() else "-"


def fingerprint(env):
    """What every answer depends on: the registry file's bytes, each registered root's
    `.worktrees` link target, and for a linked project its config's bytes (its `[checkout]`)
    and the code checkout's `.worktrees` target, which `tasks resolve` indexes as storage.
    Hashing the bytes is not parsing `[locations]`; the checkout path is read only to find
    its link, and an unreadable config is left to the resolver to report."""
    digest = hashlib.sha256()
    path = registry.registry_path(env)
    digest.update(path.read_bytes() if path is not None and path.is_file() else b"-")
    for prefix, root in sorted(registry.registry(env).items()):
        digest.update(f"\0{prefix}\0{_link_target(root)}".encode())
        config = root / "tasks" / ".config.toml"
        try:
            raw = config.read_bytes() if config.is_file() else b"-"
        except OSError as error:
            raw = f"-{error.errno}".encode()
        digest.update(b"\0" + raw)
        try:
            checkout = tomllib.loads(raw.decode()).get("checkout", {}).get("path")
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            checkout = None
        if isinstance(checkout, str):
            digest.update(f"\0{_link_target(root / checkout)}".encode())
    return digest.hexdigest()


class Stats:
    """Counts and warnings across every resolution batch of one run."""

    def __init__(self):
        self.resolved_now = self.cached = 0
        self.unregistered = self.ambiguous = 0
        self.warnings = []

    def add(self, resolved_now, cached, warnings):
        self.resolved_now += resolved_now
        self.cached += cached
        self.warnings.extend(warnings)

    def as_dict(self):
        return {"resolved_now": self.resolved_now, "cached": self.cached,
                "unregistered": self.unregistered, "ambiguous": self.ambiguous,
                "warnings": len(self.warnings), "warning_samples": self.warnings[:5]}


def lookup(conn, inputs, env, stats, run=subprocess.run, store=True):
    """Results for every input: cached answers under the current fingerprint, the rest in
    one `resolve` call, stored unless `store` is False (a read-only connection). Inside an
    open transaction the cache rows join it; otherwise this commits its own."""
    wanted = set(inputs)
    current = fingerprint(env)
    found = {}
    for chunk in _chunks(sorted(wanted)):
        found.update((row[0], json.loads(row[1])) for row in conn.execute(
            f"SELECT input, result FROM names WHERE registry = ? AND input IN ({','.join('?' * len(chunk))})",
            (current, *chunk)))
    missing = wanted - set(found)
    fresh, warnings = resolve(missing, env, run)
    found.update(fresh)
    stats.add(len(fresh), len(wanted) - len(fresh), warnings)
    stats.unregistered += sum(item["status"] == "unregistered" for item in found.values())
    stats.ambiguous += sum(item["status"] == "ambiguous" for item in found.values())
    if store and fresh:
        rows = [(key, json.dumps(value, sort_keys=True), current) for key, value in fresh.items()]
        if conn.in_transaction:
            # The caller owns the transaction (outcomes.derive, review: plan round 1, finding 1).
            conn.executemany("INSERT OR REPLACE INTO names VALUES (?, ?, ?)", rows)
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany("INSERT OR REPLACE INTO names VALUES (?, ?, ?)", rows)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return found


def _chunks(items, size=500):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class Places:
    """Paths placed in checkouts from `tasks resolve` answers. Built for a
    declared set of paths; asking for any other path is a caller's defect (KeyError)."""

    def __init__(self, results):
        self._found = {path: placement(result) for path, result in results.items()}

    def resolve(self, directory):
        if not directory:
            return None, None
        found = self._found[directory]
        return (found[0], found[1]) if found else (None, None)

    def locate(self, path):
        found = self._found[path]
        if found is None or not found[2]:
            return None
        return found[0], found[1], "/".join(found[2])


def placement(result):
    """(prefix, worktree, parts beneath the worktree) for a resolved path, else None. The
    parts are None for a checkout's bare `.worktrees` directory, which names no worktree."""
    if result.get("status") != "resolved" or result.get("kind") != "path":
        return None
    parts = tuple(part for part in (result.get("relpath") or "").split("/") if part)
    if result.get("worktree"):
        return result["prefix"], os.path.basename(result["worktree"].rstrip("/")), parts
    if ".worktrees" in parts:
        marker = parts.index(".worktrees")
        if marker + 1 < len(parts):
            return result["prefix"], parts[marker + 1], parts[marker + 2:]
        return result["prefix"], "main", None
    return result["prefix"], "main", parts


def places(conn, paths, env, stats, run=subprocess.run, store=True):
    """`Places` for these paths, through the cache."""
    return Places(lookup(conn, paths, env, stats, run, store))


def place_sessions(conn, env, stats, run=subprocess.run):
    """Set every session's project and worktree from the resolver's answer for its cwd.
    Return the number of sessions changed. With a warm cache: one UPDATE
    per changed cwd, no process."""
    cwds = {row[0] for row in conn.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL")}
    found = places(conn, cwds, env, stats, run)
    placed = 0
    with db.transaction(conn):
        for cwd in sorted(cwds):
            project, worktree = found.resolve(cwd)
            placed += conn.execute(
                "UPDATE sessions SET project = ?, worktree = ? WHERE cwd = ? "
                "AND (project IS NOT ? OR worktree IS NOT ?)",
                (project, worktree, cwd, project, worktree)).rowcount
    return placed


PROJECT_COLUMNS = (("context_files", "project"), ("tt_runs", "project"), ("task_records", "project"))
PLAIN_PROJECT_COLUMNS = (("tt_runs", "project"), ("task_records", "project"))   # no key holds them


def prefix(task_id):
    return task_id.rpartition("-")[0]


def _swap(task_id, renamed):
    prefix, _, hexa = task_id.rpartition("-")
    return f"{renamed[prefix]}-{hexa}" if prefix in renamed else task_id


def IDENTITY(ids):
    return {item: item for item in ids}


def canonical_ids(conn, ids, env, stats, run=subprocess.run, store=True):
    """Each id's canonical spelling through its prefix's answer; unresolved ids keep theirs."""
    prefixes = {prefix(item) for item in ids}
    answers = lookup(conn, prefixes, env, stats, run, store)
    renamed = {old: found["prefix"] for old, found in answers.items()
               if found.get("status") == "resolved" and found.get("kind") == "prefix"}
    return {item: _swap(item, renamed) for item in ids}


def _dedupe(ids):
    seen, out = set(), []
    for item in ids:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def stale(conn, live):
    """Every prefix not a live `[projects]` key that a stored value or id carries."""
    found = set()
    for table, column in PROJECT_COLUMNS:
        found.update(row[0] for row in conn.execute(f"SELECT DISTINCT {column} FROM {table} WHERE {column} != ''"
                                                    f" AND {column} IS NOT NULL"))
    for sql in ("SELECT task_id FROM task_records", "SELECT parent FROM task_records WHERE parent IS NOT NULL",
                "SELECT DISTINCT task_id FROM task_commands", "SELECT DISTINCT mentioned FROM task_mentions",
                "SELECT DISTINCT j.value FROM dispatch_prompts, json_each(dispatch_prompts.task_ids) j",
                "SELECT json_extract(detail, '$.concerns') FROM task_events WHERE kind = 'concerns'"):
        found.update(prefix(row[0]) for row in conn.execute(sql) if row[0])
    return {prefix for prefix in found if prefix and prefix not in live}


def _context_files(conn, old, new):
    """Move context_files rows from `old` to `new`. A (harness, path, source) swept under
    both keeps the newest sweep's row; a tie keeps the live one (review: plan round 1, finding 3)."""
    moved = 0
    for harness, path, source, swept in conn.execute(
            "SELECT harness, path, source, swept_at_ms FROM context_files WHERE project = ?", (old,)).fetchall():
        live = conn.execute("SELECT swept_at_ms FROM context_files WHERE harness = ? AND project = ? "
                            "AND path = ? AND source = ?", (harness, new, path, source)).fetchone()
        if live is not None and live[0] >= swept:
            conn.execute("DELETE FROM context_files WHERE harness = ? AND project = ? AND path = ? AND source = ?",
                         (harness, old, path, source))
            continue
        if live is not None:
            conn.execute("DELETE FROM context_files WHERE harness = ? AND project = ? AND path = ? AND source = ?",
                         (harness, new, path, source))
        conn.execute("UPDATE context_files SET project = ? WHERE harness = ? AND project = ? AND path = ? "
                     "AND source = ?", (new, harness, old, path, source))
        moved += 1
    return moved


def canonicalize(conn, live, env, stats, run=subprocess.run):
    """Rewrite every stored prefix and id that resolves to a live prefix."""
    stale_prefixes = stale(conn, live)
    answers = lookup(conn, stale_prefixes, env, stats, run)
    renamed = {old: found["prefix"] for old, found in answers.items()
               if found.get("status") == "resolved" and found.get("kind") == "prefix"
               and found["prefix"] != old}
    rewritten = {}
    superseded = orphaned = 0
    with db.transaction(conn):
        rows = conn.execute("SELECT task_id FROM task_records").fetchall()
        present = {row[0] for row in rows}
        for (task_id,) in rows:
            if prefix(task_id) not in renamed:
                continue
            if _swap(task_id, renamed) in present:
                for table in ("task_events", "task_mentions"):
                    conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (task_id,))
                conn.execute("DELETE FROM task_records WHERE task_id = ?", (task_id,))
                superseded += 1
            else:
                orphaned += 1
        for old, new in renamed.items():
            rewritten["context_files"] = rewritten.get("context_files", 0) + _context_files(conn, old, new)
            for table, column in PLAIN_PROJECT_COLUMNS:
                n = conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (new, old)).rowcount
                rewritten[table] = rewritten.get(table, 0) + n
        for (parent,) in conn.execute("SELECT DISTINCT parent FROM task_records WHERE parent IS NOT NULL").fetchall():
            if prefix(parent) in renamed:
                rewritten["task_records.parent"] = rewritten.get("task_records.parent", 0) + conn.execute(
                    "UPDATE task_records SET parent = ? WHERE parent = ?", (_swap(parent, renamed), parent)).rowcount
        for (task_id,) in conn.execute("SELECT DISTINCT task_id FROM task_commands").fetchall():
            if prefix(task_id) in renamed:
                rewritten["task_commands"] = rewritten.get("task_commands", 0) + conn.execute(
                    "UPDATE task_commands SET task_id = ? WHERE task_id = ?", (_swap(task_id, renamed), task_id)).rowcount
        for task_id, mentioned, field in conn.execute("SELECT task_id, mentioned, field FROM task_mentions").fetchall():
            if prefix(mentioned) in renamed:
                conn.execute("INSERT OR IGNORE INTO task_mentions VALUES (?, ?, ?)",
                             (task_id, _swap(mentioned, renamed), field))
                conn.execute("DELETE FROM task_mentions WHERE task_id = ? AND mentioned = ? AND field = ?",
                             (task_id, mentioned, field))
                rewritten["task_mentions"] = rewritten.get("task_mentions", 0) + 1
        for file_id, call_id, ids in conn.execute("SELECT file_id, call_id, task_ids FROM dispatch_prompts").fetchall():
            listed = json.loads(ids)
            if any(prefix(item) in renamed for item in listed):
                conn.execute("UPDATE dispatch_prompts SET task_ids = ? WHERE file_id = ? AND call_id = ?",
                             (json.dumps(_dedupe(_swap(item, renamed) for item in listed)), file_id, call_id))
                rewritten["dispatch_prompts"] = rewritten.get("dispatch_prompts", 0) + 1
        for task_id, note_index, detail in conn.execute(
                "SELECT task_id, note_index, detail FROM task_events WHERE kind = 'concerns'").fetchall():
            fields = json.loads(detail)
            if prefix(fields.get("concerns") or "") in renamed:
                fields["concerns"] = _swap(fields["concerns"], renamed)
                conn.execute("UPDATE task_events SET detail = ? WHERE task_id = ? AND note_index = ?",
                             (json.dumps(fields, sort_keys=True), task_id, note_index))
                rewritten["task_events.concerns"] = rewritten.get("task_events.concerns", 0) + 1
    return {"prefixes": renamed, "rewritten": {k: v for k, v in rewritten.items() if v},
            "superseded_tasks": superseded, "orphaned_tasks": orphaned}
