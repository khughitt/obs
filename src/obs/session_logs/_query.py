"""`search` for the session-logs reader: which files and records a query selects,
how a pattern matches, the coverage object every run ends with and the outcome it
supports. Read-only: it never writes to a store, to obs's state directory or to a
task record.

Files are read through the shared pipeline (`obs.session_logs._read`): listed, read with
their harness's reader, copies marked across the files read together, calls paired
and turns built. This module adds task evidence, then selects, matches and
emits, with text cut at `--text-bytes` and private `_` keys dropped. Coverage comes last.

A store search reads files in groups that copy detection needs together (a Claude project
directory's main files, one identity's files across roots) and emits each group whole
before the next (R46): under `--sort activity` groups go newest member first and files
newest first inside a group, under `--sort path` by their first path; `--reverse` flips
the whole order. A group is loaded when its first file is due and each file dropped once
emitted, so memory follows the largest group rather than the whole window. Coverage's
`query.sort_basis` names the order."""
from collections import Counter
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import os
from pathlib import Path
import re
import socket
from typing import Callable, Iterator

from obs.harness import stores
from obs.session_logs import _place as sp
from obs.session_logs._lines import Place, ref, unescape_lenient
from obs.session_logs._read import COLLAPSED, FORMAT, Entry, Failure, Loaded, at_ms, capped, \
    components, cut_text, explicit_entry, index_block, iso, load, \
    missing_item, public, raw_lines, root_for, root_states, shaped, store_entry, stream
from obs.session_logs._lines import FileRead
from obs.session_logs._read import CLASSIFIER
from obs.session_logs import _sessions as ss
from obs.session_logs import _tasks

DAY_MS = 86_400_000
DEFAULT_WINDOW_DAYS = 30
SORTS = ("activity", "path")
ROLES = ("human", "assistant", "tool_call", "tool_output", "injected", "dispatch", "metadata",
         "unknown")
STORES = ("live", "archived", "replayed", "explicit")
WHEN = re.compile(r"(\d{4}-\d{2}-\d{2})|(\d+)([dw])")


@dataclass
class Query:
    """One field per option, plus the output mode and bounds. `since` and
    `until` keep the `when` text as given; the run resolves them against its clock."""
    pattern: str | None = None
    regex: bool = False
    case: bool = False
    harness: list[str] = field(default_factory=list)
    home: list[str] = field(default_factory=list)
    profile: list[str] = field(default_factory=list)
    store: list[str] = field(default_factory=list)
    session: list[str] = field(default_factory=list)
    task: str | None = None
    mentions: bool = False
    file: list[str] = field(default_factory=list)
    cwd: str | None = None  # absolute: the CLI resolves a relative one (R47)
    since: str | None = None
    until: str | None = None
    all_time: bool = False
    role: list[str] = field(default_factory=list)
    kind: list[str] = field(default_factory=list)
    tool: list[str] = field(default_factory=list)
    call: list[str] = field(default_factory=list)
    copies: bool = False
    state_dir: str | None = None
    mode: str = "records"
    limit: int | None = 50
    text_bytes: int = 2000
    raw: bool = False
    raw_bytes: int = 16384
    sort: str = "activity"
    reverse: bool = False


# ---------------------------------------------------------------------------------------
# Matching and time
# ---------------------------------------------------------------------------------------

def matcher(pattern: str | None, regex: bool, case: bool) -> Callable[[str], bool]:
    """A literal compares `casefold()` of the pattern and the text unless `case`; a
    regex is compiled with IGNORECASE unless `case`, and the expression is never folded.
    No pattern matches every text."""
    if pattern is None:
        return lambda _text: True
    if regex:
        compiled = re.compile(pattern, 0 if case else re.IGNORECASE)
        return lambda text: compiled.search(text) is not None
    if case:
        return lambda text: pattern in text
    folded = pattern.casefold()
    return lambda text: folded in text.casefold()


def is_when(value: str) -> bool:
    """Whether `value` is a `when` (`YYYY-MM-DD`, `<n>d`, `<n>w`) naming a real day."""
    found = WHEN.fullmatch(value)
    if found is None:
        return False
    if found.group(1):
        try:
            date.fromisoformat(found.group(1))
        except ValueError:
            return False
    return True


def _day_ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)


def when_ms(value: str, now_ms: int, end: bool) -> int:
    """A `when` as epoch ms, in UTC. A date is its first millisecond, or with `end` its
    last (the bounds are inclusive); `<n>d` and `<n>w` are that long before now."""
    found = WHEN.fullmatch(value)
    if found is None:
        raise ValueError(f"{value!r} is not a when value")
    if found.group(1):
        start = _day_ms(date.fromisoformat(found.group(1)))
        return start + DAY_MS - 1 if end else start
    return now_ms - int(found.group(2)) * (7 if found.group(3) == "w" else 1) * DAY_MS


def window(q: Query, now_ms: int) -> tuple[int | None, int | None, bool]:
    """(since, until, since is the default) in ms. Without --session, --task,
    --file, --since or --all-time the window is the 30 days ending at --until, or today."""
    until = when_ms(q.until, now_ms, end=True) if q.until else None
    if q.since:
        return when_ms(q.since, now_ms, end=False), until, False
    if q.all_time or q.session or q.task or q.file:
        return None, until, False
    if q.until is not None and until is not None:
        found = WHEN.fullmatch(q.until)
        if found is None:
            raise ValueError(f"{q.until!r} is not a when value")
        if not found.group(1):
            return until - DEFAULT_WINDOW_DAYS * DAY_MS, until, True
        last = date.fromisoformat(q.until)
    else:
        last = datetime.fromtimestamp(now_ms / 1000, timezone.utc).date()
        until = _day_ms(last) + DAY_MS - 1
    return _day_ms(last - timedelta(days=DEFAULT_WINDOW_DAYS)), until, True


def scope_of(q: Query) -> str:
    """`explicit`, `task`, `session` or `store`: which rule decides `not_found`."""
    if q.file:
        return "explicit"
    if q.task:
        return "task"
    if q.session:
        return "session"
    return "store"


# ---------------------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------------------

def outcome(cov: dict, scope: str) -> tuple[str, str]:
    """Read the outcome from coverage: `found` with one parsed match; `not_found` when every
    condition for the scope holds; otherwise `unknown`, its basis the first that failed.
    For `not_found`, no symlinked transcript in scope went unread (`show`'s
    `alias_not_read`), and no collapsed copy matched (R45): a copy with no original in
    scope, such as a request blob's system text or a compaction summary, holds text found
    nowhere else."""
    if cov["matches"]["parsed"] > 0:
        return "found", "parsed_match"
    files = cov["files"]
    if any(root["state"] == "unreadable" for root in cov["roots"]):
        return "unknown", "unreadable_root"
    for name, basis in (("unreadable", "unreadable_file"), ("vanished", "vanished_file"),
                        ("missing", "missing_without_copy")):
        if files[name]["count"]:
            return "unknown", basis
    if files["aliases_not_read"]["count"]:
        return "unknown", "alias_not_read"
    if cov["matches"]["unparsed_raw"]:
        return "unknown", "unparsed_raw_match"
    if cov["matches"]["collapsed_copies"]:
        return "unknown", "collapsed_copy_match"
    if scope == "explicit":
        return "not_found", "explicit_files"
    if not cov["roots"]:  # a place selection naming no root: nothing was looked at
        return "unknown", "no_root_selected"
    index = cov["index"]
    if index["state"] != "used":
        return "unknown", "stale_index" if index["state"] == "stale" else f"index_{index['state']}"
    if index["rows_outside_roots"]:
        return "unknown", "index_roots_mismatch"
    starts = index["coverage_start"]
    if scope in ("session", "task"):
        if any(not session["own"] for session in cov["sessions"]):
            return "unknown", "no_candidate"
        for session in cov["sessions"]:
            for entry in session["files"]:
                start, first = at_ms(entry["coverage_start"]), at_ms(entry["first_at"])
                if start is None:
                    return "unknown", "no_index_coverage"
                if first is None or first <= start:
                    return "unknown", "before_index_coverage"
        if scope == "session":
            return "not_found", "inside_index_coverage"
        bound, after = at_ms(cov["task"]["earliest"]), True  # the task's start must follow
    else:
        bound, after = at_ms(cov["window"]["since"]), False  # the window must not precede
    for root in cov["roots"]:
        if root["state"] != "searched":
            continue  # absent roots hold nothing
        start = at_ms(starts.get(root["root"]))
        if start is None:
            return "unknown", "no_index_coverage"
        if bound is None or (bound <= start if after else bound < start):
            return "unknown", "before_index_coverage"
    return "not_found", "inside_index_coverage"


# ---------------------------------------------------------------------------------------
# The files a run reads
# ---------------------------------------------------------------------------------------

def _candidate_mtime(path: Path) -> int:
    """A candidate's mtime for --since; raises when it cannot be read."""
    return os.stat(path).st_mtime_ns


def record_times(records: list[dict]) -> dict[str, int | None]:
    """Each record's time for the window, by ref. A record without a timestamp
    belongs to the window of the record it copies: its `original`'s time when that record
    is earlier in the same file. Otherwise (no `original`, as for a request blob, or one in
    another file) it takes the time of the last timed record before it in its file (R40).
    With none before it, it has no time and every window holds it."""
    times: dict[str, int | None] = {}
    last = None
    for record in records:
        at = at_ms(record.get("at"))
        if at is None:
            original = times.get(record["original"]) if record.get("original") else None
            at = original if original is not None else last
        else:
            last = at
        times[record["ref"]] = at
    return times


def _inside(cwd, path: str) -> bool:
    if not isinstance(cwd, str):
        return False
    base = path.rstrip("/") or "/"
    return base == "/" or cwd == base or cwd.startswith(base + "/")


# ---------------------------------------------------------------------------------------
# Emission
# ---------------------------------------------------------------------------------------

def _evidence_out(entry: dict) -> dict:
    out = {k: v for k, v in entry.items() if k != "at_ms" and v is not None}
    out["at"] = iso(entry.get("at_ms"))
    return out


class _Run:
    """One search: the selection, the coverage it accumulates, and its objects."""

    def __init__(self, q: Query, env: dict, now_ms: int, client):
        self.q, self.now_ms = q, now_ms
        self.scope = scope_of(q)
        self.match = lru_cache(maxsize=128)(matcher(q.pattern, q.regex, q.case))
        self.since, self.until, self.since_default = window(q, now_ms)
        self.roots_all = [] if self.scope == "explicit" else sp.roots(env, client)
        sp.require_readable_homes(q.home, self.roots_all)
        self.selected = [r for r in self.roots_all
                         if (not q.harness or r.harness in q.harness)
                         and (not q.home or r.home in q.home)
                         and (not q.profile or r.profile in q.profile)
                         and (not q.store or r.store in q.store or "replayed" in q.store)]
        self.explicit = [explicit_entry(given, client) for given in q.file]  # may fail: before any output
        try:
            obs_state = sp.state_dir(q.state_dir, env)
        except sp.StateDirError as error:
            raise Failure("bad_state_dir", str(error)) from error
        self.task = None
        if q.task:
            try:
                self.task = _tasks.read_task(q.task, env)
                self.stamps = _tasks.evidence(self.task, [], {})
                self.task_earliest = _tasks.earliest_ms(self.task)
            except _tasks.TasksFailed as error:
                raise Failure("tasks_failed", str(error)) from error
        self.facts = sp.read_index(obs_state, now_ms, self.roots_all, [q.task] if q.task else [])
        self.task_rows: list[dict] = self.facts.task_rows.get(q.task, []) if q.task else []
        self.client = client
        self.files_by_id = {row["file_id"]: row for row in self.facts.files.values()}
        self.rows_of: dict[int | None, list[dict]] = {}
        for row in self.facts.sessions:
            self.rows_of.setdefault(row["file_id"], []).append(row)
        # coverage
        self.root_entries: list[dict] = []
        self.unreadable, self.vanished, self.missing, self.changed = [], [], [], []
        self.scanned = self.skipped_by_mtime = self.skipped_by_cwd = self.aliases = 0
        self.malformed, self.truncated = [], []
        self.copies: Counter = Counter()
        self.parsed = self.unparsed_raw = self.collapsed_matches = 0
        self.alias_paths: list[Path] = []  # listed symlinks, never read (I3)
        self.read_real: set[str] = set()   # the resolved paths of the files read
        self.emitted, self.hit = 0, False
        self.sessions: list[dict] = []
        self.first_at: dict[str, str | None] = {}  # file ref -> its first record's time
        self.root_reads: Counter = Counter()
        self.root_bytes: Counter = Counter()
        self.evidence: list[dict] = []

    # -- selection ------------------------------------------------------------------------

    def _store_entry(self, place: Place, path: Path, row: dict | None, listed: bool,
                     candidate: sp.Candidate | None = None) -> Entry:
        return store_entry(place, path, row, listed, self.roots_all, candidate)

    def _overlaps(self, file_id: int | None, since: int | None) -> bool:
        """A missing file is in scope when its indexed span overlaps the window from `since`."""
        rows = self.rows_of.get(file_id, [])
        spans = [(r["start_ms"], r["end_ms"]) for r in rows if r["start_ms"] is not None]
        if not spans:
            return True
        start, end = min(s for s, _e in spans), max(e if e is not None else s for s, e in spans)
        return (since is None or end >= since) and (self.until is None or start <= self.until)

    @staticmethod
    def _alias_due(path: Path, since: int | None) -> bool:
        """Whether a listed symlink is in scope (I3): it is never read, so it is unless
        --since rules its target out by mtime, as for a file. A target that cannot
        be stat'ed stays in scope. Whether the run read the target is decided at the end."""
        if since is None:
            return True
        try:
            return os.stat(path).st_mtime_ns // 1_000_000 >= since
        except OSError:
            return True

    def _cwd_in_scope(self, file_id: int | None) -> bool:
        """--cwd by the index: a file is in scope unless its index rows record cwds and none
        is inside the path. It decides for files not read (missing, unreadable, vanished)
        and for read files whose header records no cwd. A file with no index row, or rows
        without a cwd, stays in scope: the safe direction, since it may hold a match."""
        if not self.q.cwd:
            return True
        cwds = [r["cwd"] for r in self.rows_of.get(file_id, []) if r.get("cwd")]
        return not cwds or any(_inside(cwd, self.q.cwd) for cwd in cwds)

    def _missing(self, place: Place, read_path) -> None:
        if any(item["ref"] == ref(place) for item in self.missing):
            return  # a --mentions listing meets the evidence sessions' missing files again
        self.missing.append(missing_item(place, read_path, self.roots_all))

    def _store_files(self, since: int | None) -> list[Entry]:
        """A store-wide or mention listing from `since`: every selected root listed,
        then the index's missing files under them whose span reaches `since`, read from a
        readable copy."""
        listing = sp.list_files(self.selected, since, fresh=False)
        self.root_entries = [dict(entry, root=root.label)
                             for entry, root in zip(listing.roots, self.selected)]
        self.skipped_by_mtime += listing.skipped_by_mtime
        self.aliases += len(listing.aliases)
        self.alias_paths += [path for path in listing.aliases if self._alias_due(path, since)]
        entries = [self._store_entry(sp.place_of(path, self.selected), path,
                                     self.facts.files.get(str(path)), True)
                   for path in listing.files]
        for row in self.facts.files.values():
            path = Path(row["path"])
            try:
                place = sp.place_of(path, self.selected)
            except ValueError:
                continue
            if os.path.lexists(path) or not self._overlaps(row["file_id"], since) \
                    or not self._cwd_in_scope(row["file_id"]):
                continue
            copy = Path(row["read_path"]) if row.get("read_path") else None
            if copy is not None and os.access(copy, os.R_OK) and copy.is_file():
                entries.append(self._store_entry(replace(place, store="replayed", path=copy),
                                                 copy, row, False))
            else:
                self._missing(place, copy)
        return entries

    def _session_files(self, ids: list[str]) -> list[Entry]:
        """The `own` files of each id: readable ones read, others in coverage."""
        entries, seen = [], set()
        for session_id in ids:
            try:
                found = sp.candidates(session_id, self.selected, self.facts)
            except ValueError as error:
                raise Failure("tasks_failed", f"task evidence names no session: {error}") from error
            own = [c for c in found if c.relation == "own"]
            files = []
            self.sessions.append({"id": session_id, "candidates": len(found), "own": len(own),
                                  "files": files})
            for candidate in own:
                place = candidate.place
                text = ref(place)
                start = self.facts.coverage_start.get(root_for(place, self.selected).path)
                files.append({"ref": text, "coverage_start": iso(start), "first_at": None,
                              "_file_id": candidate.file_id})
                if text in seen:
                    continue
                seen.add(text)
                if candidate.state == "missing":
                    if self._overlaps(candidate.file_id, self.since) \
                            and self._cwd_in_scope(candidate.file_id):
                        self._missing(place, candidate.read_path)
                    continue
                if candidate.state in ("unreadable", "vanished"):
                    if self._cwd_in_scope(candidate.file_id):
                        (self.vanished if candidate.state == "vanished" else self.unreadable).append(text)
                    continue
                if self.since is not None:
                    try:
                        mtime_ns = _candidate_mtime(place.path)
                    except FileNotFoundError:
                        if self._cwd_in_scope(candidate.file_id):
                            self.vanished.append(text)
                        continue
                    except OSError:
                        if self._cwd_in_scope(candidate.file_id):
                            self.unreadable.append(text)
                        continue
                    if mtime_ns // 1_000_000 < self.since:
                        self.skipped_by_mtime += 1
                        continue
                row = self.files_by_id.get(candidate.file_id)
                entries.append(self._store_entry(place, place.path, row,
                                                 place.store != "replayed", candidate))
        return entries

    def _root_states(self) -> None:
        if not self.root_entries:
            self.root_entries = root_states(self.selected)

    def _key(self, entry: Entry) -> tuple:
        """The file order before --reverse: newest mtime first, or home then path."""
        if self.q.sort == "path":
            return entry.place.home, entry.place.relpath
        return -entry.mtime_ns, entry.place.home, entry.place.relpath

    def _sorted(self, entries: list[Entry]) -> list[Entry]:
        ordered = sorted(entries, key=self._key)
        return ordered[::-1] if self.q.reverse else ordered

    def _grouped(self, entries: list[Entry], scope: str) -> tuple[list[Entry], list[list[Entry]]]:
        """R46: the read order and its copy groups, each group whole before the next.
        Groups follow their first file in the unreversed sort (activity: the newest member;
        path: the first path), files keep that sort inside a group, and --reverse flips the
        whole sequence, so a group stays contiguous either way."""
        ordered = sorted(entries, key=self._key)
        groups = components(ordered, scope, self.roots_all)  # each in `ordered` order, by first member
        sequence = [entry for group in groups for entry in group]
        return (sequence[::-1] if self.q.reverse else sequence), groups

    def sort_basis(self) -> str:
        """Coverage's statement of the emission order (R46): a store search orders copy
        groups, any other scope files (its files are one group)."""
        unit = "group" if self.scope == "store" else "file"
        return f"{unit}_{'path' if self.q.sort == 'path' else 'newest'}"

    def mentions_since(self) -> int | None:
        """R44: the --mentions listing's lower bound. A file cannot mention a task before
        the task exists, so it starts at the task's earliest time, or at --since if later."""
        bounds = [b for b in (self.since, self.task_earliest) if b is not None]
        return max(bounds) if bounds else None

    def _was_read(self, read: FileRead) -> None:
        self.read_real.add(os.path.realpath(read.place.path))

    # -- the run --------------------------------------------------------------------------

    def objects(self, between) -> Iterator[dict]:
        q = self.q
        if self.scope == "explicit":
            entries = self.explicit
        elif self.scope == "session":
            entries = self._session_files(q.session)
            for item in self.sessions:
                if not item["candidates"] and sp.unsupported_agy_session(item["id"], self.roots_all, self.facts):
                    raise Failure("unsupported_harness",
                                  "Antigravity session-logs needs reader support: obs-b09712")
        elif self.scope == "task":
            ids = list(dict.fromkeys([s["session"] for s in self.stamps] +
                                     [r["session_id"] for r in self.task_rows]))
            entries = self._session_files(ids)
        else:
            entries = self._store_files(self.since)
        mention_entries = []
        if self.scope == "task" and q.mentions:
            chosen = {ref(e.place) for e in entries}
            mention_entries = [e for e in self._store_files(self.mentions_since())
                               if ref(e.place) not in chosen]
        if self.scope in ("session", "task"):
            self._root_states()
        if between is not None:
            between()
        if self.scope == "task":
            files = self._task_stream(entries, mention_entries)
        else:
            ordered, groups = self._grouped(entries, self.scope)
            files = stream(ordered, groups, self.roots_all, self.client, self.facts, raw=self.q.raw)
        for entry, loaded in files:
            yield from self._file(entry, loaded)
        yield self.coverage()

    def _task_stream(self, entries: list[Entry], mention_entries: list[Entry]):
        """Read the evidence sessions' files read together, then task evidence over their
        paired calls; under --mentions every other listed file is read in turn and kept only
        when its own records name the task id."""
        task, task_id = self.task, self.q.task
        if task is None or task_id is None:
            raise ValueError("a task stream needs the task read at the start of the run")
        loaded = load(entries, self.roots_all, self.client, self.facts, raw=self.q.raw) if entries else {}
        for item in loaded.values():
            if item.read is not None:
                self._was_read(item.read)
        records = [r for item in loaded.values() if item.read is not None for r in item.read.records]
        self.evidence = _tasks.evidence(task, self.task_rows, _tasks.paired_calls(records))
        kept = list(entries)
        if mention_entries:
            needle = task_id.casefold()
            ordered, groups = self._grouped(mention_entries, "store")
            have = {e["session"] for e in self.evidence}
            for entry, item in stream(ordered, groups, self.roots_all, self.client, self.facts, raw=self.q.raw):
                if item.read is None:
                    loaded[id(entry)] = item  # unreadable or vanished: still in scope
                    kept.append(entry)
                    continue
                self._was_read(item.read)
                if not self._place_scoped(entry, item.read):
                    self.scanned += 1
                    continue  # outside --cwd or --store: neither evidence nor doubt
                session = item.read.header.get("session")
                hit = next((r for r in item.read.records if r.get("copy") in (None, "ambiguous")
                            and isinstance(r.get("text"), str) and needle in r["text"].casefold()),
                           None)
                if hit is None or session in have:
                    self.scanned += 1  # a kept file is counted when it is emitted
                    self._unparsed(item.read)  # a raw match there still leaves doubt
                    continue
                self.evidence.append({"kind": "textual_mention", "session": session,
                                      "harness": item.read.place.harness, "ref": hit["ref"],
                                      "at_ms": at_ms(hit.get("at")), "basis": "text"})
                loaded[id(entry)] = item
                kept.append(entry)
        for entry in self._sorted(kept):
            yield entry, loaded[id(entry)]

    # -- one file -------------------------------------------------------------------------

    def _emit(self, obj: dict) -> dict | None:
        if self.q.limit is not None and self.emitted >= self.q.limit:
            self.hit = True
            return None
        self.emitted += 1
        return obj

    def _failed(self, entry: Entry, loaded: Loaded) -> None:
        text = ref(entry.place)
        if not self._cwd_in_scope(entry.row["file_id"] if entry.row else None):
            return
        (self.vanished if loaded.failure == "vanished" else self.unreadable).append(text)

    def _in_window(self, at_ms: int | None) -> bool:
        if at_ms is None:
            return True
        return (self.since is None or at_ms >= self.since) and (self.until is None or at_ms <= self.until)

    def _selects(self, record: dict, tools: dict[str, str | None]) -> bool:
        """Whether a record is selected. A collapsed copy is never selected,
        but one that would be is counted (R45): its text may exist nowhere else."""
        if not self._matches(record, tools):
            return False
        if record.get("copy") in COLLAPSED and not self.q.copies:
            self.collapsed_matches += 1
            return False
        return True

    def _matches(self, record: dict, tools: dict[str, str | None]) -> bool:
        q = self.q
        roles = q.role or ([r for r in ROLES if r != "metadata"] if q.pattern is not None else ROLES)
        if record["role"] not in roles:
            return False
        if q.kind and record.get("kind") not in q.kind:
            return False
        call = record.get("call") or {}
        if q.call and call.get("id") not in q.call:
            return False
        if q.tool and tools.get(record["ref"]) not in q.tool:
            return False
        if q.pattern is None:
            return True
        text = record.get("text")
        return isinstance(text, str) and self.match(text)

    def _raw_match(self, unparsed: dict) -> bool:
        if self.q.pattern is None:
            return True
        raw = unparsed["_raw"]
        return self.match(raw) or self.match(unescape_lenient(raw))

    def _place_scoped(self, entry: Entry, read: FileRead) -> bool:
        """Whether a read file is in --cwd and --store scope: its header's cwd, else the
        index's (`_cwd_in_scope`). A file outside --cwd is counted as skipped."""
        q = self.q
        cwd = read.header.get("cwd")
        if q.cwd and not (_inside(cwd, q.cwd) if isinstance(cwd, str)
                          else self._cwd_in_scope(entry.row["file_id"] if entry.row else None)):
            self.skipped_by_cwd += 1
            return False
        return not q.store or read.place.store in q.store

    def _unparsed(self, read: FileRead) -> dict[int, dict]:
        """Coverage `lines` for a file's unparsed lines; the raw-matching ones by line."""
        raws = {}
        for unparsed in read.unparsed:
            matched = self._raw_match(unparsed)
            (self.malformed if unparsed["reason"] == "malformed" else self.truncated).append(
                {"ref": unparsed["ref"], "raw_match": matched})
            if matched:
                self.unparsed_raw += 1
                raws[unparsed["_line"]] = unparsed
        return raws

    def _changed(self, entry: Entry, read: FileRead) -> bool:
        if entry.candidate is not None:
            return entry.candidate.state == "changed"
        return entry.row is not None and sp.changed(read.place.path, entry.row)

    def _file(self, entry: Entry, loaded: Loaded) -> Iterator[dict]:
        try:
            yield from self._read_file(entry, loaded)
        except OSError as error:
            self._failed(entry, Loaded(failure="vanished" if isinstance(error, FileNotFoundError)
                                       else "unreadable"))
        finally:
            self.match.cache_clear()

    def _read_file(self, entry: Entry, loaded: Loaded) -> Iterator[dict]:
        q = self.q
        if loaded.read is None:  # vanished or unreadable
            self._failed(entry, loaded)
            return
        read = loaded.read
        self.scanned += 1
        self._was_read(read)
        text_ref = ref(entry.place)
        self.first_at[text_ref] = read.header.get("first_at")
        if not self._place_scoped(entry, read):
            return
        if entry.place.store != "explicit":
            root = root_for(entry.place, self.roots_all)
            self.root_reads[root.label] += 1
            self.root_bytes[root.label] += loaded.size
        for record in read.records:
            if record.get("copy"):
                self.copies[record["copy"]] += 1
        raws = self._unparsed(read)
        times = record_times(read.records)
        by_ref = {r["ref"]: r for r in read.records}
        tools = {}
        for r in read.records:
            call = r.get("call")
            if call is None:
                continue
            tool = call.get("tool")
            if tool is None and call.get("peer") in by_ref:
                tool = (by_ref[call["peer"]].get("call") or {}).get("tool")
            tools[r["ref"]] = tool
        chosen = []  # --final matches turns, which copies never are
        if q.mode != "final":
            chosen = [r for r in read.records
                      if self._in_window(times[r["ref"]]) and self._selects(r, tools)]
        evidence = [e for e in self.evidence if e["session"] == read.header.get("session")] \
            if self.scope == "task" else None
        if q.mode == "records":
            yield from self._records(entry, read, loaded.size, chosen, raws)
        elif q.mode == "sessions":
            session = self._session(entry, read, evidence) if chosen else None
            self.parsed += len(chosen)
            if session is not None:
                obj = self._emit(session)
                if obj is not None:
                    yield obj
        else:
            yield from self._turns(entry, read, loaded.turns, times, evidence, by_ref)

    def _note_changed(self, entry: Entry, read: FileRead, state: list) -> None:
        if not state:
            state.append(self._changed(entry, read))
            if state[0]:
                self.changed.append(ref(entry.place))

    def _records(self, entry: Entry, read: FileRead, size: int, chosen: list[dict],
                 raws: dict) -> Iterator[dict]:
        q = self.q
        items = [(r["line"], r) for r in chosen] + [(n, u) for n, u in raws.items()]
        items.sort(key=lambda pair: pair[0])
        raws_of = raw_lines(read.place.path, size, read) if q.raw and items else {}
        checked: list = []
        if items and not self.hit:
            self._note_changed(entry, read, checked)
        self.parsed += len(chosen)
        for _line, item in items:
            if self.hit:
                return
            out = shaped(item, q.text_bytes, q.raw, q.raw_bytes, raws_of)
            obj = self._emit(out)
            if obj is not None:
                yield obj

    def _session(self, entry: Entry, read: FileRead, evidence) -> dict:
        candidate = entry.candidate
        if candidate is None:
            row = entry.row
            state = "changed" if self._changed(entry, read) else "readable"
            candidate = sp.Candidate(read.place, "", read.header.get("session") or "",
                                     read.header.get("identity_basis") or "", state,
                                     row["missing_since_ms"] if row else None,
                                     Path(row["read_path"]) if row and row.get("read_path") else None,
                                     row["file_id"] if row else None)
        if candidate.state == "changed":
            self.changed.append(ref(entry.place))
        obj = ss.session_object(read, candidate, self.facts, self.roots_all)
        if entry.candidate is None:
            obj.pop("relation")
        if evidence is not None:
            obj["task_evidence"] = [_evidence_out(e) for e in evidence]
        return public(obj)

    def _turns(self, entry: Entry, read: FileRead, turns: list[dict], times, evidence,
               by_ref) -> Iterator[dict]:
        q = self.q
        spans: dict[str, list[int]] = {}
        for record in read.records:
            if "turn" in record and times[record["ref"]] is not None:
                spans.setdefault(record["turn"], []).append(times[record["ref"]])
        checked: list = []
        for turn in turns:
            stamps = spans.get(turn["turn"], [])
            if stamps and not self._in_window(min(stamps)):
                continue
            final = turn.get("final")
            if q.pattern is not None and not (final and isinstance(final.get("text"), str)
                                              and self.match(final["text"])):
                continue
            self._note_changed(entry, read, checked)
            self.parsed += 1
            out = dict(turn)
            if final is not None:
                out["final"] = dict(final)
                cut_text(out["final"], q.text_bytes)
            if evidence is not None:
                inside = [e for e in evidence if self._in_turn(e, turn, stamps, by_ref)]
                out["task_evidence"] = [_evidence_out(e) for e in inside] if inside else "session"
            obj = self._emit(public(out))
            if obj is not None:
                yield obj

    @staticmethod
    def _in_turn(entry: dict, turn: dict, stamps: list[int], by_ref: dict) -> bool:
        """A stamp falls inside the turn by its time, a command or mention by its
        record."""
        if entry["kind"] == "provenance_stamp":
            return bool(stamps) and min(stamps) <= entry["at_ms"] <= max(stamps)
        record = by_ref.get(entry.get("ref"))
        return record is not None and record.get("turn") == turn["turn"]

    # -- coverage -------------------------------------------------------------------------

    def _query(self) -> dict:
        out = asdict(self.q)
        default = Query()
        out["defaults"] = [f.name for f in fields(Query) if getattr(self.q, f.name) == getattr(default, f.name)]
        out["sort_basis"] = self.sort_basis()
        return out

    def _aliases_not_read(self) -> list[str]:
        """I3: the in-scope symlinks whose target is no file this run read, by ref."""
        return [ref(sp.place_of(path, self.selected)) for path in self.alias_paths
                if os.path.realpath(path) not in self.read_real]

    def coverage(self) -> dict:
        q = self.q
        roots = []
        for entry in self.root_entries:
            entry = dict(entry)
            if self.scope in ("session", "task") and not (self.scope == "task" and q.mentions):
                entry["files"] = self.root_reads[entry["root"]]
                entry["bytes"] = self.root_bytes[entry["root"]]
            roots.append(entry)
        cov = {
            "type": "coverage", "format": FORMAT, "host": socket.gethostname(),
            "query": self._query(), "roots": roots,
            "index": index_block(self.facts, self.selected, self.now_ms),
            "window": {"since": iso(self.since), "until": iso(self.until),
                       "since_default": self.since_default},
            "files": {"scanned": self.scanned, "skipped_by_mtime": self.skipped_by_mtime,
                      "skipped_by_cwd": self.skipped_by_cwd, "aliases": self.aliases,
                      "aliases_not_read": capped(self._aliases_not_read()),
                      "unreadable": capped(self.unreadable), "vanished": capped(self.vanished),
                      "missing": capped(self.missing), "changed": capped(self.changed)},
            "lines": {"malformed": capped(self.malformed), "truncated": capped(self.truncated)},
            "copies": {"by_kind": dict(sorted(self.copies.items())), "shown": q.copies,
                       "limited_to_files_read": self.scope != "store" or bool(
                           q.harness or q.home or q.profile or q.store or q.cwd
                           or self.since is not None)},
            "limits": {"limit": q.limit, "hit": self.hit, "text_bytes": q.text_bytes,
                       "raw_bytes": q.raw_bytes},
            "matches": {"parsed": self.parsed, "unparsed_raw": self.unparsed_raw,
                        "collapsed_copies": self.collapsed_matches},
        }
        if self.scope in ("session", "task"):
            for session in self.sessions:
                for item in session["files"]:
                    first = self.first_at.get(item["ref"])
                    if first is None:  # not read: the index's span start
                        rows = self.rows_of.get(item["_file_id"], [])
                        starts = [r["start_ms"] for r in rows if r["start_ms"] is not None]
                        first = iso(min(starts)) if starts else None
                    item["first_at"] = first
            cov["sessions"] = public(self.sessions)
        if self.scope == "task":
            usable = self.facts.state in ("used", "stale")
            cov["task"] = {"id": q.task, "earliest": iso(self.task_earliest),
                           "sources": ["notes", "index"] if usable else ["notes"],
                           "mentions": q.mentions,
                           "mentions_since": iso(self.mentions_since()) if q.mentions else None}
        cov["outcome"], cov["outcome_basis"] = outcome(cov, self.scope)
        if "sessions" in cov:
            cov["sessions"] = capped(cov["sessions"])
        cov["rules"] = {"naming": sp.NAMING_RULE, "classifier": CLASSIFIER}
        return cov


def search(q: Query, env: dict, now_ms: int, between: Callable[[], None] | None = None, client=None) \
        -> Iterator[dict]:
    """The objects of one search, lazily, coverage last. A Failure is raised before
    the first object. `between` runs after every selected root is listed and before any
    file is read."""
    if client is None:
        from obs.decoder import Client
        with Client(env, Path(__file__).resolve().parents[3], harnesses=stores.READER_WIRE) as owned:
            yield from search(q, env, now_ms, between, owned)
        return
    run = _Run(q, env, now_ms, client)
    yield from run.objects(between)
