"""`obs index` and `obs index-state`: index harness transcripts, print retention readiness."""

import json
import os
from pathlib import Path
import sqlite3
import time

from obs import decoder
from obs.decoder import DecoderError
from obs.harness import stores
from obs.index import db
from obs.index import lock
from obs.index import readiness
from obs.collect import pipeline
from obs.commands import _output
from obs.harness import metadata
from obs import state


CHECKOUT = Path(__file__).resolve().parents[3]
REPLAY_ERROR_SAMPLE = 20


def _sample_paths(paths: list[str], limit: int = REPLAY_ERROR_SAMPLE) -> str:
    if len(paths) <= limit:
        return ", ".join(paths)
    return f"{', '.join(paths[:limit])} (+{len(paths) - limit} more)"


def _replay_refusal(report: dict) -> tuple[str, str] | None:
    unresolved = [item["path"] for entry in report.get("replay", ())
                  for item in entry["refused"]
                  if item["reason"] in ("ambiguous_relocation", "relocation_path_unavailable")]
    if unresolved:
        return ("replay_unresolved",
                "Could not resolve relocated files for: " + _sample_paths(unresolved))
    diverged = [item["path"] for entry in report.get("replay", ())
                for item in entry["refused"] if item["reason"] == "diverged"]
    if diverged:
        return ("replay_diverged",
                f"{len(diverged)} archive copies differ from the bytes obs indexed: "
                + _sample_paths(diverged))
    return None


def run(args, mode: str) -> int:
    if args.command == "index-state":
        try:
            conn = db.open_index_readonly(state.state_dir(args))
        except ValueError as error:
            return _output.fail(mode, "index_unavailable", str(error))
        except (OSError, sqlite3.Error) as error:
            # A file that is not a database fails open_index_readonly's version query.
            return _output.fail(mode, "index_state_failed", str(error))
        try:
            # Keep the naming batch and readiness rows in the same recorded snapshot.
            with db.read_snapshot(conn):
                # Filename claims come from the reader profile, which agy and pi lack.
                files = [dict(zip(('path', 'harness', 'read_path'), row)) for row in
                         conn.execute('SELECT path, harness, read_path FROM files')
                         if row[1] in stores.READER_HARNESSES]
                roots = stores.configured_roots(os.environ, harnesses=stores.READER_HARNESSES)
                claims = decoder.filename_claims(os.environ, CHECKOUT, files, roots=roots,
                                                harnesses=stores.READER_HARNESSES)
                payload = readiness.state(conn, time.time_ns() // 1_000_000, filename_claims=claims)
        except (OSError, sqlite3.Error, ValueError, DecoderError) as error:
            return _output.fail(mode, "index_state_failed", str(error))
        finally:
            conn.close()
        print(json.dumps(payload) if mode == "json" else readiness.render(payload))
        return 0
    if args.replay and (args.project is not None or args.harness is not None):
        return _output.fail(mode, "replay_invalid", "--replay excludes --project and --harness")
    try:
        state_dir = state.state_dir(args)
        declarations = metadata.declarations(os.environ, CHECKOUT)
        harnesses = [args.harness] if args.harness is not None else list(stores.HARNESSES)
        report = pipeline.run(state_dir, os.environ, harnesses, args.project, args.full,
                            time.time_ns() // 1_000_000, replay=args.replay, declarations=declarations)
    except lock.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except pipeline.ReplayInvalid as error:
        return _output.fail(mode, "replay_invalid", str(error))
    except (OSError, ValueError, sqlite3.Error, DecoderError) as error:
        return _output.fail(mode, "index_failed", str(error))
    refusal = _replay_refusal(report)
    if report["names"]["status"] == "error":
        if mode == "json":
            print(json.dumps(report))
            if refusal is not None:
                return _output.fail(mode, *refusal)
            return 1
        if refusal is not None:
            _output.fail(mode, *refusal)
        return _output.fail(mode, "index_failed", report["names"]["error"])
    if mode == "json":
        print(json.dumps(report))
    elif "replay" in report:
        for entry in report["replay"]:
            print(f"replay {entry['harness']} {entry['archive']} -> {entry['as']}: "
                  + " ".join(f"{key}={entry[key]}" for key in
                             ("scanned", "live", "adopted", "unchanged", "reparsed", "appended"))
                  + f" refused={len(entry['refused'])} rows={entry['rows']} bytes={entry['bytes']}")
            for item in entry["refused"]:
                print(f"  refused {item['reason']} {item['path']}")
        print(f"sessions resolved={report['sessions']['resolved']} "
              f"unresolved={report['sessions']['unresolved']} "
              f"superseded={report['superseded']}")
    else:
        print("harness       files  indexed  unchanged  rows  bytes  gaps")
        for harness, counts in report["files"].items():
            gaps = (counts["partial_tails"] + counts["malformed"]
                    + counts["missing_usage"] + counts["unowned_injections"]
                    + counts.get("unresolved_response_origins", 0)
                    + counts.get("conflicting_response_ids", 0))
            print(f"{harness:13} {counts['indexed'] + counts['unchanged']:5} "
                  f"{counts['indexed']:8} {counts['unchanged']:10} "
                  f"{counts['rows']:5} {counts['bytes']:6} {gaps:5}")
        print(f"sessions resolved={report['sessions']['resolved']} "
              f"unresolved={report['sessions']['unresolved']} "
              f"superseded={report['superseded']} "
              f"overlapping_live_sessions={report['overlapping_live_sessions']}"
              + (f" codex_duplicate_threads={report['files']['codex']['duplicate_threads']}"
                 if "codex" in report["files"] else ""))
        print("skills " + " ".join(
            f"{harness}={report['skills']['coverage'][harness]}:"
            f"{counts['skill_calls_total']}"
            f"/history_without_skills={counts['history_without_skills']}"
            for harness, counts in report["files"].items()))
        print("effort " + " ".join(
            f"{harness}={counts['effort_known']}:{counts['effort_unknown']}"
            f"/history_without_effort={counts['history_without_effort']}"
            for harness, counts in report["files"].items()))
        print("coverage " + " ".join(
            f"{harness}/history_without_coverage={counts['history_without_coverage']}"
            for harness, counts in report["files"].items()))
        print("hooks " + " ".join(
            f"{harness}={counts['hook_injections_total']}"
            f":{counts['hook_injections_without_source']}"
            f"/history_without_source={counts['history_without_source']}"
            for harness, counts in report["files"].items()))
        print("turn_ends " + " ".join(
            f"{harness}={counts['turn_ends_total']}"
            f"/history_without_turn_ends={counts['history_without_turn_ends']}"
            for harness, counts in report["files"].items()))
        print("outcomes " + " ".join(
            f"{harness}={counts['commands_total']}"
            f"/unattributed={counts['commands_unattributed']}"
            f"/ambiguous={counts['commands_ambiguous']}"
            f"/late_event_unmatched={counts['late_event_unmatched']}"
            f"/history_without_outcomes={counts['history_without_outcomes']}"
            for harness, counts in report["files"].items()))
        for harness, counts in report["files"].items():
            print(f"evidence {harness} role_unknown={counts['role_unknown']} "
                  f"mirrors_skipped={counts['mirrors_skipped']} "
                  f"side_input_redecodes={counts['side_input_redecodes']} "
                  f"nonhuman_user_events={json.dumps(counts['nonhuman_user_events'], sort_keys=True)}")
        print("tasks " + " ".join(
            f"{key}={value}" for key, value in report["tasks"].items()))
        tt = report['tt']
        source = tt['source']
        print(f"tt bytes={tt['bytes']} rows={tt['rows']} runs={tt['runs']} "
              f"usable_keys={tt['usable_session_runs']} roots={tt['root_matches']} "
              f"missing={int(source['missing'])} partial={int(source['partial_tail'])} "
              f"malformed={source['counts']['malformed']}")
        environment = report['environment']
        print(f"environment status={environment['status']} load={environment['load']['status']}"
              + (f" records={environment['load']['records']}" if environment['load']['status'] == 'loaded' else ''))
    if refusal is not None:
        return _output.fail(mode, *refusal)
    return 0
