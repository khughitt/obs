"""Drift detectors (docs/drift.md): a deterministic state
machine per series cell, walked day by day over the whole observation window, so an
hourly run and a cold replay over the same index derive the same episodes."""

from collections import defaultdict
from dataclasses import dataclass, field
import datetime
import hashlib
import json

from obs.drift._catalog import ALWAYS_OWN, OTHER, series_id, split_series

WINDOW_DAYS = 28
MIN_WINDOW = 14
# zero-collapse: fires only when D's *plain*
# window (_plain_window: every evaluable day back to the latest break reset, including
# days a prior episode or candidate excludes from _window) has at least this many
# evaluable days and every one of them is non-zero. A window with a zero day is
# intermittent for this series -- a zero on D is then ordinary, not a collapse -- and only
# the baseline detector watches it.
ZERO_MIN_WINDOW = 7
CONFIRM = 3
CANDIDATE_DAYS = 7
RECOVER = 2
DAY = datetime.timedelta(days=1)


def days(first, last):
    current = first
    while current <= last:
        yield current
        current += DAY


@dataclass
class Episode:
    key: tuple
    detector: str
    first_day: datetime.date
    detected_day: datetime.date
    baseline: dict
    movement: str
    observed: dict
    members: frozenset | None = None
    resolution: str | None = None
    resolved_day: datetime.date | None = None
    recover_streak: int = 0

    @property
    def open(self):
        return self.resolution is None

    @property
    def derived_id(self):
        family, harness, model, category = self.key
        text = json.dumps([series_id(family, category), harness, model, self.detector,
                           self.first_day.isoformat()])
        return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Candidate:
    first_day: datetime.date
    side: str
    baseline: dict
    members: frozenset | None
    days: list = field(default_factory=list)
    acknowledged: bool = False


def _range(window):
    values = [cell.value for _, cell in window]
    return {"from": min(d for d, _ in window), "to": max(d for d, _ in window),
            "days": len(window), "min": min(values), "max": max(values)}


def _side(value, baseline):
    if value > baseline["max"]:
        return "up"
    if value < baseline["min"]:
        return "down"
    return None


class Tracker:
    def __init__(self, key, breaks=(), expects=(), baseline=True):
        self.key = key
        self.breaks = frozenset(breaks)
        self.expects = tuple(expects)
        self.baseline_enabled = baseline
        self.history = {}
        self.excluded = set()
        self.reset_day = None
        self.pending_reset = []
        self.candidate = None
        self.episodes = []

    @property
    def busy(self):
        return self.candidate is not None or any(episode.open for episode in self.episodes)

    @property
    def members(self):
        if self.candidate is not None:
            return self.candidate.members
        for episode in self.episodes:
            if episode.open:
                return episode.members
        return None

    def step(self, day, cell, detect=True, members=None):
        if self.candidate is not None and day >= self.candidate.first_day + CANDIDATE_DAYS * DAY:
            self._drop()
        if cell is not None and cell.evaluable and cell.value is not None:
            self.history[day] = cell
            if detect or self.busy:
                self._evaluate(day, cell.value, members)
            if self.busy:
                self.excluded.add(day)
        if day in self.breaks:
            self._acknowledge(day)
        self._reset()

    def _window(self, day):
        window = []
        for offset in range(WINDOW_DAYS, 0, -1):
            earlier = day - offset * DAY
            cell = self.history.get(earlier)
            if (cell is None or earlier in self.excluded
                    or (self.reset_day is not None and earlier < self.reset_day)):
                continue
            window.append((earlier, cell))
        return window

    def _plain_window(self, day):
        """The window zero-collapse's non-zero test reads: every evaluable day of D-28..D-1 on or after the latest
        break reset, *including* days `_window` excludes because they belong to this
        series' own earlier candidate or episode. Without this, a day this tracker
        already opened a zero-collapse over looks non-zero again to the next one
        (since it was excluded from view), opening a second episode for what is
        really the same intermittent pattern. The episode's recorded range still
        comes from `_window`, unaffected by this."""
        window = []
        for offset in range(WINDOW_DAYS, 0, -1):
            earlier = day - offset * DAY
            cell = self.history.get(earlier)
            if cell is None or (self.reset_day is not None and earlier < self.reset_day):
                continue
            window.append((earlier, cell))
        return window

    def _open(self, detector):
        return any(episode.open and episode.detector == detector for episode in self.episodes)

    def _inside(self, episode, value):
        if episode.detector == "zero-collapse":
            return value != 0
        low, high = episode.baseline.get("min"), episode.baseline.get("max")
        return (low is None or value >= low) and (high is None or value <= high)

    def _evaluate(self, day, value, members):
        for episode in self.episodes:
            if not episode.open:
                continue
            if self._inside(episode, value):
                episode.recover_streak += 1
                if episode.recover_streak >= RECOVER:
                    episode.resolution, episode.resolved_day = "recovered", day
            else:
                episode.recover_streak = 0
        window = self._window(day)
        plain = self._plain_window(day)
        if (value == 0 and not self._open("zero-collapse")
                and len(plain) >= ZERO_MIN_WINDOW
                and all(cell.value != 0 for _, cell in plain)):
            if self.candidate is not None:
                # Release the dropped candidate's days back into the window that is
                # judging and recording this zero-collapse (the window that admitted
                # it), before any reset narrows windows for later days.
                self._release()
                window = self._window(day)
            # The plain window can pass while `_window` is empty: a long-open
            # episode on this same cell (a baseline candidate confirmed and never
            # recovered) excludes every day in range from `_window`, with no pending
            # candidate left to release. The range still comes from `_window`
            # when there is one; when an episode left open more than 28 days has
            # emptied it, the plain window stands in -- it just passed the non-zero
            # test above, so it has at least ZERO_MIN_WINDOW evaluable days to draw a
            # range from. A collapse is never skipped for want of a range: the open
            # episode it's alongside may itself be a rising one (an "up" baseline
            # episode never comes back down on its own), so this may be the only
            # finding that will ever say the series went to zero.
            self._episode("zero-collapse", day, day, _range(window or plain), "down", members)
            self._reset()
        self._baseline(day, value, window, members)
        for expect in self.expects:
            bounds = {"min": expect.get("min"), "max": expect.get("max")}
            below = bounds["min"] is not None and value < bounds["min"]
            above = bounds["max"] is not None and value > bounds["max"]
            open_already = any(episode.open and episode.detector == "expectation"
                               and episode.baseline == bounds for episode in self.episodes)
            if (below or above) and not open_already:
                self._episode("expectation", day, day, bounds, "down" if below else "up", members)

    def _baseline(self, day, value, window, members):
        if not self.baseline_enabled or self._open("zero-collapse") or self._open("baseline"):
            return
        candidate = self.candidate
        if candidate is not None:
            side = _side(value, candidate.baseline)
            if side == candidate.side:
                candidate.days.append(day)
                if len(candidate.days) >= CONFIRM:
                    self.candidate = None
                    episode = self._episode("baseline", candidate.first_day, day,
                                            candidate.baseline, candidate.side, candidate.members)
                    if candidate.acknowledged:
                        episode.resolution, episode.resolved_day = "acknowledged", day
                return
            self._drop()
            if side is None:
                return
            window = self._window(day)
        if len(window) < MIN_WINDOW:
            return
        baseline = _range(window)
        side = _side(value, baseline)
        if side is not None:
            self.candidate = Candidate(day, side, baseline, members, days=[day])

    def _release(self):
        self.excluded.difference_update(self.candidate.days)
        self.candidate = None

    def _drop(self):
        self._release()
        self._reset()

    def _episode(self, detector, first_day, detected_day, baseline, movement, members):
        cell = self.history[first_day]
        episode = Episode(self.key, detector, first_day, detected_day, baseline, movement,
                          {"day": first_day, "value": cell.value, "numerator": cell.numerator,
                           "denominator": cell.denominator}, members)
        self.episodes.append(episode)
        return episode

    def _acknowledge(self, day):
        for episode in self.episodes:
            if episode.open and episode.first_day <= day:
                episode.resolution, episode.resolved_day = "acknowledged", day
        if self.candidate is not None and self.candidate.first_day <= day:
            self.candidate.acknowledged = True
        self.pending_reset.append(day)

    def _reset(self):
        if self.pending_reset and not (self.candidate is not None and self.candidate.acknowledged):
            self.reset_day = max(self.pending_reset + ([self.reset_day] if self.reset_day else []))
            self.pending_reset = []

    def rebase(self, day, cells):
        """Replace the history of the 28 days before `day` with `cells`: an idle pool's
        values recomputed under the current member set."""
        for offset in range(1, WINDOW_DAYS + 1):
            earlier = day - offset * DAY
            cell = cells.get(earlier)
            if cell is not None and cell.evaluable and cell.value is not None:
                self.history[earlier] = cell
            else:
                self.history.pop(earlier, None)


def tracker_for(catalog, family, harness, model, category):
    names = {family, series_id(family, category)}
    breaks = [item["day"] for item in catalog.breaks
              if item["harness"] == harness and item["series"] in names]
    expects = [item for item in catalog.expects
               if model is None and item["harness"] == harness and item["series"] in names]
    return Tracker((family, harness, model, category), breaks, expects,
                   baseline=catalog.family(family).baseline)


def _volume(by_day, day):
    total = 0.0
    for offset in range(1, WINDOW_DAYS + 1):
        cell = by_day.get(day - offset * DAY)
        if cell is not None and cell.evaluable:
            total += cell.numerator
    return total


def _pooled_cell(by_category, members, day):
    present = [by_category[category].get(day) for category in sorted(members)]
    present = [cell for cell in present if cell is not None]
    if not present:
        return None
    numerator = sum(cell.numerator for cell in present)
    denominator = present[0].denominator
    value = numerator / denominator if denominator else None
    return type(present[0])(numerator, denominator, value, present[0].evaluable)


def _pooled_window(by_category, members, day):
    window = {}
    for offset in range(1, WINDOW_DAYS + 1):
        earlier = day - offset * DAY
        cell = _pooled_cell(by_category, members, earlier) if members else None
        if cell is not None:
            window[earlier] = cell
    return window


def _expected_categories(catalog, family, harness):
    """Categories named by an `[[expect]]` for this family and harness: never pooled,
    so the expectation is always checked (catalog.load rejects an expect on a
    shared-denominator family that names no category)."""
    return {split_series(item["series"])[1] for item in catalog.expects
            if item["harness"] == harness
            and split_series(item["series"])[0] == family.name}


def _derive_pooled(catalog, family, harness, model, by_category, first, last):
    categories = sorted(by_category)
    trackers = {category: tracker_for(catalog, family.name, harness, model, category)
                for category in categories}
    other = tracker_for(catalog, family.name, harness, model, OTHER)
    expected = _expected_categories(catalog, family, harness)
    for current in days(first, last):
        own = {category for category in categories
               if category in ALWAYS_OWN or category in expected or trackers[category].busy
               or _volume(by_category[category], current) >= catalog.min_share_rows}
        for category in categories:
            trackers[category].step(current, by_category[category].get(current),
                                    detect=category in own)
        if other.busy:
            members = other.members
        else:
            members = frozenset(set(categories) - own)
            other.rebase(current, _pooled_window(by_category, members, current))
        other.step(current, _pooled_cell(by_category, members, current) if members else None,
                   members=members or None)
    return [episode for tracker in (*trackers.values(), other) for episode in tracker.episodes]


def derive(cells, catalog, first, last):
    """Every episode over [first, last]: a pure function of the cells, catalog and breaks."""
    groups = defaultdict(dict)
    for (family, harness, model, category), by_day in cells.items():
        groups[(family, harness, model)][category] = by_day
    episodes = []
    for (name, harness, model) in sorted(groups, key=lambda key: tuple(str(part) for part in key)):
        family = catalog.family(name)
        by_category = groups[(name, harness, model)]
        if family.rule in ("share", "kind_share"):
            episodes.extend(_derive_pooled(catalog, family, harness, model, by_category, first, last))
            continue
        for category in sorted(by_category, key=str):
            tracker = tracker_for(catalog, name, harness, model, category)
            by_day = by_category[category]
            for current in days(first, last):
                tracker.step(current, by_day.get(current))
            episodes.extend(tracker.episodes)
    return episodes
