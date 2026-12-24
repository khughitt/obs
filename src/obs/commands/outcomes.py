"""`obs outcomes`: outcome measures and follow-up judgments."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess

from obs.evidence import followups
from obs.index import db
from obs.work import names
from obs.outcomes import overrides
from obs.outcomes import report
from obs.outcomes import skill_exposure
from obs.work import registry
from obs.work import task_records
from obs.commands import dates
from obs.commands import _output
from obs.decoder import DecoderError
from obs.harness import metadata
from obs import state


def _read_judgments_input(path: Path) -> list:
    """The judge's JSONL rows; a line that does not parse fails the read, naming the file and line."""
    rows = []
    with open(path) as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as error:
                raise ValueError(f"{path}:{number}: {error}") from error
    return rows


def show_task(task_id: str, checkout: str | None = None, *, canonical: str | None = None) -> dict:
    canonical = canonical or names.canonical_id(task_id, os.environ)
    cmd = (["tasks", "-C", checkout, "show", canonical]
           if checkout and not task_records.removed(checkout)
           else ["tasks", "show", canonical])
    shown = json.loads(subprocess.run(cmd, capture_output=True, text=True,
                                      check=True).stdout)["task"]
    if shown.get("id") != canonical:
        raise ValueError(f"tasks show {canonical} answered {shown.get('id')!r}: a tasks defect")
    return shown


def _flows_checkout(env) -> Path:
    checkout = registry.registry(env).get("flows")
    if checkout is None:
        raise ValueError("no flows checkout in the tasks project registry; "
                         "its history names the commit of each skill revision")
    return checkout


def _outcomes(args, mode: str) -> int:
    """`obs outcomes`: the report and the candidates export read the index only, and
    skill-exposure also reads transcripts and the flows history; judge appends to the
    private judgments file, which the next `obs index` folds in."""
    state_dir = state.state_dir(args)
    if args.outcomes_command == "judge":
        rows = _read_judgments_input(args.input)
        followups.load_judgments(state_dir, names.IDENTITY)   # an edited or torn file fails here, unchanged
        followups.append_judgments(state_dir, rows)
        payload = {"judged": len(rows)}
        print(json.dumps(payload) if mode == "json" else _output.render_kv(payload))
        return 0
    conn = db.open_index_readonly(state_dir)
    try:
        judgments = (followups.load_judgments(
            state_dir, lambda ids: names.canonical_ids(conn, ids, os.environ, names.Stats(), store=False))
            if args.outcomes_command == "candidates" else None)
        with db.read_snapshot(conn):
            if args.outcomes_command == "report":
                declarations = metadata.declarations(os.environ, CHECKOUT)
                found = report.report(conn, dates.since_ms(args.since) if args.since else None,
                                              args.project,
                                              until_ms=dates.until_ms(args.until) if args.until else None,
                                              cohort=args.cohort, unit_rows=args.units, declarations=declarations)
                print(json.dumps(found, sort_keys=True) if mode == "json" else report.render(found))
                return 0
            if args.outcomes_command == "overrides":
                found = overrides.report(conn, dates.since_ms(args.since) if args.since else None,
                                         args.project,
                                         until_ms=dates.until_ms(args.until) if args.until else None)
                print(json.dumps(found, sort_keys=True) if mode == "json" else overrides.render(found))
                return 0
            if args.outcomes_command == "skill-exposure":
                found = skill_exposure.report(conn, skill_exposure.history(_flows_checkout(os.environ)),
                                              dates.since_ms(args.since) if args.since else None, args.project,
                                              until_ms=dates.until_ms(args.until) if args.until else None)
                print(json.dumps(found, sort_keys=True) if mode == "json" else skill_exposure.render(found))
                return 0
            pairs = followups.candidates(conn, judgments)
            raw_ids = {task_id for pair in pairs for task_id in (pair["followup"], pair["concerned"])}
            canonicals = {task_id: names.canonical_id(task_id, os.environ) for task_id in sorted(raw_ids)}
            lookup_ids = raw_ids | set(canonicals.values())
            checkouts = (dict(conn.execute(
                f"SELECT task_id, checkout FROM task_records WHERE task_id IN ({','.join('?' * len(lookup_ids))})",
                tuple(lookup_ids))) if lookup_ids else {})
    finally:
        conn.close()
    shown: dict[str, dict] = {}

    def show(task_id: str) -> dict:
        canonical = canonicals[task_id]
        if canonical not in shown:
            checkout = checkouts.get(canonical) or checkouts.get(task_id)
            shown[canonical] = show_task(task_id, checkout, canonical=canonical)
        return shown[canonical]

    rows = followups.export(pairs, show)
    # The task text goes only to the path given, never into the index or the state dir.
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(fd, 0o600)
        handle.writelines(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    payload = {"candidates": len(rows), "out": str(args.out)}
    print(json.dumps(payload) if mode == "json" else _output.render_kv(payload))
    return 0


CHECKOUT = Path(__file__).resolve().parents[3]


def run(args, mode: str) -> int:
    try:
        return _outcomes(args, mode)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError, names.NamesError, DecoderError) as error:
        return _output.fail(mode, "outcomes_failed", _output.error_detail(error))
