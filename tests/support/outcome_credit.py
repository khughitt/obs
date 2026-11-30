"""A task unit's outcome credit as `outcome_tasks.authorship` stores it: claims and writes
attributions for tests that need realistic rows."""
import json


def attribution(state, harness, unresolved=0, cross=None):
    values = [] if state == "unknown" else [harness, "gemini"] if state in ("mixed", "several") else [harness]
    found = {"factors": {"harness": {"state": state, "values": values},
                         "model": {"state": "unknown", "values": []},
                         "effort": {"state": "unknown", "values": []}}}
    if cross is None:
        return {**found, "authors": ["x"], "unresolved": unresolved, "uncleared": [], "reason": None,
                "version": "authorship-v4"}
    return {**found, "participants": [], "cross": cross, "version": "claims-v4"}


def credit(state="attributed", harness="claude-code", unresolved=0, writes=None):
    """A round's two attributions: claims in `state`, writes in `writes` (default the same)."""
    agreed = "agree" if state == "attributed" and writes in (None, "attributed") else \
        "write_unavailable" if state == "attributed" else "claim_unavailable"
    cross = {"harness": agreed, "model": "claim_unavailable", "effort": "claim_unavailable"}
    return json.dumps({"claims": attribution(state, harness, cross=cross),
                       "writes": attribution(writes or state, harness, unresolved)})
