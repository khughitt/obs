"""Failure labels from decoded facts: text is read when it arrives and only scalars stay."""
import re

from obs.evidence import failures

EXIT_HEADER = re.compile(r"Exit code[: ] ?(-?\d+)")
# What the harness writes in place of a Bash result it refused to run, by its first line.
REFUSALS = tuple((mode, re.compile(pattern, re.I)) for mode, pattern in (
    ("worktree_isolation_guard", r".*This session is isolated in the worktree"),
    ("hook_refusal", r"(?:Error: )?(?:PreToolUse|hook).*refus"),
    ("sleep_guard", r"(?:Error: )?sleep .*blocked.*harness"),
    ("permission_policy", r"(?:Error: )?(?:permission policy|Permission to use Bash).*denied"),
))


def call_facts(fact):
    """The scalars a call's result will be explained with; never its command or paths."""
    return failures.shell_facts(fact["command"]) if fact["kind"] == "shell" else {}


def _refusal(text):
    first = text.split("\n", 1)[0]
    return next((mode for mode, pattern in REFUSALS if pattern.match(first)), None)


def claude(call, result, failed):
    """A Claude call's label columns, once its result is known."""
    shell = call["kind"] == "shell"
    text, exit_code, refusal, empty = result["diagnostic"], None, None, result["empty"]
    if shell and failed and text is not None:
        header = EXIT_HEADER.fullmatch(text.strip())
        if header:
            # The whole body was the harness's header: the command itself printed nothing.
            exit_code, text, empty = int(header.group(1)), "", True
        elif result["harness_text"]:
            refusal = _refusal(text)
    facts = {**call["facts"], "empty_result": None if empty is None else int(empty)}
    return failures.call_fields(failed, failures.evidence(
        tool=call["tool"], shell=shell, text=text, exit_code=exit_code, facts=facts, refusal=refusal))


def unresolved(call):
    """Label columns of a call with no result yet: what its command already says."""
    return failures.call_fields(False, failures.evidence(
        tool=call["tool"], shell=call["kind"] == "shell", text=None, exit_code=None,
        facts=call["facts"], refusal=None))


def codex_call(fact):
    """What a Codex call keeps to explain its failure: scalars, and its commands' labels."""
    if fact["kind"] == "script":
        facts = _script_facts(operation_facts(fact))
    elif fact["kind"] == "shell":
        commands = fact["commands"]
        facts = failures.shell_facts(commands[0]["command"] if len(commands) == 1 else None)
    else:
        facts = {}
    return {"facts": facts, "commands": {},
            "candidate": _codex_evidence(fact["native_name"], None, None, facts, shell=fact["kind"] == "shell")}


def operation_facts(fact):
    """Each scripted operation's shell facts, by operation index; a poll names no command."""
    return [failures.shell_facts(op["command"]) if op["op"] == "launch" else {}
            for op in fact["operations"] or []]


def _script_facts(operations):
    commands = [facts for facts in operations if facts]
    if not commands:
        return {}
    counts = [facts["command_count"] for facts in commands]
    return {"first_binary": commands[0]["first_binary"], "last_binary": commands[-1]["last_binary"],
            "command_count": None if None in counts else sum(counts)}


def _codex_evidence(tool, text, exit_code, facts, *, shell, empty=None, refusal=None):
    row = failures.evidence(
        tool=tool, shell=shell, text=text, exit_code=exit_code,
        facts={**facts, "empty_result": None if empty is None else int(empty)}, refusal=refusal)
    if tool == "exec" and refusal is None and failures.KINDS[row["failure_mode"]] in ("guard", "user"):
        # A script's text can quote another harness's refusal; it is no evidence of one here.
        row.update(failure_mode="unclassified", failure_kind=None, failure_basis=None)
    return row


LABEL = ("failure_mode", "failure_kind", "failure_basis")


def _keep(candidate, previous):
    """Textless evidence recomputes what an exit implies, and keeps a cause text gave."""
    if previous is not None:
        if previous["failure_basis"] == "diagnostic" or (
                previous["failure_basis"] == "harness" and previous["failure_kind"] is not None):
            candidate.update({name: previous[name] for name in LABEL})
        if candidate["empty_result"] is None:
            candidate["empty_result"] = previous["empty_result"]
    return candidate


def _supply(candidate, own):
    """What a fact says with its own text outranks what was inferred before it."""
    candidate.update({name: value for name, value in own.items() if value is not None and name not in LABEL})
    if own["failure_mode"] != "unclassified":
        candidate.update({name: own[name] for name in LABEL})
    return candidate


def codex_result(call, result):
    """Read a call's own result text into its candidate."""
    tool, previous, text = call["row"]["tool"], call["candidate"], result["diagnostic"]
    candidate = _codex_evidence(tool, text, previous["exit_code"], call["facts"],
                                shell=call["kind"] == "shell", empty=result["empty"],
                                refusal="input_validation" if result["harness_text"] else None)
    call["candidate"] = _keep(candidate, previous) if text is None else candidate
    if text is not None and candidate["empty_result"] is None:
        candidate["empty_result"] = previous["empty_result"]


def codex_update(call, update):
    """Read the text of a late event that failed the call by name."""
    if update["diagnostic"] is not None:
        _supply(call["candidate"], _codex_evidence(call["row"]["tool"], update["diagnostic"], None, {},
                                                 shell=call["kind"] == "shell"))


def codex_command(fact, facts, previous):
    """A command's candidate: its exit, its command's facts and the text its record carries."""
    candidate = _keep(_codex_evidence("exec_command", None, fact["exit_code"], facts, shell=True), previous)
    if fact["diagnostic"] is not None or fact["empty"] is not None:
        _supply(candidate, _codex_evidence("exec_command", fact["diagnostic"], fact["exit_code"], facts,
                                           shell=True, empty=fact["empty"]))
    if previous is not None:
        for name in ("first_binary", "last_binary", "command_count"):
            if candidate[name] is None:
                candidate[name] = previous[name]
    return candidate


def codex_row(call):
    """A call row's label columns: a script's own failure, else its failed commands' labels."""
    candidate, commands = dict(call["candidate"]), list(call["commands"].values())
    if call["row"]["tool"] == "exec" and commands:
        failed = [value for value in commands if value["exit_code"] not in (None, 0)]
        if failed and candidate["failure_basis"] not in ("diagnostic", "harness"):
            candidate.update(failures.aggregate(failed))
        if len(commands) == 1:
            candidate.update({name: commands[0][name] for name in
                              ("exit_code", "first_binary", "last_binary", "command_count", "empty_result")
                              if commands[0][name] is not None})
        else:
            candidate["exit_code"] = None
    return failures.call_fields(call["row"]["is_error"], candidate)
