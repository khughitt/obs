"""The read pipeline that `search` and `show` share: which file an
entry opens, how a group of files is read together, and how an object is shaped for the
stream. Read-only: it never writes to a store, to obs's state directory or to a task record.

Every file a run reads is listed by the decoder, opened at its size, decoded
with its copy group, projected through the reader role policy, then grouped into turns. The caller selects, adds task evidence where it needs
it, and emits; every emitted object has its text cut and its private `_` keys
dropped. Files are read in groups that copy detection needs together, loaded when the
first of them is due and dropped once yielded. Memory follows the largest group only when
the caller orders each group's files contiguously (`search` does, R46); interleaved groups
are all held until their last file is due."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from obs import decoder
from obs.decoder import FileOutput
from obs.harness import stores
from obs.session_logs import _place as sp
from obs.session_logs._lines import FileRead, Place, cut, lines, ref
from obs.session_logs import _roles
from obs.session_logs import _turns as st

CLASSIFIER = "session-logs-classifier/1"
FORMAT = "session-logs/1"
SAMPLE = 20  # a coverage list longer than this is cut, its count kept
# Copies hidden unless --copies; `ambiguous` is never collapsed.
COLLAPSED = frozenset({"request_blob", "resume_history", "fork_history", "compaction_history",
                       "event_mirror", "duplicate_file"})
MISSING_ROUTES = ["file", "replay"]  # --file on an archive mirror copy; replay (hq-d70879)


class Failure(Exception):
    """A run that cannot complete: exit 1 with `{"error": {kind, detail}}`. Raised
    only before the first object is yielded."""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


# ---------------------------------------------------------------------------------------
# Time and places
# ---------------------------------------------------------------------------------------

def iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    when = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def at_ms(at) -> int | None:
    """A record's `at` as epoch ms; None when it is absent or not a time."""
    if not isinstance(at, str) or not at:
        return None
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return int(when.timestamp() * 1000)


def root_for(place: Place, roots: list[sp.Root]) -> sp.Root:
    """The declared store containing a place's home-relative path."""
    root = sp.root_for_ref(place.home, place.relpath, roots)
    if root is None:
        raise ValueError(f"{ref(place)} is under no declared store")
    return root


def shown(path, roots) -> str | None:
    """A path home-relative when it lies under a known root, else absolute."""
    if path is None:
        return None
    try:
        return ref(sp.place_of(Path(path), roots))
    except ValueError:
        return str(path)


def missing_item(place: Place, read_path, roots) -> dict:
    """Coverage's entry for a missing file: its unreadable copy, or the routes."""
    item = {"ref": ref(place), "read_path": shown(read_path, roots)}
    if read_path is not None:
        item["read_path_state"] = "unreadable"
    else:
        item["routes"] = list(MISSING_ROUTES)
    return item


# ---------------------------------------------------------------------------------------
# Roots
# ---------------------------------------------------------------------------------------

def root_states(roots: list[sp.Root]) -> list[dict]:
    return sp.discovery_states(roots)


# ---------------------------------------------------------------------------------------
# The files a run reads
# ---------------------------------------------------------------------------------------

@dataclass
class Entry:
    place: Place                 # the logical place (store `replayed` for a read_path copy)
    path: Path                   # what is opened
    row: dict | None             # the index's file row
    mtime_ns: int
    order: int                   # root order, for duplicate detection's original
    listed: bool = True          # a store listing: a vanished rollout is looked for once
    candidate: sp.Candidate | None = None


@dataclass
class Loaded:
    read: FileRead | None = None
    turns: list = field(default_factory=list)
    size: int = 0
    failure: str | None = None   # vanished | unreadable


def mtime(path: Path) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def size_at_open(path: Path) -> int:
    with open(path, "rb") as handle:
        return os.fstat(handle.fileno()).st_size


def explicit_entry(given: str, client) -> Entry:
    """An explicit file's harness is established by the decoder before output."""
    path = Path(given)
    try:
        size = size_at_open(path)
    except OSError as error:
        raise Failure("unreadable_input", f"{given}: {type(error).__name__}: {error}") from error
    output = client.request([{"path": given, "size": size, "read_path": str(path.absolute())}], roots=[])[0]
    if output.status == "unknown_format":
        found = decoder.detect_explicit_format(client.root, path.absolute(), size)
        if found in stores.READER_PENDING:
            raise Failure("unsupported_harness", sp.refusal(found))
        raise Failure("unknown_format", f"no record in {path} matches a known format")
    if output.status != "ok":
        raise Failure("unreadable_input", f"{given}: {output.status}")
    harness = output.objects["file"]["harness"]
    return Entry(Place(harness, "file", None, "explicit", given, path), path, None,
                 mtime(path), 0, listed=False)


def store_entry(place: Place, path: Path, row: dict | None, listed: bool, roots: list[sp.Root],
                candidate: sp.Candidate | None = None) -> Entry:
    """An entry for a store file; `roots` is every root, in order, for its root order."""
    root = root_for(place, roots)
    return Entry(place, path, row, mtime(path),
                 next(n for n, r in enumerate(roots) if r.path == root.path), listed, candidate)


def components(entries: list[Entry], scope: str, roots: list[sp.Root]) -> list[list[Entry]]:
    """Groups copy detection must see together: a store search joins a Claude
    project directory's main files (resume copies) and one identity's files across roots
    (duplicate files); any other scope reads its few files as one group."""
    if scope != "store":
        return [entries] if entries else []
    parent: dict[int, int] = {}

    def find(n: int) -> int:
        while parent.setdefault(n, n) != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    owner: dict[tuple, int] = {}
    for n, entry in enumerate(entries):
        logical = root_for(entry.place, roots).home_path / entry.place.relpath
        if entry.place.harness == "codex":
            stem = PurePosixPath(entry.place.relpath).stem
            found = sp.filename_identity(logical, roots)
            keys = [("id", "codex", found["thread"] if found else stem)]
        else:
            naming = sp.path_facts(logical, roots)
            keys = [("id", "claude-code", naming["session"])]
            if naming["resume_group"] is not None:
                keys.append(("dir", entry.place.home, naming["resume_group"]))
        for key in keys:
            if key in owner:
                parent[find(n)] = find(owner[key])
            else:
                owner[key] = n
    groups: dict[int, list[Entry]] = {}
    for n, entry in enumerate(entries):
        groups.setdefault(find(n), []).append(entry)
    return list(groups.values())


_TRANSPORT = frozenset({"schema", "decoder", "object", "key", "request", "file", "rule", "basis",
                        "origin", "flags", "turn_id", "turn_end_message", "abort_reason", "readable_text",
                        "waits_for_user", "stop_class", "answer_phase", "offset", "end", "provisional",
                        "copy_basis", "copy_rule", "copy_scope", "conflict"})


def _link(link: dict) -> dict:
    return {key: (link["rule"] if key == "basis" else value) for key, value in link.items()
            if key not in {"rule", "copy_basis", "copy_rule", "copy_scope"}}


def _wire_file_ref(output: FileOutput) -> str:
    place = output.objects["file"]["place"]
    home = "file" if place["store"] == "explicit" else place["home"]
    return f"{home}:{place['relpath']}"


def _ref_field(data, key, translate):
    if data is not None and isinstance(data.get(key), str):
        return dict(data, **{key: translate(data[key])})
    return data


def _has_original_line(output: FileOutput, line: str, copy_kind: str) -> bool:
    key = "L" + line
    records = (output.objects[key],) if key in output.objects else (
        item for name, item in output.objects.items() if name.startswith(key + "#"))
    return any(item.get("object") == "record" and item.get("copy") != copy_kind for item in records)


def decoded(output: FileOutput, place: Place, raw: bool = False, *, root=None, origins=None) -> FileRead:
    """Keep normalized turn evidence in memory and project the historical stream on emission."""
    if place.harness not in stores.READER_HARNESSES:
        raise ValueError(sp.refusal(place.harness))
    wire_root = f"{root.observed['root']['home']}:{root.path.name}" if root is not None else None

    def local(value):
        if wire_root is not None and value.startswith(wire_root + "/"):
            return root.label + value[len(wire_root):]
        return value

    def original(value, copy_kind):
        if copy_kind in ("request_blob", "event_mirror"):
            return local(value)
        file, separator, line = value.rpartition("#L")
        mapped = origins.get(file, {}) if origins else {}
        if len(mapped) > 1:
            if copy_kind in ("duplicate_file", "resume_history"):
                other = {name: source for name, source in mapped.items() if name != ref(place)}
                mapped = (other if len(other) == 1 else
                          {name: source for name, source in other.items()
                           if _has_original_line(source, line, copy_kind)})
            if len(mapped) != 1:
                raise decoder.DecoderError(f"ambiguous original record reference {value}")
        return next(iter(mapped)) + separator + line if mapped else local(value)

    session = output.objects["session"]
    header = {key: value for key, value in session["header"].items()
              if key not in {"subagent_basis", "child_basis", "recorded_identity"}}
    links = [_link(link) for link in session["links"]]
    path_facts = output.objects["file"]["path_facts"]
    if root is not None and wire_root != root.label:
        if "models" in header:
            header["models"] = [_ref_field(model, "ref", local) for model in header["models"]]
        for index, link in enumerate(links):
            link = _ref_field(link, "ref", local)
            if "call" in link:
                link["call"] = _ref_field(link["call"], "ref", local)
            links[index] = link
        path_facts = _ref_field(path_facts, "ref", local)
    records, unparsed = [], []
    raw_of = {}
    for item in output.objects.values():
        if item.get("object") == "record":
            record = {key: value for key, value in item.items() if key != "raw"}
            if "call" in record:
                record["call"] = _ref_field(record["call"], "peer", local)
            if "model" in record:
                record["model"] = _ref_field(record["model"], "ref", local)
            if isinstance(record.get("original"), str):
                record["original"] = original(record["original"], record.get("copy"))
            record.update(home=place.home, profile=place.profile, store=place.store,
                          ref=ref(place, item["line"], item.get("block")))
            record["role"], record["role_basis"] = _roles.published(record, header)
            records.append(record)
        elif item.get("object") == "unparsed":
            text = item["raw"].encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
            unparsed.append({"type": "unparsed", "ref": ref(place, item["line"]), "reason": item["reason"],
                             "_raw": text, "_line": item["line"]})
        if raw and item.get("object") in {"record", "unparsed"}:
            raw_of[item["line"]] = item["raw"].encode("utf-8", errors="surrogateescape")
    return FileRead(place, records, unparsed, header, links, raw_of, path_facts)


def load(group: list[Entry], roots: list[sp.Root], client, facts=None, raw=False) -> dict[int, Loaded]:
    """Decode a copy group, resolve inherited context, publish roles, then derive turns."""
    out, sources, entries = {}, [], []
    for entry in sorted(group, key=lambda e: (e.order, e.place.relpath)):
        try:
            opened = sp.open_listed(entry.path, roots) if entry.listed else (entry.path, size_at_open(entry.path))
        except FileNotFoundError:
            opened = None
        except OSError:
            out[id(entry)] = Loaded(failure="unreadable")
            continue
        if opened is None:
            out[id(entry)] = Loaded(failure="vanished")
            continue
        path, size = opened
        place = entry.place if path == entry.path else sp.place_of(path, roots)
        logical = path if place.store != "replayed" else root_for(place, roots).home_path / place.relpath
        source = {"path": str(logical), "size": size}
        if logical != path or not path.is_absolute():
            source["read_path"] = str(path.absolute())
        sources.append(source)
        entries.append((entry, place, size))
    if not sources:
        return out
    store_roots = roots if any(place.store != "explicit" for _entry, place, _size in entries) else []
    # The pin uses root order to break duplicate ties when its basename cannot identify an archive.
    if any(root.store == "archived" and root.observed["root"]["store"] != "archived" for root in store_roots):
        store_roots = sorted(store_roots, key=lambda root: root.store == "archived")
    root_args = [{"harness": root.harness, "path": str(root.path)} for root in store_roots]
    outputs = client.request(sources, roots=root_args, raw=raw)
    unresolved = {thread for output in outputs.values() for thread in output.objects["session"]["unresolved_forks"]}
    context = []
    if facts is not None:
        for thread in sorted(unresolved):
            try:
                found = sp.candidates(thread, roots, facts)
            except ValueError:
                continue
            context.extend(str(candidate.read_path or candidate.place.path) for candidate in found
                           if candidate.relation == "own" and candidate.place.harness == "codex"
                           and candidate.state in {"readable", "changed"})
    unparsed = any(item.get("object") == "unparsed" for output in outputs.values()
                   for item in output.objects.values())
    if context or unparsed and not raw:
        # Raw unparsed text and its typed peers must describe one decoder snapshot.
        outputs = client.request(sources, roots=root_args, context=context, raw=raw or unparsed)
    origins = {}
    for number, (_entry, place, _size) in enumerate(entries):
        if outputs[number].status == "ok":
            origins.setdefault(_wire_file_ref(outputs[number]), {})[ref(place)] = outputs[number]
    for number, (entry, place, size) in enumerate(entries):
        output = outputs[number]
        client.held.pop(sources[number]["path"], None)
        if output.status != "ok":
            out[id(entry)] = Loaded(failure=output.status)
            continue
        root = root_for(place, roots) if place.store != "explicit" else None
        read = decoded(output, place, raw=raw, root=root, origins=origins)
        out[id(entry)] = Loaded(read=read, size=size, turns=st.turns(read))
    return out


def stream(entries: list[Entry], groups: list[list[Entry]], roots, client, facts=None, raw=False) \
        -> Iterator[tuple[Entry, Loaded]]:
    """Each entry in order with its loaded file; a group is read when its first file is
    due and each file is dropped once yielded. A group's files are held between its first and
    last entry, so `entries` should list each group contiguously."""
    group_of = {id(entry): group for group in groups for entry in group}
    loaded: dict[int, Loaded] = {}
    for entry in entries:
        if id(entry) not in loaded:
            loaded.update(load(group_of[id(entry)], roots, client, facts, raw=raw))
        yield entry, loaded.pop(id(entry))


# ---------------------------------------------------------------------------------------
# Shaping objects for the stream
# ---------------------------------------------------------------------------------------

def public(value: Any) -> Any:
    """`value` without private `_` keys, at any depth."""
    if isinstance(value, dict):
        return {k: public(v) for k, v in value.items() if not k.startswith("_")}
    if isinstance(value, list):
        return [public(v) for v in value]
    return value


def capped(items: list) -> dict:
    return {"count": len(items), "items": items[:SAMPLE]}


def cut_text(out: dict, limit: int) -> None:
    """`text` cut to `limit` bytes, with `text_bytes` and `truncated`."""
    text = out.get("text")
    if isinstance(text, str):
        out["text"], out["text_bytes"], out["truncated"] = cut(text, limit)


def cut_commands(out: dict, limit: int) -> None:
    """R39: `call.command` and `execution.command` are cut to --text-bytes like `text`; a
    cut one adds `command_bytes` (its full length) and `command_truncated`."""
    for key in ("call", "execution"):
        value = out.get(key)
        if not isinstance(value, dict) or not isinstance(value.get("command"), str):
            continue
        command, size, truncated = cut(value["command"], limit)
        if truncated:
            out[key] = dict(value, command=command, command_bytes=size, command_truncated=True)


def raw_lines(path: Path, size: int, read: FileRead) -> dict[int, bytes]:
    # Keep the historical availability check without pairing fresh bytes with an old hash.
    with path.open("rb"):
        return read.raw_of


def shaped(item: dict, text_bytes: int, raw: bool, raw_bytes: int,
           raw_of: dict[int, bytes]) -> dict:
    """A record (text and commands cut) or an unparsed line (marked `raw_match`), with its
    original line under --raw, cut at --raw-bytes; private keys dropped. `raw_of` holds
    the file's raw lines by number when `raw`."""
    if item["type"] == "record":
        out = {key: value for key, value in item.items() if key not in _TRANSPORT}
        cut_text(out, text_bytes)
        cut_commands(out, text_bytes)
        if raw:
            text = raw_of.get(item["line"], b"").decode("utf-8", errors="replace")
            out["raw"], _size, out["raw_truncated"] = cut(text, raw_bytes)
    else:
        out = {"type": "unparsed", "ref": item["ref"], "reason": item["reason"], "raw_match": True}
        if raw:
            out["raw"], _size, out["raw_truncated"] = cut(item["_raw"], raw_bytes)
    return public(out)


def index_block(facts: sp.IndexFacts, roots: list[sp.Root], now_ms: int) -> dict:
    """Coverage's `index`, with `coverage_start` for the run's roots."""
    last = facts.last_complete_run_ms
    return {"state": facts.state, "reason": facts.reason or None, "schema": facts.schema,
            "last_complete_run": iso(last),
            "age_minutes": (now_ms - last) // 60_000 if last is not None else None,
            "coverage_start": {root.label: iso(facts.coverage_start.get(root.path))
                               for root in roots},
            "rows_outside_roots": facts.rows_outside_roots if roots else None,
            "outside_root_paths": list(facts.outside_root_paths) if roots else []}
