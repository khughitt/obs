"""Lore context comparison: capture, seal and replay of dated window receipts.

`obs report lore-context` captures one closed UTC window into a private, versioned receipt
of pseudonymous per-session numeric rows (`_lore_deliveries`), replays a receipt without the
index or native stores, seals a verified before receipt's threshold, and pairs an after
capture with its sealed before receipt. The dashboard renders the same replay.

The launch verdict per named project, harness and role uses integers only: K measured of N
assigned eligible launches; evaluable when the inventory is fresh and complete, K >= 5 and
5K >= 4N; a breach when sum(F + H) > threshold * K. Comparison-estimated tokens are summed
bytes divided by four before rounding: a fixed scale shared by both windows, unlike
usage-trend's moving output-derived ratio.
"""

from collections import Counter, defaultdict
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess

from obs import decoder
from obs.reports import _lore_deliveries as deliveries

__all__ = ["ReceiptError", "capture", "check_input", "compare", "decoder_reader", "digest", "dumps", "load", "load_seal",
           "report", "render", "revisions", "seal", "write"]

RECEIPT = "lore-context-receipt/1"
SEAL = "lore-context-seal/1"
INPUT = "lore-context-input/1"
REVISION = "lore-context/1"
MIN_MEASURED = 5
BYTES_PER_TOKEN = 4
PROJECTION_STATUSES = ("unknown", "supported", "unsupported", "inconclusive")
INPUT_KEYS = {"schema", "role", "routes", "sources", "cutovers", "band_root", "projection", "threshold",
              "corrects"}


class ReceiptError(ValueError):
    """An input, receipt or seal that cannot be used, named rather than repaired."""


def dumps(value) -> str:
    """The canonical serialization a receipt or seal is stored and digested in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def _check(condition, message):
    if not condition:
        raise ReceiptError(message)


def check_input(value):
    """The private capture input: route set, sources, cutovers, projection and threshold."""
    _check(isinstance(value, dict) and value.get("schema") == INPUT, f"capture input must be {INPUT}")
    _check(set(value) <= INPUT_KEYS, f"unknown capture input keys: {sorted(set(value) - INPUT_KEYS)}")
    _check(value.get("role") in ("before", "after"), "capture input role must be before or after")
    threshold = value.get("threshold") or {}
    _check(type(threshold.get("bytes")) is int and threshold["bytes"] > 0, "threshold.bytes must be a positive integer")
    projection = value.get("projection") or {}
    _check(projection.get("status") in PROJECTION_STATUSES, "projection.status is missing or unknown")
    _check(projection["status"] != "unknown" or bool(projection.get("reason")),
           "an unknown projection needs a reason")
    _check(value.get("routes") == "unknown" or isinstance(value.get("routes"), list),
           "routes must be a list or 'unknown'")
    for cutover in value.get("cutovers") or []:
        _check(isinstance(cutover, dict) and isinstance(cutover.get("at_ms"), int) and cutover.get("evidence")
               and cutover.get("kind") in ("selected", "reverted") and isinstance(cutover.get("harness"), str)
               and isinstance(cutover.get("home"), str) and "/" not in cutover["home"],
               "each cutover needs harness, home (a directory name), kind selected|reverted, at_ms and evidence")
    _check(value.get("band_root") is None or isinstance(value["band_root"], str), "band_root must be a path")
    _check(value.get("corrects") is None or isinstance(value["corrects"], str) and len(value["corrects"]) == 64,
           "corrects must name a predecessor receipt digest")
    return value


def decoder_reader(client):
    """Per-file native delivery facts over one open `IndexClient`."""
    return deliveries.decoder_reader(client)


def _pseudonym(harness, session_id):
    return hashlib.sha256(f"{harness}:{session_id}".encode()).hexdigest()[:16]


def exposure(record, cutovers):
    """`static`, `selected`, `reverted` or `mixed` (a cutover inside the session) for one session,
    from the capture input's dated cutovers on its harness home; static when none applies."""
    own = sorted((c for c in cutovers if c["harness"] == record["harness"] and c["home"] == record["home"]),
                 key=lambda c: c["at_ms"])
    start, end = record["start_ms"], record["end_ms"]
    if start is None or end is None:
        return "unverified"
    if any(start < c["at_ms"] <= end for c in own):
        return "mixed"
    applied = [c for c in own if c["at_ms"] <= start]
    return "static" if not applied else applied[-1]["kind"]


def _public_row(record, cutovers):
    row = {key: record.get(key) for key in ("harness", "home", "project", "role", "model", "task", "exclusion",
                                            "launch", "deliveries", "channels", "classification", "reasons",
                                            "global_parts", "inherited_pieces", "lore_reads")}
    row["id"] = _pseudonym(record["harness"], record["session_id"])
    row["start_day"] = None if record["start_ms"] is None else record["start_ms"] // 86_400_000
    row["exposure"] = exposure(record, cutovers)
    return row


def _private_input(capture_input):
    """The capture input as a receipt holds it: no host path, only that a Band root was read."""
    return {**capture_input, "band_root": None if capture_input.get("band_root") is None else "configured"}


def _completeness(conn, inventory, records, until_ms, failures):
    last = conn.execute("SELECT MAX(started_ms), MAX(finished_ms) FROM index_runs WHERE complete = 1").fetchone()
    fresh = last[0] is not None and last[0] >= until_ms
    by_harness = {}
    for harness in sorted({row["harness"] for row in inventory} | set(failures)):
        rows = [row for row in inventory if row["harness"] == harness]
        eligible = [row for row in rows if row["exclusion"] is None]
        missing = sum(row["missing_since_ms"] is not None for row in eligible)
        unread = sum("native_unread" in r["reasons"] for r in records if r["harness"] == harness and r["reasons"])
        by_harness[harness] = {"sessions": len(rows), "eligible": len(eligible), "files_missing": missing,
                               "native_unread": unread, "native_failed": failures.get(harness, 0),
                               "complete": fresh and not missing and not failures.get(harness)}
    return {"index_complete_run_started_ms": last[0], "index_complete_run_finished_ms": last[1],
            "fresh": fresh, "harnesses": by_harness}


def capture(conn, *, since_ms, until_ms, capture_input, read_native, lore_roots, now_ms, revisions,
            before=None, band_root=None, indexed_pi=None):
    """A receipt for [since_ms, until_ms) from the index and the native stores it names."""
    check_input(capture_input)
    _check(until_ms > since_ms, "the window is empty")
    _check(now_ms >= until_ms, "the window has not closed")
    for cutover in capture_input.get("cutovers") or []:
        _check(cutover["at_ms"] < since_ms or cutover["at_ms"] >= until_ms or capture_input["role"] == "after",
               "a before window cannot contain a delivery cutover")
    if capture_input["role"] == "after":
        _check(before is not None, "an after capture needs the sealed before receipt")
        seal_value = before["seal"]
        _check(capture_input["threshold"]["bytes"] == seal_value["threshold_bytes"],
               "the after threshold differs from the sealed threshold")
        _check(capture_input["routes"] == seal_value["routes"], "the after routes differ from the sealed routes")
        _check(bool(capture_input.get("cutovers")), "an after capture names the cutovers it observes")
    inventory = deliveries.inventory(conn, since_ms, until_ms)
    failures = Counter()

    def guarded(row):
        try:
            return read_native(row)
        except (OSError, ValueError, decoder.DecoderError):
            # One unreadable file leaves its harness incomplete rather than ending the capture.
            failures[row["harness"]] += 1
            return None

    records = []
    for record in deliveries.records(conn, inventory, guarded, lore_roots=lore_roots, closed_before_ms=until_ms):
        records.append(record)
    band = []
    if band_root is not None:
        band = [{**attempt, "attempt": hashlib.sha256(attempt["attempt"].encode()).hexdigest()[:16],
                 "session_id": None if attempt["session_id"] is None else _pseudonym("pi", attempt["session_id"]),
                 "session": None}
                for attempt in deliveries.band_attempts(band_root, since_ms, until_ms, indexed_pi or {})]
    receipt = {
        "schema": RECEIPT, "measure": deliveries.MEASURE, "revision": REVISION,
        "window": {"since_ms": since_ms, "until_ms": until_ms}, "captured_at_ms": now_ms,
        "revisions": revisions, "input": _private_input(capture_input),
        "input_sha256": digest(capture_input),
        "completeness": _completeness(conn, inventory, records, until_ms, failures),
        "exclusions": deliveries.exclusions(inventory),
        "rows": sorted((_public_row(r, capture_input.get("cutovers") or []) for r in records),
                       key=lambda r: (r["harness"], r["id"])),
        "band": band, "predecessor": capture_input.get("corrects"), "before": before,
    }
    validate(receipt)
    return receipt


def validate(receipt):
    """A receipt's shape, units and pairing; refuses rather than repairs."""
    _check(isinstance(receipt, dict) and receipt.get("schema") == RECEIPT, f"not a {RECEIPT} receipt")
    _check(receipt.get("measure") == deliveries.MEASURE and receipt.get("revision") == REVISION,
           "receipt measure or revision differs from this build")
    window = receipt.get("window") or {}
    _check(isinstance(window.get("since_ms"), int) and isinstance(window.get("until_ms"), int)
           and window["since_ms"] < window["until_ms"], "invalid receipt window")
    check_input(receipt.get("input"))
    for row in receipt.get("rows") or []:
        launch = row.get("launch") or {}
        for key in ("F", "H"):
            _check(launch.get(key) is None or type(launch[key]) is int and launch[key] >= 0,
                   f"invalid launch {key} bytes")
        _check((launch.get("status") == "measured") == (launch.get("F") is not None and launch.get("H") is not None),
               "a measured launch needs both F and H")
        for amounts in (row.get("deliveries") or {}).values():
            _check(all(type(amounts[k]) is int and amounts[k] >= 0 for k in ("exact", "mixed")),
                   "invalid delivery bytes")
    before = receipt.get("before")
    if before is not None:
        _check(receipt["input"]["role"] == "after", "only an after receipt carries a before receipt")
        _check(digest(before["receipt"]) == before["sha256"], "embedded before receipt does not match its digest")
        _check(before["seal"]["receipt_sha256"] == before["sha256"], "the seal binds a different before receipt")
        _check_seal_projection(before["seal"].get("projection"))
        validate(before["receipt"])
        _check(before["receipt"]["window"]["until_ms"] <= window["since_ms"], "the before window overlaps the after")
    return receipt


def write(path, value):
    """Publish canonical bytes atomically to a new path; an identical file is kept as is."""
    path = Path(path)
    data = (dumps(value) + "\n").encode()
    if path.exists():
        _check(path.read_bytes() == data, f"{path} already holds a different document; corrections get a new path")
        return {"path": str(path), "sha256": digest(value), "written": False}
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)
    return {"path": str(path), "sha256": digest(value), "written": True}


def _read(path, kind):
    data = Path(path).read_bytes()
    try:
        value = json.loads(data)
    except ValueError as error:
        raise ReceiptError(f"{path} is not JSON: {error}") from error
    _check((dumps(value) + "\n").encode() == data, f"{path} is not a canonical {kind}; it was edited")
    return value


def load(path):
    return validate(_read(path, "receipt"))


def _check_seal_projection(projection):
    _check(isinstance(projection, dict), "a seal needs a projection object")
    status = projection.get("status")
    if status == "supported":
        return projection
    if status == "unsupported":
        decision = projection.get("decision")
        reason = projection.get("reason")
        _check(isinstance(decision, str) and bool(decision.strip())
               and isinstance(reason, str) and bool(reason.strip()),
               "an unsupported projection seal needs a user decision and reason")
        return projection
    raise ReceiptError("a seal needs a supported projection or a user-authorized unsupported projection")


def load_seal(path, receipt):
    value = _read(path, "seal")
    _check(value.get("schema") == SEAL, f"not a {SEAL} seal")
    _check(value.get("receipt_sha256") == digest(receipt), "the seal binds a different receipt")
    _check(value.get("measure") == receipt["measure"] and value.get("revision") == receipt["revision"],
           "the seal's measure revision differs from the receipt")
    _check(isinstance(value.get("routes"), list) and value["routes"], "a seal names its routes")
    _check_seal_projection(value.get("projection"))
    _check(type(value.get("threshold_bytes")) is int and value["threshold_bytes"] > 0, "invalid sealed threshold")
    return value


def seal(receipt, seal_input, now_ms):
    """Bind a verified before receipt's threshold, routes and projection, by digest."""
    _check(receipt["input"]["role"] == "before", "only a before receipt is sealed")
    projection = _check_seal_projection((seal_input or {}).get("projection"))
    _check(isinstance(seal_input.get("routes"), list) and seal_input["routes"], "a seal names its routes")
    threshold = seal_input.get("threshold_bytes")
    _check(type(threshold) is int and threshold > 0, "threshold_bytes must be a positive integer")
    return {"schema": SEAL, "receipt_sha256": digest(receipt), "measure": receipt["measure"],
            "revision": receipt["revision"], "routes": seal_input["routes"], "projection": projection,
            "threshold_bytes": threshold, "sealed_at_ms": now_ms}


def _mean(total, count):
    return None if not count else total / count


def _verdict(cell, threshold, available):
    n, k = cell["eligible"], cell["measured"]
    if not available:
        return "unavailable"
    if k < MIN_MEASURED or 5 * k < 4 * n:
        return "dormant"
    return "breach" if cell["sum_F"] + cell["sum_H"] > threshold * k else "in_range"


def cells(receipt, threshold):
    """Per named project, harness, role and exposure: launch verdict, whole-session bounds and mix."""
    grouped = defaultdict(list)
    unassigned = Counter()
    for row in receipt["rows"]:
        if row["exclusion"] is not None:
            continue
        if not row["project"]:
            unassigned[(row["harness"], row["role"])] += 1
            continue
        grouped[(row["project"], row["harness"], row["role"], row["exposure"])].append(row)
    complete = receipt["completeness"]
    result = []
    for (project, harness, role, exposed), rows in sorted(grouped.items()):
        measured = [r for r in rows if r["launch"]["status"] == "measured"]
        whole = [r for r in rows if r["classification"] == "complete"]
        lower = sum(sum(r["deliveries"][b]["exact"] for b in deliveries.BINS) for r in whole)
        upper = lower + sum(sum(r["deliveries"][b]["mixed"] for b in deliveries.BINS) for r in whole)
        cell = {"project": project, "harness": harness, "role": role, "exposure": exposed, "eligible": len(rows),
                "measured": len(measured), "sum_F": sum(r["launch"]["F"] for r in measured),
                "sum_H": sum(r["launch"]["H"] for r in measured),
                "unmeasured": dict(Counter(r["launch"]["reason"] for r in rows if r["launch"]["status"] != "measured")),
                "complete": len(whole), "partial": sum(r["classification"] == "partial" for r in rows),
                "unobservable": sum(r["classification"] == "unobservable" for r in rows),
                "whole_lower_sum": lower, "whole_upper_sum": upper,
                "bins": {b: {"exact": sum(r["deliveries"][b]["exact"] for r in whole),
                             "mixed": sum(r["deliveries"][b]["mixed"] for r in whole)} for b in deliveries.BINS}
                if whole else None,
                "models": dict(Counter(r["model"] for r in rows)),
                "task_sizes": dict(Counter((r["task"] or {}).get("size", "unrated") for r in rows)),
                "task_complexities": dict(Counter((r["task"] or {}).get("complexity", "unrated") for r in rows)),
                "missing_channels": dict(Counter(c for r in rows for c, s in (r["channels"] or {}).items()
                                                 if s == "unknown"))}
        available = complete["fresh"] and (complete["harnesses"].get(harness) or {}).get("complete", False)
        cell["verdict"] = _verdict(cell, threshold, available)
        cell["mean_F"] = _mean(cell["sum_F"], cell["measured"])
        cell["mean_H"] = _mean(cell["sum_H"], cell["measured"])
        cell["mean_U"] = _mean(cell["sum_F"] + cell["sum_H"], cell["measured"])
        cell["hook_share"] = _mean(cell["sum_H"], cell["sum_F"] + cell["sum_H"])
        cell["whole_lower_mean"] = _mean(lower, len(whole))
        cell["whole_upper_mean"] = _mean(upper, len(whole))
        cell["estimated_tokens"] = {"launch_mean": None if cell["mean_U"] is None
                                    else round(cell["mean_U"] / BYTES_PER_TOKEN),
                                    "whole_upper_mean": None if cell["whole_upper_mean"] is None
                                    else round(cell["whole_upper_mean"] / BYTES_PER_TOKEN)}
        result.append(cell)
    return result, {f"{h}:{r}": n for (h, r), n in sorted(unassigned.items())}


def _change(before, after):
    if before is None or after is None:
        return None
    return {"absolute": after - before, "percent": None if before == 0 else 100 * (after - before) / before}


def compare(before_cells, after_cells):
    """Static before cells against selected after cells of the same project, harness and role:
    launch transition and supported changes. Mixed, reverted or unverified exposure is shown in
    the cells, never compared."""
    keyed_before = {(c["project"], c["harness"], c["role"]): c for c in before_cells if c["exposure"] == "static"}
    keyed_after = {(c["project"], c["harness"], c["role"]): c for c in after_cells if c["exposure"] == "selected"}
    result = []
    for key in sorted(keyed_before.keys() | keyed_after.keys()):
        b, a = keyed_before.get(key), keyed_after.get(key)
        entry = {"project": key[0], "harness": key[1], "role": key[2],
                 "before": None if b is None else b["verdict"], "after": None if a is None else a["verdict"],
                 "transition": "unmatched", "launch_mean_U": None, "whole_upper_mean": None,
                 "whole_lower_mean": None, "bounded_reduction": False, "launch_bounded_reduction": False,
                 "counts": None, "models": None}
        result.append(entry)
        if b is None or a is None:
            continue
        if b["verdict"] == "breach":
            entry["transition"] = {"in_range": "quiet_confirmed", "breach": "still_firing"}.get(
                a["verdict"], "unconfirmed")
        else:
            entry["transition"] = "new_breach" if a["verdict"] == "breach" else "no_prior_breach"
        evaluable = ("breach", "in_range")
        if b["verdict"] in evaluable and a["verdict"] in evaluable:
            entry["launch_mean_U"] = _change(b["mean_U"], a["mean_U"])
            entry["launch_bounded_reduction"] = a["mean_U"] < b["mean_F"]
        if b["complete"] >= MIN_MEASURED and a["complete"] >= MIN_MEASURED:
            entry["whole_upper_mean"] = _change(b["whole_upper_mean"], a["whole_upper_mean"])
            entry["whole_lower_mean"] = _change(b["whole_lower_mean"], a["whole_lower_mean"])
            entry["bounded_reduction"] = a["whole_upper_mean"] < b["whole_lower_mean"]
        entry["counts"] = {"eligible": [b["eligible"], a["eligible"]], "measured": [b["measured"], a["measured"]],
                           "complete": [b["complete"], a["complete"]]}
        entry["models"] = [b["models"], a["models"]]
    return result


def report(receipt, *, seal_value=None):
    """The replayed view of one receipt: its cells and, for an after receipt, the comparison."""
    before = receipt.get("before")
    sealed = before["seal"] if before is not None else seal_value
    threshold = sealed["threshold_bytes"] if sealed is not None else receipt["input"]["threshold"]["bytes"]
    cell_rows, unassigned = cells(receipt, threshold)
    view = {"view": "lore-context", "schema": RECEIPT, "receipt_sha256": digest(receipt),
            "window": receipt["window"], "captured_at_ms": receipt["captured_at_ms"],
            "revisions": receipt["revisions"], "role": receipt["input"]["role"],
            "threshold": {"bytes": threshold, "status": "sealed" if sealed is not None else "provisional"},
            "projection": (sealed or {}).get("projection", receipt["input"]["projection"]),
            "completeness": receipt["completeness"], "exclusions": receipt["exclusions"],
            "unassigned": unassigned, "cells": cell_rows, "band": _band_summary(receipt["band"]),
            "predecessor": receipt["predecessor"], "comparison": None, "before_window": None,
            "units": {"bytes": "UTF-8 bytes of native text parts",
                      "estimated_tokens": "comparison estimate: summed bytes / 4, fixed across windows"}}
    if before is not None:
        before_cells, _ = cells(before["receipt"], threshold)
        view["before_window"] = before["receipt"]["window"]
        view["before_receipt_sha256"] = before["sha256"]
        view["comparison"] = compare(before_cells, cell_rows)
    return view


def _band_summary(band):
    joined = [a for a in band if a["launch"] is not None]
    return {"attempt_sessions": len(band), "launch_joined": len(joined),
            "mean_F": _mean(sum(a["launch"]["F"] for a in joined), len(joined)),
            "unjoined": dict(Counter(a["reason"] for a in band if a["launch"] is None)),
            "whole_session": dict(Counter(a["whole_session"] for a in band if a["whole_session"]))}


def _day(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date().isoformat()


def _projection_label(projection):
    status = projection["status"]
    decision = projection.get("decision")
    if status == "unsupported" and decision:
        return f"unsupported (user-authorized: {decision})"
    return status


def render(view):
    """Plain text for one replayed receipt."""
    window = view["window"]
    lines = [f"Lore context {view['role']} window {_day(window['since_ms'])} to "
             f"{_day(window['until_ms'] - 1)} UTC (receipt {view['receipt_sha256'][:12]}, captured "
             f"{_day(view['captured_at_ms'])})",
             f"threshold {view['threshold']['bytes']} bytes per measured launch ({view['threshold']['status']}); "
             f"projection {_projection_label(view['projection'])}",
             "launch U = global file F + all initial hook text H (bytes); tokens = bytes / 4 (comparison estimate)",
             ""]
    header = ("project", "harness", "role", "exposure", "K/N", "mean F", "mean H", "mean U", "verdict", "complete",
              "whole lower", "whole upper")
    rows: list[tuple[str, ...]] = [header]
    for c in view["cells"]:
        rows.append((c["project"], c["harness"], c["role"], c["exposure"], f"{c['measured']}/{c['eligible']}",
                     _num(c["mean_F"]), _num(c["mean_H"]), _num(c["mean_U"]), c["verdict"], str(c["complete"]),
                     _num(c["whole_lower_mean"]), _num(c["whole_upper_mean"])))
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(header))]
    lines += ["  ".join(str(v).ljust(w) for v, w in zip(r, widths)) for r in rows]
    if view["unassigned"]:
        lines += ["", "unassigned eligible: " + ", ".join(f"{k} {v}" for k, v in view["unassigned"].items())]
    if view["exclusions"]:
        lines += ["excluded: " + "; ".join(f"{h} " + ", ".join(f"{r} {n}" for r, n in reasons.items())
                                           for h, reasons in view["exclusions"].items())]
    band = view["band"]
    lines += [f"band worker sessions {band['attempt_sessions']}, launch joined {band['launch_joined']}"]
    if view["comparison"] is not None:
        lines += ["", f"compared with before receipt {view['before_receipt_sha256'][:12]}"]
        for entry in view["comparison"]:
            change = entry["launch_mean_U"]
            lines.append(f"{entry['project']} {entry['harness']} {entry['role']}: {entry['before']} -> "
                         f"{entry['after']} ({entry['transition']}); launch U change "
                         f"{_num(None if change is None else change['absolute'])}")
    return "\n".join(lines)


def _num(value):
    return "-" if value is None else f"{value:,.0f}"


def revisions(checkout):
    """The capturing build: obs HEAD, whether tracked files differ from it, and the decoder pin."""
    def git(*args):
        return subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True,
                              check=False).stdout.strip()
    return {"obs": git("rev-parse", "HEAD") or None,
            "obs_dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
            "decoder": decoder.pinned_revision(checkout)}
