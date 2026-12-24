"""`obs spend baseline | watch | replay | seed-history` through the binary, over temp state,
a temp index and temp Codex stores; `notify-send` cannot run (PATH holds only fixture commands)."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from support.hq_homes import hq_path
from support.harness_metadata import DECLARATIONS

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from obs import cli  # noqa: E402
from obs.commands import spend  # noqa: E402
from obs.spend import _measure, readers, replay, signals, watch  # noqa: E402
from obs.state import write_private  # noqa: E402
from support.spend_index import add_file, index_conn  # noqa: E402

S = 1000
M = 60 * S
H = 60 * M
DAY = 24 * H
START = date(2026, 10, 10)
# Two days of history and three trees per harness make a threshold in these fixtures.
SPEND_TOML = "[spend]\nhistory_days = 2\nmin_trees = 3\n"
WEEK = 10080


def ms(offset, hour=0, minute=0, second=0):
    midnight = datetime.combine(START + timedelta(days=offset), datetime.min.time(), tzinfo=timezone.utc)
    return int(midnight.timestamp() * 1000) + hour * H + minute * M + second * S


def iso(at_ms):
    return datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def token_count(at_ms, balance, weekly, weekly_slot="primary"):
    other = "secondary" if weekly_slot == "primary" else "primary"
    limits = {"credits": {"balance": balance}, weekly_slot: {"window_minutes": WEEK, "used_percent": weekly},
              other: {"window_minutes": 300, "used_percent": 1}}
    return json.dumps({"timestamp": iso(at_ms), "type": "event_msg",
                       "payload": {"type": "token_count", "rate_limits": limits}})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = self.tmp / "state"
        self.home = self.tmp / "home"
        (self.home / "claude-projects").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        config = self.tmp / "cfg" / "ops"
        config.mkdir(parents=True)
        (config / "obs.toml").write_text(SPEND_TOML)
        self.env = {"PATH": hq_path(str(self.bin)), "HOME": str(self.home), "USER": "fixture",
                    "XDG_CONFIG_HOME": str(self.tmp / "cfg"), "XDG_STATE_HOME": str(self.tmp / "xdg-state"),
                    "OBS_CLAUDE_PROJECTS": str(self.home / "claude-projects")}

    def obs(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--state-dir", str(self.state), *args],
                              capture_output=True, text=True, env=self.env)

    def assertFailure(self, result, kind):
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["kind"], kind, result.stderr)


class WatchTests(Base):
    def test_spend_watch_partial_exits_0_with_status(self):
        coverage = {"files_unfinished": [{"path": "/x"}], "files_starved": [], "trees_unfinished": []}
        for status in ("partial", "ok"):
            with self.subTest(status=status):
                result = {"generated_at": 7, "status": status, "open": ["codex:a"], "opened": [],
                          "closed": [], "coverage": coverage, "alerts_pending": [],
                          "alerts_dropped": []}
                calls = []

                def cycle(state_dir, env, now_ms, cfg, **kwargs):
                    calls.append((state_dir, env, now_ms, cfg, kwargs))
                    return result

                args = cli.build_parser().parse_args(["--state-dir", str(self.state), "spend", "watch"])
                out = io.StringIO()
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(watch, "run_cycle", cycle), contextlib.redirect_stdout(out):
                    code = spend.run(args, "json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out.getvalue()), result)
                [(state_dir, env, now_ms, cfg, kwargs)] = calls
                self.assertEqual((state_dir, type(now_ms)), (self.state, int))
                self.assertEqual((cfg["history_days"], cfg["min_trees"]), (2, 3))
                self.assertEqual(set(kwargs), {"readers", "deadline", "discovered"})
                self.assertIsInstance(kwargs["readers"]["codex"].__self__, readers.CodexReader)
                self.assertEqual(set(kwargs["readers"]), {"codex", "claude-code"})
                self.assertLessEqual(kwargs["deadline"].remaining(), cfg["cycle_seconds"])
                pretty = io.StringIO()
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(watch, "run_cycle", return_value=result), \
                        contextlib.redirect_stdout(pretty):
                    self.assertEqual(spend.run(args, "pretty"), 0)
                self.assertIn("alerts_pending=0 alerts_dropped=0", pretty.getvalue())

    def test_relative_codex_overrides_keep_known_watch_files_and_replay_both_roots(self):
        from spend.test_measure import make_index
        from spend.test_readers import count, meta
        # The first configured root is a symlink. Its logical path identifies the watch entry.
        actual = self.tmp / "physical"
        actual.mkdir()
        sessions = self.home / ".codex/sessions"
        sessions.parent.mkdir()
        sessions.symlink_to(actual, target_is_directory=True)
        archived = self.home / ".codex/archived_sessions"
        archived.mkdir()
        paths = [root / f"rollout-{i}.jsonl" for i, root in enumerate((sessions, archived))]
        for i, path in enumerate(paths):
            path.write_text(meta(f"s{i}") + count(100, str(50 + i), 1, 1))
        make_index(self.state, [("codex", "s0", None), ("codex", "s1", None)])
        roots = [sessions, archived]
        self.env["OBS_CODEX_SESSIONS"] = os.pathsep.join(map(str, roots))
        with contextlib.chdir(self.tmp):
            first = self.obs("spend", "watch")
            self.assertEqual(first.returncode, 0, first.stderr)
            before = json.loads((self.state / signals.STATE).read_text())["files"]
            self.assertEqual(set(before), set(map(str, paths)))
            self.env["OBS_CODEX_SESSIONS"] = os.pathsep.join(str(p.relative_to(self.tmp)) for p in roots)
            with paths[0].open("a") as f:
                f.write(count(200, "70", 2, 2))
            second = self.obs("spend", "watch")
            self.assertEqual(second.returncode, 0, second.stderr)
            after = json.loads((self.state / signals.STATE).read_text())["files"]
            with self.subTest(route="watch"):
                self.assertEqual(set(after), set(before))
                self.assertEqual(after[str(paths[0])]["offset"], paths[0].stat().st_size)
                self.assertGreater(after[str(paths[0])]["offset"], before[str(paths[0])]["offset"])
            with self.subTest(route="discovery"):
                rows = _measure.discovered_rows(self.env, 0)
                self.assertEqual([row["path"] for row in rows if row["object"] == "root" and
                                  row["harness"] == "codex"], list(map(str, roots)))
            with self.subTest(route="replay"):
                samples, scan = spend._home_samples(self.env, ".codex", -1)
                self.assertEqual((scan["files"], sorted(s["balance"] for s in samples)), (2, [50., 51., 70.]))

    def test_watch_cycle_discovers_claude_stores_once(self):
        transcript = self.home / "claude-projects" / "t.jsonl"
        transcript.write_text("{}\n")
        os.utime(transcript, (0, 0))  # outside the window: listed by discovery, never read
        # No OBS_CLAUDE_PROJECTS and a root path no variable names: the roots can only come from the rows.
        discovered_root = self.home / "discovered-root"
        env = {key: value for key, value in self.env.items() if key != "OBS_CLAUDE_PROJECTS"}
        rows = [{"harness": "claude-code", "object": "root", "path": str(discovered_root),
                 "state": "searched"}]
        calls = []

        def discover(env, checkout, **kwargs):
            calls.append(kwargs)
            return rows

        seen = {}

        class FakeClaude:
            def __init__(self, env, checkout, revision, roots, *, declaration):
                seen["roots"] = roots
                seen["declaration"] = declaration

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args, **kwargs):
                raise AssertionError("no read expected")

        args = cli.build_parser().parse_args(["--state-dir", str(self.state), "spend", "watch"])
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(spend.stores, "discover", discover), \
                mock.patch.object(spend.decoder, "pinned_revision", return_value="rev"), \
                mock.patch.object(spend.metadata, "declarations", return_value=DECLARATIONS), \
                mock.patch.object(readers, "ClaudeReader", FakeClaude), \
                mock.patch.object(watch, "cycle_measure", wraps=watch.cycle_measure) as measured, \
                contextlib.redirect_stdout(out):
            code = spend.run(args, "json")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(seen["roots"], [{"harness": "claude-code", "path": str(discovered_root)}])
        self.assertEqual(seen["declaration"], DECLARATIONS["claude-code"])
        self.assertEqual(measured.call_args.kwargs["discovered"], rows)
        self.assertIn("since_ms", calls[0])
        self.assertEqual(calls[0]["harnesses"], ("claude-code", "codex"))

    def test_spend_watch_corrupt_state_exits_1(self):
        self.state.mkdir(mode=0o700)
        (self.state / signals.STATE).write_text("{not json")
        result = self.obs("spend", "watch")
        self.assertFailure(result, "watch_failed")
        self.assertIn(signals.STATE, json.loads(result.stderr)["error"]["detail"])
        self.assertFalse((self.state / signals.SIGNALS).exists())

    def test_spend_watch_busy_exits_1(self):
        self.state.mkdir(mode=0o700)
        lock = os.open(self.state / signals.LOCK, os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = self.obs("spend", "watch")
        self.assertFailure(result, "busy")
        self.assertFalse((self.state / signals.SIGNALS).exists())


class BaselineTests(Base):
    def test_spend_baseline_writes_file(self):
        conn, add_session, add_turn = index_conn(self, self.state)
        at = time.time_ns() // 1_000_000 - DAY
        for n in range(3):
            add_session("codex", f"t{n}")
            add_turn("codex", f"t{n}", f"r{n}", at, 40, 10)
        result = self.obs("spend", "baseline")
        self.assertEqual(result.returncode, 0, result.stderr)
        printed = json.loads(result.stdout)
        path = self.state / signals.BASELINE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        published = json.loads(path.read_bytes())
        self.assertEqual(printed, published)
        self.assertEqual(published["harnesses"]["codex"],
                         {"state": "ok", "threshold": 175.0, "p99": 50, "k": 3.5, "trees": 3,
                          "p99_info": 50})
        self.assertEqual((published["k"], published["window_hours"], published["info_window_hours"]),
                         ({"claude-code": 5.0, "codex": 3.5}, 72, 24))
        self.assertEqual(published["harnesses"]["claude-code"]["state"], "insufficient")
        self.assertEqual(published["excluded_source"], "none")
        pretty = self.obs("spend", "baseline", "--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn("codex=ok/175", pretty.stdout)

    def test_spend_baseline_without_index_exits_1(self):
        result = self.obs("spend", "baseline")
        self.assertFailure(result, "baseline_failed")
        self.assertFalse((self.state / signals.BASELINE).exists())


class ReplayTests(Base):
    def setUp(self):
        super().setUp()
        self.conn, self.session, self.turn = index_conn(self, self.state)
        self.serial = 0
        for offset in range(-5, 4):
            for n in range(3):
                self.tree(f"bg{offset}-{n}", [(ms(offset, 6), 50)])
        sessions = self.home / ".codex" / "sessions" / "2026" / "10" / "11"
        sessions.mkdir(parents=True)
        add_file(self.conn, 3, "codex", str(sessions / "rollout-big.jsonl"))
        # An early small response (under the threshold) makes the tree's first activity 08:00,
        # two hours before its 10:00 crossing.
        self.tree("big", [(ms(1, 8), 10), (ms(1, 10), 10_000)], file_id=3)
        # The scanned rollout: a sample at 07:30 precedes the first activity; no decrease until 11:00; the weekly window is full then.
        (sessions / "rollout-a.jsonl").write_text("\n".join([
            token_count(ms(1, 7, 30), "100", 50), token_count(ms(1, 10, 1), "100", 60),
            '{"type":"event_msg","payload":{"rate_limits": ',
            # A rate_limits shape the producer cannot read is counted like a broken line.
            token_count(ms(1, 10, 30), "unlimited", 60),
            token_count(ms(1, 11), "90", 100, weekly_slot="secondary")]) + "\n")
        # A rollout last modified more than 7 days before the crossing is not scanned.
        old = sessions / "rollout-old.jsonl"
        old.write_text(token_count(ms(1, 10, 1), "50", 70) + "\n")
        os.utime(old, ns=((ms(1, 10) - 8 * DAY) * 1_000_000,) * 2)
        # Another home's decrease is never merged into this one's.
        work = self.home / ".codex-work" / "sessions"
        work.mkdir(parents=True)
        (work / "rollout-w.jsonl").write_text(
            token_count(ms(1, 9, 30), "80", 1) + "\n" + token_count(ms(1, 10, 1), "70", 1) + "\n")

    def tree(self, name, turns, file_id=1):
        self.session("codex", name, file_id=file_id)
        for at_ms, tokens in turns:
            self.serial += 1
            self.turn("codex", name, f"r{self.serial}", at_ms, tokens, 0, file_id=file_id)

    def test_spend_replay_reports_verdict_and_lead_exit_0(self):
        result = self.obs("spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12",
                          "--expect", "codex:big", "--lead", "codex:big")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["range"], {"from": "2026-10-10", "to": "2026-10-12"})
        self.assertEqual(out["verdict"], {"pass": True, "missing": [], "extra": [], "claude_trips": []})
        detect_by = ms(1, 10) + 155 * S
        self.assertEqual(out["lead"], {"codex:big": {
            "first_activity_at": ms(1, 8), "crossed_at": ms(1, 10), "detect_by": detect_by, "first_decrease_at": ms(1, 11),
            "first_weekly_100_at": ms(1, 11), "precedes_credit": True}})
        self.assertEqual(out["acceptance_contract"], {"expected": ["codex:big"], "lead_roots": ["codex:big"]})
        self.assertEqual(out["acceptance"], {"accepted": True, "reasons": []})
        self.assertEqual(out["acceptance"], replay.accept(out))
        self.assertEqual(out["credit_scan"], {".codex": {
            "since_ms": ms(1, 8) - 7 * DAY, "files": 1, "samples": 3, "malformed_lines": 2}})
        self.assertEqual([e["root"] for e in out["episodes"]], ["codex:big"])
        pretty = self.obs("spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12",
                          "--expect", "codex:big", "--lead", "codex:big", "--pretty")
        self.assertEqual(pretty.returncode, 0, pretty.stderr)
        self.assertIn("pass=True", pretty.stdout)
        self.assertIn("lead codex:big", pretty.stdout)
        # A failing verdict is still a completed replay.
        failing = self.obs("spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12",
                           "--expect", "codex:big", "--expect", "codex:ghost")
        self.assertEqual(failing.returncode, 0, failing.stderr)
        out = json.loads(failing.stdout)
        self.assertEqual((out["verdict"]["pass"], out["verdict"]["missing"]), (False, ["codex:ghost"]))
        self.assertEqual(out["lead"]["codex:ghost"], {
            "first_activity_at": None, "crossed_at": None, "detect_by": None,
            "first_decrease_at": None, "first_weekly_100_at": None, "precedes_credit": "unknown"})
        self.assertIs(out["acceptance"]["accepted"], False)

    def lead(self, *lines):
        """The lead of codex:big with rollout-a holding exactly `lines`."""
        rollout = self.home / ".codex" / "sessions" / "2026" / "10" / "11" / "rollout-a.jsonl"
        rollout.write_text("\n".join(lines) + "\n")
        result = self.obs("spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12",
                          "--expect", "codex:big", "--lead", "codex:big")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["lead"]["codex:big"]

    def test_lead_ignores_decrease_before_first_activity(self):
        # 100 -> 90 before the tree's first response (08:00) is other work in the home.
        lead = self.lead(token_count(ms(1, 7), "100", 50), token_count(ms(1, 7, 30), "90", 50),
                         token_count(ms(1, 8, 30), "90", 50), token_count(ms(1, 11), "80", 50))
        self.assertEqual((lead["first_activity_at"], lead["first_decrease_at"], lead["precedes_credit"]),
                         (ms(1, 8), ms(1, 11), True))

    def test_lead_false_when_decrease_between_first_activity_and_crossing(self):
        # The NOV-session shape: a draw after the tree began but before its crossing.
        lead = self.lead(token_count(ms(1, 7, 30), "100", 50), token_count(ms(1, 9), "95", 50))
        self.assertEqual((lead["first_activity_at"], lead["crossed_at"]), (ms(1, 8), ms(1, 10)))
        self.assertEqual((lead["first_decrease_at"], lead["precedes_credit"]), (ms(1, 9), False))

    def test_lead_false_when_decrease_before_detect_by(self):
        lead = self.lead(token_count(ms(1, 7, 30), "100", 50), token_count(ms(1, 10, 1), "95", 50))
        self.assertEqual((lead["first_decrease_at"], lead["precedes_credit"]), (ms(1, 10, 1), False))

    def test_lead_unknown_without_sample_at_first_activity(self):
        # The first sample (09:30) is after the first activity (08:00) but before the crossing.
        lead = self.lead(token_count(ms(1, 9, 30), "100", 50), token_count(ms(1, 11), "90", 50))
        self.assertEqual((lead["first_decrease_at"], lead["precedes_credit"]), ("unknown", "unknown"))

    def test_spend_replay_root_without_an_indexed_home_exits_1(self):
        self.conn.execute("UPDATE files SET path = '/elsewhere/rollout-big.jsonl' WHERE file_id = 3")
        result = self.obs("spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12",
                          "--expect", "codex:big", "--lead", "codex:big")
        self.assertFailure(result, "replay_failed")
        self.assertIn("codex:big", json.loads(result.stderr)["error"]["detail"])


OCT = "codex:01b50000-0000-7000-8000-000000000001"
NOV = "codex:01b50000-0000-7000-8000-000000000002"
EPISODES = [{"root": OCT, "harness": "codex", "episode": f"{OCT}@1", "opened_at": 1, "closed_at": 5},
            {"root": NOV, "harness": "codex", "episode": f"{NOV}@9", "opened_at": 9, "closed_at": None}]


def replay_doc(*, recorded=None, **changes):
    def lead(precedes):
        return {"crossed_at": 1, "detect_by": 2, "first_decrease_at": 3, "first_weekly_100_at": None,
                "precedes_credit": precedes}
    doc = {"range": {"from": "2026-10-01", "to": "2026-11-16"},
           "crossings": [{"root": root, "harness": "codex", "warmup": False} for root in (OCT, NOV)],
           "transient": [],
           "verdict": {"pass": True, "missing": [], "extra": [], "claude_trips": []},
           "lead": {OCT: lead("unknown"), NOV: lead(True)},
           "acceptance_contract": {"expected": [OCT, NOV], "lead_roots": [NOV]},
           "episodes": EPISODES}
    doc.update(changes)
    doc["acceptance"] = replay.accept(doc) if recorded is None else recorded
    return doc


class SeedTests(Base):
    def write_replay(self, doc):
        path = self.tmp / "replay.json"
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        return path, hashlib.sha256(data).hexdigest()

    def seed(self, path, digest):
        return self.obs("spend", "seed-history", "--from-replay", str(path), "--sha256", digest)

    def assertNothingWritten(self, result):
        self.assertFailure(result, "seed_failed")
        self.assertFalse(self.state.exists())

    def test_seed_history_refuses_nonempty(self):
        write_private(self.state, signals.STATE, {"history": [EPISODES[0]], "files": {}})
        before = (self.state / signals.STATE).read_bytes()
        result = self.seed(*self.write_replay(replay_doc()))
        self.assertFailure(result, "seed_failed")
        self.assertIn("history", json.loads(result.stderr)["error"]["detail"])
        self.assertEqual((self.state / signals.STATE).read_bytes(), before)

    def test_seed_history_refuses_sha_mismatch(self):
        path, digest = self.write_replay(replay_doc())
        result = self.seed(path, "0" * 64 if digest != "0" * 64 else "1" * 64)
        self.assertNothingWritten(result)
        self.assertIn("sha256", json.loads(result.stderr)["error"]["detail"])

    def test_seed_history_refuses_failed_verdict_extra_or_unknown_lead(self):
        base = replay_doc()
        cases = {
            "unknown lead on a lead root": replay_doc(acceptance_contract={"expected": [OCT, NOV],
                                                                           "lead_roots": [OCT]}),
            "extra trip": replay_doc(verdict={**base["verdict"], "extra": ["codex:x"]}),
            "failed verdict": replay_doc(verdict={**base["verdict"], "pass": False, "missing": [NOV]}),
            "recorded acceptance not recomputed": replay_doc(
                verdict={**base["verdict"], "extra": ["codex:x"]}, recorded={"accepted": True, "reasons": []}),
            "accepted but recorded differently": replay_doc(recorded={"accepted": True, "reasons": ["x"]}),
            "no recorded acceptance": {key: value for key, value in base.items() if key != "acceptance"},
        }
        for name, doc in cases.items():
            with self.subTest(name):
                result = self.seed(*self.write_replay(doc))
                self.assertNothingWritten(result)

    def test_seed_history_refuses_a_wrong_typed_contract_or_lead_without_traceback(self):
        recorded = {"accepted": True, "reasons": []}
        cases = {
            "lead_roots not a list": replay_doc(acceptance_contract={"expected": [OCT, NOV], "lead_roots": 5},
                                                recorded=recorded),
            "expected not a list": replay_doc(acceptance_contract={"expected": 5, "lead_roots": [NOV]},
                                              recorded=recorded),
            "lead not an object": replay_doc(lead=[NOV], recorded=recorded),
            "lead entry not an object": replay_doc(lead={NOV: "yes"}, recorded=recorded),
        }
        for name, doc in cases.items():
            with self.subTest(name):
                result = self.seed(*self.write_replay(doc))
                self.assertNothingWritten(result)

    def test_seed_history_refuses_episode_without_closed_at(self):
        episodes = [{key: value for key, value in EPISODES[0].items() if key != "closed_at"}, EPISODES[1]]
        self.assertNothingWritten(self.seed(*self.write_replay(replay_doc(episodes=episodes))))

    def test_seed_history_wrong_typed_crossings_is_seed_failed(self):
        for name, changes in {"dict": {"crossings": {"root": OCT}},
                              "no warmup": {"crossings": [{"root": OCT, "harness": "codex"}]}}.items():
            with self.subTest(name):
                result = self.seed(*self.write_replay(replay_doc(recorded={"accepted": True, "reasons": []},
                                                                 **changes)))
                self.assertNothingWritten(result)
                self.assertNotIn("Traceback", result.stderr)

    def test_seed_history_accepts_unknown_lead_outside_lead_roots(self):
        doc = replay_doc()
        self.assertEqual(doc["lead"][OCT]["precedes_credit"], "unknown")
        result = self.seed(*self.write_replay(doc))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_seed_history_imports_exact_episodes(self):
        path, digest = self.write_replay(replay_doc())
        result = self.seed(path, digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"seeded": 2, "sha256": digest,
                                                     "replay_range": {"from": "2026-10-01", "to": "2026-11-16"}})
        state_path = self.state / signals.STATE
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(state_path.read_bytes()), {"history": EPISODES})
        self.assertFailure(self.seed(path, digest), "seed_failed")  # now non-empty
        # An existing state with an empty history keeps its other keys.
        write_private(self.state, signals.STATE, {"history": [], "files": {"f": {"offset": 3}}})
        result = self.seed(path, digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(state_path.read_bytes()),
                         {"history": EPISODES, "files": {"f": {"offset": 3}}})


class SeededWatchTests(Base):
    def test_seeded_open_episode_closes_on_a_watch_cycle_a_window_later(self):
        """An open replay episode imported by seed-history (its root long dormant) closes on the
        next real watch cycle; the import itself stays exact."""
        now = time.time_ns() // 1_000_000
        opened_at = now - 4 * DAY  # a 72 h window and more before the cycle
        # A closed episode recent enough that the producer's 60-day rule keeps it.
        seeded = [{**EPISODES[0], "opened_at": now - 6 * DAY, "closed_at": now - 5 * DAY,
                   "episode": f"{OCT}@{now - 6 * DAY}"},
                  {**EPISODES[1], "opened_at": opened_at, "episode": f"{NOV}@{opened_at}"}]
        doc = replay_doc(episodes=seeded)
        path = self.tmp / "replay.json"
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        result = self.obs("spend", "seed-history", "--from-replay", str(path),
                          "--sha256", hashlib.sha256(data).hexdigest())
        self.assertEqual(result.returncode, 0, result.stderr)
        state_path = self.state / signals.STATE
        self.assertEqual(json.loads(state_path.read_bytes())["history"], seeded)
        cycle = self.obs("spend", "watch")
        self.assertEqual(cycle.returncode, 0, cycle.stderr)
        out = json.loads(cycle.stdout)
        self.assertEqual((out["open"], out["opened"], out["closed"]), ([], [], [f"{NOV}@{opened_at}"]))
        history = json.loads(state_path.read_bytes())["history"]
        self.assertEqual(history[0], seeded[0])
        self.assertEqual({**history[1], "closed_at": None}, seeded[1])
        self.assertGreaterEqual(history[1]["closed_at"], opened_at + DAY)
        self.assertEqual(json.loads((self.state / signals.SIGNALS).read_bytes())["trees"], [])

    def test_watch_and_seed_history_contend_on_same_spend_lock_and_refuse_wrong_mode(self):
        from obs import state as obs_state
        from obs.spend import watch
        self.state.mkdir(mode=0o700)
        # Holding the shared spend.lock (as spend watch does) blocks seed-history _import.
        with obs_state.exclusive_lock(self.state, signals.LOCK, watch.Busy, "busy"):
            with self.assertRaises(watch.Busy):
                spend._import(self.state, EPISODES)
        # Holding spend.lock inside _import blocks a concurrent spend watch subprocess.
        entered = []
        real_write = obs_state.write_private
        def during_import(*args, **kwargs):
            entered.append(True)
            busy = self.obs("spend", "watch")
            self.assertFailure(busy, "busy")
            return real_write(*args, **kwargs)
        with mock.patch.object(obs_state, "write_private", side_effect=during_import):
            spend._import(self.state, EPISODES)
        self.assertEqual(entered, [True])
        # An existing non-private spend.lock is refused by _import.
        lock_path = self.state / signals.LOCK
        lock_path.chmod(0o644)
        with self.assertRaises(PermissionError):
            spend._import(self.state, EPISODES)


class HomeSamplesTests(Base):
    def test_file_lost_after_discovery_is_skipped_and_unreadable_fails(self):
        sessions = self.home / ".codex" / "sessions"
        sessions.mkdir(parents=True)
        path = sessions / "rollout-x.jsonl"
        path.write_text(token_count(ms(1, 7), "100", 50))
        discover = spend.stores.discover
        def race(*args, **kwargs):
            rows = discover(*args, **kwargs)
            path.unlink()
            if unreadable:
                path.mkdir()
            return rows
        with mock.patch.object(spend.stores, "discover", side_effect=race):
            unreadable = False
            self.assertEqual(spend._home_samples(self.env, ".codex", -1),
                             ([], {"files": 0, "samples": 0, "malformed_lines": 0, "since_ms": -1}))
            unreadable = True
            path.write_text(token_count(ms(1, 7), "100", 50))
            with self.assertRaisesRegex(spend.DecoderError, "unreadable"):
                spend._home_samples(self.env, ".codex", -1)

    def test_invalid_but_parseable_token_count_records_are_counted_not_raised(self):
        sessions = self.home / ".codex" / "sessions"
        sessions.mkdir(parents=True)

        def record(**changes):
            line = json.loads(token_count(ms(1, 7), "100", 50))
            for path, value in changes.items():
                target = line
                *parents, last = path.split(".")
                for part in parents:
                    target = target[part]
                target[last] = value
            return json.dumps(line)

        (sessions / "rollout-x.jsonl").write_text("\n".join([
            token_count(ms(1, 7), "100", 50),
            record(timestamp="not a time"),
            record(**{"payload.rate_limits": ["rate_limits"]}),
            record(**{"payload.rate_limits.credits": "rate_limits"}),
            record(**{"payload.rate_limits.credits.balance": "lots"}),
            record(**{"payload.rate_limits.primary.used_percent": "most"}),
            '["rate_limits"]',  # parseable, but not a token_count record: not read, not counted
            token_count(ms(1, 8), "90", 60)]) + "\n")
        samples, scan = spend._home_samples(self.env, ".codex", -10)
        self.assertEqual([(s["at_ms"], s["balance"]) for s in samples], [(ms(1, 7), 100.0), (ms(1, 8), 90.0)])
        self.assertEqual(scan, {"since_ms": -10, "files": 1, "samples": 2, "malformed_lines": 5})


class UsageTests(Base):
    def test_spend_usage_errors_exit_2(self):
        for argv in (["spend"],
                     ["spend", "replay", "--from", "2026-10-10"],
                     ["spend", "replay", "--from", "2026-13-01", "--to", "2026-10-12"],
                     ["spend", "replay", "--from", "20261010", "--to", "2026-10-12"],
                     ["spend", "replay", "--from", "2026-10-10", "--to", "2026-W42-1"],
                     ["spend", "replay", "--from", "2026-10-12", "--to", "2026-10-10"],
                     ["spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12", "--expect", "big"],
                     ["spend", "replay", "--from", "2026-10-10", "--to", "2026-10-12", "--lead", "opencode:x"],
                     ["spend", "seed-history", "--from-replay", "r.json", "--sha256", "abc"]):
            with self.subTest(argv=argv):
                result = self.obs(*argv)
                self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
