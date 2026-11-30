"""Generated Claude Code and Codex stores for the drift eval suite."""

from support.harness_metadata import DECLARATIONS
import datetime
import json
import random
import subprocess
from pathlib import Path

from obs.drift import evaluate
from obs.observer import reconcile
from obs.collect import pipeline
from obs.harness import stores
from support.tasks_stubs import tasks_stub

START = datetime.date(2026, 6, 1)
SESSIONS_PER_DAY = 4
TURNS = 6
LEVELS = (0.98, 1.0, 1.02)
OVERRIDES = {
    "evaluate_from": START.isoformat(),
    "min_denominator": {"sessions": 3, "human_turns": 10, "questions": 1,
                        "questions_with_rec": 1, "active_hours": 0.01, "turns": 10,
                        "tool_calls": 10, "skill_calls": 1, "injections": 1, "turn_ends": 1,
                        "hook_runs": 1, "records": 20, "seen": 3},
}


def day(offset):
    return START + datetime.timedelta(days=offset)


def at_ms(offset):
    moment = datetime.datetime.combine(day(offset), datetime.time(0, 30), datetime.timezone.utc)
    return int(moment.timestamp() * 1000)


def _ts(offset, session, second):
    moment = (datetime.datetime.combine(day(offset), datetime.time(8 + session), datetime.timezone.utc)
              + datetime.timedelta(seconds=second))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def codex_session(offset, number, jitter, usage_record=False):
    sid = f"cx-{offset}-{number}"
    ts = lambda second: _ts(offset, number, second)
    rows = [{"timestamp": ts(0), "type": "session_meta",
             "payload": {"id": sid, "cwd": "/checkout", "originator": "codex-tui",
                         "thread_source": "user", "cli_version": "0.1.0"}},
            {"timestamp": ts(1), "type": "turn_context",
             "payload": {"model": "gpt-test", "effort": "high", "cwd": "/checkout",
                         "collaboration_mode": {"settings": {"reasoning_effort": "high"}}}}]
    total = 0
    for turn in range(TURNS):
        base = 10 + turn * 60
        last = {"input_tokens": round(1000 * jitter), "cached_input_tokens": 0,
                "cache_write_input_tokens": 0, "output_tokens": round(100 * jitter),
                "reasoning_output_tokens": 0}
        total += last["input_tokens"] + last["output_tokens"]
        rows += [
            {"timestamp": ts(base), "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "please do x"}]}},
            {"timestamp": ts(base + 5), "type": "response_item",
             "payload": {"type": "custom_tool_call", "call_id": f"{sid}-{turn}", "name": "shell",
                         "input": "just test"}},
            {"timestamp": ts(base + 10), "type": "response_item",
             "payload": {"type": "custom_tool_call_output", "call_id": f"{sid}-{turn}",
                         "output": "ok"}},
            {"timestamp": ts(base + 15), "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text",
                                      "text": "done?" if turn % 5 == 0 else "done."}]}},
            {"timestamp": ts(base + 16), "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "total_token_usage": {"input_tokens": total}, "last_token_usage": dict(last),
                 "model_context_window": 258400}}}]
        if usage_record:   # the parser then selects these and ignores token_count; kept at the
                           # same second as the token_count event so a session's last tick does
                           # not move an extra second later purely because usage_record is on
                           # (that shift alone produced spurious active_seconds/test_runs findings)
            rows.append({"timestamp": ts(base + 16), "type": "token_usage_record",
                         "payload": {"response_id": f"{sid}-r{turn}", "usage": dict(last)}})
    return sid, rows


def claude_session(offset, number, jitter):
    sid = f"cl-{offset}-{number}"
    base_fields = {"sessionId": sid, "cwd": "/checkout", "entrypoint": "cli", "version": "2.1.0"}
    ts = lambda second: _ts(offset, number, second)
    rows = []
    for turn in range(TURNS):
        base = 10 + turn * 60
        tool = "AskUserQuestion" if turn % 5 == 0 else "Bash"
        tool_input = ({"questions": [{"question": "q?", "options": [{"label": "a (Recommended)"},
                                                                     {"label": "b"}]}]}
                      if tool == "AskUserQuestion" else {"command": "just test"})
        rows += [
            {**base_fields, "timestamp": ts(base), "type": "user",
             "message": {"role": "user", "content": "please do x"}},
            {**base_fields, "timestamp": ts(base + 5), "type": "assistant",
             "requestId": f"req-{sid}-{turn}", "effort": "high",
             "message": {"id": f"msg-{sid}-{turn}", "model": "claude-test",
                         "usage": {"input_tokens": round(1000 * jitter),
                                   "output_tokens": round(100 * jitter),
                                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                         "content": [{"type": "text", "text": "done"},
                                     {"type": "tool_use", "id": f"tu-{sid}-{turn}", "name": tool,
                                      "input": tool_input}]}},
            {**base_fields, "timestamp": ts(base + 10), "type": "user",
             "message": {"content": [{"type": "tool_result", "tool_use_id": f"tu-{sid}-{turn}",
                                      "content": "ok"}]},
             "toolUseResult": {"stdout": "ok"}}]
    return sid, rows


class Fixture:
    def __init__(self, root: Path, seed=0, mutate=None, usage_record=lambda offset: False):
        self.root, self.mutate = Path(root), mutate or (lambda harness, offset, record: record)
        self.usage_record = usage_record
        self.state = self.root / "obs"
        self.state.mkdir(mode=0o700)
        self.env = tasks_stub(self.root)
        rng = random.Random(seed)
        self.order, self.phase = rng.sample(LEVELS, 3), rng.randrange(3)
        registry = self.root / "cfg" / "tasks"
        registry.mkdir(parents=True)
        lines = ["[projects]"]
        for project in ("dots", "lore", "tack"):
            path = self.root / project
            path.mkdir()
            subprocess.run(["git", "init", "-q", str(path)], check=True)
            lines.append(f'{project} = "{path}"')
        (registry / "projects.toml").write_text("\n".join(lines) + "\n")

    def jitter(self, offset):
        return self.order[(offset + self.phase) % 3]

    def _write(self, harness, offset, sid, rows):
        kept = [row for row in (self.mutate(harness, offset, row) for row in rows) if row is not None]
        if harness == "codex":
            path = self.root / "codex" / day(offset).strftime("%Y/%m/%d") / f"rollout-{sid}.jsonl"
        else:
            path = self.root / "claude" / "-checkout" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in kept))

    def write(self, first, last, extra_sessions=0, session_offset=0):
        """Sessions for days first..last; extra_sessions adds more under fresh ids."""
        count = extra_sessions or SESSIONS_PER_DAY
        for offset in range(first, last + 1):
            for number in range(session_offset, session_offset + count):
                sid, rows = codex_session(offset, number, self.jitter(offset),
                                          self.usage_record(offset))
                self._write("codex", offset, sid, rows)
                sid, rows = claude_session(offset, number, self.jitter(offset))
                self._write("claude-code", offset, sid, rows)

    def index(self, at):
        pipeline.run(self.state, self.env, list(stores.INDEX_HARNESSES), None, False, at_ms(at),
                   clock=lambda: at_ms(at) + 1000, declarations=DECLARATIONS)

    def overrides(self, extra):
        return {**OVERRIDES, **extra}

    def drift(self, at, **extra):
        return evaluate.run(self.state, self.env, at_ms(at) + 2000, overrides=self.overrides(extra), declarations=DECLARATIONS)

    def replay(self, at, **extra):
        return evaluate.replay(self.state, self.env, None, overrides=self.overrides(extra), declarations=DECLARATIONS)

    def findings(self, at):
        sources = {"relay": lambda: {"snapshot": None, "liveness": {}}, "tasks": lambda: {},
                   "task_detail": lambda task: task, "transcript_tail": lambda task: []}
        return reconcile.reconcile(self.state, at_ms(at) + 3000, sources)
