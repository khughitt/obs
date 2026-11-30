"""Synthetic Codex records and selectors shared by decoder and mapper tests."""
from datetime import datetime
import json


def rec(kind, payload, ts="2026-09-04T09:38:28.000Z", **top):
    return json.dumps({"timestamp": ts, "type": kind, "payload": payload, **top}) + "\n"

META = rec("session_meta", {"id": "c1", "cwd": "/checkout", "originator": "codex-tui",
                            "thread_source": "user", "base_instructions": {"text": "B" * 50}})

CTX = rec("turn_context", {"model": "gpt-5.6-sol", "effort": "high", "cwd": "/checkout"})

USER = rec("response_item", {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "please do x"}]})

ASSIST = rec("response_item", {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "done?"}]})

CALL = rec("response_item", {"type": "custom_tool_call", "call_id": "call_1", "name": "shell",
                             "input": "just test"})

OUT = rec("response_item", {"type": "custom_tool_call_output", "call_id": "call_1", "output": "o" * 30})


def exec_command_call(call_id, cmd, ts="2026-09-04T09:38:28.000Z"):
    return rec("response_item", {"type": "function_call", "call_id": call_id,
                                 "name": "exec_command", "arguments": json.dumps({"cmd": cmd})}, ts)


def count(total_in, last_in=None, null=False, ts="2026-09-04T09:38:45.000Z"):
    if null:
        return rec("event_msg", {"type": "token_count", "info": None}, ts)
    usage = {"input_tokens": last_in or total_in, "cached_input_tokens": 0,
             "cache_write_input_tokens": 0, "output_tokens": 5, "reasoning_output_tokens": 1,
             "total_tokens": total_in + 5}
    return rec("event_msg", {"type": "token_count", "info": {
        "total_token_usage": dict(usage, input_tokens=total_in), "last_token_usage": usage,
        "model_context_window": 258400}}, ts)


def record(resp, inp=20196, cached=11904):
    return rec("token_usage_record", {"response_id": resp, "usage": {
        "input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
        "output_tokens": 395, "reasoning_output_tokens": 149}})


def chunk(wall, session=None, exit_code=None, output=""):
    item = {"chunk_id": "c0", "wall_time_seconds": wall}
    if session is not None:
        item["session_id"] = session
    if exit_code is not None:
        item["exit_code"] = exit_code
    item.update({"original_token_count": 0, "output": output})
    return json.dumps(item)


def exec_script(call_id, script, ts):
    return rec("response_item", {"type": "custom_tool_call", "call_id": call_id, "name": "exec",
                                 "input": script}, ts)


def exec_output(call_id, ts, *blocks):
    if len(blocks) == 1 and blocks[0].startswith("Script running"):
        output = blocks[0]
    else:
        output = [{"type": "input_text", "text": block} for block in blocks]
    return rec("response_item", {"type": "custom_tool_call_output", "call_id": call_id,
                                 "output": output}, ts)


def wait_call(call_id, cell, ts):
    return rec("response_item", {"type": "function_call", "call_id": call_id, "name": "wait",
                                 "arguments": json.dumps({"cell_id": cell, "yield_time_ms": 25000})}, ts)


def wait_output(call_id, ts, *blocks):
    return rec("response_item", {"type": "function_call_output", "call_id": call_id,
                                 "output": [{"type": "input_text", "text": b} for b in blocks]}, ts)

DONE = "Script completed\nWall time 0.4 seconds\nOutput:\n"

RUNNING = "Script running with cell ID {}\nWall time 31.0 seconds\nOutput:\n"


def streamed_cell_slices():
    """Two index runs over yielded cells that stream their call's own output: cell 5
    stays open across the split, then later calls reuse it (c4 abandons c3's cell)."""
    sleep = 'text(await tools.exec_command({cmd:"sleep 300","yield_time_ms":1000}));'
    def streamed(call_id, ts):
        return rec("response_item", {"type": "custom_tool_call_output", "call_id": call_id,
                                     "name": "exec", "output": "progress 1"}, ts)
    before = [
        exec_script("c1", sleep, "2026-09-04T10:00:00.000Z"),
        exec_output("c1", "2026-09-04T10:00:31.000Z", RUNNING.format(5)),
        streamed("c1", "2026-09-04T10:00:31.500Z"),
        wait_call("w1", "5", "2026-09-04T10:00:32.000Z"),
        wait_output("w1", "2026-09-04T10:00:45.000Z",
                    "Script running with cell ID 5\nWall time 13.0 seconds\nOutput:\n"),
    ]
    after = [
        streamed("c1", "2026-09-04T10:00:46.000Z"),
        wait_call("w2", "5", "2026-09-04T10:00:47.000Z"),
        wait_output("w2", "2026-09-04T10:01:45.000Z", "Script completed\nWall time 58.0 seconds\nOutput:\n",
                    chunk(1.0, session=9)),
        exec_script("c2", 'text(await tools.write_stdin({session_id:9,chars:""}));', "2026-09-04T10:02:00.000Z"),
        exec_output("c2", "2026-09-04T10:02:00.300Z", DONE, chunk(0.00001, exit_code=0)),
        exec_script("c3", sleep, "2026-09-04T10:03:00.000Z"),
        exec_output("c3", "2026-09-04T10:03:31.000Z", RUNNING.format(5)),
        streamed("c3", "2026-09-04T10:03:32.000Z"),
        exec_script("c4", 'text(await tools.exec_command({cmd:"just test"}));', "2026-09-04T10:04:00.000Z"),
        exec_output("c4", "2026-09-04T10:04:31.000Z", RUNNING.format(5)),
        streamed("c4", "2026-09-04T10:04:32.000Z"),
        wait_call("w3", "5", "2026-09-04T10:04:40.000Z"),
        wait_output("w3", "2026-09-04T10:05:00.000Z", "Script completed\nWall time 29.0 seconds\nOutput:\n"),
    ]
    return before, after


def fn_call(call_id, name, arguments, ts):
    return rec("response_item", {"type": "function_call", "call_id": call_id, "name": name,
                                 "arguments": json.dumps(arguments)}, ts)


def fn_output(call_id, text, ts):
    return rec("response_item", {"type": "function_call_output", "call_id": call_id,
                                 "output": text}, ts)


def exited(code):
    return ("Chunk ID: a\nWall time: 0.1 seconds\nProcess exited with code "
            f"{code}\nOriginal token count: 1\nOutput:\n")


def running(session):
    return ("Chunk ID: a\nWall time: 0.1 seconds\nProcess running with session ID "
            f"{session}\nOriginal token count: 1\nOutput:\n")


def exec_end(call_id, exit_code, secs, ts, process_id="1"):
    return rec("event_msg", {"type": "exec_command_end", "call_id": call_id,
                             "process_id": process_id, "exit_code": exit_code,
                             "duration": {"secs": secs, "nanos": 0}}, ts)


def call_row(rows, call_id):
    return [row for row in rows if row["table"] == "tool_calls" and row["call_id"] == call_id][-1]


def commands_of(rows):
    found = {}
    for row in rows:
        if row["table"] == "tool_commands":
            found[row["command_id"]] = row
    return found

T0, T1, T2, T3 = ("2026-05-04T10:00:00.000Z", "2026-05-04T10:00:02.000Z",
                  "2026-05-04T10:00:03.000Z", "2026-05-04T10:00:09.000Z")


def at(timestamp):
    return int(datetime.fromisoformat(timestamp).timestamp() * 1000)


def command_item(item_id, exit_code, started, completed, process_id="100", times=True):
    payload = {"type": "item_completed", "thread_id": "t", "turn_id": "u",
               "item": {"type": "CommandExecution", "id": item_id, "process_id": process_id,
                        "status": "completed" if exit_code == 0 else "failed",
                        "exit_code": exit_code}}
    if times:
        payload.update(started_at_ms=at(started), completed_at_ms=at(completed))
    return rec("event_msg", payload, completed)


def tool_item(kind, status, ts):
    return rec("event_msg", {"type": "item_completed", "thread_id": "t", "turn_id": "u",
                             "item": {"type": kind, "id": "i", "status": status}}, ts)


def meta(thread, **payload):
    return rec("session_meta", {"id": thread, "cwd": "/checkout", **payload})
