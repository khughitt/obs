"""Task evidence for the session-logs reader: the task read through
`tasks show <id> --json`, never its file, and the sessions that hold evidence for it, in
four tiers, strongest first. Only the first two are ownership evidence; the other two
select a session and are labelled. Read-only: it runs no `tasks` write command."""
from datetime import datetime
import json
import subprocess

NO_ID = "no_id"
DUPLICATE_ID = "duplicate_id"
from obs.evidence import shell_clear

KINDS = ("provenance_stamp", "successful_task_command", "unsuccessful_task_command",
         "task_command")
TASKS_TIMEOUT_S = 60


class TasksFailed(Exception):
    pass


def read_task(task_id: str, env: dict) -> dict:
    """The `task` object of `tasks show <id> --json`, run with exactly `env`. A missing
    `tasks`, a non-zero exit, unparseable stdout, or a document whose `task` is not an
    object with this id raises TasksFailed."""
    if not task_id or task_id.startswith("-"):
        raise TasksFailed(f"{task_id!r} is not a task id")
    try:
        done = subprocess.run(["tasks", "show", task_id, "--json"], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=TASKS_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TasksFailed(f"tasks show {task_id}: {error}") from error
    if done.returncode != 0:
        raise TasksFailed(f"tasks show {task_id} exited {done.returncode}: {done.stderr.strip()}")
    try:
        document = json.loads(done.stdout)
    except json.JSONDecodeError as error:
        raise TasksFailed(f"tasks show {task_id}: stdout is not JSON: {error}") from error
    task = document.get("task") if isinstance(document, dict) else None
    if not isinstance(task, dict) or task.get("id") != task_id:
        raise TasksFailed(f"tasks show {task_id}: the document holds no task {task_id}")
    return task


def _ms(value, what: str) -> int:
    """An ISO 8601 time with an offset as epoch milliseconds; anything else raises."""
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise TasksFailed(f"{what} is not an ISO time: {value!r}") from error
    if when.tzinfo is None:
        raise TasksFailed(f"{what} has no UTC offset: {value!r}")
    return int(when.timestamp() * 1000)


def _notes(task: dict) -> list[dict]:
    notes = task.get("notes", [])
    if not isinstance(notes, list) or not all(isinstance(note, dict) for note in notes):
        raise TasksFailed(f"task {task.get('id')}: notes is not a list of objects")
    return notes


def earliest_ms(task: dict) -> int:
    """The smaller of the task's `created` and its first note's `at`."""
    created = _ms(task.get("created"), f"task {task.get('id')} created")
    notes = _notes(task)
    if not notes:
        return created
    return min(created, _ms(notes[0].get("at"), f"task {task.get('id')} note 0 at"))


def single_tasks_segment(command: str) -> bool:
    """Whether the command is exactly one segment, the `tasks` command itself, by obs's
    `shell_clear.chain` (leading assignments are not part of a segment's words)."""
    return ((c := shell_clear.chain(command)) is not None and len(c["segments"]) == 1
            and c["segments"][0][:1] == ["tasks"])


# Copies of another file's records: the copying session did not make these calls.
KNOWN_COPIES = frozenset({"resume_history", "fork_history", "duplicate_file"})
CallKey = tuple[str, str]  # (the record's own session, call id)


def _rank(record: dict) -> int | None:
    """Which record stands for a (session, call id): the file's own call, then an `ambiguous`
    one (it may be the file's own, R18), then a known copy. Other copies (a request blob, an
    event mirror, compaction history) repeat a call within its own file and stand for none."""
    copy = record.get("copy")
    if copy is None:
        return 0
    if copy == "ambiguous":
        return 1
    return 2 if copy in KNOWN_COPIES else None


def paired_calls(records: list[dict]) -> dict[CallKey, tuple[dict, dict | None]]:
    """Each (session, call id) to its call record and its result record (None while
    pending or for a known copy), keyed by each record's own `session`, so an index row
    resolves against its own session's record. Pass records `pair_calls` has paired and the
    copy marks have settled (pairing is within one file). Results, `no_id` and
    `duplicate_id` calls are not calls of their own. A known copy is kept, so a row from
    copied history finds the copy rather than the original."""
    by_ref = {record["ref"]: record for record in records}
    found: dict[CallKey, tuple[dict, dict | None]] = {}
    ranks: dict[CallKey, int] = {}
    for record in records:
        call = record.get("call")
        if (call is None or record.get("role") != "tool_call" or not isinstance(call.get("id"), str)
                or call.get("status") in (NO_ID, DUPLICATE_ID)):
            continue
        rank = _rank(record)
        key = (record["session"], call["id"])
        if rank is None or ranks.get(key, 3) <= rank:
            continue
        peer = call.get("peer")
        found[key] = (record, by_ref.get(peer) if peer is not None and rank < 2 else None)
        ranks[key] = rank
    return found


def _stamp(task: dict, n: int, note: dict) -> dict | None:
    """A stamped note as `provenance_stamp` evidence; None for a note with no stamp. A
    stamp that is not `<harness>:<id>` raises: it names no session."""
    value = note.get("harness_session")
    if value is None:
        return None
    harness, colon, session = value.partition(":") if isinstance(value, str) else ("", "", "")
    if not (harness and colon and session):
        raise TasksFailed(f"task {task['id']} note {n}: harness_session {value!r} is not "
                          "<harness>:<id>")
    at = note.get("at")
    return {"kind": "provenance_stamp", "session": session, "harness": harness,
            "ref": f"{task['id']}@{at}", "at_ms": _ms(at, f"task {task['id']} note {n} at"),
            "basis": "harness_session"}


def _tier(row: dict, call: dict | None, result: dict | None) -> tuple[str, str]:
    """A `task_commands` row's kind and basis. A row whose own record is a known copy is no
    second call and never ownership (basis `copy`). `ok` is sound for any other row (obs
    gives an all-`&&` chain the call's status); an error counts as an unsuccessful attempt
    only for a single `tasks` segment, since a chain's result belongs to the whole chain. A
    call the reader records no command for is `no_command`: Codex `exec` (code-mode) calls
    carry their shell commands inside a script, so a failed row from one stays tier 4."""
    if call is not None and call.get("copy") in KNOWN_COPIES:
        return "task_command", "copy"
    if row["status"] == "ok":
        return "successful_task_command", "index_status"
    if call is None:
        return "task_command", "call_unread"
    command = call["call"].get("command")
    if not isinstance(command, str):
        return "task_command", "no_command"
    if not single_tasks_segment(command):
        return "task_command", "chain"
    if result is not None and result["call"].get("is_error") is True:
        return "unsuccessful_task_command", "result_is_error"
    if row["status"] == "failed":
        return "unsuccessful_task_command", "index_status"
    if result is None:
        return "task_command", "no_result"
    return "task_command", "uncertain_status"


def _command(row: dict, calls: dict[CallKey, tuple[dict, dict | None]]) -> dict:
    call, result = calls.get((row["session_id"], row["call_id"]), (None, None))
    kind, basis = _tier(row, call, result)
    return {"kind": kind, "session": row["session_id"], "harness": row["harness"],
            "ref": call["ref"] if call is not None else None, "at_ms": row["at_ms"],
            "basis": basis, "verb": row["verb"], "call_id": row["call_id"], "seq": row["seq"],
            "original": call.get("original") if basis == "copy" else None,
            "index_status": row["status"],
            "result": result["ref"] if result is not None else None,
            "is_error": result["call"].get("is_error") if result is not None else None}


def evidence(task: dict, rows: list[dict],
             calls: dict[CallKey, tuple[dict, dict | None]]) -> list[dict]:
    """The task's evidence, strongest kind first: its stamped notes, then each of its
    `task_commands` rows classified with the call record of the row's own session
    (`paired_calls`); a row whose call was not read keeps a null ref. Rows repeating a
    (harness, session, call id, seq), as a duplicate file's do, are one command. Each entry
    is `{kind, session, harness, ref, at_ms, basis}`; a command entry adds its verb, call
    id, seq, the copied record's `original` (basis `copy`, else null), index status,
    result ref and the result's error flag."""
    found = [entry for n, note in enumerate(_notes(task))
             if (entry := _stamp(task, n, note)) is not None]
    seen = set()
    for row in rows:
        if row["task_id"] != task["id"]:
            raise ValueError(f"a task_commands row for {row['task_id']} is not {task['id']}'s")
        key = (row["harness"], row["session_id"], row["call_id"], row["seq"])
        if key in seen:
            continue
        seen.add(key)
        found.append(_command(row, calls))
    return sorted(found, key=lambda entry: KINDS.index(entry["kind"]))
