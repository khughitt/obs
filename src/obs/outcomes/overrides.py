"""Count flow-run closes by user arm override or non-verified last gate, per UTC week and project.

Reads `task_records` and `task_events` from the index read-only; writes nothing.
`blocked_overrides` counts flow-run tasks (at least one `gate:` event recorded before the
override) closed with an `arm: flow-default ... override` note; `start_overrides` counts
closed tasks whose override preceded any flow gate (kept out of flow from the start);
`ungated` counts flow-run closes (with at least one gate past `scoped`) without a
`flow-default` override covering the last gate whose last gate before close is not
`verified`, excluding valid document closes (`closeout: document` after `designed`) and
closes covered by a non-lane parent's combined review (`gate: verified` or accepted
`review: impl` at or after the child's last gate). Non-`flow-default` overrides increment
`coverage.other_trial_overrides` and remain visible in `ungated` when unverified.
"""

import collections
import datetime
import json

MIN_EVIDENCE = 12
DEFAULT_TRIAL = "flow-default"
PAST_SCOPED = frozenset({"designed", "planned", "implementing", "verified"})


def _utc_day(at_ms: int) -> datetime.date:
    return datetime.datetime.fromtimestamp(at_ms / 1000, tz=datetime.timezone.utc).date()


def _iso_utc(at_ms: int) -> str:
    return datetime.datetime.fromtimestamp(at_ms / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_week(at_ms: int) -> tuple[datetime.date, datetime.date]:
    day = _utc_day(at_ms)
    start = day - datetime.timedelta(days=day.weekday())
    return start, start + datetime.timedelta(days=6)


def _within(at_ms: int, since_ms: int | None, until_ms: int | None) -> bool:
    return (since_ms is None or at_ms >= since_ms) and (until_ms is None or at_ms < until_ms)


def _parent_review_times(tasks: dict, events_by_task: dict) -> dict[str, int]:
    """Latest combined-review acceptance or verified-gate timestamp per non-lane present task."""
    reviewed = {}
    for task_id, task in tasks.items():
        if task["lane"] or task["missing_since_ms"] is not None:
            continue
        latest = None
        for _, at_ms, kind, state, detail in events_by_task.get(task_id, ()):
            if kind == "gate" and state == "verified":
                latest = at_ms if latest is None or at_ms > latest else latest
            elif kind == "review" and state == "accept" and detail:
                if json.loads(detail).get("artifact") == "impl":
                    latest = at_ms if latest is None or at_ms > latest else latest
        if latest is not None:
            reviewed[task_id] = latest
    return reviewed


def report(conn, since_ms: int | None = None, project: str | None = None, *,
           until_ms: int | None = None) -> dict:
    """Per UTC Monday week and project counts and task entries for flow overrides and ungated closes."""
    if since_ms is not None and until_ms is not None and until_ms <= since_ms:
        raise ValueError("until must be after since")

    tasks = {
        row[0]: {
            "project": row[1], "parent": row[2], "lane": bool(row[3]),
            "missing_since_ms": row[4], "evidence_version": row[5],
        }
        for row in conn.execute(
            "SELECT task_id, project, parent, lane, missing_since_ms, evidence_version FROM task_records"
        )
    }
    events_by_task: dict[str, list] = collections.defaultdict(list)
    for row in conn.execute(
        "SELECT task_id, note_index, at_ms, kind, state, detail FROM task_events "
        "WHERE kind IN ('close', 'gate', 'arm_override', 'closeout', 'review') "
        "ORDER BY task_id, note_index"
    ):
        events_by_task[row[0]].append(row[1:])

    parent_reviews = _parent_review_times(tasks, events_by_task)

    buckets: dict[tuple[datetime.date, datetime.date], dict[str, dict[str, list]]] = collections.defaultdict(
        lambda: collections.defaultdict(lambda: {"blocked_overrides": [], "ungated": [], "start_overrides": []})
    )
    closed_tasks = 0
    flow_run_closes = 0
    stale_records = 0
    missing_records = 0
    covered_by_parent = 0
    document_closes = 0
    other_trial_overrides = 0

    for task_id in sorted(tasks):
        task = tasks[task_id]
        if project is not None and task["project"] != project:
            continue
        evs = events_by_task.get(task_id, ())
        closes = [(idx, at_ms) for idx, at_ms, kind, state, _ in evs if kind == "close" and state == "done"]
        if not closes or not any(_within(at_ms, since_ms, until_ms) for _, at_ms in closes):
            continue
        if task["missing_since_ms"] is not None:
            missing_records += 1
            continue
        closed_tasks += 1
        if task["evidence_version"] < MIN_EVIDENCE:
            stale_records += 1

        by_week: dict[tuple[datetime.date, datetime.date], list] = collections.defaultdict(list)
        for close_idx, close_ms in closes:
            by_week[_utc_week(close_ms)].append((close_idx, close_ms))

        for week_key in sorted(by_week):
            week_closes = by_week[week_key]
            in_win = [(idx, at_ms) for idx, at_ms in week_closes if _within(at_ms, since_ms, until_ms)]
            if not in_win:
                continue
            first_in_idx = in_win[0][0]
            anchor_idx, anchor_ms = in_win[-1]
            episode_start = max(
                (idx for idx, _, kind, state, _ in evs
                 if kind == "close" and state is not None and idx < first_in_idx),
                default=-1,
            )

            gates_before = [(idx, at_ms, state) for idx, at_ms, kind, state, _ in evs
                            if kind == "gate" and idx < anchor_idx]
            all_overrides = [(idx, at_ms, state, json.loads(detail)["reason"])
                             for idx, at_ms, kind, state, detail in evs
                             if kind == "arm_override" and episode_start < idx < anchor_idx]
            default_overrides = [item for item in all_overrides if item[2] == DEFAULT_TRIAL]
            if any(item[2] != DEFAULT_TRIAL for item in all_overrides):
                other_trial_overrides += 1
            last_default_override_idx = max(
                (idx for idx, _, kind, state, _ in evs
                 if kind == "arm_override" and state == DEFAULT_TRIAL and idx < anchor_idx),
                default=-1,
            )

            has_past_scoped = any(state in PAST_SCOPED for _, _, state in gates_before)
            entered_before_override = bool(default_overrides) and any(
                g_idx < default_overrides[-1][0] for g_idx, _, _ in gates_before
            )
            if has_past_scoped or entered_before_override:
                flow_run_closes += 1

            if default_overrides:
                _, last_ov_ms, _, last_reason = default_overrides[-1]
                entry = {
                    "task_id": task_id,
                    "close_ms": anchor_ms,
                    "closed_at": _iso_utc(anchor_ms),
                    "last_gate": gates_before[-1][2] if gates_before else None,
                    "override_at_ms": last_ov_ms,
                    "override_at": _iso_utc(last_ov_ms),
                    "reason": last_reason,
                    "reasons": [reason for _, _, _, reason in default_overrides],
                }
                bucket_key = "blocked_overrides" if entered_before_override else "start_overrides"
                buckets[week_key][task["project"]][bucket_key].append(entry)
            elif (
                has_past_scoped
                and gates_before[-1][2] != "verified"
                and last_default_override_idx < gates_before[-1][0]
            ):
                last_gate_idx, last_gate_ms, last_gate = gates_before[-1]
                has_doc_closeout = last_gate == "designed" and any(
                    kind == "closeout" and state == "document" and last_gate_idx < idx < anchor_idx
                    for idx, _, kind, state, _ in evs
                )
                if has_doc_closeout:
                    document_closes += 1
                else:
                    parent_ms = parent_reviews.get(task["parent"]) if task["parent"] else None
                    if parent_ms is not None and parent_ms >= last_gate_ms:
                        covered_by_parent += 1
                    else:
                        buckets[week_key][task["project"]]["ungated"].append({
                            "task_id": task_id,
                            "close_ms": anchor_ms,
                            "closed_at": _iso_utc(anchor_ms),
                            "last_gate": last_gate,
                        })

    since_day = _utc_day(since_ms) if since_ms is not None else None
    until_day = _utc_day(until_ms - 1) if until_ms is not None else None

    weeks = []
    blocked_projects, ungated_projects, start_projects = set(), set(), set()
    total_blocked = total_ungated = total_start = 0

    for week_start, week_end in sorted(buckets):
        proj_rows = []
        w_blocked = w_ungated = w_start = 0
        w_b_proj, w_u_proj, w_s_proj = set(), set(), set()
        for proj in sorted(buckets[(week_start, week_end)]):
            groups = buckets[(week_start, week_end)][proj]
            b = sorted(groups["blocked_overrides"], key=lambda r: (r["close_ms"], r["task_id"]))
            u = sorted(groups["ungated"], key=lambda r: (r["close_ms"], r["task_id"]))
            s = sorted(groups["start_overrides"], key=lambda r: (r["close_ms"], r["task_id"]))
            proj_rows.append({
                "project": proj,
                "counts": {"blocked_overrides": len(b), "ungated": len(u), "start_overrides": len(s)},
                "blocked_overrides": b,
                "ungated": u,
                "start_overrides": s,
            })
            w_blocked += len(b)
            w_ungated += len(u)
            w_start += len(s)
            if b:
                w_b_proj.add(proj)
                blocked_projects.add(proj)
            if u:
                w_u_proj.add(proj)
                ungated_projects.add(proj)
            if s:
                w_s_proj.add(proj)
                start_projects.add(proj)
        total_blocked += w_blocked
        total_ungated += w_ungated
        total_start += w_start
        partial = bool((since_day is not None and week_start < since_day)
                       or (until_day is not None and week_end > until_day))
        weeks.append({
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "partial": partial,
            "counts": {
                "blocked_overrides": w_blocked,
                "blocked_override_projects": len(w_b_proj),
                "ungated": w_ungated,
                "ungated_projects": len(w_u_proj),
                "start_overrides": w_start,
                "start_override_projects": len(w_s_proj),
            },
            "projects": proj_rows,
        })

    return {
        "evidence": "inferred",
        "window": {
            "since": since_day.isoformat() if since_day is not None else None,
            "until": until_day.isoformat() if until_day is not None else None,
            "project": project,
            "week_rule": "utc_monday",
        },
        "coverage": {
            "closed_tasks": closed_tasks,
            "flow_run_closes": flow_run_closes,
            "covered_by_parent": covered_by_parent,
            "document_closes": document_closes,
            "other_trial_overrides": other_trial_overrides,
            "missing_records": missing_records,
            "stale_records": stale_records,
        },
        "totals": {
            "blocked_overrides": total_blocked,
            "blocked_override_projects": len(blocked_projects),
            "ungated": total_ungated,
            "ungated_projects": len(ungated_projects),
            "start_overrides": total_start,
            "start_override_projects": len(start_projects),
        },
        "weeks": weeks,
    }


def _flat_reasons(reasons: list[str]) -> str:
    return " | ".join(" ".join(text.split()) for text in reasons)


def render(found: dict) -> str:
    """Human-readable summary of `report`: totals, coverage and per-week/project task lines."""
    window, totals, coverage = found["window"], found["totals"], found["coverage"]
    span = f"{window['since'] or '*'}..{window['until'] or '*'}"
    lines = [
        f"outcomes overrides evidence={found['evidence']} window={span} "
        f"project={window['project'] or 'all'} week_rule={window['week_rule']}",
        f"totals: blocked_overrides={totals['blocked_overrides']} ({totals['blocked_override_projects']} projects) "
        f"ungated={totals['ungated']} ({totals['ungated_projects']} projects) "
        f"start_overrides={totals['start_overrides']} ({totals['start_override_projects']} projects)",
        f"coverage: closed_tasks={coverage['closed_tasks']} flow_run_closes={coverage['flow_run_closes']} "
        f"covered_by_parent={coverage['covered_by_parent']} document_closes={coverage['document_closes']} "
        f"other_trial_overrides={coverage['other_trial_overrides']} missing_records={coverage['missing_records']} "
        f"stale_records={coverage['stale_records']}",
    ]
    if coverage["stale_records"]:
        lines.append(f"warning: {coverage['stale_records']} closed task records indexed before "
                     f"evidence_version {MIN_EVIDENCE}; run obs index")
    if not found["weeks"]:
        lines.append("none")
        return "\n".join(lines)
    for week in found["weeks"]:
        tag = " (partial)" if week["partial"] else ""
        for proj in week["projects"]:
            counts = proj["counts"]
            lines.append(
                f"week {week['week_start']}..{week['week_end']}{tag}  {proj['project']}: "
                f"blocked={counts['blocked_overrides']} ungated={counts['ungated']} "
                f"start={counts['start_overrides']}"
            )
            for item in proj["blocked_overrides"]:
                lines.append(
                    f"  blocked {item['task_id']} ({item['closed_at'][:10]}, "
                    f"last_gate={item['last_gate'] or '-'}): {_flat_reasons(item['reasons'])}"
                )
            for item in proj["ungated"]:
                lines.append(
                    f"  ungated {item['task_id']} ({item['closed_at'][:10]}, last_gate={item['last_gate']})"
                )
            for item in proj["start_overrides"]:
                lines.append(
                    f"  start {item['task_id']} ({item['closed_at'][:10]}): {_flat_reasons(item['reasons'])}"
                )
    return "\n".join(lines)
