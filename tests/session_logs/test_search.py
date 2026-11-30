"""Search, coverage, outcomes and CLI behavior for synthetic transcript cases."""
import contextlib
from datetime import datetime
import io
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import weakref

from obs.session_logs import cli
from obs.session_logs import _query as sq
from support.hq_homes import hq_path
from support.session_logs_harness import FIXTURES, OBS, PATHS, build_index, cli_env, materialize, ref_of, \
    run_cli, write_task_fixture

CA_ID = "c0000000-0000-4000-8000-00000000000a"
CW_ID = "c0000000-0000-4000-8000-00000000000b"
CF_ID = "c0000000-0000-4000-8000-00000000000f"
CM_ID = "c0000000-0000-4000-8000-000000000021"
CT1_ID = "c0000000-0000-4000-8000-000000000022"
CT2_ID = "c0000000-0000-4000-8000-000000000023"
CT3_ID = "c0000000-0000-4000-8000-000000000024"
XE_ID = "01900000-0000-7000-8000-0000000000e1"
XA_ID = "01900000-0000-7000-8000-0000000000a2"
XP_ID = "01900000-0000-7000-8000-0000000000a1"
SEGMENT = "01900000-0000-7000-8000-0000000000a7"
AG_SESSION = "agent-a0000000000000b01"
HOUR_MS = 3_600_000
ROOT = os.geteuid() == 0


def ms(text):
    return int(datetime.fromisoformat(text).timestamp() * 1000)


def now_ms():
    return int(time.time() * 1000)


def file_ref(short):
    """A store file's ref, without a line."""
    return ref_of(f"{short}:1").rsplit("#L", 1)[0]


def under_home(short):
    return PATHS[short].split("/", 1)[1]


def claude_line(content, session="c0000000-0000-4000-8000-0000000000e9", **extra):
    record = {"type": "user", "sessionId": session, "uuid": f"u-{len(str(content))}",
              "timestamp": "2026-10-12T13:00:00.000Z", "message": {"role": "user", "content": content},
              **extra}
    return json.dumps(record) + "\n"


def bash_line(command, session="c0000000-0000-4000-8000-0000000000e9"):
    record = {"type": "assistant", "sessionId": session, "uuid": "u-bash",
              "timestamp": "2026-10-12T13:00:01.000Z",
              "message": {"id": "msg_bash", "role": "assistant", "model": "claude-model-a",
                          "stop_reason": "tool_use",
                          "content": [{"type": "tool_use", "id": "toolu_bash", "name": "Bash",
                                       "input": {"command": command}}]}}
    return json.dumps(record) + "\n"


def locked(test, path, mode):
    """chmod a test-owned directory, restored before the scratch tree is removed."""
    path.chmod(mode)
    test.addCleanup(path.chmod, 0o755)


def walk_keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from walk_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk_keys(inner)


class SearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = self.tmp / "state"

    def home(self, name):
        return materialize(name, self.tmp)

    def env(self, home, tasks_fixture=None):
        return cli_env(home, self.state, tasks_fixture)

    def index(self, home):
        build_index(self, home, self.state, now_ms())

    def write_index(self, sql, *params):
        """Alter the test's own scratch index, never a live one."""
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def cli(self, args, env, cwd=None):
        """`search args`: exit code, objects (coverage last) and stderr."""
        return run_cli(["search", *args], env, cwd or self.tmp)

    def found(self, args, env, cwd=None):
        """A completed run's objects and its coverage."""
        code, objects, stderr = self.cli(args, env, cwd)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(objects[-1]["type"], "coverage")
        return objects[:-1], objects[-1]

    def outcome(self, args, env, cwd=None):
        _objects, cov = self.found(args, env, cwd)
        return cov["outcome"], cov["outcome_basis"]

    def in_process(self, argv, env, now, between=None):
        q, _pretty = cli.parse(["search", *argv])
        return list(sq.search(q, env, now, between))


class Matching(SearchTest):
    def test_literal_is_not_a_regex_and_regex_is_not_folded(self):
        literal = sq.matcher("a.b*", False, False)
        self.assertTrue(literal("x A.B* y"))
        self.assertFalse(literal("axbbb"))
        exact = sq.matcher("a.b*", False, True)  # case-sensitive: still a literal
        self.assertTrue(exact("x a.b* y"))
        self.assertFalse(exact("axbbb"))
        self.assertFalse(exact("x A.B* y"))
        regex = sq.matcher(r"\S+", True, False)
        self.assertTrue(regex("x"))
        self.assertFalse(regex("   "))
        self.assertTrue(sq.matcher("NEEDLE", False, False)("needle"))
        self.assertFalse(sq.matcher("NEEDLE", False, True)("needle"))
        self.assertTrue(sq.matcher("NEEDLE", True, False)("a needle"))
        self.assertFalse(sq.matcher("NEEDLE", True, True)("a needle"))

    def test_untimed_record_takes_its_original_time(self):
        """Fix round 2 (item 1, R40): an untimed record with an original earlier in its file
        takes the original's time; one without takes the last earlier timed record's."""
        records = [{"ref": "a", "at": "2026-10-01T00:00:00Z"},
                   {"ref": "b", "at": "2026-10-05T00:00:00Z"},
                   {"ref": "c", "at": None, "original": "a"},
                   {"ref": "d", "at": None},
                   {"ref": "e", "at": None, "original": "elsewhere#L1"}]
        times = sq.record_times(records)
        first, second = ms("2026-10-01T00:00:00+00:00"), ms("2026-10-05T00:00:00+00:00")
        self.assertEqual(times, {"a": first, "b": second, "c": first, "d": second, "e": second})
        self.assertIsNone(sq.record_times([{"ref": "x", "at": None}])["x"])

    def test_default_window_and_until(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        env = {"PATH": hq_path(), "HOME": str(empty), "XDG_STATE_HOME": str(self.state),
               "XDG_CONFIG_HOME": str(self.tmp / "cfg")}
        now = ms("2026-10-23T12:00:00+00:00")
        cov = self.in_process([], env, now)[-1]
        self.assertEqual((cov["window"]["since"][:10], cov["window"]["until"][:10]),
                         ("2026-09-23", "2026-10-23"))
        self.assertTrue(cov["window"]["since_default"])
        cov = self.in_process(["--until", "2026-09-01"], env, now)[-1]
        self.assertEqual((cov["window"]["since"][:10], cov["window"]["until"][:10]),
                         ("2026-08-02", "2026-09-01"))
        self.assertTrue(cov["window"]["since_default"])
        cov = self.in_process(["--since", "2026-10-01"], env, now)[-1]
        self.assertEqual(cov["window"], {"since": "2026-10-01T00:00:00.000Z", "until": None,
                                         "since_default": False})
        cov = self.in_process(["--all-time"], env, now)[-1]
        self.assertEqual(cov["window"]["since"], None)
        code, out, stderr = run_cli(["search", "--all-time", "--since", "2026-10-01"],
                                    self.env(empty), self.tmp, raw=True)
        self.assertEqual((code, out), (2, ""))
        lines = stderr.splitlines()
        self.assertEqual(len(lines), 2, stderr)
        self.assertTrue(lines[0].startswith("usage: session-logs search"), stderr)
        self.assertIn("--all-time", lines[1])
        for bad in (["--since", "yesterday"], ["--since", "2026-13-01"], ["-n", "0"]):
            self.assertEqual(run_cli(["search", *bad], self.env(empty), self.tmp)[0], 2, bad)


class Selection(SearchTest):
    def test_pattern_search_excludes_metadata_by_default(self):
        env = self.env(self.home("turns"))
        objects, _cov = self.found(["te1", "--session", XE_ID, "--no-limit"], env)
        self.assertNotIn("metadata", {o["role"] for o in objects})
        objects, _cov = self.found(["te1", "--session", XE_ID, "--no-limit", "--role", "metadata"], env)
        self.assertTrue(objects)
        self.assertEqual({o["role"] for o in objects}, {"metadata"})
        # Without a pattern every role streams.
        objects, _cov = self.found(["--session", XE_ID, "--no-limit"], env)
        self.assertIn("metadata", {o["role"] for o in objects})

    def test_store_search_reads_a_threads_segments_as_parts_not_copies(self):
        """A Codex 0.165+ continuation `rollout-<ts>-<thread>_<segment>` whose lines equal its
        base's at the same numbers is a part of the thread: listed, and neither divergent."""
        home = self.home("home")
        base = home / under_home("XP")
        segment = base.with_name(f"rollout-2026-10-08T12-00-00-{XP_ID}_{SEGMENT}.jsonl")
        segment.write_text("".join(base.read_text().splitlines(keepends=True)[:3]))
        objects, _cov = self.found(["--harness", "codex", "--home", "codex", "--sessions",
                                    "--all-time", "--no-limit"], self.env(home))
        sessions = {o["ref"]: o for o in objects if o.get("session") == XP_ID}
        segment_ref = f"codex:sessions/2026/10/08/{segment.name}"
        self.assertEqual(set(sessions), {file_ref("XP"), segment_ref})
        self.assertEqual([o.get("divergent") for o in sessions.values()], [None, None])

    def test_session_scope_is_own_files_only(self):
        """SL1: five calls in CA, none of them copies, nothing from its child AG."""
        objects, _cov = self.found(["--session", CA_ID, "--no-limit", "--all-time"],
                                   self.env(self.home("home")))
        calls = [o for o in objects if o["role"] == "tool_call"]
        self.assertEqual([o["ref"] for o in calls],
                         [ref_of(s) for s in ("CA:4#0", "CA:5#0", "CA:8#0", "CA:11#0", "CA:17#0")])
        self.assertFalse(any("copy" in o for o in calls))
        self.assertFalse(any(o["session"] == AG_SESSION for o in objects))
        self.assertEqual({o["session"] for o in objects}, {CA_ID})
        # The unknown record kind is not dropped (SL1).
        self.assertIn(ref_of("CA:16"), {o["ref"] for o in objects})

    def test_copies_flag_shows_request_blobs(self):
        env = self.env(self.home("home"))
        objects, _cov = self.found(["--session", CA_ID, "--copies", "--all-time", "--no-limit"], env)
        blobs = {o["ref"] for o in objects if o.get("copy") == "request_blob"}
        self.assertTrue({ref_of("CA:10#1"), ref_of("CA:10#2")} <= blobs, blobs)
        objects, cov = self.found(["--session", CA_ID, "--all-time", "--no-limit"], env)
        self.assertFalse(any(o.get("copy") == "request_blob" for o in objects))
        self.assertGreater(cov["copies"]["by_kind"]["request_blob"], 0)
        self.assertFalse(cov["copies"]["shown"])

    def test_sort_and_reverse(self):
        home = self.home("home")
        env = self.env(home)
        base = ["--home", "claude-work", "--all-time", "--no-limit"]

        def first_files(args):
            objects, _cov = self.found(base + args, env)
            seen = []
            for o in objects:
                name = o["ref"].split("#")[0]
                if name not in seen:
                    seen.append(name)
            return seen
        cw, cw2 = file_ref("CW"), file_ref("CW2")
        self.assertEqual(first_files(["--sort", "path"]), [cw, cw2])
        self.assertEqual(first_files(["--sort", "path", "--reverse"]), [cw2, cw])
        old, new = time.time() - 3 * 86400, time.time() - 86400
        os.utime(home / under_home("CW"), (old, old))
        os.utime(home / under_home("CW2"), (new, new))
        self.assertEqual(first_files([]), [cw2, cw])
        os.utime(home / under_home("CW"), (new + 60, new + 60))
        self.assertEqual(first_files([]), [cw, cw2])
        self.assertEqual(first_files(["--reverse"]), [cw2, cw])

    def test_limit_hit_is_recorded(self):
        code, objects, stderr = self.cli(["--session", CA_ID, "--all-time", "-n", "1"],
                                         self.env(self.home("home")))
        self.assertEqual(code, 0, stderr)
        self.assertEqual([o["type"] for o in objects], ["record", "coverage"])
        self.assertTrue(objects[-1]["limits"]["hit"])
        self.assertEqual(objects[-1]["limits"]["limit"], 1)
        self.assertEqual(objects[-1]["outcome"], "found")
        self.assertGreater(objects[-1]["matches"]["parsed"], 1)

    def test_change_during_run(self):
        """A file deleted between listing and reading is vanished; a rollout moved to
        another Codex root in between is found there and read."""
        home = self.home("home")
        env = {"PATH": hq_path(), "HOME": str(home), "XDG_STATE_HOME": str(self.state),
               "XDG_CONFIG_HOME": str(self.tmp / "cfg")}
        xa = home / under_home("XA")
        moved = home / ".codex" / "sessions" / xa.name

        def between():
            (home / under_home("CW2")).unlink()
            xa.rename(moved)
        objects = self.in_process(["--all-time", "--no-limit"], env, now_ms(), between)
        cov = objects[-1]
        self.assertEqual(cov["files"]["vanished"]["items"], [file_ref("CW2")])
        xa_records = [o for o in objects[:-1] if o.get("session") == XA_ID]
        self.assertTrue(xa_records)
        self.assertEqual({o["store"] for o in xa_records}, {"live"})
        self.assertTrue(all(o["ref"].startswith(f"codex:sessions/{xa.name}#") for o in xa_records))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("found", "parsed_match"))


class ExplicitFiles(SearchTest):
    def test_escaped_needle_found_and_unparsed_escape_unknown(self):
        """SL11 Question D."""
        esc, esm = "captures/escaped.jsonl", "captures/escaped-malformed.jsonl"
        env = self.env(self.home("home"))
        objects, cov = self.found(["needle", "--file", esc], env, cwd=FIXTURES)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("found", "parsed_match"))
        self.assertEqual([o["ref"] for o in objects], [ref_of("ESC:1", given=esc)])
        self.assertEqual(objects[0]["store"], "explicit")
        objects, cov = self.found(["needle", "--file", esm], env, cwd=FIXTURES)
        self.assertEqual(cov["matches"], {"parsed": 0, "unparsed_raw": 1, "collapsed_copies": 0})
        self.assertEqual(objects, [{"type": "unparsed", "ref": ref_of("ESM:2", given=esm),
                                    "reason": "malformed", "raw_match": True}])
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unparsed_raw_match"))
        # A term in no record of an explicit file is not_found.
        self.assertEqual(self.outcome(["zzz-absent", "--file", esc], env, cwd=FIXTURES),
                         ("not_found", "explicit_files"))

    def test_huge_output_is_cut_in_the_stream(self):
        """Review Focus 3 at stream level: the writer cuts text and measures it."""
        big = self.tmp / "big.jsonl"
        big.write_text(claude_line([{"type": "tool_result", "tool_use_id": "toolu_big",
                                     "content": "x" * 5_000_000}]))
        objects, _cov = self.found(["--file", str(big), "--role", "tool_output", "--raw",
                                    "--raw-bytes", "100"], self.env(self.home("home")))
        (record,) = objects
        self.assertTrue(record["truncated"])
        self.assertLessEqual(len(record["text"].encode()), 2000)
        self.assertGreater(len(record["text"]), 1900)
        self.assertEqual(record["text_bytes"], 5_000_000)
        self.assertLessEqual(len(record["raw"].encode()), 100)
        self.assertTrue(record["raw_truncated"])

    def test_long_commands_are_cut(self):
        """Fix round 1 (R39): a call's command is cut to --text-bytes like its text."""
        long = self.tmp / "long.jsonl"
        long.write_text(bash_line("echo " + "z" * 3_000_000))
        env = self.env(self.home("home"))
        code, out, stderr = run_cli(["search", "--file", str(long), "--role", "tool_call"],
                                    env, self.tmp, raw=True)
        self.assertEqual(code, 0, stderr)
        line = out.splitlines()[0]
        self.assertLess(len(line), 10_000)
        call = json.loads(line)["call"]
        self.assertLessEqual(len(call["command"].encode()), 2000)
        self.assertEqual((call["command_bytes"], call["command_truncated"]), (3_000_005, True))
        short = self.tmp / "short.jsonl"
        short.write_text(bash_line("echo hi"))
        objects, _cov = self.found(["--file", str(short), "--role", "tool_call"], env)
        self.assertEqual(objects[0]["call"]["command"], "echo hi")
        self.assertNotIn("command_bytes", objects[0]["call"])

    def test_lone_surrogate_escape_is_written(self):
        odd = self.tmp / "odd.jsonl"
        odd.write_text(claude_line("\ud800 needle"))  # json.dumps writes the \ud800 escape
        self.assertIn(b"\\ud800", odd.read_bytes())
        objects, cov = self.found(["needle", "--file", str(odd)], self.env(self.home("home")))
        self.assertEqual(cov["outcome"], "found")
        self.assertEqual(objects[0]["text"], "� needle")


class Coverage(SearchTest):
    @unittest.skipIf(ROOT, "root reads a mode-0 file")
    def test_degraded_home_is_unknown(self):
        """SL10 Question A."""
        objects, cov = self.found(["needle-term", "--all-time"], self.env(self.home("degraded")))
        self.assertFalse([o for o in objects if o["type"] == "record"])
        states = sorted((r["root"], r["state"]) for r in cov["roots"])
        self.assertEqual(states, [
            ("claude-work:projects", "searched"), ("claude:projects", "searched"),
            ("codex-work:archived_sessions", "absent"), ("codex-work:sessions", "absent"),
            ("codex:archived_sessions", "absent"), ("codex:sessions", "searched")])
        self.assertEqual(cov["files"]["unreadable"], {"count": 1, "items": [file_ref("CU")]})
        self.assertEqual(cov["lines"]["malformed"]["items"], [{"ref": ref_of("CD:2"), "raw_match": True}])
        self.assertEqual(cov["lines"]["truncated"]["items"], [{"ref": ref_of("XD:3"), "raw_match": True}])
        self.assertEqual(cov["index"]["state"], "absent")
        self.assertEqual(cov["matches"], {"parsed": 0, "unparsed_raw": 2, "collapsed_copies": 0})
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unreadable_file"))
        # The raw hits are reported separately, labelled unparsed, never as records.
        self.assertEqual({(o["type"], o["ref"]) for o in objects},
                         {("unparsed", ref_of("CD:2")), ("unparsed", ref_of("XD:3"))})

    def test_not_found_inside_coverage(self):
        """`not_found` inside the index's coverage; unknown before it or when stale."""
        home = self.home("home")
        self.index(home)
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-09-01T00:00:00+00:00"))
        env = self.env(home)
        query = ["zzz-absent", "--home", "claude-work", "--since", "2026-10-01"]
        _objects, cov = self.found(query, env)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))
        self.assertEqual(cov["index"]["state"], "used")
        self.assertEqual(cov["index"]["coverage_start"],
                         {"claude-work:projects": "2026-09-01T00:00:00.000Z"})
        self.assertEqual(self.outcome(["zzz-absent", "--home", "claude-work", "--all-time"], env),
                         ("unknown", "before_index_coverage"))
        self.assertEqual(self.outcome(["zzz-absent", "--home", "claude-work", "--since", "2026-08-01"],
                                      env), ("unknown", "before_index_coverage"))
        self.write_index("UPDATE index_runs SET finished_ms = finished_ms - ?", 3 * HOUR_MS)
        self.assertEqual(self.outcome(query, env), ("unknown", "stale_index"))

    @unittest.skipIf(ROOT, "root lists a mode-0 directory")
    def test_session_scope_records_unreadable_project_dirs(self):
        """Fix round 1 (Important): a session lookup's glob skips what it cannot list, so a
        session scope records the listing errors of the directories it walks."""
        home = self.home("home")
        self.index(home)
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-09-01T00:00:00+00:00"))
        other = home / ".claude-work" / "projects" / "-w-other"
        other.mkdir()
        shutil.copy2(home / under_home("CW"), other)
        env = self.env(home)
        self.assertEqual(self.outcome(["zzz-absent", "--session", CW_ID], env),
                         ("not_found", "inside_index_coverage"))  # the control
        locked(self, other, 0)
        _objects, cov = self.found(["zzz-absent", "--session", CW_ID], env)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unreadable_root"))
        (root,) = [r for r in cov["roots"] if r["root"] == "claude-work:projects"]
        self.assertEqual((root["state"], root["listing"], root["errors"]), ("unreadable", "partial", 1))
        self.assertTrue(all(r["state"] != "unreadable" for r in cov["roots"] if r is not root))

    @unittest.skipIf(ROOT, "root lists a mode-0 directory")
    def test_session_lookup_records_unreadable_session_and_subagent_dirs(self):
        """Fix round 2 (Important): an agent-id lookup globs `*/*/subagents/agent-<id>.jsonl`,
        so a session directory or its `subagents/` that cannot be listed is a listing
        error; so is it for a session id, whose children glob `*/<id>/subagents/`."""
        home = self.home("home")
        self.index(home)
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-09-01T00:00:00+00:00"))
        session_dir = home / ".claude" / "projects" / "-w-other" / CA_ID
        subagents = session_dir / "subagents"
        subagents.mkdir(parents=True)
        shutil.copy2(home / under_home("AG"), subagents)
        env = self.env(home)
        self.assertEqual(self.outcome(["zzz-absent", "--session", AG_SESSION], env),
                         ("not_found", "inside_index_coverage"))  # the control
        for directory in (subagents, session_dir):
            directory.chmod(0)
            try:
                for session in (AG_SESSION, CA_ID):
                    _objects, cov = self.found(["zzz-absent", "--session", session], env)
                    self.assertEqual((cov["outcome"], cov["outcome_basis"]),
                                     ("unknown", "unreadable_root"), (directory, session))
                    (root,) = [r for r in cov["roots"] if r["root"] == "claude:projects"]
                    self.assertEqual((root["state"], root["listing"]), ("unreadable", "partial"))
            finally:
                directory.chmod(0o755)

    def test_unreadable_candidate_outside_cwd_is_not_counted(self):
        """Fix round 2 (item 4): a candidate whose mtime check fails is unreadable only
        within --cwd, as for a candidate found unreadable."""
        home = self.home("home")
        self.index(home)
        env = {"PATH": hq_path(), "HOME": str(home), "XDG_STATE_HOME": str(self.state),
               "XDG_CONFIG_HOME": str(self.tmp / "cfg")}
        args = ["--session", CA_ID, "--since", "2026-10-01"]
        with mock.patch.object(sq, "_candidate_mtime", side_effect=PermissionError("denied")):
            inside = self.in_process(args + ["--cwd", "/w/alpha"], env, now_ms())[-1]
            outside = self.in_process(args + ["--cwd", "/w/beta"], env, now_ms())[-1]
        self.assertEqual(inside["files"]["unreadable"]["items"], [file_ref("CA")])
        self.assertEqual(outside["files"]["unreadable"]["items"], [])

    @unittest.skipIf(ROOT, "root searches a mode-0444 directory")
    def test_unsearchable_directory_is_a_listing_error(self):
        """Fix round 1 (minor 1): a directory readable but not searchable lists names that
        cannot be stat'ed; that is a listing error, never a traceback."""
        home = self.home("home")
        rx = home / ".claude-work" / "projects" / "-w-rx"
        rx.mkdir()
        (rx / "c0000000-0000-4000-8000-0000000000e8.jsonl").write_text(claude_line("hello"))
        locked(self, rx, 0o444)
        env = self.env(home)
        for args in (["--home", "claude-work", "--all-time"], ["--session", CW_ID]):
            code, objects, stderr = self.cli(["zzz-absent", *args], env)
            self.assertEqual(code, 0, stderr)
            cov = objects[-1]
            (root,) = [r for r in cov["roots"] if r["root"] == "claude-work:projects"]
            self.assertEqual((root["state"], root["listing"]), ("unreadable", "partial"), args)
            self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unreadable_root"))

    def test_cwd_falls_back_to_the_index_when_the_file_records_none(self):
        """Fix round 1 (minor 5): a file whose header has no cwd stays in --cwd scope unless
        the index records a cwd outside it, so its raw matches still count."""
        home = self.home("home")
        bare = home / ".claude-work" / "projects" / "-w-beta" / "c0000000-0000-4000-8000-0000000000e7.jsonl"
        bare.write_text(claude_line("hello") + '{"type":"user","message":{"content":"zzz-term"\n')
        _objects, cov = self.found(["zzz-term", "--home", "claude-work", "--all-time", "--cwd",
                                    "/w/beta"], self.env(home))
        self.assertEqual(cov["files"]["skipped_by_cwd"], 0)
        self.assertEqual(cov["matches"]["unparsed_raw"], 1)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unparsed_raw_match"))

    def test_candidate_gone_before_its_mtime_check_is_vanished(self):
        """Fix round 1 (minor 6)."""
        home = self.home("home")
        env = {"PATH": hq_path(), "HOME": str(home), "XDG_STATE_HOME": str(self.state),
               "XDG_CONFIG_HOME": str(self.tmp / "cfg")}
        with mock.patch.object(sq, "_candidate_mtime", side_effect=FileNotFoundError("gone")):
            cov = self.in_process(["--session", CA_ID, "--since", "2026-10-01"], env, now_ms())[-1]
        self.assertEqual(cov["files"]["vanished"]["items"], [file_ref("CA")])
        self.assertEqual(cov["files"]["skipped_by_mtime"], 0)
        self.assertEqual(cov["outcome_basis"], "vanished_file")

    def test_indexed_rows_of_an_unread_harness_keep_a_negative_answer(self):
        home = self.home("home")
        self.index(home)
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-09-01T00:00:00+00:00"))
        args = ["zzz-absent", "--home", "claude-work", "--since", "2026-10-01"]
        _objects, cov = self.found(args, self.env(home))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))
        self.write_index("INSERT INTO files (harness, path, inode, size, mtime_ms, indexed_at_ms) "
                         "VALUES ('agy', '/elsewhere/brain/c1/transcript_full.jsonl', 1, 0, 0, 1)")
        _objects, cov = self.found(args, self.env(home))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))
        self.assertEqual(cov["index"]["rows_outside_roots"], 0)

    def test_index_built_under_another_home_is_a_mismatch(self):
        """R20: index rows under no current root make a zero-match answer unknown."""
        other = materialize("home", self.tmp / "other")
        self.index(other)
        home = self.home("home")
        _objects, cov = self.found(["zzz-absent", "--home", "claude-work", "--since", "2026-10-01"],
                                   self.env(home))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "index_roots_mismatch"))
        self.assertGreater(cov["index"]["rows_outside_roots"], 0)
        self.assertTrue(cov["index"]["outside_root_paths"])
        self.assertLessEqual(len(cov["index"]["outside_root_paths"]), 20)

    def test_session_without_candidate_is_unknown(self):
        home = self.home("home")
        self.index(home)
        _objects, cov = self.found(["x", "--session", CF_ID], self.env(home))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "no_candidate"))
        self.assertEqual(cov["sessions"], {"count": 1, "items": [
            {"id": CF_ID, "candidates": 0, "own": 0, "files": []}]})

    def test_missing_without_copy_names_routes_and_cwd_narrows(self):
        home = self.home("home")
        self.index(home)
        (home / under_home("CA")).unlink()
        env = self.env(home)
        _objects, cov = self.found(["zzz-absent", "--since", "2026-10-01"], env)
        self.assertIn({"ref": file_ref("CA"), "read_path": None, "routes": ["file", "replay"]},
                      cov["files"]["missing"]["items"])
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "missing_without_copy"))
        _objects, cov = self.found(["zzz-absent", "--since", "2026-10-01", "--cwd", "/w/beta"], env)
        self.assertNotIn(file_ref("CA"), [m["ref"] for m in cov["files"]["missing"]["items"]])
        self.assertGreater(cov["files"]["skipped_by_cwd"], 0)

    def test_coverage_fields(self):
        noisy = self.tmp / "noisy.jsonl"
        noisy.write_text(claude_line("hello") + "".join(f"not json {n}\n" for n in range(25)))
        _objects, cov = self.found(["--file", str(noisy)], self.env(self.home("home")))
        self.assertEqual(list(cov), ["type", "format", "host", "query", "roots", "index", "window",
                                     "files", "lines", "copies", "limits", "matches", "outcome",
                                     "outcome_basis", "rules"])
        self.assertEqual((cov["type"], cov["format"]), ("coverage", "session-logs/1"))
        self.assertEqual(cov["rules"]["classifier"], "session-logs-classifier/1")
        self.assertIn("home:", cov["rules"]["naming"])
        self.assertEqual(cov["lines"]["malformed"]["count"], 25)
        self.assertEqual(len(cov["lines"]["malformed"]["items"]), 20)
        self.assertEqual(cov["query"]["file"], [str(noisy)])
        self.assertIn("limit", cov["query"]["defaults"])
        self.assertNotIn("file", cov["query"]["defaults"])
        self.assertEqual(cov["limits"], {"limit": 50, "hit": False, "text_bytes": 2000,
                                         "raw_bytes": 16384})
        self.assertEqual(cov["files"]["scanned"], 1)

    def test_private_keys_are_never_emitted(self):
        code, objects, stderr = self.cli(["--session", CA_ID, "--all-time", "--no-limit"],
                                         self.env(self.home("home")))
        self.assertEqual(code, 0, stderr)
        self.assertGreater(len(objects), 10)
        for obj in objects:
            self.assertFalse([k for k in walk_keys(obj) if k.startswith("_")], obj)


class TaskSelection(SearchTest):
    def setUp(self):
        super().setUp()
        self.turns = self.home("turns")
        self.index(self.turns)
        self.env_t = self.env(self.turns, write_task_fixture(self.tmp / "tasks.json"))

    def test_final_mode_and_task_selection(self):
        """SL11 Questions A (count) and C, with R8's two CT1 turns."""
        objects, _cov = self.found(["--final", "--session", CM_ID, "--all-time"], self.env_t)
        self.assertEqual([o["type"] for o in objects], ["turn"] * 13)
        objects, cov = self.found(["--task", "zz-000021", "--sessions"], self.env_t)
        by_session = {o["session"]: o for o in objects}
        self.assertEqual(set(by_session), {CT1_ID, CT3_ID})
        self.assertTrue(all(o["type"] == "session" for o in objects))
        (stamp,) = by_session[CT1_ID]["task_evidence"]
        self.assertEqual((stamp["kind"], stamp["ref"]),
                         ("provenance_stamp", "zz-000021@2026-10-12T12:00:30Z"))
        ct3 = {(e["kind"], e["ref"]) for e in by_session[CT3_ID]["task_evidence"]}
        self.assertEqual(ct3, {("unsuccessful_task_command", ref_of("CT3:2#0")),
                               ("task_command", ref_of("CT3:4#0")),
                               ("task_command", ref_of("CT3:6#0"))})
        (attempt,) = [e for e in by_session[CT3_ID]["task_evidence"]
                      if e["kind"] == "unsuccessful_task_command"]
        self.assertEqual((attempt["basis"], attempt["result"]), ("result_is_error", ref_of("CT3:3#0")))
        self.assertEqual(cov["task"]["sources"], ["notes", "index"])
        objects, _cov = self.found(["--task", "zz-000021", "--sessions", "--mentions"], self.env_t)
        by_session = {o["session"]: o for o in objects}
        self.assertEqual(set(by_session), {CT1_ID, CT2_ID, CT3_ID})
        self.assertEqual([(e["kind"], e["ref"]) for e in by_session[CT2_ID]["task_evidence"]],
                         [("textual_mention", ref_of("CT2:1"))])
        # R8: CT1 has two turns; the first holds the stamp, the second is associated only.
        objects, _cov = self.found(["--final", "--task", "zz-000021"], self.env_t)
        ct1 = [o for o in objects if o["session"] == CT1_ID]
        self.assertEqual([o["turn"] for o in ct1], [ref_of("CT1:1"), ref_of("CT1:8")])
        self.assertEqual([e["kind"] for e in ct1[0]["task_evidence"]], ["provenance_stamp"])
        self.assertEqual(ct1[1]["task_evidence"], "session")
        ct3_turns = [o for o in objects if o["session"] == CT3_ID]
        self.assertEqual(len(ct3_turns), 1)
        self.assertEqual({e["kind"] for e in ct3_turns[0]["task_evidence"]},
                         {"unsuccessful_task_command", "task_command"})

    def task_without_evidence(self):
        fixture = json.loads((self.tmp / "tasks.json").read_text())
        fixture["show"]["zz-000022"] = {"id": "zz-000022", "created": "2026-10-12T11:30:00Z",
                                        "notes": []}
        path = self.tmp / "tasks-22.json"
        path.write_text(json.dumps(fixture))
        return self.env(self.turns, path)

    def test_task_scope_with_no_root_selected_is_unknown(self):
        """Fix round 1 (minor 4): no stamps, no rows and a --home naming no root."""
        self.assertEqual(self.outcome(["zzz-absent", "--task", "zz-000022", "--home", "nosuch"],
                                      self.task_without_evidence()), ("unknown", "no_root_selected"))

    @unittest.skipIf(ROOT, "root lists a mode-0 directory")
    def test_task_scope_records_unreadable_project_dirs(self):
        """Fix round 1 (Important), task scope."""
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:00:00+00:00"))
        hidden = self.turns / ".claude" / "projects" / "-w-hidden"
        hidden.mkdir()
        locked(self, hidden, 0)
        self.assertEqual(self.outcome(["zzz-absent", "--task", "zz-000021"], self.env_t),
                         ("unknown", "unreadable_root"))

    def test_mention_files_not_kept_still_count_raw_matches(self):
        """Fix round 1 (minor 7)."""
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:00:00+00:00"))
        query = ["zzz-absent", "--task", "zz-000021", "--mentions"]
        self.assertEqual(self.outcome(query, self.env_t), ("not_found", "inside_index_coverage"))
        noisy = self.turns / ".claude" / "projects" / "-w-gamma" / "c0000000-0000-4000-8000-0000000000e6.jsonl"
        noisy.write_text(claude_line("hello", session=noisy.stem) + '{"type":"user","x":"zzz-absent"\n')
        _objects, cov = self.found(query, self.env_t)
        self.assertEqual(cov["lines"]["malformed"]["items"], [{"ref": f"claude:projects/-w-gamma/{noisy.name}#L2",
                                                                "raw_match": True}])
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "unparsed_raw_match"))

    def test_mention_files_outside_cwd_do_not_count(self):
        """Fix round 2 (item 3): a mention file not kept is held to --cwd before its
        unparsed lines count."""
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:00:00+00:00"))
        noisy = self.turns / ".claude" / "projects" / "-w-gamma" / "c0000000-0000-4000-8000-0000000000e5.jsonl"
        noisy.write_text(claude_line("hello", session=noisy.stem, cwd="/w/elsewhere")
                         + '{"type":"user","x":"zzz-absent"\n')
        query = ["zzz-absent", "--task", "zz-000021", "--mentions"]
        self.assertEqual(self.outcome(query, self.env_t), ("unknown", "unparsed_raw_match"))
        _objects, cov = self.found(query + ["--cwd", "/w/gamma"], self.env_t)
        self.assertEqual(cov["matches"]["unparsed_raw"], 0)
        self.assertGreater(cov["files"]["skipped_by_cwd"], 0)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))

    def test_mention_files_outside_cwd_add_no_evidence(self):
        """Step 9 re-review: a mention file outside --cwd is held to the scope before its
        mention counts, so it never becomes evidence, here for its in-cwd namesake CT2."""
        other = self.turns / ".claude" / "projects" / "-w-elsewhere"
        other.mkdir()
        outside = other / f"{CT2_ID}.jsonl"
        outside.write_text(claude_line("Elsewhere: zz-000021 again.", session=CT2_ID,
                                       cwd="/w/elsewhere"))
        query = ["--task", "zz-000021", "--sessions", "--mentions", "--cwd", "/w/gamma"]
        objects, _cov = self.found(query, self.env_t)
        by_session = {o["session"]: o for o in objects}
        self.assertEqual([(e["kind"], e["ref"]) for e in by_session[CT2_ID]["task_evidence"]],
                         [("textual_mention", ref_of("CT2:1"))])
        self.assertNotIn(f"projects/-w-elsewhere/{outside.name}", json.dumps(objects))

    def test_task_scope_before_coverage_is_unknown(self):
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:45:00+00:00"))
        self.assertEqual(self.outcome(["zzz-absent", "--task", "zz-000021"], self.env_t),
                         ("unknown", "before_index_coverage"))
        # The control: coverage starting before the task's created time answers not_found.
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:00:00+00:00"))
        self.assertEqual(self.outcome(["zzz-absent", "--task", "zz-000021"], self.env_t),
                         ("not_found", "inside_index_coverage"))


def codex_rows(*rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


CODEX_META = {"timestamp": "2026-10-12T10:00:00.000Z", "type": "session_meta",
              "payload": {"id": "01900000-0000-7000-8000-0000000000e9", "cwd": "/w/x",
                          "source": "cli", "thread_source": "user"}}
CODEX_STARTED = {"timestamp": "2026-10-12T10:00:01.000Z", "type": "event_msg",
                 "payload": {"type": "task_started", "turn_id": "u"}}


class FinalReviewFixes(SearchTest):
    """The final whole-branch review's findings (R44-R47), one regression each."""

    def cover_from_september(self):
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-09-01T00:00:00+00:00"))

    def test_relative_cwd_resolves_against_the_process_cwd(self):
        """C1 (R47): `--cwd .` and `--cwd proj` mean the directory they name from where the
        command runs; coverage records the resolved path."""
        home = self.home("home")
        project = self.tmp / "proj"
        (project / "sub").mkdir(parents=True)
        cwd = str(project.resolve())
        target = home / ".claude-work" / "projects" / "-proj"
        target.mkdir()
        (target / "c0000000-0000-4000-8000-0000000000e4.jsonl").write_text(
            claude_line("zzq relative cwd phrase", session="c0000000-0000-4000-8000-0000000000e4",
                        cwd=cwd))
        env = self.env(home)
        base = ["zzq relative cwd phrase", "--home", "claude-work", "--all-time"]
        _objects, absolute = self.found(base + ["--cwd", cwd], env)
        self.assertEqual(absolute["outcome"], "found")  # the control
        for given, where in ((".", project), ("proj", self.tmp), ("./proj/", self.tmp),
                             ("..", project / "sub")):
            objects, cov = self.found(base + ["--cwd", given], env, cwd=where)
            self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("found", "parsed_match"), given)
            self.assertEqual(cov["query"]["cwd"], os.path.normpath(os.path.join(str(where.resolve()), given)), given)
            self.assertEqual(cov["files"]["skipped_by_cwd"], absolute["files"]["skipped_by_cwd"], given)
            self.assertEqual(len(objects), 1, given)

    def blob_home(self):
        home = self.home("home")
        session = "c0000000-0000-4000-8000-0000000000e3"
        blob = {"type": "api-request-blob", "sessionId": session, "hash": "blob-zz",
                "message": {"role": "system", "content": "zzq unique system prompt phrase"}}
        path = home / ".claude-work" / "projects" / "-w-beta" / f"{session}.jsonl"
        path.write_text(claude_line("hello", session=session, cwd="/w/beta") + json.dumps(blob) + "\n")
        self.index(home)
        self.cover_from_september()
        return home

    def test_collapsed_blob_text_with_no_original_is_unknown(self):
        """C2 (R45): a request blob's system content exists nowhere else; matching it only
        in a collapsed copy is not a conclusive not_found."""
        env = self.env(self.blob_home())
        query = ["zzq unique system prompt phrase", "--home", "claude-work", "--since", "2026-10-01"]
        objects, cov = self.found(query, env)
        self.assertEqual(objects, [])
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "collapsed_copy_match"))
        self.assertEqual(cov["matches"], {"parsed": 0, "unparsed_raw": 0, "collapsed_copies": 1})
        objects, cov = self.found(query + ["--copies"], env)
        self.assertEqual([o["copy"] for o in objects], ["request_blob"])
        self.assertEqual((cov["outcome"], cov["matches"]["collapsed_copies"]), ("found", 0))
        # The control: a phrase in no record, copies included, stays not_found.
        self.assertEqual(self.outcome(["zzz-absent", *query[1:]], env),
                         ("not_found", "inside_index_coverage"))

    def test_collapsed_compaction_summary_in_an_explicit_file_is_unknown(self):
        """C2 (R45): a Codex compaction summary lives only in `replacement_history`."""
        rollout = self.tmp / "rollout-2026-10-12T10-00-00-01900000-0000-7000-8000-0000000000e9.jsonl"
        rollout.write_text(codex_rows(CODEX_META, CODEX_STARTED, {
            "timestamp": "2026-10-12T10:00:05.000Z", "type": "compacted",
            "payload": {"message": "", "replacement_history": [
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "zzq compaction summary phrase"}]}]}}))
        env = self.env(self.home("home"))
        query = ["zzq compaction summary phrase", "--file", str(rollout)]
        objects, cov = self.found(query, env)
        self.assertEqual(objects, [])
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "collapsed_copy_match"))
        self.assertEqual(cov["matches"]["collapsed_copies"], 1)
        _objects, cov = self.found(query + ["--copies"], env)
        self.assertEqual(cov["outcome"], "found")
        self.assertEqual(self.outcome(["zzz-absent", "--file", str(rollout)], env),
                         ("not_found", "explicit_files"))

    def test_alias_not_read_blocks_not_found(self):
        """I3: a symlinked transcript is never read, so it keeps a zero-match answer unknown
        unless its target is a file this run read, or one --since rules out by mtime."""
        home = self.home("home")
        self.index(home)
        self.cover_from_september()
        env = self.env(home)
        query = ["zzq alias phrase", "--home", "claude-work", "--since", "2026-10-01"]
        self.assertEqual(self.outcome(query, env), ("not_found", "inside_index_coverage"))
        outside = self.tmp / "outside"
        outside.mkdir()
        target = outside / "c0000000-0000-4000-8000-0000000000e2.jsonl"
        target.write_text(claude_line("zzq alias phrase", session=target.stem, cwd="/w/beta"))
        link = home / ".claude-work" / "projects" / "-w-beta" / target.name
        link.symlink_to(target)
        _objects, cov = self.found(query, env)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("unknown", "alias_not_read"))
        self.assertEqual(cov["files"]["aliases"], 1)
        self.assertEqual(cov["files"]["aliases_not_read"],
                         {"count": 1, "items": [f"claude-work:projects/-w-beta/{target.name}"]})
        # A target older than --since holds nothing in the window.
        old = ms("2026-09-15T00:00:00+00:00") / 1000
        os.utime(target, (old, old))
        _objects, cov = self.found(query, env)
        self.assertEqual(cov["files"]["aliases_not_read"]["count"], 0)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))
        # An alias of a file the run reads adds nothing unread.
        link.unlink()
        other = home / ".claude-work" / "projects" / "-w-other"
        other.mkdir()
        (other / "c0000000-0000-4000-8000-0000000000e1.jsonl").symlink_to(home / under_home("CW"))
        _objects, cov = self.found(query, env)
        self.assertEqual((cov["files"]["aliases"], cov["files"]["aliases_not_read"]["count"]), (1, 0))
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))

    def test_store_search_holds_one_copy_group_at_a_time(self):
        """I4 (R46): files are emitted one copy group at a time, groups ordered by their
        newest member, so memory follows the largest group, not the scope."""
        home = self.tmp / "many"
        projects = home / ".claude" / "projects"
        base = time.time() - 86400
        for d in range(8):
            for f in range(6):
                session = f"c0000000-0000-4000-8000-0000000{d:02d}{f:03d}"
                path = projects / f"-w-p{d}" / f"{session}.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(claude_line(f"file {d} {f}", session=session, uuid=f"u-{d}-{f}"))
                stamp = base - (f * 8 + d) * 60  # mtimes interleave across the directories
                os.utime(path, (stamp, stamp))
        env = {"PATH": hq_path(), "HOME": str(home), "XDG_STATE_HOME": str(self.state),
               "XDG_CONFIG_HOME": str(self.tmp / "cfg")}
        from obs.session_logs import _read as sr
        real = sr.load

        def run(args):
            live, held = [0], []

            def drop():
                live[0] -= 1

            def counting(group, roots, client, facts=None, raw=False):
                held.append(live[0])
                out = real(group, roots, client, facts, raw=raw)
                for item in out.values():
                    live[0] += 1
                    weakref.finalize(item, drop)
                return out
            with mock.patch.object(sr, "load", counting):
                objects = self.in_process(["--all-time", "--no-limit", *args], env, now_ms())
            files = [o["ref"].split("#")[0] for o in objects[:-1]]
            dirs = [name.split("/")[1] for name in files]
            runs = [d for n, d in enumerate(dirs) if n == 0 or dirs[n - 1] != d]
            return held, runs, files, objects[-1]
        held, runs, files, cov = run([])
        self.assertEqual(len(files), 48)
        self.assertLessEqual(max(held), 1, held)  # the previous group's last file at most
        self.assertEqual(runs, [f"-w-p{d}" for d in range(8)])  # contiguous, newest group first
        self.assertEqual(files[:2], [f"claude:projects/-w-p0/c0000000-0000-4000-8000-0000000{0:02d}{f:03d}.jsonl"
                                     for f in (0, 1)])  # newest first inside a group
        self.assertEqual(cov["query"]["sort_basis"], "group_newest")
        held, runs, reversed_files, cov = run(["--reverse"])
        self.assertLessEqual(max(held), 1, held)
        self.assertEqual(reversed_files, files[::-1])
        held, runs, _files, cov = run(["--sort", "path"])
        self.assertLessEqual(max(held), 1, held)
        self.assertEqual(runs, [f"-w-p{d}" for d in range(8)])
        self.assertEqual(cov["query"]["sort_basis"], "group_path")


class MentionBound(SearchTest):
    """I5 (R44): a file cannot mention a task before the task exists."""

    def setUp(self):
        super().setUp()
        self.turns = self.home("turns")
        self.index(self.turns)
        self.write_index("UPDATE files SET indexed_at_ms = ?", ms("2026-10-12T11:00:00+00:00"))
        self.env_t = self.env(self.turns, write_task_fixture(self.tmp / "tasks.json"))

    def test_mention_file_older_than_the_task_is_skipped_by_mtime(self):
        old = self.turns / ".claude" / "projects" / "-w-gamma" / "c0000000-0000-4000-8000-0000000000e0.jsonl"
        old.write_text(claude_line("Before it existed: zz-000021.", session=old.stem, cwd="/w/gamma"))
        stamp = ms("2026-10-01T00:00:00+00:00") / 1000
        os.utime(old, (stamp, stamp))
        query = ["--task", "zz-000021", "--sessions", "--mentions"]
        objects, cov = self.found(query, self.env_t)
        self.assertNotIn(old.stem, {o["session"] for o in objects})
        self.assertIn(CT2_ID, {o["session"] for o in objects})  # the in-time mention stays
        self.assertGreaterEqual(cov["files"]["skipped_by_mtime"], 1)
        self.assertEqual(cov["task"]["mentions_since"], "2026-10-12T11:30:00.000Z")

    def test_missing_file_older_than_the_task_is_not_in_scope(self):
        (self.turns / under_home("CM")).unlink()  # CM ends at 09:12, before the task
        query = ["zzz-absent", "--task", "zz-000021", "--mentions"]
        _objects, cov = self.found(query, self.env_t)
        self.assertEqual(cov["files"]["missing"]["count"], 0)
        self.assertEqual((cov["outcome"], cov["outcome_basis"]), ("not_found", "inside_index_coverage"))


class Cli(SearchTest):
    def test_pretty_wraps_excerpts_without_changing_json(self):
        env = self.env(self.home("home"))
        sample = self.tmp / "sample.jsonl"
        phrase = "Read the adjacent evidence and verify each boundary " * 3
        sample.write_text(claude_line(phrase))
        args = ["search", "--file", str(sample)]
        code, plain, err = run_cli([*args, "--pretty"], env, self.tmp, raw=True)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Read the adjacent evidence", plain)
        self.assertTrue(all(len(line) <= 100 for line in plain.splitlines()))
        code, serialized, _ = run_cli(args, env, self.tmp, raw=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(serialized.splitlines()[0])["text"], phrase)

    def test_cli_errors(self):
        env = self.env(self.home("home"))
        odd = self.tmp / "odd.jsonl"
        odd.write_text('{"foo": 1}\n')
        code, out, stderr = run_cli(["search", "--file", str(odd)], env, self.tmp, raw=True)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "unknown_format")
        relative = dict(env, XDG_STATE_HOME="relative/state")
        code, out, stderr = run_cli(["search", "x"], relative, self.tmp, raw=True)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "bad_state_dir")
        self.assertIn("detail", json.loads(stderr)["error"])
        code, out, stderr = run_cli(["search", "--bogus"], env, self.tmp, raw=True)
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(len(stderr.splitlines()), 2, stderr)
        self.assertEqual(run_cli([], env, self.tmp)[0], 2)
        self.assertEqual(run_cli(["search", "--file", str(odd), "--session", CA_ID], env, self.tmp)[0], 2)
        code, out, _stderr = run_cli(["search", "--help"], env, self.tmp, raw=True)
        self.assertEqual(code, 0)
        self.assertIn("--all-time", out)

    def test_cli_failure_kinds(self):
        env = self.env(self.home("home"), write_task_fixture(self.tmp / "tasks.json"))
        code, out, stderr = run_cli(["search", "--task", "zz-999999"], env, self.tmp, raw=True)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "tasks_failed")
        if not ROOT:  # root reads a mode-0 file
            locked = self.tmp / "locked.jsonl"
            locked.write_text(claude_line("hello"))
            locked.chmod(0)
            code, out, stderr = run_cli(["search", "--file", str(locked)], env, self.tmp, raw=True)
            self.assertEqual((code, out), (1, ""))
            self.assertEqual(json.loads(stderr)["error"]["kind"], "unreadable_input")

    def test_closed_stdout_exits_quietly(self):
        """Review Focus 1: `… | head -1` exits 0 without a traceback."""
        many = self.tmp / "many.jsonl"
        many.write_text("".join(claude_line(f"line {n} " + "y" * 200, uuid=f"u{n}") for n in range(3000)))
        env = self.env(self.home("home"))
        read_end, write_end = os.pipe()
        os.close(read_end)
        stream = os.fdopen(write_end, "w")
        stderr = io.StringIO()
        code = cli.main(["search", "--file", str(many), "--no-limit"], env,
                                 stdout=stream, stderr=stderr)
        with contextlib.suppress(BrokenPipeError):
            stream.close()
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        # The real thing: a reader that takes one line and closes the pipe.
        child = subprocess.Popen([sys.executable, str(OBS / "bin/session-logs"), "search", "--file",
                                  str(many), "--no-limit"], env=env, cwd=self.tmp,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        first = child.stdout.readline()
        child.stdout.close()
        stderr_bytes = child.stderr.read()
        child.stderr.close()
        self.assertEqual(child.wait(timeout=60), 0, stderr_bytes)
        self.assertEqual(json.loads(first)["type"], "record")
        self.assertEqual(stderr_bytes, b"")

    def test_pretty_renders_refs(self):
        code, out, stderr = run_cli(["search", "--pretty", "--session", CA_ID, "--all-time"],
                                    self.env(self.home("home")), self.tmp, raw=True)
        self.assertEqual(code, 0, stderr)
        self.assertIn(ref_of("CA:1"), out)
        self.assertIn("-- found (parsed_match)", out)
        with self.assertRaises(ValueError):
            json.loads(out.splitlines()[0])


if __name__ == "__main__":
    unittest.main()
