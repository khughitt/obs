"""Claim windows: which session was working on which task, when, and which
task a review belongs to when it arrives while its task is parked.

Observed windows come from stamped lifecycle events; a task whose starts and resumes are
not all stamped falls back to the successful `tasks start|park|done|drop` commands
sessions ran (inferred). One claim per task at a time: an open ends any other holder's
window, a park ends its own session's (every holder's when unstamped), a close ends
every holder's. Windows decide write ownership strictly; review targets reach across a
park so a review is not lost between `park` and `resume`."""

import collections

EVENT_ACTIONS = {"start": "open", "resume": "open", "park": "park", "close": "close"}
COMMAND_ACTIONS = {"start": "open", "park": "park", "done": "close", "drop": "close"}


def _replay(steps, end_of, evidence):
    holders, out = collections.defaultdict(dict), []

    def end(task, session, at, reason):
        out.append({"session": session, "task_id": task, "start_ms": holders[task].pop(session),
                    "end_ms": at, "ended_by": reason, "evidence": evidence})

    for at, task, action, session in sorted(steps, key=lambda s: (s[0], s[2] == "open")):
        current = holders[task]
        if action == "open":
            for other in [s for s in current if s != session]:
                end(task, other, at, "takeover")
            current.setdefault(session, at)
        elif action == "park" and session is not None:
            if session in current:
                end(task, session, at, "park")
        else:
            for other in list(current):
                end(task, other, at, action)
    for task, current in holders.items():
        for session in list(current):
            end(task, session, end_of(session), "end")
    return out


def windows(events, commands, end_of):
    by_task = collections.defaultdict(list)
    for item in events:
        if item["kind"] in EVENT_ACTIONS:
            by_task[item["task_id"]].append(item)
    observed, fallback = [], set()
    for task, items in by_task.items():
        opens = [item for item in items if EVENT_ACTIONS[item["kind"]] == "open"]
        if opens and all(item["session_key"] for item in opens):
            observed += [(i["at_ms"], task, EVENT_ACTIONS[i["kind"]], i["session_key"]) for i in items]
        else:
            fallback.add(task)
    fallback |= {c["task_id"] for c in commands if c["task_id"] not in by_task}
    inferred = [(c["at_ms"], c["task_id"], COMMAND_ACTIONS[c["verb"]], c["session"])
                for c in commands if c["verb"] in COMMAND_ACTIONS and c["task_id"] in fallback]
    found = _replay(observed, end_of, "observed") + _replay(inferred, end_of, "inferred")
    return sorted(found, key=lambda w: (w["task_id"], w["start_ms"], w["session"]))


class Holding:
    """Claim windows resolved against a session's subagent-parent chain."""

    def __init__(self, found, parent_of):
        self.parent_of = parent_of
        self.by_session = collections.defaultdict(list)
        self.by_task = collections.defaultdict(list)
        for window in found:
            self.by_session[window["session"]].append(window)
            self.by_task[window["task_id"]].append(window)
        self.children = collections.defaultdict(set)
        for child, parent in parent_of.items():
            self.children[parent].add(child)

    def _chain(self, session):
        chain, seen = [], set()
        while session is not None and session not in seen:
            seen.add(session)
            chain.append(session)
            session = self.parent_of.get(session)
        return chain

    def _windows(self, session):
        return [w for key in self._chain(session) for w in self.by_session.get(key, ())]

    def holding(self, session, at_ms):
        return frozenset(w["task_id"] for w in self._windows(session)
                         if w["start_ms"] <= at_ms <= w["end_ms"])

    def review_target(self, session, at_ms):
        held = self.holding(session, at_ms)
        if held:
            return held
        found = self._windows(session)
        ended = [w for w in found if w["end_ms"] <= at_ms and w["ended_by"] in ("park", "close")]
        if not ended:
            return frozenset()
        last = max(w["end_ms"] for w in ended)
        if any(last < w["start_ms"] <= at_ms for w in found):
            return frozenset()
        return frozenset(w["task_id"] for w in ended if w["end_ms"] == last)

    def first_start(self, task_id):
        """The earliest start of the task's claim windows; None when it has none."""
        return min((w["start_ms"] for w in self.by_task.get(task_id, ())), default=None)

    def claimants(self, task_id, start_ms, end_ms):
        direct = {w["session"] for w in self.by_task.get(task_id, ())
                  if w["start_ms"] <= end_ms and w["end_ms"] >= start_ms}
        out, stack = set(direct), list(direct)
        while stack:
            for child in self.children.get(stack.pop(), ()):
                if child not in out:
                    out.add(child)
                    stack.append(child)
        return out
