"""Classify a shell command as a wait or a run from its text alone.

A command is a wait when it has at least one waiting piece and no piece that does work:
`sleep 30; just bench` is a run, `until [ -s f ]; do sleep 15; done; cat f` a wait.
"""

import os
import re
import shlex

WAIT = frozenset({"sleep", "wait"})
CONTROL = frozenset({"exit", "break", "continue", "true", "false", "[", "[[", "test"})
READS = frozenset({"cd", "set", "export", "echo", "printf", "date", "cat", "head", "tail",
                   "ls", "grep", "wc", "cut", "awk", "ps", "pgrep", "stat", "uptime", "free",
                   "nvidia-smi"})
# Words that introduce the command after them rather than being one.
PREFIXES = frozenset({"do", "done", "then", "else", "elif", "fi", "if", "until", "while",
                      "!", "{", "}", "(", ")"})
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
FOLLOW = frozenset({"-f", "-F", "--follow"})


def _substitution_end(command: str, start: int) -> int | None:
    """The index just past the `)` closing the `$(` at start, quotes inside respected;
    None when it is not closed."""
    depth, j, quote = 1, start + 2, None
    while j < len(command):
        ch = command[j]
        if quote:
            if ch == "\\" and quote == '"':
                j += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _split(command: str) -> tuple[list[str], list[str], bool]:
    """Top-level pieces, the bodies of `$(…)` substitutions (unquoted or inside double
    quotes), and whether the command uses syntax this does not parse."""
    pieces, subs, buf = [], [], []
    i, quote = 0, None
    while i < len(command):
        ch = command[i]
        if quote != "'" and command.startswith("$((", i):
            end = command.find("))", i + 3)
            if end < 0 or "$(" in command[i + 3:end] or "`" in command[i + 3:end]:
                return pieces, subs, True
            buf.append("_")
            i = end + 2
            continue
        if quote != "'" and command.startswith("$(", i):
            end = _substitution_end(command, i)
            if end is None:
                return pieces, subs, True
            subs.append(command[i + 2:end - 1])
            buf.append("_")
            i = end
            continue
        if ch == "`" and quote != "'":
            return pieces, subs, True
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i + 1])
                i += 1
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if command.startswith(("<<", "<(", ">("), i):
            return pieces, subs, True
        if command.startswith(("&&", "||"), i):
            pieces.append("".join(buf))
            buf = []
            i += 2
            continue
        redirect = ch == "&" and ((i > 0 and command[i - 1] == ">")
                                  or command[i + 1:i + 2] == ">")
        if ch in "\n;|" or (ch == "&" and not redirect):
            pieces.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    pieces.append("".join(buf))
    return pieces, subs, quote is not None


def _words(piece: str) -> list[str]:
    try:
        words = shlex.split(piece, posix=True)
    except ValueError:
        words = piece.split()
    while words and (words[0] in PREFIXES or ASSIGNMENT.match(words[0])):
        words = words[1:]
    return words


def _is_follow(word: str) -> bool:
    """`-f`, `-F`, `--follow[=…]`, or a combined short-flag word (`-fn50`, `-Fn 20`)."""
    if word in FOLLOW or word.startswith("--follow="):
        return True
    return (word.startswith("-") and not word.startswith("--") and len(word) > 1
            and ("f" in word[1:] or "F" in word[1:]))


def _kind(piece: str) -> str:
    words = _words(piece)
    if not words:
        return "control"
    name = os.path.basename(words[0])
    if name in WAIT:
        return "wait"
    if name == "tail" and any(_is_follow(word) for word in words):
        return "wait"
    if name in CONTROL:
        return "control"
    if name in READS:
        return "read"
    return "work"


def shell_kind(command: str) -> str:
    """`wait` when the command only waits, `read` when it only reads status, else `work`."""
    saw_wait = False
    stack = [command]
    while stack:
        pieces, subs, opaque = _split(stack.pop())
        if opaque:
            return "work"
        stack.extend(subs)
        for piece in pieces:
            kind = _kind(piece)
            if kind == "work":
                return "work"
            saw_wait = saw_wait or kind == "wait"
    return "wait" if saw_wait else "read"


def shell_role(command: str) -> str:
    """`wait` when the command only waits, else `run`."""
    return "wait" if shell_kind(command) == "wait" else "run"
