"""One labelled edge of a trace: its evidence status, basis, source references, and either a
value or the reason it cannot be resolved."""

STATUSES = ("observed", "claimed", "inferred", "ambiguous", "unavailable")


def edge(status, basis, *, refs=None, value=None, reason=None):
    """An edge carries a value, or a reason when it cannot be resolved; never both."""
    if status not in STATUSES:
        raise ValueError(f"unknown evidence status {status!r}")
    if (value is None) == (reason is None):
        raise ValueError("an edge carries exactly one of value and reason")
    out = {"status": status, "basis": basis, "refs": list(refs or [])}
    if reason is not None:
        out["reason"] = reason
    else:
        out["value"] = value
    return out
