"""Plan indexed checks for exact credit, then execute only outstanding byte proofs."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import socket

from obs.collect._estimate import completed, eligible, label, unknown
from obs.decoder import proof
from obs.index import db


@dataclass
class Proof:
    jobs: list
    result: dict
    pointers: list
    key: str


def _source(conn, file_id, roots):
    row = conn.execute("""SELECT path,read_path,span_sha256,byte_offset,extractors,span_stable,
                          malformed_lines,missing_since_ms,index_host,store_origin FROM files
                          WHERE file_id=? AND harness='claude-code'""", (file_id,)).fetchone()
    if not row:
        return None
    name, alternate, digest, size, stamp, stable, broken, missing, host, origin = row
    if (not stable or broken or not 0 < size <= proof.LIMIT or
            stamp != db.extractor_stamp("claude-code") or f"decoder:{proof.PIN}" not in stamp.split(",")
            or not re.fullmatch("[a-f0-9]{64}", digest or "") or host != socket.gethostname()
            or origin not in ("default", "override") or alternate):
        return None
    path = Path(name)
    # Marked expiry alone preserves the verified prefix. A reappearing file first needs reindexing.
    if (not path.is_absolute() or not any(path.resolve().is_relative_to(root.resolve()) for root in roots)
            or missing is not None and path.exists()):
        return None
    return {"path": name, "digest": digest, "size": size, "requests": []}


def _factor(writes, field):
    values = {label(row[field]) for row in writes}
    return next(iter(values)) if len(values) == 1 else None


def prepare(index, selections, commit, base, roots):
    """A terminal result or a proof job whose identity includes every qualifying operation."""
    jobs = {}
    writes, pointers = [], []
    missing = incomplete = unsupported = False
    for selected in selections:
        ordered = sorted(selected.writes, key=lambda w: w["at_ms"])
        good = []
        previous = None
        for w in ordered:
            if w["status"] == "resolved":
                continue
            if not eligible(index, selected, w) or w["status"] != "ok":
                incomplete = True
                continue
            writes.append(w)
            if w["harness"] != "claude-code" or w["tool"] not in ("Write", "Edit"):
                unsupported = True
                continue
            if (not completed(w) or (previous is not None and previous >= w["at_ms"])
                    or not w["response_id"] or len(index.group(w)) != 1
                    or not index.conn.execute("SELECT 1 FROM turns WHERE file_id=? AND harness=? "
                                              "AND session_id=? AND response_id=?",
                                              (w["file_id"], w["harness"], w["session_id"], w["response_id"])).fetchone()):
                incomplete = True
                continue
            previous = w["at_ms"] + w["duration_ms"]
            good.append(w)
        if not good:
            missing = True
            continue
        target = selected.target
        if good[-1]["tool"] == "Edit" and (not base or target.base is None or len(good) != 1):
            unsupported = True
        for w in good:
            fid = w["file_id"]
            if fid not in jobs:
                jobs[fid] = _source(index.conn, fid, roots)
            job = jobs[fid]
            if job is None:
                incomplete = True
                continue
            final = w is good[-1]
            if final:
                pointers.append((fid, len(job["requests"]), dict(path=target.path, sha256=target.digest,
                                                                 call=w["call_id"], span_sha256=job["digest"])))
            job["requests"].append(dict(call=w["call_id"], session=w["session_id"], tool=w["tool"],
                                        response=w["response_id"], parent=w["parent_session"], effort=label(w["effort"]),
                                        start=w["start"], end=w["start"] + w["duration_ms"],
                                        path=w["path"], model=label(w["model"]), digest=target.digest if final else None,
                                        base=target.base.hex() if final and w["tool"] == "Edit" and target.base else None))
    if any(len({label(w[key]) for w in writes} - {None}) > 1 for key in ("session", "model", "effort")):
        return unknown("ambiguous")
    if incomplete or sum(job["size"] for job in jobs.values()) > proof.LIMIT:
        return unknown("incomplete")
    if unsupported or missing or not writes:
        return unknown("unsupported" if unsupported else "no-match")
    result = dict(status="observed", source="obs-write-v1", session=writes[0]["session"], harness="claude-code",
                  model=_factor(writes, "model"), effort=_factor(writes, "effort"), commit=commit)
    if base:
        result["base"] = base
    offsets = {}
    total = 0
    for fid, job in jobs.items():
        offsets[fid] = total
        total += len(job["requests"])
    positions = [(offsets[fid] + i, item) for fid, i, item in pointers]
    facts = [proof.PIN, jobs, writes, positions, result, [vars(s.scope) for s in selections]]
    key = sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return Proof(list(jobs.values()), result, positions, key)


def execute(plan, seconds):
    if not isinstance(plan, Proof):
        return plan
    answer = proof.verify(plan.jobs, min(seconds, 5))
    if isinstance(answer, str):
        return unknown(answer)
    lines = answer["lines"]
    result = {**plan.result, **dict.fromkeys(answer["missing"])}
    result["writes"] = [dict(item, call_line=lines[i][0], result_line=lines[i][1]) for i, item in plan.pointers]
    return result
