"""Normalized declarations from the pinned HQ decoder."""

import json
from pathlib import Path

DECLARATIONS = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "harness-declarations.json").read_text())
