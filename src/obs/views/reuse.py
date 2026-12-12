"""The reuse store (spec §5.1): the owner rows of the last dashboard build, the inputs they
came from and the bookkeeping that says which sessions a changed file reaches, under a key
naming everything the rows depend on. The store is recoverable data, never the only copy of
anything; only `obs dashboard build` writes it, and no other subsystem opens it.

`freeze` is the build's owner phase with the store (spec §5.5): from a current store it
updates the bookkeeping for the changed files, recomputes only the sessions the RULES reach
and updates the store in place."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from obs.harness import metadata, usage
from obs.index import db, lock
from obs.state import private, state_directory
from obs.views import apply


STORE = "dashboard-reuse.sqlite"
# The store's layout. A change to it changes the key, so the next build writes the store anew.
FORMAT = 1
# The schema name the store is attached under; the statements in SQL qualify with it.
SCHEMA = "reuse"
SQL = apply.VIEWS / "reuse"
# The texts the owner rows (and, in stage 2, the cost rows) depend on, besides SQL's own.
KEY_TEXTS = (apply.OWNER_STAGES, apply.VIEWS / "cost.sql", apply.VIEWS / "task_windows.sql",
             apply.VIEWS / "task_closes.sql")
# Store tables copied whole from the resolution's temp tables, keeping their columns.
COPIES = {"turn_owner_rows": apply.FROZEN, "windows": "owner_windows",
          "stage_intervals": "owner_stage_intervals", "ancestry": "owner_ancestry"}
# Store tables derived from the index, each by the statement SQL/<table>.sql. The last three
# are the bookkeeping of spec §5.3.
INPUTS = ("files", "session_copies", "dispatch")
BOOKKEEPING = ("file_sessions", "dangling_calls", "partners")
TABLES = ("meta", *COPIES, *INPUTS, *BOOKKEEPING)
# Each stored input a warm build diffs and replaces whole, and the temp table that holds its
# current rows: the resolution's own input stages, and INPUTS derived by their statements.
CURRENT = {**{table: source for table, source in COPIES.items() if table != "turn_owner_rows"},
           **{table: f"reuse_current_{table}" for table in INPUTS}}
# The rows of a stored input and its current rows that differ, from either side (spec §5.3:
# each rule compares stored rows with current rows, so a change made outside a file read is
# caught by content).
CHANGED = ("CREATE TEMP TABLE reuse_changed_{table} AS "
           "SELECT * FROM (SELECT * FROM temp.{source} EXCEPT SELECT * FROM reuse.{table}) "
           "UNION ALL "
           "SELECT * FROM (SELECT * FROM reuse.{table} EXCEPT SELECT * FROM temp.{source})")
# The temp tables of a warm build besides the resolution's stages, dropped before it commits.
WARM_TABLES = (*(f"reuse_current_{table}" for table in INPUTS),
               *(f"reuse_changed_{table}" for table in CURRENT),
               "reuse_changed_file_sessions", "reuse_changed_sessions", "reuse_dirty")


class Defect(Exception):
    """The store cannot be read, or an error came between attaching it and its commit (spec
    §5.7). The caller closes the connection, removes the store and builds from scratch. Not
    a sqlite3.Error, so `snapshot()` never takes it for a failed section."""


def _statements(path):
    """The statements of one SQL file, in order."""
    statements, pending = [], ""
    for line in path.read_text().splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statements.append(pending.strip())
            pending = ""
    if pending.strip():
        raise ValueError(f"{path.name}: unterminated statement")
    return statements


def _statement(name):
    """The one statement of SQL/<name>.sql."""
    return (SQL / f"{name}.sql").read_text()


def key(declarations):
    """The digest of what the stored rows are valid for: the texts of KEY_TEXTS and of this
    module's statements, the index schema version, dispatch prompt availability and absent
    usage counters per harness, and FORMAT."""
    texts = {path.name: path.read_text() for path in KEY_TEXTS}
    texts.update({f"reuse/{path.name}": path.read_text() for path in sorted(SQL.glob("*.sql"))})
    payload = {"texts": texts, "index_schema": db.CURRENT_SCHEMA,
               "dispatch_prompts": metadata.dispatch_availability(declarations),
               "usage_absent": sorted(usage.absent(declarations)), "format": FORMAT}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def attach(conn, path):
    """Attach the store at `path` to `conn` as SCHEMA, with a rollback journal. The store is
    created as the index is: in a private state directory, mode 600, a regular file with one
    link, no symlink followed; a store that is none of these is refused with OSError.
    Attaching the path already attached does nothing (the attachment lasts as long as the
    connection); another path is refused. A file SQLite cannot attach is a Defect."""
    path = Path(os.path.abspath(path))
    attached = {name: file for _, name, file in conn.execute("PRAGMA database_list")}
    if SCHEMA in attached:
        if Path(attached[SCHEMA]) != path:
            raise RuntimeError(f"another store is attached: {attached[SCHEMA]}, not {path}")
        return
    directory = state_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            private(info, 0o600)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("the reuse store must be a regular file with one link")
            try:
                conn.execute(f"ATTACH DATABASE ? AS {SCHEMA}", (f"/proc/self/fd/{fd}",))
            except sqlite3.Error as error:
                raise Defect(f"the reuse store cannot be attached: {error}") from error
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    # One database is written per transaction, so a rollback journal commits it atomically,
    # and the store stays one file to remove.
    try:
        mode = conn.execute(f"PRAGMA {SCHEMA}.journal_mode = DELETE").fetchone()[0]
    except sqlite3.Error as error:
        raise Defect(f"the reuse store cannot be read: {error}") from error
    if mode != "delete":
        raise Defect(f"the reuse store keeps journal mode {mode!r}, not 'delete'")


def status(conn, key):
    """`absent` when the attached store holds no table (a build stopped before its first
    commit leaves one), `stale` when it was written under another key or format, `current`
    otherwise. A store that cannot be read, has tables but no meta, or is current with a
    table missing raises Defect."""
    try:
        tables = {name for (name,) in conn.execute(
            f"SELECT name FROM {SCHEMA}.sqlite_master WHERE type = 'table'")}
        if not tables:
            return "absent"
        if "meta" not in tables:
            raise Defect(f"the reuse store has tables but no meta: {sorted(tables)}")
        rows = conn.execute(f"SELECT key, format FROM {SCHEMA}.meta").fetchall()
    except sqlite3.Error as error:
        raise Defect(f"the reuse store cannot be read: {error}") from error
    if len(rows) != 1:
        raise Defect(f"the reuse store's meta holds {len(rows)} rows, not one")
    if rows[0] != (key, FORMAT):
        return "stale"
    missing = sorted(set(TABLES) - tables)
    if missing:
        raise Defect(f"the reuse store lacks {', '.join(missing)}")
    return "current"


def bookkeeping(conn):
    """The bookkeeping of spec §5.3 derived in full from the index: {table: sorted rows} for
    each table of BOOKKEEPING."""
    return {table: sorted(conn.execute(_statement(table)).fetchall()) for table in BOOKKEEPING}


def establish(conn, now_ms, key):
    """Write the store anew from the full resolution on `conn`: the owner rows of FROZEN, the
    input stages they came from (apply.owner_inputs and a full apply.owner_rows, the stages
    not yet released), the inputs and bookkeeping derived from the index, and meta with
    `key`, rebuilt at `now_ms` and not yet verified. Every earlier table is dropped first.
    Runs inside the caller's transaction, whose commit writes the store."""
    if not conn.in_transaction:
        raise RuntimeError("establish runs inside the caller's transaction")
    for (name,) in conn.execute(f"SELECT name FROM {SCHEMA}.sqlite_master "
                                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
        conn.execute(f'DROP TABLE {SCHEMA}."{name}"')
    for table, source in COPIES.items():
        conn.execute(f"CREATE TABLE {SCHEMA}.{table} AS SELECT * FROM temp.{source}")
    for statement in _statements(SQL / "store.sql"):
        conn.execute(statement)
    for table in (*INPUTS, *BOOKKEEPING):
        conn.execute(f"INSERT INTO {SCHEMA}.{table} {_statement(table)}")
    conn.execute(f"INSERT INTO {SCHEMA}.meta (key, format, rebuilt_ms, verified_ms) VALUES (?, ?, ?, NULL)",
                 (key, FORMAT, now_ms))


def group(conn, sessions):
    """The sessions the stored pairs connect to any of `sessions`, an iterable of (harness,
    session_id), the given ones included, sorted."""
    seeds = json.dumps([[harness, session_id] for harness, session_id in sessions])
    return conn.execute(_statement("group"), (seeds,)).fetchall()


def _rules():
    """The rule statements of spec §5.3 (the Key rule is the store's status), in order."""
    names = ("file", "group", "linkage", "windows", "ancestry", "stage_intervals", "dispatch")
    return {name: _statement(f"rule_{name}") for name in names}


# Each rule's name and the statement selecting the (harness, session_id) rows it reaches. Each
# reads the changed rows a warm build diffs into temp tables and drives every lookup from them.
RULES = _rules()


def _report(mode, reason, *, dirty_sessions=None, recomputed_owner_rows=None, largest_group=None,
            error=None):
    """The `reuse` report of a build (the plan's report table)."""
    return {"mode": mode, "reason": reason, "dirty_sessions": dirty_sessions,
            "recomputed_owner_rows": recomputed_owner_rows, "largest_group": largest_group,
            "error": error}


def defect_report(error):
    """The from-scratch report of a build whose store failed with `error`. A Defect raised from
    another error reports that original error; any other error reports itself."""
    if isinstance(error, Defect) and error.__cause__ is not None:
        error = error.__cause__
    return _report("from_scratch", "defect", error={"type": type(error).__name__, "message": str(error)})


def _refuse_a_second_freeze(conn):
    # The marker apply.freeze_turn_owners checks: the turn_owners view, whichever table it reads.
    if conn.execute("SELECT 1 FROM temp.sqlite_master WHERE type = 'view' AND name = 'turn_owners'").fetchone():
        raise RuntimeError("turn_owners is already frozen")


def _from_scratch(conn, now_ms, digest, declarations):
    """Spec §5.5 step 3: resolve every session and write the store anew from it. Leaves FROZEN."""
    apply.owner_inputs(conn, declarations=declarations)
    apply.owner_rows(conn)
    establish(conn, now_ms, digest)
    apply.release_owner_stages(conn)


def _largest_group(conn):
    """The size of the largest partner group among the sessions the changed files carry (a
    session without a partner is a group of one); 0 when no file changed."""
    largest, seen = 0, set()
    for seed in conn.execute("SELECT harness, session_id FROM temp.reuse_changed_sessions").fetchall():
        if seed not in seen:
            members = group(conn, [seed])
            seen.update(members)
            largest = max(largest, len(members))
    return largest


def _warm(conn, declarations):
    """Spec §5.5 steps 4 to 8 for owners: diff each stored input against the current one,
    update the bookkeeping for the changed files, collect the sessions the RULES reach,
    resolve them, and replace their stored owner rows, the changed files' stored session ids
    and every other stored input. Returns the number of dirty sessions, of owner rows resolved
    for them, and the size of the largest partner group the changed files reach."""
    apply.owner_inputs(conn, declarations=declarations)
    for table in INPUTS:
        conn.execute(f"CREATE TEMP TABLE reuse_current_{table} AS {_statement(table)}")
    for table, source in CURRENT.items():
        conn.execute(CHANGED.format(table=table, source=source))
    conn.execute(f"CREATE TEMP TABLE reuse_changed_file_sessions AS {_statement('changed_file_sessions')}")
    # The File rule's sessions, read before replace.sql updates the stored session ids: the
    # seeds of the Group rule and of the report's largest group
    conn.execute(f"CREATE TEMP TABLE reuse_changed_sessions AS {_statement('rule_file')}")
    for statement in _statements(SQL / "changed_bookkeeping.sql"):
        conn.execute(statement)
    conn.execute("CREATE TEMP TABLE reuse_dirty (harness TEXT NOT NULL, session_id TEXT NOT NULL, "
                 "PRIMARY KEY (harness, session_id))")
    for statement in RULES.values():
        conn.execute(f"INSERT OR IGNORE INTO temp.reuse_dirty (harness, session_id) {statement}")
    dirty = conn.execute("SELECT harness, session_id FROM temp.reuse_dirty").fetchall()
    largest = _largest_group(conn)
    apply.owner_rows(conn, dirty)
    recomputed = conn.execute(f"SELECT COUNT(*) FROM temp.{apply.FROZEN}").fetchone()[0]
    for statement in _statements(SQL / "replace.sql"):
        conn.execute(statement)
    for table, source in CURRENT.items():
        conn.execute(f"DELETE FROM {SCHEMA}.{table}")
        conn.execute(f"INSERT INTO {SCHEMA}.{table} SELECT * FROM temp.{source}")
    apply.release_owner_stages(conn)
    for table in (*WARM_TABLES, apply.FROZEN):
        conn.execute(f"DROP TABLE temp.{table}")
    return len(dirty), recomputed, largest


def freeze(conn, state_dir, now_ms, *, declarations, store):
    """Freeze `turn_owners` with the reuse store at `store` (spec §5.5 steps 2 to 8 and 11).

    During an index run (the index lock is held) it resolves from scratch without opening the
    store. Otherwise it attaches the store and fixes the index state in one read transaction
    while it holds the index lock shared; an absent or stale store is written anew from a full
    resolution, a current one is updated in place for the sessions the RULES reach. The
    transaction commits the store, and `turn_owners` reads the stored rows (a full resolution
    reads its temp table). Returns the `reuse` report.

    An error after the store is attached and before the commit returns raises Defect from the
    original error, with nothing repaired: the caller closes the connection, which leaves the
    store as its last commit left it. Freezing twice is refused, as apply's freeze refuses it."""
    _refuse_a_second_freeze(conn)
    digest = key(declarations)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(lock.shared(state_dir))
        except lock.Busy:
            apply.freeze_turn_owners(conn, declarations=declarations)
            return _report("from_scratch", "index_run_active")
        attach(conn, store)
        with _defects():
            # A deferred transaction fixes each database's state at its first read of that
            # database: the index is read here, before the lock is released.
            conn.execute("BEGIN")
            conn.execute("SELECT MAX(file_id) FROM main.files").fetchone()
    with _defects():
        found = status(conn, digest)
        if found == "current":
            dirty, recomputed, largest = _warm(conn, declarations)
            report = _report("warm", None, dirty_sessions=dirty, recomputed_owner_rows=recomputed,
                             largest_group=largest)
            source = f"{SCHEMA}.turn_owner_rows"
        else:
            _from_scratch(conn, now_ms, digest, declarations)
            report = _report("from_scratch", {"absent": "no_store", "stale": "key_changed"}[found])
            source = f"temp.{apply.FROZEN}"
        conn.execute("COMMIT")
    conn.execute(f"CREATE TEMP VIEW turn_owners AS SELECT * FROM {source}")
    return report


@contextlib.contextmanager
def _defects():
    """Raise any error of the block as a Defect from it; a Defect passes as it is."""
    try:
        yield
    except Defect:
        raise
    except Exception as error:
        raise Defect(f"the reuse store's update failed: {type(error).__name__}: {error}") from error
