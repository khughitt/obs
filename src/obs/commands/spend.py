"""`obs spend`: the daily baseline, one live producer cycle, the chronological replay over the
index (the acceptance gate) and the one-time import of an accepted replay's episodes."""

import argparse
from datetime import date, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from obs import decoder, state
from obs.commands import _output
from obs.decoder import DecoderError, meters
from obs.harness import metadata, stores
from obs.index import db
from obs.observer.reconcile import Deadline
from obs.spend import baseline, config, credits, readers, replay, signals, watch

# Rollouts modified this long before a root's first crossing are scanned for its home's credits.
CREDIT_LOOKBACK_MS = 7 * baseline.DAY_MS
WEEKLY_FULL = 100
ROOT_KEY = re.compile(rf"(?:{'|'.join(map(re.escape, baseline.SPEND_HARNESSES))}):\S+")
SHA256 = re.compile(r"[0-9a-f]{64}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FAILURES = (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, DecoderError)


def day(text: str) -> date:
    """A `YYYY-MM-DD` calendar day (UTC in the replay); the other ISO 8601 forms
    `date.fromisoformat` accepts (`20261010`, `2026-W42-1`) are refused."""
    if DAY.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}")
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from error


def root_key(text: str) -> str:
    """A tree root key `<harness>:<root session id>` for a harness obs indexes."""
    if ROOT_KEY.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(
            f"not a root key <harness>:<session> with harness in {', '.join(baseline.SPEND_HARNESSES)}: {text!r}")
    return text


def sha256_hex(text: str) -> str:
    if SHA256.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"not a lowercase sha256 hex digest: {text!r}")
    return text


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _print(mode: str, payload: dict, pretty: str) -> None:
    print(json.dumps(payload) if mode == "json" else pretty)


# --- baseline ---------------------------------------------------------------------

def _baseline(args, mode: str) -> int:
    try:
        cfg = config.spend_config(os.environ)
        state_dir = state.state_dir(args)
        history, source = baseline.load_history(state_dir)
        conn = db.open_index_readonly(state_dir)
        try:
            with db.read_snapshot(conn):
                result = baseline.compute(conn, _now_ms(), cfg, history, source)
        finally:
            conn.close()
        baseline.publish(state_dir, result)
    except FAILURES as error:
        return _output.fail(mode, "baseline_failed", _output.error_detail(error))
    pretty = " ".join([f"id={result['id']}"] + [
        f"{harness}={entry['state']}" + (f"/{entry['threshold']:g}" if entry["threshold"] is not None else "")
        for harness, entry in result["harnesses"].items()])
    _print(mode, result, pretty)
    return 0


# --- watch ------------------------------------------------------------------------

def _watch(args, mode: str) -> int:
    try:
        env = dict(os.environ)
        cfg = config.spend_config(env)
        declarations = metadata.declarations(env, stores.CHECKOUT)
        deadline = Deadline(cfg["cycle_seconds"])
        state_dir = state.state_dir(args)
        now = _now_ms()
        discovered = watch.discovered_rows(env, now - cfg["window_hours"] * watch.HOUR_MS)
        roots = [{"harness": row["harness"], "path": row["path"]} for row in discovered if row["object"] == "root"]
        revision = decoder.pinned_revision(stores.CHECKOUT)
        with (readers.ClaudeReader(env, stores.CHECKOUT, revision, roots,
                                  declaration=declarations["claude-code"]) as claude,
              readers.CodexReader(env, stores.CHECKOUT, revision, roots, declaration=declarations["codex"]) as codex):
            result = watch.run_cycle(state_dir, env, now, cfg,
                                     readers={"codex": codex.read, "claude-code": claude.read},
                                     deadline=deadline, discovered=discovered)
    except watch.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except FAILURES as error:
        return _output.fail(mode, "watch_failed", _output.error_detail(error))
    payload = {key: result[key] for key in ("generated_at", "status", "open", "opened", "closed",
                                            "coverage", "alerts_pending", "alerts_dropped")}
    _print(mode, payload, _output.render_kv({
        "generated_at": payload["generated_at"], "status": payload["status"], "open": len(payload["open"]),
        "opened": len(payload["opened"]), "closed": len(payload["closed"]),
        "alerts_pending": len(payload["alerts_pending"]),
        "alerts_dropped": len(payload["alerts_dropped"])}))
    return 0


# --- replay -----------------------------------------------------------------------

def _root_home(conn, root: str) -> str:
    """The Codex home of a root: the `.codex`/`.codex-work` component of its session's indexed
    file path; exactly one home, else ValueError."""
    session = root.partition(":")[2]
    paths = [path for (path,) in conn.execute(
        "SELECT DISTINCT f.path FROM sessions s JOIN files f ON f.file_id = s.file_id "
        "WHERE s.harness = 'codex' AND s.session_id = ?", (session,))]
    homes = {credits.codex_home(Path(path)) for path in paths}
    if not paths or None in homes or len(homes) != 1:
        raise ValueError(f"{root}: its session's indexed files {paths} name no single Codex home "
                         f"({', '.join(credits.CODEX_HOMES)})")
    return homes.pop()


def _home_samples(env, home: str, since_ms: int) -> tuple[list[dict], dict]:
    """Historical meter samples and malformed counts for recent rollouts of one Codex home."""
    roots = [root for root in stores.configured_roots(env, stores.CHECKOUT, harnesses=("codex",))
             if credits.codex_home(Path(root["path"])) == home]
    if not roots:
        raise ValueError(f"no configured Codex store belongs to home {home}")
    rows = stores.discover(env, stores.CHECKOUT, roots=roots, harnesses=("codex",), since_ms=since_ms)
    files = [{"path": str(path), "size": row["size"]}
             for path, row in sorted(stores.discovered_files(rows).items()) if row["state"] == "listed"]
    complete = meters.scan(env, stores.CHECKOUT, files, roots=roots)
    samples = [sample for file in complete for sample in file["samples"]]
    return samples, {"since_ms": since_ms, "files": len(complete), "samples": len(samples),
                     "malformed_lines": sum(file["malformed_lines"] for file in complete)}


def _tree_first_activity(series: dict, root: str) -> int:
    """The smallest `at_ms` of the tree's indexed responses in `series`, the whole index's
    `baseline.tree_series` (`turns_unique`, roots by `_trees.resolve_root`); ValueError when the
    tree has no indexed response."""
    points = series.get(tuple(root.split(":", 1)))
    if not points:
        raise ValueError(f"{root}: the tree has no indexed response")
    return points[0][0]


def _leads(conn, env, result: dict, expected: list[str]) -> tuple[dict, dict]:
    """`lead` for every expected Codex root from its first counted persistent crossing, and the
    credit scan of each home involved."""
    first = {}
    for crossing in result["crossings"]:
        if not crossing["warmup"]:
            first.setdefault(crossing["root"], crossing)
    codex_roots = [root for root in expected if root.startswith("codex:")]
    homes = {root: _root_home(conn, root) for root in codex_roots if root in first}
    series = baseline.tree_series(conn, 0, 2**62) if homes else {}
    activity = {root: _tree_first_activity(series, root) for root in homes}
    scans, samples = {}, {}
    for home in sorted(set(homes.values())):
        since_ms = min(activity[root] for root, owner in homes.items() if owner == home) \
            - CREDIT_LOOKBACK_MS
        samples[home], scans[home] = _home_samples(env, home, since_ms)
    leads = {}
    for root in codex_roots:
        crossing = first.get(root)
        if crossing is None:
            leads[root] = {"first_activity_at": None, "crossed_at": None, "detect_by": None,
                           "first_decrease_at": None, "first_weekly_100_at": None,
                           "precedes_credit": "unknown"}
            continue
        home_samples = samples[homes[root]]
        # The first decrease at or after the tree's first activity: one before the tree existed
        # belongs to other work in the home; "unknown" without a point at or before it.
        decrease = credits.first_decrease(credits.merge(home_samples), activity[root])
        leads[root] = {"first_activity_at": activity[root], "crossed_at": crossing["crossed_at"],
                       "detect_by": crossing["detect_by"], "first_decrease_at": decrease,
                       "first_weekly_100_at": credits.first_at_or_above(
                           home_samples, "weekly_used_percent", WEEKLY_FULL),
                       "precedes_credit": replay.lead(crossing, decrease)}
    return leads, scans


def _replay(args, mode: str) -> int:
    expected = sorted(set(args.expect or []))
    lead_roots = sorted(set(args.lead or []))
    try:
        env = dict(os.environ)
        cfg = config.spend_config(env)
        conn = db.open_index_readonly(state.state_dir(args))
        try:
            with db.read_snapshot(conn):
                result = replay.run(conn, args.start, args.end, cfg)
                outcome = replay.verdict(result, set(expected))
                leads, scans = _leads(conn, env, result, expected)
        finally:
            conn.close()
        output = {**result, "verdict": outcome, "lead": leads, "credit_scan": scans,
                  "acceptance_contract": {"expected": expected, "lead_roots": lead_roots}}
        output["acceptance"] = replay.accept(output)
    except FAILURES as error:
        return _output.fail(mode, "replay_failed", _output.error_detail(error))
    lines = [_output.render_kv({"from": result["range"]["from"], "to": result["range"]["to"],
                                "pass": outcome["pass"], "missing": ",".join(outcome["missing"]) or "-",
                                "extra": ",".join(outcome["extra"]) or "-",
                                "claude_trips": ",".join(outcome["claude_trips"]) or "-",
                                "accepted": output["acceptance"]["accepted"]})]
    lines += [f"lead {root} " + _output.render_kv(entry) for root, entry in leads.items()]
    lines += [f"rejected: {reason}" for reason in output["acceptance"]["reasons"]]
    _print(mode, output, "\n".join(lines))
    return 0


# --- seed-history -----------------------------------------------------------------

def _episodes(data: dict) -> list[dict]:
    episodes = data.get("episodes")
    if not isinstance(episodes, list):
        raise ValueError("the replay file has no episodes list")
    for episode in episodes:
        if (not isinstance(episode, dict) or not isinstance(episode.get("root"), str)
                or not isinstance(episode.get("episode"), str) or type(episode.get("opened_at")) is not int
                or "closed_at" not in episode
                or not (episode["closed_at"] is None or type(episode["closed_at"]) is int)):
            raise ValueError(f"not an episode record: {episode!r}")
    return episodes


def _verified(path: Path, digest: str) -> tuple[dict, list[dict]]:
    """The replay file and its episodes when its sha256 is `digest` and its recorded acceptance
    is accepted and equal to the acceptance recomputed from it; ValueError otherwise."""
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != digest:
        raise ValueError(f"{path} has sha256 {actual}, not {digest}")
    replay_file = json.loads(data)
    if not isinstance(replay_file, dict) or not isinstance(replay_file.get("range"), dict):
        raise ValueError(f"{path} is not a replay result with a range")
    acceptance = replay.accept(replay_file)
    if acceptance["accepted"] is not True:
        raise ValueError(f"the replay is not accepted: {'; '.join(acceptance['reasons'])}")
    if replay_file.get("acceptance") != acceptance:
        raise ValueError(f"the replay's recorded acceptance {replay_file.get('acceptance')!r} "
                         f"is not the recomputed {acceptance!r}")
    return replay_file, _episodes(replay_file)


def _import(state_dir: Path, episodes: list[dict]) -> None:
    """Write `episodes` as the history of `spend-state.json` under `spend.lock`; refuses a
    state whose history is not empty."""
    directory = state.state_directory(state_dir)
    try:
        lock = os.open(signals.LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise watch.Busy("a spend cycle is running") from error
        try:
            current = json.loads((state_dir / signals.STATE).read_bytes())
        except FileNotFoundError:
            current = {}
        if not isinstance(current, dict) or not isinstance(current.get("history", []), list):
            raise ValueError(f"unreadable {signals.STATE}: not an object with a history list")
        if current.get("history"):
            raise ValueError(f"{signals.STATE} already has a history of {len(current['history'])} "
                             "episodes; seed-history imports only into an empty one")
        state.write_private(state_dir, signals.STATE, {**current, "history": episodes})
    finally:
        os.close(lock)


def _seed(args, mode: str) -> int:
    try:
        replay_file, episodes = _verified(args.from_replay, args.sha256)
        _import(state.state_dir(args), episodes)
    except watch.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except FAILURES as error:
        return _output.fail(mode, "seed_failed", _output.error_detail(error))
    payload = {"seeded": len(episodes), "sha256": args.sha256, "replay_range": replay_file["range"]}
    _print(mode, payload, _output.render_kv(payload))
    return 0


COMMANDS = {"baseline": _baseline, "watch": _watch, "replay": _replay, "seed-history": _seed}


def run(args, mode: str) -> int:
    return COMMANDS[args.spend_command](args, mode)
