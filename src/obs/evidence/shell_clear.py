"""Clear a shell command as known not to write a reviewed artifact.

Clearance is by what a complete command form is known to write, never by the paths it
mentions: an argument can be the input that decides the output (`git apply x.patch`), and
an option can turn a reader into a writer (`git diff --output=…`, `sed … -e 'w …'`). A
command is cleared when every segment is a recognized form; everything else is uncleared.
Every command is recognized only with the options on its own allowlist: an option not
listed leaves the command unrecognized, however harmless it looks, so each allowlist below
is chosen from that command's common reading/listing options only, with every option that
writes a file or runs other code left off. A word is trusted only as written: any unquoted
`\\`, `$`, backtick, `{` or `}` can make the shell turn it into something else before the
command ever sees it, so such a word leaves the command unparsable rather than guessed at;
unquoted globs (`*?[`) are left alone since they only ever narrow existing paths. A quote
is trusted only as the shell reads it: a `'...'` or `"..."` span is one word only when
nothing else touches it in the same word (`'-'i` is two shell words glued together, not
one), a single-quoted span is always literal, and a double-quoted span containing `$`, `\\`
or a backtick is refused rather than resolved — this module does not model expansion or
backslash-escaping, so it never guesses what either would produce. Growing these lists is
a VERSION bump with a test per added form."""

import re

VERSION = "clear-v1"
# Commands recognized as reads by their name alone; each one's own allowlist of options
# is in COMMAND_OPTIONS, and a command missing from COMMAND_OPTIONS accepts no option at
# all (bare invocation only).
READ_COMMANDS = frozenset({"ls", "cat", "head", "tail", "wc", "grep", "jq", "pwd", "echo",
                           "printf", "true", "date", "which", "stat", "diff", "cut", "tr",
                           "basename", "dirname", "realpath", "readlink", "cd", "sleep"})
COMMAND_OPTIONS = {
    # combined short flags for listing/formatting only; no write, no exec.
    "ls": re.compile(r"-[laAhRrSt1FGp]+|--color(?:=\w+)?"),
    "cat": re.compile(r"-[nAbesvETu]+"),
    "head": re.compile(r"-\d+|-[qvz]+|-n|-c|--lines|--bytes|--quiet|--silent|--verbose|"
                        r"--zero-terminated"),
    "tail": re.compile(r"-\d+|-[qvz]+|-n|-c|--lines|--bytes|--quiet|--silent|--verbose|"
                        r"--zero-terminated"),
    "wc": re.compile(r"-[lwcmL]+|--lines|--words|--chars|--bytes|--max-line-length"),
    # counting/matching/case/regex-flavor options; no --pre-style execution (rg only).
    "grep": re.compile(r"-[cnirREFGPvloxHhsqAaBbC]+|--color(?:=\w+)?"),
    "jq": re.compile(r"-[rcnesRCMj]+"),
    "pwd": re.compile(r"-[LP]"),
    "echo": re.compile(r"-[nEe]+"),
    "date": re.compile(r"-[uIR]+|--utc|--iso-8601(?:=\w+)?|--rfc-email|--rfc-3339(?:=\w+)?"),
    "which": re.compile(r"-a"),
    "stat": re.compile(r"-[fLt]+"),
    "diff": re.compile(r"-[uqrNswbicy]+|--color(?:=\w+)?"),
    # exact field/delimiter/byte selectors only: digits, comma, hyphen, or one bare char.
    "cut": re.compile(r"-s|--complement|-d.?|-[cfb][\d,-]*"),
    "tr": re.compile(r"-[dscCt]+"),
    "basename": re.compile(r"-[asz]+|--multiple"),
    "dirname": re.compile(r"-z"),
    "realpath": re.compile(r"-[emszLP]+"),
    "readlink": re.compile(r"-[fenmqsvz]+"),
    "cd": re.compile(r"-[LP]"),
    # "printf", "true", "sleep" carry no safe listing option: any option is unrecognized.
}
RG_OPTION = re.compile(
    r"-[nilcvwxHFoqsLuUSN]+|-[ABCm]\d*|-[gtT]|--(?:hidden|no-ignore|files|count|json|no-heading|"
    r"line-number|fixed-strings|ignore-case|word-regexp|files-with-matches|multiline|"
    r"color=never|glob=.+|type=\w+|max-count=\d+|max-depth=\d+|sort=\w+)")
FIND_OPTION = frozenset({"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth",
                         "-newer", "-mtime", "-mmin", "-size", "-empty", "-print", "-o", "-a",
                         "-not", "-perm"})
SED_PRINT = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p")
GIT_READ = frozenset({"rev-parse", "merge-base"})
# tasks' own global options (checked with `tasks --help`), skipped before the verb.
TASKS_GLOBAL_FLAGS = frozenset({"--json", "--pretty"})
TASKS_GLOBAL_VALUED = frozenset({"-C", "--color"})
TASKS_READ = frozenset({"show", "list", "ready", "prime", "check", "next", "tree", "tags",
                        "projects", "sample", "quiet", "root"})
# read verbs' own options, the union of what `tasks <verb> --help` lists for all of them
# (none write a file or run code: filters, formatting and project selection only).
TASKS_READ_FLAGS = frozenset({"--json", "--pretty", "--all", "--reverse", "--closed",
                              "--parallel", "--paths", "--parked", "--periodic", "--deferred",
                              "--all-projects"})
TASKS_READ_VALUED = frozenset({"-C", "--color", "--project", "--status", "--tag", "--owner",
                               "--sort", "--source", "--parent", "--size", "-n", "--limit",
                               "--max-complexity", "--older-than", "--seed"})
TASKS_WRITE = frozenset({"note", "start", "park", "done", "edit", "add", "drop", "dep",
                         "shelve", "unshelve"})
# `tasks edit` with none of these present opens $EDITOR instead of writing a named field.
TASKS_EDIT_NON_FIELD = frozenset({"-C", "--json", "--pretty", "--color", "-h", "--help"})
MKDIR_OPTION = frozenset({"-p", "--parents", "-v"})
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=.*")
# leading assignments that cannot turn a following recognized command into a writer.
ALLOWED_ASSIGNMENT = re.compile(r"TASKS_\w*|LC_\w*|LANG|TZ|NO_COLOR|TERM|COLUMNS")
SEPARATORS = frozenset({"|", "||", "&&", ";", "&"})
PUNCTUATION = frozenset(";&|<>()")
UNQUOTED_FORBIDDEN = frozenset({"\\", "$", "`", "{", "}"})   # unquoted expansion, unescaped
DOUBLE_QUOTED_FORBIDDEN = frozenset({"\\", "$", "`"})        # not modeled inside "..."
WORD_SPLITTERS = frozenset({" ", "\t", "\n"})                # bash's own three, and no others
ASCII_DIGITS = re.compile(r"[0-9]+")                          # never a locale's other digits


def _uncleared():
    return {"cleared": False, "destinations": []}


def _bad_char(char):
    """Not bash's own word-splitters (space, tab, newline — handled separately) but
    another whitespace character (vertical tab, form feed, CR, a Unicode space, …) or a
    control character: bash neither splits on it nor treats it as ordinary text, so it's
    refused outside single quotes rather than guessed at."""
    if char in WORD_SPLITTERS:
        return False
    return char.isspace() or ord(char) < 0x20 or ord(char) == 0x7f


def _lex(command):
    """[(text, quoted)] — shell words and operators, comments stripped, exactly as the
    shell would read them; None when that can't be done safely:

    - a `#` that begins a word is a comment to the end of its line; stuck to a preceding
      character, it's literal (never split off, unlike shlex's own comment handling);
    - a `'...'` or `"..."` span is a word only when nothing else touches it in the same
      word — `'-'i` is two shell words concatenated, not one, and is refused rather than
      merged the way a naive quote-aware lexer (including shlex, non-POSIX) would;
    - a single-quoted span is always literal; a double-quoted span containing `\\`, `$`
      or a backtick is refused — this module models neither escaping nor expansion;
    - an unquoted `\\`, `$`, backtick, `{` or `}` is refused (unquoted globs stay allowed);
    - a whitespace or control character other than space, tab or newline is refused
      wherever bash wouldn't take it literally either — that's outside single quotes
      (see `_bad_char`);
    - an unterminated quote is refused.

    A `quoted` token is always a word, never an operator, whatever its text looks like
    (`'&&'` stays a literal argument). An unquoted token may be an operator (checked by
    `_split`) or a word — plain words never contain punctuation characters, since any
    punctuation character ends the word being read."""
    tokens = []
    word, quote_count, has_unquoted = None, 0, False
    index, length = 0, len(command)

    def _end_word():
        nonlocal word, quote_count, has_unquoted
        if word is None:
            return True
        if quote_count > 1 or (quote_count == 1 and has_unquoted):
            return False             # a quote glued to unquoted text, or two quoted spans
        tokens.append(("".join(word), quote_count == 1))
        word, quote_count, has_unquoted = None, 0, False
        return True

    while index < length:
        char = command[index]
        if char in WORD_SPLITTERS:
            if not _end_word():
                return None
            if char == "\n":
                tokens.append((";", False))    # a newline separates commands too
            index += 1
            continue
        if _bad_char(char):
            return None
        if char in PUNCTUATION:
            if not _end_word():
                return None
            start = index
            while index < length and command[index] in PUNCTUATION:
                index += 1
            tokens.append((command[start:index], False))
            continue
        if char == "#" and word is None:
            newline = command.find("\n", index)
            index = length if newline == -1 else newline
            continue
        if char in ("'", '"'):
            quote_char = char
            if word is None:
                word = []
            index += 1
            closed = False
            while index < length:
                inner = command[index]
                if inner == quote_char:
                    closed = True
                    index += 1
                    break
                if quote_char == '"' and (inner in DOUBLE_QUOTED_FORBIDDEN or _bad_char(inner)):
                    return None
                word.append(inner)
                index += 1
            if not closed:
                return None            # unterminated quote
            quote_count += 1
            continue
        if char in UNQUOTED_FORBIDDEN:
            return None
        if word is None:
            word = []
        has_unquoted = True
        word.append(char)
        index += 1
    if not _end_word():
        return None
    return tokens


def _split(tokens):
    """(segments, separators); None when a redirection writes anywhere but /dev/null, or
    an operator the shell wouldn't accept there appears (`|&`, `&&(`, `<(`, …). `tokens`
    is `_lex`'s [(text, quoted)] list."""
    segments, separators, current, index = [], [], [], 0
    while index < len(tokens):
        text, quoted = tokens[index]
        if quoted:
            current.append(text)
            index += 1
            continue
        if text in SEPARATORS:
            segments.append(current)
            separators.append(text)
            current = []
        elif text == "<":
            target = tokens[index + 1] if index + 1 < len(tokens) else None
            target_text, target_quoted = target if target else (None, False)
            if target is None or (not target_quoted and (target_text in SEPARATORS
                    or all(c in PUNCTUATION for c in target_text))):
                return None
            index += 2
            continue
        elif text in (">", ">&"):
            target = tokens[index + 1] if index + 1 < len(tokens) else None
            target_text = target[0] if target else None
            if not (text == ">&" and target_text is not None
                    and ASCII_DIGITS.fullmatch(target_text)) \
                    and target_text != "/dev/null":
                return None
            if current and ASCII_DIGITS.fullmatch(current[-1]):
                current.pop()          # the `2` of `2>/dev/null` is a descriptor, not an argument
            index += 2
            continue
        elif text and all(c in PUNCTUATION for c in text):
            return None                # an operator form the shell wouldn't accept here
        else:
            current.append(text)
        index += 1
    segments.append(current)
    return [segment for segment in segments if segment], separators


def _segments(tokens):
    split = _split(tokens)
    return None if split is None else split[0]


def _words(words):
    """Drop leading assignments whose variable is on the allowlist (TASKS_*, LC_*, LANG,
    TZ, NO_COLOR, TERM, COLUMNS) and that precede a recognized command; None for an
    assignment to any other variable, or for a segment that is assignments alone."""
    rest = list(words)
    while rest:
        match = ASSIGNMENT.fullmatch(rest[0])
        if match is None:
            break
        if not ALLOWED_ASSIGNMENT.fullmatch(match.group(1)):
            return None
        rest = rest[1:]
    if not rest:
        return None
    if len(rest) != len(words) and rest[0] not in READ_COMMANDS and rest[0] != "tasks":
        return None
    return rest


def _read_words(words):
    """A segment's words with leading assignments removed, whatever they assign or
    precede: chain() reports what a command's own words are at executed
    positions, never a clearance judgement — that's `_words`, for
    `_segment` alone. An assignment-only segment reads as empty and is dropped."""
    rest = list(words)
    while rest and ASSIGNMENT.fullmatch(rest[0]):
        rest = rest[1:]
    return rest


def chain(command):
    tokens = _lex(command)
    if tokens is None:
        return None
    split = _split(tokens)
    if split is None:
        return None
    segments = [_read_words(words) for words in split[0]]
    return {"segments": [w for w in segments if w], "all_and": all(s == "&&" for s in split[1])}


def _options(args):
    return [arg for arg in args if arg.startswith("-") and arg not in ("-", "--")]


def _read_ok(name, args):
    options = _options(args)
    pattern = COMMAND_OPTIONS.get(name)
    if pattern is None:
        return not options
    return all(pattern.fullmatch(option) for option in options)


def _git(args):
    """Only forms that run no repository-configured code."""
    while args and args[0] in ("-C", "--no-pager"):
        args = args[2:] if args[0] == "-C" else args[1:]
    verb, rest = (args[0], args[1:]) if args else (None, [])
    if verb in GIT_READ:
        return True, []
    if verb == "branch":
        return rest == ["--list"], []
    if verb == "worktree":
        return rest in (["list"], ["list", "--porcelain"]), []
    return False, []


def _scan_options(args, flags, valued):
    """True when every option in args is on flags/valued, treating a non-option token as
    a positional (an id, a body, a filter value already consumed by a valued option).
    False for an unlisted option, or a valued option with nothing following it."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in valued:
            if index + 1 >= len(args):
                return False
            index += 2
        elif arg in flags or not arg.startswith("-"):
            index += 1
        else:
            return False
    return True


def tasks_verb(args):
    """(verb, rest) after tasks' own global options (-C <dir>, --color <when>, --json,
    --pretty); (None, []) when what follows them isn't a bare verb — an unrecognized
    global option is never treated as if it were one, or skipped over to find one.
    Shared with obs.evidence.calls.lifecycle(), which needs the same verb position but
    never classifies a command's clearance."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in TASKS_GLOBAL_VALUED:
            if index + 1 >= len(args):
                return None, []
            index += 2
        elif arg in TASKS_GLOBAL_FLAGS:
            index += 1
        else:
            break
    rest = args[index:]
    if not rest or rest[0].startswith("-"):
        return None, []
    return rest[0], rest[1:]


def _tasks(args):
    verb, rest = tasks_verb(args)
    if verb in TASKS_READ:
        return _scan_options(rest, TASKS_READ_FLAGS, TASKS_READ_VALUED), []
    if verb in TASKS_WRITE:
        if verb == "edit":
            fields = [arg for arg in rest
                      if arg.startswith("-") and arg not in TASKS_EDIT_NON_FIELD]
            return bool(fields), ["tasks"]
        return True, ["tasks"]
    return False, []


def _segment(words):
    """(cleared, destinations) for one simple command."""
    words = _words(words)
    if words is None:
        return False, []
    if not words:
        return True, []
    name, args = words[0], words[1:]
    if name in READ_COMMANDS:
        return _read_ok(name, args), []
    if name == "rg":
        return all(RG_OPTION.fullmatch(option) for option in _options(args)), []
    if name == "find":
        return all(option in FIND_OPTION for option in _options(args)), []
    if name == "sed":
        rest = [arg for arg in args if not arg.startswith("-")]
        return (_options(args) == ["-n"] and bool(rest)
                and SED_PRINT.fullmatch(rest[0]) is not None), []
    if name == "mkdir":
        paths = [arg for arg in args if not arg.startswith("-")]
        return (bool(paths) and all(option in MKDIR_OPTION for option in _options(args)),
                [f"mkdir:{path}" for path in paths])
    if name == "tasks":
        return _tasks(args)
    if name == "git":
        return _git(args)
    return False, []


def clearance(command: str | None) -> dict:
    if command is None:
        return _uncleared()
    tokens = _lex(command)
    if tokens is None:
        return _uncleared()
    segments = _segments(tokens)
    if segments is None:
        return _uncleared()
    destinations = set()
    for words in segments:
        cleared, found = _segment(words)
        if not cleared:
            return _uncleared()
        destinations.update(found)
    return {"cleared": True, "destinations": sorted(destinations)}
