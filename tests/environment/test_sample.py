import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from obs.commands import env as env_command
from obs.environment import _ledger as ledger
from obs.environment import sample
from obs.index import db
from support.dashboard_fixtures import _insert, add_event
from support.git_fixture import GitFixture

REVISION = "a" * 40
WHOAMI = {"schema": 1, "status": "resolved", "harness": "claude-code",
          "boundary": {"harness": "claude-code", "role": "session",
                       "process": {"platform": "linux", "host": "fixture-host", "pid": 1}},
          "agent": {"id": "claude-code:0f0f0f0f-0000-4000-8000-000000000001", "harness": "claude-code",
                    "sessionId": "0f0f0f0f-0000-4000-8000-000000000001", "scope": "session"}}


def registry(*projects):
    """`tasks projects --paths --json` output in its real shape."""
    rows = [{"prefix": prefix, "root": str(checkout), "kind": "detached", "reachable": True,
             "checkout": str(checkout)} for prefix, checkout in projects]
    return json.dumps({"projects": rows, "warnings": []})


class FakeRun:
    """Answers `tasks projects`, `relay whoami` and git on the obs checkout from canned values;
    git in a directory under `fixture_root` runs for real, with the environment it is given."""

    def __init__(self, fixture_root, projects=(), whoami=WHOAMI):
        self.fixture_root = Path(fixture_root)
        self.projects = list(projects)
        self.whoami = whoami
        self.calls = []

    def __call__(self, argv, *, env, capture_output, text, check):
        self.calls.append((argv, env))
        if argv[:1] == ["tasks"]:
            assert argv == ["tasks", "projects", "--paths", "--json"], argv
            return SimpleNamespace(stdout=registry(*self.projects), returncode=0, stderr="")
        if argv[:1] == ["relay"]:
            assert argv == ["relay", "whoami", "--json"], argv
            if isinstance(self.whoami, int):
                return SimpleNamespace(stdout="", returncode=self.whoami, stderr="relay: no session")
            return SimpleNamespace(stdout=json.dumps(self.whoami), returncode=0, stderr="")
        assert argv[:5] == ["git", "-c", "core.fsmonitor=false", "--no-optional-locks", "-C"], argv
        assert not any(key.startswith("GIT_") and key not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")
                       for key in env), env
        directory = Path(argv[5])
        if directory == sample.CHECKOUT:
            stdout = {"rev-parse": REVISION + "\n", "status": " M src/x.py\n"}[argv[6]]
            return SimpleNamespace(stdout=stdout, returncode=0, stderr="")
        assert directory.is_relative_to(self.fixture_root), argv
        return subprocess.run(argv, env=env, capture_output=capture_output, text=text, check=check)


def executable(path, text="#!/bin/sh\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


class SampleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.state = self.root / "state"
        self.bin = executable(self.home / "bin" / "tool").parent
        self.skills = self.home / "skills"
        (self.skills / "review").mkdir(parents=True)
        self.system = executable(self.root / "usr" / "jq").parent
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
                    "XDG_CONFIG_HOME": str(self.root / "cfg")}
        self.configure()
        self.run = FakeRun(self.root)

    def configure(self, bin_dirs=None):
        bin_dirs = bin_dirs or ["~/bin"]
        (self.root / "cfg" / "ops").mkdir(parents=True, exist_ok=True)
        (self.root / "cfg" / "ops" / "obs.toml").write_text(
            "[environment]\n" + f"bin_dirs = {json.dumps(bin_dirs)}\n"
            + 'skill_dirs = ["~/skills"]\n' + f'system_dirs = ["{self.system}"]\n')

    def index(self, declared=("jq",)):
        conn = db.open_index(self.state)
        self.addCleanup(conn.close)
        _insert(conn, "task_records", project="demo", task_id="demo-000001", status="doing", title="t",
                child_count=0, indexed_at_ms=1)
        add_event(conn, "demo-000001", 0, 1, "tools", state="declared", detail=json.dumps(list(declared)))
        return conn

    def records(self):
        return [record for _, record in ledger.read(self.state, None).records]

    def offsets(self):
        return [offset for offset, _ in ledger.read(self.state, None).records]

    def test_host_sample_appends_full_then_same_as(self):
        conn = self.index()
        first = sample.host_sample(self.state, self.env, now_ms=1000, conn=conn, run=self.run)
        record = first["record"]
        self.assertEqual(first["offset"], 0)
        self.assertEqual((record["kind"], record["observed_at_ms"], record["declarations"]),
                         ("host_sample", 1000, "indexed"))
        self.assertEqual(record["sampler"], {"revision": REVISION, "dirty": True})
        tool, = record["results"]["tools"]
        self.assertEqual((tool["name"], tool["status"], tool["winner"]["dir"], tool["winner"]["realpath"]),
                         ("tool", "found", "~/bin", "~/bin/tool"))
        declared, = record["results"]["declared"]
        self.assertEqual((declared["name"], declared["winner"]["dir"]), ("jq", str(self.system)))
        skill, = record["results"]["skills"]
        self.assertEqual((skill["dir"], skill["name"], skill["identity"]["realpath"]),
                         ("~/skills", "review", "~/skills/review"))
        self.assertNotIn(str(self.home), json.dumps(record))

        second = sample.host_sample(self.state, self.env, now_ms=2000, conn=conn, run=self.run)["record"]
        self.assertEqual(second["same_as"], ledger.digest(record))
        self.assertNotIn("results", second)

        executable(self.bin / "tool", "#!/bin/sh\necho changed\n")
        third = sample.host_sample(self.state, self.env, now_ms=3000, conn=None, run=self.run)["record"]
        self.assertEqual(third["declarations"], "unavailable")
        self.assertEqual(third["results"]["declared"], [])
        self.assertEqual([r.get("same_as") for r in self.records()], [None, ledger.digest(record), None])

    def test_stamp_refuses_unresolved_whoami(self):
        unresolved = [{**WHOAMI, "status": "unresolved"}, {**WHOAMI, "agent": {**WHOAMI["agent"], "id": ""}},
                      {**WHOAMI, "boundary": {"process": {}}}, 3]
        for whoami in unresolved:
            with self.subTest(whoami=whoami):
                with self.assertRaises(sample.NoSession):
                    sample.session_stamp(self.state, self.env, now_ms=1000, cwd=self.root,
                                         run=FakeRun(self.root, whoami=whoami))
                self.assertFalse(ledger.path(self.state).exists())

    def test_stamp_uses_caller_path_order(self):
        first, second = self.root / "a", self.root / "b"
        executable(first / "tool", "#!/bin/sh\necho a\n")
        executable(second / "tool", "#!/bin/sh\necho b\n")
        # git itself is found on the caller's PATH too, so the host's directories follow.
        env = {**self.env, "PATH": "b:a:" + os.environ["PATH"]}
        record = sample.session_stamp(self.state, env, now_ms=1000, cwd=self.root, run=self.run)["record"]
        tool, = record["results"]["tools"]
        self.assertEqual((tool["winner"]["dir"], tool["winner"]["realpath"], tool["shadowed"][:1]),
                         ("b", str(second / "tool"), [{"dir": "a", "resolved_dir": str(first)}]))
        self.assertEqual(record["path"][:2], ["b", "a"])

    def test_stamp_records_session_key_and_host(self):
        env = {**self.env, "PATH": f"{self.home / 'bin'}::{self.system}:" + os.environ["PATH"]}
        conn = self.index()
        appended = sample.session_stamp(self.state, env, now_ms=1500, cwd=self.home / "work", conn=conn,
                                        run=self.run)
        record = appended["record"]
        self.assertEqual((record["kind"], record["session_key"], record["host"]),
                         ("session_stamp", WHOAMI["agent"]["id"], "fixture-host"))
        self.assertEqual((record["path"][:3], record["cwd"]), (["~/bin", "", str(self.system)], "~/work"))
        declared, = record["results"]["declared"]
        self.assertEqual((declared["name"], declared["winner"]["dir"]), ("jq", str(self.system)))
        self.assertEqual(self.records(), [record])
        whoami = [call for call in self.run.calls if call[0][0] == "relay"]
        self.assertEqual(whoami[0][1], env)
        self.assertNotIn("resolved_dir", record["results"]["tools"][0]["winner"])
        (self.home / "work" / "jq").mkdir(parents=True)
        later = sample.session_stamp(self.state, env, now_ms=1600, cwd=self.home / "work", conn=conn,
                                     run=self.run)["record"]
        declared, = later["results"]["declared"]
        self.assertEqual(declared["skipped"], [{"dir": "", "resolved_dir": "~/work", "reason": "directory"}])

    def test_tasks_and_relay_get_no_inherited_git_variables(self):
        env = {**self.env, "GIT_DIR": str(self.root / "elsewhere"), "GIT_WORK_TREE": str(self.root),
               "USER": "fixture"}
        sample.session_stamp(self.state, env, now_ms=1000, cwd=self.root, run=self.run)
        received = [call[1] for call in self.run.calls if call[0][0] in ("tasks", "relay")]
        self.assertEqual(len(received), 2)
        for got in received:
            self.assertEqual(got, {key: value for key, value in env.items() if not key.startswith("GIT_")})

    def test_index_step_reports_a_non_string_runtime(self):
        self.configure()
        config = self.root / "cfg" / "ops" / "obs.toml"
        config.write_text(config.read_text() + "[environment.runtimes]\ntool = 2026-11-26T00:00:00Z\n")
        step = sample.index_step(self.state, self.env, None, 1000, run=self.run)
        self.assertEqual((step["status"], step["offset"]), ("error", None))
        self.assertIn("environment.runtimes.tool must be a string", step["reason"])
        self.assertFalse(ledger.path(self.state).exists())

    def test_known_wrapper_without_a_runtime_records_unknown(self):
        config = self.root / "cfg" / "ops" / "obs.toml"
        config.write_text(config.read_text() + 'wrappers = ["tool"]\n')
        self.assertEqual(sample.index_step(self.state, self.env, None, 1000, run=self.run)["status"], "sampled")
        winner = self.records()[0]["results"]["tools"][0]["winner"]
        self.assertEqual(winner["runtime"],
                         {"kind": "unknown", "realpath": None, "reason": "wrapper_runtime_not_configured"})
        runtime = executable(self.system / "runtime")
        config.write_text(config.read_text() + f'[environment.runtimes]\ntool = "{runtime}"\n')
        sampled = sample.host_sample(self.state, self.env, now_ms=2000, run=self.run)
        self.assertEqual(sampled["record"]["results"]["tools"][0]["winner"]["runtime"]["kind"], "file")

    def test_host_sample_stops_reading_after_recent_full_sample(self):
        first = sample.host_sample(self.state, self.env, now_ms=1000, run=self.run)["record"]
        for at_ms in range(1001, 1020):
            ledger.append(self.state, {**first, "observed_at_ms": at_ms})
        with patch.object(ledger.json, "loads", wraps=json.loads) as loads:
            later = sample.host_sample(self.state, self.env, now_ms=2000, run=self.run)["record"]
        self.assertEqual(later["same_as"], ledger.digest({**first, "observed_at_ms": 1019}))
        self.assertLess(loads.call_count, 10)

    def test_index_step_not_configured_and_lock_timeout_do_not_raise(self):
        (self.root / "cfg" / "ops" / "obs.toml").write_text("[spend]\n")
        step = sample.index_step(self.state, self.env, None, 1000, run=self.run)
        self.assertEqual((step["status"], step["offset"]), ("not_configured", None))
        self.assertFalse(self.state.exists())

        self.configure(["~/missing"])
        step = sample.index_step(self.state, self.env, None, 1000, run=self.run)
        self.assertEqual(step["status"], "error")
        self.assertIn("FileNotFoundError", step["reason"])

        self.configure()
        self.assertEqual(sample.index_step(self.state, self.env, None, 1000, run=self.run)["status"], "sampled")
        before = ledger.path(self.state).read_bytes()
        holder = os.open(ledger.path(self.state), os.O_RDONLY)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        with patch.object(sample, "TIMEOUT_S", 0.2):
            step = sample.index_step(self.state, self.env, None, 2000, run=self.run)
        self.assertEqual((step["status"], step["offset"]), ("lock_timeout", None))
        self.assertEqual(ledger.path(self.state).read_bytes(), before)

    def test_standalone_sample_without_index(self):
        args = argparse.Namespace(state_dir=self.state, env_command="sample")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = env_command.run(args, "json", environ=self.env, runner=self.run)
        self.assertEqual(code, 0)
        printed = json.loads(out.getvalue())
        record, = self.records()
        self.assertEqual(printed, {"status": "sampled", "kind": "host_sample", "offset": 0,
                                   "digest": ledger.digest(record)})
        self.assertEqual(record["declarations"], "unavailable")
        self.assertFalse((self.state / "index.sqlite").exists())

        self.index(("jq",)).close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(env_command.run(args, "json", environ=self.env, runner=self.run), 0)
        record = self.records()[-1]
        self.assertEqual(json.loads(out.getvalue())["digest"], ledger.digest(record))
        self.assertEqual([entry["name"] for entry in record["results"]["declared"]], ["jq"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(env_command.run(args, "json", environ=self.env, runner=self.run), 0)
        printed = json.loads(out.getvalue())
        self.assertEqual(set(printed), {"status", "kind", "offset", "digest", "same_as"})
        self.assertEqual((printed["same_as"], printed["digest"]),
                         (ledger.digest(record), ledger.digest(self.records()[-1])))

        err = io.StringIO()
        stamp = argparse.Namespace(state_dir=self.state, env_command="stamp")
        with contextlib.redirect_stderr(err):
            code = env_command.run(stamp, "json", environ=self.env, runner=FakeRun(self.root, whoami=1))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err.getvalue())["error"]["kind"], "no_session")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(env_command.run(stamp, "json", environ=self.env, runner=self.run), 0)
        stamped = self.records()[-1]
        self.assertEqual(json.loads(out.getvalue()),
                         {"status": "stamped", "kind": "session_stamp", "offset": self.offsets()[-1],
                          "digest": ledger.digest(stamped)})

    def test_reflog_events_recorded_since_last_read(self):
        repo = GitFixture(self.root / "repo")
        executable(repo.root / "bin" / "tool")
        repo.commit("one", "2026-11-26T00:00:00Z")
        (repo.root / "README").write_text("two\n")
        two = repo.commit("two", "2026-11-26T01:00:00Z")
        self.configure([str(repo.root / "bin")])
        run = FakeRun(self.root, projects=[("demo", repo.root)])
        first = sample.host_sample(self.state, self.env, now_ms=1795654801 * 1000, run=run)["record"]
        self.assertEqual([(e["checkout"], e["at_s"], e["message"].split(":")[0]) for e in first["reflog"]],
                         [("demo:main", 1795651200, "commit (initial)"), ("demo:main", 1795654800, "commit")])
        self.assertEqual(first["reflog"][-1]["new"], two)

        (repo.root / "README").write_text("three\n")
        three = repo.commit("three", "2026-11-26T02:00:00Z")
        second = sample.host_sample(self.state, self.env, now_ms=1795658401 * 1000, run=run)["record"]
        self.assertEqual([(e["new"], e["at_s"]) for e in second["reflog"]], [(three, 1795658400)])
        third = sample.host_sample(self.state, self.env, now_ms=1795662000 * 1000, run=run)["record"]
        self.assertEqual(third["reflog"], [])
        log = [call for call in run.calls if "log" in call[0]]
        self.assertTrue(all(call[0][5] == str(repo.root) for call in log))

    def test_reflog_event_in_the_previous_samples_second_is_recorded(self):
        repo = GitFixture(self.root / "repo")
        executable(repo.root / "bin" / "tool")
        repo.commit("one", "2026-11-26T00:00:00Z")
        self.configure([str(repo.root / "bin")])
        run = FakeRun(self.root, projects=[("demo", repo.root)])
        sample.host_sample(self.state, self.env, now_ms=1795651200 * 1000 + 400, run=run)
        (repo.root / "README").write_text("two\n")
        two = repo.commit("two", "2026-11-26T00:00:00Z")
        second = sample.host_sample(self.state, self.env, now_ms=1795651200 * 1000 + 900, run=run)["record"]
        self.assertIn((two, 1795651200), [(e["new"], e["at_s"]) for e in second["reflog"]])


class LoadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.conn = db.open_index(self.state)
        self.addCleanup(self.conn.close)

    def record(self, at, results=None, same_as=None, **extra):
        record = {"schema": 1, "kind": "host_sample", "host": "h", "observed_at_ms": at,
                  "sampler": {"revision": REVISION, "dirty": False}, "config_sha256": "c" * 64,
                  "reflog": [], **extra}
        if same_as is not None:
            record["same_as"] = same_as
        else:
            record["results"] = results
        return record

    def results(self, sha):
        winner = {"kind": "file", "realpath": "~/bin/tool", "sha256": sha, "size": 1, "mtime_ns": 1,
                  "inode": 1, "dir": "~/bin"}
        return {"tools": [{"name": "tool", "status": "found", "winner": winner, "skipped": [], "shadowed": []},
                          {"name": "gone", "status": "not_found", "winner": None, "skipped": [],
                           "shadowed": []}],
                "skills": [{"namespace": "skill", "dir": "~/skills", "name": "review",
                            "identity": {"kind": "dir", "realpath": "~/skills/review",
                                         "content": "unfingerprinted"}}],
                "declared": []}

    def rows(self):
        return {table: self.conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
                for table in sample.TABLES}

    def test_load_is_transactional_and_resumes(self):
        full = self.record(1, self.results("1" * 64),
                           reflog=[{"checkout": "demo:main", "new": REVISION, "at_s": 1, "message": "m"}])
        ledger.append(self.state, full)
        offset = ledger.append(self.state, self.record(2, same_as=ledger.digest(full)))
        with patch.object(sample, "_store_cursor", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                sample.load(self.conn, self.state)
        self.assertEqual(self.rows(), {table: [] for table in sample.TABLES})

        self.assertEqual(sample.load(self.conn, self.state)["records"], 2)
        self.assertEqual(sample.load(self.conn, self.state)["records"], 0)
        entries = self.conn.execute("SELECT offset, namespace, name, status, identity_key FROM env_entries "
                                    "ORDER BY offset, namespace, name").fetchall()
        self.assertEqual([row[:4] for row in entries],
                         [(0, "skill", "~/skills/review", "inventoried"), (0, "tool", "gone", "not_found"),
                          (0, "tool", "tool", "found"),
                          (offset, "skill", "~/skills/review", "inventoried"),
                          (offset, "tool", "gone", "not_found"), (offset, "tool", "tool", "found")])
        self.assertIsNone(entries[1][4])
        self.assertEqual(json.loads(entries[2][4])["realpath"], "~/bin/tool")
        self.assertEqual(self.conn.execute("SELECT offset, checkout, at_s FROM env_reflog").fetchall(),
                         [(0, "demo:main", 1)])

        # A same_as naming a record loaded by an earlier run copies its entries too.
        later = ledger.append(self.state, self.record(3, same_as=ledger.digest(full)))
        self.assertEqual(sample.load(self.conn, self.state)["records"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM env_entries WHERE offset = ?",
                                           (later,)).fetchone()[0], 3)
        loaded = self.rows()
        reloaded = sample.load(self.conn, self.state, full=True)
        self.assertEqual((reloaded["records"], self.rows()), (3, loaded))

    def test_malformed_entry_is_skipped_and_later_records_load(self):
        good = self.record(1, self.results("1" * 64))
        ledger.append(self.state, good)
        malformed = self.record(2, self.results("2" * 64))
        del malformed["results"]["tools"][0]["status"]
        broken = ledger.path(self.state)
        with open(broken, "ab") as handle:
            handle.write(json.dumps(malformed).encode() + b"\n")
        later = ledger.append(self.state, self.record(3, same_as=ledger.digest(good)))
        loaded = sample.load(self.conn, self.state)
        self.assertEqual((loaded["records"], [d["kind"] for d in loaded["diagnostics"]]), (2, ["damaged_line"]))
        self.assertEqual(self.conn.execute("SELECT offset, observed_at_ms FROM env_records ORDER BY offset")
                         .fetchall(), [(0, 1), (later, 3)])

    def test_incremental_load_does_not_decode_loaded_records(self):
        first = self.record(1, self.results("1" * 64))
        ledger.append(self.state, first)
        for at_ms in range(2, 22):
            ledger.append(self.state, self.record(at_ms, self.results("2" * 64)))
        sample.load(self.conn, self.state)
        for at_ms in (22, 23):
            ledger.append(self.state, self.record(at_ms, same_as=ledger.digest(first)))
        with patch.object(ledger.json, "loads", wraps=json.loads) as loads:
            self.assertEqual(sample.load(self.conn, self.state)["records"], 2)
        self.assertLessEqual(loads.call_count, 2)

    def test_index_migration_keeps_aliases_to_earlier_records_resolvable(self):
        first = self.record(1, self.results("1" * 64))
        ledger.append(self.state, first)
        sample.load(self.conn, self.state)
        self.conn.execute("DROP INDEX env_records_by_full_digest")
        self.conn.execute("ALTER TABLE env_records DROP COLUMN full_digest")
        self.conn.close()
        self.conn = db.open_index(self.state)
        self.addCleanup(self.conn.close)
        offset = ledger.append(self.state, self.record(2, same_as=ledger.digest(first)))
        self.assertEqual(sample.load(self.conn, self.state)["records"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM env_entries WHERE offset = ?",
                                           (offset,)).fetchone()[0], 3)

    def test_overlapping_samples_load_a_reflog_event_once(self):
        event = {"checkout": "demo:main", "new": REVISION, "at_s": 7, "message": "commit: x"}
        other = {**event, "message": "commit: y"}
        full = self.record(1, self.results("1" * 64), reflog=[event])
        ledger.append(self.state, full)
        ledger.append(self.state, self.record(2, same_as=ledger.digest(full), reflog=[event, other]))
        self.assertEqual(sample.load(self.conn, self.state)["records"], 2)
        # A later batch is checked against the rows already stored; another host's event is its own.
        ledger.append(self.state, self.record(3, same_as=ledger.digest(full), reflog=[other]))
        elsewhere = ledger.append(self.state, self.record(4, same_as=ledger.digest(full), host="h2", reflog=[event]))
        sample.load(self.conn, self.state)
        self.assertEqual(self.conn.execute("SELECT offset, message FROM env_reflog ORDER BY offset").fetchall(),
                         [(0, "commit: x"), (self.conn.execute("SELECT offset FROM env_records "
                                                              "WHERE observed_at_ms = 2").fetchone()[0],
                                             "commit: y"), (elsewhere, "commit: x")])
        loaded = self.rows()
        sample.load(self.conn, self.state, full=True)
        self.assertEqual(self.rows(), loaded)

    def test_replaced_ledger_leaves_rows_and_cursor(self):
        ledger.append(self.state, self.record(1, self.results("1" * 64)))
        sample.load(self.conn, self.state)
        before = self.rows()
        ledger.path(self.state).unlink()
        ledger.append(self.state, self.record(5, self.results("2" * 64)))
        with self.assertRaises(ledger.LedgerReplaced):
            sample.load(self.conn, self.state)
        self.assertEqual(self.rows(), before)
        self.assertEqual(sample.load(self.conn, self.state, full=True)["records"], 1)
        self.assertEqual(self.conn.execute("SELECT observed_at_ms FROM env_records").fetchall(), [(5,)])


if __name__ == "__main__":
    unittest.main()
