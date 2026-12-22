"""The outcome note grammars, the flow verified gate's review
dispositions, arm override and document closeout notes, the documentation-review
notes of lore's curate-docs skill and the `tools:` notes that declare a task's
external tools. Pure: note text in, typed dicts out; None when a note does not parse."""

import re

REVIEW_RE = re.compile(
    r"review:\s*(spec|plan|impl)\s+round\s+(\d+)\s+—\s*verdict:\s*(revise|accept);\s*"
    r"findings:\s*([^;]+?);\s*reviewer:\s*(\S+)")
REGIME_ROUND = r"review regime: (spec|plan|impl) round ([1-9][0-9]*)"
REGIME_KEY_RE = re.compile(REGIME_ROUND + r"(?=\s|$)")
STAGE_PAIR = r"[a-z][a-z0-9]{1,7}=(?:experimental|pre-release|supported)"
REGIME_RE = re.compile(
    REGIME_ROUND + rf" — stages: ({STAGE_PAIR}(?:,{STAGE_PAIR})*); "
    r"process: (direct|planned); rubric: ((?:early|supported)-[1-9][0-9]*)")
FINDING_RE = re.compile(r"([A-Za-z][A-Za-z0-9]*)\s+(\d+)")
CONCERNS_RE = re.compile(r"concerns:\s*([a-z0-9]+-[0-9a-f]{6})\s+(defect|change|extension)\s+—\s*\S.*", re.S)
DISPOSITION_RE = re.compile(r"(important|minor)\s+(addressed|deferred)\s+\S[^,;]*")
DISPOSITIONS = ("important_addressed", "important_deferred", "minor_addressed", "minor_deferred")
# curate-docs notes (lore skills/curate-docs): a pass's review note, its resolution note
# and the notes of the human's rulings on the review task, and a confirmation on each
# reused owner task.
TASK = r"[a-z0-9]+-[0-9a-f]{6}"
DOC_REVIEW_RE = re.compile(r"curate-docs: rubric (v\d+); (.*); unresolved: (\d+)", re.S)
DOC_COMMIT_RE = re.compile(r"(?:^|; )commit ([0-9a-f]{7,40})(?=[ ;]|$)")
# The pilot backfills (rubric v1) point findings at their owners inside the review note.
# A pointer is any arrow to something shaped like a task id, so a mistyped id still counts
# as one and fails the note rather than dropping the finding.
DOC_POINTER_RE = re.compile(rf"->\s*{TASK}")
DOC_POINTED_RE = re.compile(rf"(?:(?:stale|proposed|refined|mechanical): )?(.+?) -> ({TASK})", re.S)
DOC_RESOLVED_RE = re.compile(rf"(.+?) -> ({TASK}) \((reused|filed)\)", re.S)
DOC_DECISIONS_RE = re.compile(r"decision: (\d+) awaiting the human")
DOC_RULING_RE = re.compile(rf"curate-docs: ruling ({TASK}) at ([0-9a-f]{{7,40}}); (.+)", re.S)
DOC_UNTASKED_RE = re.compile(r"(.+?) -> (declined|answered)", re.S)
DOC_CONFIRMS_RE = re.compile(rf"curate-docs: ({TASK}) at ([0-9a-f]{{7,40}}) confirms: \S.*", re.S)
# A planned step child's verified gate whose review its parent's whole-branch review covers
# (flows flow/gate-notes.md, "A deferred review"): no review, so no dispositions. Read by
# flows' own rules (bin/flow-state _parse_verdict, _parse_fields): a tree token, when present,
# of 40 lowercase hex; fields checks, review and reviewer, each exactly once and non-empty;
# review exactly `deferred to <task-id>` with single spaces; reviewer exactly `none`.
TREE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])tree:([0-9A-Za-z]*)")
VERDICT_FIELDS = ("checks", "review", "reviewer")
DEFERRAL_RE = re.compile(r"deferred to ([a-z][a-z0-9]*-[0-9a-f]{6})")
# A consumer's verified gate relying on its primary task's combined review (flows
# flow/gate-notes.md, "A covered review"): no review of its own, so no dispositions. The same
# field rules as a deferral, and the tree token leads the detail, so that one inside
# `checks:` is never read as the covered tree.
LEADING_TREE_RE = re.compile(r"tree:[0-9a-f]{40}")
COVERAGE_RE = re.compile(r"covered by ([a-z][a-z0-9]{1,7}-[0-9a-f]{6}) impl ([1-9][0-9]*) sha256:([0-9a-f]{64})")
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
# User arm override (flows bin/trial-arm OVERRIDE_RE): `arm: <trial> <dash> override: <why>`.
ARM_OVERRIDE_RE = re.compile(r"arm:\s*(\S+)\s+(?:—|–|--|-)\s+override:\s*(\S.*)", re.S)
ARM_OVERRIDE_ATTEMPT_RE = re.compile(r"arm:\s*\S+.*override\b.*", re.S)
# Document-path closeout (flows src/flows/gate_state.py CLOSEOUT_RE).
CLOSEOUT_DOCUMENT_RE = re.compile(r"closeout: document (\S+) — revision: ([0-9a-f]{40})")


def parse_review(text: str) -> dict | None:
    match = REVIEW_RE.fullmatch(text.strip())
    if match is None or int(match.group(2)) < 1:
        return None
    findings = {}
    if match.group(4).strip() != "none":
        for part in match.group(4).split(","):
            finding = FINDING_RE.fullmatch(part.strip())
            if finding is None or finding.group(1) in findings:
                return None
            findings[finding.group(1)] = int(finding.group(2))
    return {"artifact": match.group(1), "round": int(match.group(2)), "verdict": match.group(3),
            "findings": findings, "reviewer": match.group(5)}


def review_regime_key(text: str) -> tuple[str, int] | None:
    """Identify a round even when the rest of its companion is malformed."""
    match = REGIME_KEY_RE.match(text.strip())
    if match is None:
        return None
    try:
        return match[1], int(match[2])
    except ValueError:
        return None


def parse_review_regime(text: str) -> dict | None:
    match = REGIME_RE.fullmatch(text.strip())
    if match is None or (key := review_regime_key(text)) is None:
        return None
    pairs = [pair.split("=", 1) for pair in match[3].split(",")]
    prefixes = [prefix for prefix, _ in pairs]
    if prefixes != sorted(set(prefixes)):
        return None
    return {"artifact": key[0], "round": key[1], "stages": dict(pairs),
            "process": match[4], "rubric": match[5]}


def parse_concerns(text: str) -> dict | None:
    match = CONCERNS_RE.fullmatch(text.strip())
    if match is None:
        return None
    return {"concerns": match.group(1), "kind": match.group(2)}


def parse_arm_override(text: str) -> dict | None:
    """An `arm: <trial> — override: <why>` note, matching flows `trial-arm` separators."""
    match = ARM_OVERRIDE_RE.fullmatch(text.strip())
    if match is None:
        return None
    return {"trial": match.group(1), "reason": match.group(2)}


def is_arm_override_attempt(text: str) -> bool:
    """Whether a note begins like an `arm:` override attempt (even if malformed)."""
    return ARM_OVERRIDE_ATTEMPT_RE.fullmatch(text.strip()) is not None


def parse_document_closeout(text: str) -> dict | None:
    """A `closeout: document <ref> — revision: <40 hex>` note from `flow-gate close`."""
    match = CLOSEOUT_DOCUMENT_RE.fullmatch(text.strip())
    if match is None:
        return None
    return {"reference": match.group(1), "revision": match.group(2)}


def parse_tools(text: str) -> dict | None:
    """A `tools:` note as `{"names": sorted unique}`, `{"names": []}` for `tools: none`, or
    `{"malformed": True}` when its list does not parse; None when it is not a `tools:` note."""
    text = text.strip()
    if not text.startswith("tools:"):
        return None
    body = text.removeprefix("tools:").strip()
    if body == "none":
        return {"names": []}
    names = [part.strip() for part in body.split(",")]
    if not all(TOOL_NAME_RE.fullmatch(name) for name in names) or "none" in names:
        return {"malformed": True}
    return {"names": sorted(set(names))}


def _verdict_items(detail: str):
    body = TREE_TOKEN_RE.sub("", detail, count=1).strip().lstrip("—-").strip()
    for part in body.split(";"):
        name, sep, value = part.strip().partition(":")
        yield name.strip() if sep else "", value.strip()


def review_field(detail: str | None) -> str | None:
    """The review value, None for an absent field, or empty for an ambiguous value."""
    values = [value for name, value in _verdict_items(detail or "") if name == "review"]
    if len(values) > 1:
        return ""
    return values[0] if values else None


def _unreviewed_field(detail: str) -> str | None:
    """The review value of a gate that holds no review of its own: every verdict field exactly
    once and `reviewer: none`. None for any other detail."""
    fields = {}
    for name, value in _verdict_items(detail):
        if name not in VERDICT_FIELDS or name in fields or not value:
            return None
        fields[name] = value
    if len(fields) != len(VERDICT_FIELDS) or fields["reviewer"] != "none":
        return None
    return fields["review"]


def review_deferral(detail: str | None) -> str | None:
    """The parent named by a valid deferral, or None for other verdicts."""
    if not detail or "review:" not in detail:
        return None
    token = TREE_TOKEN_RE.search(detail)
    if token and not re.fullmatch(r"[0-9a-f]{40}", token.group(1)):
        return None
    match = DEFERRAL_RE.fullmatch(_unreviewed_field(detail) or "")
    return match.group(1) if match else None


def review_coverage(detail: str | None) -> dict | None:
    """The primary `task`, `round` and review `sha256` a valid coverage reference names, or None
    for other verdicts."""
    if not detail or "review:" not in detail or not LEADING_TREE_RE.fullmatch(detail.split(None, 1)[0]):
        return None
    match = COVERAGE_RE.fullmatch(_unreviewed_field(detail) or "")
    if match is None:
        return None
    try:
        return {"task": match[1], "round": int(match[2]), "sha256": match[3]}
    except ValueError:   # more digits than int() reads
        return None


def parse_dispositions(detail: str | None) -> dict | None:
    """Counts from a verified gate's `review:` field; the grammar is tack's
    agents/flow/gate-notes.md (finding := severity disposition text, text without , or ;).
    None when there is no such field or it does not parse."""
    review = review_field(detail)
    if review is None:
        return None
    counts = dict.fromkeys(DISPOSITIONS, 0)
    if review.strip() == "none":
        return counts
    for part in review.split(","):
        finding = DISPOSITION_RE.fullmatch(part.strip())
        if finding is None:
            return None
        counts[f"{finding.group(1)}_{finding.group(2)}"] += 1
    return counts


def parse_doc_review(text: str) -> dict | None:
    """A curate-docs note as `{"form": "review" | "resolution" | "ruling" | "confirmation", ...}`.
    A finding's owner is the task that resolves it; the resolution note names one per
    finding, and a rubric v1 review note may too (the pilot backfills, the only review
    notes that do). A ruling note counts its items by what the human's ruling led to
    (`tasked`, `declined`, `answered`), and its `findings` are the tasked ones. A finding
    whose text holds another pointer, a v1 segment that points at a task but does not
    parse, a ruling item whose text holds an arrow, or any unrecognized resolution or
    ruling item makes the note None."""
    text = text.strip()
    if text.startswith("curate-docs: resolution;"):
        findings, decisions = [], None
        for item in text.removeprefix("curate-docs: resolution;").split("; "):
            item = item.strip()
            resolved, decided = DOC_RESOLVED_RE.fullmatch(item), DOC_DECISIONS_RE.fullmatch(item)
            if resolved is not None:
                if DOC_POINTER_RE.search(resolved.group(1)):
                    return None
                findings.append({"text": resolved.group(1), "owner": resolved.group(2),
                                 "action": resolved.group(3)})
            elif decided is not None and decisions is None:
                decisions = int(decided.group(1))
            else:
                return None
        return {"form": "resolution", "decisions": decisions, "findings": findings}
    ruling = DOC_RULING_RE.fullmatch(text)
    if ruling is not None:
        findings, untasked = [], {"declined": 0, "answered": 0}
        for item in ruling.group(3).split("; "):
            item = item.strip()
            tasked, closed = DOC_RESOLVED_RE.fullmatch(item), DOC_UNTASKED_RE.fullmatch(item)
            parsed = tasked or closed
            if parsed is None or "->" in parsed.group(1):
                return None
            if tasked is not None:
                findings.append({"text": tasked.group(1), "owner": tasked.group(2), "action": tasked.group(3)})
            else:
                untasked[closed.group(2)] += 1
        return {"form": "ruling", "review": ruling.group(1), "commit": ruling.group(2),
                "tasked": len(findings), **untasked, "findings": findings}
    confirms = DOC_CONFIRMS_RE.fullmatch(text)
    if confirms is not None:
        return {"form": "confirmation", "review": confirms.group(1), "commit": confirms.group(2)}
    review = DOC_REVIEW_RE.fullmatch(text)
    if review is None:
        return None
    commit = DOC_COMMIT_RE.search(review.group(2))
    if commit is None:
        return None
    findings = []
    for segment in review.group(2).split("; ") if review.group(1) == "v1" else ():
        if DOC_POINTER_RE.search(segment) is None:
            continue
        pointed = DOC_POINTED_RE.fullmatch(segment)
        if pointed is None or pointed.group(1).startswith("decision: ") \
                or DOC_POINTER_RE.search(pointed.group(1)):
            return None
        findings.append({"text": pointed.group(1), "owner": pointed.group(2)})
    return {"form": "review", "rubric": review.group(1), "commit": commit.group(1),
            "unresolved": int(review.group(3)), "findings": findings}


def canonical_severity(label):
    """Read one historical label without changing its count, rank or grammar."""
    value = label.strip()
    if value.isascii():
        value = value.lower()
        if value in {"critical", "high", "p0", "p1"}:
            return "critical"
        if value in {"important", "medium", "moderate", "p2", "must-fix"}:
            return "important"
        if value in {"minor", "low", "p3"}:
            return "minor"
    return "unknown"
