"""`show` for the session-logs reader: a session id's, file ref's or record ref's
view, with its candidates, bounds, links one hop and changed lines. It ends with
coverage and answers `found` or `unknown`, never `not_found`. Files are read
through the shared pipeline (`obs.session_logs._read`). Read-only: it
never writes to a store, to obs's state directory or to a task record."""
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
import re
import socket
import sqlite3
from typing import Any, Iterator, Literal

from obs.harness import stores
from obs.session_logs import _place as sp
from obs.session_logs._lines import lines as physical_lines, ref, sha256 as line_sha256
from obs.session_logs._read import COLLAPSED, FORMAT, Entry, Failure, Loaded, capped, cut_text, \
    explicit_entry, index_block, load, missing_item, public, raw_lines, \
    root_for, root_states, shaped, store_entry
from obs.session_logs._lines import FileRead
from obs.session_logs._read import CLASSIFIER
from obs.session_logs import _sessions as ss
from obs.session_logs import _skeleton as sk

VIEWS = ("session", "turn", "lines", "skeleton")
SESSION_VIEW_LIMIT = 200  # turns, in the session and skeleton views
RECORD_VIEW_LIMIT = 500   # records in the turn and line views
# The links --links follows to a session; `sdk_dispatch` names a call, never one.
SESSION_LINKS = frozenset({"child_to_parent", "parent_to_child", "dispatch_binding", "continued_in"})
# A parent's link that binds a child through its dispatching call.
BINDINGS = frozenset({"parent_to_child", "dispatch_binding"})
_LINE_SUFFIX = re.compile(r"#L([0-9]+)(?:#([0-9]+))?$")
BY_VIEW = "by_view"  # ShowOptions.limit: the view's default


@dataclass
class ShowOptions:
    """Show options. `view` is `session`, `turn` (--turn), `lines` (--lines) or `skeleton`
    (--skeleton); a record ref always takes the turn view. `limit` caps the view's units:
    turns in the session and skeleton views, records in the turn and line views; `by_view`
    takes the view's default (200 turns, 500 records) and None is --no-limit. `injected`
    adds injected context to the skeleton view's steps."""
    view: str = "session"
    lines: tuple[int, int] | None = None
    links: bool = False
    copies: bool = False
    raw: bool = False
    text_bytes: int = 2000
    raw_bytes: int = 16384
    limit: int | None | Literal["by_view"] = BY_VIEW
    expect_sha256: str | None = None
    state_dir: str | None = None
    injected: bool = False


@dataclass(frozen=True)
class Target:
    """A parsed show target. `kind` is `session` (an id), `file` (`<home>:<path>`),
    `record` (`<home>:<path>#L<n>[#<b>]`), `explicit` (`file:<path>`) or `explicit_record`
    (`file:<path>#L<n>[#<b>]`)."""
    kind: str
    text: str
    session: str | None = None
    home: str | None = None
    path: str | None = None  # the relpath under the home, or an explicit file as given
    line: int | None = None
    block: int | None = None

    @property
    def record(self) -> bool:
        return self.kind in ("record", "explicit_record")


def parse_target(text: str) -> Target:
    """A show target. A session id has no `:`; a ref is `<home>:<path>`, with
    `#L<n>[#<b>]` for a record. A malformed one raises ValueError, a usage error."""
    if ":" not in text:
        if not text or "/" in text or text in (".", "..") or "\0" in text:
            raise ValueError(f"{text!r} is neither a session id nor a ref")
        return Target("session", text, session=text)
    home, _, rest = text.partition(":")
    if home == "agy" and "/" not in rest:
        raise ValueError("Antigravity session-logs needs reader support: obs-b09712")
    if home in ("claude-code", "codex") and "/" not in rest:
        raise ValueError(f"{text!r} is a harness stamp: give the bare session id")
    line = block = None
    found = _LINE_SUFFIX.search(rest)
    if found:
        line = int(found.group(1))
        block = int(found.group(2)) if found.group(2) is not None else None
        rest = rest[:found.start()]
        if line < 1:
            raise ValueError(f"{text!r}: lines count from 1")
    if not rest or "\0" in rest:
        raise ValueError(f"{text!r} names no file")
    if home == "file":
        return Target("explicit_record" if line else "explicit", text, path=rest, line=line,
                      block=block)
    if not home or "/" in home or rest.startswith("/") \
            or any(part in ("", ".", "..") for part in rest.split("/")):
        raise ValueError(f"{text!r} is not a <home>:<path under the home> ref")
    return Target("record" if line else "file", text, home=home, path=rest, line=line, block=block)


def effective_view(target: Target, view: str) -> str:
    """A record ref's view is the turn view; --lines and --skeleton take a file or
    session."""
    if view not in VIEWS:
        raise ValueError(f"{view!r} is not a show view")
    if target.record:
        if view in ("lines", "skeleton"):
            raise ValueError(f"--{view} takes a session or file target, not a record ref")
        return "turn"
    return view


def default_limit(view: str) -> int:
    return SESSION_VIEW_LIMIT if view in ("session", "skeleton") else RECORD_VIEW_LIMIT


@dataclass
class _Shown:
    """A file read for the view: its entry and candidate (None for an explicit file), the
    file as read, its size at open and its turns."""
    entry: Entry
    candidate: sp.Candidate | None
    read: FileRead
    size: int
    turns: list[dict]


class _Show:
    """One show: the target's candidates and files, the view's objects and coverage."""

    def __init__(self, target: str, opts: ShowOptions, env: dict, now_ms: int, client):
        self.target = parse_target(target)
        self.opts, self.now_ms = opts, now_ms
        self.view = effective_view(self.target, opts.view)
        self.limit = default_limit(self.view) if opts.limit == BY_VIEW else opts.limit
        if opts.expect_sha256 is not None and not self.target.record:
            raise ValueError("--expect-sha256 needs a record ref")
        if (opts.lines is not None) != (self.view == "lines"):
            raise ValueError("the lines view and --lines A-B go together")
        if opts.injected and self.view != "skeleton":
            raise ValueError("--injected needs --skeleton")
        explicit = self.target.kind in ("explicit", "explicit_record")
        self.roots = [] if explicit and not opts.links else sp.roots(env, client)
        if self.target.home is not None:
            sp.require_readable_homes((self.target.home,), self.roots)
        self.explicit = explicit_entry(self.target.path or "", client) if explicit else None
        try:
            obs_state = sp.state_dir(opts.state_dir, env)
        except sp.StateDirError as error:
            raise Failure("bad_state_dir", str(error)) from error
        self.obs_state = obs_state
        self.facts = sp.read_index(obs_state, now_ms, self.roots, [])
        self.client = client
        self.files_by_id = {row["file_id"]: row for row in self.facts.files.values()}
        # coverage
        self.root_entries: list[dict] | None = None  # set by the first lookup by id
        self.unreadable, self.vanished, self.missing, self.changed = [], [], [], []
        self.scanned = self.aliases = 0
        self.malformed, self.truncated = [], []
        self.copies: Counter = Counter()
        self.root_reads: Counter = Counter()
        self.root_bytes: Counter = Counter()
        self.sessions: list[dict] = []
        self.links_followed: list[dict] = []
        self.units = self.records_out = self.turns_out = self.unparsed_out = self.steps_out = 0
        self.skeleton_files: Counter = Counter()  # the skeleton view's files by token state
        self.skeleton_errors: list[str] = []  # index reads that failed
        self.hit = False
        self.emitted_sessions: set[str] = set()
        self.emitted_records: set[str] = set()
        self.noted: set[str] = set()  # file refs already counted in coverage
        self.built: dict[str, dict] = {}  # file ref -> its session object, built once
        self.shown_by_ref: dict[str, _Shown] = {}  # the view's files, kept for the view
        self.turn_cut: dict | None = None  # a record ref's turn cut by the limit
        # the target's own state, for the outcome
        self.failures: list[str] = []  # own files: unreadable | vanished | missing
        self.resolved = False
        self.alias = False
        self.line: dict | None = None  # a record target's line: ref, state, sha256

    # -- lookups --------------------------------------------------------------------------

    def _candidates(self, session_id: str) -> list[sp.Candidate]:
        """Every candidate of an id, recorded in coverage; the roots' states are
        taken at the first lookup."""
        if self.root_entries is None:
            self.root_entries = root_states(self.roots)
        try:
            found = sp.candidates(session_id, self.roots, self.facts)
        except ValueError:
            found = []
        self.sessions.append({"id": session_id, "candidates": len(found),
                              "own": sum(1 for c in found if c.relation == "own")})
        return found

    def _file_candidates(self) -> list[sp.Candidate]:
        """A file or record ref's candidates: the file itself first, then, when it is its
        identity's own file, its identity's other relations (never another own file)."""
        target = self.target
        root = sp.root_for_ref(target.home, target.path, self.roots)
        if root is None:
            return []
        path = root.home_path / target.path
        logical = ref(sp.place_of(path, self.roots))
        naming = sp.path_facts(path, self.roots)
        stem = naming["session"] if naming is not None else PurePosixPath(target.path).stem
        rollout = sp.filename_identity(path, self.roots)
        found = self._candidates(rollout["thread"] if rollout else stem)
        mine = next((c for c in found if ref(c.place) == logical), None)
        if mine is None:
            return []
        if mine.relation != "own":
            return [mine]
        return [mine] + [c for c in found if c.relation != "own"]

    # -- reading --------------------------------------------------------------------------

    def _entry(self, candidate: sp.Candidate) -> Entry:
        place = candidate.place
        return store_entry(place, place.path, self.files_by_id.get(candidate.file_id),
                           place.store != "replayed", self.roots, candidate)

    def _read_candidates(self, found: list[sp.Candidate], view: list[sp.Candidate]) \
            -> list[_Shown]:
        """Read what the view needs: its files together, so their copies are marked across
        them, and in the session view every other readable candidate alone, its
        session object built as soon as it is read and the read dropped. Unreadable,
        missing and alias candidates are recorded, never read."""
        viewed = {id(c) for c in view}
        if self.view != "session":  # the turn and line views show the view's files alone
            found = [c for c in found if id(c) in viewed]
        group = []
        for candidate in found:
            if candidate.relation == "alias":
                self.aliases += 1
                self.alias = self.alias or id(candidate) in viewed
                continue
            if candidate.state in ("missing", "unreadable", "vanished"):
                self._failed(candidate, candidate.state, id(candidate) in viewed)
                continue
            entry = self._entry(candidate)
            if id(candidate) in viewed:
                group.append((candidate, entry))
                continue
            item = load([entry], self.roots, self.client, self.facts, raw=self.opts.raw)[id(entry)]
            self._note_read(entry, item, candidate, False)
            self._built(candidate, item.read)
        loaded = load([entry for _c, entry in group], self.roots, self.client, self.facts, raw=self.opts.raw) if group else {}
        shown_files = []
        for candidate, entry in group:
            item = loaded[id(entry)]
            self._note_read(entry, item, candidate, True)
            if item.read is not None:
                shown = _Shown(entry, candidate, item.read, item.size, item.turns)
                shown_files.append(shown)
                self.shown_by_ref[ref(candidate.place)] = shown
        return shown_files

    def _failed(self, candidate: sp.Candidate, state: str, viewed: bool) -> None:
        if viewed:
            self.failures.append(state)
        if ref(candidate.place) in self.noted:
            return
        self.noted.add(ref(candidate.place))
        if state == "missing":
            self.missing.append(missing_item(candidate.place, candidate.read_path, self.roots))
        else:
            (self.vanished if state == "vanished" else self.unreadable).append(ref(candidate.place))

    def _late_failure(self, place, error: OSError, viewed: bool = False) -> None:
        state = "vanished" if isinstance(error, FileNotFoundError) else "unreadable"
        items = self.vanished if state == "vanished" else self.unreadable
        if ref(place) not in items:
            items.append(ref(place))
        if viewed:
            self.failures.append(state)
            if self.target.record:
                self.line = {"ref": self.target.text, "state": state}

    def _note_read(self, entry: Entry, item: Loaded, candidate: sp.Candidate | None,
                   viewed: bool) -> None:
        """Coverage for one file read, or one that failed to read; a file read again (a
        link back to it) is counted once."""
        text = ref(entry.place)
        if viewed:
            if item.read is None:
                self.failures.append(item.failure or "unreadable")
            else:
                self.resolved = True
        if text in self.noted:
            return
        self.noted.add(text)
        if item.read is None:
            (self.vanished if item.failure == "vanished" else self.unreadable).append(text)
            return
        self.scanned += 1
        if entry.place.store != "explicit":
            label = root_for(entry.place, self.roots).label
            self.root_reads[label] += 1
            self.root_bytes[label] += item.size
        if candidate is not None and candidate.state == "changed":
            self.changed.append(text)
        for record in item.read.records:
            if record.get("copy"):
                self.copies[record["copy"]] += 1
        for unparsed in item.read.unparsed:
            (self.malformed if unparsed["reason"] == "malformed" else self.truncated).append(
                {"ref": unparsed["ref"], "raw_match": True})

    # -- objects --------------------------------------------------------------------------

    def _object_for(self, candidate: sp.Candidate | None, read: FileRead | None) -> dict:
        """The session object; an explicit file (no candidate) was not looked up by id, so it
        has no relation."""
        if candidate is not None:
            return ss.session_object(read, candidate, self.facts, self.roots)
        if read is None:
            raise ValueError("an explicit file's session object needs the file as read")
        candidate = sp.Candidate(read.place, "", read.header.get("session") or "",
                                 read.header.get("identity_basis") or "", "readable", None,
                                 None, None)
        obj = ss.session_object(read, candidate, self.facts, self.roots)
        obj.pop("relation")
        return obj

    def _built(self, candidate: sp.Candidate | None, read: FileRead | None) -> dict:
        """The file's session object, built once and kept by its ref."""
        place = candidate.place if candidate is not None else read.place if read else None
        key = ref(place) if place is not None else ""
        if key not in self.built:
            self.built[key] = self._object_for(candidate, read)
        return self.built[key]

    def _emit_session(self, obj: dict, linked: dict | None = None) -> dict:
        out = dict(obj)
        if linked is not None:
            out["linked"] = linked
        self.emitted_sessions.add(out["ref"])
        return public(out)

    def _unit(self) -> bool:
        """Whether one more of the view's units (a turn, or a record) may be emitted."""
        if self.limit is not None and self.units >= self.limit:
            self.hit = True
            return False
        self.units += 1
        return True

    def _turn_object(self, turn: dict) -> dict:
        out = dict(turn)
        if out.get("final") is not None:
            out["final"] = dict(out["final"])
            cut_text(out["final"], self.opts.text_bytes)
        self.turns_out += 1
        return public(out)

    def _item(self, shown_file: _Shown, item: dict, raws: dict) -> dict:
        """A record or unparsed line shaped for the stream, the target line marked when its
        hash differs from the expected one."""
        opts = self.opts
        if opts.raw and not raws:
            raws.update(raw_lines(shown_file.read.place.path, shown_file.size, shown_file.read))
        out = shaped(item, opts.text_bytes, opts.raw, opts.raw_bytes, raws)
        line = item["line"] if item["type"] == "record" else item["_line"]
        if self.line is not None and self.line["state"] == "changed" and line == self.target.line:
            out["line_changed"] = True
            out["expected_sha256"] = opts.expect_sha256
        if out["type"] == "record":
            self.records_out += 1
            self.emitted_records.add(out["ref"])
        else:
            self.unparsed_out += 1
        return out

    def _hidden(self, record: dict, keep_line: int | None) -> bool:
        """Collapsed copies are hidden unless --copies, except on a line asked for."""
        return not self.opts.copies and record.get("copy") in COLLAPSED \
            and record["line"] != keep_line

    def _turn_items(self, read: FileRead, turn: dict, keep_line: int | None) -> list[dict]:
        """Every record of the turn in file order, each call followed by its paired result,
        and the unparsed lines inside its span."""
        records = [r for r in read.records
                   if r.get("turn") == turn["turn"] and not self._hidden(r, keep_line)]
        span = [r["line"] for r in read.records if r.get("turn") == turn["turn"]]
        unparsed = [u for u in read.unparsed if span and min(span) <= u["_line"] <= max(span)]
        ordered = sorted(records + unparsed, key=lambda item: (
            item["line"] if item["type"] == "record" else item["_line"], item.get("block") or 0))
        by_ref = {r["ref"]: r for r in records}
        out, seen = [], set()
        for item in ordered:
            if item["ref"] in seen:
                continue
            out.append(item)
            seen.add(item["ref"])
            peer = (item.get("call") or {}).get("peer") if item["type"] == "record" else None
            if item.get("role") == "tool_call" and peer in by_ref and peer not in seen:
                out.append(by_ref[peer])
                seen.add(peer)
        return out

    def _turn_with_records(self, shown_file: _Shown, turn: dict, keep_line: int | None,
                           raws: dict) -> Iterator[dict]:
        if self.limit is not None and self.units >= self.limit:
            self.hit = True  # no turn object without room for its records
            return
        yield self._turn_object(turn)
        for item in self._turn_items(shown_file.read, turn, keep_line):
            if not self._unit():
                return
            yield self._item(shown_file, item, raws)

    def _line_items(self, read: FileRead, first: int, last: int) -> list[dict]:
        records = [r for r in read.records if first <= r["line"] <= last]
        unparsed = [u for u in read.unparsed if first <= u["_line"] <= last]
        return sorted(records + unparsed, key=lambda item: (
            item["line"] if item["type"] == "record" else item["_line"], item.get("block") or 0))

    def _view(self, shown_files: list[_Shown]) -> Iterator[dict]:
        """The view's objects for the files read: turns (session view), turns with their
        records (turn view), or the records of lines A to B (line view)."""
        for shown_file in shown_files:
            raws: dict = {}
            if self.view == "session":
                for turn in shown_file.turns:
                    if not self._unit():
                        return
                    yield self._turn_object(turn)
            elif self.view == "turn":
                for turn in shown_file.turns:
                    yield from self._turn_with_records(shown_file, turn, None, raws)
                    if self.hit:
                        return
            elif self.view == "skeleton":
                yield from self._skeleton(shown_file)
                if self.hit:
                    return
            else:
                first, last = self.opts.lines or (1, 0)
                for item in self._line_items(shown_file.read, first, last):
                    if not self._unit():
                        return
                    yield self._item(shown_file, item, raws)

    def _file_facts(self, shown_file: _Shown) -> tuple[sk.FileFacts | None, str]:
        """The index's facts for a skeleton file, or None and why not: `not_indexed` for a
        file the index holds no row for or an index that cannot be read. A file whose
        indexed span changed is never complete."""
        candidate = shown_file.candidate
        if self.facts.state in sk.UNUSABLE_INDEX or candidate is None \
                or candidate.file_id is None:
            return None, "not_indexed"
        try:
            facts = sk.read_facts(self.obs_state, candidate.file_id, shown_file.size)
        except (ValueError, sqlite3.Error) as error:
            self.skeleton_errors.append(f"{type(error).__name__}: {error}")
            return None, "not_indexed"
        if candidate.state == "changed":  # the index read other bytes at this path
            facts.complete = False
        return facts, ""

    def _skeleton(self, shown_file: _Shown) -> Iterator[dict]:
        """Each turn with its span, calls and tokens, then its steps."""
        facts, unindexed = self._file_facts(shown_file)
        state = unindexed if facts is None else "indexed" if facts.complete else "partial"
        self.skeleton_files[state] += 1
        by_ref = {record["ref"]: record for record in shown_file.read.records}
        for turn in shown_file.turns:
            if not self._unit():
                return
            records = [item for item in self._turn_items(shown_file.read, turn, None)
                       if item["type"] == "record"]
            steps = [sk.step(record, by_ref, facts, self.opts.text_bytes) for record in records
                     if sk.is_step(record, self.opts.injected)]
            yield {**self._turn_object(turn), **sk.summary(records, steps, facts, unindexed)}
            self.steps_out += len(steps)
            yield from steps

    def _record_view(self, shown_file: _Shown) -> Iterator[dict]:
        """The turn view of a record ref: its turn and every record of it, or the line
        alone when it falls in no turn. A line past the end, an unparsed line, a missing
        block and a hash that differs from --expect-sha256 are recorded for the outcome."""
        target, read = self.target, shown_file.read
        found = None
        for line in physical_lines(read.place.path, shown_file.size):
            if line.number == target.line:
                found = line
                break
        if found is None:
            self.line = {"ref": target.text, "state": "absent"}
            return
        digest = line_sha256(found)
        expected = self.opts.expect_sha256
        state = "changed" if expected is not None and expected.lower() != digest else "present"
        self.line = {"ref": target.text, "state": state, "sha256": digest}
        if expected is not None:
            self.line["expected_sha256"] = expected
        raws: dict = {}
        on_line = [r for r in read.records if r["line"] == target.line]
        chosen = [r for r in on_line if target.block is None or r.get("block") == target.block]
        if not on_line:  # the target line is always shown, whatever the limit
            if state == "present":
                self.line["state"] = "unparsed"
            for item in [u for u in read.unparsed if u["_line"] == target.line]:
                self.units += 1
                yield self._item(shown_file, item, raws)
            return
        if not chosen:
            if state == "present":
                self.line["state"] = "block_absent"
                return
            chosen = on_line  # the line changed: its current records, marked
        turn_ref = chosen[0].get("turn")
        turn = next((t for t in shown_file.turns if t["turn"] == turn_ref), None)
        if turn is None:
            for item in on_line:
                self.units += 1
                yield self._item(shown_file, item, raws)
            return
        yield from self._target_turn(shown_file, turn, raws)

    def _target_turn(self, shown_file: _Shown, turn: dict, raws: dict) -> Iterator[dict]:
        """A record ref's turn: its records, cut by the limit to a window around the target
        line, whose records are always shown; the cut is recorded in coverage."""
        target = self.target.line
        items = self._turn_items(shown_file.read, turn, target)
        on_target = [n for n, item in enumerate(items)
                     if (item["line"] if item["type"] == "record" else item["_line"]) == target]
        keep = list(range(len(items)))
        if self.limit is not None and len(items) > self.limit:
            first = on_target[0] if on_target else 0
            start = max(0, min(first - self.limit // 2, len(items) - self.limit))
            keep = sorted(set(range(start, start + self.limit)) | set(on_target))
            self.hit = True
            self.turn_cut = {"records": len(items), "shown": len(keep), "before": keep[0],
                             "after": len(items) - 1 - keep[-1]}
        yield self._turn_object(turn)
        for n in keep:
            self.units += 1
            yield self._item(shown_file, items[n], raws)

    # -- links --------------------------------------------------------------

    def _links(self, shown_files: list[_Shown], links_of: dict[int, list[dict]]) -> Iterator[dict]:
        """One hop along the recorded links of the view's files: the linked sessions' own
        files' session objects, then the binding records, Claude's launch call and result
        and Codex's spawn call and `SubAgentActivity` item, wherever they are recorded: in
        the view's file for a link to a child, in the parent's for a link to a parent. A
        file already read for the view or a session object is not read again for its
        session object."""
        pending: list[dict] = []  # binding records, emitted after the session objects
        bound: set[tuple] = set()

        def bind(read: FileRead, size: int, link: dict) -> None:
            if link["kind"] not in BINDINGS or link["basis"] != "native_metadata" \
                    or not link.get("call"):
                return
            key = (ref(read.place), link["ref"], link["call"].get("ref"))
            if key in bound:
                return
            bound.add(key)
            refs = {link["ref"], link["call"].get("ref")}
            try:
                raws = raw_lines(read.place.path, size, read) if self.opts.raw else {}
            except OSError as error:
                self._late_failure(read.place, error)
                return
            for record in read.records:
                if record["ref"] in self.emitted_records:
                    continue
                if record["ref"] in refs or ref(read.place, record["line"]) in refs:
                    out = shaped(record, self.opts.text_bytes, self.opts.raw,
                                 self.opts.raw_bytes, raws)
                    out["binding"] = link["kind"]
                    self.records_out += 1
                    self.emitted_records.add(out["ref"])
                    pending.append(out)
        followed: dict[str, list[dict]] = {}
        for shown_file in shown_files:
            identity = shown_file.read.header.get("session")
            here = ref(shown_file.entry.place)
            for link in links_of.get(id(shown_file), []):
                target = link.get("target")
                if link["kind"] not in SESSION_LINKS or not isinstance(target, str):
                    continue
                bind(shown_file.read, shown_file.size, link)
                child = identity if link["kind"] == "child_to_parent" else None
                if target not in followed:
                    followed[target] = self._linked(target, child, bind)
                    self.links_followed.append({"kind": link["kind"], "target": target,
                                                "from": here, "own": len(followed[target])})
                for obj in followed[target]:
                    if obj["ref"] not in self.emitted_sessions:
                        yield self._emit_session(obj, {"kind": link["kind"], "from": here})
        yield from pending

    def _linked(self, session_id: str, child: str | None, bind) -> list[dict]:
        """A linked session's own files' session objects. Files not read yet are read
        together and dropped once their object (and, for a link from a child, the parent's
        binding records) is taken; a file already read is reused."""
        own = [c for c in self._candidates(session_id) if c.relation == "own"]
        fresh = [c for c in own if ref(c.place) not in self.built
                 and c.state in ("readable", "changed")]
        entries = {id(c): self._entry(c) for c in fresh}
        loaded = load(list(entries.values()), self.roots, self.client, self.facts, raw=self.opts.raw) if entries else {}
        out = []
        for candidate in own:
            key = ref(candidate.place)
            read, size = None, 0
            if id(candidate) in entries:
                item = loaded[id(entries[id(candidate)])]
                self._note_read(entries[id(candidate)], item, candidate, False)
                read, size = item.read, item.size
            elif key in self.shown_by_ref:
                read, size = self.shown_by_ref[key].read, self.shown_by_ref[key].size
            elif key not in self.built and candidate.state in ("missing", "unreadable", "vanished"):
                self._failed(candidate, candidate.state, False)
            obj = self._built(candidate, read) if key not in self.built else self.built[key]
            backs = [back for back in obj["links"] if child is not None
                     and back.get("target") == child and back["kind"] in BINDINGS]
            if backs and read is None and candidate.state in ("readable", "changed"):
                entry = self._entry(candidate)  # its read was dropped: read it again
                item = load([entry], self.roots, self.client, self.facts, raw=self.opts.raw)[id(entry)]
                read, size = item.read, item.size
            for back in backs:
                if read is not None:
                    bind(read, size, back)
            out.append(obj)
        return out

    # -- the run --------------------------------------------------------------------------

    def objects(self) -> Iterator[dict]:
        target = self.target
        if self.explicit is not None:
            item = load([self.explicit], self.roots, self.client, self.facts, raw=self.opts.raw)[id(self.explicit)]
            self._note_read(self.explicit, item, None, True)
            shown_files = [] if item.read is None else [
                _Shown(self.explicit, None, item.read, item.size, item.turns)]
            found: list[sp.Candidate | None] = [None] if shown_files else []
        else:
            if target.kind == "session":
                candidates = self._candidates(target.session or "")
                if not candidates and sp.unsupported_agy_session(target.session or "", self.roots, self.facts):
                    raise Failure("unsupported_harness",
                                  "Antigravity session-logs needs reader support: obs-b09712")
                view = [c for c in candidates if c.relation == "own"]
                self.alias = not view and any(c.relation == "alias" for c in candidates)
            else:
                candidates = self._file_candidates()
                self.alias = bool(candidates) and candidates[0].relation == "alias"
                view = candidates[:1]
            shown_files = self._read_candidates(candidates, view)
            found = list(candidates)
        links_of: dict[int, list[dict]] = {}
        for candidate in found:
            shown = next((f for f in shown_files if f.candidate is candidate), None)
            if self.view != "session" and shown is None:
                continue  # the turn and line views hold turns and records only
            obj = self._built(candidate, shown.read if shown is not None else None)
            if shown is not None:
                links_of[id(shown)] = obj["links"]
            if self.view == "session":
                yield self._emit_session(obj)
        if target.record:
            for shown_file in shown_files:
                try:
                    yield from self._record_view(shown_file)
                except OSError as error:
                    self._late_failure(shown_file.read.place, error, viewed=True)
        else:
            if self.view == "lines" and shown_files:
                first, last = self.opts.lines or (1, 0)
                if all((f.read.header.get("lines") or 0) < first for f in shown_files):
                    self.line = {"lines": [first, last], "state": "absent"}
            for shown_file in shown_files:
                try:
                    yield from self._view([shown_file])
                except OSError as error:
                    self._late_failure(shown_file.read.place, error, viewed=True)
        if self.opts.links:
            yield from self._links(shown_files, links_of)
        yield self.coverage()

    # -- coverage -------------------------------------------------------------------------

    def outcome(self) -> tuple[str, str]:
        """`found` when the target resolved to a readable file (and, for a record
        ref, to its unchanged line); otherwise `unknown`, never `not_found`."""
        if self.resolved:
            state = (self.line or {}).get("state", "present")
            if state in ("vanished", "unreadable"):
                return "unknown", f"{state}_file"
            if state != "present":
                return "unknown", f"line_{state}" if state in ("absent", "changed", "unparsed") \
                    else state
            return "found", "readable_record" if self.target.record else "readable_file"
        if any(root["state"] == "unreadable" for root in self.root_entries or []):
            return "unknown", "unreadable_root"
        for state, basis in (("unreadable", "unreadable_file"), ("vanished", "vanished_file"),
                             ("missing", "missing_without_copy")):
            if state in self.failures:
                return "unknown", basis
        if self.alias:
            return "unknown", "alias_not_read"
        state = self.facts.state
        if state != "used":
            return "unknown", "stale_index" if state == "stale" else f"index_{state}"
        has_related = any(s["candidates"] for s in self.sessions)
        return "unknown", "no_own_candidate" if has_related else "no_candidate"

    def _query(self) -> dict:
        given = asdict(self.opts)
        out = {"target": self.target.text, **given, "limit": self.limit}
        out["defaults"] = [name for name, value in asdict(ShowOptions()).items()
                           if given[name] == value]
        return out

    def coverage(self) -> dict:
        opts = self.opts
        roots = []
        for entry in self.root_entries or []:
            roots.append(dict(entry, files=self.root_reads[entry["root"]],
                              bytes=self.root_bytes[entry["root"]]))
        target: dict[str, Any] = {"text": self.target.text, "kind": self.target.kind,
                                  "view": self.view}
        if self.line is not None:
            target["line" if self.target.record else "lines"] = self.line
        if self.turn_cut is not None:
            target["turn_cut"] = self.turn_cut
        cov = {
            "type": "coverage", "format": FORMAT, "host": socket.gethostname(),
            "query": self._query(), "roots": roots,
            "index": index_block(self.facts, self.roots, self.now_ms),
            "window": {"since": None, "until": None, "since_default": False},
            "files": {"scanned": self.scanned, "skipped_by_mtime": 0, "skipped_by_cwd": 0,
                      "aliases": self.aliases, "unreadable": capped(self.unreadable),
                      "vanished": capped(self.vanished), "missing": capped(self.missing),
                      "changed": capped(self.changed)},
            "lines": {"malformed": capped(self.malformed), "truncated": capped(self.truncated)},
            "copies": {"by_kind": dict(sorted(self.copies.items())), "shown": opts.copies,
                       "limited_to_files_read": True},
            "limits": {"limit": self.limit, "hit": self.hit, "text_bytes": opts.text_bytes,
                       "raw_bytes": opts.raw_bytes},
            "matches": {"parsed": self.records_out + self.turns_out + self.steps_out,
                        "unparsed_raw": self.unparsed_out},
            "target": target,
        }
        if self.sessions:
            cov["sessions"] = capped(self.sessions)
        if opts.links:
            cov["links"] = {"followed": capped(self.links_followed)}
        if self.view == "skeleton":
            cov["skeleton"] = {"injected": opts.injected, "steps": self.steps_out,
                               "files": dict(sorted(self.skeleton_files.items())),
                               "index_errors": capped(self.skeleton_errors)}
        cov["outcome"], cov["outcome_basis"] = self.outcome()
        cov["rules"] = {"naming": sp.NAMING_RULE, "classifier": CLASSIFIER}
        return cov


def show(target: str, opts: ShowOptions, env: dict, now_ms: int, client=None) -> Iterator[dict]:
    """The objects of one show, lazily, coverage last: the target's view, then, with
    --links, what one hop adds. A Failure is raised before the first object; a malformed
    target or a view the target does not take raises ValueError (a usage error)."""
    if client is None:
        from obs.decoder import Client
        with Client(env, Path(__file__).resolve().parents[3], harnesses=stores.READER_WIRE) as owned:
            yield from show(target, opts, env, now_ms, owned)
        return
    run = _Show(target, opts, env, now_ms, client)
    yield from run.objects()
