"""Published session objects combine the decoder header with obs index facts."""
from datetime import datetime, timezone
import os
from pathlib import Path

from obs.harness import stores
from obs.session_logs import _place as sp
from obs.session_logs._lines import FileRead, ref


def _iso(ms):
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _shown(path: Path | None, roots) -> str | None:
    """A path home-relative (`<home>:<relpath>`) when it lies under a known root, else
    absolute."""
    if path is None:
        return None
    try:
        return ref(sp.place_of(Path(path), list(roots)))
    except ValueError:
        return str(path)


def _current(candidate: sp.Candidate, row: dict | None) -> bool | None:
    """None when the file cannot be measured (state missing or unreadable, or a failed
    stat); else false when the index holds no row for the file or the file has grown past
    the indexed span."""
    if candidate.place.store == "explicit" or candidate.state in ("missing", "unreadable", "vanished"):
        return None
    if row is None:
        return False
    try:
        size = os.stat(candidate.place.path).st_size
    except OSError:
        return None
    return size <= row["byte_offset"]


def session_object(read: FileRead | None, candidate: sp.Candidate, facts: sp.IndexFacts,
                   roots=()) -> dict:
    """The session object for one candidate. `read` is the file as read, or None when it was not
    (missing, unreadable, an alias): header values then come from the index's session row
    where it has one. Links: the file's native links, then the index's `parent_session` as
    a `child_to_parent` link with basis `index`, a separate entry, so a disagreement shows
    both. Models: every value and basis the file records, the child's `.meta.json` model as
    `requested`. `roots` places `read_path` and an alias's target home-relative."""
    if candidate.place.harness not in stores.READER_HARNESSES:
        raise ValueError(sp.refusal(candidate.place.harness))
    place = candidate.place
    row = None
    if candidate.file_id is not None:
        row = next((r for r in facts.files.values() if r["file_id"] == candidate.file_id), None)
    rows = [s for s in facts.sessions
            if candidate.file_id is not None and s["file_id"] == candidate.file_id
            and s["session_id"] == candidate.identity]
    header = read.header if read is not None else {}
    out = {"type": "session", "ref": ref(place), "harness": place.harness, "home": place.home,
           "profile": place.profile, "store": place.store, "session": candidate.identity}
    agent = header.get("agent") if read is not None else None
    if agent is None and place.harness == "claude-code":
        naming = candidate.path_facts if candidate.path_facts is not None else read.path_facts if read is not None else None
        if naming is not None and candidate.identity == naming["session"]:
            agent = naming["agent"]
        elif candidate.identity.startswith("agent-"):
            # Historical publication policy for recorded/index claims, independent of filenames.
            agent = candidate.identity[len("agent-"):]
    if agent is not None:
        out["agent"] = agent
    own_header = read is not None and header.get("session") == candidate.identity
    out["identity_basis"] = header["identity_basis"] if own_header else candidate.identity_basis
    out["relation"] = candidate.relation
    out["state"] = candidate.state
    if candidate.missing_since_ms is not None:
        out["missing_since"] = _iso(candidate.missing_since_ms)
    if candidate.read_path is not None:
        out["read_path"] = _shown(candidate.read_path, roots)
    if candidate.target is not None:
        out["target"] = _shown(candidate.target, roots)
    if read is not None:
        out.update(cwd=header.get("cwd"), entrypoint=header.get("entrypoint"),
                   first_at=header.get("first_at"), last_at=header.get("last_at"),
                   lines=header.get("lines"))
    else:
        first = rows[0] if rows else {}
        out.update(cwd=first.get("cwd"), entrypoint=None, first_at=_iso(first.get("start_ms")),
                   last_at=_iso(first.get("end_ms")), lines=None)
    links = [dict(link) for link in read.links] if read is not None else []
    for session_row in rows:
        parent = session_row.get("parent_session")
        link = {"kind": "child_to_parent", "target": parent, "basis": "index", "ref": None}
        if parent and link not in links:
            links.append(link)
    out["links"] = links
    models = [dict(m) for m in header.get("models", [])]
    out["models"] = models
    out["index"] = {"state": facts.state, "file_id": candidate.file_id,
                    "current": _current(candidate, row)}
    if header.get("divergent"):
        out["divergent"] = True
    return out
