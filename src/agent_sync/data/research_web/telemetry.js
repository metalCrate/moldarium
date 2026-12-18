"use strict";

const el = id => document.getElementById(id);
const syncLinks = () => {
  el("library-link").hash = location.hash;
  el("import-link").hash = location.hash;
  el("hub-link").hash = location.hash;
};
syncLinks();

function node(tag, value, cls = "") {
  const e = document.createElement(tag);
  e.textContent = value;
  if (cls) e.className = cls;
  return e;
}

function renderTable(table, headers, rows, numericCols = new Set()) {
  table.replaceChildren();
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = node("td", "No data recorded yet.", "empty-note");
    td.colSpan = Math.max(1, headers.length);
    tr.append(td);
    table.append(tr);
    return;
  }
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  headers.forEach((h, i) => headRow.append(node("th", h, numericCols.has(i) ? "num" : "")));
  thead.append(headRow);
  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    row.forEach((cell, i) => {
      const td = document.createElement("td");
      if (numericCols.has(i)) td.className = "num";
      if (cell instanceof Node) td.append(cell);
      else td.textContent = cell == null ? "—" : String(cell);
      tr.append(td);
    });
    tbody.append(tr);
  }
  table.append(thead, tbody);
}

function outcomeBadge(outcome) {
  const cls = outcome === "ok" || outcome === "partial" ? "badge" : outcome === "empty" ? "badge empty" : "badge err";
  return node("span", outcome, cls);
}

function renderKpis(data) {
  const box = el("kpis");
  box.replaceChildren();
  const mcp = data.mcp;
  const totalOk = mcp.by_tool.reduce((s, r) => s + (r.ok_calls || 0), 0);
  const hitRate = mcp.total_calls ? Math.round((totalOk / mcp.total_calls) * 100) : 0;
  const okWs = data.workspaces.filter(w => w.status === "ok");
  const totalRecords = okWs.reduce((s, w) => s + (w.records_total || 0), 0);
  const totalEvents = okWs.reduce((s, w) => s + (w.events_total || 0), 0);
  const totalSessions = okWs.reduce((s, w) => s + (w.sessions_total || 0), 0);
  let embDone = 0, embTotal = 0;
  for (const w of okWs) {
    const [a, b] = String(w.embeddings_chunks || "0/0").split("/").map(Number);
    embDone += a || 0;
    embTotal += b || 0;
  }

  const cards = [
    ["MCP Calls", String(mcp.total_calls), `${hitRate}% ok/hit · ~${mcp.total_estimated_tokens} tokens`],
    ["Workspaces", `${okWs.length} / ${data.workspaces.length}`, `${totalRecords} records · ${totalSessions} sessions · ${totalEvents} events`],
    ["Embeddings", `${embDone} / ${embTotal}`, embTotal ? `${Math.round((embDone / embTotal) * 100)}% chunks embedded` : "No chunks indexed"],
  ];
  for (const [label, big, sub] of cards) {
    const card = document.createElement("div");
    card.className = "kpi";
    card.append(node("small", label), node("strong", big), node("span", sub));
    box.append(card);
  }
}

async function loadTelemetry() {
  const msg = el("message");
  const btn = el("refresh");
  btn.disabled = true;
  msg.textContent = "Loading telemetry…";
  try {
    const response = await fetch("/api/telemetry", {
      headers: {"X-Moldarium-Import": location.hash.slice(1)}
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not load telemetry.");

    renderKpis(data);
    renderTable(
      el("tools-table"),
      ["Tool", "Calls", "OK", "Empty", "Errors", "OK %", "Avg ms", "Est. Tokens", "Avg / call", "Max / call"],
      data.mcp.by_tool.map(r => {
        const rate = r.calls ? `${Math.round(((r.ok_calls || 0) / r.calls) * 100)}%` : "0%";
        return [r.tool_name, r.calls, r.ok_calls, r.empty_calls, r.error_calls, rate, r.avg_ms,
                r.total_tokens, r.avg_tokens, r.max_tokens];
      }),
      new Set([1, 2, 3, 4, 5, 6, 7, 8, 9])
    );

    renderTable(
      el("models-table"),
      ["Model", "Version", "Calls", "OK", "Hit Rate", "Avg ms", "Est. Tokens"],
      (data.mcp.by_model || []).map(r => {
        const rate = r.calls ? `${Math.round(((r.ok_calls || 0) / r.calls) * 100)}%` : "0%";
        return [r.caller_model || "unk", r.caller_model_version || "—", r.calls, r.ok_calls, rate, r.avg_ms, r.total_tokens];
      }),
      new Set([2, 3, 4, 5, 6])
    );

    const seen = r => String(r.last_seen || "").replace("T", " ").slice(0, 16);
    renderTable(
      el("clients-table"),
      ["Harness (MCP client)", "Server", "Calls", "Errors", "Last seen (UTC)"],
      (data.mcp.by_client || []).map(r => [r.client_name, r.server_mode, r.calls, r.error_calls, seen(r)]),
      new Set([2, 3])
    );

    renderTable(
      el("usage-workspaces-table"),
      ["Workspace", "Calls", "Errors", "Writes", "Last seen (UTC)"],
      (data.mcp.by_workspace || []).map(r => [
        r.name || `unregistered (${String(r.workspace_id).slice(3, 11)})`,
        r.calls, r.error_calls, r.writes, seen(r),
      ]),
      new Set([1, 2, 3])
    );

    renderTable(
      el("writes-table"),
      ["Category", "Status", "Attempts", "Written"],
      (data.mcp.by_write || []).map(r => [r.record_category, r.record_status || "—", r.calls, r.ok_calls]),
      new Set([2, 3])
    );

    renderTable(
      el("errors-table"),
      ["Tool", "Error class", "Calls", "Last seen (UTC)"],
      (data.mcp.by_error || []).map(r => [r.tool_name, r.error_class, r.calls, seen(r)]),
      new Set([2])
    );

    renderTable(
      el("workspaces-table"),
      ["Workspace", "Type", "Status", "Rev / Events", "Records", "Sessions", "FTS5 Index", "Embeddings"],
      data.workspaces.map(w => {
        if (w.status !== "ok") {
          return [w.name, w.type, outcomeBadge(w.status), "—", "—", "—", "—", "—"];
        }
        return [
          w.name,
          w.type,
          outcomeBadge("ok"),
          w.events_total,
          `${w.records_total} (${w.records_accepted} acc / ${w.records_proposed} prop)`,
          w.sessions_total,
          w.index_exists ? `${w.index_expected} items` : `not built (${w.index_expected})`,
          w.embeddings_chunks,
        ];
      }),
      new Set([3, 5])
    );

    renderTable(
      el("recent-table"),
      ["Time (UTC)", "Tool", "Model", "Mode", "Outcome", "Kind", "Hits", "Tokens", "ms", "Query / Error / Category"],
      data.mcp.recent_calls.map(c => {
        const modelLabel = c.caller_model_version
          ? `${c.caller_model} ${c.caller_model_version}`
          : (c.caller_model && c.caller_model !== "unk" ? c.caller_model : (c.client_name || "unk"));
        return [
          String(c.recorded_at || "").replace("T", " ").slice(0, 19),
          c.tool_name,
          modelLabel,
          c.server_mode,
          outcomeBadge(c.outcome),
          c.query_kind || "—",
          c.hit_count == null ? "—" : c.hit_count,
          c.estimated_returned_tokens,
          c.duration_ms,
          c.query_text || c.error_class || c.record_category || "—",
        ];
      }),
      new Set([6, 7, 8])
    );

    const since = data.mcp.first_recorded_at
      ? ` · since ${String(data.mcp.first_recorded_at).slice(0, 10)}` : "";
    msg.textContent = `Telemetry DB: ${data.mcp.db_path}${since}. Older rows may lack workspace, write and error fields.`;
  } catch (error) {
    msg.textContent = error.message;
  } finally {
    btn.disabled = false;
  }
}

el("refresh").onclick = loadTelemetry;
window.addEventListener("hashchange", () => {
  syncLinks();
  if (location.hash.length > 1) loadTelemetry();
});

loadTelemetry();
