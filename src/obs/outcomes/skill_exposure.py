"""Which flow skill revisions each closed flow-run unit ran under.

`flow-graph skill` writes a stamp into `skills/flow/SKILL.md` whose `inputs` digest covers the
skill's fragments, and a session that loads the skill keeps that stamp in its transcript.
Other rendered skills carry the same kind of stamp, so one counts only where the text before
it names the flow skill. Each gate note names the session that wrote it. The latest flow stamp
in that session's transcript at or before the gate is the revision the gate ran under. A gate without one keeps the reason
and is never assigned a revision from its date or the task's close.

Reads the index and the transcripts it names; writes nothing. Only digests and times leave a
transcript.
"""

import collections
import datetime
import json
from pathlib import Path
import re
import subprocess

from obs.outcomes import _windows
from obs.outcomes.overrides import PAST_SCOPED

SKILL_FILE = "skills/flow/SKILL.md"
STAMP = re.compile(rb"flow-render \d+; inputs sha256:([0-9a-f]{64}); body sha256:[0-9a-f]{64}")
MARK = b"flow-render "
# Every rendered skill carries such a stamp. What precedes it names the skill: the directory
# Claude Code's Skill tool prints, or the frontmatter a read of the file shows. Both end at a
# line break, which a JSONL record escapes.
FLOW_NAME = b"flow"
NAMED = re.compile(rb'(?:Base directory for this skill: [^"\\]*/|name: )([\w.-]+) *(?=\\)')
NAME_REACH = 2000   # bytes before a stamp that hold the frontmatter, its description included
TIME_FIELDS = ("timestamp", "created_at")
# Notes keep whole seconds, so a stamp later in the gate's own second still precedes it.
GATE_PRECISION_MS = 1000
EVIDENCE = {"stamp": "observed", "gate_session": "claimed", "exposure": "inferred"}


def _git(checkout: Path, *args: str, data: bytes | None = None) -> bytes:
    done = subprocess.run(["git", "-C", str(checkout), *args], input=data, capture_output=True, timeout=30)
    if done.returncode:
        raise ValueError(f"git {args[0]} failed in {checkout}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def history(checkout: Path) -> dict[str, dict]:
    """Each stamped `inputs` digest in the checkout's history, with the first commit that carried it."""
    commits = [entry.split() for entry in _git(
        checkout, "log", "--reverse", "--topo-order", "--format=%H %ct", "HEAD", "--", SKILL_FILE).decode().splitlines()]
    if not commits:
        raise ValueError(f"no history of {SKILL_FILE} in {checkout}")
    stream = _git(checkout, "cat-file", "--batch",
                  data="".join(f"{commit}:{SKILL_FILE}\n" for commit, _ in commits).encode())
    found: dict[str, dict] = {}
    offset = 0
    for commit, committed in commits:
        end = stream.index(b"\n", offset)
        header = stream[offset:end]
        offset = end + 1
        if header.endswith(b" missing"):   # the commit that removed the file
            continue
        size = int(header.rsplit(b" ", 1)[1])
        stamped = STAMP.search(stream, offset, offset + size)
        offset += size + 1
        if stamped:
            found.setdefault(stamped.group(1).decode(), {"commit": commit, "committed_ms": int(committed) * 1000})
    return found


def _flow_stamps(raw: bytes) -> tuple[set[bytes], bool]:
    """The flow skill's digests on a transcript line, and whether it shows any other stamp."""
    digests, others = set(), False
    for stamped in STAMP.finditer(raw):
        names = NAMED.findall(raw, max(0, stamped.start() - NAME_REACH), stamped.start())
        if names and names[-1] == FLOW_NAME:
            digests.add(stamped.group(1))
        else:
            others = True
    return digests, others


def _line_ms(raw: bytes) -> int | None:
    """A transcript line's own time, or None when it is not a record with one."""
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    for field in TIME_FIELDS:
        if isinstance(record.get(field), str):
            try:
                at = datetime.datetime.fromisoformat(record[field])
            except ValueError:
                return None
            return int(at.timestamp() * 1000) if at.tzinfo else None
    return None


class _Transcripts:
    """The stamps of each session, read once from every indexed file of that session."""

    def __init__(self, conn):
        self.paths = collections.defaultdict(set)
        for harness, session, path in conn.execute(
                "SELECT s.harness, s.session_id, COALESCE(f.read_path, f.path) "
                "FROM sessions s JOIN files f USING (file_id)"):
            self.paths[f"{harness}:{session}"].add(path)
        self.read = {}
        self.undated = self.mixed = self.other = self.missing_files = 0

    def _stamps(self, key: str) -> tuple[list[tuple[int, str]], bool]:
        """The session's `(at_ms, inputs)` stamps in time order, and whether any file could be read."""
        stamps, readable = [], False
        for path in sorted(self.paths[key]):
            try:
                handle = open(path, "rb")
            except FileNotFoundError:
                self.missing_files += 1
                continue
            readable = True
            with handle:
                for raw in handle:
                    if MARK not in raw:
                        continue
                    digests, others = _flow_stamps(raw)
                    self.other += others
                    if not digests:
                        continue
                    if len(digests) > 1:   # a diff or a log of the skill, not one loaded revision
                        self.mixed += 1
                        continue
                    at_ms = _line_ms(raw)
                    if at_ms is None:
                        self.undated += 1
                        continue
                    stamps.append((at_ms, digests.pop().decode()))
        return sorted(stamps, key=lambda stamp: stamp[0]), readable

    def at_gate(self, key: str | None, gate_ms: int) -> tuple[int | None, str | None, str | None]:
        """`(stamp_at_ms, inputs, missing)` for a gate that session wrote."""
        if key is None:
            return None, None, "no_session"
        if key not in self.paths:
            return None, None, "session_not_indexed"
        if key not in self.read:
            self.read[key] = self._stamps(key)
        stamps, readable = self.read[key]
        if not readable:
            return None, None, "transcript_missing"
        if not stamps:
            return None, None, "no_stamp"
        before = [stamp for stamp in stamps if stamp[0] < gate_ms + GATE_PRECISION_MS]
        if not before:
            return None, None, "stamp_after_gate"
        return *before[-1], None


def _unit(task_id: str, project: str, close_ms: int, gates: list, transcripts: _Transcripts) -> dict:
    rows = []
    for at_ms, state, key in gates:
        stamp_ms, inputs, missing = transcripts.at_gate(key, at_ms)
        rows.append({"state": state, "at_ms": at_ms, "at": _windows.iso_utc(at_ms), "session": key,
                     "inputs": inputs, "stamp_at_ms": stamp_ms, "missing": missing})
    revisions = list(dict.fromkeys(row["inputs"] for row in rows if row["inputs"]))
    return {"task_id": task_id, "project": project, "close_ms": close_ms, "closed_at": _windows.iso_utc(close_ms),
            "exposure": "unknown" if not revisions else "one" if len(revisions) == 1 else "multiple",
            "revisions": revisions, "complete": all(row["inputs"] for row in rows), "gates": rows}


def report(conn, committed: dict[str, dict], since_ms: int | None = None, project: str | None = None, *,
           until_ms: int | None = None) -> dict:
    """Units closed done in the window, grouped by the skill revisions their gates ran under.
    `committed` is `history` of the flows checkout."""
    if since_ms is not None and until_ms is not None and until_ms <= since_ms:
        raise ValueError("until must be after since")
    events = collections.defaultdict(list)
    for task_id, *event in conn.execute(
            "SELECT task_id, note_index, at_ms, kind, state, session_key FROM task_events "
            "WHERE kind IN ('close', 'gate') ORDER BY task_id, note_index"):
        events[task_id].append(event)

    transcripts = _Transcripts(conn)
    units, closed_tasks, missing_records = [], 0, 0
    for task_id, prefix, missing_since in conn.execute(
            "SELECT task_id, project, missing_since_ms FROM task_records ORDER BY task_id").fetchall():
        if project is not None and prefix != project:
            continue
        closes = [(index, at_ms) for index, at_ms, kind, state, _ in events[task_id]
                  if kind == "close" and state == "done" and _windows.within(at_ms, since_ms, until_ms)]
        if not closes:
            continue
        if missing_since is not None:
            missing_records += 1
            continue
        closed_tasks += 1
        close_index, close_ms = closes[-1]
        gates = [(at_ms, state, key) for index, at_ms, kind, state, key in events[task_id]
                 if kind == "gate" and index < close_index]
        if any(state in PAST_SCOPED for _, state, _ in gates):
            units.append(_unit(task_id, prefix, close_ms, gates, transcripts))

    by_revision = collections.defaultdict(lambda: {"one": [], "multiple": []})
    for unit in units:
        for inputs in unit["revisions"]:
            by_revision[inputs][unit["exposure"]].append(unit["task_id"])
    revisions = []
    for inputs, members in by_revision.items():
        source = committed.get(inputs)
        revisions.append({"inputs": inputs, "commit": source and source["commit"],
                          "committed_at": source and _windows.iso_utc(source["committed_ms"]), **members})
    revisions.sort(key=lambda row: (row["committed_at"] is None, row["committed_at"] or "", row["inputs"]))
    gates = [gate for unit in units for gate in unit["gates"]]
    exposures = collections.Counter(unit["exposure"] for unit in units)
    return {
        "evidence": dict(EVIDENCE),
        "skill": "flow",
        "window": {**_windows.days(since_ms, until_ms), "project": project},
        "coverage": {
            "closed_tasks": closed_tasks, "missing_records": missing_records, "units": len(units),
            **{name: exposures[name] for name in ("one", "multiple", "unknown")},
            "complete": sum(unit["complete"] for unit in units),
            "gates": len(gates), "gates_with_stamp": sum(gate["missing"] is None for gate in gates),
            "gates_missing": dict(sorted(collections.Counter(
                gate["missing"] for gate in gates if gate["missing"]).items())),
            "sessions_read": len(transcripts.read), "missing_files": transcripts.missing_files,
            "undated_stamps": transcripts.undated, "mixed_lines": transcripts.mixed,
            "other_stamps": transcripts.other,
        },
        "revisions": revisions,
        "unknown": [unit["task_id"] for unit in units if unit["exposure"] == "unknown"],
        "units": units,
    }


def render(found: dict) -> str:
    """Human-readable summary of `report`: coverage, then the unit ids of each revision."""
    window, coverage = found["window"], found["coverage"]
    lines = [
        f"outcomes skill-exposure skill={found['skill']} window={window['since'] or '*'}..{window['until'] or '*'} "
        f"project={window['project'] or 'all'} evidence="
        + ",".join(f"{part}:{kind}" for part, kind in found["evidence"].items()),
        "coverage: " + " ".join(f"{name}={coverage[name]}" for name in (
            "closed_tasks", "units", "one", "multiple", "unknown", "complete", "gates", "gates_with_stamp",
            "sessions_read", "missing_files", "missing_records", "undated_stamps", "mixed_lines",
            "other_stamps")),
    ]
    if coverage["gates_missing"]:
        lines.append("missing: " + " ".join(f"{reason}={count}" for reason, count in coverage["gates_missing"].items()))
    if not found["units"]:
        return "\n".join([*lines, "none"])
    for row in found["revisions"]:
        lines.append(f"revision {row['inputs'][:12]} commit={(row['commit'] or 'none')[:12]} "
                     f"{row['committed_at'] or '-'} one={len(row['one'])} multiple={len(row['multiple'])}")
        lines.extend(f"  {name}: {' '.join(row[name])}" for name in ("one", "multiple") if row[name])
    if found["unknown"]:
        lines.append(f"unknown: {' '.join(found['unknown'])}")
    return "\n".join(lines)
