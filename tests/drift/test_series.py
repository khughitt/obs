from support.harness_metadata import DECLARATIONS
import datetime
import json
import tempfile
import unittest
from pathlib import Path

from obs.drift import _catalog
from obs.index import db
from obs.drift import _series

D1, D2 = datetime.date(2026, 9, 1), datetime.date(2026, 9, 2)


def ms(day, hour=12):
    return int(datetime.datetime(day.year, day.month, day.day, hour,
                                 tzinfo=datetime.timezone.utc).timestamp() * 1000)


SESSION = dict(harness="codex", project=None, worktree=None, cwd="/x",
               entrypoint="codex-tui", model_first="m1", parent_session=None, superseded_by=None,
               subagent=0, interactive=1, human_turns=10, assistant_msgs=10, tool_calls=5,
               compactions=0, interruptions=0, active_seconds=600.0, questions=2,
               questions_with_rec=0, rec_accepted=0, rec_free_text=0, tasks_cmds="{}",
               commits=1, test_runs=1, waits="[]", harness_version="0.1")
TURN = dict(harness="codex", seq=1, model="m1", context_tokens=100, cached_tokens=0,
            cache_write_tokens=0, uncached_tokens=100, output_tokens=10, thinking_tokens=0,
            context_window=None, after_compaction=0, output_text_bytes=5, prompt_bytes=5,
            native="{}", effort="high")
TOOL = dict(harness="codex", response_id=None, tool="shell", input_bytes=1, result_bytes=1,
            is_error=0, interrupted=0, duration_ms=None)


class SeriesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name) / "obs"
        state.mkdir(mode=0o700)
        self.conn = db.open_index(state)
        self.addCleanup(self.conn.close)
        self.files = set()

    def insert(self, table, row):
        if row["file_id"] not in self.files:
            self.files.add(row["file_id"])
            self.conn.execute(
                "INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                "VALUES (?, ?, ?, 1, 1, 1, 1)", (row["file_id"], row["harness"], f"/f{row['file_id']}"))
        self.conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES "
                          f"({', '.join('?' for _ in row)})", tuple(row.values()))

    def session(self, file_id, session_id, day, **extra):
        self.insert("sessions", {**SESSION, "file_id": file_id, "session_id": session_id,
                                 "start_ms": ms(day), "end_ms": ms(day, 13), **extra})

    def turn(self, file_id, session_id, response_id, day, **extra):
        self.insert("turns", {**TURN, "file_id": file_id, "session_id": session_id,
                              "response_id": response_id, "at_ms": ms(day), **extra})

    def tool(self, file_id, session_id, call_id, day, **extra):
        self.insert("tool_calls", {**TOOL, "file_id": file_id, "session_id": session_id,
                                   "call_id": call_id, "at_ms": ms(day), **extra})

    def compute(self, minima=1):
        loaded = _catalog.load(self.conn, overrides={
            "min_denominator": {unit: minima for unit in _catalog.UNITS}}, declarations=DECLARATIONS)
        return _series.compute(self.conn, loaded, D1, D2)

    def statements(self):
        """Every statement one compute runs, as SQLite reports them."""
        seen = []
        self.conn.set_trace_callback(seen.append)
        self.addCleanup(self.conn.set_trace_callback, None)
        self.compute()
        self.conn.set_trace_callback(None)
        return seen

    def plan(self, created):
        """The query plan of the staging statement that creates `created`."""
        statement, = (item for item in _series.STAGE
                      if item.startswith(f"CREATE TEMP TABLE {created} AS"))
        select = statement.removeprefix(f"CREATE TEMP TABLE {created} AS")
        return [row[3] for row in self.conn.execute(
            f"EXPLAIN QUERY PLAN {select}", {"first": D1.isoformat(), "last": D2.isoformat()})]

    def test_rate_cells_at_harness_and_model_level(self):
        self.session(1, "a", D1, questions=2)
        self.session(2, "b", D1, questions=3, model_first=None)
        cells = self.compute()
        self.assertEqual(cells[("sessions.questions/human_turns", "codex", None, None)][D1],
                         _series.Cell(5.0, 20.0, 0.25, True))
        self.assertEqual(cells[("sessions.questions/human_turns", "codex", "m1", None)][D1].numerator, 2.0)
        self.assertEqual(cells[("sessions.questions/human_turns", "codex", _series.NO_MODEL, None)][D1].numerator, 3.0)

    def test_below_the_minimum_is_not_evaluable(self):
        self.session(1, "a", D1)
        cells = self.compute(minima=30)
        self.assertFalse(cells[("sessions.questions/human_turns", "codex", None, None)][D1].evaluable)

    def test_superseded_and_subagent_sessions_are_excluded(self):
        self.session(1, "a", D1, questions=2)
        self.session(2, "b", D1, questions=7, superseded_by="a")
        self.session(3, "c", D1, questions=7, subagent=1)
        cells = self.compute()
        self.assertEqual(cells[("sessions.questions/human_turns", "codex", None, None)][D1].numerator, 2.0)

    def test_a_response_in_two_live_files_counts_once(self):
        self.session(1, "a", D1)
        self.session(2, "b", D1)
        self.turn(1, "a", "r1", D1, output_tokens=10)
        self.turn(2, "b", "r1", D1, output_tokens=10)
        self.turn(2, "b", "r2", D1, output_tokens=30)
        cells = self.compute()
        self.assertEqual(cells[("turns.output_tokens/turns", "codex", None, None)][D1],
                         _series.Cell(40.0, 2.0, 20.0, True))

    def test_a_turn_end_in_a_resumed_copy_counts_once_with_its_hook_runs(self):
        self.session(1, "a", D1)
        self.session(2, "b", D1)
        for file_id, session_id in ((1, "a"), (2, "b")):
            self.insert("turn_ends", {"file_id": file_id, "harness": "codex", "session_id": session_id,
                                      "turn_end_id": "te1", "at_ms": ms(D1), "hooks": 2,
                                      "blocked": 1, "reason_bytes": 40})
            for seq, (duration, blocked) in enumerate(((200, 0), (None, 1))):
                self.insert("hook_runs", {"file_id": file_id, "harness": "codex",
                                          "session_id": session_id, "turn_end_id": "te1",
                                          "seq": seq, "at_ms": ms(D1), "command": f"h{seq}",
                                          "duration_ms": duration, "blocked": blocked,
                                          "reason_bytes": 40 if blocked else None})
        self.insert("turn_ends", {"file_id": 2, "harness": "codex", "session_id": "b",
                                  "turn_end_id": "te2", "at_ms": ms(D1), "hooks": 2,
                                  "blocked": 0, "reason_bytes": 0})
        cells = self.compute()
        self.assertEqual(cells[("turn_ends.blocked/turn_ends", "codex", None, None)][D1],
                         _series.Cell(1.0, 2.0, 0.5, True))
        self.assertEqual(cells[("hook_runs.blocked/hook_runs", "codex", None, None)][D1],
                         _series.Cell(1.0, 2.0, 0.5, True))
        self.assertEqual(cells[("null_share(hook_runs.duration_ms)", "codex", None, None)][D1].value, 0.5)

    def test_median(self):
        self.session(1, "a", D1)
        for number, value in enumerate((1, 2, 3, 10)):
            self.turn(1, "a", f"r{number}", D1, context_tokens=value)
        cells = self.compute()
        self.assertEqual(cells[("turns.context_tokens:median", "codex", None, None)][D1].value, 2.5)

    def test_shares_are_zero_filled_and_null_is_a_category(self):
        self.session(1, "a", D1)
        self.session(2, "b", D2)
        self.turn(1, "a", "r1", D1, effort="high")
        self.turn(2, "b", "r2", D2, effort=None)
        cells = self.compute()
        high = cells[("turns.effort", "codex", None, "high")]
        self.assertEqual(high[D2], _series.Cell(0.0, 1.0, 0.0, True))
        self.assertEqual(cells[("turns.effort", "codex", None, "NULL")][D2].value, 1.0)

    def test_record_kinds_pool_unknown_kinds_and_presence_keeps_its_own_denominator(self):
        self.session(1, "a", D1)
        for kind, known, total in (("turn_context", 1, 4), ("x", 0, 1), ("y", 0, 3)):
            self.insert("record_counts", dict(file_id=1, harness="codex", session_id="a",
                                              day=D1.isoformat(), record_kind=kind, known=known,
                                              records=total))
        self.insert("record_counts", dict(file_id=1, harness="codex", session_id="a",
                                          day=D2.isoformat(), record_kind="x", known=0, records=2))
        self.insert("field_presence", dict(file_id=1, harness="codex", session_id="a",
                                           day=D1.isoformat(), record_kind="turn_context",
                                           field="payload.effort", seen=4, present=0))
        cells = self.compute()
        self.assertEqual(cells[("record_counts.record_kind", "codex", None, "(unrecognized)")][D1],
                         _series.Cell(4.0, 8.0, 0.5, True))
        self.assertEqual(cells[("record_counts.record_kind", "codex", None, "turn_context")][D2].value, 0.0)
        presence = cells[("field_presence", "codex", None, "turn_context/payload.effort")]
        self.assertEqual(presence[D1], _series.Cell(0.0, 4.0, 0.0, True))
        self.assertNotIn(D2, presence)

    def test_transforms(self):
        self.session(1, "a", D1, tasks_cmds=json.dumps({"start": 2, "park": 1}),
                     waits=json.dumps([[0, 700000], [0, 1000]]))
        cells = self.compute()
        self.assertEqual(cells[("sessions.tasks_cmds/human_turns", "codex", None, "start")][D1].value, 0.2)
        self.assertEqual(cells[("sessions.waits>10m/human_turns", "codex", None, None)][D1].numerator, 1.0)

    def test_an_injection_duplicated_across_a_resumed_transcript_copy_counts_once(self):
        self.session(1, "a", D1)
        self.session(2, "b", D1)
        self.turn(1, "a", "r1", D1)
        self.turn(2, "b", "r1", D1)
        self.insert("injections", dict(file_id=1, harness="codex", session_id="a",
                                       record_offset=0, piece_index=0, response_id="r1",
                                       at_ms=ms(D1), kind="skill", source=None, bytes=100))
        self.insert("injections", dict(file_id=2, harness="codex", session_id="b",
                                       record_offset=0, piece_index=0, response_id="r1",
                                       at_ms=ms(D1), kind="skill", source=None, bytes=100))
        cells = self.compute()
        self.assertEqual(cells[("injections.bytes/turns", "codex", None, "skill")][D1],
                         _series.Cell(100.0, 1.0, 100.0, True))

    def test_injections_key_the_model_cell_by_the_turns_own_model_not_the_sessions_first(self):
        # The session's first model is m1; this turn (which carried the injection) later
        # ran under m2. The per-model injections cell must follow the turn's own model,
        # matching drift_turns' denominator (COUNT(*) FROM drift_turns), which also
        # groups by each turn's own model -- not the session's model_first.
        self.session(1, "a", D1, model_first="m1")
        self.turn(1, "a", "r1", D1, model="m2")
        self.insert("injections", dict(file_id=1, harness="codex", session_id="a",
                                       record_offset=0, piece_index=0, response_id="r1",
                                       at_ms=ms(D1), kind="skill", source=None, bytes=50))
        cells = self.compute()
        self.assertEqual(cells[("injections.bytes/turns", "codex", "m2", "skill")][D1],
                         _series.Cell(50.0, 1.0, 50.0, True))
        self.assertNotIn(D1, cells.get(("injections.bytes/turns", "codex", "m1", "skill"), {}))

    def test_each_family_of_a_shared_scan_keeps_its_own_sums(self):
        self.session(1, "a", D1, model_first="m1")
        self.turn(1, "a", "r1", D1, cached_tokens=3, cache_write_tokens=5, uncached_tokens=7,
                  output_tokens=11, thinking_tokens=13, prompt_bytes=17, output_text_bytes=19,
                  context_window=None)
        self.turn(1, "a", "r2", D1, model="m2", cached_tokens=30, cache_write_tokens=50,
                  uncached_tokens=70, output_tokens=110, thinking_tokens=130, prompt_bytes=170,
                  output_text_bytes=190, context_window=200000)
        self.tool(1, "a", "c1", D1, is_error=1, result_bytes=None)
        self.tool(1, "a", "c2", D1, interrupted=1)
        self.tool(1, "a", "c3", D1)
        cells = self.compute()
        totals = {"cached_tokens": 33, "cache_write_tokens": 55, "uncached_tokens": 77,
                  "output_tokens": 121, "thinking_tokens": 143, "prompt_bytes": 187,
                  "output_text_bytes": 209}
        for column, total in totals.items():
            name = f"turns.{column}/turns"
            self.assertEqual(cells[(name, "codex", None, None)][D1],
                             _series.Cell(float(total), 2.0, total / 2, True), name)
            self.assertEqual(cells[(name, "codex", "m1", None)][D1],
                             _series.Cell(total / 11, 1.0, total / 11, True), name)
            self.assertEqual(cells[(name, "codex", "m2", None)][D1].numerator, total / 11 * 10, name)
        self.assertEqual(cells[("null_share(turns.context_window)", "codex", None, None)][D1],
                         _series.Cell(1.0, 2.0, 0.5, True))
        self.assertEqual(cells[("null_share(turns.context_window)", "codex", "m2", None)][D1].value, 0.0)
        for name, numerator in (("tool_calls.is_error/tool_calls", 1.0),
                                ("tool_calls.interrupted/tool_calls", 1.0),
                                ("null_share(tool_calls.result_bytes)", 1.0),
                                ("null_share(tool_calls.duration_ms)", 3.0)):
            for model in (None, "m1"):
                self.assertEqual(cells[(name, "codex", model, None)][D1],
                                 _series.Cell(numerator, 3.0, numerator / 3, True), (name, model))

    def test_rate_and_null_share_families_of_a_table_share_one_scan_per_level(self):
        self.session(1, "a", D1)
        self.turn(1, "a", "r1", D1)
        sums = [sql for sql in self.statements()
                if "FROM drift_turns" in sql and "SUM(output_tokens)" in sql]
        self.assertEqual(len(sums), 2, sums)            # the harness cell, then harness x model
        for sql in sums:
            self.assertIn("SUM(cached_tokens)", sql)
            self.assertIn("SUM(context_window IS NULL)", sql)
            self.assertIn("COUNT(*)", sql)

    def test_a_shared_denominator_is_not_scanned_again(self):
        self.session(1, "a", D1)
        self.turn(1, "a", "r1", D1, effort="high")
        self.insert("injections", dict(file_id=1, harness="codex", session_id="a",
                                       record_offset=0, piece_index=0, response_id="r1",
                                       at_ms=ms(D1), kind="skill", source=None, bytes=100))
        statements = self.statements()
        # the effort share and the injection bytes take their turn counts from the shared
        # sums: nothing reads drift_turns for a count alone
        self.assertEqual([sql for sql in statements if "FROM drift_turns" in sql
                          and "COUNT(*)" in sql and "SUM(" not in sql and "effort" not in sql], [])
        self.assertEqual(len([sql for sql in statements if "FROM drift_sessions GROUP BY" in sql
                              and "SUM(human_turns)" in sql and "json_each" not in sql]), 2)

    def test_a_median_column_is_read_once_for_both_levels(self):
        self.session(1, "a", D1)
        self.turn(1, "a", "r1", D1)
        reads = [sql for sql in self.statements()
                 if "FROM drift_turns" in sql and "context_tokens" in sql and "SUM(" not in sql]
        self.assertEqual(len(reads), 1, reads)

    def test_medians_at_both_levels_skip_nulls_and_average_an_even_middle(self):
        self.session(1, "a", D1, model_first="m1")
        self.session(2, "b", D1, model_first=None)
        for number, duration in enumerate((100, 1, 5)):
            self.tool(1, "a", f"a{number}", D1, duration_ms=duration)
        self.tool(2, "b", "b0", D1, duration_ms=8)
        self.tool(2, "b", "b1", D1, duration_ms=None)
        # staged before the D1 calls (rows stage in call-id order), so only the sort puts D1 first
        self.tool(1, "a", "A0", D2, duration_ms=4)
        # the same column name in another table keeps its own medians
        for seq, duration in enumerate((1000, 3000)):
            self.insert("hook_runs", {"file_id": 1, "harness": "codex", "session_id": "a",
                                      "turn_end_id": "te1", "seq": seq, "at_ms": ms(D1),
                                      "command": "h", "duration_ms": duration, "blocked": 0,
                                      "reason_bytes": None})
        cells = self.compute()
        self.assertEqual(cells[("hook_runs.duration_ms:median", "codex", None, None)][D1],
                         _series.Cell(2000.0, 2.0, 2000.0, True))
        name = "tool_calls.duration_ms:median"
        self.assertEqual(cells[(name, "codex", None, None)][D1], _series.Cell(6.5, 4.0, 6.5, True))
        self.assertEqual(cells[(name, "codex", "m1", None)][D1], _series.Cell(5.0, 3.0, 5.0, True))
        self.assertEqual(cells[(name, "codex", _series.NO_MODEL, None)][D1],
                         _series.Cell(8.0, 1.0, 8.0, True))
        self.assertEqual(cells[(name, "codex", None, None)][D2], _series.Cell(4.0, 1.0, 4.0, True))
        self.assertEqual(list(cells[(name, "codex", None, None)]), [D1, D2])
        self.assertNotIn(D2, cells[(name, "codex", _series.NO_MODEL, None)])

    def test_a_file_shared_with_a_subagent_session_stages_only_the_live_sessions_rows(self):
        self.session(1, "a", D1)
        self.session(1, "sub", D1, subagent=1)
        self.turn(1, "a", "r1", D1, output_tokens=10)
        self.turn(1, "sub", "r2", D1, output_tokens=500)
        self.tool(1, "a", "c1", D1)
        self.tool(1, "sub", "c2", D1, is_error=1)
        cells = self.compute()
        self.assertEqual(cells[("turns.output_tokens/turns", "codex", None, None)][D1],
                         _series.Cell(10.0, 1.0, 10.0, True))
        self.assertEqual(cells[("tool_calls.is_error/tool_calls", "codex", None, None)][D1],
                         _series.Cell(0.0, 1.0, 0.0, True))

    def test_an_injection_counts_only_with_the_staged_turn_of_its_own_response(self):
        self.session(1, "a", D1)
        self.session(2, "b", D1, harness="claude-code")
        self.turn(1, "a", "r1", D1)
        self.turn(2, "b", "r1", D1, harness="claude-code")
        rows = ((1, "codex", "a", 0, None, 999), (2, "claude-code", "b", 0, "r1", 70),
                (2, "claude-code", "b", 1, "r-unstaged", 5))
        for file_id, harness, session_id, offset, response_id, size in rows:
            self.insert("injections", dict(file_id=file_id, harness=harness, session_id=session_id,
                                           record_offset=offset, piece_index=0,
                                           response_id=response_id, at_ms=ms(D1), kind="skill",
                                           source=None, bytes=size))
        cells = self.compute()
        self.assertEqual(cells[("injections.bytes/turns", "claude-code", None, "skill")][D1],
                         _series.Cell(70.0, 1.0, 70.0, True))
        self.assertNotIn(("injections.bytes/turns", "codex", None, "skill"), cells)

    def test_staging_reads_each_table_through_the_live_sessions_files(self):
        for created, table in (("drift_turns", "turns"), ("drift_tools", "tool_calls"),
                               ("drift_skills", "skill_calls"), ("drift_turn_ends", "turn_ends"),
                               ("drift_hook_runs", "hook_runs")):
            plan = self.plan(created)
            self.assertIn("SCAN sessions", plan, created)
            self.assertIn(f"SEARCH x USING INDEX sqlite_autoindex_{table}_1 (file_id=?)", plan, created)

    def test_injections_are_scanned_once_and_probe_the_staged_turns(self):
        self.session(1, "a", D1)
        self.compute()
        self.assertEqual(self.plan("drift_injections"),
                         ["SCAN x", "SEARCH t USING INDEX drift_turns_by_file "
                                    "(file_id=? AND response_id=?)"])
