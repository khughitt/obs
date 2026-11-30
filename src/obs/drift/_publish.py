"""Publication of derived drift episodes (docs/drift.md).

Derived ids are deterministic; published ids are state. One compact record per derived id
ever published survives the 24-hour display of its resolution, so a reopening always gets
a fresh published id (generation n > 0 is sha256("<derived id>:<n>")). A resolved entry
still on display when its episode reopens is kept, unchanged, under `previous`."""

import datetime
import hashlib
import json
from pathlib import Path

from obs.drift._catalog import series_id

SCHEMA = 1
STATE = "drift_state.json"
DISPLAY_MS = 86_400_000


def published_id(derived_id, generation):
    if generation == 0:
        return derived_id
    return hashlib.sha256(f"{derived_id}:{generation}".encode()).hexdigest()


def load_state(state_dir):
    path = Path(state_dir) / STATE
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {"schema": SCHEMA, "records": {}}, True
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError(f"unreadable {STATE}") from error
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError(f"unsupported {STATE} schema")
    return state, False


def _day_ms(text):
    day = datetime.date.fromisoformat(text)
    return int(datetime.datetime(day.year, day.month, day.day,
                                 tzinfo=datetime.timezone.utc).timestamp() * 1000)


def _view(found, record, last_seen, resolved):
    series = found["series"]
    view = {key: value for key, value in found.items()
            if key not in ("status", "resolution", "resolved_day")}
    view.update({
        "id": record["published_id"], "kind": "drift", "evidence_class": "inferred",
        "owner": None, "next_action": None, "first_seen": _day_ms(found["first_day"]),
        "last_seen": last_seen, "resolved_at": record["resolved_at"] if resolved else None,
        "resolution": found["resolution"] if resolved else None,
        "resolved_day": found["resolved_day"] if resolved else None,
        "superseded_by": None, "reopens": record["reopens"],
        "evidence": [f"index:{series_id(series['name'], series['category'])}:"
                     f"{series['harness']}:{found['first_day']}"]})
    return view


def _same_cell(a, b):
    return a["series"] == b["series"] and a["detector"] == b["detector"]


def publish(state, derived, now, evaluate_from):
    records = state["records"]
    open_derived = {item["derived_id"]: item for item in derived if item["status"] == "open"}
    resolved_derived = {item["derived_id"]: item for item in derived if item["status"] == "resolved"}
    for derived_id, found in open_derived.items():
        record = records.get(derived_id)
        if record is None:
            record = records[derived_id] = {
                "derived_id": derived_id, "published_id": derived_id, "generation": 0,
                "status": "open", "first_day": found["first_day"], "first_published_ms": now,
                "resolved_at": None, "display_until": None, "reopens": None}
        elif record["status"] == "resolved":
            if record["display_until"] is not None and record["display_until"] > now:
                # the resolved entry stays displayed, as it was, beside the reopening
                record.setdefault("previous", []).append(
                    {"finding": record["finding"], "display_until": record["display_until"]})
            previous = record["published_id"]
            record["generation"] += 1
            record.update(published_id=published_id(derived_id, record["generation"]),
                          status="open", first_published_ms=now, resolved_at=None,
                          display_until=None, reopens=previous)
        record["finding"] = _view(found, record, now, resolved=False)
    for derived_id, record in records.items():
        if record["status"] != "open" or derived_id in open_derived:
            continue
        record.update(status="resolved", resolved_at=now, display_until=now + DISPLAY_MS)
        closing = resolved_derived.get(derived_id)
        if closing is not None:
            record["finding"] = _view(closing, record, now, resolved=True)
            continue
        finding = dict(record["finding"])
        replacement = next((records[item["derived_id"]]["published_id"]
                            for item in open_derived.values() if _same_cell(item, finding)), None)
        finding.update(last_seen=now, resolved_at=now, resolution="revised", resolved_day=None,
                       superseded_by=replacement)
        record["finding"] = finding
    for derived_id, record in records.items():
        record["previous"] = [item for item in record.get("previous", [])
                              if item["display_until"] > now]
        if record["status"] != "resolved" or record["display_until"] is None:
            continue
        if record["display_until"] <= now:
            record["display_until"] = None
            record.pop("finding", None)
        elif derived_id in resolved_derived and record["finding"]["resolution"] != "revised":
            record["finding"] = _view(resolved_derived[derived_id], record,
                                      record["finding"]["last_seen"], resolved=True)
    cutoff = evaluate_from.isoformat()
    for derived_id in [key for key, record in records.items() if record["first_day"] < cutoff]:
        del records[derived_id]
    order = lambda item: (item["first_seen"], item["id"])
    episodes = sorted((r["finding"] for r in records.values() if r["status"] == "open"), key=order)
    resolved = [r["finding"] for r in records.values()
                if r["status"] == "resolved" and r["display_until"] is not None]
    resolved += [item["finding"] for r in records.values() for item in r["previous"]]
    return episodes, sorted(resolved, key=order)
