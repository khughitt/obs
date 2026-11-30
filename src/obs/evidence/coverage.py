"""Record counts and field presence: what each transcript record carried, kept beside the
values it produced, so a value at zero can be told from a value whose inputs vanished."""

from datetime import datetime, timezone


def get_path(record, path):
    """The value at a dotted path, or None when any step is missing or not a mapping."""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def day_of(at_ms):
    if at_ms is None:
        return None
    return datetime.fromtimestamp(at_ms / 1000, timezone.utc).date().isoformat()


def _bucket(state):
    return state.setdefault("coverage", {"records": {}, "fields": {}})


def count(state, session_id, day, kind, known, record, watched):
    """Count one record of `kind`; for a watched kind, count each source field and each
    input (present when any of its fallback fields is). Undated records are not counted."""
    if day is None:
        return
    bucket = _bucket(state)
    key = f"{session_id or ''}\t{day}\t{kind}"
    entry = bucket["records"].setdefault(key, [int(bool(known)), 0])
    entry[1] += 1
    spec = watched.get(kind)
    if spec is None:
        return
    for path in spec["sources"]:
        _field(bucket, key, path, get_path(record, path) is not None)
    for name, paths in spec["inputs"].items():
        _field(bucket, key, f"input:{name}",
               any(get_path(record, path) is not None for path in paths))


def applied(state, session_id, day, site, inputs):
    """Count one application of metric values at a parser use site: for each input, whether
    the record the parser actually drew the value from carried it. This is effective input
    coverage, over exactly the population the value comes from."""
    if day is None:
        return
    bucket = _bucket(state)
    key = f"{session_id or ''}\t{day}\tapplied:{site}"
    for name, present in inputs.items():
        _field(bucket, key, f"input:{name}", present)


def _field(bucket, key, field, present):
    entry = bucket["fields"].setdefault(f"{key}\t{field}", [0, 0])
    entry[0] += 1
    entry[1] += int(present)


def rows(state):
    """(record_counts rows, field_presence rows) accumulated in `state`, without file_id."""
    bucket = state.get("coverage") or {"records": {}, "fields": {}}
    records = []
    for key, (known, total) in sorted(bucket["records"].items()):
        session_id, day, kind = key.split("\t")
        records.append({"session_id": session_id, "day": day, "record_kind": kind,
                        "known": known, "records": total})
    fields = []
    for key, (seen, present) in sorted(bucket["fields"].items()):
        session_id, day, kind, field = key.split("\t")
        fields.append({"session_id": session_id, "day": day, "record_kind": kind,
                       "field": field, "seen": seen, "present": present})
    return records, fields
