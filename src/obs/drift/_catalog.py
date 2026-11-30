"""The metric catalog: every column of the metric tables, classified in metrics.toml,
turned into series families (docs/drift.md)."""

from dataclasses import dataclass
import datetime
from pathlib import Path
import re
import tomllib


METRICS = Path(__file__).resolve().parents[3] / "metrics.toml"   # the repository root
METRIC_TABLES = ("sessions", "turns", "tool_calls", "skill_calls", "injections",
                 "turn_ends", "hook_runs", "record_counts", "field_presence")
REASONS = frozenset({"id", "timestamp", "dimension", "population filter", "raw source",
                     "ordinal", "model constant", "provenance label", "weight"})
RULES = frozenset({"rate", "median", "share", "transform", "kind_share", "presence"})
# unit -> the table whose rows it counts
UNIT_TABLE = {"sessions": "sessions", "human_turns": "sessions", "questions": "sessions",
              "questions_with_rec": "sessions", "active_hours": "sessions", "turns": "turns",
              "tool_calls": "tool_calls", "skill_calls": "skill_calls",
              "injections": "injections", "turn_ends": "turn_ends", "hook_runs": "hook_runs",
              "records": "record_counts", "seen": "field_presence"}
UNITS = frozenset(UNIT_TABLE)
ROW_UNIT = {"sessions": "sessions", "turns": "turns", "tool_calls": "tool_calls",
            "skill_calls": "skill_calls", "injections": "injections",
            "turn_ends": "turn_ends", "hook_runs": "hook_runs"}
TRANSFORMS = {"command_rates": ("sessions", "tasks_cmds", "sessions.tasks_cmds/human_turns", True),
              "long_waits": ("sessions", "waits", "sessions.waits>10m/human_turns", False),
              "bytes_by_kind": ("injections", "kind", "injections.bytes/turns", True)}
OTHER = "(other)"
UNRECOGNIZED = "(unrecognized)"
ALWAYS_OWN = frozenset({"NULL", UNRECOGNIZED})
_QUALIFIED = re.compile(r"^(?P<family>.+)\[(?P<category>[^\[\]]+)\]$")


@dataclass(frozen=True)
class Family:
    name: str
    table: str
    column: str
    rule: str
    unit: str
    categorical: bool
    shared_denominator: bool
    model_cell: bool
    transform: str | None = None
    inputs: tuple = ()
    baseline: bool = True

    def inputs_for(self, harness):
        return dict(self.inputs).get(harness, ())

    def loss_for(self, category):
        """Which movement loses coverage: "down", "up", or None for a value series."""
        if self.rule == "presence":
            return "down"
        if self.rule == "null_share":
            return "up"
        if self.rule == "kind_share":
            return "up" if category == UNRECOGNIZED else "down"
        if self.rule == "share" and category == "NULL":
            return "up"
        return None


@dataclass(frozen=True)
class Catalog:
    families: tuple
    evaluate_from: datetime.date
    min_denominator: dict
    min_share_rows: int
    expects: tuple
    breaks: tuple

    def family(self, name):
        for family in self.families:
            if family.name == name:
                return family
        raise KeyError(name)


def series_id(family, category):
    return family if category is None else f"{family}[{category}]"


def split_series(text):
    match = _QUALIFIED.match(text)
    return (match["family"], match["category"]) if match else (text, None)


def _watched_inputs(declaration):
    return ({f"{kind}/input:{name}" for kind, spec in declaration["watched"].items()
             for name in spec["inputs"]}
            | {f"applied:{site}/input:{name}" for site, names in declaration["applied"].items()
               for name in names})


def _decoded_inputs(item, declaration):
    if isinstance(item, str):
        field, where = item, None
    elif isinstance(item, dict) and set(item) == {"field", "where"}:
        field, where = item["field"], item["where"]
        if not isinstance(where, dict) or not where:
            raise ValueError(f"invalid decoded selector {item!r}")
    else:
        raise ValueError(f"invalid decoded input {item!r}")
    fields = declaration["fields"]
    if not isinstance(field, str) or field not in fields:
        raise ValueError(f"unknown decoded field {field!r}")
    spec = fields[field]
    union = spec["coverage_keys"]
    if not isinstance(union, list) or not all(isinstance(key, str) for key in union):
        raise ValueError(f"invalid coverage keys for {field}")
    if where is None:
        return union
    if any(key not in fields or type(value) not in (str, int, float, bool, type(None))
           for key, value in where.items()):
        raise ValueError(f"unknown decoded condition {where!r}")
    matches = [scope["coverage_keys"] for scope in spec.get("coverage_scopes", ())
               if scope["when"] == where and all(type(scope["when"][key]) is type(value)
                                                 for key, value in where.items())]
    if len(matches) != 1:
        raise ValueError(f"unknown or ambiguous decoded scope for {field}: {where!r}")
    if not set(matches[0]) <= set(union):
        raise ValueError(f"scope for {field} contains undeclared coverage keys")
    return matches[0]


def _family(table, column, entry, declarations):
    rule = entry.get("rule")
    if rule not in RULES:
        raise ValueError(f"{table}.{column}: unknown rule {rule!r}")
    baseline = entry.get("baseline", True)
    if not isinstance(baseline, bool):
        raise ValueError(f"{table}.{column}: baseline must be a boolean")
    model_cell = table not in ("record_counts", "field_presence")
    if rule == "kind_share":
        return Family(f"{table}.{column}", table, column, rule, "records", True, True, False,
                      baseline=baseline)
    if rule == "presence":
        return Family(table, table, column, rule, "seen", True, False, False, baseline=baseline)
    unit = entry.get("denominator")
    if unit not in UNITS:
        raise ValueError(f"{table}.{column}: unknown denominator {unit!r}")
    if "inputs" not in entry:
        raise ValueError(f"{table}.{column} lists no inputs (write inputs = {{}} for none)")
    inputs = []
    for harness, names in sorted(entry["inputs"].items()):
        if harness not in declarations:
            raise ValueError(f"{table}.{column}: unknown harness {harness!r}")
        declaration = declarations[harness]
        resolved = list(dict.fromkeys(key for item in names
                                      for key in _decoded_inputs(item, declaration)))
        unknown = sorted(set(resolved) - _watched_inputs(declaration))
        if unknown:
            raise ValueError(f"{table}.{column}: {harness} does not watch {', '.join(unknown)}")
        inputs.append((harness, tuple(resolved)))
    inputs = tuple(inputs)
    if rule == "transform":
        name = entry.get("transform")
        if name not in TRANSFORMS or TRANSFORMS[name][:2] != (table, column):
            raise ValueError(f"{table}.{column}: unknown transform {name!r}")
        categorical = TRANSFORMS[name][3]
        return Family(TRANSFORMS[name][2], table, column, rule, unit, categorical, categorical,
                      model_cell, name, inputs, baseline=baseline)
    if UNIT_TABLE[unit] != table:
        raise ValueError(f"{table}.{column}: denominator {unit} does not count {table} rows")
    if rule == "rate":
        return Family(f"{table}.{column}/{unit}", table, column, rule, unit, False, False,
                      model_cell, None, inputs, baseline=baseline)
    if rule == "median":
        return Family(f"{table}.{column}:median", table, column, rule, unit, False, False,
                      model_cell, None, inputs, baseline=baseline)
    return Family(f"{table}.{column}", table, column, rule, unit, True, True, model_cell,
                  None, inputs, baseline=baseline)


def _date(value, where):
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError as error:
        raise ValueError(f"{where}: {value!r} is not a YYYY-MM-DD date") from error


def load(conn, path=METRICS, overrides=None, *, declarations: dict) -> Catalog:
    """Classify every metric column; raise ValueError on any gap or unknown reference."""
    data = tomllib.loads(Path(path).read_text())
    data.update(overrides or {})
    columns = data.get("columns") or {}
    families = []
    for table in METRIC_TABLES:
        schema = [(row[1], not row[3] and not row[5])
                  for row in conn.execute(f"PRAGMA table_info({table})")]
        entries = columns.get(table) or {}
        extra = sorted(set(entries) - {name for name, _ in schema})
        if extra:
            raise ValueError(f"metrics.toml classifies {table}.{extra[0]}, "
                             "which the index does not have")
        for column, nullable in schema:
            entry = entries.get(column)
            if entry is None:
                raise ValueError(f"{table}.{column} is not classified in metrics.toml")
            if "exclude" in entry:
                if entry["exclude"] not in REASONS:
                    raise ValueError(f"{table}.{column}: unknown exclusion reason "
                                     f"{entry['exclude']!r}")
            else:
                families.append(_family(table, column, entry, declarations))
            if (nullable and entry.get("null_share", True) and entry.get("rule") != "share"
                    and table in ROW_UNIT):
                families.append(Family(f"null_share({table}.{column})", table, column,
                                       "null_share", ROW_UNIT[table], False, False,
                                       table not in ("record_counts", "field_presence")))
    by_name = {family.name: family for family in families}
    minima = data.get("min_denominator") or {}
    missing = sorted(UNITS - set(minima))
    if missing:
        raise ValueError(f"min_denominator has no value for {', '.join(missing)}")

    def checked(kind, item):
        family, category = split_series(str(item.get("series")))
        if family not in by_name:
            raise ValueError(f"{kind} names {item.get('series')!r}, which the catalog "
                             "does not produce")
        if kind == "expect" and category is None and by_name[family].shared_denominator:
            raise ValueError(f"expect for {item['series']!r} names a shared-denominator "
                             f"family directly; name a category, e.g. {family}[category]")
        if item.get("harness") not in declarations:
            raise ValueError(f"{kind} for {item['series']}: unknown harness "
                             f"{item.get('harness')!r}")
        if not item.get("reason"):
            raise ValueError(f"{kind} for {item['series']} gives no reason")
        return dict(item)

    expects = []
    for item in data.get("expect") or []:
        entry = checked("expect", item)
        if "min" not in entry and "max" not in entry:
            raise ValueError(f"expect for {entry['series']} has neither min nor max")
        expects.append(entry)
    breaks = []
    for item in data.get("break") or []:
        entry = checked("break", item)
        entry["day"] = _date(entry.get("day"), f"break for {entry['series']}")
        breaks.append(entry)
    return Catalog(tuple(families), _date(data.get("evaluate_from"), "evaluate_from"),
                   {unit: float(minima[unit]) for unit in UNITS},
                   int(data.get("min_share_rows", 20)), tuple(expects), tuple(breaks))
