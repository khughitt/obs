"""Put the isolated HQ registry on a test subprocess's PATH."""

import os
import json
from pathlib import Path


def hq_path(path: str = os.defpath) -> str:
    fixture = Path(__file__).resolve().parents[1] / "fixtures/hq-homes"
    return f"{fixture}{os.pathsep}{path}" if path else str(fixture)


def registry_command(directory: Path, homes: dict) -> str:
    command = directory / "hq"
    payload = json.dumps({"schema": 1, "homes": homes})
    command.write_text(f"#!/usr/bin/python3\nprint({payload!r})\n")
    command.chmod(0o755)
    return str(directory)
