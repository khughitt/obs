"""Runs dashboard/aggregate.test.js against a fixture snapshot twice: under node --test,
and through test.html's own harness in a vm context with a stand-in window (the browser
path). Node is already required on the host by reconcile's relay listing; a missing node
fails these tests."""

from support.harness_metadata import DECLARATIONS
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from obs.dashboard import snapshot
from support.usage_snapshot_fixture import tables as usage_tables
from support.dashboard_fixtures import (NOW, TZ, add_file, add_session, add_skill, add_turn, mixed, ms,
                                open_fixture)
from dashboard.test_snapshot import DRIFT, LIVE

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "src/obs/dashboard/page"
CHECKS = 22

BROWSER = r"""
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const [dir, fixture] = process.argv.slice(1);
const html = fs.readFileSync(path.join(dir, "test.html"), "utf8");
const inline = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
let out = null;
const sandbox = {document: {getElementById: () => ({set textContent(value) { out = value; }})}};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(inline[0], sandbox);
sandbox.OBS_SNAPSHOT = JSON.parse(fs.readFileSync(fixture, "utf8"));
for (const name of ["aggregate.js", "aggregate.test.js"]) {
  vm.runInContext(fs.readFileSync(path.join(dir, name), "utf8"), sandbox, {filename: name});
}
vm.runInContext(inline[1], sandbox);
process.stdout.write(String(out));
"""


def fixture_snapshot(tmp):
    state = Path(tmp) / "obs"
    conn = open_fixture(state)
    mixed(conn)
    add_skill(conn, 1, "claude-code", "s1", "r1", "k1", ms(2026, 9, 20, 9), "brainstorming")
    # A subagent whose parent never appears in the window.
    add_file(conn, 7, "claude-code")
    add_session(conn, 7, "claude-code", "orphan", "a", ms(2026, 9, 23, 9), ms(2026, 9, 23, 10),
                parent="p-old", subagent=1)
    add_turn(conn, 7, "claude-code", "orphan", "ro1", 1, ms(2026, 9, 23, 9, 5))
    # A missed recurrence and an aged documentation finding in each of two projects; the
    # finding's owner sits in the other project, since the row's project is its review's.
    day = 86_400_000
    for project, other in (("a", "b"), ("b", "a")):
        conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, indexed_at_ms, "
                     "every, last_done_ms, due_ms, evidence_version) VALUES (?, ?, 'done', 'Sweep', 0, 1, "
                     "'7d', ?, ?, 8)", (project, f"{project}-00000r", NOW - 10 * day, NOW - 3 * day))
        for task_id, home in ((f"{project}-00000d", project), (f"{other}-0000o{project}", other)):
            conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, indexed_at_ms, "
                         "evidence_version) VALUES (?, ?, 'todo', 't', 0, 1, 8)", (home, task_id))
        conn.execute("UPDATE task_records SET defer_ms = ?, evidence_version = 10 WHERE task_id = ?",
                     (NOW - 2 * day, f"{project}-00000d"))
        conn.execute("INSERT INTO task_events VALUES (?, 0, ?, 'doc_review', NULL, 'resolution', ?, 'claimed')",
                     (f"{project}-00000d", NOW - 20 * day,
                      json.dumps({"findings": [{"text": "README.md: x", "owner": f"{other}-0000o{project}"}]})))
    (state / "findings.json").write_text(json.dumps(LIVE))
    (state / "drift.json").write_text(json.dumps(DRIFT))
    snap = snapshot.snapshot(conn, state, NOW, 30, TZ,
                              {"XDG_CONFIG_HOME": str(Path(tmp) / "config")}, "fixture", declarations=DECLARATIONS)
    snap["tables"].update(usage_tables())
    conn.close()
    path = Path(tmp) / "snapshot.json"
    # As the page receives it: the file's packed tables, without the script wrapper.
    path.write_text(snapshot.encode(snap)[len(snapshot.PREFIX):-len(snapshot.SUFFIX)])
    return path


class AggregateJs(unittest.TestCase):
    def test_aggregate_checks_under_node_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = fixture_snapshot(tmp)
            result = subprocess.run(
                ["node", "--test", "--test-reporter=tap", str(PAGE / "aggregate.test.js")],
                capture_output=True, text=True, env={"PATH":os.environ["PATH"], "HOME":tmp, "OBS_FIXTURE":str(fixture)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"# pass {CHECKS}", result.stdout)
        self.assertIn("# fail 0", result.stdout)

    def test_the_browser_harness_runs_the_same_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = fixture_snapshot(tmp)
            result = subprocess.run(["node", "-e", BROWSER, str(PAGE), str(fixture)],
                                    capture_output=True, text=True, env={"PATH":os.environ["PATH"], "HOME":tmp})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), CHECKS, result.stdout)
        self.assertTrue(all(line.startswith("pass  ") for line in lines), result.stdout)

    def test_harness_filter_preserves_actual_backend_missing_member_coverage(self):
        from support.usage_trend_fixture import session, DAY, TZ
        from obs.views import calendar
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'obs';conn=open_fixture(state)
            for h,offset in [('claude-code',0),('codex',2)]:
                session(conn,offset+1,'root',harness=h,size=None)
                session(conn,offset+2,'missing',harness=h,parent='root',qualified=False,with_response=False)
            now=DAY+3600000;win=calendar.window(now,30,TZ)
            tables=snapshot.usage_trend_tables(conn,win,now,TZ, DECLARATIONS);conn.close()
            wire=Path(tmp)/'snapshot.js'
            wire.write_text(snapshot.encode({'tables':tables,'window':win,'sections':{'usage_trend':{'status':'ok'}}}))
            script=r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const A = require(process.argv[1]);
const box = {}; vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {window:box});
for (const harness of ['claude-code','codex']) {
  const rows = A.usageTrend(box.OBS_SNAPSHOT, {span:'30',harness}).diagnostics;
  const missing = rows.find((r) => r.reason === 'request_evidence_missing');
  assert.ok(missing, harness);
  assert.equal(missing.harness,harness);
  assert.equal(missing.missing_members[0],harness+':missing');
  assert.ok(rows.some((r) => r.reason === 'token_input_incomplete'));
  assert.ok(rows.some((r) => r.reason === 'unrated_session'));
}
"""
            result=subprocess.run(['node','-e',script,str(PAGE/'aggregate.js'),str(wire)],
                env={'PATH':os.environ['PATH'],'HOME':tmp},capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
