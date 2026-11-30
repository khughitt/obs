"""Recognize a relayed review in a human turn and a review request in an assistant turn.
Pure; returns labels, counts, kinds and repository-relative paths,
never text. Every pattern here is versioned with VERSION; changing one bumps it."""

from collections import Counter
import json
import re

VERSION = "review-v1"
RUBRICS = {"p-scale": {"P0": 1, "P1": 1, "P2": 2, "P3": 3},
           "superpowers": {"Critical": 1, "Important": 2, "Minor": 3},
           "high-medium-low": {"High": 1, "Medium": 2, "Low": 3}}
RUBRIC_OF_LABEL = {label: name for name, labels in RUBRICS.items() for label in labels}
LABELS = "|".join(RUBRIC_OF_LABEL)
FINDING = re.compile(
    rf"\*\*\[?({LABELS})\b"
    rf"|\[({LABELS})\b[^\]\n]*\]"
    rf"|^[ \t]*(?:[-*]|\d+\.)[ \t]+({LABELS})[ \t]*(?:—|–|-|:)", re.M)
PASTE_TAG = re.compile(r"</?pasted_content[^>]*>")
ACCEPT = re.compile(
    r"\b(?:approved?|lgtm|looks (?:good|right)|ready for (?:execution|implementation|"
    r"implementation planning|planning|merge|merging)|no (?:remaining |blocking |further )?"
    r"(?:review )?(?:findings|issues)|proceed|go ahead|ship it|"
    r"let(?:'|’)?s (?:continue|proceed|create|write|execute|implement|merge))\b", re.I)
REVISE = re.compile(
    r"\b(?:revise|needs? (?:changes|revision|work)|not ready|before (?:execution|implementation|"
    r"approving|approval|merging|planning|sending)|(?:fix|resolve|address)\b[^.\n]{0,80}\bbefore\b|"
    r"would(?:n(?:'|’)t| not) (?:execute|approve|merge))", re.I)
FINISH_CHOICE = re.compile(r"\s*(?:[12]\b|merge|push)", re.I)
REQUEST = re.compile(
    r"please review|review (?:it|this|the (?:spec|plan|design|changes|diff|branch|implementation))\b|"
    r"parked (?:for|awaiting|waiting on) your (?:review|approval)|awaiting your (?:review|approval)|"
    r"waiting on your (?:review|approval)|on (?:your )?approval,? i(?:'|’)(?:ll|d)|once you approve|"
    r"needs your review", re.I)
FINISH = re.compile(r"merge back to \S+ locally|push and create a pull request|"
                    r"what should i do with the \S+ branch", re.I)
NEXT_STEP = (("spec", re.compile(r"\b(?:write|writing)[- ](?:the )?(?:implementation )?plans?\b|writing-plans", re.I)),
             ("plan", re.compile(r"\bexecut(?:e|ion|ing)\b|executing-plans|subagent-driven", re.I)),
             ("impl", re.compile(r"\bmerge\b|\bland(?:ing)?\b|finish(?:ing)? the branch|close (?:it|the task)", re.I)))
KIND_CUES = (("spec", re.compile(r"\b(?:spec|design)\b|docs/(?:specs|designs)/", re.I)),
             ("plan", re.compile(r"\bplan\b|docs/plans/", re.I)),
             ("impl", re.compile(r"\b(?:implementation|diff|branch|changes|code)\b", re.I)))
DOC_PATH = re.compile(r"docs/(specs|designs|plans)/[\w.-]+\.md")
CODE_PATH = re.compile(r"[\w./-]+\.(?:py|rs|ts|tsx|js|go|sh|sql|toml|json)(?::\d+|#L\d+)")


def rubric_of(labels) -> str:
    rubrics = {RUBRIC_OF_LABEL.get(label, "unknown") for label in labels}
    if not rubrics:
        return "none"
    return rubrics.pop() if len(rubrics) == 1 else "mixed"


def rank(label, rubric):
    return RUBRICS.get(rubric, {}).get(label)


def review_request(text):
    if FINISH.search(text):
        return "finish"
    match = REQUEST.search(text)
    if match is None:
        return None
    for kind, pattern in NEXT_STEP:
        if pattern.search(text):
            return kind
    before = text[:match.start()]
    found = [(m.start(), kind) for kind, pattern in KIND_CUES for m in pattern.finditer(before)]
    return max(found)[1] if found else "unknown"


def _cited(body):
    doc = DOC_PATH.search(body)
    if doc is not None:
        return ("plan" if doc.group(1) == "plans" else "spec"), doc.group(0)
    if CODE_PATH.search(body):
        return "impl", None
    return None, None


def classify(text, pending=None, open_revise=()):
    body = PASTE_TAG.sub("", text)
    labels = Counter(next(group for group in match.groups() if group)
                     for match in FINDING.finditer(body))
    accept, revise = ACCEPT.search(body) is not None, REVISE.search(body) is not None
    if pending == "finish" and FINISH_CHOICE.match(body):
        verdict = "accept"
    elif accept != revise:
        verdict = "accept" if accept else "revise"
    else:
        verdict = "unknown"
    if labels:
        form = "findings"
    elif pending is not None or (open_revise and verdict != "unknown"):
        form = "pending"
    else:
        return None
    cited_kind, cited_path = _cited(body)
    if pending in ("spec", "plan", "impl"):
        artifact = pending
    elif pending == "finish":
        artifact = "impl"
    elif cited_kind is not None:
        artifact = cited_kind
    elif len(open_revise) == 1:
        artifact = open_revise[0]
    else:
        artifact = "unknown"
    return {"form": form, "verdict": verdict, "artifact": artifact,
            "artifact_path": cited_path if cited_kind == artifact else None,
            "rubric": rubric_of(labels), "labels": json.dumps(dict(sorted(labels.items()))),
            "extractor": VERSION}


def on_assistant_text(session, text):
    request = review_request(text)
    if request is not None:
        session["_review_pending"] = request


def on_human_turn(session, text):
    open_revise = session.setdefault("_open_revise", [])
    found = classify(text, session.pop("_review_pending", None), open_revise)
    if found is None:
        return None
    if found["verdict"] == "revise" and found["artifact"] != "unknown" \
            and found["artifact"] not in open_revise:
        open_revise.append(found["artifact"])
    elif found["verdict"] == "accept" and found["artifact"] in open_revise:
        open_revise.remove(found["artifact"])
    return found
