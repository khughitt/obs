"""Reconcile recorded review notes and inferred review candidates into one series per
artifact of a task. One source per series; notes match reviews one to one; a
recorded series is complete only with known arrivals, claimed numbers equal to arrival
order, and every earlier candidate matched."""

import bisect

from obs.evidence import review_text


def _match(note, inferred, human_turns, taken):
    """The unmatched candidate this note records: in the recipient session, at or before
    the note, with no human turn between them."""
    if note["recipient"] is None:
        return None
    turns = human_turns.get(note["recipient"], [])
    best = None
    for candidate in inferred:
        if candidate["locator"] in taken or candidate["session"] != note["recipient"] \
                or candidate["at_ms"] > note["at_ms"]:
            continue
        later = bisect.bisect_right(turns, candidate["at_ms"])
        if later < len(turns) and turns[later] <= note["at_ms"]:
            continue
        if best is None or candidate["at_ms"] > best["at_ms"]:
            best = candidate
    return best


def _round(n, at_ms, verdict, findings, evidence, recipient, locator, artifact_path):
    return {"n": n, "at_ms": at_ms, "verdict": verdict, "findings": findings,
            "rubric": review_text.rubric_of(findings), "evidence": evidence,
            "recipient": recipient, "locator": locator, "artifact_path": artifact_path}


def _recorded(artifact, notes, inferred, human_turns):
    notes = sorted(notes, key=lambda item: (item["at_ms"], item["note_index"]))
    taken, rounds, disagreements, reason = set(), [], [], None
    for note in notes:
        candidate = _match(note, inferred, human_turns, taken)
        if candidate is None:
            reason = reason or "unmatched_arrival"
        else:
            taken.add(candidate["locator"])
            for field, ours, theirs in (("verdict", note["verdict"], candidate["verdict"]),
                                        ("artifact", note["artifact"], candidate["artifact"]),
                                        ("findings", note["findings"], candidate["labels"])):
                if ours != theirs:
                    disagreements.append({"note_index": note["note_index"], "field": field})
        rounds.append(_round(note["round"], candidate["at_ms"] if candidate else note["at_ms"],
                             note["verdict"], note["findings"], "claimed", note["recipient"],
                             f"tasks:note{note['note_index']}",
                             candidate["artifact_path"] if candidate else None))
    rounds.sort(key=lambda r: r["at_ms"])
    if reason is None and [r["n"] for r in rounds] != list(range(1, len(rounds) + 1)):
        reason = "numbering"
    last = rounds[-1]["at_ms"]
    if reason is None and any(c["at_ms"] <= last and c["locator"] not in taken
                              for c in inferred if c["artifact"] == artifact):
        reason = "unmatched_candidate"
    return {"artifact": artifact, "source": "recorded", "complete": reason is None,
            "reason": reason, "rounds": rounds, "disagreements": disagreements}


def series(recorded, inferred, human_turns):
    out = []
    recorded_artifacts = {note["artifact"] for note in recorded}
    for artifact in sorted(recorded_artifacts):
        out.append(_recorded(artifact, [n for n in recorded if n["artifact"] == artifact],
                             inferred, human_turns))
    for artifact in sorted({c["artifact"] for c in inferred} - recorded_artifacts - {"unknown"}):
        items = sorted((c for c in inferred if c["artifact"] == artifact), key=lambda c: c["at_ms"])
        out.append({"artifact": artifact, "source": "inferred", "complete": True, "reason": None,
                    "rounds": [_round(n, c["at_ms"], c["verdict"], c["labels"], "inferred", c["session"],
                                      c["locator"], c["artifact_path"])
                               for n, c in enumerate(items, 1)],
                    "disagreements": []})
    return out
