/* The dashboard page: renders window.OBS_SNAPSHOT through ObsAggregate (aggregate.js).
   Filters and the open drill-down live in the URL hash, so a view can be reopened. */
(function () {
  "use strict";
  const A = window.ObsAggregate;
  const S = window.OBS_SNAPSHOT;
  const header = document.getElementById("header");
  const main = document.getElementById("main");
  const SVG = "http://www.w3.org/2000/svg";

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.append(kid instanceof Node ? kid : String(kid));
    }
    return node;
  }
  function series(harness) {
    const colors = S.harness_colors || {};
    const color = Object.hasOwn(colors, harness) ? colors[harness] : "var(--muted)";
    return {"data-harness": harness, style: "--series-color: " + color};
  }
  function num(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "–";
    const a = Math.abs(n);
    if (a >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return (n / 1e3).toFixed(1) + "k";
    return String(Math.round(n * 100) / 100);
  }
  const pct = (x) => (x === null || x === undefined ? "–" : (100 * x).toFixed(1) + "%");
  const ago = (ms) => (ms === null || ms === undefined ? "never"
    : ms < 3600000 ? Math.round(ms / 60000) + " min ago" : (ms / 3600000).toFixed(1) + " h ago");
  const when = (ms) => (ms ? new Date(ms).toLocaleString() : "–");
  const sum = (rows, f) => rows.reduce((s, r) => s + f(r), 0);
  const bill = (r) => A.VALUES.bill(r);

  function state() {
    const p = new URLSearchParams(location.hash.slice(1));
    const get = (k, d) => p.get(k) || d;
    return {span: get("span", "7"), project: get("project", ""), harness: get("harness", ""),
            model: get("model", ""), drill: get("drill", ""), keys: get("keys", ""),
            session: get("session", ""), task: get("task", ""), factor: get("factor", ""),
            usage_metric: get("usage_metric", "start_context")};
  }
  function go(patch) {
    const next = {...state(), ...patch};
    location.hash = new URLSearchParams(Object.entries(next).filter(([k, v]) => v && (k !== "usage_metric" || v !== "start_context"))).toString();
  }
  function filters(s) {
    return {day: A.days(S, s.span), project: s.project, harness: s.harness, model: s.model};
  }
  function link(label, patch) {
    return el("a", {href: "#", onclick: (e) => { e.preventDefault(); go(patch); }}, label);
  }
  const sessionLink = (key) => link(key, {session: key});
  const taskLink = (id) => link(id, {task: id});
  // A drill link carries the clicked group's key, so the panel shows exactly that cell.
  const drillLink = (table, section, value, keys, label) =>
    link(label, {drill: `${table}|${section}|${value}`, keys: JSON.stringify(keys || {}), session: "", task: ""});
  const disabledNotes = (picked) => (picked.disabled || []).map((d) =>
    el("p", {class: "note"}, `The ${d.filter} filter does not apply here: ${d.reason}.`));

  function excludedNote(result) {
    if (!result || !result.excluded || !result.excluded.length) return null;
    return el("span", {class: "note"}, " — " + result.excluded.map((e) =>
      `${e.harness} not recorded${e.waiting_on.length ? " (waiting on " + e.waiting_on.join(", ") + ")" : ""}`).join("; "));
  }
  function shown(result, format) {
    if (result.status === "not_recorded") return el("span", {class: "pending"}, "not recorded");
    return [format(result.value), excludedNote(result)];
  }
  function table(headers, rows, caption) {
    if (!rows.length) return el("p", {class: "note"}, "Nothing in this selection.");
    return el("table", null, caption ? el("caption", null, caption) : null, el("thead", null, el("tr", null, headers.map((h) => el("th", {scope: "col"}, h)))),
      el("tbody", null, rows.map((cells) => el("tr", null, cells.map((c) => el("td", null, c))))));
  }

  function section(name, title, body, selection) {
    const info = S.sections[name];
    const badges = Object.entries(info.evidence).map(([k, v]) =>
      el("span", {class: "badge " + v.replace(" ", "-")}, `${k}: ${v}`));
    const notes = [];
    if (info.status === "pending") {
      notes.push(el("p", {class: "pending"}, info.waiting_on.length ? "Not measured yet — waiting on " + info.waiting_on.join(", ") : "Not measured yet."));
    }
    if (info.status === "error") {
      notes.push(el("p", {class: "error"}, "This section failed to build: " + JSON.stringify(info.error)));
    }
    if (info.status === "ok" && info.waiting_on.length) {
      notes.push(el("p", {class: "note"}, "Partly waiting on " + info.waiting_on.join(", ")));
    }
    if (selection) notes.push(...disabledNotes(selection));
    return el("section", {id: name}, el("h2", null, title), el("div", {class: "badges"}, badges), notes,
      info.status === "ok" ? body() : null);
  }

  // Daily stacked bars by harness, as inline SVG. `days` is the span's full day list, so
  // quiet days still get an (empty) slot on the axis.
  function bars(days, groups, value) {
    const harnesses = [...new Set(groups.map((g) => g.key.harness))].sort();
    const cell = new Map(groups.map((g) => [g.key.day + "|" + g.key.harness, sum(g.rows, value)]));
    const max = Math.max(1, ...days.map((d) => sum(harnesses, (h) => cell.get(d + "|" + h) || 0)));
    const width = 640, height = 140, step = width / Math.max(1, days.length);
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("class", "chart");
    days.forEach((d, i) => {
      let y = height;
      harnesses.forEach((h) => {
        const v = cell.get(d + "|" + h) || 0;
        const tall = (v / max) * height;
        y -= tall;
        const rect = document.createElementNS(SVG, "rect");
        const attrs = {x: i * step, y, width: Math.max(2, step - 2), height: tall, ...series(h)};
        for (const [k, val] of Object.entries(attrs)) rect.setAttribute(k, val);
        const tip = document.createElementNS(SVG, "title");
        tip.textContent = `${d} ${h}: ${num(v)}`;
        rect.append(tip);
        svg.append(rect);
      });
    });
    return el("figure", null, svg,
      el("div", {class: "legend"}, harnesses.map(h => el("span", {class: "key", ...series(h)}, h))),
      el("figcaption", null, days.length ? `${days[0]} – ${days[days.length - 1]}` : "no days with activity"));
  }

  function renderHeader(s) {
    const f = A.freshness(S, Date.now());
    const stale = [];
    if (f.snapshot.stale) stale.push(`the snapshot was built ${ago(f.snapshot.age_ms)}`);
    if (f.index.stale) stale.push(`the index last completed a run ${ago(f.index.age_ms)}`);
    const choices = (column) => [...new Set(A.rows(S, "usage").map((r) => r[column] ?? "unknown"))].sort();
    const option = (value, text, selected) => {
      const o = el("option", {value}, text);
      o.selected = selected;
      return o;
    };
    // The filter value stays "unknown" (aggregate.js matches null projects to it); only the
    // dropdown's displayed text reads "unresolved", to match the rest of the page.
    const optionText = (key, v) => (key === "project" && v === "unknown" ? "unresolved" : v);
    const picker = (key, label) => el("label", null, label + " ",
      el("select", {onchange: (e) => go({[key]: e.target.value, drill: "", session: "", task: ""})},
        option("", "all", !s[key]), choices(key).map((v) => option(v, optionText(key, v), s[key] === v))));
    const span = el("select", {onchange: (e) => go({span: e.target.value})},
      [["today", "today"], ["7", "7 days"], ["30", "30 days"]].map(([v, t]) => option(v, t, s.span === v)));
    header.replaceChildren(...[
      el("h1", null, "obs dashboard"),
      el("p", {class: "meta"}, `${S.host} · built ${when(S.built_at_ms)} (${ago(f.snapshot.age_ms)}) · ` +
        `index run ${when(S.index.last_complete_run_ms)} (${ago(f.index.age_ms)}) · days in ${S.tz}`),
      stale.length ? el("p", {class: "stale"}, "Stale: " + stale.join("; ") +
        ". Run obs index, then obs dashboard build.") : null,
      el("nav", {class: "filters"}, el("label", null, "window ", span),
        picker("project", "project"), picker("harness", "harness"), picker("model", "model")),
    ].filter(Boolean));
  }

  function attention(s) {
    const f = A.freshness(S, Date.now());
    const blocks = S.attention || {live: {status: "error", entries: []}, drift: {status: "error", entries: []}};
    const live = A.select(blocks.live.entries, filters(s), "attention");
    const drift = A.select(blocks.drift.entries, filters(s), "attention");
    const spikes = A.select(A.spikes(S), filters(s), "attention");
    const missed = A.select(A.rows(S, "recurrences"), filters(s), "attention");
    const revisits = A.select(A.rows(S, "revisits"), filters(s), "attention");
    const aged = A.select(A.rows(S, "doc_findings"), filters(s), "attention");
    const long = A.select(A.rows(S, "long_doing"), filters(s), "attention");
    // Task records a held or failed re-read left at an older evidence version cannot appear
    // in these lists; the count covers the whole index, whatever the filters.
    const stale = (name, label) => {
      const table = S.tables[name];
      return table && table.stale_records
        ? el("p", {class: "stale"}, `${label}: ${table.stale_records} task record${table.stale_records === 1 ? "" : "s"} ` +
            "in the index were indexed before this list's evidence (a held or failed re-read), so the list may leave them out.")
        : null;
    };
    const minDays = S.tables.doc_findings ? S.tables.doc_findings.min_days : null;
    return section("attention", "Attention (at build time)", () => [
      el("p", {class: "note"}, `Live findings as published ${ago(f.live.age_ms)}` +
        (f.live.stale ? " — past their two-minute freshness; `obs findings` is the live view" : "") +
        `. Drift as evaluated ${ago(f.drift.age_ms)}${f.drift.stale ? " — stale" : ""}.`),
      blocks.live.status !== "ok" ? el("p", {class: "note"}, `findings.json: ${blocks.live.status}`) : null,
      blocks.drift.status !== "ok" ? el("p", {class: "note"}, `drift.json: ${blocks.drift.status}`) : null,
      [["findings", blocks.live], ["drift", blocks.drift]].map(([name, block]) => block.complete === false
        ? el("p", {class: "stale"}, `The ${name} source is incomplete (` +
            Object.entries(block.diagnostics).map(([k, n]) => `${k} ×${n}`).join(", ") +
            "): an empty list here does not mean nothing needs attention.")
        : null),
      el("h3", null, "Open findings"),
      table(["kind", "task", "session", "owner", "next action", "last seen", "evidence"],
        live.rows.map((e) => [e.kind, e.task ? taskLink(e.task) : "–", e.session ? sessionLink(e.session) : "–",
          e.owner || "–", e.next_action || "–", when(e.last_seen_ms), e.evidence || "–"])),
      el("h3", null, "Drift"),
      table(["series", "harness", "detector", "cause", "since", "scope"],
        drift.rows.map((e) => [e.series + (e.category ? `[${e.category}]` : ""), e.harness || "–",
          e.detector, e.cause, e.first_day, e.project === null ? "not project-specific" : e.project])),
      el("h3", null, "Missed recurrences (claimed, as of the index the build read: due a day or more ago, " +
        "or due now and never completed, and not started)"),
      stale("recurrences", "Missed recurrences"),
      table(["task", "title", "every", "last done", "due", "days overdue", "status"],
        missed.rows.map((r) => [taskLink(r.task_id), r.title, r.every, r.last_done || "–",
          r.due || "never completed", r.days_overdue ?? "–", r.status])),
      el("h3", null, "Elapsed deferrals"),
      stale("revisits", "Elapsed deferrals"),
      S.tables.revisits
        ? table(["task", "title", "defer date", "days elapsed", "open dependents", "parent",
            "last park: waiting on (claimed)", "last park: reason (claimed)"],
          revisits.rows.map((r) => [taskLink(r.task_id), r.title, r.defer, r.days_elapsed, r.open_dependents,
            r.parent ? taskLink(r.parent) : "–", r.claimed_waiting_on || "–", r.claimed_reason || "–"]))
        : el("p", {class: "note"}, "Run obs dashboard build to include elapsed deferrals."),
      el("h3", null, `Aged documentation findings (claimed, as of the index the build read: recorded by a review ${minDays} days or more ago, and the owner task is still open, not indexed, or never filed)`),
      stale("doc_findings", "Aged documentation findings"),
      table(["owner", "status", "review", "first recorded", "days unresolved", "findings", "finding"],
        aged.rows.map((r) => [r.owner ? taskLink(r.owner) : "–", r.state === "open" ? r.owner_status : r.state,
          taskLink(r.review_task), r.first_recorded, r.days_unresolved, r.findings, r.finding])),
      el("h3", null, "Long in doing (as of the index the build read: doing past a size floor of 3, 7 or 14 days " +
        "with no session on the task's tree in 3 days, or never started, or done on a branch while open on main)"),
      table(["task", "project", "title", "status", "status on main", "size", "age over floor (observed)",
        "days since tree session (observed)", "waiting on (claimed)", "reason (claimed)", "shape (inferred)"],
        long.rows.map((r) => [taskLink(r.task_id), r.project, r.title, r.status, r.root_status || "–", r.size || "–",
          r.age_over_floor ?? "–", r.observed_days_since_tree_session ?? "–", r.claimed_waiting_on || "–",
          r.claimed_reason || "–", r.inferred_shape])),
      el("h3", null, "Spikes (inferred: over twice the median day)"),
      table(["kind", "day", "project", "harness", "value", "median"],
        spikes.rows.map((x) => {
          const format = x.kind === "tool_errors" ? pct : num;
          return [x.kind, x.day, x.project, x.harness, format(x.value), format(x.median)];
        })),
    ], live);
  }

  function spend(s) {
    const selected = A.select(A.rows(S, "usage"), filters(s), "spend");
    return section("spend", "Spend", () => {
      const billed = sum(selected.rows, bill);
      const attributed = sum(A.select(A.rows(S, "task_usage"), filters(s), "task_spend").rows, bill);
      const groups = A.groupBy(selected.rows, ["project", "harness", "model"])
        .sort((a, b) => sum(b.rows, bill) - sum(a.rows, bill));
      const context = (rows) => sum(rows, (r) => r.context_tokens);
      return [
        el("p", null, "Billing proxy (uncached + output tokens): ",
          drillLink("usage", "spend", "bill", {}, num(billed)),
          ` · turns ${num(sum(selected.rows, (r) => r.turns))} · attributed to tasks ` +
          `${billed ? pct(attributed / billed) : "–"} (inferred)`),
        bars([...A.days(S, s.span)].sort(), A.groupBy(selected.rows, ["day", "harness"]), bill),
        table(["project", "harness", "model", "turns", "context", "cached share", "billing proxy"],
          groups.map((g) => [g.key.project, g.key.harness, g.key.model, num(sum(g.rows, (r) => r.turns)),
            num(context(g.rows)),
            pct(context(g.rows) ? sum(g.rows, (r) => r.cached_tokens) / context(g.rows) : null),
            drillLink("usage", "spend", "bill", g.key, num(sum(g.rows, bill)))])),
      ];
    }, selected);
  }

  function costPerTask(s) {
    const spent = A.select(A.rows(S, "task_usage"), filters(s), "task_spend");
    const stages = A.select(A.rows(S, "task_stages"), filters(s), "task_stages");
    const diagnostics = A.select(A.rows(S, "task_diagnostics"), filters(s), "diagnostics");
    const tasks = new Map(A.rows(S, "tasks").map((t) => [t.task, t]));
    return section("cost_per_task", "Cost per task", () => {
      const byTask = A.groupBy(spent.rows, ["task"]).sort((a, b) => sum(b.rows, bill) - sum(a.rows, bill));
      const flaggedSel = A.select(A.rows(S, "tasks"), filters(s), "tasks");
      const flagged = flaggedSel.rows.filter((t) => t.flags.length);
      const spendByTask = new Map(byTask.map((g) => [g.key.task, sum(g.rows, bill)]));
      const flaggedSorted = [...flagged].sort((a, b) =>
        (spendByTask.get(b.task) || 0) - (spendByTask.get(a.task) || 0));
      const flaggedShown = flaggedSorted.slice(0, 20);
      const flaggedMore = flaggedSorted.length - flaggedShown.length;
      const stagesShown = stages.rows.slice(0, 50);
      const stagesMore = stages.rows.length - stagesShown.length;
      return [
        el("h3", null, "Attributed spend in the selection (inferred)"),
        el("p", null, "Total: ", drillLink("task_usage", "task_spend", "bill", {}, num(sum(spent.rows, bill)))),
        table(["task", "title", "status", "billing proxy", "turns", "flags"],
          byTask.slice(0, 50).map((g) => {
            const t = tasks.get(g.key.task) || {flags: []};
            return [taskLink(g.key.task), t.title || "–", t.status || "–", num(sum(g.rows, bill)),
                    num(sum(g.rows, (r) => r.turns)), t.flags.join(", ") || "–"];
          })),
        el("h3", null, "Whole-task stages of tasks closed in the window"),
        stages.disabled.length ? el("p", {class: "note"}, stages.disabled.map((d) => d.reason).join("; ")) : null,
        stagesMore > 0 ? el("p", {class: "note"}, `Showing ${stagesShown.length} of ${stages.rows.length} stage rows ` +
          `(${stagesMore} omitted; open a task for all its stages).`) : null,
        table(["task", "scope", "stage", "visits", "back-edges", "turns", "billing proxy", "subagent share", "wall hours"],
          stagesShown.map((r) => [taskLink(r.task), r.scope, r.stage, r.visits, r.back_edges, num(r.turns),
            num(bill(r)), pct(r.subagent_share), num(r.wall_hours)])),
        el("h3", null, "Attribution diagnostics"),
        disabledNotes(diagnostics),
        table(["kind", "count", "turns"], A.groupBy(diagnostics.rows, ["kind"]).map((g) =>
          [g.key.kind, num(sum(g.rows, (r) => r.count)), num(sum(g.rows, (r) => r.turns ?? 0))])),
        disabledNotes(flaggedSel),
        flagged.length ? el("p", {class: "stale"}, "Tasks whose spend may be understated: ",
          flaggedShown.map((t) => [taskLink(t.task), ` (${t.flags.join(", ")}) `]),
          flaggedMore > 0 ? `and ${flaggedMore} more` : null) : null,
      ];
    }, spent);
  }

  // Cuts over the calls with a reading; a dash when no call has one, so 0 of 0 does not
  // read as no cuts.
  function cutCell(c) {
    if (c.status !== "ok") return "not recorded";
    return c.denominator ? `${num(c.numerator)}/${num(c.denominator)}` : "–";
  }

  function toolFailures(s) {
    const selected = A.select(A.rows(S, "tools"), filters(s), "tool_failures");
    return section("tool_failures", "Tool failures", () => {
      const overall = A.rate(S, selected.rows, "errors", "calls", "tool_errors");
      const cut = A.rate(S, selected.rows, "cut", "cut_known", "truncated_outputs");
      const byTool = A.groupBy(selected.rows, ["tool"])
        .map((g) => ({g, r: A.rate(S, g.rows, "errors", "calls", "tool_errors"),
                      c: A.rate(S, g.rows, "cut", "cut_known", "truncated_outputs")}))
        .sort((a, b) => (b.r.numerator ?? -1) - (a.r.numerator ?? -1));
      const failed = A.pick(S, "failed_calls", "tool_failures", filters(s)).rows;
      const failedCount = A.countRecorded(S, selected.rows.map((r) => r.harness), failed.length, "failed_calls");
      return [
        el("p", null, "Error rate: ", shown(overall, pct), " · errors ",
          overall.status === "ok" ? drillLink("tools", "tool_failures", "errors", {}, num(overall.numerator)) : "–",
          " of ", drillLink("tools", "tool_failures", "calls", {}, num(sum(selected.rows, (r) => r.calls))), " calls"),
        el("p", null, "Outputs cut short: ", shown(cut, pct), " · ",
          cut.status === "ok" ? num(cut.numerator) : "–", " of ",
          cut.status === "ok" ? num(cut.denominator) : "–", " calls with a reading ",
          "(the harness dropped part of the output, or Claude Code saved it to a file and showed a preview)"),
        el("p", {class: "note"}, "Each failed call's mode and kind, where a rule recognised one, are in its session's failed calls."),
        table(["tool", "calls", "errors", "rate", "cut"], byTool.slice(0, 30).map(({g, r, c}) =>
          [g.key.tool, drillLink("tools", "tool_failures", "calls", {tool: g.key.tool}, num(sum(g.rows, (x) => x.calls))),
           r.status === "ok" ? drillLink("tools", "tool_failures", "errors", {tool: g.key.tool}, num(r.numerator))
             : "not recorded",
           shown(r, pct), cutCell(c)])),
        el("p", null, "Failed calls in the selection: ", shown(failedCount, num),
          "; a session's detail lists its own."),
      ];
    }, selected);
  }

  function friction(s) {
    const selected = A.select(A.rows(S, "sessions"), filters(s), "friction");
    return section("friction", "Session friction (main sessions started in the selection)", () => {
      const per = (rows, column) => {
        const t = A.total(S, rows, column, column);
        return t.status === "ok" && rows.length ? t.value / rows.length : null;
      };
      const groups = A.groupBy(A.mainSessions(selected.rows), ["harness"]);
      return table(["harness", "sessions", "active h/session", "interruptions/session", "compactions/session",
                    "stalls/session", "questions", "recommendation accepted"],
        groups.map((g) => {
          const active = per(g.rows, "active_seconds");
          return [g.key.harness, g.rows.length, num(active === null ? null : active / 3600),
            num(per(g.rows, "interruptions")), num(per(g.rows, "compactions")), num(per(g.rows, "stalls")),
            num(sum(g.rows, (r) => r.questions ?? 0)),
            shown(A.rate(S, g.rows, "rec_accepted", "questions_with_rec", "rec_accepted"), pct)];
        }));
    }, selected);
  }

  function sessionsList(s) {
    const selected = A.select(A.rows(S, "usage"), filters(s), "sessions");
    return section("sessions", "Sessions (by billing proxy; subagents under their parent)", () => {
      const roots = A.drill(S, selected.rows, "bill").roots.slice(0, 40);
      return table(["session", "project", "harness", "first model", "start", "billing proxy", "subagents"],
        roots.map((n) => [sessionLink(n.key), n.session ? n.session.project ?? "unresolved" : "–",
          n.session ? n.session.harness : "–", n.session ? n.session.model_first ?? "–" : "–",
          when(n.session && n.session.start_ms), num(n.total + A.treeTotal(n.children)), n.children.length]));
    }, selected);
  }

  function tasksList(s) {
    const selected = A.select(A.rows(S, "tasks"), filters(s), "tasks");
    return section("tasks", "Tasks active in the window", () =>
      table(["task", "title", "status", "size", "complexity", "process", "closed", "flags"],
        selected.rows.map((t) => [taskLink(t.task), t.title, t.status, t.size ?? "–", t.complexity ?? "–",
          t.process ?? "–", t.closed_day ?? "–", t.flags.join(", ") || "–"])), selected);
  }

  function context(s) {
    const sessions = A.select(A.rows(S, "sessions"), filters(s), "context");
    const usage = A.select(A.rows(S, "usage"), filters(s), "spend").rows;
    return section("context", "Context and cache", () => [
      el("h3", null, "Median turn-one context (main sessions started in the selection)"),
      table(["project", "harness", "sessions", "median"],
        A.groupBy(A.mainSessions(sessions.rows).filter((r) => r.turn_one_context !== null), ["project", "harness"])
          .map((g) => [g.key.project, g.key.harness, g.rows.length, num(A.median(g.rows.map((r) => r.turn_one_context)))])),
      el("h3", null, "Cached share of context"),
      table(["project", "harness", "cached share"], A.groupBy(usage, ["project", "harness"]).map((g) => {
        const all = sum(g.rows, (r) => r.context_tokens);
        return [g.key.project, g.key.harness, pct(all ? sum(g.rows, (r) => r.cached_tokens) / all : null)];
      })),
    ], sessions);
  }

  function trendChart(rows, field, label) {
    const values = rows.map((r) => r[field]).filter((v) => v !== null && v !== undefined);
    if (!values.length) return el("p", {class: "note"}, `${label}: No observed values.`);
    const dates = [...new Set(rows.map((r) => r.day))].sort();
    const harnesses = [...new Set(rows.map((r) => r.harness))].sort();
    const low = Math.min(0, ...values), high = Math.max(low + 1, ...values);
    const width = Math.min(560, Math.max(240, (window.innerWidth || 1100) - 96));
    const x = (day) => 48 + dates.indexOf(day) * (width - 64) / Math.max(1, dates.length - 1);
    const y = (value) => 140 - (value - low) * 120 / (high - low);
    const svg = document.createElementNS(SVG, "svg");
    for (const [k, v] of Object.entries({viewBox: `0 0 ${width} 165`, class: "chart trend-chart",
      role: "img", "aria-label": label + "; daily observations, gaps are missing; full values in the table"})) svg.setAttribute(k, v);
    const part = (tag, attrs, text) => {
      const node = document.createElementNS(SVG, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      if (text !== undefined) node.textContent = text;
      svg.append(node);
      return node;
    };
    for (const v of [low, high]) {
      part("line", {x1: 48, x2: width - 16, y1: y(v), y2: y(v), class: "trend-grid"});
      part("text", {x: 0, y: y(v) + 4}, num(v));
    }
    harnesses.forEach((h, i) => {
      let points = [];
      const flush = () => {
        if (points.length) part("path", {d: points.map((p, j) => `${j ? "L" : "M"}${p[0]},${p[1]}`).join(" "),
          ...series(h), "stroke-dasharray": i % 2 ? "5 3" : "none"});
        points = [];
      };
      dates.forEach((day) => {
        const row = rows.find((r) => r.harness === h && r.day === day);
        const value = row ? row[field] : null;
        if (value === null || value === undefined) { flush(); return; }
        points.push([x(day), y(value)]);
        const dot = part("circle", {cx: x(day), cy: y(value), r: 3, ...series(h)});
        const title = document.createElementNS(SVG, "title");
        title.textContent = `${day}${row.partial ? " (partial)" : ""} ${h}: ${num(value)}`;
        dot.append(title);
      });
      flush();
    });
    return el("figure", null, el("h3", null, label), svg,
      el("div", {class: "legend"}, harnesses.map((h, i) =>
        el("span", {class: "key", ...series(h)}, `${h}${i % 2 ? " (dashed)" : " (solid)"}`))),
      el("figcaption", null, `${dates[0]} – ${dates[dates.length - 1]}. Points are observed values; gaps are missing.`));
  }

  function usageTable(title, headers, rows) {
    return el("div", {class: "trend-table", tabindex: 0, role: "region", "aria-label": title}, table(headers, rows, title));
  }

  function usageTrends(s) {
    const picked = A.usageTrend(S, s);
    if (picked.status === "missing") return el("section", {id: "usage_trend"}, el("h2", null, "Usage trends"),
      el("p", {class: "note"}, "Rebuild the snapshot with obs dashboard build to show task-associated usage trends."));
    return section("usage_trend", "Usage trends", () => {
      const unit = picked.rows[0]?.unit || "tokens";
      const option = (metric) => {
        const o = el("option", {value: metric}, metric.replaceAll("_", " "));
        o.selected = metric === picked.metric;
        return o;
      };
      const detail = (title, headers, rows) => el("details", null,
        el("summary", null, `${title} (${rows.length} rows)`), usageTable(title, headers, rows));
      const list = (value) => (value || []).join(", ") || "–";
      return [
        el("p", {class: "note"}, "Task-associated main sessions: implementation, design, review and scoping; descendants roll into their root. " +
          "Buckets use the root start day; usage covers its indexed lifetime through the build. Context growth alone does not establish a quality regression."),
        el("div", {class: "filters"}, el("label", {for: "usage-metric"}, "Metric"),
          el("select", {id: "usage-metric", onchange: (e) => go({usage_metric: e.target.value})}, picked.metrics.map(option))),
        el("p", {class: "note"}, `${unit}. Adjusted index = session value / its size/complexity baseline; 1 is that baseline. ` +
          "Fallback: cell with at least 8 rated sessions, then size with at least 8, then all rated. Nulls are unavailable; a recorded zero stays zero. " +
          "Unrated shares cover observed values only. Partial buckets are clipped by the window."),
        picked.metric === "weighted" ? el("p", {class: "note"},
          "Illustrative Claude input-equivalent tokens: input + 1.25 × cache write + 0.1 × cache read + 5 × output. " +
          "Codex has no established weighting basis. The cost report billing proxy is uncached input + output; neither proxy is an invoice.") : null,
        el("div", {class: "trend-plots"}, trendChart(picked.rows, "mean", `Raw mean (${unit})`),
          trendChart(picked.rows, "adjusted_mean", "Size/complexity adjusted index")),
        usageTable("Daily task-session usage", ["day", "harness", "mean", "median", "adjusted index", "sessions", "rated", "observed", "adjusted n", "missing", "unrated share", "share basis", "observed total", "unrated total", "fallback counts"],
          [...picked.rows].sort((a, b) => a.day.localeCompare(b.day) || a.harness.localeCompare(b.harness)).map((r) => [r.day + (r.partial ? " (partial)" : ""), r.harness, num(r.mean), num(r.median), num(r.adjusted_mean),
            r.n_sessions, r.n_rated, r.n_observed, r.n_adjusted, r.n_missing, pct(r.unrated_share), r.unrated_share_basis,
            num(r.total_observed), num(r.unrated_observed), JSON.stringify(r.fallback_counts)])),
        detail("Composition", ["day", "harness", "piece", "mean", "median", "unit", "observed n", "bytes", "scope", "calibration", "coverage flags"],
          picked.composition.map((r) => [r.day, r.harness, r.piece, num(r.mean), num(r.median), r.unit, r.n_observed, num(r.bytes),
            list(r.scopes), list(r.ratio_sources), list(r.flags)])),
        el("p", {class: "note"}, "Composition uses calibrated estimates and the existing zero-recorded-piece convention; unobserved categories stay unknown. " +
          "A context-file sweep records intended context, not proof of loading. Unattributed tokens and negative remainders are retained."),
        detail("Distinct recorded skills per session", ["day", "harness", "distinct recorded skills/session", "cohort", "sessions with a recorded skill", "recorded reads/invocations"],
          picked.skill_summary.map((r) => [r.day + (r.partial ? " (partial)" : ""), r.harness, num(r.distinct_skills_mean), r.n_sessions, r.sessions_with_recorded_skill, num(r.recorded_calls)])),
        detail("Skills", ["day", "harness", "skill", "sessions with occurrence", "cohort", "share", "recorded reads/invocations", "evidence"],
          picked.skills.map((r) => [r.day, r.harness, r.skill, r.sessions_with_occurrence, r.n_sessions, pct(r.share), r.calls, list(r.evidence)])),
        el("p", {class: "note"}, "Distinct skill names count once per root, including children and repeated/ranged reads. " +
          "Means and shares use the full qualifying cohort; a cohort with no recorded skill has mean 0, an empty bucket has none. " +
          "No recorded occurrence is not proof of no loading."),
        detail("Harness versions", ["day", "harness", "version", "sessions"],
          picked.versions.map((r) => [r.day, r.harness, r.version ?? "unknown version", r.sessions])),
        detail("Coverage and qualification diagnostics", ["harness", "reason", "root session", "missing members", "metric/input", "known rows", "detail"],
          picked.diagnostics.map((r) => [r.harness ?? "–", r.reason, r.session ?? "–", list(r.missing_members), r.metric ?? r.column ?? "–", num(r.known_owned_rows), r.limit ?? r.scope ?? "–"])),
      ];
    }, picked);
  }

  function skills(s) {
    const selected = A.select(A.rows(S, "skills"), filters(s), "skills");
    return section("skills", "Skills", () => table(["skill", "harness", "provenance", "calls"],
      A.groupBy(selected.rows, ["skill", "harness", "kind"])
        .sort((a, b) => sum(b.rows, (r) => r.calls) - sum(a.rows, (r) => r.calls))
        .map((g) => [g.key.skill, g.key.harness, g.key.kind,
          drillLink("skills", "skills", "calls", g.key, num(sum(g.rows, (r) => r.calls)))])),
      selected);
  }

  function coverage(s) {
    const selected = A.select(A.rows(S, "coverage"), filters(s), "coverage");
    const missing = S.measures.filter((m) => !m.available && (!s.harness || m.harness === s.harness));
    return section("coverage", "Coverage", () => [
      table(["harness", "project", "sessions", "effort known", "effort unknown", "missing files",
             "unowned turns", "unowned calls", "unowned skill calls"],
        selected.rows.map((r) => [r.harness, r.project ?? "unresolved", r.sessions, r.effort_known,
          r.effort_unknown, r.missing_files, r.unowned_responses, r.unowned_calls, r.unowned_skill_calls])),
      el("h3", null, "Not recorded"),
      table(["harness", "measure", "why", "waiting on"],
        missing.map((m) => [m.harness, m.measure, m.reason, m.waiting_on.join(", ") || "–"])),
    ], selected);
  }

  // Outcome measures: comparison cells over claim attribution,
  // with both attributions' retained/total tables and the cross-check beside them, one
  // factor at a time. The snapshot carries no mean for a suppressed comparison or a cell
  // under five.
  function outcomes(s) {
    const value = (v) => (v === null ? "unassigned" : String(v));
    const shownValue = (v) => (v === null ? "–" : typeof v === "number" ? num(v) : String(v));
    const stratum = (text) => Object.entries(JSON.parse(text)).map(([k, v]) => `${k}=${v ?? "–"}`).join(" ");
    const retained = A.rows(S, "outcomes_retained");
    const skill = (f) => f.startsWith("skill:");
    const factors = [...new Set(retained.map((r) => r.factor))]
      .sort((a, b) => (skill(a) - skill(b)) || a.localeCompare(b));
    const factor = factors.includes(s.factor) ? s.factor : factors.includes("harness") ? "harness" : factors[0];
    const mine = (name) => A.rows(S, name).filter((r) => r.factor === factor);
    const cells = mine("outcomes");
    const suppressed = cells.filter((r) => r.suppressed).length;
    const coverageRows = A.rows(S, "outcomes_coverage");
    const single = coverageRows.find((r) => r.part === "comparisons_under_two_values" && r.name === factor);
    const omitted = single ? single.value : 0;
    const windows = A.rows(S, "outcomes_windows");
    const option = (v) => {
      const o = el("option", {value: v}, v);
      o.selected = v === factor;
      return o;
    };
    return section("outcomes", "Outcomes by factor (review rounds and after close)", () => [
      el("p", {class: "note"}, "Historical associations suggest rather than establish that a factor caused " +
        "a difference. A unit counts under a factor value only when claim attribution names one participant; " +
        "the rest stay in every denominator as unassigned. The page's window and filters do not apply here: " +
        "every row covers every project, over the window its scope names below."),
      el("h3", null, "Windows"),
      table(["scope", "measures", "units"], windows.map((w) => [w.scope, w.measures, w.label])),
      el("p", {class: "note"}, "Task measures have their own window: a task counts once its follow-up is " +
        "over, so it closed before the page's window began. Retained and cross-check rows with artifact " +
        "task follow the tasks window; the others follow the rounds window."),
      el("h3", null, "Measures M1–M7"),
      table(["measure", "name", "value", "scope", "validation"], A.rows(S, "outcomes_measures").map((r) =>
        [r.measure, r.name, shownValue(r.value), r.scope,
         r.unvalidated ? el("span", {class: "stale"}, `unvalidated: ${r.unvalidated}`) : "–"])),
      el("h3", null, "Coverage"),
      table(["part", "name", "count"], coverageRows.filter((r) => r.part !== "comparisons_under_two_values").map((r) =>
        [r.part, r.name || "–", num(r.value)])),
      factors.length ? el("nav", {class: "filters"}, el("label", null, "factor ",
        el("select", {onchange: (e) => go({factor: e.target.value})}, factors.map(option)))) : null,
      el("h3", null, `Comparisons by ${factor ?? "factor"} (claim attribution)`),
      omitted ? el("p", {class: "note"}, `${omitted} comparisons by ${factor} have fewer than two values and ` +
        "compare nothing; they are left out here and listed by obs outcomes report.") : null,
      suppressed ? el("p", {class: "stale"}, `${suppressed} of ${cells.length} cells belong to suppressed ` +
        "comparisons: unassigned (over half the stratum has no single participant), low_retention (a " +
        "compared value keeps under half its units attributed) or unvalidated (the measure missed its " +
        "validation target). They show counts " +
        "only; read the retained/total table below instead.") : null,
      cells.length ? table(["measure", "scope", "stratum", "value", "attributed / total", "n", "mean"],
        cells.map((r) => [r.measure, r.scope, stratum(r.stratum), String(r.value), `${r.attributed} / ${r.total}`,
          r.n, r.suppressed ? el("span", {class: "pending"}, `suppressed: ${r.suppressed_reason}`)
            : r.mean === null ? el("span", {class: "pending"}, "under 5") : num(r.mean)]))
        : el("p", {class: "pending"}, `No comparison by ${factor ?? "any factor"} has two or more values.`),
      el("h3", null, `Retained / total by attribution method, ${factor ?? "factor"}`),
      table(["method", "value", "artifact", "total", "attributed", "several", "unknown", "mixed",
             "incomplete (unresolved)", "incomplete (uncleared)"],
        mine("outcomes_retained").map((r) => [r.method, value(r.value), r.artifact, r.total, r.attributed,
          r.several, r.unknown, r.mixed, r.incomplete_unresolved, r.incomplete_uncleared])),
      el("h3", null, `Cross-check: claim against write attribution, ${factor ?? "factor"}`),
      table(["claim value", "artifact", "total", "agree", "write unavailable", "contradicted", "claim unavailable"],
        mine("outcomes_cross").map((r) => [value(r.value), r.artifact, r.total, r.agree,
          r.write_unavailable, r.contradicted, r.claim_unavailable])),
    ]);
  }

  // An invalid hash (hand-edited or stale) — say so and offer close, rather than let it
  // throw inside render().
  function invalidDrill() {
    return el("section", {id: "drill", class: "drill"}, el("h2", null, "Unknown view"),
      el("p", {class: "note"}, "This drill-down link is not valid here."),
      el("p", null, link("close", {drill: "", keys: ""})));
  }

  function drillPanel(s) {
    if (!s.drill) return null;
    const [tableName, sectionName, value] = s.drill.split("|");
    let keys;
    try {
      keys = s.keys ? JSON.parse(s.keys) : {};
    } catch (e) {
      return invalidDrill();
    }
    if (!S.tables[tableName] || !A.SUPPORT[sectionName] || !A.VALUES[value]) return invalidDrill();
    const picked = A.pick(S, tableName, sectionName, filters(s), keys);
    const selected = picked.rows;
    const {roots, excluded} = A.drill(S, selected, value);
    const lines = [];
    const walk = (nodes, depth) => {
      for (const n of nodes) {
        lines.push([el("span", {style: `padding-left:${depth * 1.2}em`}, sessionLink(n.key)),
          n.session ? n.session.project ?? "unresolved" : "–", n.session ? n.session.model_first ?? "–" : "–",
          num(n.total)]);
        walk(n.children, depth + 1);
      }
    };
    walk(roots, 0);
    const where = Object.entries(keys).map(([k, v]) => `${k} ${v}`).join(", ");
    return el("section", {id: "drill", class: "drill"},
      el("h2", null, `Sessions behind ${value} in ${tableName}${where ? " for " + where : ""}`),
      disabledNotes(picked),
      el("p", null, `Clicked total ${num(sum(selected, (r) => A.VALUES[value](r) ?? 0))}; the sessions below ` +
        `sum to ${num(A.treeTotal(roots))}`, excludedNote({excluded}), ". ", link("close", {drill: "", keys: ""})),
      table(["session", "project", "first model", value], lines));
  }

  function sessionDetail(s) {
    if (!s.session) return null;
    const info = A.rows(S, "sessions").find((r) => r.session === s.session);
    // The page's filters apply here too; the panel says which do not.
    const mine = (name) => A.pick(S, name, "sessions", filters(s), {session: s.session});
    const usage = mine("usage"), tools = mine("tools"), failed = mine("failed_calls");
    const failedCount = info ? A.countRecorded(S, [info.harness], failed.rows.length, "failed_calls") : null;
    const children = A.rows(S, "sessions").filter((r) => r.parent === s.session);
    const copy = el("button", {onclick: () => navigator.clipboard &&
      navigator.clipboard.writeText(`${s.session} ${info ? info.transcript : ""}`)}, "copy key and transcript path");
    return el("section", {id: "session", class: "drill"}, el("h2", null, "Session " + s.session), copy,
      info ? el("p", null, `${info.project ?? "unresolved"} · ${info.harness} · `,
          info.parent ? ["subagent of ", sessionLink(info.parent), " · "] : null,
          `${when(info.start_ms)} – ${when(info.end_ms)} · ${info.transcript}`)
        : el("p", {class: "note"}, "No session row: it has no owned events in the window."),
      info && info.tasks.length ? el("p", null, "Tasks: ", info.tasks.map((t) => [taskLink(t), " "])) : null,
      el("p", {class: "note"}, "Rows below follow the page's window and filters."),
      disabledNotes(usage),
      el("h3", null, "Usage"),
      table(["day", "model", "turns", "context", "billing proxy"], usage.rows.map((r) =>
        [r.day, r.model ?? "unknown", num(r.turns), num(r.context_tokens), num(bill(r))])),
      el("h3", null, "Tools"),
      table(["day", "model", "tool", "calls", "errors"], tools.rows.map((r) =>
        [r.day, r.model ?? "unknown", r.tool, num(r.calls), r.errors === null ? "not recorded" : num(r.errors)])),
      el("h3", null, "Failed calls"),
      failedCount && failedCount.status === "not_recorded"
        ? el("p", {class: "pending"}, "Not recorded for this harness", excludedNote(failedCount))
        : table(["at", "tool", "model", "mode", "kind"], failed.rows.map((r) =>
            [when(r.at_ms), r.tool, r.model ?? "unknown", r.mode ?? "–", r.kind ?? "–"])),
      children.length ? el("p", null, "Subagents: ", children.map((c) => [sessionLink(c.session), " "])) : null,
      el("p", null, link("close", {session: ""})));
  }

  function taskDetail(s) {
    if (!s.task) return null;
    const info = A.rows(S, "tasks").find((r) => r.task === s.task);
    // The page's filters apply here too; whole-task stages say which they cannot honour.
    const spent = A.pick(S, "task_usage", "task_spend", filters(s), {task: s.task});
    const stages = A.pick(S, "task_stages", "task_stages", filters(s), {task: s.task});
    const diagnostics = A.pick(S, "task_diagnostics", "diagnostics", filters(s), {},
                               (r) => r.task === s.task || r.tasks.includes(s.task));
    return el("section", {id: "task", class: "drill"}, el("h2", null, "Task " + s.task),
      info ? el("p", null, `${info.title} · ${info.status} · ${info.project} · size ${info.size ?? "–"} · ` +
          `complexity ${info.complexity ?? "–"} · process ${info.process ?? "–"}`)
        : el("p", {class: "note"}, "Not active in the window."),
      info && info.flags.length ? el("p", {class: "stale"}, "Attribution problems: " + info.flags.join(", ") +
        " — its spend here may be understated.") : null,
      el("p", {class: "note"}, "Rows below follow the page's window and filters."),
      el("h3", null, "Attributed spend (inferred)"),
      disabledNotes(spent),
      table(["stage", "session", "day", "model", "turns", "billing proxy"], spent.rows.map((r) =>
        [r.stage, sessionLink(r.session), r.day, r.model ?? "unknown", num(r.turns), num(bill(r))])),
      el("h3", null, "Whole-task stages"),
      disabledNotes(stages),
      table(["scope", "stage", "visits", "back-edges", "turns", "billing proxy", "wall hours"], stages.rows.map((r) =>
        [r.scope, r.stage, r.visits, r.back_edges, num(r.turns), num(bill(r)), num(r.wall_hours)])),
      el("h3", null, "Diagnostics"),
      disabledNotes(diagnostics),
      table(["kind", "session", "day", "count", "turns"], diagnostics.rows.map((r) =>
        [r.kind, r.session ? sessionLink(r.session) : "–", r.day, num(r.count), num(r.turns)])),
      el("p", null, link("close", {task: ""})));
  }

  // The Lore context comparison: a replayed receipt's dated cells and verdicts, never a
  // current observation. The report and this panel read the same receipt.
  function loreContext() {
    const view = S.lore_context;
    if (!S.sections.lore_context) return null;  // a snapshot built before the panel existed
    return section("lore_context", "Lore context comparison (dated receipt)", () => {
      if (!view || view.status !== "ok") {
        return el("p", {class: "note"}, "Unavailable: build with --lore-context-receipt to show a receipt.");
      }
      const day = (ms) => new Date(ms).toISOString().slice(0, 10);
      const mean = (v) => (v === null ? "–" : num(Math.round(v)));
      const projectionLabel = (p) => (p.status === "unsupported" && p.decision
        ? `unsupported (user-authorized: ${p.decision})` : p.status);
      const parts = [
        el("p", null, `${view.role} window ${day(view.window.since_ms)} to ${day(view.window.until_ms - 1)} UTC, ` +
          `receipt ${view.receipt_sha256.slice(0, 12)} captured ${day(view.captured_at_ms)}; threshold ` +
          `${num(view.threshold.bytes)} bytes per measured launch (${view.threshold.status}); projection ` +
          `${projectionLabel(view.projection)}.`),
        el("p", {class: "note"}, "Launch U is the global file F plus all initial hook text H, in bytes. " +
          "Whole-session means cover complete sessions only, as exact Lore bytes (lower) and with mixed text (upper)."),
        table(["project", "harness", "role", "exposure", "K/N", "mean F", "mean H", "mean U", "verdict", "complete",
               "whole lower", "whole upper"],
          view.cells.map((c) => [c.project, c.harness, c.role, c.exposure, `${c.measured}/${c.eligible}`, mean(c.mean_F),
            mean(c.mean_H), mean(c.mean_U), c.verdict, c.complete, mean(c.whole_lower_mean),
            mean(c.whole_upper_mean)])),
      ];
      if (view.comparison) {
        parts.push(el("h3", null, `Compared with before receipt ${view.before_receipt_sha256.slice(0, 12)}`),
          table(["project", "harness", "role", "before", "after", "transition", "launch U change"],
            view.comparison.map((e) => [e.project, e.harness, e.role, e.before ?? "–", e.after ?? "–",
              e.transition, e.launch_mean_U ? mean(e.launch_mean_U.absolute) : "–"])));
      }
      return parts;
    });
  }

  function render() {
    if (!S) {
      main.replaceChildren(el("p", {class: "error"}, "No snapshot here: run obs dashboard build."));
      return;
    }
    if (S.schema !== 1) {
      main.replaceChildren(el("p", {class: "error"},
        `This page reads snapshot schema 1; snapshot.js has schema ${S.schema}. Rebuild with a matching obs.`));
      return;
    }
    const s = state();
    renderHeader(s);
    const empty = A.rows(S, "usage").length ? null : el("p", {class: "note"}, "No activity in the snapshot window.");
    main.replaceChildren(...[empty, drillPanel(s), sessionDetail(s), taskDetail(s), attention(s), spend(s),
      costPerTask(s), toolFailures(s), friction(s),
      section("loops", "Loops", () => null), section("tests", "Tests", () => null), section("ci", "CI", () => null),
      sessionsList(s), tasksList(s), context(s), usageTrends(s), skills(s), coverage(s), outcomes(s),
      loreContext()].filter(Boolean));
  }

  window.addEventListener("hashchange", render);
  render();
})();
