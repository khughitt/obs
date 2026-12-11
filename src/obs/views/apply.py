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
# task-record report reads: 4 the recurrence schedule, 5 the doc_review events, and 10 the
# defer date. A record
# kept at an older version by a held or failed re-read has none of it and drops out of the
# report silently, so the report counts such records as `stale_records`.
EVIDENCE_SINCE = {'recurrences': 4, 'doc_findings': 5, 'revisits': 10}

FROZEN = 'turn_owners_frozen'
OWNER_STAGES = VIEWS / 'staged' / 'turn_owners.sql'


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
    return statements, tables


def freeze_turn_owners(conn, *, declarations):
    """Resolve `turn_owners` once, stage by stage, into a temp table and read it through a
    view of that name, so `task_turns`, `cost` and every diagnostic share one resolution; there is no unfrozen `turn_owners`: as one statement the
    resolution exceeds SQLite's nesting limit (views/staged/turn_owners.sql). It reads
    neither report_params nor dash_params. Freezing twice is a bug."""
    if conn.execute('SELECT 1 FROM temp.sqlite_master WHERE name = ?', (FROZEN,)).fetchone():
        raise RuntimeError('turn_owners is already frozen')
    # Availability describes what the decoder reads, independently of OBS ownership rules.
    prompts = metadata.dispatch_availability(declarations)
    conn.create_function('obs_dispatch_prompts', 1, lambda harness: prompts[harness])
    statements, tables = owner_stages()
    try:
        for statement in statements:
            conn.execute(statement)
        for table in tables[:-1]:
            conn.execute(f'DROP TABLE temp.{table}')
        conn.execute(f'CREATE TEMP VIEW turn_owners AS SELECT * FROM {FROZEN}')
    except BaseException as error:
        # A partial freeze leaves nothing behind, so the next freeze can run. The freeze's
        # error is the one that surfaces: a drop that fails is attached to it as a note.
        for kind, name in [('TABLE', table) for table in tables] + [('VIEW', 'turn_owners')]:
            try:
                conn.execute(f'DROP {kind} IF EXISTS temp.{name}')
            except Exception as cleanup_error:
                error.add_note(f'freeze cleanup could not drop {name}: {cleanup_error!r}')
        raise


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
def frozen_turn_owners(conn, *, declarations):
    """Freeze `turn_owners` for the block, then thaw it. The block's error is the one that
    surfaces: a thaw that fails after it is attached to it as a note rather than replacing it."""
    freeze_turn_owners(conn, declarations=declarations)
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
