"""The command-output contract: the failure line, error text and key=value rendering."""

import json
import sys


def render_kv(payload: dict) -> str:
    return " ".join(f"{key}={value}" for key, value in payload.items())


def error_detail(error: BaseException) -> str:
    return "; ".join([str(error), *getattr(error, "__notes__", ())])


def fail(mode: str, kind: str, detail: str) -> int:
    """Print the failure and return 1: the error object under json, a line for a person otherwise."""
    if mode == "json":
        print(json.dumps({"error": {"kind": kind, "detail": detail}}), file=sys.stderr)
    else:
        print(f"obs: {detail}", file=sys.stderr)
    return 1
