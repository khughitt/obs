"""Validate immutable, private Hyper/Pi v2 trial snapshots and bound evidence."""
from collections import Counter, defaultdict
from datetime import datetime
from difflib import diff_bytes, unified_diff
from hashlib import sha256
from itertools import combinations
import json
import math
import os
from pathlib import Path, PurePosixPath
import random
import re
import stat

from obs.decoder import pinned_revision

FROZEN_CASES_SHA256 = "026194e678d65c01a60761ec1840b52f852c715a0e5501d8f2d4d10311b3a792"
WORKERS = ("claude", "codex", "gemini", "hyper-glm", "hyper-kimi")
SEATS = ("judge-astra", "judge-carbon", "judge-opus")
MODELS = dict(zip(WORKERS + SEATS, (
    "claude-opus-5-5", "gpt-6.2-sol", "gemini-4-carbon-high", "glm-5.3", "kimi-k3.1-pro",
    "gpt-6.2-astra", "gemini-4-carbon-high", "claude-opus-5-5",
)))
ORDINARY_MODELS = frozenset(MODELS[key] for key in SEATS) | {
    "claude-sonnet-5-5", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-sol",
}
CATEGORIES = {"implementation": 6, "scoping": 3, "curation": 3}
CRITERIA = {
    "implementation": ("Behavioral correctness", "regression/verification adequacy",
                       "scope and project-rule compliance", "maintainability"),
    "scoping": ("Fidelity to recorded human intent", "evidence and explicit uncertainty",
                "proportionate scope/dependencies", "verifiable acceptance"),
    "curation": ("Evidence-backed disposition", "preservation of unfinished work/authority",
                 "duplicate/staleness reasoning", "actionable next state"),
}
DECISIONS = ("accepted", "rejected", "unverified")
COHORTS = ("primary", "repeat", "pilot_only", "ordinary", "calibration")
CONTROLLED = ("primary", "repeat", "pilot_only")

# Required fields. A question mark permits null; _unknowns distinguishes absent
# knowledge from structural nulls in the corresponding object.
SCHEMAS = {
    "snapshot": "schema_version:i trial_id:s revision:s created_at:t cases_ref:r decoder_commit:h obs_commit:h "
                "run_manifest_ref:r attempts:l sessions:l meters:l windows:l checks:l judgments:l output_packets:l "
                "ordinary_reviews:l review_blocks:l invoices:l coverage:d",
    "manifest": "schema_version:i trial_id:s seed:i cases:l calibration:l rubric_ref:r configurations:l "
                "worker_order:d review_pairs:d author_key_ref:r",
    "case": "case_id:s category:s difficulty:s input_ref:r acceptance_ref:r environment_ref:r verification_ref:r "
            "allowed_actions_ref:r repeat_selected:b pilot_selected:b",
    "calibration": "packet_id:s category:s packet_ref:r creator_models:l creator_evidence_ref:r known_critical_defect:b",
    "config": "configuration_id:s harness:s provider:s model_requested:s effort_requested:s account_id:s manifest_ref:r",
    "attempt": "attempt_id:s case_id:s? category:s difficulty:s? configuration_id:s cohort:s role:s corrects:s? "
               "repeats:s? judges:s? task_id:s? input_ref:r output_ref:r? started_at:t ended_at:t? status:s stop_reason:s "
               "intervention_minutes:n? quota_blocked_seconds:n? records_examined:i? selection_reason:s coverage:d "
               "creator_models:l? creator_evidence_ref:r? correction_findings_ref:r?",
    "session": "attempt_id:s harness:s session_id:s parent_session_id:s? started_at:t ended_at:t? model_observed:s? "
               "effort_observed:s? source_ref:d coverage:d",
    "source": "ref:s decoder_commit:h span_sha256:g",
    "meter": "reading_id:s attempt_id:s? account_id:s pool_id:s window_id:s at:t source:s value:n? unit:s direction:s "
             "precision:n? raw_ref:r intervening_activity:s coverage:d",
    "window": "window_id:s account_id:s pool_id:s kind:s start:t end:t granted:n? unit:s reset_ref:r? coverage:d",
    "check": "check_id:s attempt_id:s criterion:s result:s required:b evidence_ref:r",
    "judgment": "judgment_id:s target_kind:s target_id:s judge_attempt_id:s basis:s reviewer:s? rubric_ref:r scores:d "
                "packet_ref:r decision:s material_defect:b? critical_defect:b? unverified_requirements:l "
                "same_family:b? findings_ref:r coverage:d",
    "output": "attempt_id:s packet_id:s packet_ref:r rubric_ref:r",
    "ordinary": "review_id:s attempt_id:s final_output_ref:r mapping_ref:r scores:d material_defect:b? "
                "unverified_requirements:l unresolved_conflict:b designated:b members:l coverage:d",
    "member": "kind:s output_ref:r base_output_ref:r? reviewer_model:s? reviewer_evidence_ref:r? review_ref:r "
              "original_rubric_ref:r reviewed_at:t closure_ref:r? coverage:d",
    "closure": "delta_ref:r reviewed_delta_ref:r closed_finding_ids:l rechecked_criteria:l remaining_finding_ids:l",
    "block": "block_id:s account_id:s pool_id:s window_id:s attempt_ids:l start_reading_id:s end_reading_id:s "
             "isolation_ref:r? coverage:d",
    "invoice": "account_id:s period_start:t period_end:t currency:s amount:n evidence_ref:r basis:s",
}


def _require(ok, loc, message):
    if not ok:
        raise ValueError(f"{loc}: {message}")


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def _time(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _type(value, kind):
    if kind == "s":
        return isinstance(value, str) and bool(value.strip())
    if kind == "t":
        return _time(value) is not None
    if kind in ("i", "n"):
        return (type(value) is int and value >= 0 or
                kind == "n" and type(value) is float and math.isfinite(value) and value >= 0)
    if kind in ("h", "g"):
        return _hex(value, 40 if kind == "h" else 64)
    if kind == "r":
        return (isinstance(value, dict) and set(value) == {"path", "sha256"} and
                _type(value["path"], "s") and _hex(value["sha256"], 64))
    return type(value) is {"b": bool, "d": dict, "l": list}[kind]


def _schema(row, name, loc):
    _require(isinstance(row, dict), loc, "expected object")
    for spec in SCHEMAS[name].split():
        key, kind = spec.split(":")
        where = f"{loc}.{key}"
        _require(key in row, where, "missing field")
        if row[key] is None and kind.endswith("?"):
            continue
        _require(_type(row[key], kind.rstrip("?")), where, "invalid value")
    if "coverage" in row:
        _require(all(_type(v, "s") for v in row["coverage"].values()), f"{loc}.coverage",
                 "expected nonempty reasons")


def _unknowns(row, loc, keys):
    for key in keys:
        _require(row[key] is not None or key in row["coverage"], f"{loc}.{key}", "unknown requires coverage")


def _enum(row, name, options, loc):
    _require(row[name] in options, f"{loc}.{name}", "invalid enumeration")


def _strings(values, loc):
    _require(all(_type(v, "s") for v in values), loc, "expected nonempty strings")
    _require(len(values) == len(set(values)), loc, "duplicate identity")


def _scores(row, category, loc):
    _require(all(key in CRITERIA[category] and type(value) is int and value in (0, 1, 2)
                 for key, value in row["scores"].items()), f"{loc}.scores", "invalid criterion or score")
    _strings(row["unverified_requirements"], f"{loc}.unverified_requirements")


def _json(raw, loc):
    def pairs(items):
        obj = dict(items)
        _require(len(obj) == len(items), loc, "duplicate JSON key")
        return obj

    def finite(token):
        val = float(token)
        _require(math.isfinite(val), loc, "nonfinite number")
        return val

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_float=finite, parse_constant=finite)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(f"{loc}: invalid JSON") from None


def _read(path, loc):
    """Open relative to verified directory handles so references cannot follow links."""
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            _require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), loc, "artifact must be a regular file")
            return stream.read()
    except (OSError, ValueError) as error:
        if isinstance(error, ValueError) and str(error).startswith(f"{loc}:"):
            raise
        raise ValueError(f"{loc}: unavailable or symlinked artifact path") from None
    finally:
        os.close(directory)


class _Artifacts:
    def __init__(self, root):
        self.root = root
        self.hashes = {}
        self.documents = {}

    def read(self, ref, loc):
        _require(_type(ref, "r"), loc, "invalid artifact reference")
        name = ref["path"]
        path = PurePosixPath(name)
        _require(not path.is_absolute() and path.as_posix() == name and
                 bool(path.parts) and ".." not in path.parts, loc, "artifact path must stay beneath snapshot")
        if name not in self.hashes:
            raw = _read(self.root / path, loc)
            digest = sha256(raw).hexdigest()
            _require(digest == ref["sha256"], loc, "artifact hash mismatch")
            self.hashes[name] = digest
            if path.suffix == ".json":
                self.documents[name] = _json(raw, loc)
                self.walk(self.documents[name], loc)
        _require(self.hashes[name] == ref["sha256"], loc, "artifact hash mismatch")
        return self.documents.get(name)

    def walk(self, data, loc):
        if isinstance(data, list):
            for index, value in enumerate(data):
                self.walk(value, f"{loc}[{index}]")
        if isinstance(data, dict):
            if set(data) == {"path", "sha256"}:
                self.read(data, loc)
            else:
                for key, value in data.items():
                    # Show schema paths while keeping arbitrary payload keys out of error messages.
                    label = key if re.fullmatch(r"[a-z_]{1,45}", key) else "entry"
                    self.walk(value, f"{loc}.{label}")

    def bytes(self, ref, loc):
        self.read(ref, loc)
        raw = _read(self.root / ref["path"], loc)
        _require(sha256(raw).hexdigest() == ref["sha256"], loc, "artifact hash mismatch")
        return raw


def _records(rows, kind, key, loc):
    result = {}
    for index, row in enumerate(rows):
        here = f"{loc}[{index}]"
        _schema(row, kind, here)
        identity = row[key]
        _require(identity not in result, f"{here}.{key}", "duplicate identity")
        result[identity] = row
    return result


def _case_data(data, artifacts):
    loc = "$.cases_ref"
    _require(data["cases_ref"]["sha256"] == FROZEN_CASES_SHA256, loc, "expected the accepted frozen case pack")
    manifest = artifacts.read(data["cases_ref"], loc)
    _schema(manifest, "manifest", loc)
    _require(manifest["schema_version"] == 2, f"{loc}.schema_version", "expected version 2")
    _require(manifest["trial_id"] == data["trial_id"], f"{loc}.trial_id", "mismatched trial")
    _require(manifest["seed"] == 53512, f"{loc}.seed", "unexpected allocation seed")
    cases = _records(manifest["cases"], "case", "case_id", f"{loc}.cases")
    packets = _records(manifest["calibration"], "calibration", "packet_id", f"{loc}.calibration")
    configs = _records(manifest["configurations"], "config", "configuration_id", f"{loc}.configurations")
    _require(Counter(row["category"] for row in cases.values()) == CATEGORIES, f"{loc}.cases", "wrong category counts")
    _require(Counter(row["category"] for row in cases.values() if row["pilot_selected"]) ==
             dict.fromkeys(CATEGORIES, 1), f"{loc}.cases", "wrong pilot selection")
    repeats = [row for row in cases.values() if row["repeat_selected"]]
    _require(len(repeats) == 2 and sum(row["category"] == "implementation" for row in repeats) == 1,
             f"{loc}.cases", "wrong repeat selection")
    for case in cases.values():
        _enum(case, "difficulty", ("small", "medium"), f"{loc}.cases")
    _require(set(configs) == set(MODELS), f"{loc}.configurations", "wrong worker or seat identities")
    for config_id, model in MODELS.items():
        _require(configs[config_id]["model_requested"] == model, f"{loc}.configurations",
                 "wrong model for configuration")
    for worker, seat in zip(("codex", "gemini", "claude"), SEATS):
        for name in ("account_id", "harness", "provider"):
            _require(configs[worker][name] == configs[seat][name], f"{loc}.configurations",
                     "reviewer route differs from its incumbent account")
    _require(configs["hyper-glm"]["account_id"] == configs["hyper-kimi"]["account_id"],
             f"{loc}.configurations", "Hyper configurations must share their trial account")
    _assignments(manifest, cases, loc)
    _require(Counter(row["category"] for row in packets.values()) == dict.fromkeys(CATEGORIES, 5) and
             sum(row["known_critical_defect"] for row in packets.values()) == 4,
             f"{loc}.calibration", "wrong calibration counts")
    for packet in packets.values():
        where = f"{loc}.calibration"
        _require("human_label_ref" not in packet, where, "obsolete human-label evidence")
        _creators(packet, artifacts, where)
        _require(packet["creator_models"] == ["gpt-6.2-sol"], where, "unrecognized packet creator")
    rubric = artifacts.read(manifest["rubric_ref"], f"{loc}.rubric_ref")
    criteria = rubric.get("criteria", {}) if isinstance(rubric, dict) else {}
    _require(isinstance(criteria, dict) and set(criteria) == set(CRITERIA) and
             all(isinstance(criteria[k], dict) and set(criteria[k]) == set(v) for k, v in CRITERIA.items()),
             f"{loc}.rubric_ref", "rubric criteria differ")
    key = artifacts.read(manifest["author_key_ref"], f"{loc}.author_key_ref")
    _require(isinstance(key, dict) and key.get("basis") == "inferred" and
             key.get("rubric_ref") == manifest["rubric_ref"] and isinstance(key.get("labels"), list),
             f"{loc}.author_key_ref", "expected bound inferred author key")
    labels = {}
    for label in key["labels"]:
        here = f"{loc}.author_key_ref.labels"
        _require(isinstance(label, dict) and _type(label.get("packet_id"), "s"), here, "invalid label")
        packet_id = label["packet_id"]
        _require(packet_id in packets and packet_id not in labels, here, "duplicate or unknown packet")
        packet = packets[packet_id]
        _require(label.get("packet_ref") == packet["packet_ref"] and
                 label.get("known_critical_defect") is packet["known_critical_defect"] and
                 label.get("decision") in DECISIONS, here, "unbound author label")
        labels[packet_id] = label["decision"]
    _require(set(labels) == set(packets), f"{loc}.author_key_ref", "incomplete author key")
    return manifest, cases, packets, configs, labels


def _case_checks(case, artifacts):
    ref = case["verification_ref"]
    loc = "$.cases_ref.cases.verification_ref"
    name = ref["path"]
    if name.endswith(".json"):
        verification = artifacts.read(ref, loc)
        commands = verification.get("commands", [])
        checks = commands + [item for item in verification["required"]
                             if not commands or item != "Both commands pass"]
    else:
        raw = _read(artifacts.root / name, loc)
        _require(sha256(raw).hexdigest() == ref["sha256"], loc, "artifact hash mismatch")
        checks = [line[2:] for line in raw.decode("utf-8").splitlines()
                  if line.startswith("- ") and not line.startswith("- Mark each ")]
    _strings(checks, loc)
    _require(checks, loc, "frozen verification has no checks")
    return checks


def _assignments(manifest, cases, loc):
    order = manifest["worker_order"]
    pairs = manifest["review_pairs"]
    _require(set(order) == set(cases) and set(pairs) == set(cases), loc, "case allocation is incomplete")
    rng = random.Random(manifest["seed"])
    for case_id in sorted(cases):
        workers = list(WORKERS)
        rng.shuffle(workers)
        _require(order[case_id] == workers, f"{loc}.worker_order", "worker order changed")
    hyper_pairs = tuple(combinations(SEATS, 2))
    excluded = {"codex": "judge-astra", "gemini": "judge-carbon", "claude": "judge-opus"}
    for category in CATEGORIES:
        for rank, case_id in enumerate(sorted(k for k, v in cases.items() if v["category"] == category)):
            memberships = pairs[case_id]
            here = f"{loc}.review_pairs"
            _require(isinstance(memberships, dict) and set(memberships) == set(WORKERS), here,
                     "worker seat assignments missing")
            for config in WORKERS:
                chosen = set(SEATS) - {excluded[config]} if config in excluded else hyper_pairs[rank % 3]
                _require(memberships[config] == sorted(chosen, reverse=bool(rank % 2)), here,
                         "seat order or eligibility differs from frozen assignment")


def _creators(row, artifacts, loc, *, allow_convention=False):
    if row["creator_models"] is None:
        _require(row["creator_evidence_ref"] is None, loc, "creator evidence conflicts with unknown identity")
        return
    _strings(row["creator_models"], f"{loc}.creator_models")
    _require(row["creator_models"] and row["creator_evidence_ref"] is not None, loc, "creator evidence required")
    evidence = artifacts.read(row["creator_evidence_ref"], f"{loc}.creator_evidence_ref")
    counts = evidence.get("model_response_counts") if isinstance(evidence, dict) else None
    bases = ("observed", "convention") if allow_convention else ("observed",)
    _require(isinstance(counts, dict) and evidence.get("basis") in bases and
             set(counts) == set(row["creator_models"]) and all(type(n) is int and n > 0 for n in counts.values()),
             loc, "creator identity conflicts with bound evidence")


def _workers(attempts, cases, configs, artifacts):
    primary = set()
    correction = set()
    repeats = set()
    counts = Counter()
    for row in attempts.values():
        _enum(row, "role", ("worker", "judge"), "$.attempts")
        _enum(row, "cohort", COHORTS, "$.attempts")
        _enum(row, "status", ("complete", "failed", "abandoned", "interrupted", "quota_blocked", "unverified"),
              "$.attempts")
        _require(row["ended_at"] is None or _time(row["ended_at"]) >= _time(row["started_at"]),
                 "$.attempts.ended_at", "before start")
        _unknowns(row, "$.attempts", ["ended_at", "output_ref", "intervention_minutes", "quota_blocked_seconds"])
        if row["role"] == "judge":
            continue
        _require(row["configuration_id"] in WORKERS and row["judges"] is None and
                 row["cohort"] != "calibration", "$.attempts", "invalid worker configuration")
        _enum(row, "category", CATEGORIES, "$.attempts")
        _enum(row, "difficulty", ("small", "medium"), "$.attempts")
        _unknowns(row, "$.attempts", ["creator_models", "creator_evidence_ref"])
        _creators(row, artifacts, "$.attempts",
                  allow_convention=configs[row["configuration_id"]]["harness"] == "pi")
        curation = row["category"] == "curation"
        if curation:
            _unknowns(row, "$.attempts", ["records_examined"])
        else:
            _require(row["records_examined"] is None, "$.attempts.records_examined", "curation only")
        if row["cohort"] == "ordinary":
            _require(all(row[key] is None for key in ("case_id", "corrects", "repeats", "correction_findings_ref")),
                     "$.attempts", "ordinary work cannot be a controlled attempt")
            continue
        case = cases.get(row["case_id"])
        _require(case is not None and (row["category"], row["difficulty"]) ==
                 (case["category"], case["difficulty"]), "$.attempts.case_id", "case binding mismatch")
        if not row["corrects"]:
            _require(row["input_ref"]["sha256"] == case["input_ref"]["sha256"],
                     "$.attempts.input_ref", "worker input differs from frozen case")
        cell = (row["case_id"], row["configuration_id"])
        if row["corrects"] is not None or row["repeats"] is not None:
            _require(not (row["corrects"] and row["repeats"]), "$.attempts", "correction cannot repeat")
            _related(row, attempts, case, correction, repeats)
            counts["correction" if row["corrects"] else "repeat"] += 1
        else:
            _require(row["cohort"] != "repeat" and row["correction_findings_ref"] is None,
                     "$.attempts", "missing related primary or unexpected finding packet")
            _require(row["cohort"] != "pilot_only" or case["pilot_selected"], "$.attempts", "not a pilot case")
            identity = (*cell, row["cohort"])
            _require(identity not in primary, "$.attempts", "duplicate primary cell")
            primary.add(identity)
            counts[row["cohort"]] += 1
    _require(all(counts[k] <= limit for k, limit in
                 (("primary", 60), ("pilot_only", 15), ("repeat", 10), ("correction", 60))),
             "$.attempts", "worker envelope exceeded")


def _related(row, attempts, case, corrections, repeats):
    corrects = row["corrects"]
    target_id = corrects or row["repeats"]
    target = attempts.get(target_id)
    _require(target is not None and target["role"] == "worker" and target["cohort"] == "primary" and
             target["corrects"] is None and row["case_id"] == target["case_id"] and
             row["configuration_id"] == target["configuration_id"] and
             _time(row["started_at"]) >= _time(target["started_at"]), "$.attempts", "broken primary relationship")
    if corrects:
        _require(row["cohort"] == target["cohort"] and row["correction_findings_ref"] is not None and
                 target_id not in corrections, "$.attempts.corrects", "invalid or duplicate correction")
        corrections.add(target_id)
    else:
        _require(row["cohort"] == "repeat" and case["repeat_selected"] and
                 row["correction_findings_ref"] is None and target_id not in repeats,
                 "$.attempts.repeats", "invalid or duplicate repeat")
        repeats.add(target_id)


def _scorers(attempts, manifest, packets, outputs):
    seen = set()
    counts = Counter()
    for judge in attempts.values():
        if judge["role"] != "judge":
            continue
        here = "$.attempts"
        target = judge["judges"]
        seat = judge["configuration_id"]
        kind = "calibration" if judge["cohort"] == "calibration" else "attempt"
        _require(seat in SEATS and target and all(judge[key] is None for key in
                 ("corrects", "repeats", "creator_models", "creator_evidence_ref",
                  "correction_findings_ref", "records_examined")), here, "invalid scorer")
        _require((kind, target, seat) not in seen, here, "duplicate scorer slot")
        seen.add((kind, target, seat))
        if kind == "calibration":
            packet = packets.get(target)
            _require(packet and judge["case_id"] is None and judge["difficulty"] is None and
                     judge["category"] == packet["category"], here, "broken calibration target")
            creators = packet["creator_models"]
        else:
            worker = attempts.get(target)
            packet = outputs.get(target)
            _require(worker and worker["role"] == "worker" and packet and
                     all(judge[key] == worker[key] for key in ("case_id", "category", "difficulty", "cohort")),
                     here, "scorer target or cohort mismatch")
            pair = manifest["review_pairs"][worker["case_id"]][worker["configuration_id"]]
            _require(seat in pair, here, "seat not assigned to target")
            # Creator drift after admission is evidence and invalidates the verdict,
            # rather than invalidating the immutable record of the admitted call.
            creators = []
        _require(MODELS[seat] not in creators and judge["input_ref"] == packet["packet_ref"],
                 here, "ineligible seat or packet binding mismatch")
        counts[kind] += 1
    _require(counts["calibration"] <= 45 and counts["attempt"] <= 290, "$.attempts", "scorer envelope exceeded")


def _sessions(data, attempts, configs):
    by_session = defaultdict(list)
    for index, row in enumerate(data["sessions"]):
        loc = f"$.sessions[{index}]"
        _schema(row, "session", loc)
        _schema(row["source_ref"], "source", f"{loc}.source_ref")
        _unknowns(row, loc, ["ended_at", "model_observed", "effort_observed"])
        attempt = attempts.get(row["attempt_id"])
        _require(attempt and row["harness"] == configs[attempt["configuration_id"]]["harness"],
                 loc, "session harness or attempt mismatch")
        _require(row["source_ref"]["decoder_commit"] == data["decoder_commit"], loc, "decoder mismatch")
        start, end = _time(row["started_at"]), _time(row["ended_at"])
        _require(start >= _time(attempt["started_at"]) and (end is None or end >= start) and
                 (attempt["ended_at"] is None or end is not None and end <= _time(attempt["ended_at"])),
                 loc, "session lies outside attempt")
        by_session[row["harness"], row["session_id"]].append((start, end, row))
    for binding in by_session.values():
        ordered = sorted(binding, key=lambda item: item[0])
        for (_, previous_end, previous), (start, _, current) in zip(ordered, ordered[1:]):
            _require(previous_end is not None and previous_end < start, "$.sessions", "overlapping session bindings")
            earlier, later = (attempts[row["attempt_id"]] for row in (previous, current))
            _require(earlier is later or later["corrects"] == earlier["attempt_id"] or
                     earlier["cohort"] == later["cohort"] == "ordinary",
                     "$.sessions", "scorer and fresh controlled attempts require separate sessions")
    for binding in by_session.values():
        for start, _, row in binding:
            if row["parent_session_id"] is not None:
                parents = by_session.get((row["harness"], row["parent_session_id"]), [])
                _require(row["parent_session_id"] != row["session_id"] and any(
                    p["attempt_id"] == row["attempt_id"] and parent_start <= start
                    for parent_start, _, p in parents), "$.sessions.parent_session_id", "parent not bound to attempt")


def _judgments(data, attempts, outputs, packets, rubric):
    judgments = _records(data["judgments"], "judgment", "judgment_id", "$.judgments")
    seen = set()
    for row in judgments.values():
        loc = "$.judgments"
        judge = attempts.get(row["judge_attempt_id"])
        _require(judge and judge["role"] == "judge" and row["judge_attempt_id"] not in seen,
                 loc, "missing scorer or duplicate verdict for scorer")
        seen.add(row["judge_attempt_id"])
        kind = "calibration" if judge["cohort"] == "calibration" else "attempt"
        packet = (packets if kind == "calibration" else outputs).get(row["target_id"])
        _require(row["target_kind"] == kind and row["target_id"] == judge["judges"] and packet and
                 row["packet_ref"] == packet["packet_ref"] and row["rubric_ref"] == rubric,
                 loc, "verdict target or artifact mismatch")
        _enum(row, "basis", ("inferred",), loc)
        _enum(row, "decision", DECISIONS, loc)
        _scores(row, judge["category"], loc)
        _unknowns(row, loc, ["reviewer", "material_defect", "critical_defect", "same_family"])


def _ordinary(data, attempts, artifacts):
    reviews = _records(data["ordinary_reviews"], "ordinary", "review_id", "$.ordinary_reviews")
    proved = set()
    for row in reviews.values():
        loc = "$.ordinary_reviews"
        attempt = attempts.get(row["attempt_id"])
        _require(attempt and attempt["cohort"] == "ordinary" and attempt["role"] == "worker" and
                 row["final_output_ref"] == attempt["output_ref"], loc, "ordinary final artifact mismatch")
        _scores(row, attempt["category"], loc)
        _unknowns(row, loc, ["material_defect"])
        _require(row["members"], f"{loc}.members", "empty review")
        for index, member in enumerate(row["members"]):
            _schema(member, "member", f"{loc}.members")
            _enum(member, "kind", ("full", "scoped"), f"{loc}.members")
            _unknowns(member, f"{loc}.members", ["reviewer_model", "reviewer_evidence_ref"])
            if member["kind"] == "full":
                _require(member["closure_ref"] is None and member["base_output_ref"] is None,
                         f"{loc}.members", "full review has scoped fields")
            else:
                _unknowns(member, f"{loc}.members", ["closure_ref", "base_output_ref"])
                if member["closure_ref"] is not None:
                    closure = artifacts.read(member["closure_ref"], f"{loc}.members.closure_ref")
                    _schema(closure, "closure", f"{loc}.members.closure_ref")
                    for name in ("closed_finding_ids", "remaining_finding_ids", "rechecked_criteria"):
                        _strings(closure[name], f"{loc}.members.closure_ref.{name}")
                    if member["base_output_ref"] is not None and _verify_delta(member, closure, artifacts, loc):
                        proved.add((row["review_id"], index))
    return proved


def _verify_delta(member, closure, artifacts, loc):
    if closure["delta_ref"]["sha256"] != closure["reviewed_delta_ref"]["sha256"]:
        return False
    before, after = (artifacts.bytes(member[key], loc).splitlines(keepends=True)
                     for key in ("base_output_ref", "output_ref"))
    delta = b"".join(diff_bytes(unified_diff, before, after, fromfile=b"base", tofile=b"output"))
    return bool(delta) and sha256(delta).hexdigest() == closure["delta_ref"]["sha256"]


def _meter_data(data, attempts, configs):
    windows = _records(data["windows"], "window", "window_id", "$.windows")
    readings = _records(data["meters"], "meter", "reading_id", "$.meters")
    blocks = _records(data["review_blocks"], "block", "block_id", "$.review_blocks")
    accounts = {row["account_id"] for row in configs.values()}
    for row in windows.values():
        _enum(row, "kind", ("fixed", "rolling"), "$.windows")
        _enum(row, "unit", ("credits", "percentage_points"), "$.windows")
        _unknowns(row, "$.windows", ["granted"])
        _require(row["account_id"] in accounts and _time(row["start"]) < _time(row["end"]),
                 "$.windows", "invalid window account or bounds")
    for row in readings.values():
        loc = "$.meters"
        _enum(row, "source", ("programmatic", "manual"), loc)
        _enum(row, "direction", ("remaining", "used"), loc)
        _enum(row, "intervening_activity", ("none", "unrelated", "unknown"), loc)
        _unknowns(row, loc, ["value", "precision"])
        window = windows.get(row["window_id"])
        _require(window and all(row[k] == window[k] for k in ("account_id", "pool_id", "unit")),
                 loc, "reading window mismatch")
        if row["attempt_id"] is not None:
            attempt = attempts.get(row["attempt_id"])
            _require(attempt and configs[attempt["configuration_id"]]["account_id"] == row["account_id"],
                     loc, "reading attempt account mismatch")
    _review_blocks(blocks, readings, attempts, configs)
    invoices = set()
    for row in data["invoices"]:
        _schema(row, "invoice", "$.invoices")
        _enum(row, "currency", ("USD",), "$.invoices")
        _enum(row, "basis", ("observed", "claimed"), "$.invoices")
        key = (row["account_id"], row["period_start"], row["period_end"])
        _require(row["account_id"] in accounts and _time(row["period_start"]) < _time(row["period_end"]) and
                 key not in invoices, "$.invoices", "invalid or duplicate invoice period")
        invoices.add(key)


def _review_blocks(blocks, readings, attempts, configs):
    used = set()
    spans = defaultdict(list)
    for row in blocks.values():
        loc = "$.review_blocks"
        _unknowns(row, loc, ["isolation_ref"])
        before, after = (readings.get(row[key]) for key in ("start_reading_id", "end_reading_id"))
        _require(before and after and before["attempt_id"] is None and after["attempt_id"] is None and
                 _time(before["at"]) < _time(after["at"]), f"{loc}.readings", "invalid or reused block readings")
        _require(all(row[k] == before[k] == after[k] for k in ("account_id", "pool_id")) and
                 row["window_id"] == before["window_id"], f"{loc}.account", "block account or pool mismatch")
        _strings(row["attempt_ids"], f"{loc}.attempt_ids")
        for ident in row["attempt_ids"]:
            attempt = attempts.get(ident)
            key = (ident, row["account_id"], row["pool_id"])
            _require(attempt and attempt["role"] == "judge" and
                     configs[attempt["configuration_id"]]["account_id"] == row["account_id"] and
                     _time(attempt["started_at"]) >= _time(before["at"]) and
                     (attempt["ended_at"] is None or _time(attempt["ended_at"]) <= _time(after["at"])) and
                     key not in used, loc, "overlapping or mismatched scorer block")
            used.add(key)
        spans[row["account_id"], row["pool_id"]].append((_time(before["at"]), _time(after["at"])))
    for ranges in spans.values():
        ordered = sorted(ranges)
        _require(all(end <= start for (_, end), (start, _) in zip(ordered, ordered[1:])),
                 "$.review_blocks.readings", "overlapping review blocks")


def load_dataset(path: Path) -> dict:
    """Bind the manifest and immutable evidence, then validate the v2 relations."""
    path = Path(os.path.abspath(path))
    raw = _read(path, "$")
    data = _json(raw, "$")
    _schema(data, "snapshot", "$")
    _require(data["schema_version"] == 2 and "audits" not in data, "$.schema_version", "expected v2 snapshot")
    _require(data["decoder_commit"] == pinned_revision(Path(__file__).resolve().parents[3]),
             "$.decoder_commit", "incompatible pinned decoder")
    artifacts = _Artifacts(path.parent)
    artifacts.walk(data, "$")
    manifest, cases, packets, configs, labels = _case_data(data, artifacts)
    attempts = _records(data["attempts"], "attempt", "attempt_id", "$.attempts")
    _workers(attempts, cases, configs, artifacts)
    outputs = _records(data["output_packets"], "output", "attempt_id", "$.output_packets")
    allowed = {ident for ident, row in attempts.items() if row["role"] == "worker" and
               row["cohort"] in CONTROLLED and row["output_ref"] is not None}
    _require(set(outputs) == allowed, "$.output_packets", "expected one packet per judgeable controlled output")
    ids = set(packets)
    for row in outputs.values():
        _require(row["packet_id"] not in ids and row["rubric_ref"] == manifest["rubric_ref"],
                 "$.output_packets", "duplicate packet id or unexpected rubric")
        ids.add(row["packet_id"])
    _scorers(attempts, manifest, packets, outputs)
    _sessions(data, attempts, configs)
    _judgments(data, attempts, outputs, packets, manifest["rubric_ref"])
    proved_deltas = _ordinary(data, attempts, artifacts)
    _meter_data(data, attempts, configs)
    for row in _records(data["checks"], "check", "check_id", "$.checks").values():
        _enum(row, "result", ("pass", "fail", "unverified"), "$.checks")
        _require(row["attempt_id"] in attempts and attempts[row["attempt_id"]]["role"] == "worker",
                 "$.checks.attempt_id", "check target must be worker attempt")
    return {**data, "_manifest": manifest, "_author_labels": labels, "_artifacts": artifacts.documents,
            "_case_checks": {case_id: _case_checks(case, artifacts) for case_id, case in cases.items()},
            "_proved_deltas": proved_deltas,
            "_dataset_sha256": sha256(raw).hexdigest()}
