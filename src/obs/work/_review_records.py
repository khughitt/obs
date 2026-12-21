"""Bind a claimed review note to its stored record and reservation, never to a later gate."""

from collections import Counter
from datetime import timezone
import hashlib
import json
from pathlib import Path
import re

from obs.evidence import schemas
from obs.work._dispositions import evidence, instant, stored

PREFIX = re.compile(r"review: (spec|plan|impl) round ([1-9]\d*) — ")


def _unique(items, key):
    keys = {item[key] for item in items}
    if len(keys) != len(items):
        raise ValueError("duplicate review entry")
    return keys


def _stored(data):
    record = stored(data, "record")
    ref = record["artifact"]["ref"]
    _unique(ref.get("secondary", []), "repository")
    _unique(ref.get("attachments", []), "name")
    _unique(record["findings"], "id")
    for finding in record["findings"]:
        if decision := finding.get("decision"):
            options = _unique(decision.get("options", []), "id")
            recommendation = decision["recommendation"]
            if "option" in recommendation and recommendation["option"] not in options:
                raise ValueError("unknown recommended option")
    return record, instant(record["recorded"]["at"]).astimezone(timezone.utc)


def _note(record):
    counts = Counter(item["severity"] for item in record["findings"])
    findings = ", ".join(f"{s.capitalize()} {counts[s]}" for s in ("critical", "important", "minor")
                         if counts[s]) or "none"
    return (f"review: {record['artifact']['kind']} round {record['round']} — verdict: {record['verdict']}; "
            f"findings: {findings}; reviewer: {record['reviewer']['label']}")


def _reservation_matches(marker, record):
    if not isinstance(marker, dict) or type(marker.get("schema")) is not int or type(marker.get("round")) is not int:
        raise ValueError("invalid reservation")
    writer = marker.get("writer")
    ref = record["artifact"]["ref"]
    # The producer reserves the exact bound tree, but only the file's canonical identity.
    reserved = ref if "tree" in ref else {k: ref[k] for k in ("repository", "path", "blob")}
    return (marker.get("schema") == 1 and marker.get("kind") == "round-reservation"
            and marker.get("task") == record["task"] and marker["round"] == record["round"]
            and marker.get("artifact_kind") == record["artifact"]["kind"]
            and marker.get("artifact") == reserved and isinstance(writer, dict)
            and writer.get("command") == "review" and writer.get("input_sha256") == record["input_sha256"]
            and writer.get("session") == record["reviewer"].get("session"))


def _revision(task_id, key, note, files, bound):
    kind, number = key
    name = f"review-{kind}-{number}.json"
    data = files.get(name)
    if data is None:
        return {"status": "unknown"}
    record, at = _stored(data)
    if (record["task"] != task_id or (record["artifact"]["kind"], record["round"]) != key
            or _note(record) != note):
        return {"status": "conflict"}
    reservation = files.get(f"round-{kind}-{number}.json")
    if reservation is None:
        return {"status": "unknown"}
    marker = schemas.decode(reservation.decode("utf-8"))
    if not _reservation_matches(marker, record):
        return {"status": "conflict"}
    bound.update(record)
    recorded = record["recorded"]
    result = {"status": "bound", "ref": record["artifact"]["ref"], "mode": recorded["mode"],
              "at": at.isoformat(), "source": {"name": name, "sha256": hashlib.sha256(data).hexdigest()}}
    if "relay" in recorded:
        result["relay"] = recorded["relay"]
    return result


def _by_round(texts):
    groups = {}
    for text in texts:
        if match := PREFIX.match(text.strip()):
            try:
                number = int(match[2])
            except ValueError:  # Beyond the interpreter's integer conversion limit.
                continue
            groups.setdefault((match[1], number), []).append(text.strip())
    return groups


def _read(task_id, key, text, files, bound):
    try:
        return _revision(task_id, key, text, files, bound)
    except (ValueError, RecursionError, OverflowError):
        return {"status": "unknown"}


def conflicts(task_id, texts, files):
    """Partial history can show disagreement but never prove a binding."""
    return {key for key, notes in _by_round(texts).items()
            if len(notes) > 1 or _read(task_id, key, notes[0], files, {})["status"] == "conflict"}


def bind(show, events, inputs):
    """Use the selected copy's exact bytes, only for files listed by tasks show.

    tasks show checks the declared archives, hashes and note counts and returns
    their notes before the inline suffix. Even a malformed verdict can be a rival.
    """
    notes = show["task"]["notes"]
    texts = [note["text"].strip() for note in notes]
    addresses = _by_round(texts)
    duplicates = {name for name, count in Counter(item["name"] for item in show.get("files") or []).items()
                  if count > 1}
    files = {}
    for item in show.get("files") or []:
        name = item["name"]
        path = Path(item["path"])
        data = inputs.get(path)
        if name == path.name and name not in duplicates:
            files[name] = data if data is not None and len(data) == item["bytes"] else None
    reviews = [(event, json.loads(event["detail"])) for event in events if event["kind"] == "review"]
    parsed = Counter((detail["artifact"], detail["round"]) for _, detail in reviews)
    for event, detail in reviews:
        key = detail["artifact"], detail["round"]
        text = notes[event["note_index"]]["text"].strip()
        bound = {}
        if parsed[key] > 1 or len(addresses.get(key, ())) > 1:
            revision = {"status": "conflict"}
        else:
            revision = _read(event["task_id"], key, text, files, bound)
        detail["revision"] = revision
        if bound:
            detail["review_evidence"] = evidence(bound, revision["source"]["sha256"], files, texts,
                                                 event["note_index"], duplicates)
            if "comparison" in bound:
                detail["comparison"] = bound["comparison"]
        else:
            detail["review_evidence"] = {"status": revision["status"]}
        event["detail"] = json.dumps(detail, sort_keys=True)
