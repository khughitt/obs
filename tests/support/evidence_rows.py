"""The call-evidence rows an index keeps from adapter output, shared by the adapter tests."""

EVIDENCE_TABLES = ("file_writes", "shell_calls", "task_commands")


def kept(rows):
    """The rows an index keeps: the latest row per key wins, as INSERT OR REPLACE does."""
    latest = {}
    for row in rows:
        if row["table"] in EVIDENCE_TABLES:
            latest[(row["table"], row["call_id"], row["seq"])] = row
    return latest


def final(rows):
    """The kept rows without `resolved` ones (a pending write settled under another key),
    as reports drop them."""
    return {key: value for key, value in kept(rows).items() if value.get("status") != "resolved"}
