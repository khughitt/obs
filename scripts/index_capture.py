#!/usr/bin/env python3
"""Freeze a declared discovery selection and side inputs on persistent scratch storage.

The selection JSON holds roots, normalized discover file rows, and optional side_inputs
({path, format: sqlite|bytes}). It is data from the pinned producer, never a native parser.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from obs.pilots import index_cutover


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selection', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--storage-root', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(index_cutover.capture(args.selection, args.output, args.storage_root), sort_keys=True))


if __name__ == '__main__':
    main()
