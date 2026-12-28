#!/usr/bin/env python3
"""Build settled historical health snapshots in scratch and count coloured cells."""

import argparse
from collections import Counter
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'src'),str(ROOT/'vendor/ops')]
from obs.harness import metadata
from obs import state
from obs.views import calendar
from obs.dashboard import health_view, snapshot
from obs.index import db

COLOURED=('high','low','far_high','far_low')
ROOT_COUNTS="""
WITH chosen AS (
  SELECT s.*, ROW_NUMBER() OVER (PARTITION BY harness, session_id
    ORDER BY start_ms IS NULL, start_ms, file_id) AS rank
  FROM sessions s WHERE superseded_by IS NULL
)
SELECT harness, entrypoint, interactive, COUNT(*) AS roots
FROM chosen WHERE rank=1 AND parent_session IS NULL AND start_ms >= ? AND start_ms <= ?
GROUP BY harness, entrypoint, interactive ORDER BY harness, entrypoint, interactive
"""


def colour_counts(health):
    cells=[cell for row in health['rows'] for cell in row['cells'].values()]
    cells += [hook[name] for hook in health['hooks'] for name in ('blocked_share','hook_ms')]
    counts=Counter(cell['state'] for cell in cells)
    return {key:counts[key] for key in COLOURED}


def _index_hash(state_dir):
    with (state_dir/'index.sqlite').open('rb') as handle:
        return hashlib.file_digest(handle,'sha256').hexdigest()


def calibrate(state_dir, out_dir, now_ms, days, env, end_day=None):
    declarations = metadata.declarations(env, Path(__file__).resolve().parents[1])
    state_dir,out_dir=Path(state_dir).resolve(),Path(out_dir).resolve()
    if out_dir.is_relative_to(state_dir):
        raise ValueError('calibration output must be outside the input state directory')
    if days<1:
        raise ValueError('days must be positive')
    tz=calendar.zone(env)
    now=dt.datetime.fromtimestamp(now_ms/1000,tz)
    last=end_day or now.date()
    if end_day is None and now.time()<dt.time(18):
        last-=dt.timedelta(days=1)
    if dt.datetime.combine(last,dt.time(18),tzinfo=tz).timestamp()*1000>now_ms:
        raise ValueError('end day has not yet reached 18:00 in the dashboard zone')
    out_dir.mkdir(mode=0o700,parents=True,exist_ok=False)
    digest=_index_hash(state_dir)
    report={'complete':False,'state_dir':str(state_dir),'index_sha256':digest,'tz':str(tz),
            'observation_ms':now_ms,'settled_only':True,'health_tables_only':True,
            'method':'24h health at local 18:00; rows counts nonempty harness/model cohorts; '
                     'sessions sums current roots; lifetime attributes only when every tree end_ms is at/before cutoff',
            'days':[]}
    target=out_dir/'calibration.json'
    target.write_text(json.dumps(report,indent=2)+'\n')
    conn=db.open_index_readonly(state_dir)
    try:
        data_version=conn.execute('PRAGMA data_version').fetchone()[0]
        for offset in range(days-1,-1,-1):
            day=last-dt.timedelta(days=offset)
            at=int(dt.datetime.combine(day,dt.time(18),tzinfo=tz).timestamp()*1000)
            started=time.perf_counter()
            tables,failed=snapshot.health_tables(conn,at,tz,env,settled_only=True, declarations=declarations)
            if failed:
                raise ValueError(f"{day}: failed health tables: {failed}")
            snap={'host':socket.gethostname(),'built_at_ms':at,'tz':str(tz),
                  'measures':snapshot.measures(declarations),'tables':tables}
            encoded=json.dumps(snap,separators=(',',':'))+'\n'
            day_dir=out_dir/day.isoformat()
            day_dir.mkdir()
            (day_dir/'health-facts.json').write_text(encoded)
            health=health_view.health(snap,'24h')
            omitted=snap['tables']['health_sessions']['unsettled_starts']
            cursor=conn.execute(ROOT_COUNTS,(at-86400000,at))
            counts=[dict(zip(('harness','entrypoint','interactive','roots'),r)) for r in cursor]
            item={'day':day.isoformat(),'at_ms':at,'rows':len(health['rows']),
                  'sessions':sum(r['sessions'] for r in health['rows']),
                  'coloured':colour_counts(health),
                  'unsettled_roots':sum(at-86400000<=start<=at for start in omitted),
                  'unsettled_rollup_roots':len(omitted),'root_counts':counts,
                  'seconds':round(time.perf_counter()-started,3),'health_bytes':len(encoded.encode())}
            report['days'].append(item)
            target.write_text(json.dumps(report,indent=2)+'\n')
            print(f"{day}: rows={item['rows']} coloured={sum(item['coloured'].values())} "
                  f"unsettled={item['unsettled_roots']} seconds={item['seconds']}",file=sys.stderr,flush=True)
        if conn.execute('PRAGMA data_version').fetchone()[0]!=data_version or _index_hash(state_dir)!=digest:
            raise ValueError('input index changed during calibration; rerun on a fixed copy')
    finally:
        conn.close()
    report['complete']=True
    target.write_text(json.dumps(report,indent=2)+'\n')
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir',type=Path,help='read-only index input (default: live obs state)')
    parser.add_argument('--out',type=Path,required=True,help='new scratch directory outside the input state')
    parser.add_argument('--days',type=int,default=14)
    parser.add_argument('--now-ms',type=int,help='fixed observation time (default: now)')
    parser.add_argument('--end-day',type=dt.date.fromisoformat,help='last local date; each cutoff is 18:00')
    args=parser.parse_args(argv)
    if args.days<1:
        parser.error('--days must be positive')
    report=calibrate(state.state_dir(args),args.out,args.now_ms if args.now_ms is not None else time.time_ns()//1000000,
                     args.days,os.environ,args.end_day)
    print(json.dumps(report,indent=2))
    return 0


if __name__=='__main__':
    sys.exit(main())
