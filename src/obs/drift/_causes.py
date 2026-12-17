"""Direction and cause of each derived episode (docs/drift.md): what the transcript stopped or started saying, told apart from what the work did."""

import datetime
from itertools import groupby

from obs.drift._catalog import UNRECOGNIZED
from obs.drift._detect import CONFIRM, DAY, RECOVER, WINDOW_DAYS

KINDS = "record_counts.record_kind"


def _iso(value):
    return value.isoformat() if isinstance(value, datetime.date) else value


def _spans(episode, day):
    """Whether `day` still lies under the loss: on and after first day, and, for a
    resolved episode, strictly before the resolution day — on the resolution day itself
    the input has recovered, so it no longer explains anything."""
    return episode.first_day <= day and (episode.resolved_day is None or episode.resolved_day > day)


def _absent(by_day, day):
    """Present on none of the day's records, or with no cell at all, while present
    (numerator > 0) on every evaluable day of its window (the WINDOW_DAYS calendar days
    before `day`; days whose cell is present but inevaluable -- denominator below the
    threshold -- are skipped; at least one evaluable window day is required).

    A record row only exists at all for a day a matching record was parsed (coverage.py
    `count`/`applied`): an input that fires only alongside an event of its own
    (compactions, for one) leaves *no cell whatsoever* on a day that event did not
    happen, not a zero-numerator one. So a window that has even one such missing day is
    event-driven -- a day without the event is ordinary for it, not a loss -- and this
    returns False without asking whether D was present. Only a window with a cell on
    every single calendar day (evaluable or not) can support "always present"; among
    those, all the evaluable ones must show a positive numerator. This is the path that
    catches a vanished applied population: a site that stops firing at all, after
    firing every day before, leaves no cell on D, or a zero-numerator one, rather than a
    coverage drop on an existing population."""
    cell = by_day.get(day)
    if cell is not None and cell.numerator > 0:
        return False
    window = [by_day.get(day - offset * DAY) for offset in range(1, WINDOW_DAYS + 1)]
    if any(w is None for w in window):
        return False
    evaluable = [w for w in window if w.evaluable]
    return bool(evaluable) and all(w.numerator > 0 for w in evaluable)


def _stopped_days(by_day):
    """The days on which a record kind had stopped being written: each run of at least
    CONFIRM evaluable days without a record that is longer than every such run in the
    WINDOW_DAYS before it, where that window held some record. Shorter runs are ordinary
    for a kind written only on an event of its own."""
    runs = [(empty, [day for day, _ in run]) for empty, run in
            groupby(((day, by_day[day].numerator == 0) for day in sorted(by_day) if by_day[day].evaluable),
                    key=lambda item: item[1])]
    stopped = set()
    for index, (empty, run) in enumerate(runs):
        since = run[0] - WINDOW_DAYS * DAY
        earlier = [(other, sum(day >= since for day in days)) for other, days in runs[:index]]
        written = any(count for other, count in earlier if not other)
        usual = max((count for other, count in earlier if other), default=0)
        if empty and written and len(run) >= CONFIRM and len(run) > usual:
            stopped.update(run)
    return stopped


def _kind_stopped(episode, cells, stopped):
    """Whether a falling record-kind episode says that no record of the kind is written. A
    kind's cell is its share of all the harness's records, which also falls when other
    kinds grow or the kind's event becomes rarer, so only the absence of records shows a
    loss: a zero-collapse, or a stop that covers the episode's last day outside its range.
    A pooled "(other)" has stopped when every member has."""
    if episode.detector == "zero-collapse":
        return True
    _, harness, _, category = episode.key

    def last_day(kind):
        days = [day for day, cell in sorted(cells.get((KINDS, harness, None, kind), {}).items())
                if cell.evaluable and (episode.resolved_day is None or day <= episode.resolved_day)]
        if episode.resolution == "recovered":
            days = days[:-RECOVER]
        return days[-1] if days else None

    return all(last_day(kind) in stopped.get((harness, kind), ())
               for kind in episode.members or (category,))


def _lost(name, harness, day, episodes, cells, stopped):
    """An input is lost on `day` when its record kind had stopped by then, when a presence
    loss, a record kind's collapse to zero, or a pooled "(other)" collapse whose members
    include the input's kind spans it, or when no record carried it that day while some
    did in its window. A kind whose share only fell is still recorded, and marks nothing
    lost."""
    kind = name.split("/", 1)[0]
    if day in stopped.get((harness, kind), ()):
        return True
    for other in episodes:
        other_family, other_harness, _, other_category = other.key
        if other_harness != harness or other.movement != "down" or not _spans(other, day):
            continue
        if (other_family == "field_presence" and other_category == name) or \
                (other_family == KINDS and other.detector == "zero-collapse"
                 and (other_category == kind or kind in (other.members or ()))):
            return True
    return _absent(cells.get(("field_presence", harness, None, name), {}), day)


def _input_value(cells, harness, input_name, day):
    """The named input's value on `day`, or `None` when its presence cell is missing or
    inevaluable — an inevaluable cell is not evidence of the value the parser obtained."""
    cell = cells.get(("field_presence", harness, None, input_name), {}).get(day)
    return cell.value if cell is not None and cell.evaluable else None


def _input_lost(episode, family, episodes, cells, stopped):
    _, harness, _, _ = episode.key
    return any(_lost(name, harness, episode.first_day, episodes, cells, stopped)
               for name in family.inputs_for(harness))


def _input_held(episode, cells, declarations):
    """Whether the inputs a lost source supplies (the raw inputs of its kind that read it,
    and the applied inputs it feeds) stayed in their window range over the whole episode,
    not just its first day: through `resolved_day` for a resolved episode, or through the
    last day present in the input's own cells for an episode still open, since there is
    no later evidence yet. False when any input left its range on an evaluable day in
    that span; True only when every input has a window and at least one evaluable
    in-range day in that span; otherwise None, since a missing or inevaluable cell is no
    evidence that another source supplied the value."""
    _, harness, _, category = episode.key
    kind, field = category.split("/", 1)
    spec = declarations[harness]["watched"].get(kind, {})
    names = [f"{kind}/input:{name}" for name, paths in spec.get("inputs", {}).items()
             if field in paths]
    names += list(spec.get("feeds", {}).get(field, ()))
    if not names:
        return None
    held = True
    for name in names:
        by_day = cells.get(("field_presence", harness, None, name), {})
        window = [cell.value for offset in range(1, WINDOW_DAYS + 1)
                  if (cell := by_day.get(episode.first_day - offset * DAY)) is not None and cell.evaluable]
        if episode.resolved_day is not None:
            end_day = episode.resolved_day
        else:
            end_day = max(by_day) if by_day else episode.detected_day
        days = []
        current = episode.first_day
        while current <= end_day:
            if (cell := by_day.get(current)) is not None and cell.evaluable:
                days.append(cell.value)
            current += DAY
        if window and any(not min(window) <= value <= max(window) for value in days):
            return False
        if not window or not days:
            held = None
    return held


def _finding(episode, family, episodes, cells, stopped, declarations):
    name, harness, model, category = episode.key
    loss = family.loss_for(category)
    extra = {}
    if loss is None:
        direction = episode.movement
        cause = "input_lost" if _input_lost(episode, family, episodes, cells, stopped) else "observed"
    else:
        direction = "loss" if episode.movement == loss else "gain"
        if family.rule == "kind_share":
            if episode.movement == "up":
                cause = "kind_gain"
            elif _kind_stopped(episode, cells, stopped):
                cause = "kind_loss"
            else:
                direction, cause = "down", "kind_share_fall"
            extra["unrecognized"] = category == UNRECOGNIZED
        elif family.rule == "presence" and not category.split("/", 1)[1].startswith("input:"):
            cause = f"source_field_{direction}"
            extra["input_held"] = _input_held(episode, cells, declarations)
        else:
            cause = f"input_{direction}"
    observed = {key: _iso(value) for key, value in episode.observed.items()}
    if loss is None:
        observed["inputs"] = {input_name: _input_value(cells, harness, input_name, episode.first_day)
                              for input_name in family.inputs_for(harness)}
    finding = {"derived_id": episode.derived_id,
               "series": {"name": name, "category": category, "harness": harness, "model": model},
               "detector": episode.detector, "direction": direction, "cause": cause,
               "first_day": _iso(episode.first_day), "detected_day": _iso(episode.detected_day),
               "observed": observed,
               "baseline": {key: _iso(value) for key, value in episode.baseline.items()},
               "status": "open" if episode.open else "resolved",
               "resolution": episode.resolution, "resolved_day": _iso(episode.resolved_day),
               **extra}
    if episode.members is not None:
        finding["members"] = sorted(episode.members)
    return finding


def annotate(episodes, cells, catalog, *, declarations):
    stopped = {(harness, category): _stopped_days(by_day)
               for (family, harness, _, category), by_day in cells.items() if family == KINDS}
    return [_finding(episode, catalog.family(episode.key[0]), episodes, cells, stopped, declarations)
            for episode in episodes]
