"""Per-session Lore delivery records for the context comparison (`obs report lore-context`).

One record per native session that starts in a closed UTC window. The index supplies the
session population, attribution, the first-response anchor and every injected piece with its
position; one bounded pass of the pinned decoder over each selected file adds the native
delivery facts the index does not store (`delivery/1`: record identity, hook
event and Codex AGENTS.md segments) and the paths of tool reads. No transcript text leaves the
decoder: records hold byte counts, part hashes and reason codes.

Units are the UTF-8 bytes of native text parts. A piece without parts is non-text, never an
assumed zero. Three questions are kept apart:

- **Launch (F, H).** F is the initial global instruction file, H every initial hook
  additional-context string, both at the first-response anchor the environment view uses.
  A launch is measured only when both are known. A launch with no hook additional-context
  piece is unmeasured (`hooks_unverified`): a hook record's own content does not show what
  its output added to the context, so no record proves a zero.
- **Whole session.** Each delivered piece goes to one timing bin (initial, automatic
  re-injection, later hook, later with an unknown trigger) as exact Lore bytes (the global
  file, a verified Codex user-instructions segment) or a mixed upper bound (hook text, skill
  listings, Lore file reads, configured Codex developer instructions, an unsegmented AGENTS.md). Pieces on a response that an earlier
  file already holds are inherited copies; a repeated native record is one delivery.
- **Coverage.** Each channel is observed, bounded, observed absent or unknown; a session is
  complete only with a closed span and no unknown channel.
"""

from collections import Counter, defaultdict
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

MEASURE = "lore-deliveries/1"
BINS = ("initial", "reinjection", "later_hook", "later_unknown")
CHANNELS = ("global_file", "hooks", "skills", "tool_output")
GLOBAL_FILES = {"claude-code": "CLAUDE.md"}
HOOK_KINDS = ("hook_additional_context",)
SIZES = ("xs", "s", "m", "l", "xl")
COMPLEXITIES = ("low", "mid", "high")
START_EVENTS = ("SessionStart",)


def _parts_bytes(text_parts):
    parts = json.loads(text_parts) if isinstance(text_parts, str) else text_parts
    return None if parts is None else sum(part["utf8_bytes"] for part in parts)


def _home(path, harness):
    """The harness home a transcript lives under (`<home>/projects/...`), or None."""
    parts = Path(path).parts
    if harness == "claude-code" and "projects" in parts:
        return str(Path(*parts[:parts.index("projects")]))
    return None


def global_file(path, harness):
    home = _home(path, harness)
    return None if home is None or harness not in GLOBAL_FILES else str(Path(home) / GLOBAL_FILES[harness])


def home_label(path, harness):
    """The harness home's directory name (`.claude`, `.claude-work`, `.codex`), never a full path."""
    parts = Path(path).parts
    for marker in ("projects", "sessions"):
        if marker in parts and parts.index(marker) > 0:
            return parts[parts.index(marker) - 1]
    return None


def task_mix(conn, row):
    """The largest size and complexity among tasks this session started or resumed, or None
    when any is unrated or none was started (as usage-trend rates a cohort session)."""
    key = f"{row['harness']}:{row['session_id']}"
    rated = conn.execute(
        "SELECT r.size, r.complexity, r.missing_since_ms FROM task_events e LEFT JOIN task_records r "
        "USING (task_id) WHERE e.session_key = ? AND e.kind IN ('start', 'resume') GROUP BY e.task_id",
        (key,)).fetchall()
    if not rated or any(missing is not None or size not in SIZES or level not in COMPLEXITIES
                        for size, level, missing in rated):
        return None
    return {"size": max((size for size, _, _ in rated), key=SIZES.index),
            "complexity": max((level for _, level, _ in rated), key=COMPLEXITIES.index)}


def _role(row):
    if row["subagent"] == 1:
        return "subagent"
    if row["interactive"] == 1:
        return "interactive"
    if row["interactive"] == 0:
        return "noninteractive"
    return "unknown"


def inventory(conn, since_ms, until_ms):
    """Every session row starting in [since_ms, until_ms), with its exclusion reason or None."""
    rows = conn.execute(
        "SELECT s.file_id, s.harness, s.session_id, s.project, s.subagent, s.interactive, s.start_ms, "
        "s.end_ms, s.superseded_by, s.model_first, f.path, f.read_path, f.missing_since_ms, f.mtime_ms, "
        "f.partial_tail, f.size, f.device, f.inode FROM sessions s JOIN files f ON f.file_id = s.file_id "
        "WHERE s.start_ms >= ? AND s.start_ms < ? ORDER BY s.harness, s.start_ms, s.session_id",
        (since_ms, until_ms))
    names = [column[0] for column in rows.description]
    result = []
    for values in rows:
        row = dict(zip(names, values))
        if row["superseded_by"] is not None:
            reason = "superseded"
        elif row["end_ms"] is None:
            reason = "unfinished"
        elif row["end_ms"] >= until_ms:
            reason = "crossing"
        else:
            reason = None
        row["exclusion"] = reason
        row["role"] = _role(row)
        result.append(row)
    return result


def _anchor(conn, row):
    """(first response id or None, boundary problem or None), as `environment._boundary_problem`."""
    turns = conn.execute("SELECT response_id, seq FROM turns WHERE file_id = ? AND session_id = ?",
                         (row["file_id"], row["session_id"])).fetchall()
    if any(seq is None for _, seq in turns):
        return None, "missing_seq"
    if not turns:
        return None, None
    first = min(seq for _, seq in turns)
    firsts = [response for response, seq in turns if seq == first]
    if len(firsts) > 1:
        return None, "duplicate_first_seq"
    return firsts[0], None


def _pieces(conn, row):
    cursor = conn.execute(
        "SELECT i.record_offset, i.piece_index, i.response_id, i.at_ms, i.kind, i.source, i.bytes, i.text_parts, "
        "(SELECT MIN(u.file_id) FROM turns u WHERE u.harness = i.harness AND u.response_id = i.response_id) "
        "AS owner FROM injections i WHERE i.file_id = ? AND i.session_id = ? "
        "ORDER BY i.record_offset, i.piece_index", (row["file_id"], row["session_id"]))
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, values)) for values in cursor]


def _compactions(conn, row):
    return sorted(offset for (offset,) in conn.execute(
        "SELECT record_offset FROM compaction_events WHERE file_id = ? AND session_id = ?",
        (row["file_id"], row["session_id"])))


def _skill_calls(conn, row):
    return conn.execute("SELECT COUNT(*) FROM skill_calls WHERE file_id = ? AND session_id = ?",
                        (row["file_id"], row["session_id"])).fetchone()[0]


def native_facts(events, session_id):
    """Delivery facts by (offset, piece) and the session's tool reads, from validated index events.

    `events` are one file's `IndexClient.events` values. Returns `pieces`, `reads` (call id ->
    (paths, response id the call belongs to)), `results` (call id -> visible bytes), `decoded`
    (whether delivery/1 is present), and whether any developer instructions are unattributed."""
    pieces, reads, results, decoded = {}, {}, {}, None
    has_unattributed_developer_instructions = False
    response = None
    for event in events:
        if event.get("object") != "index_event":
            continue
        identity = event.get("identity") or {}
        if identity.get("index_session", identity.get("session")) != session_id:
            continue
        if event.get("unattributed_developer_instructions"):
            has_unattributed_developer_instructions = True
        if event.get("response") is not None:
            response = event["response"].get("id")
        for piece in event["injections"]:
            has = "record" in piece
            decoded = has if decoded is None else decoded and has
            pieces[(event["offset"], piece["piece"])] = {
                key: piece.get(key) for key in ("native_kind", "bytes", "text_parts", "record", "event",
                                                "segments", "segment_reason")}
        for call in event["calls"]:
            if call.get("paths") and call.get("id") is not None:
                reads[call["id"]] = (list(call["paths"]), response)
        for result in event["results"]:
            if result.get("call_id") is not None:
                results[result["call_id"]] = result.get("bytes")
    return {"pieces": pieces, "reads": reads, "results": results, "decoded": bool(decoded),
            "has_unattributed_developer_instructions": has_unattributed_developer_instructions}


def _under(path, roots):
    real = os.path.realpath(path)
    return any(real == root or real.startswith(root.rstrip("/") + "/") for root in roots)


def _amounts():
    return {name: {"exact": 0, "mixed": 0} for name in BINS}


def _later_bin(piece, native, compactions, anchor_offset):
    event = native.get("event") if native else None
    kind = piece["kind"]
    after_compaction = any(anchor_offset < offset < piece["record_offset"] for offset in compactions)
    if kind in HOOK_KINDS:
        if event in START_EVENTS:
            return "reinjection"
        return "later_hook" if event is not None else "later_unknown"
    return "reinjection" if after_compaction else "later_unknown"


def session_record(conn, row, native, *, lore_roots, closed_before_ms):
    """One session's record. `native` is `native_facts(...)` for its file, or None if unread."""
    harness = row["harness"]
    reasons = []
    record = {"harness": harness, "session_id": row["session_id"], "project": row["project"],
              "role": row["role"], "start_ms": row["start_ms"], "end_ms": row["end_ms"],
              "model": row["model_first"], "exclusion": row["exclusion"],
              "home": home_label(row["read_path"] or row["path"], harness), "task": task_mix(conn, row)}
    if harness not in ("claude-code", "codex"):
        record.update(launch={"status": "unmeasured", "reason": "harness_not_supported", "F": None, "H": None},
                      deliveries=None, channels=dict.fromkeys(CHANNELS, "unknown"),
                      classification="unobservable", reasons=["harness_not_supported"], global_parts=[])
        return record
    pieces = _pieces(conn, row)
    anchor, problem = _anchor(conn, row)
    facts = (native or {}).get("pieces", {})
    decoded = bool(native and native.get("decoded"))
    if native is None:
        reasons.append("native_unread")
    elif not decoded and pieces:
        reasons.append("delivery_not_decoded")
    target = global_file(row["read_path"] or row["path"], harness)
    compactions = _compactions(conn, row)
    anchor_offset = min((p["record_offset"] for p in pieces if p["response_id"] == anchor), default=-1)
    amounts = _amounts()
    channels: dict[str, str | None] = dict.fromkeys(CHANNELS)
    seen_records, global_parts = set(), []
    launch = {"F": 0, "H": 0, "global_pieces": 0, "hook_pieces": 0,
              "non_text": False, "global_segment_missing": False}
    inherited = 0
    for piece in pieces:
        native_piece = facts.get((piece["record_offset"], piece["piece_index"]))
        if piece["owner"] is not None and piece["owner"] != row["file_id"]:
            inherited += 1
            continue
        if native_piece is not None and native_piece.get("record") is not None:
            key = (native_piece["record"], piece["piece_index"])
            if key in seen_records:
                continue
            seen_records.add(key)
        initial = anchor is None and problem is None or piece["response_id"] == anchor
        size = _parts_bytes(piece["text_parts"])
        kind, exact, mixed = piece["kind"], 0, 0
        channel = None
        if harness == "claude-code" and kind == "instructions" and piece["source"] == target:
            channel = "global_file"
            if size is None:
                launch["non_text"] = initial or launch["non_text"]
                channels["global_file"] = "unknown"
            else:
                exact = size
                parts = json.loads(piece["text_parts"])
                global_parts.extend(part["sha256"] for part in parts)
                if initial:
                    launch["F"] += size
                    launch["global_pieces"] += 1
        elif harness == "codex" and kind == "user_injection:# AGENTS.md":
            channel = "global_file"
            segments = (native_piece or {}).get("segments")
            if segments:
                exact = sum(s["utf8_bytes"] for s in segments if s["role"] == "user_instructions")
                global_parts.extend(s["sha256"] for s in segments if s["role"] == "user_instructions")
                if initial:
                    launch["F"] += exact
                    launch["global_pieces"] += 1
            elif size is not None:
                mixed = size
                channels["global_file"] = channels["global_file"] or "bounded"
                if initial:
                    launch["global_segment_missing"] = True
            else:
                channels["global_file"] = "unknown"
        elif kind in HOOK_KINDS:
            channel = "hooks"
            if size is None:
                channels["hooks"] = "unknown"
                launch["non_text"] = initial or launch["non_text"]
            else:
                channels["hooks"] = channels["hooks"] or "bounded"
                mixed = size
                if initial:
                    launch["H"] += size
                    launch["hook_pieces"] += 1
        elif harness == "codex" and kind == "developer_instructions":
            channel = "developer_instructions"
            if size is None:
                channels[channel] = "unknown"
            else:
                channels[channel] = channels.get(channel) or "bounded"
                mixed = size
        elif kind == "skill_listing":
            channel = "skills"
            if size is None:
                channels["skills"] = "unknown"
            else:
                mixed = size
        if channel is None:
            continue
        place = "initial" if initial else _later_bin(piece, native_piece, compactions, anchor_offset)
        amounts[place]["exact"] += exact
        amounts[place]["mixed"] += mixed
    # Channels the loop left open: observed when their pieces were all known.
    if channels["global_file"] is None:
        channels["global_file"] = "observed" if launch["global_pieces"] or any(
            amounts[b]["exact"] for b in BINS) else "absent_observed"
    if harness == "codex":
        channels.setdefault("developer_instructions", "unknown")
        if (native or {}).get("has_unattributed_developer_instructions"):
            channels["developer_instructions"] = "unknown"
            reasons.append("developer_instructions_unattributed")
    if channels["hooks"] is None:
        channels["hooks"] = "unknown" if harness == "codex" else "bounded"
    skills = _skill_calls(conn, row)
    if skills:
        channels["skills"] = "unknown"
        reasons.append("skill_body_unattributed")
    elif channels["skills"] is None:
        channels["skills"] = "bounded"
    lore_reads = 0
    if native is None:
        channels["tool_output"] = "unknown"
    else:
        for call_id, (paths, response) in native["reads"].items():
            owner = None if response is None else conn.execute(
                "SELECT MIN(file_id) FROM turns WHERE harness = ? AND response_id = ?", (harness, response)).fetchone()[0]
            if owner is not None and owner != row["file_id"]:
                inherited += 1
                continue
            if any(_under(path, lore_roots) for path in paths):
                lore_reads += 1
                visible = native["results"].get(call_id)
                if visible is None:
                    channels["tool_output"] = "unknown"
                else:
                    amounts["later_unknown"]["mixed"] += visible
        channels["tool_output"] = channels["tool_output"] or ("bounded" if lore_reads else "absent_observed")
    # Launch verdict.
    if problem is not None:
        launch_reason = "boundary_unknown"
    elif anchor is None:
        launch_reason = "no_response"
    elif launch["non_text"]:
        launch_reason = "non_text"
    elif launch["global_segment_missing"]:
        launch_reason = "global_boundary_unknown"
    elif launch["global_pieces"] != 1:
        launch_reason = "global_absent" if launch["global_pieces"] == 0 else "global_repeated"
    elif launch["hook_pieces"] == 0:
        launch_reason = "hooks_unverified"
    else:
        launch_reason = None
    record["launch"] = {"status": "measured" if launch_reason is None else "unmeasured", "reason": launch_reason,
                        "F": launch["F"] if launch_reason is None else None,
                        "H": launch["H"] if launch_reason is None else None}
    closed = row["partial_tail"] == 0 and row["mtime_ms"] is not None and row["mtime_ms"] < closed_before_ms
    if not closed:
        reasons.append("span_open")
    if inherited:
        reasons.append("inherited_pieces")
    for channel, status in channels.items():
        if status == "unknown":
            reasons.append(f"{channel}_unknown")
    if native is None:
        classification = "partial" if pieces else "unobservable"
    elif closed and all(status != "unknown" for status in channels.values()) and decoded:
        classification = "complete"
    else:
        classification = "partial"
    record.update(deliveries=amounts, channels=channels, classification=classification,
                  reasons=sorted(set(reasons)), global_parts=sorted(set(global_parts)),
                  inherited_pieces=inherited, lore_reads=lore_reads)
    return record


def decoder_reader(client):
    """`read_native` over one open `IndexClient`, decoding each file once."""
    cache = {}

    def read(row):
        path = row["read_path"] or row["path"]
        if path not in cache:
            source = {"path": path, "size": row["size"],
                      "identity": {"device": row["device"], "inode": row["inode"]}}
            cache.clear()
            cache[path] = list(client.events(source, harness=row["harness"]))
        return native_facts(cache[path], row["session_id"])
    return read


def records(conn, sessions, read_native, *, lore_roots, closed_before_ms):
    """Records for eligible sessions; `read_native(row)` returns `native_facts` or None."""
    result = []
    for row in sessions:
        if row["exclusion"] is not None:
            continue
        native = None
        if row["missing_since_ms"] is None and row["harness"] in ("claude-code", "codex"):
            native = read_native(row)
        result.append(session_record(conn, row, native, lore_roots=lore_roots,
                                     closed_before_ms=closed_before_ms))
    return result


def exclusions(sessions):
    """Counts of excluded rows by harness and reason."""
    counts = Counter((row["harness"], row["exclusion"]) for row in sessions if row["exclusion"] is not None)
    grouped = defaultdict(dict)
    for (harness, reason), count in sorted(counts.items()):
        grouped[harness][reason] = count
    return dict(grouped)


def _attempt_events(path):
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _sealed(directory, event):
    """The sealed worker-context delivery, or (None, reason)."""
    record_path = directory / event.get("path", "")
    try:
        data = record_path.read_bytes()
    except OSError:
        return None, "worker_context_missing"
    if hashlib.sha256(data).hexdigest() != event.get("sha256"):
        return None, "worker_context_digest_mismatch"
    delivery = json.loads(data).get("delivery") or {}
    if not isinstance(delivery.get("bytes"), int) or not isinstance(delivery.get("sha256"), str):
        return None, "worker_context_without_delivery"
    return delivery, None


def band_attempts(root, since_ms, until_ms, indexed_sessions):
    """Ordinary Band attempts created in [since_ms, until_ms), each joined to its worker.

    A launch size is admitted only from a sealed `worker-context` delivery whose digest
    matches the runtime's persisted copied context file. `indexed_sessions` maps Pi native
    session ids to their index record, for the whole-session join."""
    root = Path(root)
    result = []
    if not root.is_dir():
        return result
    for directory in sorted(path for path in root.iterdir() if (path / "events.jsonl").is_file()):
        events = _attempt_events(directory / "events.jsonl")
        created = next((e for e in events if e.get("type") == "created"), None)
        if created is None:
            result.append({"attempt": directory.name, "created_ms": None, "worker": None, "launch": None,
                           "reason": "created_missing", "session_id": None, "session": None,
                           "whole_session": None})
            continue
        at_ms = int(dt.datetime.fromisoformat(created["at"].replace("Z", "+00:00")).timestamp() * 1000)
        if not since_ms <= at_ms < until_ms:
            continue
        starts = [e for e in events if e.get("type") == "runtime-started"]
        sealed = [e for e in events if e.get("type") == "worker-context"]
        delivery, sealed_reason = (None, "selection_unrecorded") if not sealed else _sealed(directory, sealed[-1])
        if not starts:
            result.append({"attempt": directory.name, "created_ms": at_ms, "worker": None, "launch": None,
                           "reason": "no_worker_started", "session_id": None, "session": None,
                           "whole_session": None})
            continue
        # A retry starts another native session: each worker session is its own observation.
        for number, start in enumerate(starts):
            launch, reason = None, sealed_reason
            if delivery is not None:
                copies = [f for f in start.get("contextFiles") or []
                          if f.get("source") == "copied" and str(f.get("path", "")).endswith("/" + delivery["path"])]
                if len(copies) != 1:
                    reason = "runtime_copy_missing"
                elif copies[0].get("digest") != delivery["sha256"]:
                    reason = "runtime_digest_mismatch"
                else:
                    launch = {"F": delivery["bytes"], "byte_domain": "worker_read_back"}
            sid = start.get("sessionId")
            joined = sid is not None and sid in indexed_sessions
            result.append({"attempt": directory.name, "created_ms": at_ms, "worker": number, "launch": launch,
                           "reason": reason, "session_id": sid,
                           "session": {"harness": "pi", "session_id": sid} if joined else None,
                           "whole_session": (None if sid is None else "pi_injections_not_decoded" if joined
                                             else "pi_session_not_indexed")})
    return result
