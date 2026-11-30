"""CLI subprocess tests for `obs eval check`, `obs eval record` and `obs eval list`."""

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from support import eval_fixtures as fx
from support.git_fixture import GitFixture
from support.tasks_stubs import scratch

from obs.evals import cases

BIN_OBS = Path(__file__).resolve().parents[2] / "bin" / "obs"


class EvalCommands(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_dir = self.tmp / "state"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.repo, self.commit, self.cases, self.scratch_root, self.env = fx.make_flows_project(self, self.tmp)

    def _run_obs(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        cmd = [str(BIN_OBS), "--state-dir", str(self.state_dir), *args]
        return subprocess.run(cmd, env=env or self.env, text=True, capture_output=True, timeout=30)

    def test_check_clean_prints_nothing(self):
        case_file = self.repo.root / "evals" / "cases" / "gate-take-is-idempotent.md"
        done = self._run_obs("eval", "check", str(case_file))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertEqual(done.stderr, "")

    def test_check_json_reports_revision_and_digest(self):
        case_file = self.repo.root / "evals" / "cases" / "gate-take-is-idempotent.md"
        done = self._run_obs("eval", "check", str(case_file), "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertEqual(len(payload["files"]), 1)
        row = payload["files"][0]
        self.assertEqual(row["findings"], [])
        self.assertEqual(row["revision"], self.cases["gate-take-is-idempotent"].revision)
        self.assertEqual(row["digest"], self.cases["gate-take-is-idempotent"].digest)

    def test_check_finding_exits_1(self):
        bad = self.tmp / "broken-case.md"
        bad.write_bytes(fx.case_bytes("broken-case", schema=9))
        pretty = self._run_obs("eval", "check", str(bad))
        self.assertEqual(pretty.returncode, 1)
        self.assertIn("broken-case.md", pretty.stdout)
        self.assertIn("schema", pretty.stdout)

        as_json = self._run_obs("eval", "check", str(bad), "--json")
        self.assertEqual(as_json.returncode, 1)
        payload = json.loads(as_json.stdout)
        self.assertTrue(payload["files"][0]["findings"])
        self.assertNotIn("revision", payload["files"][0])

    def test_record_then_list_round_trip_pretty_and_json(self):
        case = self.cases["gate-take-is-idempotent"]
        ver = [f"flows@{self.commit} bin/flow-gate"]
        run_path = self.runs_dir / "r1.json"
        run_sha = fx.write_run_file(
            run_path, command=case.data["judge"]["command"], version=ver, ended_at="2026-11-22T15:04:05Z")
        v = fx.check_verdict(case, run_path=run_path, run_sha=run_sha, version=ver, judged_at="2026-11-22T15:04:05Z")
        batch = self.tmp / "batch.jsonl"
        batch.write_text(json.dumps(v) + "\n", encoding="utf-8")

        rec = self._run_obs("eval", "record", "--input", str(batch))
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertEqual(rec.stdout.strip(), "appended=1 duplicates=0")

        retry = self._run_obs("eval", "record", "--input", str(batch), "--json")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout), {"appended": 0, "duplicates": 1})

        listed_pretty = self._run_obs("eval", "list")
        self.assertEqual(listed_pretty.returncode, 0, listed_pretty.stderr)
        self.assertIn("flows/gate-take-is-idempotent", listed_pretty.stdout)
        self.assertIn("nothing-written", listed_pretty.stdout)

        listed_json = self._run_obs("eval", "list", "--json")
        self.assertEqual(listed_json.returncode, 0, listed_json.stderr)
        report = json.loads(listed_json.stdout)
        self.assertEqual(report["lines"], 1)
        self.assertEqual(len(report["series"]), 1)
        self.assertEqual(report["series"][0]["case"], "gate-take-is-idempotent")

    def test_record_refusal_exits_1_and_appends_nothing(self):
        batch = self.tmp / "bad.jsonl"
        batch.write_text('{"schema": 1}\n', encoding="utf-8")
        done = self._run_obs("eval", "record", "--input", str(batch))
        self.assertEqual(done.returncode, 1)
        self.assertIn("line 1:", done.stderr)
        self.assertFalse((self.state_dir / "eval-verdicts.jsonl").exists())

        done_json = self._run_obs("eval", "record", "--input", str(batch), "--json")
        self.assertEqual(done_json.returncode, 1)
        err = json.loads(done_json.stderr)
        self.assertEqual(err["error"]["kind"], "eval_failed")

    def test_record_preserves_bare_cr_without_universal_newlines(self):
        case = self.cases["gate-take-is-idempotent"]
        ver = [f"flows@{self.commit} bin/flow-gate"]
        run_path = self.runs_dir / "cr.json"
        run_sha = fx.write_run_file(
            run_path, command=case.data["judge"]["command"], version=ver, ended_at="2026-11-22T15:04:05Z")
        v = fx.check_verdict(case, run_path=run_path, run_sha=run_sha, version=ver, judged_at="2026-11-22T15:04:05Z")
        raw_obj = json.dumps(v, sort_keys=True, separators=(",", ":"))
        # A valid LF-framed JSON line containing bare CR as JSON whitespace must record;
        # two objects separated only by bare CR (no LF) must be refused as one invalid line.
        valid_cr_ws = self.tmp / "cr_ws.jsonl"
        valid_cr_ws.write_bytes(raw_obj.replace('":', '":\r', 1).encode("utf-8") + b"\n")
        ok = self._run_obs("eval", "record", "--input", str(valid_cr_ws))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.strip(), "appended=1 duplicates=0")

        cr_only_sep = self.tmp / "cr_sep.jsonl"
        cr_only_sep.write_bytes((raw_obj + "\r" + raw_obj + "\n").encode("utf-8"))
        bad = self._run_obs("eval", "record", "--input", str(cr_only_sep))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("line 1:", bad.stderr)

    def test_list_filters(self):
        c1 = self.cases["gate-take-is-idempotent"]
        ver1 = [f"flows@{self.commit} bin/flow-gate"]
        r1 = self.runs_dir / "f1.json"
        s1 = fx.write_run_file(r1, command=c1.data["judge"]["command"], version=ver1, ended_at="2026-11-22T15:04:05Z")
        v1 = fx.check_verdict(c1, run_path=r1, run_sha=s1, version=ver1, judged_at="2026-11-22T15:04:05Z")

        c2 = self.cases["flow-defects-after-close"]
        ver2 = ["obs-cohort-2026-11"]
        r2 = self.runs_dir / "f2.json"
        s2 = fx.write_run_file(r2, command=c2.data["judge"]["command"], version=ver2, ended_at="2026-11-22T15:05:05Z")
        v2 = fx.check_verdict(
            c2, run_path=r2, run_sha=s2, version=ver2, judged_at="2026-11-22T15:05:05Z", evidence_class="inferred")

        batch = self.tmp / "two.jsonl"
        batch.write_text(json.dumps(v1) + "\n" + json.dumps(v2) + "\n", encoding="utf-8")
        self.assertEqual(self._run_obs("eval", "record", "--input", str(batch)).returncode, 0)

        only_case = json.loads(self._run_obs("eval", "list", "--project", "flows", "--case", c1.id, "--json").stdout)
        self.assertEqual(only_case["lines"], 2)
        self.assertEqual([s["case"] for s in only_case["series"]], [c1.id])

        only_subject = json.loads(self._run_obs("eval", "list", "--subject", "defect cohort", "--json").stdout)
        self.assertEqual([s["case"] for s in only_subject["series"]], [c2.id])

        no_match = json.loads(self._run_obs("eval", "list", "--project", "obs", "--json").stdout)
        self.assertEqual(no_match["series"], [])

    def test_trial_shaped_verdicts_validate(self):
        # Synthetic Hyper/Pi trial fit: one configuration question case + one boolean check case.
        trial_repo = GitFixture(self.tmp / "trial_proj")
        cases_dir = trial_repo.root / "evals" / "cases"
        cases_dir.mkdir(parents=True)

        cfg_raw = fx.case_bytes(
            "trial-impl-case-01",
            subject={"kind": "configuration", "name": "worker configuration", "version": ["manifest@v2"]},
            inputs=[
                {"kind": "task", "ref": "obs-abfcf9"},
                {"kind": "fixture", "ref": "synthetic-packet"},
            ],
            expected={
                "type": "choice",
                "claim": "worker output meets implementation acceptance rubric",
                "choices": ["accepted", "rejected"],
                "value": "accepted",
                "rubric": "synthetic rubric",
            },
            judge={"kind": "question", "question": "Does the worker output satisfy the acceptance rubric?"},
        )
        chk_raw = fx.case_bytes(
            "trial-check-tests-pass",
            subject={"kind": "configuration", "name": "worker configuration", "version": ["manifest@v2"]},
            inputs=[{"kind": "fixture", "ref": "synthetic-test-suite"}],
            expected={"type": "boolean", "claim": "required tests pass", "value": True},
            judge={"kind": "check", "command": "just test-one", "pass": "exit 0"},
        )
        (cases_dir / "trial-impl-case-01.md").write_bytes(cfg_raw)
        (cases_dir / "trial-check-tests-pass.md").write_bytes(chk_raw)
        trial_repo.commit("add synthetic trial cases", "2026-11-22T12:00:00Z")

        cfg_case, f1 = cases.parse_case(cfg_raw, "trial-impl-case-01")
        chk_case, f2 = cases.parse_case(chk_raw, "trial-check-tests-pass")
        self.assertEqual(f1, [])
        self.assertEqual(f2, [])

        out1 = self.tmp / "packet-a1.txt"
        out2 = self.tmp / "packet-a2.txt"
        rubric = self.tmp / "rubric.txt"
        findings1 = self.tmp / "findings-a1.txt"
        findings2 = self.tmp / "findings-a2.txt"
        chk_ev = self.tmp / "check-evidence.txt"
        for p, body in (
            (out1, b"output a1\n"), (out2, b"output a2\n"), (rubric, b"rubric\n"),
            (findings1, b"ok\n"), (findings2, b"defect\n"), (chk_ev, b"pass\n"),
        ):
            p.write_bytes(body)

        def sha(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()

        config_version = ["manifest:deadbeef", "harness:pi", "provider:hyper", "model:glm-5.3", "effort:default"]
        v_model_1 = {
            "schema": 1,
            "kind": "eval-verdict",
            "case": {"project": "obs", "id": cfg_case.id, "revision": cfg_case.revision, "digest": cfg_case.digest},
            "subject": {"kind": "configuration", "name": "hyper-glm", "version": config_version},
            "expected": cfg_case.data["expected"],
            "answer": {"value": "accepted"},
            "judge": {"kind": "model", "identity": "codex/gpt-6.2-sol@high"},
            "evidence": {
                "class": "inferred",
                "refs": [
                    {"role": "run", "kind": "session", "ref": "codex:judge-sess-1"},
                    {"role": "target", "kind": "record", "ref": "hyper-pi-v2#a1"},
                    {"role": "target", "kind": "file", "ref": str(out1), "sha256": sha(out1)},
                    {"role": "context", "kind": "file", "ref": str(rubric), "sha256": sha(rubric)},
                    {"role": "context", "kind": "file", "ref": str(findings1), "sha256": sha(findings1)},
                ],
            },
            "judged_at": "2026-11-22T14:00:00Z",
        }
        v_model_2 = {
            "schema": 1,
            "kind": "eval-verdict",
            "case": {"project": "obs", "id": cfg_case.id, "revision": cfg_case.revision, "digest": cfg_case.digest},
            "subject": {"kind": "configuration", "name": "hyper-glm", "version": config_version},
            "expected": cfg_case.data["expected"],
            "answer": {"value": "rejected"},
            "judge": {"kind": "model", "identity": "codex/gpt-6.2-sol@high"},
            "evidence": {
                "class": "inferred",
                "refs": [
                    {"role": "run", "kind": "session", "ref": "codex:judge-sess-2"},
                    {"role": "target", "kind": "record", "ref": "hyper-pi-v2#a2"},
                    {"role": "target", "kind": "file", "ref": str(out2), "sha256": sha(out2)},
                    {"role": "context", "kind": "file", "ref": str(rubric), "sha256": sha(rubric)},
                    {"role": "context", "kind": "file", "ref": str(findings2), "sha256": sha(findings2)},
                ],
            },
            "judged_at": "2026-11-22T14:10:00Z",
        }
        v_check_imported = {
            "schema": 1,
            "kind": "eval-verdict",
            "case": {"project": "obs", "id": chk_case.id, "revision": chk_case.revision, "digest": chk_case.digest},
            "subject": {"kind": "configuration", "name": "hyper-glm", "version": config_version},
            "expected": chk_case.data["expected"],
            "answer": {"value": True},
            "judge": {
                "kind": "recorded",
                "identity": f"records@{'e' * 40}:obs/docs/notes/synthetic-trial.json",
                "recorded_at": "2026-11-22T13:00:00Z",
            },
            "evidence": {
                "class": "claimed",
                "refs": [
                    {"role": "context", "kind": "commit", "ref": f"records@{'e' * 40}"},
                    {"role": "context", "kind": "file", "ref": str(chk_ev), "sha256": sha(chk_ev)},
                    {"role": "target", "kind": "record", "ref": "hyper-pi-v2#a1"},
                ],
            },
            "judged_at": None,
        }

        scratch_root, env, _log = scratch(self, {"obs": trial_repo.root})
        env = fx.resolver_answers(env, scratch_root, {"obs": fx.detached_prefix("obs", trial_repo.root)})

        batch = self.tmp / "trial.jsonl"
        batch.write_text(
            "\n".join(json.dumps(item) for item in (v_model_1, v_model_2, v_check_imported)) + "\n",
            encoding="utf-8",
        )
        rec = self._run_obs("eval", "record", "--input", str(batch), env=env)
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertEqual(rec.stdout.strip(), "appended=3 duplicates=0")

        listed = json.loads(self._run_obs("eval", "list", "--json", env=env).stdout)
        self.assertEqual(listed["lines"], 3)
        self.assertEqual(len(listed["series"]), 2)
        by_class = {s["class"]: s for s in listed["series"]}
        self.assertEqual(set(by_class), {"inferred", "claimed"})

        inf = by_class["inferred"]
        self.assertEqual(inf["case"], "trial-impl-case-01")
        self.assertEqual(len(inf["versions"]), 1)
        self.assertIn("disagreement", inf["versions"][0]["flags"])
        row_targets = [row["targets"] for row in inf["versions"][0]["rows"]]
        self.assertIn("hyper-pi-v2#a1", row_targets[0])
        self.assertIn("hyper-pi-v2#a2", row_targets[1])

        clm = by_class["claimed"]
        self.assertEqual(clm["case"], "trial-check-tests-pass")
        self.assertEqual(len(clm["versions"]), 1)
        self.assertEqual(clm["versions"][0]["answer"], True)
        self.assertIn("hyper-pi-v2#a1", clm["versions"][0]["rows"][0]["targets"])


if __name__ == "__main__":
    unittest.main()
