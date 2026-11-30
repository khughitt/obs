"""Host samples and session stamps: resolve the configured names, append the observation to
the environment ledger, and load the ledger into the index's derived `env_*` tables.

Sampling runs git, `tasks projects` and `relay whoami --json`, each through the `run` it is
given with an environment passed explicitly: git gets one built key by key, and `tasks` and
`relay` the caller's less its `GIT_*` variables, so no inherited `GIT_*` variable reaches any of
them. git runs no filesystem monitor, external diff or textconv driver, but does run a checkout's
own repository-configured filters. Paths under `$HOME` are stored home-relative (`~/…`)."""

from contextlib import closing
from functools import cache
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess

from obs.environment import _config as config
from obs.environment import _ledger as ledger
from obs.environment import _resolver as resolver
from obs.environment.declarations import declared_names
from obs.index import db

CHECKOUT = Path(__file__).resolve().parents[3]
# Seconds either side waits for the ledger's lock before giving up.
TIMEOUT_S = 10
TABLES = ("env_records", "env_entries", "env_reflog", "env_cursor")
_SELECTOR = re.compile(r"HEAD@\{(\d+)\}")


class NoSession(RuntimeError):
    """`relay whoami --json` did not resolve this shell to a session on a host."""


# What unreadable files, malformed configuration or ledger content, or a failed index read raise,
# on both sides; each side adds its own.
_INPUT_FAILURES = (OSError, ValueError, KeyError, TypeError, sqlite3.Error)
# What a sample or stamp may raise, reported as a status rather than raised further.
FAILURES = (config.NotConfigured, ledger.LockTimeout, NoSession, subprocess.SubprocessError, resolver.GitError,
            *_INPUT_FAILURES)
# What a load may raise; its transaction has rolled back, leaving rows and cursor as they were.
LOAD_FAILURES = (ledger.LockTimeout, ledger.LedgerReplaced, *_INPUT_FAILURES)


def status(error) -> str:
    """The status a failure reports: `not_configured`, `lock_timeout`, `no_session` or `error`."""
    if isinstance(error, config.NotConfigured):
        return "not_configured"
    if isinstance(error, ledger.LockTimeout):
        return "lock_timeout"
    if isinstance(error, NoSession):
        return "no_session"
    return "error"


def reason(error) -> str:
    return f"{type(error).__name__}: {error}"


def _homes(env):
    home = env["HOME"].rstrip("/")
    return tuple(dict.fromkeys(path for path in (home, os.path.realpath(home)) if path and path != "/"))


def _home_relative(value, homes):
    """`value` with every string under a home spelling rewritten as `~` or `~/…`."""
    if isinstance(value, str):
        for home in homes:
            if value == home:
                return "~"
            if value.startswith(home + "/"):
                return "~" + value[len(home):]
        return value
    if isinstance(value, list):
        return [_home_relative(item, homes) for item in value]
    if isinstance(value, dict):
        return {key: _home_relative(item, homes) for key, item in value.items()}
    return value


def _without_git(env) -> dict:
    """The caller's environment for `tasks` and `relay`, less every `GIT_*` variable."""
    return {key: value for key, value in env.items() if not key.startswith("GIT_")}


def _with_env(run, env):
    return lambda argv, **kwargs: run(argv, env=_without_git(env), **kwargs)


def _git(run, git, directory, *args):
    return run(git.argv(directory, *args), env=git.env, capture_output=True, text=True, check=True).stdout


def _sampler(run, git) -> dict:
    """The obs checkout running this code: its HEAD and whether it is dirty."""
    return {"revision": _git(run, git, CHECKOUT, "rev-parse", "HEAD").strip(),
            "dirty": bool(_git(run, git, CHECKOUT, "status", "--porcelain").strip())}


def _identities(results):
    for entry in (*results["tools"], *results["declared"]):
        winner = entry["winner"]
        if winner is not None:
            yield winner
            if "runtime" in winner:
                yield winner["runtime"]
    for entry in results["skills"]:
        yield entry["identity"]


def _checkout_key(found) -> str:
    return f"{found['project']}:{found['location']}"


def _checkout_keys(results) -> set[str]:
    return {_checkout_key(found) for found in _identities(results) if found["kind"] == "checkout"}


def _toplevels(results, git) -> dict[str, str]:
    """Each checkout these results name, `project:location`, and its work tree's top level."""
    found = {}
    for identity in _identities(results):
        if identity["kind"] != "checkout":
            continue
        realpath = identity["realpath"]
        located = git.locate(realpath if os.path.isdir(realpath) else os.path.dirname(realpath))
        found.setdefault(_checkout_key(identity), located[0])
    return found


def _reflog(run, git, checkout, toplevel, after_ms):
    """The HEAD reflog entries git retains in `toplevel` from the whole second of `after_ms` on
    (all of them when None), oldest first, each at its own recorded time. Reflog times are whole
    seconds, so an entry in that second may already be in the earlier sample; the load stores
    each event once."""
    events = []
    for line in _git(run, git, toplevel, "log", "-g", "--date=unix", "--format=%H%x00%gd%x00%gs",
                     "HEAD").splitlines():
        new, selector, message = line.split("\x00")
        matched = _SELECTOR.fullmatch(selector)
        if matched is None:
            raise ValueError(f"unexpected reflog selector {selector!r} in {toplevel}")
        at_s = int(matched[1])
        if after_ms is None or at_s >= after_ms // 1000:
            events.append({"checkout": checkout, "new": new, "at_s": at_s, "message": message})
    return events[::-1]


def _history(state_dir, checkouts):
    """The last full host sample, and per checkout the time of the last host sample that read
    it, from the ledger as it stands."""
    last_full, last_read, pending = None, {}, {}
    with closing(ledger.reverse_records(state_dir, timeout_s=TIMEOUT_S)) as records:
        for offset, record in records:
            host_sample = record["kind"] == "host_sample"
            at = record["observed_at_ms"]
            if "same_as" in record:
                if host_sample:
                    pending.setdefault(record["same_as"], (offset, at))
                continue
            if host_sample and last_full is None:
                last_full = record
            referenced = pending.pop(ledger.digest(record), None) if pending else None
            latest = referenced if referenced is not None else ((offset, at) if host_sample else None)
            if latest is not None:
                for key in checkouts & _checkout_keys(record["results"]):
                    if key not in last_read or latest[0] > last_read[key][0]:
                        last_read[key] = latest
            # An unresolved alias could still name a checkout's newest read.
            if last_full is not None and checkouts == last_read.keys() and (
                    not pending or not checkouts
                    or max(item[0] for item in pending.values()) < min(item[0] for item in last_read.values())):
                break
    return last_full, {key: at for key, (_, at) in last_read.items()}


def _tool_names(cfg) -> list[str]:
    return sorted({name for directory in cfg.bin_dirs for name in os.listdir(directory)})


def _observe(cfg, env, dirs, declared_dirs, conn, run):
    """The resolver's results for the tool names, the skill inventory and the declared names,
    and the Git instance that read them."""
    git = resolver.Git(env)
    kwargs = {"projects": resolver.Projects.load(_with_env(run, env)), "cache": {}, "git": git}
    results = {"tools": [resolver.resolve(name, dirs, runtimes=cfg.runtimes, wrappers=cfg.wrappers, **kwargs)
                         for name in _tool_names(cfg)],
               "skills": resolver.inventory_skills(cfg.skill_dirs, **kwargs),
               "declared": [resolver.resolve(name, declared_dirs, runtimes=cfg.runtimes,
                                             wrappers=cfg.wrappers, **kwargs)
                            for name in (declared_names(conn) if conn is not None else [])]}
    return results, git


def _base(kind, host, now_ms, sampler, cfg, conn):
    return {"schema": ledger.SCHEMA, "kind": kind, "host": host, "observed_at_ms": now_ms,
            "sampler": sampler, "config_sha256": cfg.sha256,
            "declarations": "indexed" if conn is not None else "unavailable"}


def host_sample(state_dir, env, *, now_ms, conn=None, run=subprocess.run) -> dict:
    """Resolve every entry name of `bin_dirs` over `bin_dirs`, inventory `skill_dirs`, and
    resolve the index's declared names over `bin_dirs` then `system_dirs` (none, recorded as
    `declarations: "unavailable"`, without `conn`); record each seen checkout's reflog entries
    newer than the last host sample that read it. Appends one `host_sample`, written as
    `same_as` the last full host sample when the results equal its own, and returns
    {"offset", "digest", "record"}."""
    cfg = config.load(env)
    bin_dirs = [(str(directory), directory) for directory in cfg.bin_dirs]
    system_dirs = [(str(directory), directory) for directory in cfg.system_dirs]
    results, git = _observe(cfg, env, bin_dirs, bin_dirs + system_dirs, conn, run)
    record = _base("host_sample", socket.gethostname(), now_ms, _sampler(run, git), cfg, conn)
    last_full, last_read = _history(state_dir, _checkout_keys(results))
    record["reflog"] = [event for checkout, toplevel in sorted(_toplevels(results, git).items())
                        for event in _reflog(run, git, checkout, toplevel, last_read.get(checkout))]
    results = _home_relative(results, _homes(env))
    if last_full is not None and last_full["results"] == results:
        record["same_as"] = ledger.digest(last_full)
    else:
        record["results"] = results
    return _appended(state_dir, record)


def _appended(state_dir, record) -> dict:
    """Append `record`: its offset, the digest a later `same_as` names it by, and the record."""
    return {"offset": ledger.append(state_dir, record, timeout_s=TIMEOUT_S), "digest": ledger.digest(record),
            "record": record}


def _whoami(run, env):
    """(session key, host) from `relay whoami --json`; NoSession unless it resolved a session
    with an agent id on a host."""
    done = run(["relay", "whoami", "--json"], env=_without_git(env), capture_output=True, text=True,
               check=False)
    if done.returncode != 0:
        raise NoSession(f"relay whoami exited {done.returncode}: {done.stderr.strip()}")
    found = json.loads(done.stdout)
    agent = found.get("agent") or {}
    host = ((found.get("boundary") or {}).get("process") or {}).get("host")
    if found.get("status") != "resolved":
        raise NoSession(f"relay whoami status is {found.get('status')!r}, not 'resolved'")
    if not isinstance(agent.get("id"), str) or not agent["id"]:
        raise NoSession("relay whoami gave no agent id")
    if not isinstance(host, str) or not host:
        raise NoSession("relay whoami gave no boundary host")
    return agent["id"], host


def session_stamp(state_dir, env, *, now_ms, cwd, conn=None, run=subprocess.run) -> dict:
    """Resolve the host sample's names over this shell's own PATH, in its order (an empty or
    relative entry against `cwd`), keyed by `relay whoami`'s agent id and host. Raises
    NoSession, writing nothing, when whoami does not resolve. Returns {"offset", "digest", "record"}."""
    cfg = config.load(env)
    session_key, host = _whoami(run, env)
    dirs = resolver.path_dirs(env["PATH"], Path(cwd))
    results, git = _observe(cfg, env, dirs, dirs, conn, run)
    homes = _homes(env)
    record = {**_base("session_stamp", host, now_ms, _sampler(run, git), cfg, conn),
              "session_key": session_key, "path": _home_relative(env["PATH"].split(":"), homes),
              "cwd": _home_relative(str(cwd), homes), "results": _home_relative(results, homes)}
    return _appended(state_dir, record)


def index_step(state_dir, env, conn, now_ms, *, run=subprocess.run) -> dict:
    """`obs index`'s host sample: {"status", "reason", "offset"}, where status is `sampled`,
    `not_configured`, `lock_timeout` or `error`. A failure is returned, never raised."""
    try:
        sampled = host_sample(state_dir, env, now_ms=now_ms, conn=conn, run=run)
    except FAILURES as error:
        return {"status": status(error), "reason": reason(error), "offset": None}
    return {"status": "sampled", "reason": None, "offset": sampled["offset"]}


def _stored_cursor(conn):
    row = conn.execute("SELECT device, inode, offset, prefix_sha256 FROM env_cursor "
                       "WHERE singleton = 1").fetchone()
    return None if row is None else ledger.Cursor(*row)


def _store_cursor(conn, cursor):
    conn.execute("INSERT OR REPLACE INTO env_cursor (singleton, device, inode, offset, prefix_sha256) "
                 "VALUES (1, ?, ?, ?, ?)", (cursor.device, cursor.inode, cursor.offset, cursor.prefix_sha256))


def _json(value):
    return None if value is None else json.dumps(value, sort_keys=True, separators=(",", ":"))


def _key(identity):
    return None if identity is None else resolver.identity_key(identity)


def _entries(offset, results):
    for namespace, field in (("tool", "tools"), ("declared", "declared")):
        for entry in results[field]:
            yield (offset, namespace, entry["name"], entry["status"], _key(entry["winner"]),
                   _json(entry["winner"]))
    for entry in results["skills"]:
        yield (offset, "skill", f"{entry['dir']}/{entry['name']}", "inventoried",
               _key(entry["identity"]), _json(entry["identity"]))


def _insert(conn, offset, record, loaded, prior):
    digest = ledger.digest(record) if "results" in record else None
    conn.execute("INSERT INTO env_records (offset, kind, host, observed_at_ms, session_key, body, full_digest) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (offset, record["kind"], record["host"], record["observed_at_ms"],
                  record.get("session_key"), _json(record), digest))
    if digest is not None:
        loaded[digest] = offset
        conn.executemany("INSERT INTO env_entries (offset, namespace, name, status, identity_key, identity) "
                         "VALUES (?, ?, ?, ?, ?, ?)", _entries(offset, record["results"]))
    else:
        name = record["same_as"]
        source = loaded[name] if name in loaded else prior(name)
        conn.execute("INSERT INTO env_entries (offset, namespace, name, status, identity_key, identity) "
                     "SELECT ?, namespace, name, status, identity_key, identity FROM env_entries "
                     "WHERE offset = ?", (offset, source))
    # An event already stored from this host, by an overlapping or same-second sample, is stored once.
    conn.executemany("INSERT INTO env_reflog (offset, checkout, new, at_s, message) SELECT ?, ?, ?, ?, ? "
                     "WHERE NOT EXISTS (SELECT 1 FROM env_reflog r JOIN env_records e ON e.offset = r.offset "
                     "WHERE e.host = ? AND r.checkout = ? AND r.new = ? AND r.at_s = ? AND r.message = ?)",
                     ((offset, *event, record["host"], *event)
                      for event in ((e["checkout"], e["new"], e["at_s"], e["message"])
                                    for e in record.get("reflog", ()))))


def load(conn, state_dir, *, full=False) -> dict:
    """Read the ledger from the stored cursor (from offset 0 with `full`, which clears the
    tables first) and write its records and the new cursor in one transaction. Raises one of
    LOAD_FAILURES with nothing written; a replaced ledger raises LedgerReplaced."""
    with db.transaction(conn):
        cursor = None if full else _stored_cursor(conn)

        @cache
        def prior(digest):
            if cursor is None:
                return None
            row = conn.execute("SELECT offset FROM env_records WHERE full_digest = ? AND offset < ? "
                               "ORDER BY offset DESC LIMIT 1", (digest, cursor.offset)).fetchone()
            return None if row is None else row[0]

        batch = ledger.read(state_dir, cursor, known_full=prior, timeout_s=TIMEOUT_S)
        if full:
            for table in TABLES:
                conn.execute(f"DELETE FROM {table}")
        loaded = {}
        for offset, record in batch.records:
            _insert(conn, offset, record, loaded, prior)
        if batch.next is not None:
            _store_cursor(conn, batch.next)
    return {"status": "loaded", "records": len(batch.records), "diagnostics": list(batch.diagnostics),
            "pending_tail": batch.pending_tail}
