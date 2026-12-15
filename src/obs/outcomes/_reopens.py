"""Eligible closes, reopens and close-time dispositions of one task. Pure.

Only `done` closes are eligible: drops, recurring completions and ambiguous closes are
not. A reopen is a start or resume after an eligible close and lasts until the next
close of any kind; one followed, before that close, by flow's commit-recovery gate note
is excluded (commit recovery, not rework). A task's reopen outcome is read over one window from its first eligible close;
later close episodes are not units."""

from obs.evidence import outcome_notes

RECOVERY = ("— reopened: commit", "— reopened: verified gate recorded commit ")
UNPARSED = "unparsed"   # a verified gate whose review field does not parse: counted, never dropped
NO_VERDICT = "no_verdict"   # a verified gate with no review field at all
REVIEW_DEFERRED = "review_deferred"   # a planned child's gate deferring its review to the parent's
REVIEW_COVERED = "review_covered"   # a consumer's gate relying on its primary task's combined review


def task_outcome(events):
    """`events`: the task's events in note order, each with `at_ms`, `kind`, `state` and
    `detail`. The dispositions are those of the last verified gate before the first
    eligible close: None when there is none, `NO_VERDICT` when it has no `review:` field,
    `REVIEW_DEFERRED` when that field defers the review to the task's planned parent (no
    review, so no dispositions, and never a review without findings), `REVIEW_COVERED` when it
    relies on another project's combined review (that task holds the dispositions, and is not
    read here), `UNPARSED` when that field does not parse."""
    first_close, last_close, pending, found, verified = None, None, None, [], None
    for event in events:
        if event["kind"] == "close" and event["state"] is not None:   # an ambiguous close is none
            if pending is not None:
                found.append(pending)
                pending = None
            if event["state"] == "done":
                last_close = event["at_ms"]
                first_close = first_close if first_close is not None else last_close
        elif event["kind"] in ("start", "resume") and last_close is not None and pending is None:
            pending = {"close_ms": last_close, "reopen_ms": event["at_ms"], "excluded": False}
        elif event["kind"] == "gate" and event["state"] == "verified" and first_close is None:
            verified = event["detail"] or ""   # a bare verified gate is a flow task too
        elif pending is not None and event["kind"] == "gate" and event["state"] == "implementing" \
                and (event["detail"] or "").startswith(RECOVERY):
            pending["excluded"] = True
    if pending is not None:
        found.append(pending)
    dispositions = None
    if verified is not None:
        if outcome_notes.review_deferral(verified) is not None:
            dispositions = REVIEW_DEFERRED
        elif outcome_notes.review_coverage(verified) is not None:
            dispositions = REVIEW_COVERED
        elif outcome_notes.review_field(verified) is None:
            dispositions = NO_VERDICT
        else:
            dispositions = outcome_notes.parse_dispositions(verified) or UNPARSED
    return {"first_close_ms": first_close, "reopens": found, "dispositions": dispositions}


def in_window(found, window_ms):
    """The single observation window `[first close, first close + window_ms]`:
    reopened when a reopen that is not excluded starts inside it."""
    start = found["first_close_ms"]
    inside = [r for r in found["reopens"]
              if start is not None and start <= r["reopen_ms"] <= start + window_ms]
    return {"reopened": any(not r["excluded"] for r in inside),
            "excluded": sum(r["excluded"] for r in inside)}
