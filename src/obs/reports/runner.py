"""Database-only reports; filters and SQL views live only for this connection."""

import json
import os
import shutil
import statistics
import time

from obs import quiet_hours
from obs.reports import _hooks
from obs.reports import _failure_modes
from obs.reports import interruptions
from obs.reports import quiet as quiet_report
from obs.timing import tt_report
from obs.views import apply
from obs.views import table


# Views `run_view` serves that the CLI does not list: `outputs` waits on ops' cli.toml
# (obs-3f3dc1).
INTERNAL_VIEWS = ('sessions_summary', 'outputs', 'interruptions')
# Reports whose views read which token counters a harness records, or its turn owners.
DECLARED_VIEWS = ('context', 'growth', 'cache', 'calibration', 'cost', 'tests', 'failures')
PUBLIC_VIEWS = ('context', 'growth', 'cache', 'calibration', 'skills', 'cost', 'quiet', 'hooks', 'tests', 'failures',
                'recurrences', 'revisits', 'doc_findings', 'curation', 'long_doing', 'profile', 'usage-trend', 'trace', 'lore-context')
PROJECT_ONLY_VIEWS = ('recurrences', 'revisits', 'doc_findings', 'curation', 'long_doing')

COST_DIAGNOSTICS = {
    'unstamped_transitions': """
        SELECT COUNT(*) AS count FROM task_events e
        JOIN task_records t USING (task_id) CROSS JOIN report_params p
        WHERE e.kind IN ('start', 'resume', 'park', 'close') AND e.session_key IS NULL
          AND (p.project IS NULL OR t.project = p.project)
          AND p.harness IS NULL
          AND (p.since_ms IS NULL OR e.at_ms >= p.since_ms)
    """,
    'ambiguous_closes': """
        SELECT COUNT(*) AS count FROM task_events e
        JOIN task_records t USING (task_id) CROSS JOIN report_params p
        WHERE e.kind = 'close' AND e.detail = 'ambiguous'
          AND (p.project IS NULL OR t.project = p.project)
          AND (p.harness IS NULL OR e.session_key LIKE p.harness || ':%')
          AND (p.since_ms IS NULL OR e.at_ms >= p.since_ms)
    """,
    'keys_without_sessions': """
        SELECT e.session_key, COUNT(*) AS events FROM task_events e
        JOIN task_records t USING (task_id) CROSS JOIN report_params p
        WHERE e.session_key IS NOT NULL
          AND (p.project IS NULL OR t.project = p.project)
          AND (p.harness IS NULL OR e.session_key LIKE p.harness || ':%')
          AND (p.since_ms IS NULL OR e.at_ms >= p.since_ms)
          -- NOT IN reads the session keys once for the statement; both sides are non-null.
          -- No index serves harness || ':' || session_id, so a lookup per event scanned
          -- every session (obs-ce8d92), as the dashboard's copy of this rule once did.
          AND e.session_key NOT IN (SELECT s.harness || ':' || s.session_id FROM sessions s)
        GROUP BY e.session_key ORDER BY e.session_key
    """,
    'unattributed_turns': """
        WITH owned AS MATERIALIZED (
          SELECT DISTINCT harness, response_id FROM turn_owners
        ), named AS MATERIALIZED (
          SELECT session_key FROM task_windows
          UNION
          SELECT child.harness || ':' || child.session_id
          FROM task_windows w JOIN sessions parent
            ON w.session_key = parent.harness || ':' || parent.session_id
          JOIN sessions child
            ON child.subagent = 1 AND child.harness = parent.harness
           AND child.parent_session = parent.session_id
        )
        SELECT t.harness || ':' || t.session_id AS session_key, COUNT(*) AS turns,
               SUM(t.context_tokens) AS context_tokens, SUM(t.cached_tokens) AS cached_tokens,
               SUM(t.uncached_tokens) AS uncached_tokens, SUM(t.output_tokens) AS output_tokens
        FROM turns_unique t JOIN sessions s
          ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
        CROSS JOIN report_params p
        WHERE (p.project IS NULL OR s.project = p.project)
          AND (p.harness IS NULL OR t.harness = p.harness)
          AND (p.since_ms IS NULL OR t.at_ms >= p.since_ms)
          AND NOT EXISTS (SELECT 1 FROM owned o
                          WHERE o.harness = t.harness AND o.response_id = t.response_id)
          AND EXISTS (SELECT 1 FROM named n
                      WHERE n.session_key = t.harness || ':' || t.session_id)
        GROUP BY t.harness, t.session_id ORDER BY session_key
    """,
    'unjoined_sessions': """
        WITH owned AS MATERIALIZED (
          SELECT DISTINCT harness, response_id FROM turn_owners
        ), named AS MATERIALIZED (
          SELECT session_key FROM task_windows
          UNION
          SELECT child.harness || ':' || child.session_id
          FROM task_windows w JOIN sessions parent
            ON w.session_key = parent.harness || ':' || parent.session_id
          JOIN sessions child
            ON child.subagent = 1 AND child.harness = parent.harness
           AND child.parent_session = parent.session_id
        )
        SELECT t.harness || ':' || t.session_id AS session_key, COUNT(*) AS turns,
               SUM(t.context_tokens) AS context_tokens, SUM(t.cached_tokens) AS cached_tokens,
               SUM(t.uncached_tokens) AS uncached_tokens, SUM(t.output_tokens) AS output_tokens
        FROM turns_unique t JOIN sessions s
          ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
        CROSS JOIN report_params p
        WHERE (p.project IS NULL OR s.project = p.project)
          AND (p.harness IS NULL OR t.harness = p.harness)
          AND (p.since_ms IS NULL OR t.at_ms >= p.since_ms)
          AND NOT EXISTS (SELECT 1 FROM owned o
                          WHERE o.harness = t.harness AND o.response_id = t.response_id)
          AND NOT EXISTS (SELECT 1 FROM named n
                          WHERE n.session_key = t.harness || ':' || t.session_id)
        GROUP BY t.harness, t.session_id ORDER BY session_key
    """,
    'concurrency': """
        -- turn_owners rows carry their turn's file, session, time and tokens, so this needs
        -- no second pass over turns_unique; one response is counted once.
        WITH resolved AS MATERIALIZED (
          SELECT harness, response_id, MIN(file_id) AS file_id, MIN(session_id) AS session_id,
                 MIN(at_ms) AS at_ms, MIN(uncached_tokens) AS uncached_tokens,
                 MIN(output_tokens) AS output_tokens,
                 MIN(ownership) AS ownership, MIN(cause) AS cause
          FROM turn_owners WHERE ownership IN ('prompt', 'shared')
          GROUP BY harness, response_id
        )
        SELECT r.ownership, r.cause, COUNT(*) AS turns,
               SUM(r.uncached_tokens) AS uncached_tokens, SUM(r.output_tokens) AS output_tokens
        FROM resolved r JOIN sessions s
          ON s.file_id = r.file_id AND s.harness = r.harness AND s.session_id = r.session_id
        CROSS JOIN report_params p
        WHERE (p.project IS NULL OR s.project = p.project)
          AND (p.harness IS NULL OR r.harness = p.harness)
          AND (p.since_ms IS NULL OR r.at_ms >= p.since_ms)
        GROUP BY r.ownership, r.cause
    """,
}

# `unattributed_turns` for the sessions of one task, given as a JSON array of [harness,
# session_id] pairs (apply.task_sessions): the global statement's rows for those sessions.
# A window names each of them or its parent, so it needs no `named` step. The sessions drive
# the read of turns, which the global statement scans whole.
TASK_UNATTRIBUTED_TURNS = """
    WITH scope AS MATERIALIZED (
      SELECT value ->> 0 AS harness, value ->> 1 AS session_id FROM json_each(?)
    ), owned AS MATERIALIZED (
      SELECT DISTINCT harness, response_id FROM turn_owners
    )
    SELECT t.harness || ':' || t.session_id AS session_key, COUNT(*) AS turns,
           SUM(t.context_tokens) AS context_tokens, SUM(t.cached_tokens) AS cached_tokens,
           SUM(t.uncached_tokens) AS uncached_tokens, SUM(t.output_tokens) AS output_tokens
    FROM scope k CROSS JOIN turns_unique t ON t.harness = k.harness AND t.session_id = k.session_id
    JOIN sessions s
      ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
    CROSS JOIN report_params p
    WHERE (p.project IS NULL OR s.project = p.project)
      AND (p.harness IS NULL OR t.harness = p.harness)
      AND (p.since_ms IS NULL OR t.at_ms >= p.since_ms)
      AND NOT EXISTS (SELECT 1 FROM owned o
                      WHERE o.harness = t.harness AND o.response_id = t.response_id)
    GROUP BY t.harness, t.session_id ORDER BY session_key
"""

# Report the causes of a shared response in this order.
CAUSES = ('controller', 'prompt_names_several', 'prompt_names_unopened', 'prompt_names_none',
          'no_prompt', 'prompt_unavailable')


def concurrency(rows):
    """The `concurrency` diagnostic: each response that met unrelated windows, once, by how
    it was resolved. An unknown cause is a view bug and fails here."""
    figures = lambda row=None: {key: (row[key] if row else 0)
                                for key in ('turns', 'uncached_tokens', 'output_tokens')}
    shared = {**figures(), 'by_cause': {cause: figures() for cause in CAUSES}}
    out = {'prompt': figures(), 'shared': shared}
    for row in rows:
        if row['ownership'] == 'prompt':
            out['prompt'] = figures(row)
            continue
        if row['cause'] not in CAUSES:
            raise ValueError(f"unknown shared cause {row['cause']!r}")
        shared['by_cause'][row['cause']] = figures(row)
        for key in ('turns', 'uncached_tokens', 'output_tokens'):
            shared[key] += row[key]
    return out


def _dicts(conn, sql, parameters=()):
    cursor = conn.execute(sql, parameters)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _cost(conn, task_id, declarations):
    """The cost rows and their diagnostics. For one task, ownership is resolved only for the
    sessions its subtree can own responses in, and the three owner diagnostics cover those
    sessions: `concurrency` through the frozen rows, `unattributed_turns` by its own
    statement, and `unjoined_sessions` with none, since a window names each session or its
    parent."""
    sessions = None if task_id is None else apply.task_sessions(conn, task_id)
    with apply.frozen_turn_owners(conn, declarations=declarations, sessions=sessions):
        rows = _dicts(conn, 'SELECT * FROM cost')
        diagnostics = {}
        for name, query in COST_DIAGNOSTICS.items():
            if sessions is not None and name == 'unjoined_sessions':
                diagnostics[name] = []
            elif sessions is not None and name == 'unattributed_turns':
                diagnostics[name] = _dicts(conn, TASK_UNATTRIBUTED_TURNS, (json.dumps(sessions),))
            elif name == 'concurrency':
                diagnostics[name] = concurrency(_dicts(conn, query))
            elif name in ('unstamped_transitions', 'ambiguous_closes'):
                diagnostics[name] = conn.execute(query).fetchone()[0]
            else:
                diagnostics[name] = _dicts(conn, query)
    return {'rows': rows, 'diagnostics': diagnostics}


def run_view(conn, name, project=None, harness=None, since_ms=None, now_ms=None,
             task_id=None, until_ms=None, *, handoff=None, declarations=None):
    """Specialized report assembly is handled above this layer in commands.report."""
    if name not in (*PUBLIC_VIEWS, *INTERNAL_VIEWS):
        raise ValueError(f'unknown report {name!r}')
    if name == 'curation':
        raise ValueError('curation is assembled by commands.report')
    if name == 'profile':
        raise ValueError('profile is assembled by commands.report.profile')
    if name == 'usage-trend':
        raise ValueError('usage-trend is assembled by commands.report')
    if name == 'trace':
        raise ValueError('trace is assembled by commands.report')
    if task_id is not None and name not in ('cost', 'quiet', 'tests', 'profile'):
        raise ValueError('--task is only valid for the cost, quiet, tests and profile reports')
    if until_ms is not None and name not in ('hooks', 'interruptions'):
        raise ValueError('--until is only valid for the hooks report or interruptions report')
    if name in PROJECT_ONLY_VIEWS and (harness is not None or since_ms is not None):
        raise ValueError(f'the {name} report takes --project only')
    if name == 'hooks':
        return _hooks.report(conn, project, harness, since_ms, until_ms, handoff=handoff)
    if name == 'interruptions':
        return interruptions.report(conn, project=project, harness=harness,
                                          since_ms=since_ms, until_ms=until_ms, handoff=handoff)
    if name in DECLARED_VIEWS and declarations is None:
        raise ValueError(f'{name} requires harness declarations')
    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    apply.apply_views(conn, project, harness, since_ms, task_id, now_ms, declarations=declarations)
    if name == 'tests':
        with apply.frozen_turn_owners(conn, declarations=declarations):
            return tt_report.report(conn, project, harness, since_ms, task_id, declarations=declarations)
    if name == 'failures':
        with apply.frozen_turn_owners(conn, declarations=declarations):
            return _failure_modes.report(conn, project, harness, since_ms)
    if name == 'quiet':
        return quiet_report.assemble(conn)
    if name == 'cost':
        return _cost(conn, task_id, declarations)
    cursor = conn.execute(f'SELECT * FROM {name}')
    keys = [column[0] for column in cursor.description]
    rows = [dict(zip(keys, row)) for row in cursor]
    if name in apply.EVIDENCE_SINCE:
        return {'rows': rows, 'diagnostics': {'stale_records': apply.stale_records(conn, name)}}
    if name == 'sessions_summary':
        quiet = quiet_hours.quiet_config(os.environ)
        for row in rows:
            masked = [quiet_hours.awake(a / 1000, b / 1000, quiet) for a, b in json.loads(row.pop('waits'))]
            row['stalls'] = sum(wait > 600 for wait in masked) if row['start_ms'] is not None else 0
            row['wait_median_s'] = round(statistics.median(masked)) if masked and row['start_ms'] is not None else None
            row['span_awake_hours'] = (quiet_hours.awake(row['start_ms'] / 1000, row['end_ms'] / 1000, quiet) / 3600
                                       if row['start_ms'] is not None else 0.0)
    return rows


def render(rows, *, width=None):
    """A report payload as text, by its shape; rows fall through to the plain table."""
    width = width if width is not None else shutil.get_terminal_size((100, 0)).columns
    def aligned(data):
        return table.table(data, width=width)

    if isinstance(rows, dict) and rows.get('view') == 'interruptions':
        return interruptions.render(rows)
    if isinstance(rows, dict) and rows.get('view') == 'failures':
        return _failure_modes.render(rows, width=width)
    if isinstance(rows, dict) and 'hooks' in rows:
        return _hooks.render(rows)
    if isinstance(rows, dict) and 'coverage' in rows and 'source' in rows:
        return tt_report.render(rows, aligned)
    if isinstance(rows, dict):
        body = aligned(rows['rows'])
        line = 'diagnostics ' + json.dumps(rows['diagnostics'], sort_keys=True,
                                           separators=(',', ':'))
        found = rows['diagnostics'].get('concurrency')
        if found:
            billed = lambda part: part['uncached_tokens'] + part['output_tokens']
            line += (f"\nconcurrency: prompt {found['prompt']['turns']}/{billed(found['prompt'])}, "
                     f"shared {found['shared']['turns']}/{billed(found['shared'])}")
        details = '\n'.join(table.wrap_lines(line.splitlines(), width))
        return f'{body}\n{details}' if body else details
    return aligned(rows)
