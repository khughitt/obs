"""Public, synthetic inputs for the private Hyper/Pi report contract."""
from difflib import unified_diff
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import random
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
DECODER = (ROOT / "harness-evidence.toml").read_text().split('"')[1]
OBS = "a" * 40
START = "2026-11-20T01:00:00Z"
END = "2026-11-20T02:00:00Z"
CATEGORY_CRITERIA = {
    "implementation": ["Behavioral correctness", "regression/verification adequacy",
                       "scope and project-rule compliance", "maintainability"],
    "scoping": ["Fidelity to recorded human intent", "evidence and explicit uncertainty",
                "proportionate scope/dependencies", "verifiable acceptance"],
    "curation": ["Evidence-backed disposition", "preservation of unfinished work/authority",
                 "duplicate/staleness reasoning", "actionable next state"],
}
CONFIGS = {
    "claude": ("claude-code", "anthropic", "claude-opus-5-5", "claude-account"),
    "codex": ("codex", "openai", "gpt-6.2-sol", "codex-account"),
    "gemini": ("agy", "google", "gemini-4-carbon-high", "google-account"),
    "hyper-glm": ("pi", "hyper", "glm-5.3", "hyper-account"),
    "hyper-kimi": ("pi", "hyper", "kimi-k3.1-pro", "hyper-account"),
    "judge-astra": ("codex", "openai", "gpt-6.2-astra", "codex-account"),
    "judge-carbon": ("agy", "google", "gemini-4-carbon-high", "google-account"),
    "judge-opus": ("claude-code", "anthropic", "claude-opus-5-5", "claude-account"),
}
SEATS = ["judge-astra", "judge-carbon", "judge-opus"]
WORKERS = sorted(set(CONFIGS) - set(SEATS))


class TrialFixture:
    def __init__(self, root):
        self.root = root
        self.ref = self.artifact("evidence.txt", (ROOT/"tests/fixtures/hyper-trial/evidence.txt").read_text())
        self.rubric = self.artifact("rubric.json", {"criteria": {
            category: dict.fromkeys(names, "criterion evidence") for category, names in CATEGORY_CRITERIA.items()
        }})
        self.cases = {
            "schema_version": 2, "trial_id": "synthetic", "seed": 53512,
            "cases": [], "calibration": [], "rubric_ref": self.rubric,
            "configurations": [
                dict(configuration_id=key, harness=harness, provider=provider,
                     model_requested=model, account_id=account, effort_requested="high",
                     manifest_ref=self.ref)
                for key, (harness, provider, model, account) in CONFIGS.items()
            ],
            "worker_order": {}, "review_pairs": {},
        }
        rng = random.Random(53512)
        for category, prefix, count in (("curation", "c", 3), ("implementation", "i", 6), ("scoping", "s", 3)):
            verification = self.artifact(f"verify-{category}.json", {"required": [CATEGORY_CRITERIA[category][0]]})
            for i in range(count):
                case = f"{prefix}{i+1:02}"
                self.cases["cases"].append(dict(case_id=case, category=category, difficulty="small",
                    input_ref=self.artifact(f"input-{case}.txt", f"frozen input for {case}"),
                    acceptance_ref=self.ref, environment_ref=self.ref,
                    verification_ref=verification, allowed_actions_ref=self.ref, pilot_selected=i == 0,
                    repeat_selected=case in {"i03", "s03"}))
                order = WORKERS.copy()
                rng.shuffle(order)
                self.cases["worker_order"][case] = order
                pair = list(combinations(SEATS, 2))[i % 3]
                memberships = {"claude": ["judge-astra", "judge-carbon"], "codex": ["judge-carbon", "judge-opus"],
                               "gemini": ["judge-astra", "judge-opus"], "hyper-glm": pair, "hyper-kimi": pair}
                self.cases["review_pairs"][case] = {
                    key: sorted(seats, reverse=bool(i % 2)) for key, seats in memberships.items()
                }
        self.creator = self.artifact("creator.json", {"basis": "observed",
            "model_response_counts": {"gpt-6.2-sol": 22}})
        for i in range(15):
            self.cases["calibration"].append(dict(packet_id=f"P{i+1:02}", category=list(CATEGORY_CRITERIA)[i//5],
                packet_ref=self.artifact(f"packet-{i}.txt", f"synthetic neutral packet {i}"),
                creator_models=["gpt-6.2-sol"], creator_evidence_ref=self.creator, known_critical_defect=i < 4))
        self.cases["author_key_ref"] = self.artifact("author-key.json", {"basis": "inferred",
            "rubric_ref": self.rubric, "labels": [
            {"packet_id": packet["packet_id"], "packet_ref": packet["packet_ref"],
             "known_critical_defect": packet["known_critical_defect"],
             "decision": "rejected" if packet["known_critical_defect"] else "accepted"}
            for packet in self.cases["calibration"]
        ]})
        self.data = dict(schema_version=2, trial_id="synthetic", revision="fixture-1", created_at=END,
            cases_ref=self.ref, decoder_commit=DECODER, obs_commit=OBS, run_manifest_ref=self.ref,
            attempts=[], sessions=[], meters=[], windows=[], checks=[], judgments=[], output_packets=[],
            ordinary_reviews=[], review_blocks=[], invoices=[], coverage={})
        self.file = root / "trial.json"

    def artifact(self, name, contents):
        raw = (json.dumps(contents, sort_keys=True) if isinstance(contents, dict) else contents).encode()
        (self.root / name).write_bytes(raw)
        return {"path": name, "sha256": sha256(raw).hexdigest()}

    def write(self):
        self.data["cases_ref"] = self.artifact("cases-v2.json", self.cases)
        self.file.write_text(json.dumps(self.data))
        return self.file

    def attempt(self, ident, config, *, case="i01", cohort="primary", role="worker",
                target=None, corrects=None, repeats=None, status="complete"):
        model = CONFIGS[config][2]
        category = next((row["category"] for row in self.cases["cases"] if row["case_id"] == case), "implementation")
        row = dict(attempt_id=ident, case_id=case, category=category,
            difficulty=None if cohort == "calibration" else "small", configuration_id=config,
            cohort=cohort, role=role, corrects=corrects, repeats=repeats, judges=target,
            task_id=f"demo-{ident}" if cohort == "ordinary" else None,
            input_ref=self.ref, output_ref=self.ref if status == "complete" else None,
            started_at=START, ended_at=END, status=status, stop_reason="complete",
            intervention_minutes=0, quota_blocked_seconds=0, records_examined=4 if category == "curation" and role == "worker" else None,
            selection_reason="fixture", coverage={} if status == "complete" else {"output_ref": "no output"},
            creator_models=[model] if role == "worker" else None,
            creator_evidence_ref=self.artifact(f"creator-{ident}.json", {
                "basis":"observed", "model_response_counts":{model:1}}) if role == "worker" else None,
            correction_findings_ref=self.ref if corrects else None)
        self.data["attempts"].append(row)
        return row

    def worker(self, ident, config, **kwargs):
        row = self.attempt(ident, config, **kwargs)
        if row["corrects"]:
            failed = [check["check_id"] for check in self.data["checks"]
                      if check["attempt_id"] == row["corrects"] and check["result"] == "fail"]
            row["correction_findings_ref"] = self.artifact(f"correction-{ident}.json", {"failed_checks": failed})
        if row["case_id"] and not row["corrects"]:
            row["input_ref"] = next(case["input_ref"] for case in self.cases["cases"]
                                    if case["case_id"] == row["case_id"])
        if row["cohort"] != "ordinary" and row["output_ref"] is not None:
            self.data["output_packets"].append(dict(attempt_id=ident, packet_id=f"blind-{ident}",
                packet_ref=self.artifact(f"blind-{ident}.txt", "sealed synthetic candidate"), rubric_ref=self.rubric))
        return row

    def load(self, path=None):
        from obs.pilots import hyper_trial
        if path is None:
            path = self.write()
        with patch.object(hyper_trial, "FROZEN_CASES_SHA256", self.data["cases_ref"]["sha256"]):
            return hyper_trial.load_dataset(path)

    def check(self, worker, result="pass"):
        self.data["checks"].append(dict(check_id="check-"+worker["attempt_id"],
            attempt_id=worker["attempt_id"], criterion=CATEGORY_CRITERIA[worker["category"]][0],
            result=result, required=True, evidence_ref=self.ref))

    def judgment(self, target, seat, decision="accepted", observed=True):
        if "packet_id" in target:
            kind, ident, category = "calibration", target["packet_id"], target["category"]
            judge = self.attempt(f"{ident}-{seat}", seat, case=None, cohort="calibration", role="judge", target=ident)
            packet = target
        else:
            kind, ident, category = "attempt", target["attempt_id"], target["category"]
            judge = self.attempt(f"{ident}-{seat}", seat, case=target["case_id"],
                                 cohort=target["cohort"], role="judge", target=ident)
            packet = next(row for row in self.data["output_packets"] if row["attempt_id"] == ident)
        judge.update(category=category, input_ref=packet["packet_ref"])
        harness, _, model, _ = CONFIGS[seat]
        served = model if observed is True else observed or None
        source = dict(ref=f"fixture:{judge['attempt_id']}", decoder_commit=DECODER, span_sha256="b"*64)
        self.data["sessions"].append(dict(attempt_id=judge["attempt_id"], harness=harness,
            session_id=judge["attempt_id"], parent_session_id=None, started_at=START, ended_at=END,
            model_observed=served, effort_observed="high", source_ref=source,
            coverage={} if served else {"model_observed":"unobserved"}))
        judgment = dict(judgment_id=judge["attempt_id"], target_kind=kind, target_id=ident,
            judge_attempt_id=judge["attempt_id"], basis="inferred", reviewer=served,
            rubric_ref=self.rubric, packet_ref=packet["packet_ref"], decision=decision,
            scores=dict.fromkeys(CATEGORY_CRITERIA[category], 2 if decision == "accepted" else 0),
            material_defect=decision == "rejected", critical_defect=False, unverified_requirements=[],
            same_family=False, findings_ref=self.ref,
            coverage={} if served else {"reviewer":"unobserved"})
        self.data["judgments"].append(judgment)
        return judgment

    def add_session(self, attempt, *, identity=None, model=None, harness=None):
        ident = attempt["attempt_id"]
        actual_harness, _, requested, _ = CONFIGS[attempt["configuration_id"]]
        binding = dict(attempt_id=ident, harness=harness or actual_harness, session_id=identity or ident,
            parent_session_id=None, started_at=START, ended_at=END, model_observed=model or requested,
            effort_observed="high", source_ref={
                "ref": f"fixture:{identity or ident}", "decoder_commit": DECODER, "span_sha256": "b"*64},
            coverage={})
        self.data["sessions"].append(binding)
        return binding

    def ordinary_review(self, attempt, *, model="gpt-6.2-astra", chain=False, eligible=True):
        final = attempt["output_ref"]
        before = self.artifact(f"old-{attempt['attempt_id']}.txt", "earlier artifact") if chain else final
        members = []
        if chain:
            generator = next(row for row in self.data["sessions"] if row["attempt_id"] == attempt["attempt_id"])
            creator = self.artifact(f"earlier-creator-{attempt['attempt_id']}.json",
                                    {**generator, "basis": "observed"})
            old, new = ((self.root / ref["path"]).read_text().splitlines(keepends=True) for ref in (before, final))
            delta = self.artifact(f"reviewed-{attempt['attempt_id']}.diff",
                                  "".join(unified_diff(old, new, fromfile="base", tofile="output")))
        for index, output in enumerate((before, final) if chain else (final,)):
            identity = f"review-{attempt['attempt_id']}-{index}"
            source = dict(ref=f"fixture:{identity}", decoder_commit=DECODER, span_sha256="b"*64)
            evidence = self.artifact(f"{identity}.json", dict(basis="observed" if eligible else "claimed",
                harness="codex", session_id=identity, started_at=START, ended_at=END, model_observed=model,
                source_ref=source, account_id="codex-account"))
            receipt = self.ref
            if chain:
                detail = {"reviewed_delta_ref": delta} if index else {
                    "creator_evidence_refs": [creator], "open_finding_ids": ["f1"]}
                receipt = self.artifact(f"{identity}-receipt.json", {"output_ref": output, **detail})
            members.append(dict(kind="scoped" if index else "full", output_ref=output,
                base_output_ref=before if index else None, reviewer_model=model, reviewer_evidence_ref=evidence,
                review_ref=receipt, original_rubric_ref=self.rubric, reviewed_at=END, coverage={},
                closure_ref=self.artifact(f"closure-{identity}.json", dict(
                    delta_ref=delta, reviewed_delta_ref=delta, closed_finding_ids=["f1"],
                    rechecked_criteria=[CATEGORY_CRITERIA[attempt["category"]][0]], remaining_finding_ids=[],
                )) if index else None))
        review = dict(review_id=f"full-{attempt['attempt_id']}", attempt_id=attempt["attempt_id"],
            final_output_ref=final, mapping_ref=self.ref,
            scores=dict.fromkeys(CATEGORY_CRITERIA[attempt["category"]], 2),
            material_defect=False, unresolved_conflict=False, unverified_requirements=[],
            designated=True, members=members, coverage={})
        self.data["ordinary_reviews"].append(review)
        return review

    def index(self, conn):
        from datetime import datetime
        from obs.index.db import extractor_stamp
        bindings = list(self.data["sessions"])
        for review in self.data["ordinary_reviews"]:
            for member in review["members"]:
                bindings.append(json.loads((self.root/member["reviewer_evidence_ref"]["path"]).read_text()))
        added = set()
        for binding in bindings:
            harness, sid = binding["harness"], binding["session_id"]
            if (harness, sid) in added:
                continue
            added.add((harness, sid))
            filed = conn.execute("INSERT INTO files (harness,path,inode,size,mtime_ms,indexed_at_ms,span_sha256,"
                "span_stable,extractors,usage_source) VALUES (?, ?, 1, 1, 1, 1, ?, 1, ?, 'frame')",
                (harness, f"/fixture/{harness}/{sid}", binding["source_ref"]["span_sha256"], extractor_stamp(harness))).lastrowid
            start = int(datetime.fromisoformat(binding["started_at"]).timestamp() * 1000)
            end = int(datetime.fromisoformat(binding["ended_at"]).timestamp() * 1000)
            model = binding["model_observed"]
            conn.execute("INSERT INTO sessions (file_id,harness,session_id,start_ms,end_ms,parent_session,subagent,human_turns,"
                "assistant_msgs,tool_calls,compactions,interruptions,active_seconds,questions,questions_with_rec,"
                "rec_accepted,rec_free_text,tasks_cmds,commits,test_runs,waits) "
                "VALUES (?,?,?,?,?,?,?,1,1,0,0,0,1,0,0,0,0,'{}',0,0,'[]')",
                (filed,harness,sid,start,end,binding.get('parent_session_id'),bool(binding.get('parent_session_id'))))
            conn.execute("INSERT INTO turns VALUES (?, ?, ?, ?, 1, ?, ?, 100, 20, 5, 80, 10, 2, "
                "NULL, 0, 10, 5, '{}', 'high')", (filed,harness,sid,f"{sid}:response",start+1000,model))
        conn.commit()

    def window(self, ident, account, granted=1200, kind="fixed", unit="credits"):
        row = dict(window_id=ident, account_id=account, pool_id="main", kind=kind,
            start="2026-11-20T00:00:00Z", end="2026-11-21T00:00:00Z",
            granted=granted, unit=unit, reset_ref=self.ref,
            coverage={} if granted is not None else {"granted":"unknown"})
        self.data["windows"].append(row)
        return row

    def meter(self, window, ident, at, value, *, attempt=None, precision=0, activity="none"):
        row = dict(reading_id=ident, attempt_id=attempt,
            **{key:window[key] for key in ("account_id","pool_id","window_id","unit")},
            at=at,source="manual",value=value,direction="remaining",precision=precision,
            raw_ref=self.ref,intervening_activity=activity,coverage={})
        self.data["meters"].append(row)
        return row
