"""Task ids a subagent's dispatch prompt names: ids only, never text
(docs/reports.md)."""

from obs.evidence.followups import TASK_ID

def prompt_ids(prompt):
    """The sorted distinct task-id-shaped matches in a dispatch prompt."""
    return sorted(set(TASK_ID.findall(prompt))) if isinstance(prompt, str) else []
