"""The SQL views a report reads, applied to one connection, and the staged turn ownership
frozen once for the views that share it."""

import contextlib
from pathlib import Path
import re
import sqlite3

from obs.harness import metadata, usage
from obs.views import context


VIEWS = Path(__file__).parent / 'sql'
# Days a documentation-review finding stays unresolved before `doc_findings` lists it. It
# matches ops's doc-review overdue_days default (a selected review not run in that long is
# overdue) and is set only here: the view reads it from report_params, and the dashboard
# carries it in its doc_findings table for the summary and the page.
DOC_FINDINGS_DAYS = 14
# The task evidence version (join.EVIDENCE_VERSION) whose derivation first stored what each
# task-record report reads: 4 the recurrence schedule, 14 the doc_review events with their
# rulings, and 10 the defer date. A record kept at an older version by a held or failed
# re-read lacks some or all of it and drops out of the report silently, so the report counts
# such records as `stale_records`.
EVIDENCE_SINCE = {'recurrences': 4, 'doc_findings': 14, 'revisits': 10}

FROZEN = 'turn_owners_frozen'
OWNER_STAGES = VIEWS / 'staged' / 'turn_owners.sql'
# The temp table of the sessions whose responses the session-dependent stages resolve.
OWNER_SESSIONS = 'owner_sessions'
# The stages that depend on no set of sessions, in the order the file creates them first.
OWNER_INPUT_STAGES = ('owner_windows', 'owner_stage_intervals', 'owner_ancestry',
                      'owner_session_keys', OWNER_SESSIONS)
# The indexes the windows-first read of a set needs, created right after the stage they
# index. Not stage statements: owner_stages() lists only the CREATE TEMP TABLE statements.
OWNER_INDEXES = {
    'owner_windows': {'owner_windows_by_key': 'session_key'},
    'owner_session_keys': {'owner_session_keys_by_session': 'harness, session_id'},
}

# The sessions a task's subtree can own responses in: those a window of the task or of a
# descendant names, and their subagents, which inherit those windows. Every other session's
# responses belong to other tasks or to none. The copies of a session decide its parent and
# subagent flag as owner_session_keys does: any copy will do.
TASK_SESSIONS = """
    WITH RECURSIVE members(task_id) AS (
      SELECT ?
      UNION
      SELECT child.task_id FROM members m JOIN task_records child ON child.parent = m.task_id
    ), held AS MATERIALIZED (
      SELECT DISTINCT session_key FROM task_windows
      WHERE task_id IN (SELECT task_id FROM members)
    ), keys AS MATERIALIZED (
      SELECT DISTINCT harness, session_id, harness || ':' || session_id AS session_key,
             parent_session, subagent
      FROM sessions
    ), named AS MATERIALIZED (
      SELECT DISTINCT k.harness, k.session_id FROM held h JOIN keys k ON k.session_key = h.session_key
    )
    SELECT harness, session_id FROM named
    UNION
    SELECT child.harness, child.session_id FROM named n
    JOIN keys child ON child.harness = n.harness AND child.parent_session = n.session_id
     AND child.subagent = 1
    ORDER BY 1, 2
"""


def owner_stages():
    """The statements of the staged ownership resolution, in order, and the temp tables they
    create. The last statement creates FROZEN."""
    statements, pending = [], ''
    for line in OWNER_STAGES.read_text().splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statements.append(pending.strip())
            pending = ''
    if pending.strip():
        raise ValueError(f'{OWNER_STAGES.name}: unterminated statement')
    tables = [re.match(r'(?:--[^\n]*\n|\s)*CREATE TEMP TABLE (\w+) AS', statement).group(1)
              for statement in statements]
    if tables[-1] != FROZEN:
        raise ValueError(f'{OWNER_STAGES.name} must end by creating {FROZEN}')
    if tuple(tables[:len(OWNER_INPUT_STAGES)]) != OWNER_INPUT_STAGES:
        raise ValueError(f'{OWNER_STAGES.name} must begin with the input stages {OWNER_INPUT_STAGES}')
    return statements, tables


def _create_stage(conn, statement, table):
    conn.execute(statement)
    for name, columns in OWNER_INDEXES.get(table, {}).items():
        conn.execute(f'CREATE INDEX temp.{name} ON {table}({columns})')


def _drop_stages(conn, tables):
    for table in tables:
        conn.execute(f'DROP TABLE IF EXISTS temp.{table}')


def owner_inputs(conn, *, declarations):
    """Register the dispatch function and create the stages that depend on no set of
    sessions (OWNER_INPUT_STAGES), OWNER_SESSIONS holding every session. They stay in place
    for owner_rows."""
    # Availability describes what the decoder reads, independently of OBS ownership rules.
    prompts = metadata.dispatch_availability(declarations)
    conn.create_function('obs_dispatch_prompts', 1, lambda harness: prompts[harness])
    statements, tables = owner_stages()
    for statement, table in zip(statements, tables):
        if table in OWNER_INPUT_STAGES:
            _create_stage(conn, statement, table)


def owner_rows(conn, sessions=None):
    """Resolve the responses whose canonical turn copy belongs to `sessions`, an iterable
    of (harness, session_id), or of every session when it is None, into FROZEN. Needs
    owner_inputs; drops an earlier run's session-dependent tables first, so it can run again
    on the same connection. OWNER_SESSIONS is created by its own stage statement in both
    forms, so a set and every session run the same statements."""
    statements, tables = owner_stages()
    _drop_stages(conn, [t for t in tables if t not in OWNER_INPUT_STAGES])
    conn.execute(f'DROP TABLE temp.{OWNER_SESSIONS}')
    conn.execute(statements[tables.index(OWNER_SESSIONS)])
    if sessions is not None:
        conn.execute(f'DELETE FROM temp.{OWNER_SESSIONS}')
        conn.executemany(f'INSERT INTO temp.{OWNER_SESSIONS} (harness, session_id) VALUES (?, ?)',
                         sorted(set(map(tuple, sessions))))
    for statement, table in zip(statements, tables):
        if table not in OWNER_INPUT_STAGES:
            _create_stage(conn, statement, table)


def release_owner_stages(conn):
    """Drop every stage table except FROZEN, with the indexes on them."""
    _, tables = owner_stages()
    _drop_stages(conn, tables[:-1])


def freeze_turn_owners(conn, *, declarations, sessions=None):
    """Resolve `turn_owners` once, stage by stage, into a temp table and read it through a
    view of that name, so `task_turns`, `cost` and every diagnostic share one resolution; there is no unfrozen `turn_owners`: as one statement the
    resolution exceeds SQLite's nesting limit (views/staged/turn_owners.sql). It reads
    neither report_params nor dash_params. `sessions`, an iterable of (harness, session_id),
    limits the rows to the responses whose canonical turn copy belongs to one of them; None
    resolves every session. Freezing twice is a bug: the `turn_owners` view marks a freeze,
    whichever table it reads."""
    if conn.execute("SELECT 1 FROM temp.sqlite_master WHERE type = 'view' AND name = 'turn_owners'").fetchone():
        raise RuntimeError('turn_owners is already frozen')
    _, tables = owner_stages()
    try:
        owner_inputs(conn, declarations=declarations)
        owner_rows(conn, sessions)
        release_owner_stages(conn)
        conn.execute(f'CREATE TEMP VIEW turn_owners AS SELECT * FROM {FROZEN}')
    except BaseException as error:
        # A partial freeze leaves nothing behind, so the next freeze can run. The freeze's
        # error is the one that surfaces: a drop that fails is attached to it as a note.
        indexes = [('INDEX', name) for table in tables for name in OWNER_INDEXES.get(table, {})]
        for kind, name in indexes + [('TABLE', table) for table in tables] + [('VIEW', 'turn_owners')]:
            try:
                conn.execute(f'DROP {kind} IF EXISTS temp.{name}')
            except Exception as cleanup_error:
                error.add_note(f'freeze cleanup could not drop {name}: {cleanup_error!r}')
        raise


def task_sessions(conn, task_id):
    """The (harness, session_id) of every session whose responses the task or a descendant
    can own or share (TASK_SESSIONS). A freeze for this set gives the subtree the rows a
    full freeze does: each response still meets every window open in its session, whichever
    task holds it. Empty for a task no window names. Needs apply_views."""
    return conn.execute(TASK_SESSIONS, (task_id,)).fetchall()


def thaw_turn_owners(conn):
    """Drop the frozen `turn_owners`; it reads as a missing table until the next freeze."""
    try:
        conn.execute('DROP VIEW IF EXISTS temp.turn_owners')
    except BaseException as error:
        try:
            conn.execute(f'DROP TABLE IF EXISTS temp.{FROZEN}')
        except Exception as cleanup_error:
            error.add_note(f'thaw cleanup could not drop {FROZEN}: {cleanup_error!r}')
        raise
    conn.execute(f'DROP TABLE IF EXISTS temp.{FROZEN}')


@contextlib.contextmanager
def frozen_turn_owners(conn, *, declarations, sessions=None):
    """Freeze `turn_owners` for the block, for `sessions` or for every session when it is
    None (freeze_turn_owners), then thaw it. The block's error is the one that
    surfaces: a thaw that fails after it is attached to it as a note rather than replacing it."""
    freeze_turn_owners(conn, declarations=declarations, sessions=sessions)
    try:
        yield
    except BaseException as error:
        try:
            thaw_turn_owners(conn)
        except Exception as thaw_error:
            error.add_note(f'thaw_turn_owners also failed: {thaw_error!r}')
            for note in getattr(thaw_error, '__notes__', ()):
                error.add_note(note)
        raise
    thaw_turn_owners(conn)


def apply_views(conn, project=None, harness=None, since_ms=None, task_id=None, now_ms=None,
                any_status=False, *, declarations=None):
    """`any_status`: the cost view selects every task, not only closed ones (the outcome
    report's whole-task cost of a reopened task still in progress). A frozen `turn_owners`
    is not a view file and survives this.

    `declarations` tells the views which token counters a harness does not record. The
    cache, calibration and cost views (and the context views, through calibration) read
    it as `obs_usage_absent`; without it they fail at use, never read a stored 0 as a
    measurement. It stays registered on the connection across later calls."""
    context.register(conn)
    if declarations is not None:
        absent = usage.absent(declarations)
        known = set(declarations)

        def _usage_absent(name, column):
            if name not in known:
                raise ValueError(f'unknown harness {name!r}')
            return int((name, column) in absent)

        conn.create_function('obs_usage_absent', 2, _usage_absent, deterministic=True)
    conn.execute('DROP TABLE IF EXISTS temp.report_params')
    conn.execute('CREATE TEMP TABLE report_params(project, harness, since_ms, task_id, now_ms, any_status, '
                 'doc_findings_days)')
    conn.execute('DELETE FROM report_params')
    conn.execute('INSERT INTO report_params VALUES (?, ?, ?, ?, ?, ?, ?)',
                 (project, harness, since_ms, task_id, now_ms, int(any_status), DOC_FINDINGS_DAYS))
    for path in sorted(VIEWS.glob('*.sql')):
        conn.execute(f'DROP VIEW IF EXISTS temp.{path.stem}')
        conn.execute(context.statement(path.read_text()))


def stale_records(conn, name):
    """Present task records, in the applied project scope, indexed before the evidence the
    task-record report `name` reads (EVIDENCE_SINCE)."""
    return conn.execute(
        'SELECT COUNT(*) FROM task_records t CROSS JOIN report_params p '
        'WHERE t.missing_since_ms IS NULL AND t.evidence_version < ? '
        'AND (p.project IS NULL OR t.project = p.project)', (EVIDENCE_SINCE[name],)).fetchone()[0]
