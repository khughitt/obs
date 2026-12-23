/* Aggregation checks. The invariants hold for any snapshot: the fixture (run by
   tests/dashboard/test_js.py, under node --test and through test.html's harness) or the
   live snapshot when test.html is opened beside it. The fixture expectations run only on
   the fixture (host "fixture"). */
"use strict";
const inNode = typeof window === "undefined";
const {test} = inNode ? require("node:test") : window.ObsTest;
const assert = inNode ? require("node:assert/strict") : window.ObsAssert;
const A = inNode ? require("./aggregate.js") : window.ObsAggregate;
const S = inNode
  ? JSON.parse(require("node:fs").readFileSync(process.env.OBS_FIXTURE, "utf8"))
  : window.OBS_SNAPSHOT;

const SPANS = ["today", "7", "30"];
const close = (a, b) => Math.abs(a - b) < 1e-6;
const clickedTotal = (rows, value) => rows.reduce((s, r) => s + (A.VALUES[value](r) ?? 0), 0);

function filterSets() {
  const values = (column) => [...new Set(A.rows(S, "usage").map((r) => r[column] ?? "unknown"))];
  const sets = [{}];
  for (const span of SPANS) sets.push({day: A.days(S, span)});
  for (const project of values("project")) sets.push({project});
  for (const harness of values("harness")) sets.push({harness});
  for (const model of values("model")) sets.push({model});
  return sets;
}

test("drill-down totals equal the clicked count under every filter", () => {
  const cases = [["usage", "spend", "bill"], ["usage", "spend", "turns"],
                 ["tools", "tool_failures", "calls"], ["tools", "tool_failures", "errors"],
                 ["skills", "skills", "calls"], ["task_usage", "task_spend", "bill"]];
  for (const [table, section, value] of cases) {
    for (const filters of filterSets()) {
      const selected = A.pick(S, table, section, filters).rows;
      assert.ok(close(A.treeTotal(A.drill(S, selected, value).roots), clickedTotal(selected, value)),
                `${table}/${value} under ${Object.keys(filters).join(",") || "no filter"}`);
    }
  }
});

test("a group's link selects exactly that group's rows", () => {
  const cases = [["skills", "skills", ["skill", "harness", "kind"], "calls"],
                 ["tools", "tool_failures", ["tool"], "calls"],
                 ["usage", "spend", ["project", "harness", "model"], "bill"]];
  for (const [table, section, keys, value] of cases) {
    for (const group of A.groupBy(A.rows(S, table), keys)) {
      const picked = A.pick(S, table, section, {}, group.key).rows;
      assert.equal(clickedTotal(picked, value), clickedTotal(group.rows, value), JSON.stringify(group.key));
    }
  }
});

test("rates leave harnesses without the measure out of numerator and denominator", () => {
  const tools = A.rows(S, "tools");
  const result = A.rate(S, tools, "errors", "calls", "tool_errors");
  const recorded = tools.filter((r) => r.errors !== null);
  if (recorded.length === 0) {
    assert.equal(result.status, tools.length ? "not_recorded" : "ok");
    return;
  }
  assert.equal(result.denominator, recorded.reduce((s, r) => s + r.calls, 0));
  const left = [...new Set(tools.filter((r) => r.errors === null).map((r) => r.harness))].sort();
  assert.deepEqual(result.excluded.map((e) => e.harness), left);
});

test("unsupported filters are reported, never applied silently", () => {
  const stages = A.rows(S, "task_stages");
  const picked = A.pick(S, "task_stages", "task_stages", {model: "anything", harness: "anything"});
  assert.equal(picked.rows.length, stages.length);
  assert.deepEqual(picked.disabled.map((d) => d.filter), ["harness", "model"]);
});

test("every day of a span lies inside the snapshot window", () => {
  for (const span of SPANS) {
    for (const day of A.days(S, span)) {
      assert.ok(day >= S.window.first_day && day <= S.window.today, day);
    }
  }
});

if (S.host === "fixture") {
  // The fixture as a harness that records no failures would publish it.
  const UNRECORDED = {waiting_on: ["demo-000000"], reason: "this harness records no failures"};
  function withoutCodexFailures() {
    const snap = JSON.parse(JSON.stringify(S));
    for (const m of snap.measures) {
      if (m.harness === "codex" && ["tool_errors", "failed_calls"].includes(m.measure)) {
        Object.assign(m, {available: false}, UNRECORDED);
      }
    }
    const {columns} = snap.tables.tools;
    const edited = A.rows(snap, "tools").map((r) => (r.harness === "codex" ? {...r, errors: null} : r));
    snap.tables.tools = {columns, count: edited.length, data: columns.map((c) => edited.map((r) => r[c]))};
    return snap;
  }

  test("fixture: Codex errors count in rates and drill-downs", () => {
    const codex = A.pick(S, "tools", "tool_failures", {harness: "codex"}).rows;
    const result = A.rate(S, codex, "errors", "calls", "tool_errors");
    assert.deepEqual([result.status, result.numerator, result.denominator, result.excluded],
                     ["ok", 1, 1, []]);
    assert.equal(A.treeTotal(A.drill(S, codex, "errors").roots), 1);
    const mixed = A.countRecorded(S, ["claude-code", "codex"], 2, "failed_calls");
    assert.deepEqual([mixed.status, mixed.value, mixed.excluded], ["ok", 2, []]);
  });

  test("fixture: cut outputs count over the calls with a reading only", () => {
    const result = A.rate(S, A.rows(S, "tools"), "cut", "cut_known", "truncated_outputs");
    assert.deepEqual([result.status, result.numerator, result.denominator, result.excluded],
                     ["ok", 2, 3, []]);
  });

  test("fixture: unrecorded errors read as not recorded in rates and drill-downs, never zero", () => {
    const snap = withoutCodexFailures();
    const codex = A.pick(snap, "tools", "tool_failures", {harness: "codex"}).rows;
    const result = A.rate(snap, codex, "errors", "calls", "tool_errors");
    assert.equal(result.status, "not_recorded");
    assert.deepEqual(result.excluded, [{harness: "codex", ...UNRECORDED}]);
    const drilled = A.drill(snap, codex, "errors");
    assert.deepEqual(drilled.roots, []);
    assert.deepEqual(drilled.excluded.map((e) => e.harness), ["codex"]);
  });

  test("fixture: failed-call counts name the harnesses that do not record failures", () => {
    const snap = withoutCodexFailures();
    assert.equal(A.countRecorded(snap, ["codex"], 0, "failed_calls").status, "not_recorded");
    const mixed = A.countRecorded(snap, ["claude-code", "codex"], 1, "failed_calls");
    assert.equal(mixed.status, "ok");
    assert.equal(mixed.value, 1);
    assert.deepEqual(mixed.excluded.map((e) => e.harness), ["codex"]);
  });

  test("usage trends select the normalized scope without pooling", () => {
    const all = A.usageTrend(S, {span: "7"});
    assert.equal(all.rows.find((r) => r.day === "2026-09-25" && r.harness === "claude-code").mean, 300);
    const mine = A.usageTrend(S, {span: "7", project: "a"});
    assert.equal(mine.rows.length, 1);
    assert.equal(mine.rows[0].adjusted_mean, 1.8);
    assert.equal(A.usageTrend(S, {span: "7", project: "unknown"}).rows[0].mean, 40);
    assert.equal(A.usageTrend(S, {span: "7", project: "absent"}).rows.length, 0);
  });

  test("usage trends select spans, harness and metric; model stays unsupported", () => {
    assert.equal(A.usageTrend(S, {span: "today"}).rows[0].mean, 300);
    assert.equal(A.usageTrend(S, {span: "30"}).rows[0].mean, 55);
    const weighted = A.usageTrend(S, {span: "7", harness: "codex", usage_metric: "weighted", model: "m1"});
    assert.equal(weighted.rows.length, 1);
    assert.equal(weighted.rows[0].mean, null);
    assert.deepEqual(weighted.disabled.map((r) => r.filter), ["model"]);
    assert.equal(A.usageTrend({...S, window: {...S.window, days: 7}}, {span: "30"}).rows.length,
                 A.usageTrend(S, {span: "7"}).rows.length);
  });

  test("usage trends retain missing values, zero, partial flags and detail evidence", () => {
    const picked = A.usageTrend(S, {span: "7"});
    assert.ok(picked.rows.some((r) => r.mean === null));
    assert.ok(picked.rows.some((r) => r.mean === 0));
    assert.ok(picked.rows.some((r) => r.partial));
    assert.equal(picked.composition.length, 1);
    assert.equal(picked.composition[0].unit, "estimated tokens");
    assert.equal(A.usageTrend(S, {span: "7", harness: "claude-code"}).composition[0].mean, 10);
    assert.equal(picked.skills[0].calls, 5);
    const noSkill = picked.skill_summary.find((r) => r.day === "2026-09-23");
    assert.ok(!picked.skills.some((r) => r.day === "2026-09-23"), "no recorded skill name, no skill row");
    assert.equal(noSkill.distinct_skills_mean, 0);
    assert.equal(noSkill.n_sessions, 2);
    assert.equal(picked.skill_summary.find((r) => r.day === "2026-09-24").distinct_skills_mean, null);
    assert.equal(picked.versions[0].version, null);
    assert.equal(picked.diagnostics[0].reason, "weighting_basis_unestablished");
  });

  test("old or incomplete snapshots request a rebuild; section errors remain errors", () => {
    assert.equal(A.usageTrend({...S, tables: {}}, {span: "7"}).status, "missing");
    assert.equal(A.usageTrend({...S, sections: {...S.sections, usage_trend: {status: "error"}}}, {span: "7"}).status, "error");
  });

  test("packed columns read back null, zero and structured values in each form", () => {
    const packed = {tables: {test: {columns: ["harness", "value", "tags", "n"], count: 3, data: [
      {values: ["claude-code", "codex"], runs: [0, 2, 1, 1]},
      {values: [null, 0], codes: [1, 0, 1]},
      {values: [[], {scope: "project"}], runs: [1, 1, 0, 2]},
      [0, null, false]]}}};
    assert.deepEqual(A.rows(packed, "test"), [
      {harness: "claude-code", value: 0, tags: {scope: "project"}, n: 0},
      {harness: "claude-code", value: null, tags: [], n: null},
      {harness: "codex", value: 0, tags: [], n: false}]);
    assert.deepEqual(A.rows({tables: {test: {columns: ["a", "b"], count: 0, data: [[], []]}}}, "test"), []);
    assert.deepEqual(A.rows({tables: {}}, "test"), []);
  });

  test("a packed column that does not hold one cell per row is refused", () => {
    const refused = (table) => {
      try { A.rows({tables: {test: table}}, "test"); } catch (error) { return error.message; }
      return null;
    };
    for (const table of [
      {columns: ["a"], count: 2, data: [["x"]]},
      {columns: ["a"], count: 2, data: [{values: ["x"], codes: [0, 0, 0]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], runs: [0, 1]}]},
      {columns: ["a", "b"], count: 1, data: [["x"]]},
      {columns: ["a", "b"], count: 2, data: [["x", "y"], ["z"]]},
      {columns: ["a", "b"], count: 1, data: [["x"], {values: ["y"], codes: [0, 0]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], codes: [0, -1]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], codes: [0, 1]}]},
      {columns: ["a"], count: 2, data: [{values: ["x", "y"], codes: [0, 0.5]}]},
      {columns: ["a"], count: 2, data: [{values: ["x", "y"], codes: [0, "1"]}]},
      {columns: ["a"], count: 2, data: [{values: ["x", "y"], codes: [0, true]}]},
      {columns: ["a"], count: 2, data: [{values: ["x", "y"], codes: "01"}]},
      {columns: ["a"], count: 2, data: [{values: "xy", codes: [0, 1]}]},
      {columns: ["a"], count: 1, data: [{codes: [0]}]},
      {columns: ["a"], count: 1, data: [{values: ["x"]}]},
      {columns: ["a"], count: 2, data: ["xy"]},
      {columns: ["a"], count: 0, data: [null]},
      {columns: ["a"], count: 1, data: [{values: ["x"], runs: [0, 1, 0]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], runs: [-1, 2]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], runs: [1, 2]}]},
      {columns: ["a"], count: 2, data: [{values: ["x", "y"], runs: [0, 3, 1, -1]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], runs: [0, 2.5]}]},
      {columns: ["a"], count: 2, data: [{values: ["x"], runs: [0, 1e12]}]},
      {columns: ["a"], count: 1, data: {0: ["x"]}},
      {columns: ["a"], count: "1", data: [["x"]]},
      {columns: [], count: -1, data: []},
      {columns: ["a"], rows: [["x"]]}]) {
      const width = table.columns.length;
      assert.equal(refused(table), `snapshot table test is not packed as ${width} column${width === 1 ? "" : "s"} of its rows`,
        JSON.stringify(table));
    }
  });

  test("an empty run holds no rows", () => {
    assert.deepEqual(A.rows({tables: {test: {columns: ["a"], count: 2, data: [{values: ["x", "y"], runs: [1, 0, 0, 2]}]}}}, "test"),
      [{a: "x"}, {a: "x"}]);
  });

  test("fixture: a skill link selects only its skill", () => {
    assert.equal(clickedTotal(A.rows(S, "skills"), "calls"), 2);
    const picked = A.pick(S, "skills", "skills", {}, {skill: "tasks", harness: "claude-code", kind: "native"});
    assert.equal(clickedTotal(picked.rows, "calls"), 1);
  });

  test("fixture: detail panels honour the page's filters", () => {
    const day = A.pick(S, "usage", "sessions", {day: new Set(["2026-09-21"])}, {session: "claude-code:s1"});
    assert.deepEqual(day.rows.map((r) => r.day), ["2026-09-21"]);
    const stages = A.pick(S, "task_stages", "task_stages", {model: "m1"}, {task: "none"});
    assert.deepEqual(stages.disabled.map((d) => d.filter), ["model"]);
  });

  test("fixture: a subagent whose parent has no rows is a root and still counted", () => {
    const rows = A.rows(S, "usage");
    const {roots} = A.drill(S, rows, "turns");
    assert.ok(roots.some((n) => n.key === "claude-code:orphan"));
    assert.equal(A.treeTotal(roots), clickedTotal(rows, "turns"));
  });

  test("fixture: subagent turns sit under their parent", () => {
    const parent = A.drill(S, A.rows(S, "usage"), "turns").roots.find((n) => n.key === "claude-code:s1");
    assert.deepEqual(parent.children.map((n) => n.key).sort(), ["claude-code:s2", "claude-code:s3"]);
  });

  test("fixture: task attention filters by project only", () => {
    for (const [name, key] of [["recurrences", "task_id"], ["revisits", "task_id"], ["doc_findings", "review_task"]]) {
      const all = A.rows(S, name);
      assert.deepEqual(all.map((r) => r.project).sort(), ["a", "b"], name);
      const mine = A.select(all, {project: "a"}, "attention");
      assert.deepEqual(mine.rows.map((r) => r[key]), all.filter((r) => r.project === "a").map((r) => r[key]), name);
      assert.equal(mine.rows.length, 1, name);
      assert.equal(A.select(all, {harness: "codex"}, "attention").rows.length, all.length, name);
      assert.deepEqual(A.select(all, {day: A.days(S, "7")}, "attention").disabled.map((d) => d.filter), ["day"], name);
    }
  });

  test("fixture: attention entries without a project stay visible under a project filter", () => {
    const entries = [...S.attention.drift.entries, ...A.rows(S, "recurrences")];
    const selected = A.select(entries, {project: "a"}, "attention").rows;
    assert.ok(selected.some((e) => e.project === null));
    assert.ok(selected.some((e) => e.project === "a"));
  });
}

test("unknown role is excluded from main-session aggregates", () => {
  const sessions = [{session: "root", subagent: 0}, {session: "child", subagent: 1},
                    {session: "unknown", subagent: null}];
  assert.deepEqual(A.mainSessions(sessions), [{session: "root", subagent: 0}]);
});
