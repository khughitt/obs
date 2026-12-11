/* Filters and aggregation over the dashboard snapshot's fact rows.
   Pure functions, no DOM: index.html and test.html load this file as a script, and Node
   requires it for aggregate.test.js. */
(function (root) {
  "use strict";

  const DAY_MS = 86400000;
  const STALE_MS = 3 * 3600000;

  // The column each section filters on, per global filter; null = not supported.
  const SUPPORT = {
    spend: {day: "day", project: "project", harness: "harness", model: "model"},
    tool_failures: {day: "day", project: "project", harness: "harness", model: "model"},
    skills: {day: "day", project: "project", harness: "harness", model: "model"},
    sessions: {day: "day", project: "project", harness: "harness", model: "model"},
    task_spend: {day: "day", project: "project", harness: "harness", model: "model"},
    friction: {day: "start_day", project: "project", harness: "harness", model: "model_first"},
    context: {day: "start_day", project: "project", harness: "harness", model: "model_first"},
    task_stages: {day: "closed_day", project: "project", harness: null, model: null},
    tasks: {day: null, project: "project", harness: null, model: null},
    diagnostics: {day: "day", project: "project", harness: "harness", model: null},
    coverage: {day: null, project: "project", harness: "harness", model: null},
    attention: {day: null, project: "project", harness: "harness", model: null},
  };
  const REASONS = {
    task_stages: {harness: "whole-task cost is not split by harness",
                  model: "whole-task cost is not split by model"},
    tasks: {day: "the list covers the whole window; open a task for its spend by day",
            harness: "a task can span harnesses; open it for its sessions",
            model: "a task can span models; open it for its sessions"},
    diagnostics: {model: "diagnostics are not split by model"},
    coverage: {day: "coverage spans the whole snapshot window",
               model: "coverage is not split by model"},
    attention: {day: "attention is as of the build", model: "findings are not split by model"},
  };
  // Sections whose rows may lack a filtered dimension; those rows stay visible.
  const KEEP_MISSING = new Set(["attention"]);

  const nullable = (f) => (r) => {
    const value = f(r);
    return value === undefined || Number.isNaN(value) ? null : value;
  };
  // Named values a drill-down can sum; null when the row's measure is not recorded.
  const VALUES = {
    bill: nullable((r) => (r.uncached_tokens === null || r.output_tokens === null
      ? null : r.uncached_tokens + r.output_tokens)),
    turns: nullable((r) => r.turns),
    calls: nullable((r) => r.calls),
    errors: nullable((r) => r.errors),
    context_tokens: nullable((r) => r.context_tokens),
  };
  const VALUE_MEASURE = {bill: "tokens", turns: "turns", calls: "tool_calls", errors: "tool_errors",
                         context_tokens: "tokens"};

  // A packed column's cells: written as they are, or as distinct `values` with one code per
  // row (`codes`) or run-length pairs of code and count (`runs`). Null when the column is none
  // of these holding `count` cells; runs are added up before any is expanded.
  function cells(column, count) {
    if (Array.isArray(column)) return column;
    const values = column && column.values;
    if (!Array.isArray(values)) return null;
    const whole = (n) => Number.isInteger(n) && n >= 0;
    const code = (n) => whole(n) && n < values.length;
    if ("codes" in column)
      return Array.isArray(column.codes) && column.codes.every(code) ? column.codes.map((c) => values[c]) : null;
    const runs = column.runs;
    if (!Array.isArray(runs) || runs.length % 2) return null;
    let total = 0;
    for (let i = 0; i < runs.length; i += 2) {
      if (!code(runs[i]) || !whole(runs[i + 1])) return null;
      total += runs[i + 1];
    }
    if (total !== count) return null;
    const out = [];
    for (let i = 0; i < runs.length; i += 2)
      for (let n = 0; n < runs[i + 1]; n++) out.push(values[runs[i]]);
    return out;
  }

  function rows(snapshot, name) {
    const table = snapshot.tables[name];
    if (!table) return [];
    const width = table.columns.length;
    const counted = Number.isInteger(table.count) && table.count >= 0 && Array.isArray(table.data);
    const columns = counted ? table.data.map((column) => cells(column, table.count)) : [];
    if (!counted || columns.length !== width || columns.some((c) => !c || c.length !== table.count))
      throw new Error(`snapshot table ${name} is not packed as ${width} column${width === 1 ? "" : "s"} of its rows`);
    return Array.from({length: table.count}, (_, r) =>
      Object.fromEntries(table.columns.map((c, i) => [c, columns[i][r]])));
  }

  // The days of a span, each a suffix of the snapshot window ending today.
  function days(snapshot, span) {
    const count = span === "today" ? 1 : Math.min(Number(span), snapshot.window.days);
    const last = Date.parse(snapshot.window.today + "T00:00:00Z");
    const out = new Set();
    for (let i = 0; i < count; i++) out.add(new Date(last - i * DAY_MS).toISOString().slice(0, 10));
    return out;
  }

  function select(rowsIn, filters, section) {
    const support = SUPPORT[section];
    if (!support) throw new Error(`no filter support declared for ${section}`);
    const disabled = [];
    const keepMissing = KEEP_MISSING.has(section);
    let out = rowsIn;
    for (const key of ["day", "project", "harness", "model"]) {
      const want = (filters || {})[key];
      if (want === undefined || want === null || want === "") continue;
      const column = support[key];
      if (!column) {
        disabled.push({filter: key, reason: (REASONS[section] || {})[key] || "not supported here"});
        continue;
      }
      out = out.filter((r) => {
        const value = r[column];
        if (keepMissing && (value === null || value === undefined)) return true;
        return key === "day" ? want.has(value) : (value ?? "unknown") === want;
      });
    }
    return {rows: out, disabled};
  }

  // What a drill-down or detail panel shows: the section's supported filters, then exact
  // matches on the clicked group's keys or the panel's identity, then a predicate.
  function pick(snapshot, table, section, filters, keys, predicate) {
    const selected = select(rows(snapshot, table), filters, section);
    const wanted = Object.entries(keys || {});
    return {rows: selected.rows.filter((r) => wanted.every(([k, v]) => (r[k] ?? "unknown") === v)
                                        && (!predicate || predicate(r))),
            disabled: selected.disabled};
  }

  function measureEntry(snapshot, harness, measure) {
    const entry = snapshot.measures.find((m) => m.harness === harness && m.measure === measure);
    if (!entry) throw new Error(`no measures entry for ${harness}/${measure}`);
    return entry;
  }

  function excludedFor(snapshot, harnesses, measure) {
    return [...new Set(harnesses)].sort().map((h) => {
      const m = measureEntry(snapshot, h, measure);
      return {harness: h, waiting_on: m.waiting_on, reason: m.reason};
    });
  }

  // Sum a column, leaving out harnesses whose measure is not recorded.
  function total(snapshot, rowsIn, column, measure) {
    let value = 0;
    let counted = 0;
    const left = [];
    for (const r of rowsIn) {
      if (r[column] === null || r[column] === undefined) { left.push(r.harness); continue; }
      value += r[column];
      counted += 1;
    }
    const excluded = excludedFor(snapshot, left, measure);
    if (counted === 0 && rowsIn.length > 0) return {status: "not_recorded", value: null, excluded};
    return {status: "ok", value, excluded};
  }

  // numerator / denominator over the rows whose numerator is recorded.
  function rate(snapshot, rowsIn, numerator, denominator, measure) {
    const num = total(snapshot, rowsIn, numerator, measure);
    if (num.status !== "ok") return {...num, numerator: null, denominator: null};
    const den = rowsIn.filter((r) => r[numerator] !== null && r[numerator] !== undefined)
      .reduce((s, r) => s + r[denominator], 0);
    return {status: "ok", value: den ? num.value / den : null, numerator: num.value,
            denominator: den, excluded: num.excluded};
  }

  // A count of rows that exist only where `measure` is recorded (failed calls): harnesses
  // in the selection that do not record it are named, and alone they read as not recorded.
  function countRecorded(snapshot, harnesses, count, measure) {
    const present = [...new Set(harnesses)];
    const left = present.filter((h) => !measureEntry(snapshot, h, measure).available);
    const excluded = excludedFor(snapshot, left, measure);
    if (present.length > 0 && left.length === present.length) {
      return {status: "not_recorded", value: null, excluded};
    }
    return {status: "ok", value: count, excluded};
  }

  function groupBy(rowsIn, keys) {
    const groups = new Map();
    for (const r of rowsIn) {
      const parts = keys.map((k) => r[k] ?? "unknown");
      const id = JSON.stringify(parts);
      if (!groups.has(id)) {
        groups.set(id, {key: Object.fromEntries(keys.map((k, i) => [k, parts[i]])), rows: []});
      }
      groups.get(id).rows.push(r);
    }
    return [...groups.values()];
  }

  // Nullable roles remain unknown; only an explicit main role enters root aggregates.
  function mainSessions(sessions) {
    return sessions.filter((s) => s.subagent === 0);
  }

  function median(values) {
    if (!values.length) return null;
    const v = [...values].sort((a, b) => a - b);
    const mid = Math.floor(v.length / 2);
    return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2;
  }

  // The sessions behind fact rows, one node per session with its own total. A subagent sits
  // under its parent when the parent is among them; otherwise it is a root. Rows whose value
  // is not recorded are left out and their harnesses named, never counted as zero.
  function drill(snapshot, factRows, valueName) {
    const value = VALUES[valueName];
    if (!value) throw new Error(`unknown drill value ${valueName}`);
    const info = new Map(rows(snapshot, "sessions").map((s) => [s.session, s]));
    const nodes = new Map();
    const left = [];
    for (const r of factRows) {
      const v = value(r);
      if (v === null) { left.push(r.harness); continue; }
      if (!nodes.has(r.session)) {
        nodes.set(r.session, {key: r.session, session: info.get(r.session) || null, total: 0, children: []});
      }
      nodes.get(r.session).total += v;
    }
    const roots = [];
    for (const node of nodes.values()) {
      const parent = node.session && node.session.parent ? nodes.get(node.session.parent) : null;
      if (parent) parent.children.push(node);
      else roots.push(node);
    }
    const order = (a, b) => b.total - a.total || a.key.localeCompare(b.key);
    for (const node of nodes.values()) node.children.sort(order);
    return {roots: roots.sort(order), excluded: excludedFor(snapshot, left, VALUE_MEASURE[valueName])};
  }

  function treeTotal(nodes) {
    return nodes.reduce((s, n) => s + n.total + treeTotal(n.children), 0);
  }

  // Days whose billing tokens or tool-error rate for a project and harness exceed twice the
  // median day in the snapshot, with at least 20 turns or calls that day. Inferred.
  function spikes(snapshot) {
    const found = [];
    const sumOf = (f) => (rs) => rs.reduce((s, r) => s + (f(r) ?? 0), 0);
    const scan = (kind, table, keep, amount, weight) => {
      const byGroup = new Map();
      for (const g of groupBy(rows(snapshot, table).filter(keep), ["project", "harness", "day"])) {
        const id = JSON.stringify([g.key.project, g.key.harness]);
        if (!byGroup.has(id)) byGroup.set(id, []);
        byGroup.get(id).push({...g.key, value: amount(g.rows), weight: weight(g.rows)});
      }
      for (const cells of byGroup.values()) {
        const base = median(cells.map((c) => c.value));
        for (const c of cells) {
          if (c.weight >= 20 && base > 0 && c.value > 2 * base) found.push({kind, ...c, median: base});
        }
      }
    };
    scan("tokens", "usage", () => true, sumOf(VALUES.bill), sumOf(VALUES.turns));
    scan("tool_errors", "tools", (r) => r.errors !== null && r.errors !== undefined,
         (rs) => sumOf(VALUES.errors)(rs) / Math.max(1, sumOf(VALUES.calls)(rs)), sumOf(VALUES.calls));
    return found.sort((a, b) => b.day.localeCompare(a.day) || a.kind.localeCompare(b.kind));
  }

  // These are complete Python-normalized selections; never aggregate project rows here.
  function usageTrend(snapshot, state) {
    const names = {rows: "usage_trends", composition: "usage_trend_composition",
      skills: "usage_trend_skills", skill_summary: "usage_trend_skill_summary", versions: "usage_trend_versions",
      diagnostics: "usage_trend_diagnostics"};
    const info = (snapshot.sections || {}).usage_trend;
    const disabled = state.model ? [{filter: "model", reason: "task-session trends are not split by model"}] : [];
    const result = {status: info && info.status === "error" ? "error" : "ok", disabled, metrics: []};
    if (Object.values(names).some((name) => !snapshot.tables[name])) result.status = result.status === "error" ? "error" : "missing";
    const count = Math.min(state.span === "today" ? 1 : Number(state.span || 7), snapshot.window.days);
    const scope = !state.project ? "all" : state.project === "unknown" ? "unknown" : "project";
    for (const [key, name] of Object.entries(names)) {
      result[key] = rows(snapshot, name).filter((r) => r.selection_days === count && r.selection_scope === scope &&
        (scope !== "project" || r.selection_project === state.project) && (!state.harness || r.harness === state.harness) &&
        (key !== "composition" || r.selection_harness === (state.harness || null)));
    }
    result.metrics = [...new Set(result.rows.map((r) => r.metric))];
    result.metric = result.metrics.includes(state.usage_metric) ? state.usage_metric : "start_context";
    result.rows = result.rows.filter((r) => r.metric === result.metric);
    return result;
  }

  // Ages and staleness at viewing time. Completeness is reported apart from this.
  function freshness(snapshot, nowMs) {
    const age = (t) => (t === null || t === undefined ? null : nowMs - t);
    const source = (s) => {
      if (!s || s.status !== "ok") return {status: s ? s.status : "missing", age_ms: null, stale: true};
      const a = age(s.published_at_ms);
      return {status: "ok", age_ms: a, stale: a > s.stale_after_ms};
    };
    const built = age(snapshot.built_at_ms);
    const indexed = age(snapshot.index.last_complete_run_ms);
    const attention = snapshot.attention || {};
    return {snapshot: {age_ms: built, stale: built > STALE_MS},
            index: {age_ms: indexed, stale: indexed === null || indexed > STALE_MS},
            live: source(attention.live), drift: source(attention.drift)};
  }

  const api = {SUPPORT, VALUES, VALUE_MEASURE, STALE_MS, rows, days, select, pick, measureEntry,
               total, rate, countRecorded, groupBy, mainSessions, median, drill, treeTotal, spikes, freshness, usageTrend};
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.ObsAggregate = api;
})(typeof window !== "undefined" ? window : globalThis);
