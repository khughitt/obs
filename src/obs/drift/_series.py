"""Daily cells: each series family's value per UTC day, harness, model and category,
computed from the index as it is now (docs/drift.md).

Staging copies the observation window into TEMP tables once: main-line sessions, and
their turns, tool calls, skill calls, injections, turn ends and hook runs with one row
per response, call or turn end (the first file holding it). Record counts and field presence cover every file.

Families that read the same staged table share its scans (`_Scans`): one grouped pass per
level gives every rate, null share and denominator of the table, and one pass per median
column gives both levels."""

from collections import defaultdict
from dataclasses import dataclass
import datetime
import statistics

from obs.drift._catalog import UNIT_TABLE

NO_MODEL = "(none)"


@dataclass(frozen=True)
class Cell:
    numerator: float
    denominator: float
    value: float | None
    evaluable: bool


def _live(table, alias, partition):
    # The live sessions drive the join (CROSS JOIN pins that order), so only their files'
    # rows are read, through the table's (file_id, ...) primary key. The window's sort
    # leaves the staged rows in partition order.
    return f"""CREATE TEMP TABLE drift_{alias} AS
      SELECT * FROM (
        SELECT x.*, date(x.at_ms / 1000, 'unixepoch') AS day,
               COALESCE({'x.model' if table == 'turns' else 's.model_first'}, '{NO_MODEL}') AS mkey,
               ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY x.file_id) AS copy
        FROM live_sessions s CROSS JOIN {table} x
          ON x.file_id = s.file_id AND x.session_id = s.session_id
        WHERE date(x.at_ms / 1000, 'unixepoch') BETWEEN :first AND :last)
      WHERE copy = 1"""


STAGE = (
    "DROP TABLE IF EXISTS temp.drift_sessions",
    f"""CREATE TEMP TABLE drift_sessions AS
      SELECT s.*, date(s.start_ms / 1000, 'unixepoch') AS day,
             COALESCE(s.model_first, '{NO_MODEL}') AS mkey
      FROM live_sessions s
      WHERE s.start_ms IS NOT NULL
        AND date(s.start_ms / 1000, 'unixepoch') BETWEEN :first AND :last""",
    "DROP TABLE IF EXISTS temp.drift_turns",
    _live("turns", "turns", "x.harness, x.response_id"),
    "DROP TABLE IF EXISTS temp.drift_tools",
    _live("tool_calls", "tools", "x.harness, x.call_id"),
    "DROP TABLE IF EXISTS temp.drift_skills",
    _live("skill_calls", "skills", "x.harness, x.call_id, x.skill"),
    "DROP TABLE IF EXISTS temp.drift_turn_ends",
    _live("turn_ends", "turn_ends", "x.harness, x.turn_end_id"),
    "DROP TABLE IF EXISTS temp.drift_hook_runs",
    _live("hook_runs", "hook_runs", "x.harness, x.turn_end_id, x.seq"),
    "DROP TABLE IF EXISTS temp.drift_injections",
    # mkey follows the joined drift_turns row's own model (the turn that carried the
    # injection), not the session's model_first: drift_turns is what drift_bytes_by_kind's
    # denominator (COUNT(*) FROM drift_turns) groups by, so the numerator and denominator
    # must key on the same model. Each injection probes its one staged turn through
    # drift_turns_by_file (CROSS JOIN pins that order): injections has no index on
    # response_id, so the other order rereads a file's injections for every turn in it.
    "CREATE INDEX temp.drift_turns_by_file ON drift_turns (file_id, response_id)",
    """CREATE TEMP TABLE drift_injections AS
      SELECT x.*, date(x.at_ms / 1000, 'unixepoch') AS day, t.mkey AS mkey
      FROM injections x
      CROSS JOIN drift_turns t
        ON t.file_id = x.file_id AND t.response_id = x.response_id AND t.harness = x.harness
      WHERE date(x.at_ms / 1000, 'unixepoch') BETWEEN :first AND :last""",
    "DROP TABLE IF EXISTS temp.drift_records",
    "CREATE TEMP TABLE drift_records AS SELECT * FROM record_counts WHERE day BETWEEN :first AND :last",
    "DROP TABLE IF EXISTS temp.drift_presence",
    "CREATE TEMP TABLE drift_presence AS SELECT * FROM field_presence WHERE day BETWEEN :first AND :last",
)
STAGE_TABLE = {"sessions": "drift_sessions", "turns": "drift_turns", "tool_calls": "drift_tools",
               "skill_calls": "drift_skills", "injections": "drift_injections",
               "turn_ends": "drift_turn_ends", "hook_runs": "drift_hook_runs",
               "record_counts": "drift_records", "field_presence": "drift_presence"}
DEN = {"sessions": "COUNT(*)", "human_turns": "SUM(human_turns)", "questions": "SUM(questions)",
       "questions_with_rec": "SUM(questions_with_rec)",
       "active_hours": "SUM(active_seconds) / 3600.0", "turns": "COUNT(*)",
       "tool_calls": "COUNT(*)", "skill_calls": "COUNT(*)", "injections": "COUNT(*)",
       "turn_ends": "COUNT(*)", "hook_runs": "COUNT(*)",
       "records": "SUM(records)"}
# (model expression, GROUP BY): the harness-level cell, then the harness x model cell
LEVELS = (("NULL", "day, harness"), ("mkey", "day, harness, mkey"))


def _numerator(family):
    return f"SUM({family.column}{' IS NULL' if family.rule == 'null_share' else ''})"


class _Scans:
    """The reads of the staged tables that several families share, each run once per
    compute."""

    def __init__(self, conn, catalog):
        self.conn, self.catalog = conn, catalog
        self._totals, self._medians = {}, {}

    def totals(self, table, model, group, *terms):
        """Rows of (day, harness, model, *terms) for one level of `table`, in group order,
        from the single grouped scan that evaluates every sum and denominator the catalog's
        rate and null-share families read from it."""
        if (table, group) not in self._totals:
            shared = list(dict.fromkeys((
                "COUNT(*)",
                *(DEN[unit] for unit, counted in UNIT_TABLE.items() if counted == table and unit in DEN),
                *(_numerator(family) for family in self.catalog.families
                  if family.table == table and family.rule in ("rate", "null_share")))))
            rows = self.conn.execute(
                f"SELECT day, harness, {model}, {', '.join(shared)} "
                f"FROM {STAGE_TABLE[table]} GROUP BY {group}").fetchall()
            self._totals[(table, group)] = shared, rows
        shared, rows = self._totals[(table, group)]
        positions = [3 + shared.index(term) for term in terms]
        return [(*row[:3], *(row[position] for position in positions)) for row in rows]

    def medians(self, family, model):
        """Rows of (day, harness, model, median, values) for one level, in group order. One
        pass over the column serves both levels: a harness-level group is its models'
        values together. The median of an even count is the mean of the middle two."""
        key = (family.table, family.column)
        if key not in self._medians:
            by_model = defaultdict(list)
            for day, harness, mkey, value in self.conn.execute(
                    f"SELECT day, harness, {'mkey' if family.model_cell else 'NULL'}, {family.column} "
                    f"FROM {STAGE_TABLE[family.table]} WHERE {family.column} IS NOT NULL"):
                by_model[(day, harness, mkey)].append(value)
            by_harness = defaultdict(list)
            for (day, harness, _), values in by_model.items():
                by_harness[(day, harness)].extend(values)
            self._medians[key] = {
                "NULL": [(day, harness, None, statistics.median(by_harness[day, harness]),
                          len(by_harness[day, harness])) for day, harness in sorted(by_harness)],
                "mkey": [(*group, statistics.median(by_model[group]), len(by_model[group]))
                         for group in sorted(by_model)]}
        return self._medians[key][model]


def compute(conn, catalog, first, last):
    params = {"first": first.isoformat(), "last": last.isoformat()}
    for statement in STAGE:
        if ":first" in statement:
            conn.execute(statement, params)
        else:
            conn.execute(statement)
    cells, scans = {}, _Scans(conn, catalog)
    for family in catalog.families:
        builder = BUILDERS[family.transform or family.rule]
        for model, group in (LEVELS if family.model_cell else LEVELS[:1]):
            builder(scans, catalog, family, model, group, cells)
    return cells


def _put(cells, catalog, family, day, harness, model, category, numerator, denominator,
         value=None):
    numerator, denominator = float(numerator or 0), float(denominator or 0)
    if value is None and family.rule != "median" and denominator > 0:
        value = numerator / denominator
    evaluable = value is not None and denominator >= catalog.min_denominator[family.unit]
    key = (family.name, harness, model, category)
    cells.setdefault(key, {})[datetime.date.fromisoformat(day)] = Cell(
        numerator, denominator, value, evaluable)


def _categorical(cells, catalog, family, rows, denominators):
    """Rows of (day, harness, model, category, numerator) over shared denominators; every
    category seen in the range gets a zero cell on each day its group has a denominator."""
    counts, categories = {}, defaultdict(set)
    for day, harness, model, category, numerator in rows:
        counts[(day, harness, model, category)] = numerator
        categories[(harness, model)].add(category)
    for day, harness, model, denominator in denominators:
        for category in categories[(harness, model)]:
            _put(cells, catalog, family, day, harness, model, category,
                 counts.get((day, harness, model, category), 0), denominator)


def _rate(scans, catalog, family, model, group, cells):
    for day, harness, key, numerator, denominator in scans.totals(
            family.table, model, group, _numerator(family), DEN[family.unit]):
        _put(cells, catalog, family, day, harness, key, None, numerator, denominator)


def _null_share(scans, catalog, family, model, group, cells):
    for day, harness, key, numerator, denominator in scans.totals(
            family.table, model, group, _numerator(family), "COUNT(*)"):
        _put(cells, catalog, family, day, harness, key, None, numerator, denominator)


def _median(scans, catalog, family, model, group, cells):
    for day, harness, key, median, rows in scans.medians(family, model):
        _put(cells, catalog, family, day, harness, key, None, median, rows, value=float(median))


def _share(scans, catalog, family, model, group, cells):
    rows = scans.conn.execute(
        f"SELECT day, harness, {model}, COALESCE(CAST({family.column} AS TEXT), 'NULL'), "
        f"COUNT(*) FROM {STAGE_TABLE[family.table]} GROUP BY {group}, 4").fetchall()
    denominators = scans.totals(family.table, model, group, DEN[family.unit])
    _categorical(cells, catalog, family, rows, denominators)


def _kind_share(scans, catalog, family, model, group, cells):
    conn = scans.conn
    rows = conn.execute(
        "SELECT day, harness, NULL, CASE WHEN known THEN record_kind ELSE '(unrecognized)' END, "
        "SUM(records) FROM drift_records GROUP BY day, harness, 4").fetchall()
    denominators = conn.execute(
        "SELECT day, harness, NULL, SUM(records) FROM drift_records GROUP BY day, harness").fetchall()
    _categorical(cells, catalog, family, rows, denominators)


def _presence(scans, catalog, family, model, group, cells):
    for day, harness, category, present, seen in scans.conn.execute(
            "SELECT day, harness, record_kind || '/' || field, SUM(present), SUM(seen) "
            "FROM drift_presence GROUP BY day, harness, 3"):
        _put(cells, catalog, family, day, harness, None, category, present, seen)


def _command_rates(scans, catalog, family, model, group, cells):
    rows = scans.conn.execute(
        f"SELECT day, harness, {model}, command.key, SUM(command.value) "
        f"FROM drift_sessions, json_each(drift_sessions.tasks_cmds) AS command "
        f"GROUP BY {group}, 4").fetchall()
    denominators = scans.totals("sessions", model, group, DEN["human_turns"])
    _categorical(cells, catalog, family, rows, denominators)


def _long_waits(scans, catalog, family, model, group, cells):
    for day, harness, key, numerator, denominator in scans.conn.execute(
            f"SELECT day, harness, {model}, SUM((SELECT COUNT(*) FROM json_each(drift_sessions.waits) AS w "
            f"WHERE json_extract(w.value, '$[1]') - json_extract(w.value, '$[0]') > 600000)), "
            f"SUM(human_turns) FROM drift_sessions GROUP BY {group}"):
        _put(cells, catalog, family, day, harness, key, None, numerator, denominator)


def _bytes_by_kind(scans, catalog, family, model, group, cells):
    rows = scans.conn.execute(
        f"SELECT day, harness, {model}, kind, SUM(bytes) FROM drift_injections "
        f"GROUP BY {group}, 4").fetchall()
    denominators = scans.totals("turns", model, group, "COUNT(*)")
    _categorical(cells, catalog, family, rows, denominators)


BUILDERS = {"rate": _rate, "null_share": _null_share, "median": _median, "share": _share,
            "kind_share": _kind_share, "presence": _presence,
            "command_rates": _command_rates, "long_waits": _long_waits,
            "bytes_by_kind": _bytes_by_kind}
