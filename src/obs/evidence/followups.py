"""Follow-up links: which later task concerns which closed task. Mentions are
indexed without text; candidates go out to a judge with their text in a scratch file; the
judge's answers come back as a private, append-only judgments file under the state dir,
which is read at derivation time and never copied into the index or the repository."""

import json
import os
import re

RUBRIC = "followup-rubric-v3"
KINDS = ("defect", "change", "extension", "none")
TASK_ID = re.compile(r"\b[a-z0-9]+-[0-9a-f]{6}\b")
FILE = "followup-judgments.jsonl"
FIELDS = ("followup", "concerned", "kind", "rubric", "judge")
NOTES = 3   # the candidate's first notes are read, as the judge reads them


def _notes(task):
    return [(note or {}).get("text") or "" for note in (task.get("notes") or [])[:NOTES]]


def mentions(task):
    """(mentioned id, field) pairs over `source`, `title`, `long_title`, `tldr`, `body` and
    the first notes: fields in name order, ids in order of appearance, the task's own id left out."""
    fields = {"source": task.get("source") or "", "title": task.get("title") or "",
              "long_title": task.get("long_title") or "", "tldr": task.get("tldr") or "",
              "body": task.get("body") or "", "notes": "\n".join(_notes(task))}
    found = []
    for field in sorted(fields):
        for match in TASK_ID.finditer(fields[field]):
            pair = (match.group(0), field)
            if match.group(0) != task["id"] and pair not in found:
                found.append(pair)
    return found


def candidates(conn, judgments):
    """Pairs to judge: a mention whose task was created after the mentioned task's first
    eligible close, with no recorded `concerns:` note for the pair and no judgment under
    the current rubric (`none` included, which leaves no link row)."""
    judged = {(row["followup"], row["concerned"]) for row in judgments if row["rubric"] == RUBRIC}
    rows = conn.execute(
        "SELECT DISTINCT m.task_id, m.mentioned FROM task_mentions m "
        "JOIN task_records f ON f.task_id = m.task_id "
        "JOIN outcome_tasks c ON c.task_id = m.mentioned "
        "WHERE f.created_ms > c.first_close_ms "
        "AND NOT EXISTS (SELECT 1 FROM outcome_links l WHERE l.followup = m.task_id "
        "  AND l.concerned = m.mentioned AND l.evidence = 'claimed') "
        "ORDER BY m.task_id, m.mentioned")
    return [{"followup": f, "concerned": c} for f, c in rows if (f, c) not in judged]


# The concerned task's notes the judge does not read: lifecycle markers whose times the
# record already carries, and retention and attachment bookkeeping.
MARKERS = ("created", "started", "resumed")
BOOKKEEPING = ("took over ", "arm:", "trial:", "retained:", "retained branch ref:",
               "retention operation:", "retention checkpoint:", "attached:")
LIFECYCLE = ("created", "started", "completed", "closed")


def _record_notes(task):
    return [{"at": note.get("at"), "text": note.get("text") or ""}
            for note in task.get("notes") or []
            if (note.get("text") or "") not in MARKERS
            and not (note.get("text") or "").startswith(BOOKKEEPING)]


def export(pairs, show):
    """Each pair with the judge's inputs (see docs/rubrics/followup-links-v3.md), through `show(task_id)`:
    both tasks' titles (with `long_title` and `tldr` when set), bodies and lifecycle times
    (`created`, `started`, `completed`, `closed` when set); the follow-up's first notes; and the
    concerned task's record: its `spec`, `plan` and references when set and every note but
    lifecycle markers and bookkeeping, each with its time."""
    def text(task_id, concerned):
        task = show(task_id)
        found = {"title": task.get("title") or ""}
        found.update({key: task[key] for key in ("long_title", "tldr") if task.get(key)})
        found["body"] = task.get("body") or ""
        found.update({key: task[key] for key in LIFECYCLE if task.get(key)})
        if not concerned:
            return {**found, "notes": _notes(task)}
        found.update({key: task[key] for key in ("spec", "plan") if task.get(key)})
        if task.get("refs"):
            found["refs"] = [{key: ref[key] for key in ("relation", "reference", "description") if ref.get(key)}
                             for ref in task["refs"]]
        return {**found, "notes": _record_notes(task)}
    return [{**pair, "followup_text": text(pair["followup"], False),
             "concerned_text": text(pair["concerned"], True)} for pair in pairs]


def _valid(row, rubric=None):
    """A judgment row; `rubric`, when given, is the only rubric it may carry. A stored row
    may carry an older rubric (it is kept, and derivation reads only the current one)."""
    if not isinstance(row, dict) or set(row) != set(FIELDS):
        raise ValueError(f"judgment must have exactly {', '.join(FIELDS)}")
    if not all(isinstance(row[name], str) and row[name] for name in FIELDS) \
            or row["kind"] not in KINDS or (rubric is not None and row["rubric"] != rubric) \
            or not TASK_ID.fullmatch(row["followup"]) or not TASK_ID.fullmatch(row["concerned"]) \
            or row["followup"] == row["concerned"]:
        raise ValueError(f"invalid judgment for {row.get('followup')} -> {row.get('concerned')}")
    return row


def load_judgments(state_dir, canonical):
    """Every judgment with canonical ids, in file order so later rows still win.
    The ledger keeps the ids as judged. Invalid lines fail naming the file and line."""
    path = os.path.join(state_dir, FILE)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rows.append(_valid(json.loads(line)))
            except ValueError as error:   # json.JSONDecodeError is a ValueError
                raise ValueError(f"{path}:{number}: {error}") from error
    mapping = canonical({row[name] for row in rows for name in ("followup", "concerned")})
    return [{**row, "followup": mapping[row["followup"]], "concerned": mapping[row["concerned"]]}
            for row in rows]


def append_judgments(state_dir, rows):
    """Append judgments under the current rubric; every row is validated first, so an
    invalid one writes nothing. The file is private to the user (0600). A file whose last
    line is torn (it does not end in a newline) is refused, unchanged: an append would
    glue onto the torn line and make the whole file unreadable."""
    rows = [_valid(row, RUBRIC) for row in rows]
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    path = os.path.join(state_dir, FILE)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = os.pread(fd, size, 0).count(b"\n") + 1
            raise ValueError(f"{path}:{line}: last line is torn (no final newline); repair it before appending")
        os.fchmod(fd, 0o600)
        data = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode()
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)
