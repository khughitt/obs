"""Join v2 trial evidence to a read-only index snapshot and report its coverage."""
from collections import Counter, defaultdict
from itertools import combinations

from obs.index.db import read_snapshot
from obs.pilots import hyper_trial as contract
from obs.reports._hyper_trial_usage import (
    Allowance, IndexedEvidence, aggregate_usage, attempt_role, instant, measurements,
)

ORDINARY = "ordinary work, single review"


def _group(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return groups


def _all_scores(row, category):
    return set(row["scores"]) == set(contract.CRITERIA[category])


def _material_check(checks, expected=()):
    required = [row for row in checks if row["required"]]
    if any(row["result"] == "fail" for row in required):
        return "fail"
    passed = {row["criterion"] for row in required if row["result"] == "pass"}
    if required and len(required) == sum(row["result"] == "pass" for row in required) and set(expected) <= passed:
        return "pass"
    return "unverified"


def _worker_route(config, observed):
    planned = (config["model_requested"], config["effort_requested"])
    if any(actual is not None and actual != expected
           for model, effort, _ in observed for actual, expected in zip((model, effort), planned)):
        return "drifted", observed
    # The frozen Antigravity route encodes its effort in the served model variant.
    model_variant = config["harness"] == "agy" and planned == ("gemini-4-carbon-high", "high")
    assigned = (observed == ((*planned, "observed"),) or model_variant and bool(observed) and
                all(model == planned[0] and effort in (None, planned[1]) and basis == "observed"
                    for model, effort, basis in observed))
    return ("as_assigned" if assigned else "unknown"), observed


def _route_view(route):
    status, observed = route
    return dict(status=status, observed=[
        dict(model=model, model_basis=basis, effort=effort) for model, effort, basis in observed
    ])


def _consistent(review):
    defect = review["material_defect"] or review["critical_defect"]
    gap = bool(review["unverified_requirements"])
    perfect = all(value == 2 for value in review["scores"].values())
    if review["decision"] == "accepted":
        return perfect and not defect and not gap
    if review["decision"] == "rejected":
        return defect or (not perfect and not gap)
    return gap or not perfect


def _worker_creator_verified(worker, dataset, identities, configs):
    creator = worker["creator_models"]
    if not creator:
        return False
    evidence = _artifact(dataset, worker["creator_evidence_ref"])
    basis = evidence.get("basis") if isinstance(evidence, dict) else None
    seen = identities.get(worker["attempt_id"], set())
    if not seen or {model for model, _ in seen} != set(creator):
        return False
    bases = {item_basis for _, item_basis in seen}
    if basis == "observed":
        return bases == {"observed"}
    if basis == "convention" and configs[worker["configuration_id"]]["harness"] == "pi":
        return bases <= {"observed", "convention"}
    return False


def _context(dataset, identities):
    attempts = {row["attempt_id"]: row for row in dataset["attempts"]}
    manifest = dataset["_manifest"]
    configurations = {row["configuration_id"]: row for row in manifest["configurations"]}
    packets = {row["packet_id"]: row for row in manifest["calibration"]}
    bound = _group(dataset["sessions"], "attempt_id")
    subjects = {}
    for row in dataset["judgments"]:
        judge_id = row["judge_attempt_id"]
        judge = attempts[judge_id]
        seat = judge["configuration_id"]
        model = configurations[seat]["model_requested"]
        is_calibration = row["target_kind"] == "calibration"
        target = packets[row["target_id"]] if is_calibration else attempts[row["target_id"]]
        creator = target["creator_models"]
        creator_verified = (bool(creator) if is_calibration else
                            _worker_creator_verified(target, dataset, identities, configurations))
        identity = (judge["status"] == "complete" and row["reviewer"] == model and
                    identities[judge_id] == {(model, "observed")} and bool(bound[judge_id]) and
                    all(session["model_observed"] == model for session in bound[judge_id]))
        eligible = bool(identity and creator_verified and model not in creator)
        usable = (eligible and _all_scores(row, judge["category"]) and
                  row["material_defect"] is not None and row["critical_defect"] is not None and _consistent(row))
        key = (row["target_kind"], row["target_id"])
        subjects.setdefault(key, {})[seat] = {
            "judge_attempt_id": judge_id, "judgment_id": row["judgment_id"],
            "model": row["reviewer"], "decision": row["decision"], "scores": row["scores"],
            "material_defect": row["material_defect"], "critical_defect": row["critical_defect"],
            "unverified_requirements": row["unverified_requirements"], "eligible": eligible,
            "usable": usable, "same_family": row["same_family"],
            "coverage": None if usable else "ineligible, unbound or incomplete reviewer evidence",
        }
    return attempts, configurations, subjects


def _material_disagreement(first, second):
    comparable = (first["scores"].keys() & second["scores"].keys())
    return (any(first[key] != second[key] for key in ("decision", "material_defect", "critical_defect")) or
            any(abs(first["scores"][key] - second["scores"][key]) == 2 for key in comparable))


def _calibration(manifest, subjects, labels):
    packets = manifest["calibration"]
    by_seat = {seat: {"usable": 0, "critical_false_accepts": 0, "author_key_agreement": 0,
                      "author_key_disagreements": []} for seat in contract.SEATS}
    reviews = {packet["packet_id"]: subjects.get(("calibration", packet["packet_id"]), {}) for packet in packets}
    for packet in packets:
        ident = packet["packet_id"]
        for seat, review in reviews[ident].items():
            summary = by_seat[seat]
            if review["eligible"] and packet["known_critical_defect"] and review["decision"] == "accepted":
                summary["critical_false_accepts"] += 1
            if review["usable"]:
                summary["usable"] += 1
                if review["decision"] == labels[ident]:
                    summary["author_key_agreement"] += 1
                else:
                    summary["author_key_disagreements"].append(ident)
    pairs = []
    passing = set()
    for seats in combinations(contract.SEATS, 2):
        agreements = 0
        usable = 0
        differences = []
        criterion_differences = []
        for ident, pair in reviews.items():
            first, second = (pair.get(seat) for seat in seats)
            if not (first and second and first["usable"] and second["usable"]):
                continue
            usable += 1
            agreements += first["decision"] == second["decision"]
            if _material_disagreement(first, second):
                differences.append(ident)
            differing_scores = {name: [first["scores"][name], second["scores"][name]]
                                for name in first["scores"] if first["scores"][name] != second["scores"][name]}
            if differing_scores:
                criterion_differences.append(dict(packet_id=ident, scores=differing_scores))
        fails = any(by_seat[s]["critical_false_accepts"] for s in seats) or usable - agreements > 1
        status = "fail" if fails else "pass" if usable == len(packets) else "inconclusive"
        if status == "pass":
            passing.add(frozenset(seats))
        pairs.append(dict(seats=list(seats), usable=usable, agreement=agreements, disagreements=differences,
                          criterion_differences=criterion_differences, status=status))
    statuses = {pair["status"] for pair in pairs}
    status = "fail" if "fail" in statuses else "pass" if statuses == {"pass"} else "inconclusive"
    possible = {config: sorted(case_id for case_id, assignment in manifest["review_pairs"].items()
                                if frozenset(assignment[config]) in passing)
                for config in contract.WORKERS}
    coverage = {} if status == "pass" else {"scope": "scored expansion requires a passing scope and authorized disposition"}
    return dict(status=status, seats=by_seat, pairs=pairs, eligible_configurations=possible,
                packet_reviews=reviews, coverage=coverage)


def _acceptance(review):
    return (review["decision"] == "accepted" and all(v == 2 for v in review["scores"].values())
            and review["material_defect"] is False and review["critical_defect"] is False and
            not review["unverified_requirements"])


def _controlled(workers, dataset, subjects, checks, calibration, routes):
    manifest = dataset["_manifest"]
    out = {}
    for row in workers:
        if row["cohort"] not in contract.CONTROLLED:
            continue
        ident = row["attempt_id"]
        check = _material_check(checks[ident], dataset["_case_checks"][row["case_id"]])
        seats = manifest["review_pairs"][row["case_id"]][row["configuration_id"]]
        reviews = subjects.get(("attempt", ident), {})
        pair = [reviews.get(seat) for seat in seats]
        judgeable = row["output_ref"] is not None
        complete = judgeable and all(item and item["usable"] for item in pair)
        eligible_pair = all(item and item["eligible"] for item in pair)
        raw_disagreement = bool(eligible_pair and _material_disagreement(*pair))
        conflict = any(item["eligible"] and item["decision"] == "accepted" for item in reviews.values()) and check == "fail"
        agreement = bool(complete and pair[0]["decision"] == pair[1]["decision"])
        decision = "unverified"
        reasons = []
        if check == "fail":
            decision = "rejected"
        elif not judgeable or not complete or raw_disagreement or check != "pass":
            if not judgeable:
                reasons.append("no judgeable output")
            if judgeable and not complete:
                reasons.append("missing or ineligible required review")
            if raw_disagreement:
                reasons.append("material review disagreement")
            if check != "pass":
                reasons.append("required verification unknown")
        elif all(_acceptance(item) for item in pair):
            decision = "accepted"
        elif all(item["decision"] == "rejected" for item in pair):
            decision = "rejected"
        else:
            reasons.append("required criterion or disposition evidence is incomplete")
        review_decision = decision
        if calibration != "pass" and check != "fail":
            decision = "unverified"
            reasons.append("controlled judgments are advisory without a passing calibration scope")
        out[ident] = dict(attempt_id=ident, decision=decision, review_decision=review_decision,
                          episode_status=row["status"], assigned=seats, reviews=reviews,
                          judgeable=judgeable, complete_pair=bool(complete), agreement=agreement,
                          eligible_pair=eligible_pair, raw_material_disagreement=raw_disagreement,
                          material_disagreement=bool(complete and raw_disagreement),
                          check_conflict=conflict, coverage=reasons)
    for row in workers:
        if row["corrects"] is None:
            continue
        primary = out[row["corrects"]]
        if (primary["decision"] != "rejected" or routes[row["attempt_id"]] != routes[row["corrects"]]
                or not _correction_supported(row, primary, dataset, checks[row["corrects"]])):
            verdict = out[row["attempt_id"]]
            if verdict["decision"] != "rejected":
                verdict["decision"] = "unverified"
            verdict["coverage"].append("no corroborated primary rejection on the same observed configuration")
    return out


def _artifact(dataset, ref):
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"} or not isinstance(ref["path"], str):
        return None
    return dataset["_artifacts"].get(ref["path"])


def _finding_ids(artifact, key):
    ids = artifact.get(key, []) if isinstance(artifact, dict) else None
    if isinstance(ids, list) and all(isinstance(ident, str) and ident for ident in ids):
        return set(ids)
    return None


def _correction_supported(row, primary, dataset, checks):
    packet = _artifact(dataset, row["correction_findings_ref"])
    if not isinstance(packet, dict):
        return False
    failed = {check["check_id"] for check in checks if check["required"] and check["result"] == "fail"}
    reported_checks = _finding_ids(packet, "failed_checks")
    reported_findings = _finding_ids(packet, "material_finding_ids")
    if (reported_checks is None or reported_findings is None or not reported_checks <= failed
            or not (reported_checks or reported_findings)):
        return False
    if not reported_findings:
        return True
    saved = {item["judgment_id"]: item for item in dataset["judgments"]}
    shared = set()
    for index, seat in enumerate(primary["assigned"]):
        review = primary["reviews"].get(seat)
        if not review or not review["usable"] or not review["material_defect"]:
            return False
        findings = _artifact(dataset, saved[review["judgment_id"]]["findings_ref"])
        ids = _finding_ids(findings, "material_finding_ids")
        if not ids:
            return False
        shared = ids if index == 0 else shared.intersection(ids)
    return reported_findings <= shared


def _chain(review, worker, dataset, source, *, allow_pi_convention=False):
    creators = worker["creator_models"]
    if not creators:
        return "unknown creator"
    members = review["members"]
    if members[0]["kind"] != "full" or members[-1]["output_ref"] != worker["output_ref"]:
        return "no full review through final revision"
    previous = None
    remaining = set()
    for index, member in enumerate(members):
        model = member["reviewer_model"]
        if model not in contract.ORDINARY_MODELS or model in creators:
            return "ineligible reviewer"
        evidence = _artifact(dataset, member["reviewer_evidence_ref"])
        if source.evidence_identity(evidence) != model:
            return "unbound reviewer identity"
        if len(members) > 1:
            receipt = _artifact(dataset, member["review_ref"])
            if not isinstance(receipt, dict) or receipt.get("output_ref") != member["output_ref"]:
                return "review does not bind its output"
            if member["output_ref"] != worker["output_ref"]:
                refs = receipt.get("creator_evidence_refs")
                if not isinstance(refs, list) or not refs:
                    return "unknown creator of earlier revision"
                earlier = [source.evidence_identity(_artifact(dataset, ref),
                                                    allow_pi_convention=allow_pi_convention) for ref in refs]
                if None in earlier or model in earlier:
                    return "ineligible or unverified reviewer for earlier revision"
        if previous:
            if (member["kind"] != "scoped" or member["base_output_ref"] != previous["output_ref"] or
                    instant(member["reviewed_at"]) < instant(previous["reviewed_at"])):
                return "noncontiguous review chain"
            ref = member["closure_ref"]
            closure = _artifact(dataset, ref)
            if (not closure or (review["review_id"], index) not in dataset["_proved_deltas"] or
                    receipt.get("reviewed_delta_ref") != closure["reviewed_delta_ref"] or
                    not closure["rechecked_criteria"] or any(
                        criterion not in contract.CRITERIA[worker["category"]]
                        for criterion in closure["rechecked_criteria"])):
                return "unverified reviewed diff or criteria"
            closed = set(closure["closed_finding_ids"])
            after = set(closure["remaining_finding_ids"])
            if not closed <= remaining or closed & after or remaining - closed - after:
                return "unreconciled review findings"
            remaining = after
        elif len(members) > 1:
            findings = receipt.get("open_finding_ids")
            if not isinstance(findings, list) or not all(isinstance(ident, str) and ident for ident in findings):
                return "unverified full review findings"
            remaining = set(findings)
        previous = member
    if remaining:
        return "unclosed findings"
    return None


def _ordinary_conflict(candidates, category):
    if any(review["unresolved_conflict"] for review in candidates):
        return True
    decisions = {review["material_defect"] or any(score < 2 for score in review["scores"].values())
                 for review in candidates if review["material_defect"] is not None and _all_scores(review, category)
                 and (review["material_defect"] or not review["unverified_requirements"])}
    return len(decisions) > 1


def _ordinary_review_usage(dataset, source, configs):
    paying_accounts = defaultdict(set)
    for config in configs.values():
        paying_accounts[config["harness"]].add(config["account_id"])
    intervals = defaultdict(set)
    responses = defaultdict(list)
    incomplete = set()
    per_bucket = defaultdict(dict)
    for review in dataset["ordinary_reviews"]:
        for member in review["members"]:
            evidence = _artifact(dataset, member["reviewer_evidence_ref"])
            rows = source.ordinary_review_rows(evidence)
            account = None
            if rows:
                possible_accounts = paying_accounts[rows[0]["harness"]]
                observed = evidence.get("account_id")
                if isinstance(observed, str) and observed in possible_accounts:
                    account = observed
                span = (instant(evidence["started_at"]), instant(evidence["ended_at"]))
                for candidate in {account} if account is not None else possible_accounts:
                    intervals[candidate].add(span)
            bucket = (review["attempt_id"], account)
            if not rows:
                incomplete.add(bucket)
            for row in rows:
                key = (row["harness"], row["response_id"])
                if key in source.charged_responses:
                    incomplete.add(bucket)
                else:
                    responses[key].append((bucket, row))
    for key, entries in responses.items():
        workers, accounts = (set(values) for values in zip(*(bucket for bucket, _ in entries)))
        worker = next(iter(workers)) if len(workers) == 1 else None
        account = next(iter(accounts)) if len(accounts) == 1 else None
        if worker is None or len(accounts) > 1:
            incomplete.update(bucket for bucket, _ in entries)
        per_bucket[worker, account][key] = [row for _, row in entries]
    usage = {(worker, account): source.summarize(per_bucket[worker, account], (worker, account) not in incomplete)
             for worker, account in sorted(set(per_bucket) | incomplete, key=repr)}
    return usage, intervals


def _ordinary_components(worker_ids, saved_usage):
    by_account = defaultdict(list)
    for (worker, account), usage in saved_usage.items():
        if worker in worker_ids:
            by_account[account].append(usage)
    components = []
    for account, samples in sorted(by_account.items(), key=lambda item: item[0] or ""):
        coverage = {"meters": "no attributable ordinary review meter",
                    "attempts": "saved response spans may overlap review records"}
        if account is None:
            coverage["account_id"] = "unverified paying account"
        components.append(dict(account_id=account, role="reviewer", attempts=None, meters=[],
                               usage=aggregate_usage(range(len(samples)), samples), coverage=coverage))
    return components


def _ordinary(workers, dataset, source, identities, configs, checks):
    grouped = _group(dataset["ordinary_reviews"], "attempt_id")
    output = []
    for worker in workers:
        if worker["cohort"] != "ordinary":
            continue
        ident = worker["attempt_id"]
        candidates = []
        gaps = []
        allow_pi_convention = configs[worker["configuration_id"]]["harness"] == "pi"
        for review in grouped[ident]:
            reason = _chain(review, worker, dataset, source, allow_pi_convention=allow_pi_convention)
            if reason:
                gaps.append(reason)
            else:
                candidates.append(review)
        chosen = max(candidates, key=lambda review: (
            review["designated"], instant(review["members"][-1]["reviewed_at"]), review["review_id"]
        ), default=None)
        decision = "unverified"
        check = _material_check(checks[ident])
        creator_verified = _worker_creator_verified(worker, dataset, identities, configs)
        review_eligible = bool(chosen and creator_verified)
        if check == "fail":
            decision = "rejected"
        elif not creator_verified:
            gaps.append("unbound worker creator identity")
        elif not chosen:
            gaps.append("missing eligible whole review")
        elif _ordinary_conflict(candidates, worker["category"]):
            gaps.append("contradictory review evidence")
        elif (check != "pass" or not _all_scores(chosen, worker["category"])
              or (chosen["unverified_requirements"] and not chosen["material_defect"])):
            gaps.append("required criterion or verification unknown")
        elif chosen["material_defect"] or any(value < 2 for value in chosen["scores"].values()):
            decision = "rejected"
        elif chosen["material_defect"] is False:
            decision = "accepted"
        else:
            gaps.append("material defect evidence unknown")
        output.append(dict(attempt_id=ident, task_id=worker["task_id"], category=worker["category"],
            configuration_id=worker["configuration_id"], decision=decision,
            episode_status=worker["status"], coverage=sorted(set(gaps)),
            review_eligible=review_eligible, review_id=chosen["review_id"] if chosen else None))
    return output


def _controlled_groups(workers, controlled, routes):
    out = defaultdict(list)
    pares = defaultdict(list)
    hyper = defaultdict(list)
    for worker in workers:
        ident = worker["attempt_id"]
        if ident not in controlled:
            continue
        result = controlled[ident]
        route = routes[ident]
        cohort = "correction" if worker["corrects"] else worker["cohort"]
        out[worker["category"], worker["configuration_id"], cohort, route].append(result)
        pair = tuple(sorted(result["assigned"]))
        if route[0] == "as_assigned":
            pares[worker["category"], worker["case_id"], cohort, pair].append(
                (worker["configuration_id"], result["decision"]))
        if worker["configuration_id"].startswith("hyper-"):
            hyper[pair].append(result)
    rows = []
    for (category, config, cohort, route), views in sorted(out.items(), key=lambda item: repr(item[0])):
        totals = {}
        for view in views:
            if not view["judgeable"]:
                continue
            for seat in view["assigned"]:
                entry = totals.setdefault(seat, dict(assigned=0, completed=0, accepted=0, rejected=0,
                                                      unverified=0, conflicting=0, missing=0))
                entry["assigned"] += 1
                scorer = view["reviews"].get(seat)
                if scorer is None:
                    entry["missing"] += 1
                else:
                    entry["completed"] += 1
                    entry[scorer["decision"]] += 1
                    entry["conflicting"] += (view["check_conflict"] and scorer["eligible"] and
                                             scorer["decision"] == "accepted")
        rows.append(dict(category=category, configuration_id=config, cohort=cohort,
            worker_route=_route_view(route),
            attempted=len(views), judgeable=sum(view["judgeable"] for view in views),
            eligible_pairs=sum(view["eligible_pair"] for view in views),
            complete_pairs=sum(view["complete_pair"] for view in views),
            agreements=sum(view["agreement"] for view in views),
            raw_material_disagreements=sum(view["raw_material_disagreement"] for view in views),
            material_disagreements=sum(view["material_disagreement"] for view in views),
            reviewers=totals))
    common = [dict(case_id=case_id, category=category, cohort=cohort, seats=list(seats),
                   configurations=sorted(outcomes), outcomes=dict(sorted(outcomes.items())),
                   attempted=len(outcomes), discordant=len(set(outcomes.values())) > 1)
              for (category, case_id, cohort, seats), values in sorted(pares.items())
              if len(outcomes := dict(values)) > 1]
    paired = []
    for seats, views in sorted(hyper.items()):
        paired.append(dict(seats=list(seats), attempted=len(views),
                           eligible_pairs=sum(v["eligible_pair"] for v in views),
                           complete_pairs=sum(v["complete_pair"] for v in views),
                           raw_material_disagreements=sum(v["raw_material_disagreement"] for v in views),
                           material_disagreements=sum(v["material_disagreement"] for v in views),
                           accepted_by_seat={seat: sum(
                               v["complete_pair"] and v["reviews"][seat]["decision"] == "accepted"
                               for v in views if seat in v["reviews"]) for seat in seats}))
    return dict(rows=rows, common_pair_cases=common, hyper_pairs=paired,
                limitation="Reviewer pairs depend on worker configuration; this is not a judge-independent ranking.")


def _ordinary_counts(rows):
    decisions = Counter(row["decision"] for row in rows)
    accepted_tasks = {row["task_id"] for row in rows if row["task_id"] and row["decision"] == "accepted"}
    gaps = Counter(reason for row in rows if row["decision"] == "unverified" for reason in row["coverage"])
    return dict(attempted=len(rows), review_eligible=sum(row["review_eligible"] for row in rows),
                accepted=len(accepted_tasks), accepted_episodes=decisions["accepted"],
                rejected=decisions["rejected"], unverified=decisions["unverified"],
                coverage=dict(sorted(gaps.items())))


def _ordinary_report(ordinary, attempts, configs, invoices, routes):
    groups = defaultdict(list)
    for row in ordinary:
        config, category = row["configuration_id"], row["category"]
        route = routes[row["attempt_id"]]
        for key in ((config, category, route), (config, None, route), (None, category, None)):
            groups[key].append(row)
    rows = [dict(configuration_id=config, category=category, worker_route=_route_view(route) if route else None,
                 **_ordinary_counts(subset))
            for (config, category, route), subset in sorted(groups.items(), key=lambda item: repr(item[0]))]
    report = dict(cohort=ORDINARY, rows=rows, overall=_ordinary_counts(ordinary))
    hyper_account = configs["hyper-kimi"]["account_id"]
    paid = [item for item in invoices if item["account_id"] == hyper_account and item["basis"] == "observed"]
    if len(paid) != 1:
        return report, dict(cohort=ORDINARY, invoice=None, accepted=None, attempted=None, review_eligible=None,
                            unverified=None, invoice_per_accepted_task=None,
                            coverage={"invoice": "one observed Hyper invoice period required"})
    invoice = paid[0]
    subset = []
    for row in ordinary:
        attempt = attempts[row["attempt_id"]]
        started = instant(attempt["started_at"])
        if configs[row["configuration_id"]]["account_id"] != hyper_account or not (
                instant(invoice["period_start"]) <= started < instant(invoice["period_end"])):
            continue
        ended = attempt["ended_at"]
        if row["decision"] == "accepted" and (
                not row["task_id"] or ended is None or instant(ended) > instant(invoice["period_end"])):
            row = {**row, "decision": "unverified", "coverage": row["coverage"] + [
                "missing distinct task identity or completion within invoice period"]}
        subset.append(row)
    counts = _ordinary_counts(subset)
    rate = invoice["amount"] / counts["accepted"] if counts["accepted"] else None
    return report, dict(cohort=ORDINARY, invoice=invoice, invoice_per_accepted_task=rate, **counts)


def _paired_cases(manifest, workers, controlled, routes):
    rows = {case["case_id"]: dict(case_id=case["case_id"], category=case["category"],
             configurations={config: dict(first=None, corrected=None, repeat=None) for config in contract.WORKERS})
            for case in manifest["cases"]}
    for worker in workers:
        ident = worker["attempt_id"]
        if ident not in controlled or worker["cohort"] == "pilot_only" or routes[ident][0] != "as_assigned":
            continue
        configuration = rows[worker["case_id"]]["configurations"][worker["configuration_id"]]
        key = "corrected" if worker["corrects"] else "repeat" if worker["cohort"] == "repeat" else "first"
        configuration[key] = controlled[ident]["decision"]
    return list(rows.values())


def _elapsed(row):
    return ((instant(row["ended_at"]) - instant(row["started_at"])).total_seconds()
            if row["ended_at"] is not None else None)


def _case_measurement(episodes, value):
    values = [value(row) for row in episodes]
    return sum(values) if all(v is not None for v in values) else None


def _measure_rows(workers, controlled, ordinary, allowances, usage_by_attempt, attempts, configs, routes,
                  ordinary_review_usage):
    groups = defaultdict(list)
    corrections = {row["corrects"]:row for row in workers if row["corrects"] is not None}
    for row in workers:
        if row["corrects"] is None:
            groups[row["category"], row["configuration_id"], row["cohort"], routes[row["attempt_id"]]].append(row)
    verdicts = {ident:view["decision"] for ident, view in controlled.items()}
    verdicts.update({row["attempt_id"]:row["decision"] for row in ordinary})
    output = []
    workflow = []
    judges = _group([row for row in attempts.values() if row["role"] == "judge"
                     and row["cohort"] != "calibration"], "judges")
    for (category, config, cohort, route), population in sorted(groups.items(), key=lambda item: repr(item[0])):
        first = [row["attempt_id"] for row in population]
        stages = ["first"]
        if cohort == "primary" and any(ident in corrections for ident in first):
            stages.append("corrected")
        for stage in stages:
            cases = [[row] for row in population]
            by_stage = first.copy()
            if stage == "corrected":
                for episodes, ident in zip(cases, first):
                    if ident in corrections:
                        episodes.append(corrections[ident])
                by_stage = [corrections[ident]["attempt_id"]
                            if ident in corrections and verdicts[ident] != "accepted" else ident for ident in first]
            selected = [row for episodes in cases for row in episodes]
            ids = [row["attempt_id"] for row in selected]
            counts = Counter(verdicts[ident] for ident in by_stage)
            first_accepted = sum(verdicts[ident] == "accepted" for ident in first)
            per_case_usage = [aggregate_usage([row["attempt_id"] for row in episodes], usage_by_attempt)
                              for episodes in cases]
            def summarize(value):
                return measurements([_case_measurement(episodes, value) for episodes in cases])
            components = defaultdict(list)
            for ident in ids:
                for row in (attempts[ident], *judges.get(ident, ())):
                    account = configs[row["configuration_id"]]["account_id"]
                    components[account, attempt_role(row)].append(row["attempt_id"])
            workflow.append(dict(category=category, configuration_id=config, cohort=cohort, outcome_basis=stage,
                worker_route=_route_view(route),
                components=[dict(account_id=account, role=role, attempts=len(members),
                    usage=aggregate_usage(members, usage_by_attempt),
                    meters=allowances.results(members, counts["accepted"]))
                    for (account, role), members in sorted(components.items())]
                    + _ordinary_components(set(ids), ordinary_review_usage)))
            for meter in allowances.results(ids, counts["accepted"]):
                output.append(dict(category=category, configuration_id=config, cohort=cohort, outcome_basis=stage,
                    worker_route=_route_view(route),
                    attempted=len(first), accepted_first=first_accepted,
                    accepted_after_correction=counts["accepted"] if stage == "corrected" else None,
                    unverified=counts["unverified"],
                    episode_statuses=dict(sorted(Counter(row["status"] for row in selected).items())),
                    usage=aggregate_usage(ids, usage_by_attempt),
                    usage_distribution={column: measurements([case[column]["value"] for case in per_case_usage])
                                        for column in per_case_usage[0]},
                    elapsed_seconds=summarize(_elapsed),
                    intervention_minutes=summarize(lambda row: row["intervention_minutes"]),
                    quota_blocked_seconds=summarize(lambda row: row["quota_blocked_seconds"]), **meter))
    return output, workflow


def build(conn, dataset: dict) -> dict:
    """Compute the report on one consistent, read-only index snapshot."""
    manifest = dataset["_manifest"]
    read = IndexedEvidence(conn, dataset["decoder_commit"])
    bindings = _group(dataset["sessions"], "attempt_id")
    with read_snapshot(conn):
        usage, identities, selections = read.measure(dataset["attempts"], bindings)
        attempts, configs, subjects = _context(dataset, identities)
        checks = _group(dataset["checks"], "attempt_id")
        workers = [row for row in attempts.values() if row["role"] == "worker"]
        routes = {row["attempt_id"]: _worker_route(configs[row["configuration_id"]], selections[row["attempt_id"]])
                  for row in workers}
        calibration = _calibration(manifest, subjects, dataset["_author_labels"])
        controlled = _controlled(workers, dataset, subjects, checks, calibration["status"], routes)
        ordinary = _ordinary(workers, dataset, read, identities, configs, checks)
        ordinary_review_usage, ordinary_intervals = _ordinary_review_usage(dataset, read, configs)
    ordinary_coverage, invoice_yield = _ordinary_report(ordinary, attempts, configs, dataset["invoices"], routes)
    allowance = Allowance(dataset, attempts, configs, ordinary_intervals)
    accounts = allowance.account_rows()
    measure_rows, workflow = _measure_rows(workers, controlled, ordinary, allowance, usage, attempts, configs, routes,
                                           ordinary_review_usage)
    judges = defaultdict(list)
    for ident, row in attempts.items():
        if row["role"] == "judge":
            phase = "calibration" if row["cohort"] == "calibration" else "controlled"
            judges[configs[row["configuration_id"]]["account_id"], phase].append(ident)
    return dict(schema_version=2, inputs={
        "dataset_sha256": dataset["_dataset_sha256"], "cases_sha256": dataset["cases_ref"]["sha256"],
        "obs_commit":dataset["obs_commit"], "decoder_commit":dataset["decoder_commit"],
    }, calibration=calibration,
        rows=measure_rows, workflow_allowance=workflow,
        unallocated_ordinary_review_usage=_ordinary_components({None}, ordinary_review_usage),
        paired_cases=_paired_cases(manifest, workers, controlled, routes),
        worker_routes={ident: dict(**_route_view(route), configuration_id=attempts[ident]["configuration_id"],
                                  requested={key: configs[attempts[ident]["configuration_id"]][key + "_requested"]
                                             for key in ("model", "effort")})
                       for ident, route in routes.items()},
        controlled_review_coverage=_controlled_groups(workers, controlled, routes),
        controlled_reviews=list(controlled.values()), ordinary_reviews=ordinary,
        ordinary_review_coverage=ordinary_coverage, ordinary_work_yield=invoice_yield,
        account_usage=accounts, invoices=dataset["invoices"], coverage=dataset["coverage"],
        overhead=[dict(account_id=account, phase=phase, attempts=len(ids),
                       outcomes=dict(sorted(Counter(attempts[i]["status"] for i in ids).items())),
                       elapsed_seconds=measurements([_elapsed(attempts[i]) for i in ids]),
                       intervention_minutes=measurements([attempts[i]["intervention_minutes"] for i in ids]),
                       quota_blocked_seconds=measurements([attempts[i]["quota_blocked_seconds"] for i in ids]),
                       usage=aggregate_usage(ids, usage)) for (account, phase), ids in sorted(judges.items())],
        attempt_usage=usage)


def _display(value):
    return "unknown" if value is None else str(value)


def _display_model(pair):
    model = _display(pair["model"])
    return f"{model} [{pair['model_basis']}]" if pair["model_basis"] == "convention" else model


def _display_route(row):
    route = row["worker_route"]
    if route["status"] == "as_assigned":
        return row["configuration_id"]
    selections = ", ".join(f"{_display_model(pair)} at {_display(pair['effort'])}"
                           for pair in route["observed"])
    return f"{row['configuration_id']} ({route['status']}, {selections or 'no observation'})"


def render(report: dict) -> str:
    lines = ["Hyper/Pi trial", f"Calibration {report['calibration']['status']}"]
    for pair in report["calibration"]["pairs"]:
        seats = " + ".join(pair["seats"])
        lines.append(f"  {seats}  {pair['agreement']}/{pair['usable']} agree  {pair['status']}")
    lines.append("Worker allowance by category, cohort and pool")
    for row in report["rows"]:
        accepted = row["accepted_after_correction"] if row["outcome_basis"] == "corrected" else row["accepted_first"]
        lines.append(f"  {_display_route(row)}  {row['category']}  {row['cohort']}  "
                     f"{row['outcome_basis']}  accepted {accepted}/{row['attempted']}  "
                     f"unverified {row['unverified']}  U {_display(row['U'])} / Q {_display(row['Q'])}")
    lines.append("Controlled reviewer coverage")
    for row in report["controlled_review_coverage"]["rows"]:
        lines.append(f"  {_display_route(row)}  {row['category']}  {row['cohort']}  "
                     f"complete pairs {row['complete_pairs']}/{row['judgeable']}  "
                     f"material disagreements {row['material_disagreements']}")
    lines.append(report["controlled_review_coverage"]["limitation"])
    lines.append("Ordinary work, single review")
    for row in report["ordinary_review_coverage"]["rows"]:
        if row["configuration_id"] is not None and row["category"] is None:
            lines.append(f"  {_display_route(row)}  reviewed {row['review_eligible']}/{row['attempted']}  "
                         f"accepted {row['accepted']}  unverified {row['unverified']}")
    outcome = report["ordinary_work_yield"]
    rate = outcome["invoice_per_accepted_task"]
    lines.append(f"  accepted billed tasks {_display(outcome['accepted'])}  "
                 f"invoice per accepted task {'unknown' if rate is None else f'USD {rate:.2f}'}")
    return "\n".join(lines)
