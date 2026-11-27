"""Label a session's intent from its opening and its outcome from its final assistant text.
Pure and rule-based; keeps labels, never text. The intent rules are the 28-day
first-prompt inspection's (hq-83c787); every pattern here is versioned with VERSION,
and changing one bumps it."""

import re

VERSION = "session-labels-v1"
INTENTS = ("take", "pair", "brief", "review", "scope", "next", "execute", "question", "idea",
           "relayed-status", "reply", "quiet-window", "other-skill", "other", "test", "none")
OUTCOMES = ("done", "review-accept", "review-revise", "scoped", "filed", "dropped", "recorded",
            "parked", "recommend-next", "running", "question", "other", "none")

# Configuration commands modify a session without saying what it is for.
CONFIG = frozenset({"/clear", "/model", "/effort", "/login", "/status", "/copy", "/rename",
                    "/remote-control", "/new"})
SCOPE_COMMANDS = frozenset({"/scope", "$scope"})
COMMAND_NAME = re.compile(r"<command-name>\s*(\S+?)\s*</command-name>")
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
TYPED_COMMAND = re.compile(r"^([/$][a-z][a-z0-9:-]*)(?=\s|$)")
PASTE_TAG = re.compile(r"</?pasted_content[^>]*>")
TEST_CWD = re.compile(r"/tmp/|relay-smoke|/cwd$|/wt$|bg-tasks")
TEST_TEXT = re.compile(r"^(reply with (just )?the (single )?word|use the (agent|askuserquestion|shell) tool|"
                       r"run this exact (bash|command)|without running any tools|this is a (test|throwaway)|"
                       r"use bash once|launch one subagent with the agent tool|route check\b|readback probe\b|reply with exactly)", re.I)
# A task id leads replies and relayed reports alike: `obs-b2cedd: agree`, `obs-b2cedd is parked`.
TASK_ID = r"[a-z][a-z0-9]*-[0-9a-f]{6}"
INTENT_RULES = (
    # A brief another agent wrote for this session, such as a dispatched reviewer's.
    ("brief", re.compile(r"^(you are (an?|the) [^.]*\b(reviewer|labeler|implementer|worker)\b|"
                         r"# [^#]*\bbrief\b|read \S+ and do what it says)", re.I)),
    ("pair", re.compile(r"^(follow \S*pair/skill\.md: )?pair on \S+, (lead|reviewer)\b", re.I)),
    ("scope", re.compile(r"^(let'?s )?(/scope|scope\b|do some (task/idea )?scoping|working on scoping)|"
                         r"^let'?s review (and curate|open tasks|recently added thoughts|thoughts)", re.I)),
    ("take", re.compile(r"^(let'?s |lets )?(take|tackle|start|work on|work through|pick up|continue|address|"
                        r"revisit|resume|implement|fix|finish|close out|verify and close out|plan)\b|"
                        r"^let'?s see if we can (close out|finish)|^let take\b", re.I)),
    ("execute", re.compile(r"^(let'?s |lets )?(execut|run superpowers|please run docs/plans|run the live cutover)", re.I)),
    ("review", re.compile(r"^(please |pleaes |plase )?r(e)?view\b|^please r(e)?view|^let'?s review (the|some|pr|#)", re.I)),
    ("next", re.compile(r"^(what (tasks )?should we tackle?|choose (the )?next|next-steps)", re.I)),
    ("reply", re.compile(r"^(drops? approved|approve|> |\d\. |me:|okay great|i found one issue|"
                         r"the brief|i'?ve finished|--- user ---)|"
                         rf"^{TASK_ID}\s*(:|-|–|—)\s", re.I)),
    ("relayed-status", re.compile(r"^(\S+-[0-9a-f]{6}|[a-z0-9]+-\d+) is (done|complete|parked for your|"
                                  r"ready for (your )?(\w+ )?(review|approval))|"
                                  r"^the (design|plan|spec) for \S+ is ready for your|"
                                  r"^i (scoped|took|picked|made the change)|^the (revised plan|screenshot)|^i'?m (preparing to take|"
                                  r"having an agent)|^we are working on \.worktrees", re.I)),
    ("quiet-window", re.compile(r"^(host will be quiet|the host (should|will) be|computer will be quiet|"
                                r"i('m| am) getting ready to (go to bed|sleep)|i logged out)", re.I)),
    ("idea", re.compile(r"^(idea|task idea|task ideas|task suggestion|let'?s create (a|and scope a) task|"
                        r"let'?s add a couple tasks|`tasks`|idea for|i have a couple of( related)? ideas|"
                        r"i wanted to get your thoughts|i would like to explore)", re.I)),
    ("question", re.compile(r"^(is there|is it|can you|how is|would it be|i have a few questions|when i (attempt|try)|"
                            r"what is|what would be|i noticed|i just noticed|taking a step back|we (have )?recently|"
                            r"quick zsh question|are there other|do the|currently,|as the|recently,|"
                            r"i'?m (currently )?(trying|reviewing|investigating|getting)|i am (investigating|trying)|"
                            r"question from|one of the|do you think|how (can|do|does|should|would)\b)|"
                            r"^(what|why|how|where|which|who|whose|is|are|does|do|can|could|should|would)\b[^.]*\?", re.I)),
)

# The outcome is read from the final text's lead, where reports state it first.
LEAD_CHARS = 300
LEAD_SENTENCES = 2
LEAD_END = re.compile(r"(?<=[.!?])\s+|\n")
MARKUP = re.compile(r"[*_`#>]+|^\s*[-\d.]+\s+")
OUTCOME_RULES = (
    # A request for the user's decision comes first: it may name an approval or a revision.
    ("parked", re.compile(r"\b(parked|waiting (on|for) your|awaiting your|needs? your (approval|decision|review)|"
                          r"i need your|ready for your (\w+ )?(approval|review))\b|"
                          r"^(approve|merge|proceed with|publish|push|run|activate)\b[^.?]*\?", re.I)),
    ("review-revise", re.compile(r"\b(revise|not ready|needs? (changes|revision|work)|"
                                 r"before (planning|execution|implementation|approv\w*|merg\w*)|"
                                 r"i'?d change|(recommend|request) (one |two |three )?(revisions?|changes)|"
                                 r"would(n'?t| not) (approve|merge|execute))\b", re.I)),
    ("review-accept", re.compile(r"\b(verdict: accept|accept(ed)? in round|accepted with|i recommend approv|"
                                 r"i'?d approve|i accept\b|recommend authoriz|(yes, )?approve (it|the|this|both|all)|lgtm|"
                                 r"looks (good|right|ready))", re.I)),
    ("done", re.compile(r"^done\b|\b(is (done|closed|complete|merged|live)|are (done|closed|merged|live)|merged|"
                        r"closed|completed|finished|landed|fixed)\b", re.I)),
    ("scoped", re.compile(r"^reviewed (\w+ ){1,3}(ideas|reports|entries)\b|\b(scoped|scope pass|scope queue|shelved|briefed|no (new|additional) tasks|"
                          r"(queue|inbox) is (now )?empty)\b", re.I)),
    ("filed", re.compile(r"\b(filed|(added|created) (a|an|one|two|three|four|five|\d+|the) ([\w-]+ ){0,3}"
                         r"(tasks?|follow-ups?|ideas?))\b", re.I)),
    ("dropped", re.compile(r"\b(dropped|i'?ve dropped)\b", re.I)),
    ("recorded", re.compile(r"\b(recorded (your|both|the)|is recorded on|your (approval|answer|decision|choice)[^.]{0,60}\b(is|are) recorded)", re.I)),
    ("recommend-next", re.compile(r"^(i'?d (start|take|tackle|pick|go) with|i'?d (take|tackle|pick)\b|"
                                  r"next,? i'?d|i recommend (starting|taking|tackling|fixing|picking|"
                                  rf"{TASK_ID}))", re.I)),
    ("running", re.compile(r"\b(still running|i'?ll wait|is running|are running)\b", re.I)),
)
# "Nothing was merged" and "has not landed yet" report work that is not done.
DONE_WORDS = r"(done|closed|complete|merged|live|completed|finished|landed|fixed)\b"
NOT_DONE = re.compile(rf"\b(nothing|not|never)\s+(\w+\s+){{0,2}}?{DONE_WORDS}|n't\s+(\w+\s+)?{DONE_WORDS}", re.I)


def _flat(text):
    return " ".join(PASTE_TAG.sub("", text).replace("\u2019", "'").split())


def intent_of(text, cwd, command=None):
    """The opening's intent: `command` is its first non-configuration slash command, if any."""
    flat = _flat(text).lstrip("*")
    if TEST_CWD.search(cwd or "") or TEST_TEXT.match(flat):
        return "test"
    if command in SCOPE_COMMANDS:
        return "scope"
    if command is not None:
        return "other-skill"
    for label, pattern in INTENT_RULES:
        if pattern.search(flat):
            return label
    return "other"


def outcome_of(text):
    flat = text.strip().replace("\u2019", "'")
    if not flat:
        return "none"
    lead = " ".join(LEAD_END.split(flat[:LEAD_CHARS])[:LEAD_SENTENCES])
    lead = MARKUP.sub("", lead).strip()
    for label, pattern in OUTCOME_RULES:
        negated = label == "done" and not lead.lower().startswith("done") and NOT_DONE.search(lead)
        if pattern.search(lead) and not negated:
            return label
    return "question" if flat.endswith("?") else "other"


def command_of(text):
    """A Claude command record's command and arguments, or None when the text holds none."""
    name = COMMAND_NAME.search(text)
    if name is None:
        return None
    args = COMMAND_ARGS.search(text)
    return name.group(1), (args.group(1).strip() if args else "")


def _opening_open(session):
    """True until the opening is labelled. A session restored from state saved before these
    labels has no `intent` key: its opening may have passed unseen, so it stays unknown."""
    return "intent" in session and session["intent"] is None


def on_command(session, text, cwd):
    """A command record before the opening: a configuration command leaves the opening open;
    any other command is the opening."""
    if not _opening_open(session):
        return
    found = command_of(text)
    if found is None or found[0] in CONFIG:
        return
    session["intent"] = intent_of(found[1], cwd, found[0])


def on_human_turn(session, text, cwd):
    if not _opening_open(session):
        return
    text = text.lstrip()
    typed = TYPED_COMMAND.match(text)
    command = typed.group(1) if typed else None
    if command in CONFIG:
        # A configuration command typed ahead of the prompt in the same turn: its line is the
        # command and its arguments; read the lines after it.
        text = text.split("\n", 1)[1].lstrip() if "\n" in text else ""
        if not text:
            return
        typed = TYPED_COMMAND.match(text)
        command = typed.group(1) if typed else None
    session["intent"] = intent_of(text, cwd, command)


def on_assistant_text(session, text):
    if text.strip():
        session["outcome"] = outcome_of(text)
