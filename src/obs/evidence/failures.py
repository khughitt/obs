"""Scalar explanations of recorded failures; input and output stay transient."""

import json
import os
import re

from obs.evidence import shell_clear


VERSION = "failure-v7"
CALL_COLUMNS = ("failure_mode", "failure_kind", "failure_basis", "exit_code",
                "first_binary", "last_binary", "command_count", "empty_result")
INTEGERS = frozenset({"exit_code", "command_count", "empty_result"})
COMMAND_COLUMNS = tuple(k for k in CALL_COLUMNS if k != "exit_code")
BINARIES = frozenset({
    "rg", "grep", "find", "git", "tasks", "just", "python", "python3", "node", "npm",
    "npx", "uv", "cargo", "pytest", "ruff", "bun", "make", "cat", "sed", "awk", "ls",
    "head", "tail", "wc", "jq", "pwd", "echo", "printf", "true", "false", "test", "[",
    "diff", "cut", "tr", "sort", "uniq", "xargs", "sleep", "pkill", "kill", "mkdir",
    "rm", "cp", "mv", "touch", "chmod", "which", "stat", "date", "basename",
    "dirname", "realpath", "readlink", "bash", "sh", "zsh", "curl", "wget", "ssh",
})
KINDS = {
    **dict.fromkeys(("zsh_equals_expansion", "zsh_unmatched_glob", "shell_syntax",
                    "cd_failed", "cli_usage", "read_offset_as_range", "json_unparseable_input",
                    "input_validation", "unknown_tool", "unknown_skill", "too_large_tokens",
                    "too_large_bytes", "is_directory",
                    "old_string_not_found", "not_unique", "noop_edit",
                    "structured_output_schema", "patch_context_mismatch", "malformed_patch"), "agent"),
    **dict.fromkeys(("test_gate_build_failed", "commit_gate_failed", "search_no_match",
                    "predicate_false", "diff_found"), "expected"),
    **dict.fromkeys(("cwd_deleted", "permission_policy", "permission_denied", "network_error",
                    "timeout", "search_timeout", "mcp_upstream_5xx_or_timeout", "remote_server_error"), "environment"),
    **dict.fromkeys(("sleep_guard", "worktree_isolation_guard", "hook_refusal",
                    "not_read_yet",
                    "deferred_schema_not_loaded", "refuse_symlink_write",
                    "subagent_report_file_blocked", "subagent_concurrency_limit"), "guard"),
    **dict.fromkeys(("user_rejected", "user_asked_to_clarify"), "user"),
    **dict.fromkeys(("path_not_found", "tasks_refusal", "modified_since_read", "git_refusal",
                    "command_not_found", "interrupted", "signal_terminated", "multiple",
                    "unclassified", "python_exception", "node_exception", "javascript_error",
                    "remote_not_found", "remote_request_rejected", "remote_auth_failed", "evaluator_runtime_error")),
}
REFUSALS = frozenset({
    "sleep_guard", "worktree_isolation_guard", "hook_refusal", "permission_policy",
    "user_rejected", "user_asked_to_clarify", "input_validation", "unknown_tool", "unknown_skill",
    "deferred_schema_not_loaded", "refuse_symlink_write", "subagent_report_file_blocked",
    "subagent_concurrency_limit", "interrupted",
})
TASK_AGENT = frozenset({"invalid_id", "invalid_args", "unknown_option", "doc_not_found",
                       "unknown_task", "not_found", "invalid_field", "invalid_priority",
                       "invalid_status", "invalid_value", "unknown_tag", "unknown_need"})
TASK_GUARD = frozenset({"claimed", "need_held", "stale_copy", "halt", "paused_lane",
                       "not_owner", "ownership", "worktree_isolation", "blocked",
                       "gate_refused", "retired_project"})
NON_SHELL = tuple((mode, re.compile(pattern, re.I)) for mode, pattern in (
    ("read_offset_as_range", r'could not be parsed as JSON.*"offset":\s*\d+\s*,|offset.*expected.*number.*provided.*array'),
    ("json_unparseable_input", r"could not be parsed as JSON"),
    ("deferred_schema_not_loaded", r"schema was not sent to the API"),
    ("input_validation", r"InputValidationError|Input validation error|Invalid arguments for tool|unsupported.*head_limit|head_limit.*unsupported"),
    ("unknown_tool", r"No such tool available"),
    ("unknown_skill", r"Unknown skill:"),
    ("too_large_tokens", r"exceeds maximum allowed tokens"),
    ("too_large_bytes", r"exceeds maximum allowed size"),
    ("is_directory", r"\bEISDIR\b"),
    ("not_read_yet", r"has not been read yet"),
    ("modified_since_read", r"modified since read"),
    ("old_string_not_found", r"String to replace not found"),
    ("not_unique", r"Found \d+ matches of the string to replace"),
    ("noop_edit", r"No changes to make"),
    ("refuse_symlink_write", r"it is a symbolic link"),
    ("subagent_report_file_blocked", r"Subagents should return findings as text"),
    ("worktree_isolation_guard", r"This session is isolated in the worktree"),
    ("user_asked_to_clarify", r"The user doesn't want to proceed.*wants to clarify"),
    ("user_rejected", r"The user doesn't want to proceed"),
    ("search_timeout", r"search timed out"),
    ("structured_output_schema", r"Output does not match required schema"),
    ("subagent_concurrency_limit", r"Concurrent subagent limit reached"),
    ("mcp_upstream_5xx_or_timeout", r"Bad gateway|\bHTTP(?:/\d(?:\.\d)?)?\s+50[234]\b|upstream.*timed out"),
    ("path_not_found", r"Directory does not exist|Path does not exist|File does not exist"),
    ("patch_context_mismatch", r"Failed to find expected lines|patch context.*(?:mismatch|not found)"),
    ("malformed_patch", r"Invalid patch|malformed patch"),
    ("javascript_error", r"Script error:\s*(?:\w*Error:|Error:)"),
))
SHELL = tuple((mode, re.compile(pattern, re.I)) for mode, pattern in (
    ("cwd_deleted", r"getcwd:|working directory.*(?:deleted|does not exist)|cwd.*(?:deleted|not found)"),
    ("zsh_equals_expansion", r"(?:\(eval\)|zsh):.*=\S*\s+not found"),
    ("zsh_unmatched_glob", r"(?:\(eval\)|zsh):.*no matches found:"),
    ("shell_syntax", r"(?:bash|zsh|sh|\(eval\)):.*(?:syntax error|parse error|unexpected token)"),
    ("cd_failed", r"(?:\(eval\):cd:|(?:bash|zsh|sh):.*cd:).*"),
    ("path_not_found", r"No such file or directory|cannot (?:open|stat).*not found"),
    ("commit_gate_failed", r"pre-commit.*(?:gate|hook).*(?:failed|refused)|commit.*refused.*gate"),
    ("cli_usage", r"unrecognized (?:option|arguments)|unknown option|invalid (?:option|argument)|^\s*usage:"),
    ("command_not_found", r"command not found|not recognized as.*command"),
    ("permission_denied", r"permission denied|access denied|sandbox.*(?:denied|refused)"),
    ("network_error", r"could not resolve host|connection (?:refused|reset)|network is unreachable"),
    ("timeout", r"timed out|timeout expired"),
    ("git_refusal", r"^fatal:|^error:.*(?:git|pathspec|revision|merge|branch)"),
))
SETUP = frozenset({"cd", "set", "export"})
WRAPPERS = frozenset({"env", "command", "timeout", "nice", "time"})
TEST_TOOLS = frozenset({"pytest", "make"})
TEST_TARGET = re.compile(r"(?:test(?:[-_:].*)?|gate|check|build)(?::.*)?$")
DURATION = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)[smhd]?$")
LINE_END = 1_000
EMPTY_TEXT = frozenset({"", "(Bash completed with no output)", "No matches found", "No files found"})
REMOTE_PREFIX = re.compile(r"(?:remote(?: service| response)?[: ]|service response:|api response:|HTTP/\d(?:\.\d)?\s)", re.I)
ILLUSTRATION_PREFIX = re.compile(r"(?:example|log|documentation|quoted)(?:[: ]|$)", re.I)


def _executable(words):
    """Unwrap completely understood literal forms, never shell expansion."""
    words = list(words)
    while words and os.path.basename(words[0]) in WRAPPERS:
        wrapper = os.path.basename(words.pop(0))
        if wrapper == "env":
            while words:
                first = words[0]
                if first == "--":
                    words.pop(0)
                    break
                if shell_clear.ASSIGNMENT.fullmatch(first) or first in {"-i", "--ignore-environment"}:
                    words.pop(0)
                elif first in {"-u", "--unset", "-C", "--chdir"} and len(words) > 1:
                    del words[:2]
                elif first.startswith(("--unset=", "--chdir=")):
                    words.pop(0)
                elif first.startswith("-"):
                    return None
                else:
                    break
        elif wrapper == "command":
            if words and words[0] == "--":
                words.pop(0)
            if words and words[0].startswith("-"):
                return None
        elif wrapper == "timeout":
            while words and words[0].startswith("-"):
                if words[0] in {"--foreground", "--preserve-status", "--verbose"}:
                    words.pop(0)
                elif words[0] in {"-s", "--signal", "-k", "--kill-after"} and len(words) > 1:
                    del words[:2]
                elif words[0].startswith(("--signal=", "--kill-after=")):
                    words.pop(0)
                else:
                    return None
            if not words or not DURATION.fullmatch(words.pop(0)):
                return None
        elif wrapper == "nice":
            if words and words[0] == "-n" and len(words) > 1 and re.fullmatch(r"-?\d+", words[1]):
                del words[:2]
            elif words and re.fullmatch(r"-\d+", words[0]):
                words.pop(0)
            elif words and words[0].startswith("-"):
                return None
        elif wrapper == "time":
            if words and words[0] == "-p":
                words.pop(0)
            elif words and words[0].startswith("-"):
                return None
    return words or None


def _test_runner(words):
    name, args = os.path.basename(words[0]), words[1:]
    if name in TEST_TOOLS:
        return True
    if name in {"python", "python3"}:
        return len(args) > 1 and args[0] == "-m" and args[1] in {"unittest", "pytest"}
    if name == "ruff":
        return bool(args) and args[0] == "check"
    if name == "just":
        return bool(args) and TEST_TARGET.fullmatch(args[0]) is not None
    if name == "cargo":
        return bool(args) and args[0] in {"test", "check", "build"}
    if name in {"npm", "bun"}:
        return (bool(args) and args[0] in {"test", "build"}
                or len(args) > 1 and args[0] == "run" and TEST_TARGET.fullmatch(args[1]) is not None)
    if name == "npx":
        return bool(args) and args[0] in {"pytest", "jest", "vitest", "tsc"}
    if name == "uv":
        return len(args) > 1 and args[0] == "run" and args[1] == "pytest"
    if name == "node":
        return bool(args) and args[0] == "--test"
    return False


def shell_facts(command):
    parsed = shell_clear.chain(command) if command is not None else None
    facts = dict.fromkeys(("first_binary", "last_binary", "command_count"))
    if parsed is None:
        return facts
    executables = []
    for words in parsed["segments"]:
        if words[0] in SETUP:
            continue
        executable = _executable(words)
        if executable is None:
            return facts
        executables.append(executable)
    facts["command_count"] = len(parsed["segments"])
    if executables:
        names = [os.path.basename(words[0]) for words in executables]
        facts["first_binary"] = names[0] if names[0] in BINARIES else "other"
        facts["last_binary"] = names[-1] if names[-1] in BINARIES else "other"
        last = executables[-1]
        tokens = shell_clear._lex(command.strip())
        segments, separators = shell_clear._split(tokens)
        facts["sole_executable"] = (len(executables) == len(segments) == 1
            and (not separators or separators == [";"] and tokens[-1] == (";", False)))
        facts["test_runner"] = _test_runner(last)
        facts["predicate"] = (names[-1] in {"test", "["} and len(last) > 1
                              and (names[-1] != "[" or last[-1] == "]"))
        facts["diff"] = names[-1] == "diff" and all(
            not word.startswith("-") or word in {"-q", "-u", "-r", "--brief", "--recursive"}
            for word in last[1:])
        facts["inline_script"] = (names[-1] in {"python", "python3"} and "-c" in last[1:]
                                  or names[-1] == "node" and any(word in {"-e", "--eval"} for word in last[1:]))
        facts["numeric_index_expression"] = (names[-1] == "jq" and len(last) > 1
            and re.fullmatch(r"\.\[\s*\d+\s*\]", last[1]) is not None
            and all(not word.startswith("-") for word in last[2:]))
        facts["literal_zero_divisor"] = (names[-1] in {"python", "python3"}
            and len(last) == 3 and last[1] == "-c"
            and re.fullmatch(r"\s*[0-9]+\s*(?:/|//|%)\s*0\s*", last[2]) is not None)
    return facts


def _task_kind(text):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None, False
    error = value.get("error") if isinstance(value, dict) else None
    if not isinstance(error, dict):
        return None, False
    code = error.get("kind")
    if not isinstance(code, str):
        return None, True
    return ("agent" if code in TASK_AGENT else "guard" if code in TASK_GUARD else None), True


def _illustration(text):
    text = text.lstrip()
    return text.startswith(("'", '"')) or ILLUSTRATION_PREFIX.match(text) is not None


def _causal_diagnostic_text(text):
    text = re.sub(r'''(?<!\w)(?:"[^"]*"|'[^']*'|["'][^"']*$)''', "", text)
    illustration = re.search(r"(?:^\s*|[:;(\[]\s*|[—–]\s+)"
        r"(?:(?:example|quoted)(?:[: ]|$)|(?:log|documentation)\s*:)", text, re.I | re.M)
    return text[:illustration.start()] if illustration else text


def _remote_diagnostic(line, tool=None):
    line = line.strip()
    prefix = REMOTE_PREFIX.match(line)
    if prefix is None:
        return None
    body = line[prefix.end():].lstrip()
    if _illustration(body):
        return None
    line = _causal_diagnostic_text(line)
    server = re.search(r"internal server error|server-side (?:error|failure)|\bHTTP(?:/\d(?:\.\d)?)?\s+5\d\d\b", line, re.I)
    if re.search(r"(?:connection (?:refused|reset)|could not resolve|network is unreachable)", line, re.I):
        return "network_error", "environment"
    mcp = isinstance(tool, str) and tool.lower().startswith(("mcp", "tools.mcp", "functions.mcp"))
    if mcp and re.search(r"\bHTTP(?:/\d(?:\.\d)?)?\s+50[234]\b|upstream.*timed out|bad gateway", line, re.I):
        return "mcp_upstream_5xx_or_timeout", "environment"
    if re.search(r"(?:authenticated principal|authenticated user|authenticated identity).*(?:denied|refused|forbidden)", line, re.I):
        kind = "environment" if re.search(r"required grant for (?:the )?intended (?:operation|resource) is unavailable", line, re.I) else None
        return "permission_denied", kind
    if re.search(r"(?:authentication failed|credentials? (?:missing|invalid|expired|unusable|unavailable)|(?:missing|invalid|expired|unusable|unavailable|malformed) (?:agent-supplied |configured )?credentials?)", line, re.I):
        kind = ("environment" if re.search(r"configured credentials? (?:expired|unavailable|missing)", line, re.I)
                else "agent" if re.search(r"malformed agent-supplied credentials?", line, re.I) else None)
        return "remote_auth_failed", kind
    if re.search(r"(?:resource|entity|object|repository|remote target).*\b(?:not found|does not exist)|\bNotFound\b", line, re.I):
        kind = "agent" if re.search(r"agent supplied (?:an? )?(?:invalid|wrong) (?:resource|entity|object|repository|target) identifier", line, re.I) else None
        return "remote_not_found", kind
    if server is not None:
        return "remote_server_error", "environment"
    if re.search(r"validation failed|precondition failed|(?:invalid|malformed) (?:agent-supplied )?request\b", line, re.I):
        if re.search(r"authentication|credentials?|server error|\b5\d\d\b", line, re.I):
            return None
        kind = "agent" if re.search(r"invalid agent-supplied request", line, re.I) else None
        return "remote_request_rejected", kind
    if re.search(r"(?:timed out|timeout expired)", line, re.I):
        return "timeout", "environment"
    return None


def _evaluator_diagnostic(line, facts):
    if facts.get("last_binary") == "jq" and re.match(r"\s*jq:\s*error(?:\s|\(|:)", line):
        if re.search(r"Cannot (?:index|iterate)|(?:type|runtime) error|is not (?:a |an )?(?:array|object|string|number)", line, re.I):
            kind = "agent" if facts.get("numeric_index_expression") and re.search(r"Cannot index (?:object|string) with number", line) else None
            return "evaluator_runtime_error", kind
    if re.match(r"\s*Embedded (?:expression |filter )?evaluator:.*(?:runtime|type) error", line, re.I):
        return "evaluator_runtime_error", None
    return None


def _terminal_cause(exception, message):
    if _illustration(message):
        return None
    message = _causal_diagnostic_text(message)
    os_error = exception in {"OSError", "IOError", "PermissionError", "FileNotFoundError", "ConnectionError",
        "ConnectionRefusedError", "ConnectionResetError", "TimeoutError", "socket.gaierror", "Error"}
    if not os_error:
        return None
    if re.search(r"getcwd:|working directory.*deleted|cwd.*deleted", message, re.I):
        return "cwd_deleted", "environment"
    if (exception == "PermissionError" or re.search(r"\bEACCES\b|\bEPERM\b|\[Errno (?:1|13)\]", message)) and re.search(r"permission denied|operation not permitted", message, re.I):
        return "permission_denied", "environment"
    if (exception in {"ConnectionError", "ConnectionRefusedError", "ConnectionResetError", "socket.gaierror"}
            or re.search(r"\bE(?:CONNREFUSED|CONNRESET|NETUNREACH|HOSTUNREACH)\b|\[Errno (?:101|104|111|113)\]", message)) and re.search(
            r"connection (?:refused|reset)|network is unreachable|host is unreachable|name or service not known|could not resolve", message, re.I):
        return "network_error", "environment"
    if (exception == "TimeoutError" or re.search(r"\bETIMEDOUT\b|\[Errno 110\]", message)) and re.search(r"timed out|timeout expired", message, re.I):
        return "timeout", "environment"
    if (exception == "FileNotFoundError" or re.search(r"\bENOENT\b|\[Errno 2\]", message)) and re.search(r"no such file or directory|file does not exist", message, re.I):
        return "path_not_found", None
    return None


def _ends(line):
    """A long line's two ends, on separate lines: the rules' wildcards are quadratic."""
    return line if len(line) <= 2 * LINE_END else line[:LINE_END] + "\n" + line[-LINE_END:]


def _shell_diagnostic(line, facts):
    if facts.get("last_binary") == "tasks":
        kind, matched = _task_kind(line)
        if matched:
            return "tasks_refusal", kind
    line = _ends(line)
    if facts.get("test_runner") and re.search(
            r"^\s*(?:FAILED\b|=+.*\b\d+ failed\b|error: (?:test failed|could not compile))", line, re.I):
        return "test_gate_build_failed", "expected"
    terminal = re.match(r"\s*([\w.]*(?:Error|Exception)|Error|Exception|socket\.gaierror):\s*(.*)", line)
    if terminal:
        exception, message = terminal.groups()
        remote = _remote_diagnostic(message)
        if remote is not None:
            return remote
        specific = _terminal_cause(exception, message)
        if specific is not None:
            return specific
        if facts.get("test_runner"):
            return "test_gate_build_failed", "expected"
        if facts.get("last_binary") in {"python", "python3", "node"} and facts.get("inline_script"):
            kind = "agent" if (exception == "ZeroDivisionError" and facts.get("literal_zero_divisor")
                and not _illustration(message) and re.search(r"(?:division|modulo).*by zero", message, re.I)) else None
            return ("node_exception" if facts["last_binary"] == "node" else "python_exception"), kind
        return None
    remote = _remote_diagnostic(line)
    if remote is not None:
        return remote
    if REMOTE_PREFIX.match(line.strip()):
        return None
    evaluator = _evaluator_diagnostic(line, facts)
    if evaluator is not None:
        return evaluator
    if (re.search(r"Traceback \(most recent call last\)|^\w*(?:Error|Exception):", line)
            and facts.get("last_binary") in {"python", "python3", "node"}):
        if facts.get("test_runner"):
            return "test_gate_build_failed", "expected"
        if facts.get("inline_script"):
            return ("node_exception" if facts["last_binary"] == "node" else "python_exception"), None
    for mode, pattern in SHELL:
        if not pattern.search(line):
            continue
        kind = KINDS[mode]
        if mode == "command_not_found":
            kind = "environment"
        elif mode == "git_refusal":
            if re.search(r"not a git repository|pathspec|bad revision|ambiguous argument|not a valid|merge conflict|unmerged|nothing to commit", line, re.I):
                kind = "agent"
            elif re.search(r"already checked out|isolation|policy refused|owned by", line, re.I):
                kind = "guard"
            elif re.search(r"unable to access|permission|network", line, re.I):
                kind = "environment"
        return mode, kind
    return None


def _native_diagnostic(text, facts, tool):
    selected = text[:400]
    wrapper = re.match(r"(?:Script error:\s*)?(?:[\w.]*(?:Error|Exception)|Error|Exception):\s*(.*)", selected.lstrip(), re.I | re.S)
    payload = wrapper.group(1) if wrapper else selected
    prefix = REMOTE_PREFIX.match(payload.strip())
    illustration = _illustration(payload) or (prefix is not None and _illustration(payload.strip()[prefix.end():]))
    mcp_evidence = _causal_diagnostic_text(payload)
    remote = _remote_diagnostic(payload, tool)
    if remote is not None:
        return remote
    evaluator = _evaluator_diagnostic(selected, facts)
    if evaluator is not None:
        return evaluator
    for mode, pattern in NON_SHELL:
        if mode == "mcp_upstream_5xx_or_timeout" and not (
                isinstance(tool, str) and tool.lower().startswith(("mcp", "tools.mcp", "functions.mcp"))
                and not illustration):
            continue
        if not pattern.search(mcp_evidence if mode == "mcp_upstream_5xx_or_timeout" else selected):
            continue
        return mode, KINDS[mode]
    return None


def evidence(*, tool, shell, text, exit_code, facts, refusal):
    row = dict.fromkeys(CALL_COLUMNS)
    row.update({key: facts.get(key) for key in
                ("first_binary", "last_binary", "command_count")})
    row.update(exit_code=exit_code, failure_mode="unclassified")
    row["empty_result"] = facts.get("empty_result", None if text is None else int(text.strip() in EMPTY_TEXT))
    match = None
    basis = None
    if refusal is not None:
        if refusal not in REFUSALS:
            raise ValueError("unknown failure refusal")
        match = refusal, "user" if refusal == "interrupted" else KINDS[refusal]
        basis = "harness"
    elif text is not None:
        if shell:
            # The last line a rule recognises.
            match = next((found for line in reversed(text.splitlines())
                          if (found := _shell_diagnostic(line, facts)) is not None), None)
        else:
            match = _native_diagnostic(text, facts, tool)
        if match is not None:
            basis = "diagnostic"
    if match is None:
        if exit_code == 130:
            match, basis = ("interrupted", None), "harness"
        elif exit_code in {143, 144}:
            match, basis = ("signal_terminated", None), "harness"
        elif (exit_code is not None and exit_code != 0
              and facts.get("test_runner") and facts.get("sole_executable")):
            match, basis = ("test_gate_build_failed", "expected"), "command_semantics"
        elif exit_code == 1 and facts.get("command_count") == 1:
            if facts.get("last_binary") in {"rg", "grep"}:
                match = "search_no_match", "expected"
            elif facts.get("predicate"):
                match = "predicate_false", "expected"
            elif facts.get("diff"):
                match = "diff_found", "expected"
            if match is not None:
                basis = "command_semantics"
    if match is not None:
        row.update(failure_mode=match[0], failure_kind=match[1], failure_basis=basis)
    return row


def call_fields(error, candidate):
    row = {name: candidate.get(name) for name in CALL_COLUMNS}
    if not error:
        for name in ("failure_mode", "failure_kind", "failure_basis"):
            row[name] = None
    return row


def aggregate(candidates):
    if not candidates or any(row["failure_mode"] == "unclassified" for row in candidates):
        return {"failure_mode": "unclassified", "failure_kind": None, "failure_basis": None}
    modes = {row["failure_mode"] for row in candidates}
    kinds = {row["failure_kind"] for row in candidates}
    return {"failure_mode": next(iter(modes)) if len(modes) == 1 else "multiple",
            "failure_kind": next(iter(kinds)) if len(kinds) == 1 else None,
            "failure_basis": "aggregate"}


def command_fields(exit_code, candidate):
    row = call_fields(exit_code is not None and exit_code != 0, candidate)
    return {name: row[name] for name in COMMAND_COLUMNS}
