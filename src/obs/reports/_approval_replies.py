"""Approvals the user gave in a transcript: a short typed reply, or an answered question tool.

Reads the interactive root sessions the index names, Codex and Claude Code only. Keeps where
each approval is, never its text. The wording rules are a cross-check on the typed decisions,
not a count of every permission: a bare "yes" or "proceed" is left out.
"""

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import datetime as dt
import json
import re

HARNESSES = ("claude-code", "codex")
WORKERS = 4
SHORT = 100     # characters: a longer turn counts only by its last line, as under a paste
ANSWER_TOOLS = ("request_user_input", "request_user_input_async")
REPLY = re.compile(r"(?:(?:yes|yep|ok|okay)\b)?[\s,.!;:-]*(?:i\s+)?"
                   r"(?:approved?|approving|authori[sz]ed?|approval granted)\b", re.I)
SPEAKER = re.compile(r"^\w+:\s*")
ASKS = re.compile(r"\b(?:approv|authori[sz])", re.I)

FILES = """
SELECT DISTINCT s.harness, s.session_id, COALESCE(f.read_path, f.path) AS path, s.start_ms, s.end_ms
FROM sessions s JOIN files f USING (file_id)
WHERE s.interactive = 1 AND COALESCE(s.subagent, 0) = 0 AND s.superseded_by IS NULL
  AND s.harness IN ('claude-code', 'codex') AND s.end_ms >= ? AND s.start_ms < ?
ORDER BY path
"""


@dataclass(frozen=True)
class Reply:
    session: str    # <harness>:<session id>
    at_ms: int
    form: str       # `reply` for typed text, `question` for a question tool
    path: str
    line: int

    @property
    def harness(self):
        return self.session.split(":", 1)[0]


def _injected(text):
    return text.startswith("# AGENTS.md") or (text.startswith("<") and not text.startswith("<pasted_content"))


def approves(text):
    """Whether a human turn is an approval: a short one that opens with it, or one whose last
    line does."""
    text = text.strip()
    if _injected(text):
        return False
    if len(text) <= SHORT:
        return REPLY.match(text) is not None
    last = text.splitlines()[-1].strip()
    return len(last) <= SHORT and REPLY.match(SPEAKER.sub("", last)) is not None


def _texts(content):
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text") or "" for part in content or () if isinstance(part, dict))


def _codex(line):
    """The time and form of what one line holds; `turn` is a typed turn that approves nothing."""
    if b'"role":"user"' not in line and b"request_user_input" not in line:
        return None
    record = json.loads(line)
    item = record.get("payload")
    if record.get("type") != "response_item" or not isinstance(item, dict):
        return None
    if item.get("type") == "message" and item.get("role") == "user":
        text = _texts(item.get("content"))
        if _injected(text.strip()):
            return None
        return record["timestamp"], "reply" if approves(text) else "turn"
    if item.get("type") == "function_call" and item.get("name") in ANSWER_TOOLS \
            and ASKS.search(item.get("arguments") or ""):
        return record["timestamp"], "question"
    return None


def _claude(line):
    if b'"type":"user"' not in line or (b'"tool_result"' in line and b'"answers"' not in line):
        return None
    record = json.loads(line)
    if record.get("type") != "user" or any(record.get(flag) for flag in ("isMeta", "isSidechain", "isCompactSummary")):
        return None
    result = record.get("toolUseResult")
    if isinstance(result, dict) and isinstance(result.get("answers"), dict):
        asked = any(ASKS.search(f"{question} {answer}") for question, answer in result["answers"].items())
        return (record["timestamp"], "question") if asked else None
    content = (record.get("message") or {}).get("content")
    return (record["timestamp"], "reply") if approves(_texts(content)) else None


def _read(source):
    """One transcript's approvals, or None when it cannot be read."""
    harness, session_id, path = source
    parse = _codex if harness == "codex" else _claude
    found = []
    try:
        with open(path, "rb") as lines:
            for number, line in enumerate(lines, 1):
                try:
                    hit = parse(line)
                except ValueError:
                    continue    # a partial last line, or one the harness cut
                if hit is not None:
                    at_ms = int(dt.datetime.fromisoformat(hit[0]).timestamp() * 1000)
                    found.append(Reply(f"{harness}:{session_id}", at_ms, hit[1], path, number))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None     # gone, or a record is not in the shape the harness wrote until now
    return _merged(found)


def _merged(found):
    """A Codex question is answered by the next typed turn: when that is an approval, the two
    are one."""
    return [reply for reply, after in zip(found, [*found[1:], None])
            if reply.form != "turn" and not (reply.harness == "codex" and reply.form == "question"
                                             and after is not None and after.form == "reply")]


def scan(conn, start_ms, end_ms):
    """The approvals given in the window, the sessions read, and how many files could not be."""
    sources = conn.execute(FILES, (start_ms, end_ms)).fetchall()
    jobs = [tuple(source[:3]) for source in sources]
    # Several gigabytes over eight weeks; one worker per file batch keeps a review short.
    with ProcessPoolExecutor(WORKERS) as pool:
        results = list(pool.map(_read, jobs, chunksize=8))
    seen, replies = set(), []
    for found in results:
        for reply in found or ():
            # A resumed or copied transcript repeats earlier records under a new session.
            key = reply.harness, reply.at_ms, reply.form
            if start_ms <= reply.at_ms < end_ms and key not in seen:
                seen.add(key)
                replies.append(reply)
    sessions = [{"harness": source[0], "start_ms": source[3], "end_ms": source[4]} for source in sources]
    return sorted(replies, key=lambda reply: reply.at_ms), sessions, results.count(None)
