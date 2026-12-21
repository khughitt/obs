"""Read a bounded Claude Code prefix in a short-lived isolated decoder process."""

from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PIN = "404046b4487d36dbd72b37c24e959e7d133e1feb"
LIMIT = 32 * 1024 ** 2
SUFFIX = " (file state is current in your context — no need to Read it back)"


def _millis(item):
    return round(datetime.fromisoformat(item["at"]).timestamp() * 1000)


def _native_link(request, header, call, result):
    # Match the pinned indexer's response identity on this exact tool-use line.
    response = call.get("requestId") or call["message"].get("id")
    if (header["identity_basis"] not in ("file_name", "session_id", "agent_id")
            or header["session"] != request["session"] or header["parent"] != request["parent"]
            or response != request["response"]):
        return False
    session = header["parent"] or header["session"]
    return all(row.get("sessionId") == session and row.get("agentId") == header["agent"] for row in (call, result))


def _pair(request, items, header, native, missing):
    if len(items) != 2:
        return "incomplete"
    call, result = items
    if (call.get("synthetic") or not _native_link(request, header, native[call["line"]], native[result["line"]])
            or "copy" in call or "copy" in result or call["role"] != "tool_call" or result["role"] != "tool_output"
            or call["call"]["peer"] != result["ref"] or result["call"]["peer"] != call["ref"]
            or result["call"].get("is_error") or call["call"]["tool"] != request["tool"]
            or call["session"] != request["session"] or result["session"] != call["session"]
            or call["line"] < 1 or result["line"] <= call["line"]
            or _millis(call) != request["start"] or _millis(result) != request["end"]):
        return "incomplete"
    # A response may contain later text fragments. Attribute only factors
    # shared by the tool-use fragment and its indexed turn.
    factors = {"model": (call.get("model") or {}).get("value"), "effort": native[call["line"]].get("effort")}
    for field, value in factors.items():
        if value is None or request[field] is None:
            missing.add(field)
        elif value != request[field]:
            return "incomplete"
    params = json.loads(call["text"])
    path = params["file_path"]
    if path != request["path"]:
        return "incomplete"
    messages = [f"The file {path} has been updated successfully."]
    if request["tool"] == "Write":
        messages.append(f"File created successfully at: {path}")
    if result.get("text") not in messages + [m + SUFFIX for m in messages]:
        return "incomplete"
    if request["digest"]:
        if request["tool"] == "Write":
            content = params["content"].encode()
        elif request["tool"] == "Edit" and request["base"] is not None:
            base = bytes.fromhex(request["base"])
            old = params["old_string"].encode()
            if not old or base.find(old) < 0 or base.find(old) != base.rfind(old):
                return "incomplete"
            content = base.replace(old, params["new_string"].encode(), 1)
        else:
            return "unsupported"
        if sha256(content).hexdigest() != request["digest"]:
            return "no-match"
    return [call["line"], result["line"]]


def _worker(jobs):
    root = Path(__file__).resolve().parents[3] / ".cache" / "harness-evidence" / PIN
    if (root / "harness_evidence" / "REVISION").read_text().strip() != PIN:
        return "unavailable"
    sys.path.insert(0, str(root))
    from harness_evidence.lines import decode, lines as source_lines
    from harness_evidence.records import Place, claude_read

    lines, missing = [], set()
    if sum(job["size"] for job in jobs) > LIMIT:
        return "incomplete"
    for job in jobs:
        path = Path(job["path"])
        with path.open("rb") as stream:
            raw = stream.read(job["size"])
        if len(raw) != job["size"] or sha256(raw).hexdigest() != job["digest"]:
            return "incomplete"
        result = claude_read(Place("claude-code", "claude", None, "explicit", path.name, path), len(raw), data=raw)
        if result.unparsed:
            return "incomplete"
        pairs = defaultdict(list)
        for item in result.records:
            if "call" in item and item.get("copy") != "request_blob":
                pairs[item["call"]["id"]].append(item)
        needed = {item["line"] for req in job["requests"] for item in pairs[req["call"]]}
        native = {line.number: decode(line) for line in source_lines(raw, len(raw)) if line.number in needed}
        for request in job["requests"]:
            answer = _pair(request, pairs[request["call"]], result.header, native, missing)
            if isinstance(answer, str):
                return answer
            lines.append(answer)
    return {"lines": lines, "missing": sorted(missing)}


def verify(jobs, seconds):
    """Return line numbers and missing factor names or a closed reason. subprocess.run kills and reaps on timeout."""
    if seconds <= 0.1:
        return "timeout"
    try:
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve())],
                                    input=json.dumps(jobs).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=seconds - 0.1, cwd=home, env={"HOME": home, "PATH": os.defpath})
        return json.loads(result.stdout) if result.returncode == 0 else "incomplete"
    except subprocess.TimeoutExpired:
        return "timeout"
    except (ValueError, OSError):
        return "unavailable"


if __name__ == "__main__":
    try:
        answer = _worker(json.load(sys.stdin))
    except (OSError, ImportError):
        answer = "unavailable"
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        answer = "incomplete"
    print(json.dumps(answer))
