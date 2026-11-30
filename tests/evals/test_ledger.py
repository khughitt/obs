"""Tests for obs.evals.ledger: locked recording, resolution, file/run binding and loading."""

import copy
import json
import multiprocessing
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from support import eval_fixtures as fx
from support.git_fixture import GitFixture
from support.tasks_stubs import scratch

from obs.evals import ledger

SRC = str(Path(__file__).resolve().parents[2] / "src")


def _record_worker(state_dir_str: str, text: str, env: dict, ready_barrier, results_queue) -> None:
    ready_barrier.wait()
    try:
        res = ledger.record(Path(state_dir_str), text, env)
        results_queue.put(("ok", res))
    except BaseException as error:
        results_queue.put(("err", f"{type(error).__name__}: {error}"))


class EvalLedger(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_dir = self.tmp / "state"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.repo, self.commit, self.cases, self.scratch_root, self.env = fx.make_flows_project(self, self.tmp)

    def _make_check_verdict(self, *, name: str = "run1.json", judged_at: str = "2026-11-22T15:04:05Z",
                            version: list[str] | None = None, case_name: str = "gate-take-is-idempotent",
                            evidence_class: str = "observed", extra_refs: list[dict] | None = None) -> dict:
        case = self.cases[case_name]
        ver = version if version is not None else [f"flows@{self.commit} bin/flow-gate"]
        run_path = self.runs_dir / name
        run_sha = fx.write_run_file(
            run_path, command=case.data["judge"]["command"], version=ver, ended_at=judged_at)
        return fx.check_verdict(
            case, run_path=run_path, run_sha=run_sha, version=ver, judged_at=judged_at,
            evidence_class=evidence_class, extra_refs=extra_refs)

    def test_valid_batch_appends_and_loads_back(self):
        v1 = self._make_check_verdict(name="r1.json", judged_at="2026-11-22T15:04:05Z")
        v2 = self._make_check_verdict(
            name="r2.json", case_name="flow-defects-after-close",
            version=["obs-cohort-2026-11"], judged_at="2026-11-22T15:05:00Z", evidence_class="inferred")
        batch = "\n".join(json.dumps(v) for v in (v1, v2)) + "\n"
        result = ledger.record(self.state_dir, batch, self.env)
        self.assertEqual(result, {"appended": 2, "duplicates": 0})
        loaded = ledger.load(self.state_dir)
        self.assertEqual(loaded, [v1, v2])

    def test_bad_line_appends_nothing(self):
        v1 = self._make_check_verdict(name="r1.json", judged_at="2026-11-22T15:04:05Z")
        bad = copy.deepcopy(v1)
        bad["judged_at"] = "not-a-time"
        v3 = self._make_check_verdict(name="r3.json", judged_at="2026-11-22T15:06:05Z")
        batch = "\n".join(json.dumps(v) for v in (v1, bad, v3)) + "\n"
        with self.assertRaises(ledger.RecordError) as ctx:
            ledger.record(self.state_dir, batch, self.env)
        self.assertTrue(str(ctx.exception).startswith("line 2:"), str(ctx.exception))
        self.assertFalse((self.state_dir / ledger.FILE).exists())

    def test_identical_retry_and_in_batch_duplicate(self):
        v1 = self._make_check_verdict(name="r1.json", judged_at="2026-11-22T15:04:05Z")
        v2 = self._make_check_verdict(name="r2.json", judged_at="2026-11-22T15:05:05Z")
        first = ledger.record(self.state_dir, json.dumps(v1) + "\n" + json.dumps(v1) + "\n", self.env)
        self.assertEqual(first, {"appended": 1, "duplicates": 1})
        second = ledger.record(self.state_dir, json.dumps(v1) + "\n" + json.dumps(v2) + "\n", self.env)
        self.assertEqual(second, {"appended": 1, "duplicates": 1})
        retry = ledger.record(self.state_dir, json.dumps(v1) + "\n" + json.dumps(v2) + "\n", self.env)
        self.assertEqual(retry, {"appended": 0, "duplicates": 2})

    def test_concurrent_identical_batches_append_once(self):
        rows = [
            self._make_check_verdict(name=f"c{i}.json", judged_at=f"2026-11-22T15:04:0{i}Z")
            for i in range(5)
        ]
        batch = "\n".join(json.dumps(v) for v in rows) + "\n"
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        queue = ctx.Queue()
        procs = [
            ctx.Process(target=_record_worker, args=(str(self.state_dir), batch, self.env, barrier, queue))
            for _ in range(2)
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=30)
            self.assertEqual(proc.exitcode, 0)
        outcomes = [queue.get(timeout=5) for _ in range(2)]
        self.assertTrue(all(kind == "ok" for kind, _ in outcomes), outcomes)
        self.assertEqual(sum(res["appended"] for _, res in outcomes), 5)
        self.assertEqual(sum(res["duplicates"] for _, res in outcomes), 5)
        self.assertEqual(len(ledger.load(self.state_dir)), 5)

    def test_alias_prefix_refused(self):
        v = self._make_check_verdict()
        v["case"]["project"] = "tack"
        env = fx.resolver_answers(self.env, self.scratch_root, {
            "tack": {
                "kind": "prefix", "status": "resolved", "prefix": "flows",
                "root": str(self.repo.root), "entry": {"checkout": str(self.repo.root), "kind": "detached"},
            },
        })
        with self.assertRaises(ledger.RecordError) as ctx:
            ledger.record(self.state_dir, json.dumps(v) + "\n", env)
        self.assertIn("flows", str(ctx.exception))

    def test_alias_task_ref_refused(self):
        v = self._make_check_verdict(extra_refs=[{"role": "target", "kind": "task", "ref": "ai-80b836"}])
        env = fx.resolver_answers(self.env, self.scratch_root, {
            "flows": fx.detached_prefix("flows", self.repo.root),
            "ai-80b836": {
                "kind": "id", "status": "resolved", "id": "hq-80b836",
                "prefix": "hq", "root": str(self.tmp / "hq"),
            },
        })
        with self.assertRaises(ledger.RecordError) as ctx:
            ledger.record(self.state_dir, json.dumps(v) + "\n", env)
        self.assertIn("hq-80b836", str(ctx.exception))

    def test_missing_blob_or_wrong_digest_refused(self):
        missing = self._make_check_verdict()
        missing["case"]["revision"] = "0" * 40
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(missing) + "\n", self.env)

        wrong_digest = self._make_check_verdict()
        wrong_digest["case"]["digest"] = "1" * 64
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(wrong_digest) + "\n", self.env)

    def test_file_ref_sha_mismatch_refused(self):
        v = self._make_check_verdict()
        v["evidence"]["refs"][0]["sha256"] = "f" * 64
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v) + "\n", self.env)

    def test_run_file_from_other_revision_refused(self):
        case = self.cases["gate-take-is-idempotent"]
        run_path = self.runs_dir / "other_rev.json"
        run_sha = fx.write_run_file(
            run_path, command=case.data["judge"]["command"],
            version=[f"flows@{'c' * 40} bin/flow-gate"], ended_at="2026-11-22T15:04:05Z")
        v = fx.check_verdict(
            case, run_path=run_path, run_sha=run_sha,
            version=[f"flows@{self.commit} bin/flow-gate"], judged_at="2026-11-22T15:04:05Z")
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v) + "\n", self.env)

    def test_file_ref_symlink_or_directory_refused(self):
        v = self._make_check_verdict()
        real_run = Path(v["evidence"]["refs"][0]["ref"])
        link = self.runs_dir / "link.json"
        link.symlink_to(real_run)
        v_link = copy.deepcopy(v)
        v_link["evidence"]["refs"][0]["ref"] = str(link)
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v_link) + "\n", self.env)

        subdir = self.runs_dir / "adir"
        subdir.mkdir()
        v_dir = copy.deepcopy(v)
        v_dir["evidence"]["refs"][0]["ref"] = str(subdir)
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v_dir) + "\n", self.env)

    def test_file_ref_fifo_refused_without_blocking(self):
        fifo = self.runs_dir / "pipe.json"
        os.mkfifo(fifo)
        v = self._make_check_verdict()
        v["evidence"]["refs"][0]["ref"] = str(fifo)
        code = (
            "import json, os, sys; from pathlib import Path; "
            f"sys.path.insert(0, {SRC!r}); from obs.evals import ledger; "
            "ledger.record(Path(sys.argv[1]), sys.stdin.read(), dict(os.environ))"
        )
        done = subprocess.run(
            [sys.executable, "-c", code, str(self.state_dir)],
            input=json.dumps(v) + "\n", text=True, capture_output=True, env=self.env, timeout=10)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("RecordError", done.stderr)

        # Prove the exclusive lock was released after refusal.
        check_code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {SRC!r}); from obs.evals import ledger; "
            "print(len(ledger.load(Path(sys.argv[1]))))"
        )
        after = subprocess.run(
            [sys.executable, "-c", check_code, str(self.state_dir)],
            text=True, capture_output=True, env=self.env, timeout=10)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout.strip(), "0")

    def test_linked_project_reads_blob_from_code_checkout(self):
        overlay = self.tmp / "overlay_nexc"
        overlay.mkdir()
        v = self._make_check_verdict()
        v["case"]["project"] = "nexc"
        env_linked = fx.resolver_answers(self.env, self.scratch_root, {
            "nexc": {
                "kind": "prefix", "status": "resolved", "prefix": "nexc",
                "root": str(overlay),
                "entry": {"checkout": str(self.repo.root), "kind": "linked"},
            },
        })
        res = ledger.record(self.state_dir, json.dumps(v) + "\n", env_linked)
        self.assertEqual(res, {"appended": 1, "duplicates": 0})

        env_no_checkout = fx.resolver_answers(self.env, self.scratch_root, {
            "nexc": {
                "kind": "prefix", "status": "resolved", "prefix": "nexc",
                "root": str(overlay),
            },
        })
        v2 = self._make_check_verdict(name="r2.json", judged_at="2026-11-22T15:09:05Z")
        v2["case"]["project"] = "nexc"
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v2) + "\n", env_no_checkout)

    def test_resolver_failure_refuses_batch(self):
        v = self._make_check_verdict()
        bad_bin = self.tmp / "bad_bin"
        bad_bin.mkdir()
        bad_tasks = bad_bin / "tasks"
        bad_tasks.write_text("#!/bin/sh\necho 'boom' >&2\nexit 1\n", encoding="utf-8")
        bad_tasks.chmod(0o755)
        bad_env = {**self.env, "PATH": f"{bad_bin}:{self.env['PATH']}"}
        with self.assertRaises(ledger.RecordError) as ctx:
            ledger.record(self.state_dir, json.dumps(v) + "\n", bad_env)
        self.assertIn("tasks resolve", str(ctx.exception))

    def test_torn_ledger_stops_record_and_list(self):
        self.state_dir.mkdir(mode=0o700, parents=True)
        path = self.state_dir / ledger.FILE
        path.write_bytes(b'{"broken": 1')
        path.chmod(0o600)
        with self.assertRaises(ValueError) as load_ctx:
            ledger.load(self.state_dir)
        self.assertIn(f"{path}:1", str(load_ctx.exception))

        v = self._make_check_verdict()
        with self.assertRaises(ValueError) as rec_ctx:
            ledger.record(self.state_dir, json.dumps(v) + "\n", self.env)
        self.assertIn(f"{path}:1", str(rec_ctx.exception))

    def test_empty_ledger_lists_nothing(self):
        self.assertEqual(ledger.load(self.state_dir), [])
        self.state_dir.mkdir(mode=0o700, parents=True)
        path = self.state_dir / ledger.FILE
        path.write_bytes(b"")
        path.chmod(0o600)
        self.assertEqual(ledger.load(self.state_dir), [])
        path.write_bytes(b"\n")
        self.assertEqual(ledger.load(self.state_dir), [])

    def test_ledger_and_lock_are_private(self):
        v = self._make_check_verdict()
        ledger.record(self.state_dir, json.dumps(v) + "\n", self.env)
        for name in (ledger.FILE, ledger.LOCK):
            info = os.lstat(self.state_dir / name)
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
            self.assertEqual(info.st_nlink, 1)

    def test_oversized_line_refused(self):
        v = self._make_check_verdict()
        base_len = len(json.dumps(v, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        # Add detail so canonical encoded length is exactly 16385 bytes.
        overhead = len(',"detail":""'.encode("utf-8"))
        v["detail"] = "x" * (16385 - base_len - overhead)
        encoded = json.dumps(v, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(len(encoded), 16385)
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, encoded.decode("utf-8") + "\n", self.env)

    def test_first_load_serializes_with_exclusive_lock(self):
        self.state_dir.mkdir(mode=0o700, parents=True)
        self.assertEqual(ledger.load(self.state_dir), [])
        lock_path = self.state_dir / ledger.LOCK
        self.assertTrue(lock_path.is_file())
        info = os.lstat(lock_path)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)

        # Hold LOCK_EX while writing a first batch in two chunks; a concurrent load()
        # must wait until LOCK_EX is released rather than seeing a torn line.
        v = self._make_check_verdict()
        raw_line = (json.dumps(v, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        half = len(raw_line) // 2
        writer_code = (
            "import fcntl, os, sys, time; from pathlib import Path; "
            "sd = Path(sys.argv[1]); data = bytes.fromhex(sys.argv[2]); half = int(sys.argv[3]); "
            "lfd = os.open(sd / 'eval-verdicts.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600); "
            "fcntl.flock(lfd, fcntl.LOCK_EX); "
            "print('LOCKED', flush=True); "
            "ffd = os.open(sd / 'eval-verdicts.jsonl', os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600); "
            "os.write(ffd, data[:half]); "
            "time.sleep(0.3); "
            "os.write(ffd, data[half:]); os.close(ffd); "
            "fcntl.flock(lfd, fcntl.LOCK_UN); os.close(lfd)"
        )
        with subprocess.Popen(
            [sys.executable, "-c", writer_code, str(self.state_dir), raw_line.hex(), str(half)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        ) as proc:
            self.assertEqual(proc.stdout.readline().strip(), "LOCKED")
            loaded = ledger.load(self.state_dir)
            self.assertEqual(loaded, [v])
            _out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)

    def test_state_path_fifos_refused_without_blocking(self):
        v = self._make_check_verdict()
        for target_name in (ledger.FILE, ledger.LOCK):
            with self.subTest(fifo=target_name):
                sd = self.tmp / f"fifo_state_{target_name}"
                sd.mkdir(mode=0o700)
                os.mkfifo(sd / target_name, 0o600)
                rec_code = (
                    "import os, sys; from pathlib import Path; "
                    f"sys.path.insert(0, {SRC!r}); from obs.evals import ledger; "
                    "ledger.record(Path(sys.argv[1]), sys.stdin.read(), dict(os.environ))"
                )
                rec = subprocess.run(
                    [sys.executable, "-c", rec_code, str(sd)],
                    input=json.dumps(v) + "\n", text=True, capture_output=True, env=self.env, timeout=10)
                self.assertNotEqual(rec.returncode, 0)

                load_code = (
                    "import sys; from pathlib import Path; "
                    f"sys.path.insert(0, {SRC!r}); from obs.evals import ledger; "
                    "ledger.load(Path(sys.argv[1]))"
                )
                loaded = subprocess.run(
                    [sys.executable, "-c", load_code, str(sd)],
                    text=True, capture_output=True, env=self.env, timeout=10)
                self.assertNotEqual(loaded.returncode, 0)

    def test_unicode_line_separator_records_and_retries(self):
        v = self._make_check_verdict()
        v["detail"] = "line-one\u2028line-two\u0085end"
        payload = json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        first = ledger.record(self.state_dir, payload, self.env)
        self.assertEqual(first, {"appended": 1, "duplicates": 0})
        retry = ledger.record(self.state_dir, payload, self.env)
        self.assertEqual(retry, {"appended": 0, "duplicates": 1})
        loaded = ledger.load(self.state_dir)
        self.assertEqual(loaded, [v])

    def test_annotated_tag_and_replace_ref_refused(self):
        case = self.cases["gate-take-is-idempotent"]
        self.repo.run("tag", "-a", "blob-tag", "-m", "tag a blob", case.revision)
        tag_sha = self.repo.run("rev-parse", "blob-tag").strip()
        self.assertNotEqual(tag_sha, case.revision)
        v_tag = self._make_check_verdict()
        v_tag["case"]["revision"] = tag_sha
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v_tag) + "\n", self.env)

        # Create a replace ref pointing an unrelated blob to the valid case blob;
        # recording against the unrelated blob SHA must ignore git replace and fail.
        decoy = self.repo.root / "decoy.txt"
        decoy.write_bytes(b"not a case\n")
        decoy_sha = self.repo.run("hash-object", "-w", str(decoy)).strip()
        self.repo.run("replace", decoy_sha, case.revision)
        v_rep = self._make_check_verdict()
        v_rep["case"]["revision"] = decoy_sha
        with self.assertRaises(ledger.RecordError):
            ledger.record(self.state_dir, json.dumps(v_rep) + "\n", self.env)


if __name__ == "__main__":
    unittest.main()
