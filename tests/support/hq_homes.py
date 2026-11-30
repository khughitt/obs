"""Put the isolated HQ registry on a test subprocess's PATH."""

import os
from pathlib import Path


def hq_path(path: str = os.defpath) -> str:
    fixture = Path(__file__).resolve().parents[1] / "fixtures/hq-homes"
    return f"{fixture}{os.pathsep}{path}" if path else str(fixture)
