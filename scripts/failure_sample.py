"""Draw a private sample of failed calls and score labels against a labeller's answers.

`draw` writes the cases without their labels, and the labels apart, under a private
directory it creates. `score` reads those and the answers, and prints counts only.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
from math import sqrt
import os
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from obs.evidence import failures  # noqa: E402
from obs.index import db  # noqa: E402

DAY_MS = 86_400_000
WINDOWS = (14, 28)
PER_SESSION = 2
ABSTAIN = ("unclassified", "multiple")
MODES = frozenset(failures.KINDS) - frozenset(ABSTAIN)
KINDS = frozenset({"agent", "expected", "environment", "guard", "user"})
NONE, UNSURE = "none of these", "cannot tell"
STOP_SHARE = 0.10
Z = 1.959963984540054


def _failed(conn, harness, since_ms, now_ms):
    rows = conn.execute(
        "SELECT c.call_id, c.session_id, c.at_ms, c.tool, f.path, c.failure_mode, c.failure_kind "
        "FROM tool_calls_unique c JOIN files f ON f.file_id = c.file_id "
        "WHERE c.harness = ? AND c.is_error = 1 AND c.at_ms >= ? AND c.at_ms < ? "
        "ORDER BY c.call_id, c.session_id", (harness, since_ms, now_ms))
    return [dict(zip(("call_id", "session", "at_ms", "tool", "path", "failure_mode", "failure_kind"), row,
                     strict=True)) for row in rows]


def _with_descendants(conn, harness, excluded):
    parents = {}
    for session, parent in conn.execute(
            "SELECT session_id, parent_session FROM sessions WHERE harness = ?", (harness,)):
        parents.setdefault(session, set()).update([parent] if parent is not None else [])
    named = set()
    for key in excluded:
        owner, separator, session = key.partition(":")
        if not separator or not session:
            raise ValueError(f"exclusion {key!r} is not <harness>:<session>")
        if owner == harness:
            if session not in parents:
                raise ValueError(f"exclusion {key!r} names no indexed session")
            named.add(session)

    def below(session):
        seen, pending = set(), [session]
        while pending:
            session = pending.pop()
            if session in named:
                return True
            if session not in seen:
                seen.add(session)
                pending += parents.get(session, ())
        return False
    return below


def draw(conn, harness, *, seed, now_ms, excluded, size=100):
    """A seeded sample of failed, labelled calls: at most two to a session."""
    below = _with_descendants(conn, harness, excluded)
    for days in WINDOWS:
        failed = _failed(conn, harness, now_ms - days * DAY_MS, now_ms)
        eligible = [row for row in failed if not below(row["session"])]
        labelled = [row for row in eligible if row["failure_mode"] is not None]
        random.Random(seed).shuffle(labelled)
        taken, per_session = [], Counter()
        for row in labelled:
            if len(taken) < size and per_session[row["session"]] < PER_SESSION:
                per_session[row["session"]] += 1
                taken.append(row)
        if len(taken) == size:
            break
    cases, predictions = [], []
    for number, row in enumerate(taken):
        case = f"{harness}-{number:03d}"
        cases.append({"case": case, "harness": harness,
                      "store": "work" if "/.claude-work/" in row["path"] else "personal",
                      **{key: row[key] for key in ("call_id", "session", "at_ms", "tool", "path")}})
        predictions.append({"case": case, "failure_mode": row["failure_mode"], "failure_kind": row["failure_kind"]})
    return {"harness": harness, "seed": seed, "now_ms": now_ms, "days": days, "requested": size,
            "failed_calls": len(failed), "excluded_calls": len(failed) - len(eligible),
            "unlabelled": len(eligible) - len(labelled), "labelled_calls": len(labelled),
            "cases": cases, "predictions": predictions}


def wilson(count, total):
    if not total:
        return None
    share, scale = count / total, 1 + Z * Z / total
    centre = share + Z * Z / (2 * total)
    half = Z * sqrt(share * (1 - share) / total + Z * Z / (4 * total * total))
    return (centre - half) / scale, (centre + half) / scale


def _share(count, total):
    return count / total if total else None


def _scored(pairs, abstain):
    """Counts over (predicted, answered); `abstain` values assert nothing."""
    asserted = [(p, a) for p, a in pairs if p not in abstain]
    silent = [(p, a) for p, a in pairs if p in abstain]
    right = sum(p == a for p, a in asserted)
    unsure = sum(a == UNSURE for _, a in asserted)
    wrong = len(asserted) - right - unsure
    missed = sum(a not in (NONE, UNSURE) for _, a in silent)
    named = sum(a not in (NONE, UNSURE) for _, a in pairs)
    return {"right": right, "wrong": wrong, "asserted_cannot_tell": unsure, "missed": missed,
            "wrong_share": _share(wrong, right + wrong), "wrong_interval": wilson(wrong, right + wrong),
            "strict_wrong_share": _share(wrong + unsure, len(asserted)),
            "caught": right, "named": named, "caught_share": _share(right, named),
            "caught_interval": wilson(right, named)}


def _scores(rows):
    modes = [(row["failure_mode"], row["mode"]) for row in rows]
    result = _scored(modes, ABSTAIN)
    result.update(cases=len(rows), cannot_tell=sum(a == UNSURE for _, a in modes),
                  stop=result["wrong_share"] is not None and result["wrong_share"] > STOP_SHARE,
                  **{name: sum(p == name for p, _ in modes) for name in ABSTAIN})
    table = Counter((p, a) for p, a in modes if p != a and a != UNSURE and not (p in ABSTAIN and a == NONE))
    result["table"] = [{"predicted": p, "answered": a, "count": count} for (p, a), count in sorted(table.items())]
    return {"mode": result, "kind": _scored([(row["failure_kind"], row["kind"]) for row in rows], (None,))}


def score(cases, predictions, answers):
    expected = [case["case"] for case in cases]
    if sorted(row["case"] for row in predictions) != sorted(expected):
        raise ValueError("predictions do not match the cases")
    if sorted(row["case"] for row in answers) != sorted(expected):
        raise ValueError("answers do not cover each case exactly once")
    for row in answers:
        if row["mode"] not in MODES | {NONE, UNSURE} or row["kind"] not in KINDS | {UNSURE}:
            raise ValueError(f"unlisted answer for {row['case']}")
    labels, answered = ({row["case"]: row for row in rows} for rows in (predictions, answers))
    rows = [{"store": case["store"],
             **{key: labels[case["case"]][key] for key in ("failure_mode", "failure_kind")},
             **{key: answered[case["case"]][key] for key in ("mode", "kind")}} for case in cases]
    stores = sorted({row["store"] for row in rows})
    return {**_scores(rows), "stores": {store: _scores([row for row in rows if row["store"] == store])
                                        for store in stores}}


def _write(path, text):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)


def _lines(rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


def _read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("draw", "score"):
        command = commands.add_parser(name)
        command.add_argument("--harness", required=True, choices=("claude-code", "codex"))
        command.add_argument("--private-dir", required=True, type=Path)
    drawing = commands.choices["draw"]
    drawing.add_argument("--state-dir", required=True, type=Path)
    drawing.add_argument("--seed", required=True, type=int)
    drawing.add_argument("--now-ms", required=True, type=int)
    drawing.add_argument("--size", type=int, default=100)
    drawing.add_argument("--exclude", type=Path, help="one qualified session key per line")
    options = parser.parse_args(argv)
    out, prefix = options.private_dir, options.harness
    if options.command == "draw":
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(out, 0o700)
        excluded = set(options.exclude.read_text().split()) if options.exclude else set()
        with closing(db.open_index_readonly(options.state_dir)) as conn:
            drawn = draw(conn, options.harness, seed=options.seed, now_ms=options.now_ms,
                         excluded=excluded, size=options.size)
        summary = {key: value for key, value in drawn.items() if key not in ("cases", "predictions")}
        _write(out / f"{prefix}-cases.jsonl", _lines(drawn["cases"]))
        _write(out / f"{prefix}-predictions.jsonl", _lines(drawn["predictions"]))
        _write(out / f"{prefix}-draw.json", json.dumps({**summary, "drawn": len(drawn["cases"])}, indent=2) + "\n")
        print(json.dumps({**summary, "drawn": len(drawn["cases"])}))
        return 0
    result = score(*(_read(out / f"{prefix}-{name}.jsonl") for name in ("cases", "predictions", "answers")))
    _write(out / f"{prefix}-score.json", json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
