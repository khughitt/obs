"""The reuse store (spec §5.1): the owner rows of the last dashboard build, the inputs they
came from and the bookkeeping that says which sessions a changed file reaches, under a key
naming everything the rows depend on. The store is recoverable data, never the only copy of
anything; only `obs dashboard build` writes it, and no other subsystem opens it."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from obs.harness import metadata, usage
from obs.index import db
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
