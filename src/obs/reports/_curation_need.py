"""How much each project would gain from a curation pass now."""

from datetime import datetime
import math

# A count this large takes the whole scale, so a few huge counts cannot flatten the rest.
FULL_BACKLOG = 200
# Days since a pass before its backlog counts in full.
FULL_WAIT = 30
# Days without a task change that halve a project's weight.
IDLE_HALF_LIFE = 30


def backlog(count):
    """A count of changes on a log scale from 0 to 1."""
    return min(1.0, math.log1p(count) / math.log1p(FULL_BACKLOG))


def _days(since, as_of):
    return max(0.0, (as_of - datetime.fromisoformat(since)).total_seconds() / 86400)


def score(row, passes, created, largest, as_of):
    """Sum the column backlogs, each weighted by how long it has waited, then weight by
    project size and recent activity. A project never passed has waited since its first
    task. Unknown counts add nothing, and nor do an overlay's code and docs, whose
    commits are upstream's."""
    parts = {}
    for key, item in passes.items():
        count = row["activity"][key]["count"]
        since = item["completed_at"] if item else created
        if count is None or since is None or (row["overlay"] and key != "tasks"):
            parts[key] = 0.0
        else:
            parts[key] = backlog(count) * min(1.0, _days(since, as_of) / FULL_WAIT)
    size = math.log1p(row["total_tasks"] or 0) / math.log1p(largest) if largest else 0.0
    active = 2 ** (-_days(row["last_activity"], as_of) / IDLE_HALF_LIFE) if row["last_activity"] else 0.0
    return dict(score=sum(parts.values()) * size * active, backlog=parts, size=size, activity=active)
