import os
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from obs.dashboard import snapshot
from support.subprocess_env import subprocess_env
from support.usage_snapshot_fixture import tables as usage_tables

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "src/obs/dashboard/page"

# The static page owns these sections of the shared snapshot.
PAGE_SECTIONS = (
    "attention", "spend", "cost_per_task", "tool_failures", "friction", "loops",
    "tests", "ci", "sessions", "tasks", "context", "skills", "coverage", "outcomes", "usage_trend",
    "lore_context",
)


class Page(unittest.TestCase):
    def test_pages_load_their_scripts_in_order(self):
        scripts = lambda name: re.findall(r'<script src="([^"]+)"', (PAGE / name).read_text())
        self.assertEqual(scripts("index.html"), ["snapshot.js", "aggregate.js", "app.js"])
        self.assertEqual(scripts("test.html"), ["snapshot.js", "aggregate.js", "aggregate.test.js"])
        self.assertIn('href="app.css"', (PAGE / "index.html").read_text())

    def test_scripts_parse(self):
        with tempfile.TemporaryDirectory() as home:
            env = subprocess_env(home)
            for name in ("aggregate.js", "aggregate.test.js", "app.js"):
                result = subprocess.run(["node", "--check", str(PAGE / name)],
                                        capture_output=True, text=True, env=env)
                self.assertEqual(result.returncode, 0, name + result.stderr)

    def test_the_tools_panel_says_where_failure_labels_are(self):
        app = (PAGE / "app.js").read_text()
        self.assertNotIn("are not classified yet", app)
        self.assertIn("Each failed call's mode and kind, where a rule recognised one, are in its session's "
                      "failed calls.", app)

    def test_every_page_section_is_rendered(self):
        app = (PAGE / "app.js").read_text()
        for name in PAGE_SECTIONS:
            self.assertIn(f'section("{name}"', app, name)

    def test_every_page_section_table_is_read_by_the_page(self):
        app = (PAGE / "app.js").read_text() + (PAGE / "aggregate.js").read_text()
        for name in PAGE_SECTIONS:
            for table in snapshot.SECTIONS[name].get("tables", ()):
                self.assertIn(f'"{table}"', app, f"{name}: {table}")

    def test_whole_task_stages_table_caps_at_fifty_rows_and_preserves_task_detail(self):
        script = r"""
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path"), assert = require("node:assert/strict");
const dir = process.argv[1];

class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.className = "";
    this.listeners = {};
    this.children = [];
    this.textContent = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(k, fn) { this.listeners[k] = fn; }
  append(...items) {
    for (const item of items) {
      this.children.push(item instanceof FakeNode ? item : Object.assign(new FakeNode("#text"), {textContent: String(item)}));
    }
  }
  replaceChildren(...items) {
    this.children = [];
    this.append(...items);
  }
  text() {
    if (this.tag === "#text") return this.textContent;
    return this.children.map((c) => c.text()).join("");
  }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.children) if (c instanceof FakeNode) c.findAll(pred, out);
    return out;
  }
}

const header = new FakeNode("header"), main = new FakeNode("main");
const listeners = {};
const stageRows = [];
for (let i = 0; i < 65; i++) {
  const taskId = i < 60 ? `demo-${String(i + 1).padStart(6, "0")}` : "demo-000060";
  stageRows.push([taskId, "demo", "2026-09-25", "whole", `stage-${i}`, 1, 0, i + 1, (i + 1) * 100, 10, 0.25, 0.5]);
}
const sections = {};
for (const name of ["attention", "spend", "cost_per_task", "tool_failures", "friction", "loops",
                    "tests", "ci", "sessions", "tasks", "context", "skills", "coverage", "outcomes"]) {
  sections[name] = {status: "ok", waiting_on: [], evidence: {tokens: "observed"}};
}
const snapshot = {
  schema: 2, host: "fixture", tz: "UTC", built_at_ms: 1758800000000,
  window: {days: 30, first_day: "2026-08-27", today: "2026-09-25"},
  index: {last_complete_run_ms: 1758800000000},
  sections, measures: ["tokens", "tool_calls", "tool_errors", "failed_calls", "truncated_outputs"].map((measure) =>
    ({harness: "claude-code", measure, available: true, waiting_on: [], reason: null})),
  attention: {drift: {status: "ok", published_at_ms: 1758800000000, stale_after_ms: 120000, entries: []}},
  tables: {
    usage: {columns: ["day", "project", "harness", "model", "turns", "context_tokens", "cached_tokens", "uncached_tokens", "output_tokens"],
            rows: [["2026-09-25", "demo", "claude-code", "m1", 2, 100, 20, 80, 20]]},
    task_usage: {columns: ["day", "project", "harness", "model", "task", "stage", "session", "turns", "uncached_tokens", "output_tokens"],
                 rows: [["2026-09-25", "demo", "claude-code", "m1", "demo-000001", "impl", "claude-code:s1", 1, 100, 50],
                        ["2026-09-25", "demo", "claude-code", "m1", "demo-000060", "impl", "claude-code:s1", 2, 500, 100]]},
    task_stages: {columns: ["task", "project", "closed_day", "scope", "stage", "visits", "back_edges", "turns",
                            "uncached_tokens", "output_tokens", "subagent_share", "wall_hours"],
                  rows: stageRows},
    task_diagnostics: {columns: ["day", "project", "harness", "kind", "task", "tasks", "session", "count", "turns"], rows: []},
    tasks: {columns: ["task", "project", "title", "status", "size", "complexity", "process", "closed_day", "flags"],
            rows: [["demo-000001", "demo", "First task", "done", "s", "low", "direct", "2026-09-25", ["unattributed_turns"]],
                   ["demo-000060", "demo", "Tail task", "done", "s", "low", "direct", "2026-09-25", ["concurrent_tasks"]]]},
    tools: {columns: ["day", "project", "harness", "model", "tool", "calls", "errors", "cut", "cut_known"],
            rows: [["2026-09-25", "demo", "claude-code", "m1", "Bash", 40, 2, 3, 40],
                   ["2026-09-25", "demo", "claude-code", "m1", "Read", 5, 1, 0, 0]]},
    failed_calls: {columns: ["at_ms", "day", "project", "harness", "session", "model", "tool", "mode", "kind"], rows: []},
    sessions: {columns: ["session", "project", "harness", "model_first", "parent", "subagent", "start_ms", "end_ms",
                         "start_day", "active_seconds", "interruptions", "compactions", "stalls", "questions",
                         "questions_with_rec", "rec_accepted", "turn_one_context", "transcript", "tasks"], rows: []},
    skills: {columns: ["day", "project", "harness", "model", "skill", "kind", "calls"], rows: []},
    coverage: {columns: ["harness", "project", "sessions", "effort_known", "effort_unknown", "missing_files",
                          "unowned_responses", "unowned_calls", "unowned_skill_calls"], rows: []},
    recurrences: {columns: ["task_id", "project", "title", "every", "last_done", "due", "days_overdue", "status"], rows: [],
                  stale_records: 2},
    revisits: {columns: ["task_id", "project", "title", "defer", "days_elapsed", "open_dependents",
                         "parent", "claimed_waiting_on", "claimed_reason"],
               rows: [["demo-000071", "demo", "Reassess", "2026-09-21", 4, 2, "demo-000069", "agent", "dependency"]],
               stale_records: 0},
    doc_findings: {columns: ["owner", "project", "state", "owner_status", "review_task", "first_recorded", "days_unresolved", "findings", "finding"], rows: [],
                   min_days: 30, stale_records: 0},
    long_doing: {columns: ["task_id", "project", "title", "status", "root_status", "size", "observed_age_days",
                           "tier_floor_days", "age_over_floor", "observed_days_since_tree_session",
                           "claimed_waiting_on", "claimed_reason", "depends_closed", "open_children",
                           "not_before_passed", "no_start", "done_on_branch", "inferred_shape"],
                 rows: [["demo-000070", "demo", "Parked task", "doing", "doing", "s", 9, 3, 3, null,
                         "user", "review", null, null, null, 0, 0, "user-wait"]]},
    outcomes: {columns: ["factor", "measure", "scope", "stratum", "value", "attributed", "total", "n", "mean", "suppressed", "suppressed_reason"], rows: []},
    outcomes_retained: {columns: ["factor", "method", "value", "artifact", "total", "attributed", "several", "unknown", "mixed", "incomplete_unresolved", "incomplete_uncleared"], rows: []},
    outcomes_cross: {columns: ["factor", "value", "artifact", "total", "agree", "write_unavailable", "contradicted", "claim_unavailable"], rows: []},
    outcomes_measures: {columns: ["measure", "name", "value", "scope", "unvalidated"], rows: []},
    outcomes_coverage: {columns: ["part", "name", "value"], rows: []},
    outcomes_windows: {columns: ["scope", "measures", "label"], rows: []},
  },
};

const sandbox = {
  Node: FakeNode,
  URLSearchParams,
  location: {hash: ""},
  navigator: {},
  document: {
    getElementById: (id) => (id === "header" ? header : main),
    createElement: (tag) => new FakeNode(tag),
    createElementNS: (_ns, tag) => new FakeNode(tag),
  },
  addEventListener: (k, fn) => { listeners[k] = fn; },
};
// The tables above are written row by row; the file carries each as packed columns.
const pack = ({rows, ...rest}) =>
  ({...rest, count: rows.length, data: rest.columns.map((_, i) => rows.map((row) => row[i]))});
for (const [name, table] of Object.entries(snapshot.tables)) snapshot.tables[name] = pack(table);
sandbox.window = sandbox;
sandbox.OBS_SNAPSHOT = snapshot;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(dir, "aggregate.js"), "utf8"), sandbox, {filename: "aggregate.js"});

let taskUsageGroupCalls = 0;
const origGroupBy = sandbox.ObsAggregate.groupBy;
sandbox.ObsAggregate.groupBy = function (rowsIn, keys) {
  if (keys.length === 1 && keys[0] === "task") taskUsageGroupCalls += 1;
  return origGroupBy.call(this, rowsIn, keys);
};

vm.runInContext(fs.readFileSync(path.join(dir, "app.js"), "utf8"), sandbox, {filename: "app.js"});

assert.equal(taskUsageGroupCalls, 1, "costPerTask should group spent.rows by task once");
assert.equal(sandbox.OBS_SNAPSHOT.tables.task_stages.count, 65);

// Attention says how old a finding must be, and when records predate a list's evidence.
const attention = main.findAll((n) => n.tag === "section" && n.attrs.id === "attention")[0];
const headings = attention.findAll((n) => n.tag === "h3").map((n) => n.text());
assert.ok(headings.some((t) => t.includes("recorded by a review 30 days or more ago")), JSON.stringify(headings));
assert.ok(headings.some((t) => t.startsWith("Elapsed deferrals")), JSON.stringify(headings));
const revisits = attention.findAll((n) => n.tag === "table")
  .find((t) => t.findAll((n) => n.tag === "th").some((h) => h.text() === "open dependents"));
assert.deepEqual(revisits.findAll((n) => n.tag === "td").map((n) => n.text()),
                 ["demo-000071", "Reassess", "2026-09-21", "4", "2", "demo-000069", "agent", "dependency"]);
const longHeading = headings.find((t) => t.startsWith("Long in doing"));
assert.ok(longHeading, JSON.stringify(headings));
const longTable = attention.findAll((n) => n.tag === "table")
  .find((t) => t.findAll((n) => n.tag === "th").some((h) => h.text() === "shape (inferred)"));
assert.ok(longTable, "the long-doing table names its inferred column");
const longHeaders = longTable.findAll((n) => n.tag === "th").map((n) => n.text());
assert.deepEqual(longHeaders, ["task", "project", "title", "status", "status on main", "size",
                               "age over floor (observed)", "days since tree session (observed)",
                               "waiting on (claimed)", "reason (claimed)", "shape (inferred)"]);
const longCells = longTable.findAll((n) => n.tag === "tbody")[0].findAll((n) => n.tag === "td").map((n) => n.text());
assert.deepEqual(longCells, ["demo-000070", "demo", "Parked task", "doing", "doing", "s", "3", "–",
                             "user", "review", "user-wait"]);
const staleNotes = attention.findAll((n) => n.tag === "p" && n.className === "stale").map((n) => n.text());
assert.deepEqual(staleNotes.filter((t) => t.includes("indexed before")),
                 ["Missed recurrences: 2 task records in the index were indexed before this list's evidence " +
                  "(a held or failed re-read), so the list may leave them out."]);

// A tool's cut cell shows cuts over the calls with a reading, and a dash when none has one.
const toolSection = main.findAll((n) => n.tag === "section" && n.attrs.id === "tool_failures")[0];
const toolRows = toolSection.findAll((n) => n.tag === "tbody")[0].findAll((n) => n.tag === "tr")
  .map((r) => r.findAll((n) => n.tag === "td").map((n) => n.text()));
assert.deepEqual(toolRows.map((r) => [r[0], r[4]]), [["Bash", "3/40"], ["Read", "–"]]);

const costSection = main.findAll((n) => n.tag === "section" && n.attrs.id === "cost_per_task")[0];
const tables = costSection.findAll((n) => n.tag === "table");
const stagesTable = tables[1];
const stageBodyRows = stagesTable.findAll((n) => n.tag === "tbody")[0].findAll((n) => n.tag === "tr");
assert.equal(stageBodyRows.length, 50);
assert.equal(stageBodyRows[0].findAll((n) => n.tag === "td")[2].text(), "stage-0");
assert.equal(stageBodyRows[49].findAll((n) => n.tag === "td")[2].text(), "stage-49");

const notes = costSection.findAll((n) => n.tag === "p").map((n) => n.text());
assert.ok(notes.some((t) => t.includes("50") && t.includes("65") && t.includes("15") && t.includes("omitted")),
          `expected displayed/omitted count note in ${JSON.stringify(notes)}`);

const staleNote = costSection.findAll((n) => n.tag === "p" && n.className === "stale")[0].text();
assert.ok(staleNote.indexOf("demo-000060") < staleNote.indexOf("demo-000001"),
          `expected higher-spend flagged task first in ${staleNote}`);

// Clicking the first row's task link opens task detail; navigating to demo-000060 shows all 6 of its stage rows (59..64).
const firstLink = stageBodyRows[0].findAll((n) => n.tag === "a")[0];
firstLink.listeners.click({preventDefault() {}});
assert.equal(sandbox.location.hash, "span=7&task=demo-000001");
sandbox.location.hash = "#span=7&task=demo-000060";
listeners.hashchange();

const detailSection = main.findAll((n) => n.tag === "section" && n.attrs.id === "task")[0];
const detailStagesTable = detailSection.findAll((n) => n.tag === "table")[1];
const detailStageRows = detailStagesTable.findAll((n) => n.tag === "tbody")[0].findAll((n) => n.tag === "tr");
assert.equal(detailStageRows.length, 6);
assert.deepEqual(detailStageRows.map((r) => r.findAll((n) => n.tag === "td")[1].text()),
                 ["stage-59", "stage-60", "stage-61", "stage-62", "stage-63", "stage-64"]);

// Empty pending provenance keeps the unavailable section understandable.
snapshot.sections.loops = {status: "pending", waiting_on: [], evidence: {episodes: "inferred"}};
listeners.hashchange();
const loops = main.findAll((n) => n.tag === "section" && n.attrs.id === "loops")[0];
assert.equal(loops.findAll((n) => n.className === "pending")[0].text(), "Not measured yet.");
assert.ok(!loops.text().includes("waiting on"));

// With 50 or fewer stage rows, no omitted note is shown.
snapshot.tables.task_stages = pack({columns: snapshot.tables.task_stages.columns, rows: stageRows.slice(0, 50)});
sandbox.location.hash = "#span=7";
listeners.hashchange();
const costAtCap = main.findAll((n) => n.tag === "section" && n.attrs.id === "cost_per_task")[0];
assert.ok(!costAtCap.findAll((n) => n.tag === "p").some((n) => n.text().includes("omitted")));

// A snapshot without the trend tables still renders and asks for a rebuild.
const oldTrends = main.findAll((n) => n.tag === "section" && n.attrs.id === "usage_trend")[0];
assert.ok(oldTrends.text().includes("Rebuild"));
for (const [name, table] of Object.entries(JSON.parse(process.argv[2]))) snapshot.tables[name] = pack(table);
snapshot.sections.usage_trend = {status: "ok", waiting_on: [], evidence: {usage: "observed", adjustment: "inferred"}};
sandbox.location.hash = "#span=7&model=m1";
listeners.hashchange();
const trend = main.findAll((n) => n.tag === "section" && n.attrs.id === "usage_trend")[0];
const metric = trend.findAll((n) => n.tag === "select" && n.attrs.id === "usage-metric")[0];
assert.ok(metric, "metric selector exists");
assert.ok(trend.findAll((n) => n.tag === "label").some((n) => n.attrs.for === "usage-metric"));
assert.ok(trend.text().includes("model filter does not apply"));
assert.ok(trend.text().includes("Context growth alone"));
assert.ok(trend.text().includes("partial"));
assert.ok(trend.text().includes("40.0%"));
assert.ok(trend.text().includes("global"));
assert.ok(trend.text().includes("unknown version"));
assert.ok(trend.text().includes("recorded reads/invocations"));
const skillSummary = trend.findAll((n) => n.tag === "details")
  .find((n) => n.text().includes("Distinct recorded skills per session"));
assert.ok(skillSummary, "cohort skill summary renders apart from per-skill rows");
assert.ok(skillSummary.text().includes("2026-09-23"), "a cohort with no recorded skill keeps its summary");
assert.ok(trend.text().includes("No recorded occurrence is not proof of no loading"));
assert.ok(trend.text().includes("claude-code:missing"), "coverage identifies the missing child");
const charts = trend.findAll((n) => n.tag === "svg");
assert.equal(charts.length, 2);
assert.ok(charts[0].attrs["aria-label"].includes("tokens"));
assert.ok(charts[1].attrs["aria-label"].includes("adjusted"));
const meanPaths = charts[0].findAll((n) => n.tag === "path" && n.attrs["data-harness"] === "claude-code");
assert.equal(meanPaths.length, 2, "missing middle day splits the line");
assert.ok(meanPaths.every((n) => !n.attrs.d.includes("L")), "no line crosses the missing day");
assert.ok(charts[0].findAll((n) => n.tag === "circle" && n.attrs["data-harness"] === "codex").length,
          "recorded zero remains a plotted observation");
metric.listeners.change({target: {value: "weighted"}});
assert.ok(sandbox.location.hash.includes("usage_metric=weighted"));
listeners.hashchange();
const unavailable = main.findAll((n) => n.tag === "section" && n.attrs.id === "usage_trend")[0];
assert.ok(unavailable.text().includes("No observed values"));
assert.equal(unavailable.findAll((n) => n.tag === "svg").length, 0);
assert.ok(unavailable.text().includes("weighting_basis_unestablished"));

// Lore context panel renders user-authorized unsupported projection label.
snapshot.sections.lore_context = {status: "ok", waiting_on: [], evidence: {bytes: "observed", verdict: "inferred"}};
snapshot.lore_context = {
  status: "ok", role: "before", receipt_sha256: "306d3e1a12f7576b", captured_at_ms: 1796075000000,
  window: {since_ms: 1794787200000, until_ms: 1795996800000},
  threshold: {bytes: 90000, status: "sealed"},
  projection: {status: "unsupported", decision: "13e6aca2-abea-4b01-8d9c-04e2516dea4e", reason: "expected still firing"},
  cells: [], comparison: null,
};
listeners.hashchange();
const loreSection = main.findAll((n) => n.tag === "section" && n.attrs.id === "lore_context")[0];
assert.ok(loreSection.text().includes("projection unsupported (user-authorized: 13e6aca2-abea-4b01-8d9c-04e2516dea4e)"),
          loreSection.text());
"""
        with tempfile.TemporaryDirectory() as home:
            env = {"PATH": os.environ["PATH"], "HOME": home}
            result = subprocess.run(["node", "-e", script, str(PAGE), json.dumps(usage_tables())], capture_output=True,
                                    text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
