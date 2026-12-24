"""Rehearse archive replay on real archived bytes, writing only to scratch places.

    python3 scripts/archive_replay_rehearsal.py <archive root> <source> [--sample N] [--seed S]

Samples transcripts from <archive root>/<source>, copies the same bytes into a scratch live
root and a scratch archive root, indexes the live root under a stale rehearsal stamp,
removes half the sample and indexes again, then runs the real `obs index --replay` twice.
Reads the archive and nothing under the live stores. Prints one JSON verdict; exit 0 only
when every check passes (1 on a failed check with JSON, 2 on usage error, 3 on a replay
subprocess failure)."""
import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from obs.index import db  # noqa: E402
from obs.collect import pipeline  # noqa: E402
from obs.harness import metadata
from obs.harness import stores  # noqa: E402

SOURCES = {"claude": "claude-code", "claude-work": "claude-code", "codex": "codex",
           "codex-archived": "codex", "codex-work": "codex"}
STAMP = "rehearsal-baseline"


def units(harness, source_dir):
    """Sampling units: a Claude session file with its subagent files, or a Codex rollout."""
    discovered = stores.discover(os.environ, ROOT, roots=[
        {"harness": harness, "path": str(source_dir)}])
    files = stores.discovered_files(discovered)
    if harness == "codex":
        # Sampling remains one rollout per unit; the producer owns enumeration.
        return [[path] for path in sorted(files)]
    parents = {}
    groups = {}
    for path, row in files.items():
        facts = row["path_facts"]
        if not facts["subagent"]:
            parents.setdefault(facts["session"], []).append(path)
            groups[path] = [path]
    for path, row in files.items():
        facts = row["path_facts"]
        if not facts["subagent"]:
            continue
        matches = [parent for parent in parents.get(facts["parent"], [])
                   if path.is_relative_to(parent.parent)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous normalized parent for {path}")
        if matches:
            groups[matches[0]].append(path)
    return [groups[parent][:1] + sorted(groups[parent][1:]) for parent in sorted(groups)]


def rows(state):
    conn = sqlite3.connect(f"file:{state / 'index.sqlite'}?mode=ro", uri=True)
    try:
        files = {path: rest for path, *rest in conn.execute(
            "SELECT path, file_id, indexed_schema, extractors, missing_since_ms, read_path, "
            "span_sha256, byte_offset FROM files")}
        counts = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in ("files", "sessions", "turns")]
        # Per file, not by uniqueness: a Codex fork legitimately holds its parent's session.
        sessions = {}
        for path, *identity in conn.execute(
                "SELECT f.path, s.harness, s.session_id, s.parent_session, s.subagent "
                "FROM sessions s JOIN files f ON f.file_id = s.file_id ORDER BY 1, 2, 3"):
            sessions.setdefault(path, []).append(identity)
        return files, counts, sessions
    finally:
        conn.close()


def replay(state, env, archive, live):
    out = subprocess.run([sys.executable, str(ROOT / "bin" / "obs"), "--state-dir", str(state),
                          "index", "--json", "--replay", str(archive), str(live)],
                         capture_output=True, text=True, env=env)
    if out.returncode != 0:
        print(f"obs index --replay exited {out.returncode}: {out.stderr.strip()}", file=sys.stderr)
        raise SystemExit(3)
    return json.loads(out.stdout)["replay"][0]


def main():
    declarations = metadata.declarations(os.environ, ROOT)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archive_root", type=Path)
    parser.add_argument("source", choices=sorted(SOURCES))
    parser.add_argument("--sample", type=int, default=40)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    harness = SOURCES[args.source]
    source_dir = args.archive_root / args.source
    if not source_dir.is_dir():
        parser.error(f"{source_dir} is not a directory")
    candidates = units(harness, source_dir)
    rng = random.Random(args.seed)
    chosen = rng.sample(candidates, min(args.sample, len(candidates)))
    if len(chosen) < 2:
        parser.error(f"the sample needs at least 2 transcripts; {source_dir} offers {len(chosen)}")
    if harness == "claude-code":
        # The gate must replay subagent transcripts: lead with a session that has them, since
        # the pruned set is the sample's first half. The sample keeps its size.
        with_subagents = ([unit for unit in chosen if len(unit) > 1]
                          or [unit for unit in candidates if len(unit) > 1])
        if not with_subagents:
            parser.error(f"no session under {source_dir} has subagents")
        lead = rng.choice(with_subagents)
        chosen = [lead] + [unit for unit in chosen if unit is not lead][: len(chosen) - 1]

    with tempfile.TemporaryDirectory(prefix="obs-replay-rehearsal-") as scratch:
        scratch = Path(scratch)
        live, archive, empty, state = (scratch / name for name in ("live", "archive", "empty", "state"))
        empty_brain = scratch / "empty-agy" / "brain"
        empty_pi = scratch / "empty-pi"
        for directory in (live, archive, empty, empty_pi):
            directory.mkdir()
        empty_brain.mkdir(parents=True)
        for unit in chosen:
            for path in unit:
                relative = path.relative_to(source_dir)
                for target in (live / relative, archive / relative):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)  # same bytes and mtime_ns on both sides
        env = {"PATH": os.environ["PATH"], "USER": "rehearsal", "LC_ALL": "C.UTF-8",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        env.update(HOME=str(scratch), XDG_STATE_HOME=str(scratch / "xstate"),
                   XDG_CONFIG_HOME=str(scratch / "xconfig"), XDG_DATA_HOME=str(scratch / "xdata"),
                   OBS_CLAUDE_PROJECTS=str(live if harness == "claude-code" else empty),
                   OBS_CODEX_SESSIONS=str(live if harness == "codex" else empty),
                   OBS_AGY_BRAIN=str(empty_brain), OBS_PI_SESSIONS=str(empty_pi))
        pruned_units = chosen[: len(chosen) // 2]
        with db.pinned_harness_extractors(harness, (STAMP,)):
            now = time.time_ns() // 1_000_000
            pipeline.run(state, env, stores.HARNESSES, None, False, now, declarations=declarations)
            for unit in pruned_units:
                for path in unit:
                    (live / path.relative_to(source_dir)).unlink()
            pipeline.run(state, env, stores.HARNESSES, None, False, now + 1, declarations=declarations)
        baseline, baseline_counts, baseline_sessions = rows(state)
        pruned = [str(live / path.relative_to(source_dir)) for unit in pruned_units for path in unit]
        pruned_subagents = ([str(live / path.relative_to(source_dir))
                             for unit in pruned_units for path in unit[1:]]
                            if harness == "claude-code" else [])
        controls = [path for path in baseline if path not in pruned]

        first = replay(state, env, archive, live)
        after, counts, sessions = rows(state)
        second = replay(state, env, archive, live)

        def digest_matches(path):
            copy = archive / Path(path).relative_to(live)
            length = after[path][6]
            return (after[path][5] == hashlib.sha256(copy.read_bytes()[:length]).hexdigest())

        conn = sqlite3.connect(f"file:{state / 'index.sqlite'}?mode=ro", uri=True)
        try:
            baseline_complete = [r[0] for r in conn.execute(
                "SELECT complete FROM index_runs ORDER BY started_ms LIMIT 2")] == [1, 1]
        finally:
            conn.close()
        checks = {
            "baseline_runs_complete": baseline_complete,
            "first_reparsed_every_pruned_file": first["reparsed"] == len(pruned) >= 1,
            "first_adopted_unchanged_refused_none": (first["adopted"], first["unchanged"],
                                                     first["refused"]) == (0, 0, []),
            "first_live_equals_controls": first["live"] == len(controls),
            "pruned_stamps_renewed": all(after[p][1:3] == [db.FILE_SCHEMA, db.extractor_stamp(harness)]
                                         for p in pruned),
            "pruned_digests_match_archive": all(after[p][5] is not None and digest_matches(p)
                                                for p in pruned),
            "pruned_read_from_archive": all(after[p][4] == str(archive / Path(p).relative_to(live))
                                            for p in pruned),
            "pruned_ids_and_missing_kept": all(baseline[p][3] is not None
                                               and (after[p][0], after[p][3])
                                               == (baseline[p][0], baseline[p][3]) for p in pruned),
            "counts_equal_baseline": counts == baseline_counts,
            "sessions_per_file_equal_baseline": sessions == baseline_sessions,
            "controls_untouched": all(after[p] == baseline[p] and baseline[p][3] is None
                                      for p in controls),
            "second_all_unchanged": (second["unchanged"], second["reparsed"], second["appended"],
                                     second["adopted"], second["refused"])
                                    == (len(pruned), 0, 0, 0, []),
        }
        if harness == "claude-code":
            # Covered by the per-file checks above, but a sample whose pruned half held no
            # subagent would pass them vacuously.
            checks["pruned_subagents_replayed"] = bool(pruned_subagents) and all(
                after[p][1:3] == [db.FILE_SCHEMA, db.extractor_stamp(harness)]
                and after[p][4] == str(archive / Path(p).relative_to(live))
                for p in pruned_subagents)
        result = {"source": args.source, "harness": harness,
                  "sample": sum(len(unit) for unit in chosen), "pruned": len(pruned),
                  "pruned_subagents": len(pruned_subagents), "controls": len(controls), "first": first, "second": second,
                  "checks": checks, "passed": all(checks.values())}
        print(json.dumps(result, indent=2))
        return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
