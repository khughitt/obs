"""Compare a disposable tasks publication with both indexed review projections."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile

if __name__ == "__main__":
    checkout = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(checkout / "src"), str(checkout / "tests")]

from obs.collect import _attribution, pipeline
from obs.index import db
from obs.outcomes import derive, report
from obs.work import registry
from support.dashboard_fixtures import add_turn
from support.harness_metadata import DECLARATIONS
from support.places_fixture import fixed
from support.review_writes import CLAUDE, SID, seed, write


def compare(conn, task, rows):
    indexed = report.review_evidence(conn, task)["rounds"]
    revisions = report.review_revisions(conn, task)["rounds"]
    by_key = {(r["artifact"], r["round"]): r for r in indexed}
    assert len(rows) == len(indexed) == len(revisions) == len(by_key)
    assert [row["revision"] for row in revisions] == [row["revision"] for row in indexed]
    for item in rows:
        row = by_key[item["kind"], item["round"]]
        assert row["revision"]["ref"] == item["revision"]
        assert row["revision"]["source"]["sha256"] == item["record_sha256"]
        evidence = row["review_evidence"]
        assert evidence["dispositions"] == "readable", "damaged decision binding"
        for theirs, ours in zip(item["findings"], evidence["findings"], strict=True):
            assert all(theirs[k] == ours[k] for k in ("id", "severity", "kind"))
            if outcome := theirs["outcome"]:
                assert ours["disposition"]["outcome"] == outcome["outcome"]
                assert ours["disposition"].get("owner") == outcome.get("owner")
                assert ours["disposition"].get("revision") == outcome.get("revision")
            else:
                assert ours["disposition"] is None
    return by_key


def _metrics(conn, now):
    value = report.report(conn, now_ms=now, costs={}, declarations=DECLARATIONS)
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def exercise(packet, work, conn):
    root, records = Path(packet["root"]), Path(packet["records"])
    task, rows = packet["task"], packet["rounds"]
    assert root.parent == records.parent == work == Path.cwd()
    roots = registry.registry(os.environ)
    assert roots == {"fixture": root}
    places = {"fixture": [root, Path(packet["branch"])]}
    layouts = {}
    at = packet["stamp"]*1000 - 2000
    now = at + 100000
    spec = max(row["round"] for row in rows if row["kind"] == "spec")
    key = "spec", spec
    specpath = records / next(row["revision"]["path"] for row in rows if row["kind"] == "spec")
    assert specpath.is_relative_to(records) and ".." not in specpath.parts
    source_root = work/"source"
    source_root.mkdir()
    _, source = seed(conn, source_root, task=task, existing=True, at=at)
    checks = []

    def collect(n):
        db.begin_run(conn, now+n)
        _attribution.invalidate(conn)
        result = pipeline._index_tasks(conn, os.environ, now+n, places, registered=layouts)
        assert result["failed"] == result["held"] == 0, result
        if n in (1, 2, 3):
            assert result["reread"] == 0
        db.supersede_sessions(conn)
        derive.derive(conn, fixed({"fixture": str(root)}), now)
        before = _metrics(conn, now)
        answers = _attribution.prepare(conn, roots, layouts, places, [source_root], now)
        pipeline._finish(conn, answers, now+n, now+n+1, True)
        assert _metrics(conn, now) == before
        checks.append(before)
        return next(r.result for r in answers if r.key[1:3] == key)

    original = collect(0)
    compare(conn, task, rows)
    assert original["author"]["reason"] == "no-match", original
    write(conn, str(specpath), source, at=at)
    both = collect(1)
    assert both["author"]["status"] == "observed", both
    assert both["model_estimate"]["status"] == "inferred"
    add_turn(conn, 1, CLAUDE, SID, "second", 2, at+300, model="m2")
    mixed = collect(2)
    assert mixed["author"] == both["author"] and mixed["model_estimate"]["reason"] == "ambiguous"
    conn.execute("INSERT INTO file_writes VALUES(1,?,'other','rival',0,?,?,'ok')", (CLAUDE, at+500, str(specpath)))
    conflict = collect(3)
    compare(conn, task, rows)
    assert conflict["author"]["status"] == conflict["model_estimate"]["status"] == "unknown"
    decision = records / "fixture/tasks/files" / task / f"review-spec-{spec}-decisions-2.json"
    raw = decision.read_bytes()
    digest = json.loads(raw)["review"]["record_sha256"].encode()
    assert raw.count(digest) == 1
    try:
        decision.write_bytes(raw.replace(digest, b"0"*64))
        damaged = collect(4)
        assert damaged["dispositions"] == "conflict"
        assert all(f["disposition"] is None for f in damaged["findings"])
        try:
            compare(conn, task, rows)
        except AssertionError as error:
            assert str(error) == "damaged decision binding"
        else:
            raise AssertionError("corruption escaped the positive comparison")
    finally:
        decision.write_bytes(raw)
    restored = collect(5)
    compare(conn, task, rows)
    assert restored == conflict
    assert len(set(checks)) == 1
    return dict(addresses=len(rows), digests=[r["record_sha256"] for r in rows],
                metrics=checks, decision=sha256(raw).hexdigest(),
                late=[item["author"]["status"] for item in (original, both, mixed, conflict)],
                damage=[damaged["dispositions"], restored["dispositions"]])


if __name__ == "__main__":
    packet = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(dir=packet.parent) as state:
        conn = db.open_index(Path(state))
        try:
            print(json.dumps(exercise(json.loads(packet.read_text()), packet.parent, conn)))
        finally:
            conn.close()
