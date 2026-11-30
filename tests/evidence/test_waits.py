import unittest

from obs.evidence.waits import shell_kind, shell_role

TASKS = "/tmp/claude-1000/-proj/c0b50001/tasks"
SCRATCH = "/tmp/claude-1000/-proj/c0b50002/scratchpad"
# Row 6 of the ops report: sleep, then the capture (Codex, 2026-09-18T00:49:40Z).
ROW_6 = ("sleep 30\nset -u\n"
         "export BASE_NIRI=\"$NIRI_MATERIAL_WORK_ROOT/render-order-baseline-522a09fe/niri\"\n"
         "export BASE_NIRI_TRACY=\"$NIRI_MATERIAL_WORK_ROOT/render-order-baseline-522a09fe/niri-tracy\"\n"
         "candidate_out=$(mktemp -d \"$NIRI_MATERIAL_WORK_ROOT/render-order-behind-candidate.XXXXXX\")\n"
         "printf 'CANDIDATE_OUT=%s\\n' \"$candidate_out\"\n"
         "PHASE=behind MODE=verify CAPTURE_TASK=material-f8b6e9 OUT=\"$candidate_out\" \\\n"
         "    just --set fast_cmd 'bash docs/materials/scripts/glass-render-order-smoke.sh' test-fast")
# Row 19 (Claude subagent, 2026-09-23): the loops beside the real run, and the run itself.
ROW_19_WAITS = [
    f"until [ -s {TASKS}/b4tnj1uql.output ]; do sleep 15; done; cat {TASKS}/b4tnj1uql.output",
    f"until [ -s {TASKS}/b4tnj1uql.output ]; do sleep 10; done; cat {TASKS}/b4tnj1uql.output; "
    "cat /proc/loadavg",
    f"until [ -s {TASKS}/b30mjaei7.output ] || grep -q \"^try\" {SCRATCH}/smoke-tries.log; "
    f"do sleep 10; done; cat {SCRATCH}/smoke-tries.log",
    f"until [ -s {TASKS}/b30mjaei7.output ]; do sleep 10; done; cat {TASKS}/b30mjaei7.output; "
    "date; cat /proc/loadavg; nvidia-smi --query-gpu=utilization.gpu,pstate --format=csv,noheader",
    "end=$((SECONDS+1500)); while [ $SECONDS -lt $end ]; do l=$(cut -d' ' -f1 /proc/loadavg); "
    "c=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader | wc -l); "
    "if awk -v l=$l 'BEGIN{exit !(l<2)}' && [ \"$c\" = 0 ]; then echo \"QUIET load=$l compute=$c\"; "
    "exit 0; fi; sleep 30; done; echo \"NOT QUIET load=$l compute=$c\"; "
    "ps -eo pid,etime,args | grep -c brave",
]
ROW_19_RUNS = [
    f"{SCRATCH}/run-smoke.sh",
    "cd /repo/.worktrees/material-77db8a && "
    "OUT=$NIRI_MATERIAL_WORK_ROOT/view-tilt-smoke-$(git rev-parse --short HEAD) "
    "CAPTURE_TASK=material-77db8a BASE_NIRI=$NIRI_MATERIAL_WORK_ROOT/view-tilt-base-niri "
    f"docs/materials/scripts/glass-view-tilt-smoke.sh > {SCRATCH}/smoke.log 2>&1; echo r",
]


class ShellRoleTests(unittest.TestCase):
    def test_pure_waits(self):
        for command in ("sleep 30", "sleep 1; echo ok", "wait", "tail -f log", "tail --follow=name log",
                        "/usr/bin/sleep 5", "cd /x && until [ -f done ]; do sleep 5; done"):
            self.assertEqual(shell_role(command), "wait", command)

    def test_combined_short_flags_are_still_follow(self):
        for command in ("tail -fn50 log", "tail -Fn 20 log"):
            self.assertEqual(shell_role(command), "wait", command)

    def test_work_makes_a_run(self):
        for command in ("just test", "sleep 5; just bench", "cargo build", "",
                        "cat log", "echo hi", "echo \"a; sleep 1\" && make",
                        "until curl -s localhost; do sleep 1; done; just bench"):
            self.assertEqual(shell_role(command), "run", command)

    def test_row_6_capture_after_sleep_is_a_run(self):
        self.assertEqual(shell_role(ROW_6), "run")

    def test_row_19_loops_are_waits_and_launches_are_runs(self):
        for command in ROW_19_WAITS:
            self.assertEqual(shell_role(command), "wait", command)
        for command in ROW_19_RUNS:
            self.assertEqual(shell_role(command), "run", command)

    def test_redirection_is_not_a_separator(self):
        self.assertEqual(shell_role("sleep 5 > /dev/null 2>&1"), "wait")

    def test_kinds_separate_reads_from_waits_and_work(self):
        self.assertEqual(shell_kind("tail -8 /x/aurora/log"), "read")
        self.assertEqual(shell_kind("cat log; date"), "read")
        self.assertEqual(shell_kind("sleep 5; cat log"), "wait")
        self.assertEqual(shell_kind("just test"), "work")
        self.assertEqual(shell_role("tail -8 /x/aurora/log"), "run")

    def test_substitutions_inside_double_quotes_are_read(self):
        self.assertEqual(shell_role('sleep 1; export RESULT="$(just bench)"'), "run")
        self.assertEqual(shell_role('sleep 1; echo "load $(cut -d\' \' -f1 /proc/loadavg)"'), "wait")
        self.assertEqual(shell_role("sleep 1; echo '$(just bench)'"), "wait")

    def test_backticks_are_not_parsed_and_count_as_work(self):
        self.assertEqual(shell_kind("sleep 1; x=`date`"), "work")

    def test_unsupported_syntax_counts_as_work(self):
        for command in ('sleep 1; echo "$(printf \')\'; just bench)"',
                        "sleep 1; x=$(( $(just bench) + 1 ))",
                        "sleep 5; cat <<EOF\nhi\nEOF",
                        "sleep 5; diff <(ls a) <(ls b)",
                        'sleep 5; echo "unterminated'):
            self.assertEqual(shell_kind(command), "work", command)
        self.assertEqual(shell_role("sleep 1; n=$((1+2))"), "wait")
