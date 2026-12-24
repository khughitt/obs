"""`obs report`: query a report view over the index."""

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from obs.index import db
from obs.reports import curation, interruptions
from obs.reports import lore_context, runner, trace, usage_trend
from obs.views import apply, calendar, style
from obs.commands import dates
from obs.commands import _output
from obs.decoder import DecoderError, pinned_revision
from obs.decoder.index import IndexClient
from obs.harness import stores
from obs.harness import metadata
from obs import state


def profile(conn, task_id, env, *, declarations):
    """The profile view of one task; `env` resolves its call targets. Other scope filters
    are the CLI's to refuse."""
    if task_id is None:
        raise ValueError('profile requires --task and rejects other scope filters')
    if env is None:
        raise ValueError('profile requires an env to resolve call targets')
    from obs.work import activity
    from obs.postmortem import task_profile
    apply.apply_views(conn, task_id=task_id, now_ms=time.time_ns() // 1_000_000,
                      declarations=declarations)
    snapshot = activity.load(conn)
    activity.resolve_calls(snapshot, conn, env)
    conn.execute('UPDATE temp.report_params SET now_ms = ?, any_status = 1',
                 (snapshot['as_of_ms'],))
    with apply.frozen_turn_owners(conn, declarations=declarations):
        return task_profile.assemble(conn,task_id,snapshot=snapshot, declarations=declarations)


def project_colors(env):
    """Each registered project's identity color as tasks JSON reports it; tasks owns the
    assignment, so a failed lookup fails the colored report rather than guessing."""
    try:
        done = subprocess.run(['tasks','projects','--json'],env=env,capture_output=True,
                              text=True,timeout=30,stdin=subprocess.DEVNULL,check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f'tasks projects failed: {error}') from error
    if done.returncode != 0:
        raise ValueError(f'tasks projects failed with exit {done.returncode}: {done.stderr.strip()}')
    try:
        return {row['prefix']:(row['color'],row['color_256']) for row in json.loads(done.stdout)['projects']
                if row.get('color') is not None}
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f'tasks projects returned an unexpected document: {error!r}') from error


def report_painter(args, env, stream):
    """Pretty report styling under the resolved color mode; JSON never reaches here."""
    enabled = style.color_enabled(stream,args.report_color)
    sizing = args.view == "curation" and style.text_sizing(env, stream, enabled=enabled)
    if not enabled:
        return style.PLAIN
    projects = args.view == "curation" or args.project is not None
    return style.Painter(enabled=True, truecolor=style.truecolor(env), sizing=sizing,
                         projects=project_colors(env) if projects else {})


def lore_roots(env):
    """Where Lore text lives: the registered lore checkout and the skill homes linked into it."""
    done = subprocess.run(['tasks', 'projects', '--paths', '--json'], env=env, capture_output=True, text=True,
                          timeout=30, stdin=subprocess.DEVNULL, check=False)
    if done.returncode != 0:
        raise ValueError(f'tasks projects failed with exit {done.returncode}: {done.stderr.strip()}')
    roots = [row['root'] for row in json.loads(done.stdout)['projects'] if row.get('prefix') == 'lore']
    if len(roots) != 1:
        raise ValueError('lore-context needs exactly one registered lore checkout')
    home = Path(env['HOME'])
    homes = [home / '.agents/skills', home / '.claude/skills', home / '.codex/skills']
    return sorted({os.path.realpath(path) for path in (roots[0], *homes) if os.path.exists(path)})


def lore_context_view(args, state_dir, env, *, now_ms):
    """Capture, replay or seal; only a capture opens the index and native stores."""
    if args.write_seal is not None:
        receipt = lore_context.load(args.receipt)
        value = lore_context.seal(receipt, json.loads(Path(args.seal_input).read_text()), now_ms)
        return {'view': 'lore-context-seal', **lore_context.write(args.write_seal, value)}
    if args.receipt is not None:
        receipt = lore_context.load(args.receipt)
        seal_value = None if args.seal is None else lore_context.load_seal(args.seal, receipt)
        return lore_context.report(receipt, seal_value=seal_value)
    capture_input = lore_context.check_input(json.loads(Path(args.capture_input).read_text()))
    before = None
    if args.before_receipt is not None:
        before_receipt = lore_context.load(args.before_receipt)
        before = {'sha256': lore_context.digest(before_receipt),
                  'seal': lore_context.load_seal(args.seal, before_receipt), 'receipt': before_receipt}
    roots = lore_roots(env)
    native_roots = stores.configured_roots(env, harnesses=('claude-code', 'codex'))
    conn = db.open_index_readonly(state_dir)
    try:
        with db.read_snapshot(conn), IndexClient(env, CHECKOUT, pinned_revision(CHECKOUT), roots=native_roots,
                                                 harnesses=stores.HARNESSES) as client:
            indexed_pi = {sid: True for (sid,) in conn.execute("SELECT session_id FROM sessions WHERE harness = 'pi'")}
            receipt = lore_context.capture(
                conn, since_ms=dates.since_ms(args.since), until_ms=dates.until_ms(args.until),
                capture_input=capture_input, read_native=lore_context.decoder_reader(client),
                lore_roots=roots, now_ms=now_ms, revisions=lore_context.revisions(CHECKOUT), before=before,
                band_root=capture_input.get('band_root'), indexed_pi=indexed_pi)
    finally:
        conn.close()
    written = lore_context.write(args.write_receipt, receipt)
    return {**lore_context.report(receipt), 'written': written}


def render(rows, *, compact=False, painter=style.PLAIN):
    """Specialized report payloads use their renderer; other views use runner.render."""
    if isinstance(rows,dict) and rows.get('view') == 'lore-context':
        return lore_context.render(rows)
    if isinstance(rows,dict) and rows.get('view') == 'lore-context-seal':
        return f"seal {rows['sha256']} {'written to' if rows['written'] else 'already at'} {rows['path']}"
    if isinstance(rows,dict) and rows.get('view') == 'usage-trend':
        return usage_trend.render(rows,compact=compact,painter=painter)
    if isinstance(rows,dict) and rows.get('view') == 'profile':
        from obs.postmortem import task_profile
        return task_profile.render(rows)
    if isinstance(rows,dict) and rows.get('view') == 'trace':
        return trace.render(rows)
    return runner.render(rows)


CHECKOUT = Path(__file__).resolve().parents[3]


def run(args, mode: str) -> int:
    try:
        declarations = (metadata.declarations(os.environ, CHECKOUT)
                        if args.view in (*runner.DECLARED_VIEWS, 'profile', 'usage-trend', 'trace') else None)
        state_dir = state.state_dir(args)
        painter = (report_painter(args, os.environ, sys.stdout)
                   if mode == "pretty" and args.view in ("usage-trend", "curation") else style.PLAIN)
        if args.view == "curation":
            rows = curation.collect(args.project, os.environ, sort=args.sort or "project",
                                    reverse=bool(args.reverse), limit=args.limit,
                                    overlays=not args.no_overlays)
            print(json.dumps(rows) if mode == "json" else curation.render(rows, painter=painter))
            return 0
        if args.view == "lore-context":
            rows = lore_context_view(args, state_dir, os.environ, now_ms=time.time_ns() // 1_000_000)
            print(json.dumps(rows) if mode == "json" else render(rows))
            return 0
        pause_view = args.view in ('hooks', 'interruptions')
        index_unavailable = False
        if pause_view:
            try:
                conn = db.open_index_readonly(state_dir)
            except ValueError:
                conn = None
                index_unavailable = True
        else:
            conn = (db.open_index_readonly(state_dir) if args.view in ("profile","usage-trend","trace","failures")
                    else db.open_index(state_dir))
        try:
            if args.view == "profile":
                with db.read_snapshot(conn):
                    rows = profile(conn,args.task,os.environ, declarations=declarations)
            elif args.view == "trace":
                with db.read_snapshot(conn):
                    rows = trace.report(conn, args.task, declarations=declarations)
            elif args.view == "usage-trend":
                now_ms=time.time_ns()//1_000_000
                tz=calendar.zone(os.environ)
                start=(calendar.window(now_ms,args.days,tz)['start_ms'] if args.days is not None
                       else dates.since_ms(args.since))
                with db.read_snapshot(conn):
                    rows=usage_trend.report(conn,start_ms=start,now_ms=now_ms,tz=tz,
                        project=args.project,harness=args.harness,bucket=args.bucket or 'day', declarations=declarations)
            else:
                start = dates.since_ms(args.since) if args.since else None
                end = dates.until_ms(args.until) if args.until else None
                handoff = interruptions.collect_handoff(
                    os.environ, harness=args.harness, since_ms=start, until_ms=end) if pause_view else None
                with (db.read_snapshot(conn) if (pause_view or args.view == 'failures') and conn is not None
                      else contextlib.nullcontext()):
                    rows = runner.run_view(conn, args.view, args.project, args.harness,
                                            since_ms=start, task_id=args.task, until_ms=end, handoff=handoff, declarations=declarations)
                if index_unavailable:
                    (rows['turn_pause'] if args.view == 'hooks' else rows)['diagnostics'].append(
                        {'reason': 'index_unavailable'})
        finally:
            if conn is not None:
                conn.close()
        print(json.dumps(rows) if mode == "json" else render(rows,compact=args.compact,painter=painter))
    except (OSError, ValueError, KeyError, sqlite3.Error, DecoderError) as error:
        return _output.fail(mode, "report_failed", _output.error_detail(error))
    return 0
