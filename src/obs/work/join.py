"""Join task identity to qualified harness sessions and classify outstanding work.

Inputs are the tasks CLI's `show` JSON and the shared claim store it writes outside
git, both read without mutation. The durable join key is a native harness session
qualified as `claude-code:<id>`, `codex:<id>`, `agy:<conversationId>` or `pi:<id>`, carried by
stamped lifecycle notes; a claim's identity is never relabeled. Persistence windows
belong to the reconciler.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

from obs.evidence import outcome_notes
from obs.work import _review_records, names


HARNESSES = {"claude-code", "codex", "opencode", "agy", "pi"}
SOURCES = {"CLAUDE_CODE_SESSION_ID": "claude-code", "CODEX_SESSION_ID": "codex",
           "CODEX_THREAD_ID": "codex", "ANTIGRAVITY_CONVERSATION_ID": "agy"}
STATES = {"idle", "working", "needs-input", "needs-approval", "done", "error", "removed", "absent"}
LIVENESS = {"alive", "dead", "unknown"}
WAITING_ON = {"user", "agent"}
REASONS = {"review", "decision", "approval", "environment", "dependency", "session",
           "capability", "quiet"}
OPEN_STATUSES = {"idea", "todo", "doing", "blocked", "shelved"}
CLOSED_STATUSES = {"done", "dropped"}
CLOSE_TEXTS = {"done", "dropped", "decay confirmed"}
RECURRING_RE = re.compile(r"completed; next due \d{4}-\d{2}-\d{2}")
# The recipe runs to the first `): `: a pin summary may hold `)` in a watched path, but
# neither a ref, a path nor a project prefix can hold a colon followed by a space.
# Human-request parks append `, decision <uuid>` right before `): ` with or without a recipe.
UUID_RE = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
PARK_RE = re.compile(
    rf"parked \(waiting on (user|agent)(?:, ([a-z]+))?(?:; (.*?))?(?:, decision {UUID_RE})?\): (.*)",
    re.S,
)
OPEN_DEPS_RE = re.compile(r"open deps: [a-z0-9]+-[0-9a-f]{6}(?:, [a-z0-9]+-[0-9a-f]{6})*")
ON_DECISION_RE = re.compile(rf"on decision [a-z0-9]+-[0-9a-f]{{6}}:{UUID_RE}")
DEPENDENCY_WAIT_RE = re.compile(
    rf"(?:{OPEN_DEPS_RE.pattern}(?:; {ON_DECISION_RE.pattern})?|{ON_DECISION_RE.pattern})"
)
NOT_BEFORE_RE = re.compile(
    r"(?:on or after|not before|>=)\s*(\d{4}-\d{2}-\d{2}"
    r"(?:T[0-9:.]+(?:Z|[+-]\d{2}:\d{2}))?)(?![\w:+-])", re.I)
# A park recipe is the declared requirements, then the optional minutes, then optional
# `; pin ...` text (tasks docs/specs/2026-12-06-park-run-conditions-design.md section 7.2):
# `idle, tty, 40 min; pin main@e5feb249[src/a.rs]`. A requirement is one `compact_badges`
# badge; `headless` is the historical form of idle plus tty and stands alone.
REQUIREMENT_RE = re.compile(
    r"idle|tty|tty-preferred|wayland|user-present|records-exclusive"
    r"|sessions-(?:exited|idle)=[^,\s]+(?:,[^,\s]+)*|stop:[^,\s]+|host:[^,\s]+")
MINUTES_RE = re.compile(r"(\d+) min")
# The legacy `needs` a requirement list is equivalent to; any other list has none.
LEGACY_NEEDS = {("idle",): "idle", ("idle", "tty"): "headless", ("headless",): "headless"}
NUMBER = r"\d+(?:\.\d+)?"
RUN_RE = re.compile(
    rf"run: ({NUMBER}) min \(est ({NUMBER})(?:, (idle|headless))?\); ([^;]+); "
    r"(passed|failed|refused|hung|aborted)(?:: (.+))?", re.S)
PHASE_RE = re.compile(rf"([^,;]+?) ({NUMBER})")
GATE_RE = re.compile(r"gate:\s*(scoped|designed|planned|implementing|verified)\b\s*(.*)", re.S)
TREE_RE = re.compile(r"tree:([0-9a-f]{40})")

# The version of the task evidence task_index_rows derives; bump it whenever that
# derivation changes, so `obs index` re-reads records it would otherwise skip.
EVIDENCE_VERSION = 14  # 2: close events carry their kind in `state`; 3: task mentions;
                       # 4: a recurrence's cadence, last completion and due time;
                       # 5: curate-docs review, resolution and confirmation notes;
                       # 6: task source and lane eligibility; 7: note sessions and occurrences;
                       # 8: main status, dependencies and park dates; 9: `tools:` declarations;
                       # 10: one-time deferral dates; 11: decayed drops and decay confirmations;
                       # 12: arm override and document closeout notes; 13: typed review evidence;
                       # 14: curate-docs ruling notes


def normalize_session(value: str, harness: str | None) -> str | None:
    """The qualified join key for a claim, park or note identity, or None when it cannot join.

    `harness` is the caller's provenance for a raw native ID; a key that names a
    different harness conflicts with it. `sid:<pid>` and arbitrary overrides never join.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("session identity must be a nonempty string")
    if harness is not None and harness not in HARNESSES:
        raise ValueError("unknown harness")
    prefix, separator, rest = value.partition(":")
    if separator:
        if prefix == "sid":
            return None
        if prefix == "claude":
            prefix = "claude-code"
        if prefix in HARNESSES:
            if not rest or (harness is not None and harness != prefix):
                return None
            return f"{prefix}:{rest}"
    if harness is None:
        return None
    return f"{harness}:{value}"


def _text(value):
    return isinstance(value, str) and bool(value)


def epoch_ms(text: str) -> int:
    if not _text(text):
        raise ValueError("timestamp must be a string")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"unreadable timestamp {text!r}") from error
    if moment.tzinfo is None:
        raise ValueError(f"timestamp {text!r} has no timezone")
    return int(moment.timestamp() * 1000)


def _marker(text: str):
    """The lifecycle transition a generated note text denotes, with its parsed fields."""
    if text == "started":
        return "start", {}
    if text == "resumed":
        return "resume", {}
    if text in CLOSE_TEXTS or RECURRING_RE.fullmatch(text):
        return "close", {}
    park = PARK_RE.fullmatch(text)
    if park:
        fields = {"waiting_on": park.group(1), "reason": park.group(2),
                  "next_step": park.group(4)}
        if park.group(3) is not None:
            fields["recipe"] = park.group(3)
        return "park", fields
    return None, {}


def is_decayed(task: dict) -> bool:
    """Whether a task record is decayed: `status == 'dropped'` and tagged `decayed`."""
    tags = task.get("tags") or ()
    return task.get("status") == "dropped" and "decayed" in tags


def _close_kind(text: str) -> str:
    """A close's kind: only `done` is an eligible close of work."""
    if text == "decay confirmed":
        return "dropped"
    if text in CLOSE_TEXTS:
        return text
    if RECURRING_RE.fullmatch(text):
        return "recurring"
    raise ValueError(f"not a close text: {text!r}")


def parse_recipe(text: str) -> dict | None:
    """`needs` and `minutes` from a park recipe: historical (`idle, 40 min`, `headless`,
    `5 min`) or typed (`idle, tty, 40 min`, `records-exclusive, 10 min`), either followed by
    `; pin <summary>`, or dependency-wait clauses (`open deps: ...`, `on decision ...`).
    The pin summary and dependency-wait clauses are opaque text. `needs` is set only where
    the requirements equal a historical `idle` or `headless`. None when the text is none of these."""
    if DEPENDENCY_WAIT_RE.fullmatch(text):
        return {}
    requirements, pin = text, None
    if text.startswith("pin "):
        requirements, pin = "", text[len("pin "):]
    elif "; pin " in text:
        requirements, _, pin = text.partition("; pin ")
    if pin == "":
        return None
    tokens = requirements.split(", ") if requirements else []
    minutes = MINUTES_RE.fullmatch(tokens[-1]) if tokens else None
    badges = tuple(tokens[:-1] if minutes else tokens)
    if not (badges or minutes or pin is not None):
        return None
    if badges != ("headless",) and not all(REQUIREMENT_RE.fullmatch(badge) for badge in badges):
        return None
    recipe = {}
    if badges in LEGACY_NEEDS:
        recipe["needs"] = LEGACY_NEEDS[badges]
    if minutes:
        recipe["minutes"] = int(minutes.group(1))
    return recipe


def _number(text):
    value = float(text)
    return int(value) if value.is_integer() else value


def parse_run(text: str) -> dict | None:
    """The fields of a `run:` note (the tasks README contract), or None when it does not match.

    The estimate is written minutes first, `(est 40, idle)`, the reverse of a park recipe.
    """
    match = RUN_RE.fullmatch(text)
    if match is None:
        return None
    actual, est, needs, phase_text, outcome, cause = match.groups()
    phases = []
    for part in phase_text.split(", "):
        phase = PHASE_RE.fullmatch(part)
        if phase is None:
            return None
        phases.append([phase.group(1), _number(phase.group(2))])
    return {"actual_min": _number(actual), "est_min": _number(est), "est_needs": needs,
            "phases": phases, "outcome": outcome, "cause": cause}


def _stamp(note: dict):
    """The note's qualified key and source, validated against the producer contract."""
    if "harness_session" not in note and "harness_session_source" not in note:
        return None, None
    if not ({"harness_session", "harness_session_source"} <= note.keys()):
        raise ValueError("provenance fields must appear together")
    source = note["harness_session_source"]
    if source not in SOURCES:
        raise ValueError("unknown provenance source")
    key = normalize_session(note["harness_session"], SOURCES[source])
    if key != note["harness_session"]:
        raise ValueError("provenance key disagrees with its source")
    return key, source


def lifecycle_associations(task: dict) -> list:
    """Task/session associations from generated lifecycle note texts, oldest first.

    Text identifies the transition; a stamp supplies the join. The note right after a
    close, written within a second of it, is probably that close's message: a marker
    text there is kept but marked ambiguous. A message on `tasks block` has no such
    anchor and cannot be told from a transition.
    """
    notes = task.get("notes") or []
    out = []
    close = None  # (index, at) of the last close transition
    for index, note in enumerate(notes):
        if not isinstance(note, dict) or not _text(note.get("text")) or not _text(note.get("by")):
            raise ValueError("invalid task note")
        action, fields = _marker(note["text"])
        if action is None:
            continue
        at = epoch_ms(note.get("at"))
        key, source = _stamp(note)
        ambiguous = close is not None and index == close[0] + 1 and 0 <= at - close[1] <= 1000
        if ambiguous:
            action, fields = "close", {}
        out.append({
            "task_id": task["id"], "session_key": key, "harness_session_source": source,
            "at": at, "action": action, "host": None, "worktree": None,
            "evidence_class": "observed", "source": f"task:{task['id']}:note:{index}",
            "ambiguous": ambiguous, **fields,
        })
        if action == "close" and not ambiguous:
            close = (index, at)
    return out


def _schedule(task: dict, periodic: dict | None) -> tuple:
    """`(every, last_done_ms, due_ms)` of a recurring task, or Nones. The due time is the
    `periodic` block of the same `tasks show` response, so the due rule stays the tasks
    CLI's own: it gives one only to a `done` record with a last completion."""
    every = task.get("every")
    if every is None:
        if periodic is not None:
            raise ValueError(f"{task['id']} is not recurring but tasks show has a periodic block")
        return None, None, None
    if periodic is None:
        raise ValueError(f"recurring task {task['id']} has no periodic block in tasks show")
    if (periodic.get("every"), periodic.get("last_done")) != (every, task.get("last_done")):
        raise ValueError(f"the periodic block of {task['id']} disagrees with its record")
    # report recurrences lists a recurrence due now with no due time on this rule: a done
    # record given its cadence afterwards, never completed since.
    if (periodic.get("due_now") and periodic.get("due") is None
            and (task.get("status") != "done" or task.get("last_done"))):
        raise ValueError(f"{task['id']} is due now with no due time but is not a done record "
                         "without a last completion")
    return (every, epoch_ms(task["last_done"]) if task.get("last_done") else None,
            epoch_ms(periodic["due"]) if periodic.get("due") else None)


def _join_review_regimes(events, companions, diagnostics):
    """Link companions within one source task without creating review events."""
    reviews = {}
    for event in events:
        if event["kind"] == "review":
            review = json.loads(event["detail"])
            reviews.setdefault((review["artifact"], review["round"]), []).append((event, review))

    regimes, unavailable = {}, set()
    for text, source in companions:
        regime = outcome_notes.parse_review_regime(text)
        key = outcome_notes.review_regime_key(text)
        if regime is None:
            diagnostics.append({"kind": "unrecognized_review_regime", "source": source})
            unavailable.add(key)
        elif key not in reviews:
            diagnostics.append({"kind": "orphan_review_regime", "source": source})
        elif len(reviews[key]) != 1:
            diagnostics.append({"kind": "ambiguous_review_regime", "source": source})
        elif regimes.setdefault(key, regime) != regime and key not in unavailable:
            diagnostics.append({"kind": "conflicting_review_regime", "source": source})
            unavailable.add(key)

    for key in regimes.keys() - unavailable:
        [(event, review)] = reviews[key]
        regime = regimes[key]
        review["regime"] = {name: regime[name] for name in ("stages", "process", "rubric")}
        event["detail"] = json.dumps(review, sort_keys=True)


def task_index_rows(show: dict, indexed_at_ms: int, checkout, *, review_inputs=None) -> tuple[dict, list[dict], list[dict]]:
    """Normalize one tasks-show response into the transcript index schema."""
    task = show.get("task") if isinstance(show, dict) else None
    if not isinstance(task, dict) or not _text(task.get("id")):
        raise ValueError("invalid task record")
    if task.get("source") is not None and not isinstance(task["source"], str):
        raise ValueError("invalid task source")
    if "lane" in task and not isinstance(task["lane"], bool):
        raise ValueError("invalid task lane")
    depends = task.get("depends", [])
    if not isinstance(depends, list) or any(not _text(value) for value in depends):
        raise ValueError("invalid task dependencies")
    tags = task.get("tags", [])
    if not isinstance(tags, list) or any(not _text(value) for value in tags):
        raise ValueError("invalid task tags")
    task_id = task["id"]
    prefix, separator, _ = task_id.rpartition("-")
    if not separator or not prefix:
        raise ValueError("task id must be <prefix>-<hex>")
    associations = {int(row["source"].rsplit(":", 1)[1]): row
                    for row in lifecycle_associations(task)}
    events, diagnostics, companions = [], [], []
    for note_index, note in enumerate(task.get("notes") or []):
        if not isinstance(note, dict) or not _text(note.get("text")):
            raise ValueError("invalid task note")
        association = associations.get(note_index)
        kind, session_key, state, detail = "note", None, None, None
        evidence_class = "claimed"
        if association is not None:
            kind = association["action"]
            session_key = association["session_key"]
            evidence_class = "observed"
            if kind == "close" and not association["ambiguous"]:
                state = _close_kind(note["text"])
            if kind == "park":
                fields = {"waiting_on": association["waiting_on"],
                          "reason": association["reason"]}
                dates = [match.group(1).upper() for match in NOT_BEFORE_RE.finditer(association["next_step"])]
                if dates:
                    fields["not_before_ms"] = max(epoch_ms(value if "T" in value else value + "T00:00:00Z")
                                                  for value in dates)
                if "recipe" in association:
                    recipe = parse_recipe(association["recipe"])
                    if recipe is None:
                        fields["unrecognized_recipe"] = True
                        diagnostics.append({"kind": "unrecognized_recipe",
                                            "source": association["source"]})
                    else:
                        fields.update(recipe)
                detail = json.dumps(fields, sort_keys=True)
            elif association["ambiguous"]:
                detail = "ambiguous"
            if session_key is None:
                diagnostics.append({"kind": "unstamped_transition",
                                    "source": association["source"]})
        else:
            session_key, _ = _stamp(note)
            text = note["text"].strip()
            source = f"task:{task_id}:note:{note_index}"
            run = parse_run(text)
            gate = GATE_RE.fullmatch(text)
            review = outcome_notes.parse_review(text)
            concerns = outcome_notes.parse_concerns(text)
            doc = outcome_notes.parse_doc_review(text) if text.startswith("curate-docs:") else None
            tools = outcome_notes.parse_tools(text)
            arm_override = outcome_notes.parse_arm_override(text) if text.startswith("arm:") else None
            closeout = outcome_notes.parse_document_closeout(text) if text.startswith("closeout: document ") else None
            created = note_index == 0 and note["text"] == "created" and note["at"] == task.get("created")
            if created or note["text"].startswith("feedback from "):
                kind, state = "occurrence", "created" if created else "recurrence"
                detail = json.dumps({key: note[key] for key in ("origin", "origin_session", "root_session")
                                     if key in note}, sort_keys=True)
                evidence_class = "observed"
            elif run is not None:
                kind, state = "run", run.pop("outcome")
                detail = json.dumps(run, sort_keys=True)
            elif text.startswith("run:"):
                state = "unrecognized_run"
                diagnostics.append({"kind": "unrecognized_run", "source": source})
            elif gate:
                kind, state = "gate", gate.group(1)
                detail = gate.group(2).strip() or None
            elif note["text"].lstrip().startswith("gate:"):
                diagnostics.append({"kind": "unrecognized_gate", "source": source})
            elif review is not None:
                kind, state = "review", review["verdict"]
                detail = json.dumps(review, sort_keys=True)
            elif text.startswith("review:"):
                state = "unrecognized_review"
                diagnostics.append({"kind": "unrecognized_review", "source": source})
            elif text.startswith("review regime:"):
                companions.append((text, source))
            elif concerns is not None:
                kind, state = "concerns", concerns["kind"]
                detail = json.dumps(concerns, sort_keys=True)
            elif text.startswith("concerns:"):
                state = "unrecognized_concerns"
                diagnostics.append({"kind": "unrecognized_concerns", "source": source})
            elif doc is not None:
                kind, state = "doc_review", doc.pop("form")
                detail = json.dumps(doc, sort_keys=True)
            elif text.startswith("curate-docs:"):
                state = "unrecognized_doc_review"
                diagnostics.append({"kind": "unrecognized_doc_review", "source": source})
            elif tools is not None:
                # A malformed list is its own event; the declaration before it stays in effect.
                kind = "tools"
                if "malformed" in tools:
                    state = "tools_malformed"
                    diagnostics.append({"kind": "tools_malformed", "source": source})
                else:
                    state, detail = "declared", json.dumps(tools["names"])
            elif arm_override is not None:
                kind, state = "arm_override", arm_override["trial"]
                detail = json.dumps(arm_override, sort_keys=True)
            elif outcome_notes.is_arm_override_attempt(text):
                state = "unrecognized_arm_override"
                diagnostics.append({"kind": "unrecognized_arm_override", "source": source})
            elif closeout is not None:
                kind, state = "closeout", "document"
                detail = json.dumps(closeout, sort_keys=True)
            elif text.startswith("closeout: document "):
                state = "unrecognized_closeout"
                diagnostics.append({"kind": "unrecognized_closeout", "source": source})
        events.append({
            "task_id": task_id, "note_index": note_index,
            "at_ms": epoch_ms(note.get("at")), "kind": kind,
            "session_key": session_key, "state": state, "detail": detail,
            "evidence_class": evidence_class,
        })

    if companions:
        _join_review_regimes(events, companions, diagnostics)

    if review_inputs is not None and any(event["kind"] == "review" for event in events):
        _review_records.bind(show, events, review_inputs)

    def timestamp(name):
        return epoch_ms(task[name]) if task.get(name) else None

    every, last_done_ms, due_ms = _schedule(task, show.get("periodic"))
    defer = task.get("defer")
    record = {
        "project": prefix, "task_id": task_id, "status": task["status"],
        "title": task["title"], "parent": task.get("parent"),
        "process": task.get("process"), "size": task.get("size"),
        "complexity": task.get("complexity"), "created_ms": timestamp("created"),
        "started_ms": timestamp("started"), "completed_ms": timestamp("completed"),
        "updated_ms": timestamp("updated"), "child_count": len(show.get("children") or []),
        "indexed_at_ms": indexed_at_ms, "missing_since_ms": None,
        "checkout": str(checkout), "divergent": None, "copies": None,
        "spec": task.get("spec"), "plan": task.get("plan"), "evidence_version": EVIDENCE_VERSION,
        "every": every, "last_done_ms": last_done_ms, "due_ms": due_ms,
        "defer_ms": epoch_ms(f"{defer}T00:00:00Z") if defer is not None else None,
        "decayed": is_decayed(task),
        "source": task.get("source"), "lane": task.get("lane", False),
        "depends": json.dumps(depends),
    }
    return record, events, diagnostics


def _gate(task: dict, diagnostics: list):
    """The last recorded flow gate: what the agent claims about the work's phase."""
    found = None
    for index, note in enumerate(task.get("notes") or []):
        text = note["text"].strip()
        if not text.startswith("gate:"):
            continue
        match = GATE_RE.fullmatch(text)
        source = f"task:{task['id']}:note:{index}"
        if not match:
            diagnostics.append({"kind": "unrecognized_gate", "source": source})
            continue
        tree = TREE_RE.match(match.group(2)) if match.group(1) == "verified" else None
        found = {"state": match.group(1), "tree": tree.group(1) if tree else None,
                 "at": epoch_ms(note["at"]), "evidence_class": "claimed", "source": source}
    return found


def _entry(store: dict, table: str, task_id: str, required, times):
    entry = store.get(table, {}).get(task_id)
    if entry is None:
        return None
    if not isinstance(entry, dict) or not all(_text(entry.get(field)) for field in required):
        raise ValueError(f"invalid {table} entry for {task_id}")
    return {**entry, **{field: epoch_ms(entry[field]) for field in times}}


def _park(store: dict, task_id: str):
    park = _entry(store, "parks", task_id,
                  ("owner", "session", "host", "worktree", "at", "next_step", "waiting_on", "title"),
                  ("at",))
    if park is None:
        return None
    reason = park.get("reason")
    if park["waiting_on"] not in WAITING_ON or reason not in REASONS | {None}:
        raise ValueError(f"invalid park entry for {task_id}")
    return {**park, "reason": reason}


def _validate_store(store, origin: str) -> dict:
    if not isinstance(store, dict) or not store.keys() <= {"claims", "parks", "escalations"} \
            or not all(isinstance(table, dict) for table in store.values()):
        raise ValueError(f"unexpected tables in claim store {origin}")
    return store


def normalize_task(show: dict, store: dict, store_ref: str) -> dict:
    """The classifier's view of one task from `tasks show` JSON and its shared claim store."""
    task = show.get("task") if isinstance(show, dict) else None
    if (not isinstance(task, dict) or not _text(task.get("id"))
            or task.get("status") not in OPEN_STATUSES | CLOSED_STATUSES
            or not isinstance(task.get("notes", []), list)):
        raise ValueError("invalid task record")
    tags = task.get("tags", [])
    if not isinstance(tags, list) or any(not _text(value) for value in tags):
        raise ValueError("invalid task tags")
    _validate_store(store, store_ref)
    task_id = task["id"]
    claim = _entry(store, "claims", task_id, ("owner", "session", "host", "worktree", "started", "seen"),
                   ("started", "seen"))
    park = _park(store, task_id)
    associations = lifecycle_associations(task)
    is_open = task["status"] in OPEN_STATUSES
    # Outstanding work is presently owned: claimed as doing, held, or parked. A shelved,
    # blocked or reset record is a declared stop, whatever its history says.
    started = task["status"] == "doing" or (task["status"] != "shelved"
                                             and (claim is not None or park is not None))
    evidence, keys, diagnostics = [], {}, []
    for table, entry in (("claims", claim), ("parks", park)):
        if entry is not None:
            reference = f"{store_ref}:{table}.{task_id}"
            evidence.append(reference)
            key = normalize_session(entry["session"], None)
            if key is not None:
                keys.setdefault(key, reference)
    latest = None  # the newest unambiguous transition; only its stamp can name the session
    for association in associations:
        evidence.append(association["source"])
        if association["session_key"] is None:
            diagnostics.append({"kind": "unstamped_transition", "source": association["source"]})
        if not association["ambiguous"]:
            latest = association
    if latest is not None and latest["session_key"] is not None:
        keys.setdefault(latest["session_key"], latest["source"])
    session_key = source = None
    if len(keys) > 1:
        diagnostics.append({"kind": "session_conflict", "keys": sorted(keys)})
    elif keys:
        session_key = next(iter(keys))
        if latest is not None and latest["session_key"] == session_key:
            source = latest["harness_session_source"]
    elif is_open and started:
        diagnostics.append({"kind": "missing_provenance"})
    location = claim or park or {"host": None, "worktree": None}
    gate = _gate(task, diagnostics)
    if gate is not None:
        evidence.append(gate["source"])
    return {
        "id": task_id, "status": task["status"], "decayed": is_decayed(task),
        "open": is_open, "started": started,
        "started_at": epoch_ms(task["started"]) if "started" in task else None,
        "park": park, "claim": claim, "session_key": session_key,
        "harness_session_source": source, "host": location["host"],
        "worktree": location["worktree"], "gate": gate,
        "next_step": park["next_step"] if park is not None else None,
        "associations": associations, "evidence": evidence, "diagnostics": diagnostics,
    }


def classify(task: dict, execution: dict, now: int) -> str | None:
    """The finding kind for one task at `now`, or None when nothing is outstanding.

    Precedence: nothing outstanding; a declared user wait; an agent continuation;
    unresolved identity; a dead process; a harness wait; a stopped turn or a row
    gone after captured terminal evidence; working. Confirmed death outranks a
    harness wait because the row that shows the wait is stale once its process is
    gone. Persistence thresholds are the reconciler's.
    """
    if type(now) is not int:
        raise ValueError("now must be an integer")
    if not all(type(task.get(field)) is bool for field in ("open", "started")) or "park" not in task:
        raise ValueError("invalid task view")
    if (execution.get("state") not in STATES or type(execution.get("qualified")) is not bool
            or type(execution.get("terminal_evidence", False)) is not bool
            or execution.get("liveness", "unknown") not in LIVENESS):
        raise ValueError("invalid execution evidence")
    if "updated_at" in execution and (type(execution["updated_at"]) is not int
                                      or execution["updated_at"] > now):
        raise ValueError("execution evidence is not from the past")
    if not (task["open"] and task["started"]):
        return None
    park = task["park"]
    if park is not None:
        if park.get("waiting_on") not in WAITING_ON or park.get("reason") not in REASONS | {None}:
            raise ValueError("invalid park")
        # An agent park is ordinary continuation; no reason in the vocabulary declares a
        # child wait, so child kinds wait for their own evidence slice.
        return "user-wait" if park["waiting_on"] == "user" else None
    if not execution["qualified"]:
        return "unknown"
    if execution.get("liveness") == "dead":
        return "stalled"
    state = execution["state"]
    if state in ("needs-input", "needs-approval"):
        return "user-wait"
    if state in ("done", "idle", "error"):
        return "stalled"
    if state in ("removed", "absent"):
        # A missing row is a stop only after a captured session-end or reap.
        return "stalled" if execution.get("terminal_evidence") else "unknown"
    return None


def claims_dir(env: dict) -> Path:
    """The directory of shared claim stores the tasks CLI keeps, one per project."""
    if "XDG_STATE_HOME" in env:
        base = Path(env["XDG_STATE_HOME"])
        if not base.is_absolute():
            raise ValueError("XDG_STATE_HOME must be absolute")
    elif "HOME" in env:
        base = Path(env["HOME"]) / ".local/state"
    else:
        raise ValueError("neither XDG_STATE_HOME nor HOME is set")
    return base / "tasks" / "claims"


def store_path(task_id: str, env: dict) -> Path:
    """The shared claim store the tasks CLI keeps for this task's project."""
    prefix, separator, _ = task_id.rpartition("-")
    if not separator or not prefix:
        raise ValueError("task id must be <prefix>-<hex>")
    return claims_dir(env) / f"{prefix}.toml"


def load_store(path: Path) -> dict:
    """Read a claim store as the tasks CLI wrote it; a missing store is empty."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        store = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"unreadable claim store {path}") from error
    return _validate_store(store, str(path))


def read_task(task_id: str, worktree: Path, store: Path, run=subprocess.run, env=None) -> dict:
    """Resolve one task, by its canonical id, from its owning worktree and the shared store."""
    env = os.environ if env is None else env
    canonical = names.canonical_id(task_id, env, run)
    result = run(["tasks", "-C", str(worktree), "show", canonical],
                 text=True, capture_output=True, timeout=10, env=env)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ValueError(f"tasks show {canonical} failed: {detail}")
    show = json.loads(result.stdout)
    if not isinstance(show, dict) or not isinstance(show.get("task"), dict):
        raise ValueError(f"tasks show {canonical} returned no task object")
    if show["task"].get("id") != canonical:
        raise ValueError(f"tasks show {canonical} answered {show['task'].get('id')!r}: a tasks defect")
    return normalize_task(show, load_store(store), f"claims:{store}")
