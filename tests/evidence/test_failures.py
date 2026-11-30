import json
import time
import unittest

from obs.evidence import failures as failure


class FailureTests(unittest.TestCase):
    def explain(self, command, code, text, **extra):
        args = dict(tool="exec_command", shell=True, text=text,
                    exit_code=code, facts=failure.shell_facts(command),
                    refusal=None)
        return failure.evidence(**(args | extra))

    def test_compound_runner_exit_does_not_identify_failed_step(self):
        for command in ("cd repo && just test", "echo setup; pytest", "pytest | cat",
                        "cat | pytest", "pytest || just test", "pytest &", "LANG=C; pytest",
                        "; pytest", "pytest &&"):
            with self.subTest(command=command):
                row = self.explain(command, 1, "")
                self.assertEqual((row["failure_mode"], row["failure_kind"]), ("unclassified", None))
        row = self.explain("cd repo && just test", 1, "FAILED test_example")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("test_gate_build_failed", "expected"))

    def test_sole_runner_exit_accepts_assignments_wrappers_and_literal_separators(self):
        for command in ("pytest", "  pytest  \n", "pytest;", "pytest ';'", "pytest '&&'",
                        "LANG=C pytest", "env LANG=C pytest", "uv run pytest"):
            with self.subTest(command=command):
                row = self.explain(command, 1, "")
                self.assertEqual((row["failure_mode"], row["failure_kind"]), ("test_gate_build_failed", "expected"))

    def test_qualified_terminal_causes_precede_generic_inline_exceptions(self):
        cases = [
            ("PermissionError: [Errno 13] Permission denied: '/protected/item'", "permission_denied", "environment"),
            ("ConnectionRefusedError: [Errno 111] Connection refused", "network_error", "environment"),
            ("TimeoutError: request timed out", "timeout", "environment"),
            ("FileNotFoundError: [Errno 2] No such file or directory: 'missing'", "path_not_found", None),
            ("OSError: getcwd: working directory was deleted", "cwd_deleted", "environment"),
            ("ValueError: example 'Permission denied'", "python_exception", None),
            ("ValueError: example 'Connection refused'", "python_exception", None),
            ("PermissionError:", "python_exception", None),
            ("OSError: 13", "python_exception", None),
            ("ModuleNotFoundError: No module named 'optional_dependency'", "python_exception", None),
            ("ImportError: cannot import name 'feature'", "python_exception", None),
            ("SyntaxError: invalid syntax", "python_exception", None),
        ]
        for terminal, mode, kind in cases:
            with self.subTest(terminal=terminal):
                row = self.explain("python3 -c 'open(\"item\")'", 1,
                    "Traceback (most recent call last):\n"+terminal)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))
                self.assertIsNone(failure.call_fields(False, row)["failure_mode"])
        row = self.explain("pytest -q", 1, "PermissionError: [Errno 13] Permission denied")
        self.assertEqual(row["failure_mode"], "permission_denied")
        row = self.explain("pytest -q", 1, "PermissionError: [Errno 13] Permission denied\n=== 1 failed in 0.2s ===")
        self.assertEqual(row["failure_mode"], "test_gate_build_failed")

    def test_generic_node_and_javascript_kinds_need_independent_evidence(self):
        row = self.explain("node -e 'run()'", 1, "TypeError: unavailable configuration")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("node_exception", None))
        row = self.explain("node -e 'open()'", 1, "Error: EACCES: permission denied, open 'item'")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("permission_denied", "environment"))
        row = self.explain(None, None, "Script error: TypeError: unavailable configuration", shell=False, tool="exec")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("javascript_error", None))

    def test_syntax_error_in_external_data_does_not_assert_agent_kind(self):
        cases = [
            ("python3 -c 'import ast; ast.parse(open(\"incoming.txt\").read())'",
             "SyntaxError: invalid syntax", "python_exception"),
            ("node -e 'JSON.parse(process.env.INPUT)'",
             "SyntaxError: Unexpected token x in JSON at position 0", "node_exception"),
        ]
        for command, diagnostic, mode in cases:
            with self.subTest(command=command):
                row = self.explain(command, 1, diagnostic)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, None))

    def test_direct_zero_divisor_supports_agent_kind_only_for_matching_cause(self):
        for expression in ("1/0", "12 // 0", "3 % 0"):
            row = self.explain("python3 -c '"+expression+"'", 1,
                "ZeroDivisionError: division or modulo by zero")
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("python_exception", "agent"))
        for command, diagnostic in (
            ("python3 -c 'calculate()'", "ZeroDivisionError: division by zero"),
            ("python3 -c '1/0'", "SyntaxError: invalid syntax"),
            ("python3 -c '1/0'", "ZeroDivisionError: example: division by zero"),
            ("python3 -c '1/1'", "ZeroDivisionError: division by zero"),
        ):
            row = self.explain(command, 1, diagnostic)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("python_exception", None))

    def test_remote_and_evaluator_taxonomy_has_qualified_causes(self):
        cases = [
            ("Remote service: resource not found", "remote_not_found", None),
            ("Remote service: requested resource not found; agent supplied an invalid resource identifier", "remote_not_found", "agent"),
            ("Remote service: resource not found; requested identifier=42", "remote_not_found", None),
            ("Remote service: resource not found (authorization may conceal absence)", "remote_not_found", None),
            ("Remote service: request rejected: validation failed", "remote_request_rejected", None),
            ("Remote service: request rejected: invalid agent-supplied request field", "remote_request_rejected", "agent"),
            ("Remote service: request rejected: precondition failed", "remote_request_rejected", None),
            ("Remote service: authentication failed: invalid credentials", "remote_auth_failed", None),
            ("Remote service: authentication failed: configured credentials expired", "remote_auth_failed", "environment"),
            ("Remote service: authentication failed: malformed agent-supplied credential", "remote_auth_failed", "agent"),
            ("Remote service: authenticated principal is denied access to requested resource", "permission_denied", None),
            ("Remote service: authenticated principal denied access; required grant for intended operation is unavailable", "permission_denied", "environment"),
            ("Remote response HTTP/1.1 500 Internal Server Error", "remote_server_error", "environment"),
            ("HTTP/1.1 503 Service Unavailable", "mcp_upstream_5xx_or_timeout", "environment"),
            ("Remote service: internal server error", "remote_server_error", "environment"),
        ]
        for text, mode, kind in cases:
            with self.subTest(text=text):
                row = self.explain(None, None, text, shell=False, tool="mcp__service__call", facts={})
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))
                self.assertIsNone(failure.call_fields(False, row)["failure_mode"])
                row = self.explain("curl endpoint", 1, text)
                expected = "remote_server_error" if mode == "mcp_upstream_5xx_or_timeout" else mode
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (expected, kind))
        for text in ("403", "401", "HTTP response 400", 'example: "HTTP/1.1 500 Internal Server Error"',
                     'example: "HTTP/1.1 503 Service Unavailable"',
                     'Remote service: example "HTTP/1.1 500 Internal Server Error"',
                     'Remote service: example "HTTP/1.1 503 Service Unavailable"',
                     "log: resource not found", "Remote service: empty successful list"):
            row = self.explain(None, None, text, shell=False, tool="mcp__service__call", facts={})
            self.assertEqual(row["failure_mode"], "unclassified", text)
        row = self.explain("curl endpoint", 1, "Remote service: access denied")
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_remote_causes_survive_recognized_exception_wrappers(self):
        row = self.explain("node -e 'call()'", 1, "Error: Remote service: resource not found")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_not_found", None))
        row = self.explain(None, None, "Script error: Error: Remote service: resource not found",
            shell=False, tool="exec")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_not_found", None))
        for text in ('Error: example "Remote service: resource not found"',
                     'Error: "Remote service: resource not found"'):
            row = self.explain("node -e 'call()'", 1, text)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("node_exception", None))
        row = self.explain(None, None, 'Error: example "HTTP/1.1 503 Service Unavailable"',
            shell=False, tool="mcp__service__call")
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_remote_prefix_does_not_turn_quoted_status_into_a_cause(self):
        illustration = 'Remote service: "HTTP/1.1 503 Service Unavailable" is only a quoted example'
        for prefix in ("", "Error: ", "Script error: Error: ", " Error: ", "\nError: ",
                       "script error: Error: ", "SCRIPT ERROR: Error: ", " Script error: Error: "):
            with self.subTest(prefix=prefix):
                row = self.explain(None, None, prefix+illustration, shell=False, tool="mcp__service__call")
                mode = "javascript_error" if prefix.lstrip().casefold().startswith("script error:") else "unclassified"
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, None))
        row = self.explain("curl endpoint", 1, illustration)
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_terminal_examples_do_not_assert_an_os_failure(self):
        for terminal in ("PermissionError: example: Permission denied", 'PermissionError: "Permission denied"',
                         "ConnectionRefusedError: example: Connection refused",
                         "TimeoutError: example: request timed out"):
            with self.subTest(terminal=terminal):
                row = self.explain("python3 -c 'raise PermissionError(\"example: Permission denied\")'", 1, terminal)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), ("python_exception", None))

    def test_embedded_terminal_examples_do_not_assert_specific_causes(self):
        for terminal in ("PermissionError: check rejected (example: Permission denied)",
                         "ConnectionRefusedError: check rejected (example: Connection refused)",
                         "TimeoutError: check rejected (example: request timed out)",
                         "FileNotFoundError: check rejected (example: No such file or directory)"):
            row = self.explain("python3 -c 'check()'", 1, terminal)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("python_exception", None))
        row = self.explain("python3 -c 'open(\"item\")'", 1,
            "PermissionError: [Errno 13] Permission denied (example: Connection refused)")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("permission_denied", "environment"))

    def test_prefixless_native_mcp_examples_do_not_assert_upstream_failure(self):
        for diagnostic in ("Service failure (example: HTTP/1.1 503 Service Unavailable)",
                           "Service failure: documentation: HTTP/1.1 503 Service Unavailable"):
            row = self.explain(None, None, diagnostic, shell=False, tool="mcp__service__call")
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("unclassified", None))
        row = self.explain(None, None, "Service failure: HTTP/1.1 503 Service Unavailable (example: timeout)",
            shell=False, tool="mcp__service__call")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("mcp_upstream_5xx_or_timeout", "environment"))

    def test_request_rejection_needs_validation_or_precondition_evidence(self):
        for text in ("Remote service: request rejected", "Remote service: request rejected: quota exceeded"):
            row = self.explain("curl endpoint", 1, text)
            self.assertEqual(row["failure_mode"], "unclassified")

    def test_qualified_server_response_precedes_generic_request_rejection(self):
        for diagnostic in ("Remote service: validation failed: HTTP/1.1 500 Internal Server Error",
                           "Remote service: precondition failed: server-side failure"):
            for extra, prefix in (({}, ""), ({"shell": False, "tool": "mcp__service__call"}, ""),
                                  ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                with self.subTest(diagnostic=diagnostic, prefix=prefix, extra=extra):
                    row = self.explain("curl endpoint", 1, prefix+diagnostic, **extra)
                    self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_server_error", "environment"))

    def test_request_validation_quoted_server_example_is_not_server_evidence(self):
        for body in ('validation failed: example "HTTP/1.1 500 Internal Server Error"',
                     'precondition failed: "HTTP/1.1 500 Internal Server Error" is an illustration',
                     'invalid request: documentation: HTTP/1.1 500 Internal Server Error'):
            for extra, prefix in (({}, ""),
                    ({"shell": False, "tool": "mcp__service__call"}, ""),
                    ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                with self.subTest(body=body, prefix=prefix):
                    row = self.explain("curl endpoint", 1, prefix+"Remote service: "+body, **extra)
                    self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_request_rejected", None))

    def test_server_illustrations_preserve_independent_causes_and_word_apostrophes(self):
        cases = [
            ('Remote service: connection refused; example: HTTP/1.1 500 Internal Server Error', "network_error", "environment"),
            ('Remote service: configured credentials expired; documentation: HTTP/1.1 500 Internal Server Error', "remote_auth_failed", "environment"),
            ("Remote service: request's validation failed: HTTP/1.1 500 Internal Server Error", "remote_server_error", "environment"),
            ('Remote service: validation failed: example "HTTP/1.1 503 Service Unavailable"', "remote_request_rejected", None),
        ]
        for diagnostic, mode, kind in cases:
            for extra, prefix in (({}, ""), ({"shell": False, "tool": "mcp__service__call"}, ""),
                                  ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                with self.subTest(diagnostic=diagnostic, prefix=prefix):
                    row = self.explain("curl endpoint", 1, prefix+diagnostic, **extra)
                    self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))
        for prefix in ("", "Script error: Error: "):
            row = self.explain(None, None, prefix+'Remote service: status: example "HTTP/1.1 503 Service Unavailable"',
                shell=False, tool="mcp__service__call")
            self.assertEqual((row["failure_mode"], row["failure_kind"]),
                ("javascript_error" if prefix else "unclassified", None))

    def test_ordinary_remote_resource_nouns_do_not_introduce_illustrations(self):
        cases = [("Remote service: upload of log failed: HTTP/1.1 503 Service Unavailable", "remote_server_error"),
                 ("Remote service: retrieval of documentation failed: configured credentials expired", "remote_auth_failed"),
                 ("Remote service: upload of log: HTTP/1.1 503 Service Unavailable", "remote_server_error"),
                 ("Remote service: retrieval of documentation: configured credentials expired", "remote_auth_failed")]
        for diagnostic, mode in cases:
            for extra, prefix in (({}, ""), ({"shell": False, "tool": "mcp__service__call"}, ""),
                                  ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                row = self.explain("curl endpoint", 1, prefix+diagnostic, **extra)
                expected = "mcp_upstream_5xx_or_timeout" if mode == "remote_server_error" and extra.get("tool") == "mcp__service__call" else mode
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (expected, "environment"))

    def test_explicit_embedded_example_marker_excludes_illustrated_server_cause(self):
        for surround in ("(example: HTTP/1.1 503 Service Unavailable)",
                         "[documentation: HTTP/1.1 503 Service Unavailable]",
                         "— example: HTTP/1.1 503 Service Unavailable"):
            for extra, prefix in (({}, ""), ({"shell": False, "tool": "mcp__service__call"}, ""),
                                  ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                row = self.explain("curl endpoint", 1, prefix+"Remote service: validation failed "+surround, **extra)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_request_rejected", None))

    def test_multiline_remote_example_is_not_a_native_server_cause(self):
        for spacing in ("\n", "\n  ", "\n\t"):
            for extra, prefix in (({}, ""), ({"shell": False, "tool": "mcp__service__call"}, ""),
                                  ({"shell": False, "tool": "exec"}, "Script error: Error: ")):
                row = self.explain("curl endpoint", 1,
                    prefix+"Remote service: validation failed"+spacing+"example: HTTP/1.1 503 Service Unavailable", **extra)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_request_rejected", None))

    def test_multiline_remote_resource_descriptions_preserve_actual_causes(self):
        cases = [("Remote service: retrieval failed\ndocumentation retrieval failed: configured credentials expired", "remote_auth_failed"),
                 ("Remote service: upload failed\nlog upload failed: HTTP/1.1 503 Service Unavailable", "remote_server_error")]
        for diagnostic, mode in cases:
            for tool, prefix in (("mcp__service__call", ""), ("exec", "Script error: Error: ")):
                row = self.explain(None, None, prefix+diagnostic, shell=False, tool=tool)
                expected = "mcp_upstream_5xx_or_timeout" if mode == "remote_server_error" and tool == "mcp__service__call" else mode
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (expected, "environment"))

    def test_unavailable_configured_credentials_are_an_authentication_cause(self):
        text = "Remote service: configured credentials unavailable"
        for extra in ({}, dict(shell=False, tool="mcp__service__call", facts={})):
            row = self.explain("curl endpoint", 1, text, **extra)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("remote_auth_failed", "environment"))
        row = self.explain("curl endpoint", 1, 'Remote service: example "configured credentials unavailable"')
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_evaluator_runtime_requires_an_attributable_expression_cause(self):
        row = self.explain("jq '.[0]' data", 5, "jq: error (at data:1): Cannot index object with number")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("evaluator_runtime_error", "agent"))
        row = self.explain("jq '.' data", 5, "jq: error (at data:1): Cannot index object with number")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("evaluator_runtime_error", None))
        row = self.explain("jq --wrong", 2, "jq: unknown option --wrong")
        self.assertEqual(row["failure_mode"], "cli_usage")
        row = self.explain(None, None, "Embedded expression evaluator: runtime error: invalid operand type", shell=False, tool="Evaluate")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("evaluator_runtime_error", None))
        row = self.explain(None, None, "runtime error: invalid operand type", shell=False, tool="Evaluate")
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_jq_data_arguments_are_not_expression_provenance(self):
        row = self.explain("jq --arg key '.[0]' -f filter.jq data", 5,
            "jq: error (at data:1): Cannot index object with number")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("evaluator_runtime_error", None))

    def test_no_match_and_success_mask(self):
        candidate = self.explain("rg needle file", 1, "")
        self.assertEqual(candidate["failure_mode"], "search_no_match")
        self.assertEqual(candidate["failure_kind"], "expected")
        self.assertIsNone(failure.call_fields(False, candidate)["failure_mode"])

    def test_signal_does_not_invent_user_or_guard(self):
        candidate = self.explain("pkill -f pattern", 143, "")
        self.assertEqual(candidate["failure_mode"], "signal_terminated")
        self.assertIsNone(candidate["failure_kind"])

    def test_unknown_constituent_controls_aggregate(self):
        good = self.explain("rg needle file", 1, "")
        unknown = self.explain(None, 1, None)
        mixed = failure.aggregate([good, unknown])
        self.assertEqual(mixed["failure_mode"], "unclassified")
        self.assertIsNone(mixed["failure_kind"])

    def test_command_facts_skip_setup_and_supported_wrappers(self):
        cases = [
            ("cd /repo && export A=b; env X=y timeout 2s rg needle file | head -n 1", "rg", "head", 4),
            ("command -- /usr/bin/python3 -c 'print(1)'", "python3", "python3", 1),
            ("nice -n 3 time -p pytest", "pytest", "pytest", 1),
            ("private-program PRIVATE_ARGUMENT", "other", "other", 1),
            ("env --unsupported rg needle", None, None, None),
            ("echo $HOME", None, None, None),
            ("python3 -c 'unfinished", None, None, None),
            (None, None, None, None),
        ]
        for command, first, last, count in cases:
            with self.subTest(command=command):
                facts = failure.shell_facts(command)
                self.assertEqual((facts["first_binary"], facts["last_binary"],
                                  facts["command_count"]), (first, last, count))
                self.assertNotIn("PRIVATE_ARGUMENT", json.dumps(facts))
                self.assertNotIn("private-program", json.dumps(facts))

    def test_exit_semantics_require_the_supported_command(self):
        cases = [
            ("rg needle file", 2, "unclassified", None),
            ("echo x; rg needle file", 1, "unclassified", None),
            ("diff a b", 1, "diff_found", "expected"),
            ("diff --unsupported a b", 1, "unclassified", None),
            ("test -f file", 1, "predicate_false", "expected"),
            ("pytest -q", 1, "test_gate_build_failed", "expected"),
            ("just test-fast", 1, "test_gate_build_failed", "expected"),
            ("just setup", 1, "unclassified", None),
            ("python3 -m unittest discover -s tests", 1, "test_gate_build_failed", "expected"),
            ("cargo run --profile test", 1, "unclassified", None),
            ("npm run example test", 1, "unclassified", None),
            ("rg needle file", 130, "interrupted", None),
        ]
        for command, code, mode, kind in cases:
            with self.subTest(command=command, code=code):
                candidate = self.explain(command, code, "")
                self.assertEqual((candidate["failure_mode"], candidate["failure_kind"]), (mode, kind))

    def test_shell_uses_the_last_supported_diagnostic(self):
        cases = [
            ("echo ===", "(eval):1: === not found", "zsh_equals_expansion", "agent"),
            ("rg --include=*.py x", "zsh: no matches found: --include=*.py", "zsh_unmatched_glob", "agent"),
            ("echo x", "zsh: parse error near token", "shell_syntax", "agent"),
            ("cd /gone", "(eval):cd:1: no such file or directory: /gone", "cd_failed", "agent"),
            ("cat /gone", "cat: /gone: No such file or directory", "path_not_found", None),
            ("ls", "getcwd: cannot access parent directories", "cwd_deleted", "environment"),
            ("python3 -c '1/0'", "Traceback (most recent call last):\nZeroDivisionError: secret", "python_exception", None),
            ("node -e 'throw 1'", "TypeError: PRIVATE_CONTENT", "node_exception", None),
            ("git status", "fatal: not a git repository", "git_refusal", "agent"),
            ("git commit -m x", "pre-commit gate failed", "commit_gate_failed", "expected"),
            ("ls --wrong", "ls: unrecognized option '--wrong'", "cli_usage", "agent"),
            ("missing-bin", "zsh: command not found: missing-bin", "command_not_found", "environment"),
            ("curl url", "curl: Permission denied", "permission_denied", "environment"),
            ("curl url", "curl: Could not resolve host", "network_error", "environment"),
            ("curl url", "operation timed out", "timeout", "environment"),
        ]
        for command, text, mode, kind in cases:
            with self.subTest(mode=mode):
                row = self.explain(command, 1, "log\n" * 150 + text)
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))
                self.assertNotIn("PRIVATE_CONTENT", json.dumps(row))
        row = self.explain("cat x", 1, "zsh: no matches found: *.py\ncat: x: No such file or directory")
        self.assertEqual(row["failure_mode"], "path_not_found")
        row = self.explain("ls", 1, "fatal: not a git repository\ngetcwd: cannot access parent directories")
        self.assertEqual(row["failure_mode"], "cwd_deleted")

    def test_resource_usage_line_is_not_a_cli_usage_error(self):
        row = self.explain("rg needle file", 1, "Resource usage: 10 percent")
        self.assertEqual(row["failure_mode"], "search_no_match")

    def test_test_runner_summary_wins_over_an_exception_in_its_tests(self):
        row = self.explain("pytest -q", 1,
            "E FileNotFoundError: No such file or directory\n=== 1 failed in 0.2s ===")
        self.assertEqual((row["failure_mode"], row["failure_kind"]),
                         ("test_gate_build_failed", "expected"))

    def test_non_shell_rules_and_aliases(self):
        cases = [
            ('could not be parsed as JSON "offset": 1,', "read_offset_as_range", "agent"),
            ("could not be parsed as JSON", "json_unparseable_input", "agent"),
            ("schema was not sent to the API", "deferred_schema_not_loaded", "guard"),
            ("InputValidationError", "input_validation", "agent"),
            ("unsupported head_limit", "input_validation", "agent"),
            ("No such tool available", "unknown_tool", "agent"),
            ("Unknown skill: private-name", "unknown_skill", "agent"),
            ("exceeds maximum allowed tokens", "too_large_tokens", "agent"),
            ("exceeds maximum allowed size", "too_large_bytes", "agent"),
            ("EISDIR", "is_directory", "agent"),
            ("has not been read yet", "not_read_yet", "guard"),
            ("modified since read", "modified_since_read", None),
            ("String to replace not found", "old_string_not_found", "agent"),
            ("Found 2 matches of the string to replace", "not_unique", "agent"),
            ("No changes to make", "noop_edit", "agent"),
            ("it is a symbolic link", "refuse_symlink_write", "guard"),
            ("Subagents should return findings as text", "subagent_report_file_blocked", "guard"),
            ("This session is isolated in the worktree", "worktree_isolation_guard", "guard"),
            ("The user doesn't want to proceed, wants to clarify", "user_asked_to_clarify", "user"),
            ("The user doesn't want to proceed", "user_rejected", "user"),
            ("search timed out", "search_timeout", "environment"),
            ("Output does not match required schema", "structured_output_schema", "agent"),
            ("Concurrent subagent limit reached", "subagent_concurrency_limit", "guard"),
            ("HTTP 503 Service Unavailable", "mcp_upstream_5xx_or_timeout", "environment"),
            ("Directory does not exist", "path_not_found", None),
            ("File does not exist", "path_not_found", None),
            ("Failed to find expected lines", "patch_context_mismatch", "agent"),
            ("Invalid patch: missing header", "malformed_patch", "agent"),
            ("Script error:\nTypeError: PRIVATE_CONTENT", "javascript_error", None),
        ]
        for text, mode, kind in cases:
            with self.subTest(mode=mode, text=text):
                row = self.explain(None, None, text, shell=False, tool="mcp__tool")
                self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))
                self.assertNotIn("PRIVATE_CONTENT", json.dumps(row))
        row = self.explain(None, None, "identifier 503 in content", shell=False, tool="mcp__tool")
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_non_shell_window_requires_the_complete_diagnostic(self):
        inside = self.explain(None, None, " " * 394 + "EISDIR", shell=False)
        outside = self.explain(None, None, " " * 395 + "EISDIR", shell=False)
        self.assertEqual(inside["failure_mode"], "is_directory")
        self.assertEqual(outside["failure_mode"], "unclassified")
        embedded = self.explain(None, None, "xEISDIR", shell=False)
        self.assertEqual(embedded["failure_mode"], "unclassified")

    def test_http_status_in_a_native_filename_is_not_an_mcp_failure(self):
        row = self.explain(None, None, "File does not exist: /repo/HTTP 503.txt",
                           shell=False, tool="Read")
        self.assertEqual((row["failure_mode"], row["failure_kind"]), ("path_not_found", None))

    def test_refusals_require_a_finite_harness_fact(self):
        for mode, kind in (("sleep_guard", "guard"), ("hook_refusal", "guard"),
                           ("permission_policy", "environment"), ("user_rejected", "user")):
            row = self.explain(None, None, None, refusal=mode)
            self.assertEqual((row["failure_mode"], row["failure_kind"], row["failure_basis"]),
                             (mode, kind, "harness"))
        with self.assertRaises(ValueError):
            self.explain(None, None, None, refusal="PRIVATE_CONTENT")
        row = self.explain("cat log", 1, "some log\nThis session is isolated in the worktree")
        self.assertEqual(row["failure_mode"], "unclassified")

    def test_tasks_error_kinds_are_conditional_and_do_not_leak(self):
        for code, want in (("invalid_id", "agent"), ("claimed", "guard"), ("new_kind", None)):
            text = json.dumps({"error": {"kind": code, "detail": "PRIVATE_CONTENT"}})
            row = self.explain("tasks start x", 1, text)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("tasks_refusal", want))
            self.assertNotIn("PRIVATE_CONTENT", json.dumps(row))
            self.assertNotIn("new_kind", json.dumps(row))

    def test_malformed_tasks_diagnostic_does_not_crash_or_keep_values(self):
        for kind in ([], {}, 1, True, None):
            with self.subTest(kind=kind):
                row = self.explain("tasks start x", 1,
                    json.dumps({"error": {"kind": kind, "detail": "PRIVATE_CONTENT"}}))
                self.assertEqual(row["failure_mode"], "tasks_refusal")
                self.assertIsNone(row["failure_kind"])
                self.assertNotIn("PRIVATE_CONTENT", json.dumps(row))
        for text in ("[]", "true", "1", "null", "{broken"):
            row = self.explain("tasks start x", 1, text)
            self.assertEqual(row["failure_mode"], "unclassified")

    def test_a_long_repetitive_line_is_read_in_bounded_time(self):
        # Two unanchored wildcards are quadratic in a line; only its ends are examined.
        for unit in ("zsh: ", '"cwd": ', "Permission ", "remote: "):
            line = unit * (1_000_000 // len(unit))
            started = time.monotonic()
            self.explain("cat log", 1, line)
            self.explain(None, None, line, shell=False)
            self.assertLess(time.monotonic() - started, 2, unit)
        tail = "x" * 1_000_000 + " cat: missing: No such file or directory"
        self.assertEqual(self.explain("cat missing", 1, tail)["failure_mode"], "path_not_found")
        head = "cat: missing: No such file or directory " + "x" * 1_000_000
        self.assertEqual(self.explain("cat missing", 1, head)["failure_mode"], "path_not_found")

    def test_unsplit_history_modes_have_fixed_kinds(self):
        for text, mode, kind in (
                ("File has not been read yet", "not_read_yet", "guard"),
                ("String to replace not found in file", "old_string_not_found", "agent"),
                ("File has been modified since read", "modified_since_read", None)):
            row = self.explain(None, None, text, tool="Edit", shell=False, facts={})
            self.assertEqual((row["failure_mode"], row["failure_kind"]), (mode, kind))

    def test_path_not_found_never_asserts_a_kind(self):
        # A probe for an optional path and a wrong guess read the same.
        for tool, shell, command, text in (("Read", False, None, "File does not exist."),
                                           ("Bash", True, "cat gone", "cat: gone: No such file or directory")):
            row = self.explain(command, 1 if shell else None, text, tool=tool, shell=shell)
            self.assertEqual((row["failure_mode"], row["failure_kind"]), ("path_not_found", None))

    def test_masks_keep_scalar_facts_and_never_change_detection(self):
        candidate = self.explain("rg x y", 1, "")
        for code in (None, 0):
            row = failure.command_fields(code, candidate)
            self.assertIsNone(row["failure_mode"])
            self.assertEqual(row["first_binary"], "rg")
            self.assertNotIn("exit_code", row)
        success = failure.call_fields(False, candidate)
        self.assertEqual((success["exit_code"], success["empty_result"]), (1, 1))
        self.assertNotIn("is_error", success)
        unknown = self.explain(None, None, None)
        self.assertIsNone(unknown["empty_result"])

    def test_aggregate_retains_common_kind_and_reports_mixed_modes(self):
        grep = self.explain("rg x y", 1, "")
        diff = self.explain("diff x y", 1, "")
        signal = self.explain("sleep 1", 143, "")
        common = failure.aggregate([grep, grep])
        self.assertEqual((common["failure_mode"], common["failure_kind"]), ("search_no_match", "expected"))
        mixed = failure.aggregate([grep, diff])
        self.assertEqual((mixed["failure_mode"], mixed["failure_kind"], mixed["failure_basis"]),
                         ("multiple", "expected", "aggregate"))
        self.assertIsNone(failure.aggregate([grep, signal])["failure_kind"])
        self.assertEqual(set(mixed), {"failure_mode", "failure_kind", "failure_basis"})
