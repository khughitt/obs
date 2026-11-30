#!/usr/bin/env python3
"""Run the approved real-index window on scratch backups, removing copies on equal or void outcomes unless --keep-copies."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from obs.pilots import index_window


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--live-state', type=Path, required=True)
    parser.add_argument('--wait-minutes', type=float, required=True)
    parser.add_argument('--null-only', action='store_true')
    parser.add_argument('--keep-copies', action='store_true')
    args = parser.parse_args()
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME',
        'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'OBS_CLAUDE_PROJECTS', 'OBS_CODEX_SESSIONS', 'OBS_AGY_BRAIN', 'TT_LOG')
           if key in os.environ}
    def stopped(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)
    result = index_window.run(args.manifest, args.output, args.live_state, env,
                              wait_minutes=args.wait_minutes, null_only=args.null_only,
                              keep_copies=args.keep_copies)
    print(json.dumps({'status': result['status'], 'elapsed_seconds': result['elapsed_seconds'],
                      'result': str(args.output / 'result.json')}))
    return 0 if result['status'] in ('equal', 'null_equal') else 1


if __name__ == '__main__':
    raise SystemExit(main())
