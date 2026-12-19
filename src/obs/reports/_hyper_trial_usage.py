"""Bounded, read-only usage and allowance attribution for the Hyper/Pi report."""
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import median

from obs.harness import metadata, usage

COLUMNS = tuple(usage.FIELDS)
_COLUMN_QUERY = ", ".join(f"t.{column}" for column in COLUMNS)


def instant(value):
    return datetime.fromisoformat(value)


def _ms(value):
    return instant(value).timestamp() * 1000


def _row_model(row):
    model = row["model"]
    if isinstance(model, str) and model:
        return model, "observed"
    if row["harness"] == "pi":
        try:
            native = json.loads(row["native"])
        except (TypeError, ValueError):
            return None, None
        requested = native.get("requestedModel") if isinstance(native, dict) else None
        if isinstance(requested, str) and requested.strip():
            return requested, "convention"
    return None, None


class IndexedEvidence:
    def __init__(self, conn, decoder_commit):
        self.conn = conn
        self.pin = decoder_commit
        self.cached = {}
        self.presences = {}
        self.declarations = None
        self.pi_absent = None
        self.charged_responses = set()

    def _declarations(self):
        if self.declarations is None:
            checkout = Path(__file__).resolve().parents[3]
            self.declarations = metadata.cached_declarations(checkout, self.pin)
        return self.declarations

    def _pi_absent(self):
        if self.pi_absent is None:
            self.pi_absent = frozenset(column for harness, column in usage.absent(self._declarations())
                                       if harness == "pi")
        return self.pi_absent

    def rows(self, binding):
        source = binding["source_ref"]
        start = _ms(binding["started_at"])
        end = _ms(binding["ended_at"]) if binding["ended_at"] is not None else float("inf")
        key = (binding["harness"], binding["session_id"], source["span_sha256"], start, end)
        if key not in self.cached:
            items = self.conn.execute(f"""
                SELECT t.harness, t.session_id, t.response_id, t.at_ms, t.model, t.effort, t.native,
                       {_COLUMN_QUERY}, f.file_id, f.extractors, f.partial_tail,
                       f.malformed_lines, f.usage_source,
                       EXISTS(SELECT 1 FROM field_presence p
                              WHERE p.file_id = t.file_id AND p.harness = 'pi'
                                AND p.session_id = t.session_id AND p.record_kind = 'applied:fork_origin'
                                AND p.field = 'input:verified' AND p.seen > p.present) AS unresolved_origin
                FROM sessions s JOIN files f USING(file_id)
                JOIN turns t ON t.file_id = s.file_id AND t.harness = s.harness
                            AND t.session_id = s.session_id
                WHERE s.harness = ? AND s.session_id = ? AND f.span_sha256 = ? AND s.superseded_by IS NULL
                      AND f.span_stable = 1 AND t.at_ms BETWEEN ? AND ?
                ORDER BY t.at_ms, t.response_id, f.file_id
            """, key)
            names = [column[0] for column in items.description]
            rows = [dict(zip(names, row)) for row in items]
            for row in rows:
                if f"decoder:{self.pin}" not in row["extractors"].split(","):
                    raise ValueError("$.sessions.source_ref: index span has incompatible decoder revision")
            self.cached[key] = rows
        return self.cached[key]

    def evidence_identity(self, evidence, *, allow_pi_convention=False):
        if not isinstance(evidence, dict):
            return None
        basis = evidence.get("basis")
        if basis == "observed":
            known = {row["model"] for row in self._evidence_rows(evidence)}
            model = evidence.get("model_observed")
            return model if isinstance(model, str) and model and known == {model} else None
        if allow_pi_convention and basis == "convention" and evidence.get("harness") == "pi":
            model = evidence.get("model_requested")
            if evidence.get("model_observed") is not None or not isinstance(model, str) or not model.strip():
                return None
            seen = {_row_model(row) for row in self._evidence_rows(evidence)}
            if {item_model for item_model, _ in seen} != {model}:
                return None
            return model if {item_basis for _, item_basis in seen} <= {"observed", "convention"} else None
        return None

    def _presence(self, row):
        day = datetime.fromtimestamp(row["at_ms"]/1000, tz=timezone.utc).date().isoformat()
        key = (row["file_id"], row["harness"], row["session_id"], day)
        if key not in self.presences:
            counts = {field: (seen, present) for field, seen, present in self.conn.execute("""
                SELECT field, seen, present FROM field_presence
                WHERE file_id=? AND harness=? AND session_id=? AND day=? AND record_kind='applied:usage'
            """, key)}
            self.presences[key] = usage.presence(row["harness"], counts, declarations=self._declarations())
        return self.presences[key]

    def measure(self, attempts, bindings):
        owners = {}
        results = {}
        identities = {}
        selections = {}
        for attempt in attempts:
            ident = attempt["attempt_id"]
            rows_by_id = defaultdict(list)
            bound = bindings.get(ident, [])
            complete = bool(bound) and attempt["status"] == "complete"
            models = set()
            observed = set()
            identity_complete = bool(bound)
            for session in bound:
                rows = self.rows(session)
                complete &= bool(rows)
                identity_complete &= bool(rows)
                for row in rows:
                    model, basis = _row_model(row)
                    models.add((model, basis))
                    if session["parent_session_id"] is None:
                        observed.add((model, row["effort"], basis))
                    key = (row["harness"], row["response_id"])
                    if owners.setdefault(key, ident) != ident:
                        raise ValueError("$.sessions: one response is bound to multiple attempts")
                    rows_by_id[key].append(row)
            identities[ident] = models if identity_complete else set()
            if not identity_complete:
                observed.add((None, None, None))
            selections[ident] = tuple(sorted(observed, key=lambda value: tuple(v or "" for v in value)))
            results[ident] = self.summarize(rows_by_id, complete)
        self.charged_responses.update(owners)
        return results, identities, selections

    def summarize(self, rows_by_id, complete):
        measurements = {column: [] for column in COLUMNS}
        conflicts = 0
        for copies in rows_by_id.values():
            fingerprints = {(*_row_model(row), *(row[name] for name in ("at_ms", "effort", *COLUMNS)))
                            for row in copies}
            if len(fingerprints) != 1:
                conflicts += 1
                continue
            usable = all(not row["partial_tail"] and not row["malformed_lines"]
                         and not row["unresolved_origin"] and row["usage_source"] != "none" for row in copies)
            pi = copies[0]["harness"] == "pi"
            pi_absent = self._pi_absent() if pi else ()
            for name in COLUMNS:
                if pi:
                    value = copies[0][name]
                    state = ("declared_absent" if name in pi_absent
                             else "measured" if usable and type(value) is int and value > 0
                             else "unknown")
                else:
                    states = [self._presence(row)[name] for row in copies]
                    state = ("declared_absent" if all(s == "absent" for s in states)
                             else "measured" if usable and all(s is True for s in states)
                             else "unknown")
                measurements[name].append((copies[0][name], state))
        result = {column: _summarize_usage(values, complete and conflicts == 0)
                  for column, values in measurements.items()}
        if conflicts:
            result["response_conflicts"] = conflicts
        return result

    def _evidence_rows(self, evidence):
        source = evidence.get("source_ref")
        if not isinstance(source, dict) or source.get("decoder_commit") != self.pin:
            return []
        try:
            start, end = (instant(evidence[key]) for key in ("started_at", "ended_at"))
            if start.utcoffset() is None or end.utcoffset() is None or end < start:
                return []
            return self.rows(evidence)
        except (KeyError, TypeError, OverflowError):
            return []
        except ValueError as error:
            if str(error).startswith("$.sessions."):
                raise
            return []

    def ordinary_review_rows(self, evidence):
        if not isinstance(evidence, dict) or evidence.get("basis") != "observed":
            return []
        return self._evidence_rows(evidence)


def _summarize_usage(rows, complete):
    known = [value for value, status in rows if status == "measured"]
    if rows and all(status == "declared_absent" for _, status in rows):
        return {"value": None, "coverage": "declared_absent"}
    if complete and rows and len(known) == len(rows):
        return {"value": sum(known), "coverage": "measured"}
    result = {"value": None, "coverage": "incomplete"}
    if known:
        result["lower_bound"] = sum(known)
    return result


def aggregate_usage(ids, usage_by_attempt):
    result = {}
    for name in COLUMNS:
        samples = [usage_by_attempt[ident][name] for ident in ids]
        if samples and all(item["coverage"] == "declared_absent" for item in samples):
            result[name] = {"value": None, "coverage": "declared_absent"}
        elif samples and all(item["value"] is not None for item in samples):
            result[name] = {"value": sum(item["value"] for item in samples), "coverage": "measured"}
        else:
            exact = [item["value"] for item in samples if item["value"] is not None]
            lower = [item["lower_bound"] for item in samples if "lower_bound" in item]
            result[name] = {"value": None, "coverage": "incomplete"}
            if exact or lower:
                result[name]["lower_bound"] = sum(exact + lower)
    return result


def measurements(values):
    known = [value for value in values if value is not None]
    return {
        "median": median(known) if known else None,
        "range": [min(known), max(known)] if known else None,
        "known": len(known), "population": len(values),
    }


def _delta(before, after, window):
    pairs = [before["value"], after["value"], before["precision"], after["precision"]]
    if (before["window_id"] != after["window_id"] or window["kind"] != "fixed" or
            any(v is None for v in pairs) or before["direction"] != after["direction"] or
            not instant(window["start"]) <= instant(before["at"]) < instant(after["at"]) < instant(window["end"])):
        return None, "reset, rolling window, or incomplete reading", None
    if any(row["intervening_activity"] != "none" for row in (before, after)):
        return None, "intervening activity is unrelated or unknown", None
    delta = after["value"] - before["value"]
    if before["direction"] == "remaining":
        delta = -delta
    if delta < 0:
        return None, "balance moved against consumption", None
    resolution = before["precision"] + after["precision"]
    if resolution:
        return None, "rounded readings bound consumption without establishing an exact amount", (
            max(0, delta - resolution), delta + resolution)
    return delta, None, (delta, delta)


def _interval(first, last, readings, window):
    start, end = instant(first["at"]), instant(last["at"])
    by_time = {start: first, end: last}
    for row in readings:
        at = instant(row["at"])
        if start <= at <= end:
            known = by_time.setdefault(at, row)
            if any(known[key] != row[key] for key in ("value", "direction", "intervening_activity")):
                return None, "conflicting simultaneous meter readings", None
    sequence = [by_time[at] for at in sorted(by_time)]
    for before, after in zip(sequence, sequence[1:]):
        _, reason, bounds = _delta(before, after, window)
        if reason and bounds is None:
            return None, reason, None
    return _delta(first, last, window)


def _bracket(readings, window, start, end, isolated, all_readings):
    before = [r for r in readings if instant(r["at"]) <= instant(start)]
    after = [r for r in readings if instant(r["at"]) >= instant(end)] if end else []
    if not before or not after:
        return None, "missing before or after reading", None
    opening = max(instant(r["at"]) for r in before)
    closing = min(instant(r["at"]) for r in after)
    first = [r for r in before if instant(r["at"]) == opening]
    last = [r for r in after if instant(r["at"]) == closing]
    if len(first) != 1 or len(last) != 1:
        return None, "conflicting bracket readings", None
    if not isolated(opening, closing):
        return None, "overlapping activity on the paying account", None
    return _interval(first[0], last[0], all_readings, window)


def attempt_role(row):
    return "reviewer" if row["role"] == "judge" else "correction" if row["corrects"] else "worker"


class Allowance:
    def __init__(self, dataset, attempts, configs, ordinary_intervals):
        self.windows = {row["window_id"]: row for row in dataset["windows"]}
        self.readings = {row["reading_id"]: row for row in dataset["meters"]}
        self.attempts = attempts
        self.configs = configs
        self.invoices = dataset["invoices"]
        self.blocks = dataset["review_blocks"]
        self.ordinary_intervals = ordinary_intervals
        self.by_attempt = defaultdict(list)
        self.by_window = defaultdict(list)
        self.all_by_window = defaultdict(list)
        for row in self.readings.values():
            self.all_by_window[row["window_id"]].append(row)
            if row["attempt_id"] is None:
                self.by_window[row["window_id"]].append(row)
            else:
                self.by_attempt[row["attempt_id"], row["window_id"]].append(row)

    def _account(self, ident):
        return self.configs[self.attempts[ident]["configuration_id"]]["account_id"]

    def _intersects(self, ident, window):
        row = self.attempts[ident]
        return (self._account(ident) == window["account_id"] and
                instant(row["started_at"]) < instant(window["end"]) and
                (row["ended_at"] is None or instant(row["ended_at"]) >= instant(window["start"])))

    def _isolated(self, account, start, end, members):
        if any(begin < end and stop > start for begin, stop in self.ordinary_intervals.get(account, ())):
            return False
        return not any(ident not in members and self._account(ident) == account and
                       instant(row["started_at"]) < end and
                       (row["ended_at"] is None or instant(row["ended_at"]) > start)
                       for ident, row in self.attempts.items())

    def _attempt_value(self, ident, window):
        row = self.attempts[ident]
        readings = self.by_attempt[ident, window["window_id"]]
        return _bracket(readings, window, row["started_at"], row["ended_at"],
                        lambda start, stop: self._isolated(window["account_id"], start, stop, {ident}),
                        self.all_by_window[window["window_id"]])

    def results(self, ids, accepted):
        groups = defaultdict(list)
        account = self._account(ids[0])
        for window in self.windows.values():
            if any(self._intersects(ident, window) for ident in ids):
                groups[window["pool_id"], window["unit"]].append(window)
        if not groups:
            return [self._result(account, None, None, [], None, None, accepted, "no matching meter windows")]
        results = []
        for (pool, unit), windows in sorted(groups.items()):
            applicable = {ident: [w for w in windows if self._intersects(ident, w)] for ident in ids}
            readings = [self._attempt_value(ident, ws[0]) if len(ws) == 1 else
                        (None, "attempt is not fully attributable to one window", None)
                        for ident, ws in applicable.items()]
            U = sum(value for value, _, _ in readings) if all(value is not None for value, _, _ in readings) else None
            ordered = sorted(windows, key=lambda w: instant(w["start"]))
            disjoint = all(instant(a["end"]) <= instant(b["start"]) for a, b in zip(ordered, ordered[1:]))
            Q = (sum(w["granted"] for w in windows) if disjoint and
                 all(w["granted"] is not None and w["kind"] == "fixed" for w in windows) else None)
            errors = sorted({reason for _, reason, _ in readings if reason})
            bounds = [bound for _, _, bound in readings]
            limit = [sum(bound[i] for bound in bounds) for i in (0, 1)] if all(bounds) else None
            results.append(self._result(account, pool, unit, windows, U, Q, accepted, "; ".join(errors),
                                        bounds=limit if U is None else None))
        return results

    def _result(self, account, pool, unit, windows, U, Q, accepted, error, bounds=None):
        points = 100 * U / Q if U is not None and Q and Q > 0 else None
        allocation = None
        ordered = sorted(windows, key=lambda w: instant(w["start"]))
        if U is not None and Q and ordered:
            allocation = self._invoice_allocation(account, pool, unit, ordered, U)
        gaps = {}
        if U is None:
            gaps["U"] = error or "unattributable usage"
        if Q is None:
            gaps["Q"] = "unknown or rolling grant"
        if allocation is None:
            gaps["allocated_subscription_dollars"] = "invoice and allowance period do not reconcile"
        return dict(account_id=account, pool_id=pool, unit=unit,
                    window_ids=[w["window_id"] for w in ordered], U=U, U_bounds=bounds, Q=Q,
                    allowance_percentage_points=points,
                    accepted_per_percentage_point=accepted / points if points and points > 0 else None,
                    allocated_subscription_dollars=allocation, coverage=gaps)

    def _invoice_allocation(self, account, pool, unit, ordered, consumed):
        eligible = []
        for invoice in self.invoices:
            begin, end = (instant(invoice[key]) for key in ("period_start", "period_end"))
            if (invoice["account_id"] != account or invoice["basis"] != "observed" or
                    begin > instant(ordered[0]["start"]) or end < instant(ordered[-1]["end"])):
                continue
            grants = sorted((w for w in self.windows.values() if
                             (w["account_id"], w["pool_id"], w["unit"]) == (account, pool, unit) and
                             instant(w["start"]) < end and instant(w["end"]) > begin),
                            key=lambda w: instant(w["start"]))
            if (instant(grants[0]["start"]) == begin and instant(grants[-1]["end"]) == end and
                    all(instant(a["end"]) == instant(b["start"]) for a, b in zip(grants, grants[1:])) and
                    all(w["kind"] == "fixed" and w["granted"] is not None for w in grants)):
                granted = sum(w["granted"] for w in grants)
                if granted > 0:
                    eligible.append(invoice["amount"] * consumed / granted)
        return eligible[0] if len(eligible) == 1 else None

    def account_rows(self):
        out = []
        for window in sorted(self.windows.values(), key=lambda w: w["window_id"]):
            wid = window["window_id"]
            reads = sorted(self.by_window[wid], key=lambda r: (instant(r["at"]), r["reading_id"]))
            total = _interval(reads[0], reads[-1], self.all_by_window[wid], window)[0] if len(reads) >= 2 else None
            roles = {}
            for key in ("worker", "correction", "reviewer"):
                matches = [ident for ident, attempt in self.attempts.items()
                           if attempt_role(attempt) == key and self._intersects(ident, window)]
                values = {ident: self._attempt_value(ident, window)[0] for ident in matches}
                block_values = []
                if key == "reviewer":
                    for block in self.blocks:
                        if block["window_id"] != wid or block["isolation_ref"] is None:
                            continue
                        if any(self.attempts[ident]["ended_at"] is None for ident in block["attempt_ids"]):
                            continue
                        before = self.readings[block["start_reading_id"]]
                        after = self.readings[block["end_reading_id"]]
                        observed, _, _ = _interval(before, after, self.all_by_window[wid], window)
                        if observed is not None and self._isolated(
                                window["account_id"], instant(before["at"]), instant(after["at"]),
                                set(block["attempt_ids"])):
                            block_values.append(observed)
                            for ident in block["attempt_ids"]:
                                values.pop(ident, None)
                if matches and all(value is not None for value in values.values()):
                    roles[key] = sum(values.values()) + sum(block_values)
                else:
                    roles[key] = None
            known = [v for v in roles.values() if v is not None]
            leftover = total - sum(known) if total is not None and sum(known) <= total else None
            if total is not None and sum(known) > total:
                roles = dict.fromkeys(roles)
            out.append(dict(account_id=window["account_id"], pool_id=window["pool_id"],
                            window_id=wid, unit=window["unit"], U=total, roles=roles,
                            unallocated=leftover, coverage={
                                key: "insufficient role or account-window attribution" for key, value in
                                {"U":total, "unallocated":leftover, **roles}.items() if value is None
                            }))
        return out
