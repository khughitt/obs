#!/usr/bin/env python3
"""Run the explicitly frozen scratch-pipeline and blind trial comparison."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from obs.pilots import index_cutover


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--old-checkout', type=Path, required=True)
    parser.add_argument('--new-checkout', type=Path, required=True)
    parser.add_argument('--decoder-revision', required=True)
    parser.add_argument('--now-ms', type=int, required=True)
    parser.add_argument('--hostname', required=True)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--worker-timeout', type=int, default=18000)
    parser.add_argument('--job', dest='jobs', action='append',
                        help='side/schedule identifier (for example old/full), or verify')
    args = parser.parse_args()
    result = index_cutover.run(**vars(args))
    print(json.dumps(result, sort_keys=True))
    partial = (args.jobs and 'verify' not in args.jobs and result['status'] == 'incomplete')
    return 0 if result['ok'] or partial else 1


if __name__ == '__main__':
    raise SystemExit(main())
