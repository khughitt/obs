"""Resolve one earliest-starting live holder per response and call."""

import sqlite3
from pathlib import Path

SQL = Path(__file__).parent / "sql" / "staged" / "holders.sql"


def prepare(conn, win):
    """The window parameters and owner mappings, as temporary tables."""
    conn.execute("DROP TABLE IF EXISTS temp.dash_params")
    conn.execute("CREATE TEMP TABLE dash_params(start_ms INTEGER, end_ms INTEGER)")
    conn.execute("INSERT INTO dash_params VALUES (?, ?)", (win["start_ms"], win["end_ms"]))
    # executescript commits an enclosing read snapshot before running its statements.
    pending = ''
    for line in SQL.read_text().splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            conn.execute(pending)
            pending = ''
    if pending.strip():
        raise ValueError('unterminated holder SQL')
