"""Pure read-time fold of eval verdicts into series, versions, flags and pretty tables."""

from collections import Counter
from datetime import datetime, timezone


def _parse_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _value_key(value: object) -> tuple:
    if type(value) is bool:
        return ("bool", value)
    if type(value) in (int, float):
        return ("num", value)
    return ("str", value)


def _values_equal(left: object, right: object) -> bool:
    return _value_key(left) == _value_key(right)


def _fold_version(version_key: frozenset[str] | None, indexed_rows: list[tuple[int, dict]]) -> dict:
    # Sort rows: undated first, then parsed UTC instant ascending, ledger index breaking ties.
    ordered_rows = sorted(
        indexed_rows,
        key=lambda item: (
            0 if item[1]["judged_at"] is None else 1,
            _parse_utc(item[1]["judged_at"]) or datetime.min.replace(tzinfo=timezone.utc),
            item[0],
        ),
    )

    rows: list[dict] = []
    answered_rows: list[dict] = []
    for _index, verdict in ordered_rows:
        answer_obj = verdict["answer"]
        if "insufficient" in answer_obj:
            matches = None
        else:
            matches = _values_equal(answer_obj["value"], verdict["expected"]["value"])
        row = {
            "answer": answer_obj,
            "matches": matches,
            "judge": verdict["judge"]["identity"],
            "judged_at": verdict["judged_at"],
            "targets": [ref["ref"] for ref in verdict["evidence"]["refs"] if ref["role"] == "target"],
        }
        rows.append(row)
        if "value" in answer_obj:
            answered_rows.append(row)

    flags: list[str] = []
    if answered_rows:
        latest = answered_rows[-1]
        answer = latest["answer"]["value"]
        matches = latest["matches"]
        if version_key is not None and len({_value_key(r["answer"]["value"]) for r in answered_rows}) > 1:
            flags.append("disagreement")
    else:
        answer = None
        matches = None
        flags.append("no answer")

    if version_key is None:
        date = None
        ordered = False
        flags.append("version unknown")
        version_list = None
    else:
        version_list = sorted(version_key)
        declared_dates = {
            verdict["subject"]["version_at"]
            for _idx, verdict in indexed_rows
            if "version_at" in verdict["subject"]
        }
        if len(declared_dates) == 1:
            date = next(iter(declared_dates))
            ordered = True
        else:
            date = None
            ordered = False
            flags.append("unordered")

    return {
        "version": version_list,
        "date": date,
        "ordered": ordered,
        "answer": answer,
        "matches": matches,
        "flags": flags,
        "rows": rows,
    }


def _fold_series(series_key: tuple[str, str, str, str, str], indexed_rows: list[tuple[int, dict]],
                 *, case_changed: bool) -> dict:
    project, case_id, digest, subject_name, ev_class = series_key
    by_version: dict[frozenset[str] | None, list[tuple[int, dict]]] = {}
    for item in indexed_rows:
        ver = item[1]["subject"]["version"]
        key = None if ver is None else frozenset(ver)
        by_version.setdefault(key, []).append(item)

    folded_versions = [_fold_version(key, items) for key, items in by_version.items()]

    # Shared agreed dates across distinct versions in the same series are unordered.
    date_counts = Counter(ver["date"] for ver in folded_versions if ver["ordered"] and ver["date"] is not None)
    for ver in folded_versions:
        if ver["ordered"] and date_counts[ver["date"]] > 1:
            ver["ordered"] = False
            if "unordered" not in ver["flags"]:
                ver["flags"].append("unordered")

    ordered_vers = sorted(
        (ver for ver in folded_versions if ver["ordered"]),
        key=lambda item: _parse_utc(item["date"]),
    )
    unordered_vers = [ver for ver in folded_versions if not ver["ordered"] and ver["version"] is not None]
    unknown_vers = [ver for ver in folded_versions if ver["version"] is None]

    prev_answered = None
    for ver in ordered_vers:
        if ver["answer"] is None:
            continue
        if prev_answered is not None and not _values_equal(ver["answer"], prev_answered["answer"]):
            ver["flags"].append("changed")
            if prev_answered["matches"] is True and ver["matches"] is False:
                ver["flags"].append("regression")
        prev_answered = ver

    series_obj = {
        "project": project,
        "case": case_id,
        "digest": digest,
        "subject": subject_name,
        "class": ev_class,
        "versions": [*ordered_vers, *unordered_vers, *unknown_vers],
    }
    if case_changed:
        series_obj["case_changed"] = True
    return series_obj


def fold(verdicts: list[dict], *, project: str | None = None, case: str | None = None,
         subject: str | None = None) -> dict:
    """Fold ledger verdicts into series, versions and flags with no stored derived state."""
    filtered: list[tuple[int, dict]] = []
    for index, verdict in enumerate(verdicts):
        if project is not None and verdict["case"]["project"] != project:
            continue
        if case is not None and verdict["case"]["id"] != case:
            continue
        if subject is not None and verdict["subject"]["name"] != subject:
            continue
        filtered.append((index, verdict))

    # A case's first-seen digest, over the whole ledger so filters never move the marker, is
    # the baseline; every series on a later digest of the same (project, case) is case_changed,
    # whatever its subject name or evidence class.
    baseline: dict[tuple[str, str], str] = {}
    for verdict in verdicts:
        baseline.setdefault((verdict["case"]["project"], verdict["case"]["id"]), verdict["case"]["digest"])

    # Group by (project, case, subject, class) in first-appearance order so digest changes
    # inside one group appear consecutively.
    groups: dict[tuple[str, str, str, str], dict[str, list[tuple[int, dict]]]] = {}
    for index, verdict in filtered:
        group_key = (
            verdict["case"]["project"],
            verdict["case"]["id"],
            verdict["subject"]["name"],
            verdict["evidence"]["class"],
        )
        digest = verdict["case"]["digest"]
        groups.setdefault(group_key, {}).setdefault(digest, []).append((index, verdict))

    series_list: list[dict] = []
    for (proj, case_id, subj, ev_class), by_digest in groups.items():
        for digest, items in by_digest.items():
            series_list.append(
                _fold_series((proj, case_id, digest, subj, ev_class), items,
                             case_changed=digest != baseline[(proj, case_id)]))

    return {"lines": len(verdicts), "series": series_list}


def _format_answer(answer: dict) -> str:
    if "insufficient" in answer:
        return f"insufficient: {answer['insufficient']}"
    value = answer["value"]
    if type(value) is bool:
        return "true" if value else "false"
    return str(value)


def render(report: dict) -> str:
    """Render a folded eval listing report as one text block per series."""
    lines = [f"lines={report['lines']} series={len(report['series'])}"]
    for series in report["series"]:
        header = (
            f"{series['project']}/{series['case']}  subject={series['subject']}  "
            f"class={series['class']}  digest={series['digest'][:12]}"
        )
        if series.get("case_changed"):
            header += "  [case changed]"
        lines.append("")
        lines.append(header)
        for ver in series["versions"]:
            ver_label = ", ".join(ver["version"]) if ver["version"] is not None else "version unknown"
            date_label = ver["date"] or "-"
            if ver["answer"] is None:
                ans_label = "no answer"
            else:
                ans_val = "true" if type(ver["answer"]) is bool and ver["answer"] else (
                    "false" if type(ver["answer"]) is bool else str(ver["answer"]))
                match_label = "match" if ver["matches"] else "miss"
                ans_label = f"{ans_val} ({match_label})"
            flags_label = f"  [{', '.join(ver['flags'])}]" if ver["flags"] else ""
            lines.append(f"  {ver_label}  date={date_label}  {ans_label}{flags_label}")
            for row in ver["rows"]:
                ts = row["judged_at"] or "-"
                ans = _format_answer(row["answer"])
                if row["matches"] is not None:
                    ans += " (match)" if row["matches"] else " (miss)"
                targets = f"  targets={', '.join(row['targets'])}" if row["targets"] else ""
                lines.append(f"    {ts}  {ans}  judge={row['judge']}{targets}")
    return "\n".join(lines)
