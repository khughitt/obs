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

    def compute(self, minima=1):
        loaded = _catalog.load(self.conn, overrides={
            "min_denominator": {unit: minima for unit in _catalog.UNITS}}, declarations=DECLARATIONS)
        return _series.compute(self.conn, loaded, D1, D2)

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
