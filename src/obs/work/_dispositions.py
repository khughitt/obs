"""Read immutable decision sets in publication order, independently of attribution."""

from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re

from obs.evidence import schemas

DIRECTORY = Path(__file__).resolve().parents[3] / "vendor/flows/schemas"
DOCUMENTS = {doc["$id"]: doc for doc in (
    json.loads((DIRECTORY / f"review-{name}.schema.json").read_text(encoding="utf-8"))
    for name in ("record", "decisions"))}
INSTANT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
                     re.IGNORECASE | re.ASCII)
LABELS = ("disposition", "decision", "delegated decision", "adoption", "delegated adoption")


def instant(text):
    if not INSTANT.fullmatch(text):
        raise ValueError("invalid evidence time")
    return datetime.fromisoformat(text.upper())


def stored(data, kind):
    value = schemas.decode(data.decode("utf-8"))
    if not schemas.matches(value, {"$ref": "#/$defs/stored"}, DOCUMENTS, f"urn:flows:review-{kind}:1"):
        raise ValueError("invalid stored document")
    instant(value["recorded"]["at"])
    return value


def _decode(data):
    doc = stored(data, "decisions")
    recorder = doc["recorded"]["recorder"]
    if recorder["binding"] == "call" and "stamp" not in recorder:
        raise ValueError("missing recorder stamp")
    for event in doc["events"]:
        actor = event.get("human") or event.get("delegated")
        if actor:
            instant(actor["at"])
    return doc


def _note(doc, number):
    recorder = doc["recorded"]["recorder"]
    by = recorder.get("stamp") if recorder["binding"] == "call" else recorder["harness"]
    review = doc["review"]
    counts = Counter(("delegated " if "delegated" in e else "") + e["type"] for e in doc["events"])
    labels = ", ".join(f"{label} {counts[label]}" for label in LABELS if counts[label])
    return f"review decisions: {review['kind']} round {review['round']} set {number} — {labels}; by: {by}"


def _valid(event, findings, kind, decisions):
    if revision := event.get("revision"):
        if ("tree" in revision) != (kind == "impl"):
            return False
        for key, field in (("secondary", "repository"), ("attachments", "name")):
            items = revision.get(key, [])
            if len({item[field] for item in items}) != len(items):
                return False
    delegated = event.get("delegated", {})
    if event["type"] == "adoption":
        return delegated.get("decider") != "reviewer" or "round" in delegated
    finding = findings.get(event["finding"])
    if not finding or ("owner" in event and event["outcome"] != "deferred"):
        return False
    current = decisions.get(event["finding"])
    if event["type"] == "disposition":
        if current and "choice" in event and event["choice"] != current["choice"]:
            return False
        return event["outcome"] != "decided" or finding["kind"] == "decision"
    if finding["kind"] != "decision" or "round" in delegated:
        return False
    if delegated and (finding["decision"]["decider"] != "user" or current and "human" in current):
        return False
    words = (event.get("human") or delegated).get("words", "").strip()
    options = {item["id"] for item in finding["decision"].get("options", [])}
    return words not in options or words == event["choice"]


def _sets(record, digest, files, texts, start, duplicates):
    kind, n = record["artifact"]["kind"], record["round"]
    prefix = f"review-{kind}-{n}-decisions-"
    pattern = re.compile(rf"{prefix}([1-9][0-9]*)\.json", re.ASCII)
    receipt = re.compile(rf"review decisions: {kind} round {n} set ([1-9][0-9]*)\b")
    ledger, notes = defaultdict(list), defaultdict(list)
    for i, text in enumerate(texts):
        if match := receipt.match(text):
            notes[match[1]].append(i)
        if text.startswith("attached: ") and (match := pattern.fullmatch(text[10:].partition(" (")[0])):
            ledger[match[1]].append(i)
    numbers = notes.keys() | ledger.keys() | {m[1] for name in files if (m := pattern.fullmatch(name))}
    ordered = sorted(numbers, key=lambda k: (len(k), k))
    unknown = False
    latest, decisions = {}, {}
    findings = {item["id"]: item for item in record["findings"]}
    last = start
    for expected, k in enumerate(ordered, 1):
        name = f"{prefix}{k}.json"
        if len(notes[k]) > 1 or len(ledger[k]) > 1 or name in duplicates:
            return "conflict", {}
        if k != str(expected) or not notes[k] or not ledger[k]:
            unknown = True
        for i in ledger[k] + notes[k]:
            if i <= last:
                return "conflict", {}
            last = i
        data = files.get(name)
        try:
            doc = _decode(data) if data else None
        except (ValueError, OverflowError, RecursionError):
            doc = None
        if doc is None:
            unknown = True
            continue
        if doc["review"] != dict(kind=kind, task=record["task"], round=n, record_sha256=digest):
            return "conflict", {}
        if notes[k] and _note(doc, k) != texts[notes[k][0]]:
            return "conflict", {}
        source = {"name": name, "sha256": sha256(data).hexdigest()}
        for i, event in enumerate(doc["events"]):
            if not _valid(event, findings, kind, decisions):
                return "conflict", {}
            if event["type"] == "decision":
                decisions[event["finding"]] = event
            elif event["type"] == "disposition":
                latest[event["finding"]] = {key: event[key] for key in ("outcome", "owner", "revision")
                                            if key in event}
                latest[event["finding"]]["source"] = {**source, "event": i}
    return ("unknown", {}) if unknown else ("readable", latest)


def evidence(record, digest, files, texts, start, duplicates=()):
    state, latest = _sets(record, digest, files, texts, start, duplicates)
    pending = {"status": "unknown", "reason": "incomplete"}
    return {"status": "bound", "author": pending, "model_estimate": pending, "dispositions": state,
            "findings": [{"id": f["id"], "severity": f["severity"], "kind": f["kind"],
                          "disposition": latest.get(f["id"])} for f in record["findings"]]}
