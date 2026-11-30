"""A copy of an index made with SQLite's backup API, beside copies of the published views."""
from pathlib import Path
import sqlite3

PUBLISHED = ("findings.json", "drift.json", "spend-signals.json", "spend-baseline.json")


def copy_index(state_dir: Path, target: Path) -> None:
    """Back up state_dir/index.sqlite into target with the backup API, plus the published views."""
    source = state_dir / "index.sqlite"
    if not source.is_file():
        raise ValueError(f"no index in {state_dir}")
    target.mkdir(parents=True)
    live = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    copy = sqlite3.connect(target / "index.sqlite")
    try:
        live.backup(copy)
    finally:
        copy.close()
        live.close()
    for name in PUBLISHED:
        if (state_dir / name).is_file():
            (target / name).write_bytes((state_dir / name).read_bytes())
