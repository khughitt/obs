"""Resolve one earliest-starting live holder per response and call."""

import sqlite3
from pathlib import Path

STAGED = Path(__file__).parent / "sql" / "staged"
SQL = STAGED / "holders.sql"
WINDOW = STAGED / "holder_window.sql"


def _run(conn, path):
    # executescript commits an enclosing read snapshot before running its statements.
    pending = ''
    for line in path.read_text().splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            conn.execute(pending)
            pending = ''
    if pending.strip():
        raise ValueError(f'unterminated SQL in {path.name}')


def resolve(conn, win):
    """Resolve the owners of everything in the window, as temporary tables `prepare` reads.

    holder_span names the span only while its tables are whole: a resolution that fails
    takes the span with it, so no later preparation reads half of one."""
    conn.execute("DROP TABLE IF EXISTS temp.holder_span")
    try:
        conn.execute("CREATE TEMP TABLE holder_span(start_ms INTEGER, end_ms INTEGER)")
        conn.execute("INSERT INTO holder_span VALUES (?, ?)", (win["start_ms"], win["end_ms"]))
        _run(conn, SQL)
    except BaseException:
        conn.execute("DROP TABLE IF EXISTS temp.holder_span")
        raise


def _resolved(conn, win):
    """Whether the resolution on this connection holds the window: it must end with it."""
    if not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name = 'holder_span'").fetchone():
        return False
    start, end = conn.execute("SELECT start_ms, end_ms FROM holder_span").fetchone()
    return start <= win["start_ms"] and end == win["end_ms"]


def prepare(conn, win, *, shared=False):
    """The window parameters and owner mappings, as temporary tables.

    Owners are resolved over the window, unless `shared` and an earlier `resolve` on this
    connection holds it: then its rows are read instead. A resolution does not follow later
    indexing, so a shared window's owners are as old as that `resolve`: sharing is for the
    stages of one build, which resolves at its start."""
    if not (shared and _resolved(conn, win)):
        resolve(conn, win)
    conn.execute("DROP TABLE IF EXISTS temp.dash_params")
    conn.execute("CREATE TEMP TABLE dash_params(start_ms INTEGER, end_ms INTEGER)")
    conn.execute("INSERT INTO dash_params VALUES (?, ?)", (win["start_ms"], win["end_ms"]))
    _run(conn, WINDOW)
