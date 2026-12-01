#!/usr/bin/env python3
"""Synthetic obs-c7d924 and obs-0bc168 evidence; synthetic data stays in a TemporaryDirectory.

Run with the hq checkout as the argument. hq's session-archive reader is extracted at
--hq-rev (default: the contract-1 reader obs-c7d924 evaluated) and, with --strict-rev,
at a strict reader's revision; neither is imported from the working tree. The contract
section feeds both the real `obs --json index-state` output. This characterizes
behaviour, including unsafe acceptance by the contract-1 reader; it implements no
retention policy. The synthetic Codex transcripts are indexed through the index's own route:
the pinned decoder mapped by `obs.harness.index`, as `obs index` reads them.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from obs import decoder
from obs.decoder.index import IndexClient
from obs.harness import metadata
from obs.harness import stores
from obs.harness.index import IndexAdapter
from obs.index import db


THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
CHECKOUT = Path(__file__).resolve().parents[1]
OBS = CHECKOUT / "bin" / "obs"
# The contract-1 reader obs-c7d924 evaluated; tools/session_archive is unchanged at hq
# HEAD on 2026-10-16.
CONTRACT1_REV = "889000e"


def probe_environment(home: Path) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    tasks = shutil.which("tasks")
    if tasks is None:
        raise FileNotFoundError("the retention probe requires the tasks executable")
    return {
        "PATH": os.pathsep.join((str(Path(tasks).parent), os.defpath)),
        "HOME": str(home), "USER": "test", "LC_ALL": "C.UTF-8",
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "OPENAI_API_KEY": "test-invalid", "ANTHROPIC_API_KEY": "test-invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
    }


def hq_tools(checkout, rev, scratch, name):
    """hq's tools/session_archive at `rev`, extracted under `scratch` so no working-tree
    edit reaches the probe. Returns the directory for sys.path and the resolved commit."""
    env = probe_environment(scratch / "home")
    commit = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "--verify", f"{rev}^{{commit}}"],
        text=True, env=env).strip()
    target = scratch / name
    target.mkdir()
    archive = subprocess.run(["git", "-C", str(checkout), "archive", commit, "tools/session_archive"],
                             check=True, capture_output=True, env=env).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True, env=env)
    return target / "tools", commit


@contextmanager
def codex_index(home, root):
    """The index's Codex route over synthetic files under `root`: one pinned decoder process
    whose events `IndexAdapter` maps. Yields `index(conn, path, now_ms, **kwargs)`, which
    calls `db.index_file` as the collector does."""
    env = probe_environment(home)
    declaration = metadata.declarations(env, CHECKOUT)["codex"]
    with IndexClient(env, CHECKOUT, decoder.pinned_revision(CHECKOUT),
                     roots=[{"harness": "codex", "path": str(root)}], harnesses=stores.DECODED) as client:
        def index(conn, path, now_ms, **kwargs):
            return db.index_file(conn, "codex", path, None, now_ms, adapter_factory=lambda source:
                                 IndexAdapter(client, source, declaration=declaration, harness="codex"), **kwargs)
        yield index


def record(kind, payload):
    return json.dumps({"timestamp": "2026-09-01T00:00:00Z", "type": kind,
                       "payload": payload}) + "\n"


def transcript(response="r1", tokens=10):
    return (record("session_meta", {"id": THREAD, "cwd": "/synthetic"})
            + record("token_usage_record", {"response_id": response,
                                            "usage": {"input_tokens": tokens}}))


def counts(conn):
    return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("files", "sessions", "live_sessions", "turns", "turns_unique")}


def duplicates(root, case, index):
    directory = root / case
    directory.mkdir()
    conn = db.open_index(directory / "state")
    try:
        live = directory / f"rollout-{THREAD}.jsonl"
        archive = directory / "archive" / live.name
        archive.parent.mkdir()
        live.write_text(transcript())
        index(conn, live, 1)
        if case == "moved":
            live.rename(archive)
        else:
            shutil.copy2(live, archive)
        if case == "extended":
            with archive.open("a") as handle:
                handle.write(record("token_usage_record", {"response_id": "r2", "usage": {"input_tokens": 20}}))
        if case == "divergent":
            archive.write_text(transcript(tokens=99))
            a, b = live.read_bytes(), archive.read_bytes()
            assert hashlib.sha256(a.splitlines()[0]).digest() == hashlib.sha256(b.splitlines()[0]).digest()
            assert hashlib.sha256(a).digest() != hashlib.sha256(b).digest()
        index(conn, archive, 2)
        present = {str(archive)} if case == "moved" else {str(live), str(archive)}
        db.mark_missing(conn, "codex", present, 3)
        db.supersede_sessions(conn)
        result = counts(conn)
        result["provenance"] = conn.execute(
            "SELECT file_id, missing_since_ms FROM files ORDER BY file_id").fetchall()
        result["raw_tokens"] = [r[0] for r in conn.execute("SELECT context_tokens FROM turns ORDER BY file_id, seq")]
        result["unique_tokens"] = [r[0] for r in conn.execute("SELECT context_tokens FROM turns_unique ORDER BY seq")]
        assert result["files"] == result["sessions"] == 2
        assert result["turns"] == (3 if case == "extended" else 2)
        assert result["turns_unique"] == (2 if case == "extended" else 1)
        assert result["live_sessions"] == (1 if case == "extended" else 2)
        assert result["unique_tokens"][0] == 10
        if case == "moved":
            assert result["provenance"] == [(1, 3), (2, None)]

        # Compare the scoped >= alternative, with an acyclic equal-count tie.
        candidate = db.SUPERSEDE_UPDATE.replace(
            "other.turn_count > own.turn_count",
            "(other.turn_count > own.turn_count OR "
            "(other.turn_count = own.turn_count AND overlaps.other_file < overlaps.file_id))")
        conn.execute("UPDATE sessions SET superseded_by = NULL")
        conn.execute(candidate)
        result["tiebreak_live_sessions"] = conn.execute("SELECT COUNT(*) FROM live_sessions").fetchone()[0]
        assert result["tiebreak_live_sessions"] == 1
        # Replaying an isolated root marks even an existing live original missing.
        db.mark_missing(conn, "codex", {str(archive)}, 4)
        result["archive_only_missing"] = conn.execute(
            "SELECT missing_since_ms FROM files WHERE path = ?", (str(live),)).fetchone()[0]
        assert result["archive_only_missing"] is not None
        return result
    finally:
        conn.close()


def readiness(root, index):
    from session_archive import decide, inputs, manifest

    directory = root / "readiness"
    directory.mkdir()
    state = directory / "state"
    conn = db.open_index(state)
    results = {}
    try:
        for case in ("current", "stale_schema", "stale_extractors", "partial_tail", "inode_replaced", "preserved_stat_rewrite"):
            path = directory / f"{case}.jsonl"
            path.write_text(transcript() + ('{"unfinished":' if case == "partial_tail" else ""))
            os.utime(path, ns=(1_000_000_000, 1_000_000_000))
            index(conn, path, 1)
            if case == "stale_schema":
                conn.execute("UPDATE files SET indexed_schema = ? WHERE path = ?", (db.FILE_SCHEMA - 1, str(path)))
            if case == "stale_extractors":
                conn.execute("UPDATE files SET extractors = 'stale' WHERE path = ?", (str(path),))
            if case == "inode_replaced":
                replacement = directory / "replacement"
                shutil.copy2(path, replacement)
                replacement.replace(path)
            if case == "preserved_stat_rewrite":
                path.write_text(transcript(tokens=99))
                os.utime(path, ns=(1_000_000_000, 1_000_000_000))
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM files WHERE path = ?", (str(path),)).fetchone())
            conn.row_factory = None
            payload = {"schema": db.FILE_SCHEMA, "files": [row]}
            loaded = inputs.load_obs_state(("synthetic-obs",), runner=lambda *a, **k: SimpleNamespace(
                returncode=0, stdout=json.dumps(payload), stderr=""))
            info = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            version = manifest.Version("synthetic", path.name, manifest.MIRROR,
                                       info.st_size, info.st_mtime_ns, digest, "2026-09-01")
            facts = decide.FileFacts(path.name, decide.Stat(info.st_size, info.st_mtime_ns),
                                     digest, version, version, digest, True, loaded[str(path)], False, False)
            reason = decide.file_reason(facts, info.st_mtime_ns + decide.INACTIVE_NS + 1)
            unchanged = index(conn, path, 2)["unchanged"]
            if case == "stale_extractors":
                # index_file re-stamped it; the read-only check below needs one stale row.
                conn.execute("UPDATE files SET extractors = 'stale' WHERE path = ?", (str(path),))
            results[case] = {"consumer_reason": reason, "indexer_unchanged": unchanged,
                             "fully_read": row["byte_offset"] == row["size"], "partial_tail": row["partial_tail"],
                             "inode_matches": row["inode"] == info.st_ino,
                             "extractors_current": row["extractors"] == db.extractor_stamp(row["harness"])}
            assert reason == ("index-stale" if case == "stale_schema" else None), (case, reason)
            assert results[case]["indexer_unchanged"] == (case in ("current", "partial_tail", "preserved_stat_rewrite"))
            if case == "preserved_stat_rewrite":
                assert conn.execute("SELECT context_tokens FROM turns WHERE file_id = ?", (row["file_id"],)).fetchone()[0] == 10
                assert '"input_tokens": 99' in path.read_text()
            if case == "partial_tail":
                assert row["byte_offset"] < row["size"] and row["partial_tail"] == 1
        reader = db.open_index_readonly(state)
        try:
            with db.read_snapshot(reader):
                results["readonly_accepts_stale_files"] = reader.execute(
                    "SELECT COUNT(*) FROM files WHERE extractors != ?",
                    (db.extractor_stamp("codex"),)).fetchone()[0] == 1
            assert results["readonly_accepts_stale_files"]
        finally:
            reader.close()
        return results
    finally:
        conn.close()


def identities(root, index):
    from session_archive import inputs
    from session_archive.config import Source

    directory = root / "identities"
    directory.mkdir()
    conn = db.open_index(directory / "state")
    try:
        path = directory / f"rollout-2026-09-01-{OTHER}.jsonl"
        path.write_text(transcript())
        index(conn, path, 1)
        metadata = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
        source = Source("synthetic", "codex", directory, directory, False)
        filename = inputs.codex_units(source)[0].thread_id
        assert metadata == THREAD and filename == OTHER
        path.write_text(transcript() + record("session_meta", {"id": OTHER})
                        + record("token_usage_record", {"response_id": "r2", "usage": {"input_tokens": 20}}))
        index(conn, path, 2, full=True)
        sessions = [r[0] for r in conn.execute("SELECT session_id FROM sessions ORDER BY session_id")]
        assert sessions == [THREAD, OTHER]
        return {"metadata_id": metadata, "consumer_delete_id": filename, "conflicting_metadata_sessions": sessions}
    finally:
        conn.close()


def decide(tools_dir, request_path):
    """Run one hq reader over real index-state output, in its own process so two hq
    revisions never share a module cache. Prints the reader's decisions as JSON."""
    sys.path.insert(0, tools_dir)
    from session_archive import decide as rules, inputs
    from session_archive.capture import capture_file
    from session_archive.config import Source
    from session_archive.manifest import Manifest
    from session_archive.prune import Context, _facts

    request = json.loads(Path(request_path).read_text())
    try:
        loaded = inputs.load_obs_state(("obs",), runner=lambda *a, **k: SimpleNamespace(
            returncode=0, stdout=request["output"], stderr=""))
    except inputs.ObsUnavailable as error:
        print(json.dumps({"loaded": False, "error": str(error), "mapped": [], "reasons": {}}))
        return
    reasons = {}
    with tempfile.TemporaryDirectory(prefix="reader-", dir=Path(request_path).parent) as scratch:
        home = Path(scratch)
        archive = home / "archive"
        archive.mkdir()
        store = Manifest.open(archive)
        try:
            for case, name in request["cases"].items():
                path = Path(name)
                if not path.exists():
                    reasons[case] = "absent"
                    continue
                kind = "claude" if case == "claude_current" else "codex"
                root = path.parent.parent if kind == "claude" else path.parent
                source = Source("synthetic", kind, home, root, False)
                relpath = path.relative_to(root).as_posix()
                capture_file(archive, store, source.name, relpath, path)
                ctx = Context(archive, store, loaded, lambda: set(),
                              path.stat().st_mtime_ns + rules.INACTIVE_NS + 1, "retention-probe")
                reasons[case] = rules.file_reason(_facts(source, relpath, ctx, ctx.held()), ctx.now_ns)
        finally:
            store.close()
    print(json.dumps({"loaded": True, "error": None, "mapped": sorted(loaded), "reasons": reasons}))


def run_decide(tools_dir, request):
    out = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "decide",
                          str(tools_dir), str(request)], capture_output=True, text=True, check=True,
                         env=probe_environment(Path(request).parent / "reader-home"))
    return json.loads(out.stdout)


# Expected not_ready codes for each case.
EXPECTED = {
    "current": [], "stale_schema": ["index_schema_stale"],
    "stale_extractors": ["extractors_stale"], "partial_tail": ["partial_tail", "unread_bytes"],
    "unread_bytes": ["unread_bytes"], "inode_replaced": ["replaced"],
    "preserved_stat_rewrite": [], "missing": ["missing"], "unavailable": ["unavailable"],
    "identity_mismatch": ["identity_mismatch"], "claude_current": [],
}
CLAUDE_SESSION = "33333333-3333-4333-8333-333333333333"


def claude_transcript():
    """One user prompt and one assistant reply in Claude Code's transcript shape."""
    def entry(kind, uuid, message, **extra):
        return json.dumps({"type": kind, "timestamp": "2026-09-01T00:00:00.000Z",
                           "sessionId": CLAUDE_SESSION, "cwd": "/synthetic", "entrypoint": "cli",
                           "isSidechain": False, "uuid": uuid, "message": message, **extra}) + "\n"
    return (entry("user", "u1", {"role": "user", "content": [{"type": "text", "text": "hello"}]})
            + entry("assistant", "a1", {"role": "assistant", "model": "claude-fable-5-1",
                                        "content": [{"type": "text", "text": "hi"}],
                                        "usage": {"input_tokens": 2, "output_tokens": 3}},
                    requestId="req_1", apiBlockIndex=0))


def contract(root, contract1_tools, strict_tools):
    """The real CLI's contract-2 output for each case, fed to the pinned contract-1 reader
    and, when given, a strict reader."""
    base = root / "contract"
    sessions = base / "sessions" / "2026" / "09" / "01"
    sessions.mkdir(parents=True)
    state = base / "state"
    paths = {}
    claude = base / "claude" / "-synthetic" / f"{CLAUDE_SESSION}.jsonl"
    claude.parent.mkdir(parents=True)
    claude.write_text(claude_transcript())
    os.utime(claude, ns=(1_000_000_000, 1_000_000_000))
    paths["claude_current"] = claude
    for n, case in enumerate(EXPECTED, start=1):
        if case == "claude_current":
            continue
        thread = f"{n:08x}-1111-4111-8111-111111111111"
        named = OTHER if case == "identity_mismatch" else thread
        path = sessions / f"rollout-2026-09-01T00-00-00-{named}.jsonl"
        text = (record("session_meta", {"id": thread, "cwd": "/synthetic"})
                + record("token_usage_record", {"response_id": f"r{n}", "usage": {"input_tokens": 10}}))
        path.write_text(text + ('{"unfinished":' if case == "partial_tail" else ""))
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        paths[case] = path
    env = probe_environment(base / "home")
    env["OBS_CLAUDE_PROJECTS"] = str(base / "claude")
    env["OBS_CODEX_SESSIONS"] = str(base / "sessions")

    def obs(*args):
        return subprocess.run([sys.executable, str(OBS), "--state-dir", str(state), *args],
                              env=env, capture_output=True, text=True, check=True).stdout

    obs("--json", "index")
    aside = base / "aside.jsonl"
    paths["missing"].replace(aside)
    obs("--json", "index")
    aside.replace(paths["missing"])
    conn = db.open_index(state)
    try:
        conn.execute("UPDATE files SET indexed_schema = ? WHERE path = ?",
                     (db.FILE_SCHEMA - 1, str(paths["stale_schema"])))
        conn.execute("UPDATE files SET extractors = 'stale' WHERE path = ?", (str(paths["stale_extractors"]),))
        conn.execute("UPDATE files SET byte_offset = byte_offset - 1 WHERE path = ?", (str(paths["unread_bytes"]),))
    finally:
        conn.close()
    replacement = base / "replacement"
    shutil.copy2(paths["inode_replaced"], replacement)
    replacement.replace(paths["inode_replaced"])
    rewrite = paths["preserved_stat_rewrite"]
    rewrite.write_bytes(rewrite.read_bytes().replace(b'"input_tokens": 10', b'"input_tokens": 99'))
    os.utime(rewrite, ns=(1_000_000_000, 1_000_000_000))
    paths["unavailable"].unlink()

    output = obs("--json", "index-state")
    data = json.loads(output)
    assert data["contract"] == 2 and data["schema"] == db.FILE_SCHEMA, data
    records = {Path(f["path"]): f for f in data["files"]}
    result = {}
    assert set(records) == set(paths.values()), sorted(map(str, set(records) ^ set(paths.values())))
    for case, path in paths.items():
        codes = records[path]["not_ready"]
        assert codes == EXPECTED[case], (case, codes)
        result[case] = {"not_ready": codes, "ready": records[path]["ready"]}
    assert records[claude]["harness"] == "claude-code" and records[claude]["identity"] is None
    span = records[rewrite]["indexed_span"]
    live = hashlib.sha256(rewrite.read_bytes()[:span["length"]]).hexdigest()
    assert live != span["sha256"]
    result["preserved_stat_rewrite"]["live_digest_matches_indexed"] = False

    request = base / "request.json"
    request.write_text(json.dumps({"output": output, "cases": {c: str(p) for c, p in paths.items()}}))
    old = run_decide(contract1_tools, request)
    assert old["loaded"] and len(old["mapped"]) == len(data["files"]), old
    assert os.path.realpath(claude) in old["mapped"], old["mapped"]
    for case in paths:
        result[case]["contract1_reason"] = old["reasons"][case]
    if strict_tools is not None:
        strict = run_decide(strict_tools, request)
        assert strict["loaded"], strict
        for case in paths:
            result[case]["strict_reason"] = strict["reasons"][case]
            accepted = case in ("current", "claude_current")
            assert (strict["reasons"][case] is None) == accepted, (case, strict["reasons"][case])
    return result


def main():
    if sys.argv[1:2] == ["decide"]:
        decide(sys.argv[2], sys.argv[3])
        return
    parser = argparse.ArgumentParser(description="Rehearse retention readiness against synthetic transcript inputs")
    parser.add_argument("hq", type=Path, help="the hq checkout whose session-archive reader to load")
    parser.add_argument("--hq-rev", default=CONTRACT1_REV, help="the contract-1 reader's revision")
    parser.add_argument("--strict-rev", help="a strict contract-2 reader's revision")
    args = parser.parse_args()
    consumer = args.hq.resolve()
    with tempfile.TemporaryDirectory(prefix="obs-readiness-") as scratch:
        root = Path(scratch)
        contract1, hq_rev = hq_tools(consumer, args.hq_rev, root, "contract1")
        strict, strict_rev = (hq_tools(consumer, args.strict_rev, root, "strict")
                              if args.strict_rev else (None, None))
        sys.path.insert(0, str(contract1))
        with codex_index(root / "decoder-home", root) as index:
            result = {"schema": db.FILE_SCHEMA, "extractors": db.extractor_stamp("codex"),
                      "consumer_commit": subprocess.check_output(
                          ["git", "-C", str(consumer), "rev-parse", "HEAD"], text=True,
                          env=probe_environment(root / "home")).strip(),
                      "hq_rev": hq_rev, "strict_rev": strict_rev,
                      "readiness": readiness(root, index),
                      "contract": contract(root, contract1, strict),
                      "duplicates": {case: duplicates(root, case, index)
                                     for case in ("equal", "moved", "extended", "divergent")},
                      "identity": identities(root, index)}
        env = probe_environment(root / "stores-home")
        roots = stores.store_roots(env)["codex"]
        root = Path(env["HOME"])
        assert roots == [root / ".codex/sessions", root / ".codex/archived_sessions",
                         root / ".codex-work/sessions", root / ".codex-work/archived_sessions"]
        assert stores.store_roots({**env, "OBS_CODEX_SESSIONS": str(root / "override")})["codex"] == [root / "override"]
        result["codex_default_roots"] = [str(p.relative_to(root)) for p in roots]
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
