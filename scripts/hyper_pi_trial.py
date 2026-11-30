#!/usr/bin/env python3
"""Validate or report an explicit private Hyper/Pi evidence snapshot."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from obs import state
from obs.decoder import DecoderError
from obs.index.db import open_index_readonly
from obs.pilots.hyper_trial import load_dataset
from obs.reports.hyper_trial import build, render


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--validate-only", action="store_true")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--pretty", action="store_true")
    args = parser.parse_args(argv)
    try:
        dataset = load_dataset(args.dataset)
        if args.validate_only:
            summary = {"valid": True, "schema_version": dataset["schema_version"],
                       "dataset_sha256": dataset["_dataset_sha256"]}
            print(json.dumps(summary, sort_keys=True) if args.json else "Valid Hyper/Pi v2 dataset")
        else:
            with closing(open_index_readonly(state.state_dir(args))) as conn:
                report = build(conn, dataset)
            print(json.dumps(report, sort_keys=True, allow_nan=False) if args.json else render(report))
    except (ValueError, DecoderError, sqlite3.Error) as error:
        print(f"Hyper/Pi report: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
