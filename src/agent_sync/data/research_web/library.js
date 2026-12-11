"use strict";

const el = id => document.getElementById(id);
const workspace = el("workspace");
const filter = el("filter");
el("import").hash = location.hash;
let items = [];
let selected = null;
let view = "list";
let pane = "details";
let workspaceRequest = 0;
let detailRequest = 0;

function node(tag, value) {
  const element = document.createElement(tag);
  element.textContent = value;
  return element;
}

async function read(params) {
  const query = params ? "?" + new URLSearchParams(params) : "";
  const response = await fetch("/api/library" + query, {
    headers: {"X-Moldarium-Import": location.hash.slice(1)}
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function itemButton(item) {
  const button = node("button", item.title);
  button.className = "item";
  button.append(node("small", item.record ? item.key + " · " + item.record.status : item.key));
  if (item === selected) button.setAttribute("aria-current", "true");
  button.onclick = () => select(item);
  return button;
}

function branch(title) {
  const group = document.createElement("details");
  group.open = true;
  group.append(node("summary", title));
  return group;
}

function drawItems() {
  const query = filter.value.trim().toLowerCase();
  const matches = items.filter(item => [item.title, item.key, ...(item.record?.files || []),
    ...(item.record?.evidence || [])].some(value => value.toLowerCase().includes(query)));
  const box = el("items");
  box.replaceChildren();
  el("message").textContent = matches.length + " of " + items.length + " items";
  if (!matches.length) {
    box.append(node("p", query ? "No matching items." : "No records or reports in this workspace."));
  } else if (view === "tree") {
    const root = branch(workspace.selectedOptions[0].textContent);
    for (const kind of ["Records", "Reports"]) {
      const subset = matches.filter(item => item.kind === kind);
      if (!subset.length) continue;
      const group = branch(kind + " (" + subset.length + ")");
      group.append(...subset.map(itemButton));
      root.append(group);
    }
    box.append(root);
  } else {
    for (const item of matches) box.append(itemButton(item));
  }
}

function select(item) {
  selected = item;
  if (!item.record && pane === "history") pane = "details";
  for (const button of el("items").querySelectorAll("[aria-current]")) button.removeAttribute("aria-current");
  drawItems();
  drawDetail();
}

function connections(item) {
  const edges = [];
  const paths = new Map(items.filter(i => !i.record).map(i => [i.key, i]));
  const records = new Map(items.filter(i => i.record).map(i => [i.key, i]));
  function edge(from, label, inverse, key, to) {
    if (item === from) edges.push({label, key, target: to});
    else if (item === to) edges.push({label: inverse, key: from.key, target: from});
  }
  for (const from of records.values()) {
    const record = from.record;
    for (const path of record.files) {
      edge(from, "References file", "Referenced by", path, paths.get(path.replaceAll("\\", "/")));
    }
    for (const key of record.contradicts) edge(from, "Contradicts", "Contradicted by", key, records.get(key));
    if (record.superseded_by) {
      edge(from, "Superseded by", "Supersedes", record.superseded_by, records.get(record.superseded_by));
    }
  }
  return edges;
}

async function drawDetail() {
  const version = ++detailRequest;
  const item = selected;
  const record = item?.record;
  const box = el("detail");
  box.replaceChildren();
  el("title").textContent = item?.title || "Select an item";
  el("subtitle").textContent = record ? [record.id, record.category, record.status].join(" · ") : item?.key || "";
  el("sections").hidden = !item;
  for (const button of el("sections").children) {
    button.hidden = button.dataset.pane === "history" && !record;
    button.setAttribute("aria-pressed", String(button.dataset.pane === pane));
  }
  if (!item) return;
  if (pane === "links") {
    const edges = connections(item);
    if (!edges.length) box.append(node("p", "No recorded connections."));
    for (const edge of edges) {
      const row = node("div", "");
      row.className = "edge";
      row.append(node("small", edge.label), edge.target ? itemButton(edge.target) : node("p", edge.key));
      box.append(row);
    }
  } else if (pane === "history") {
    box.textContent = "Loading revisions…";
    try {
      const data = await read({workspace: workspace.value, record: item.key});
      if (version !== detailRequest) return;
      box.replaceChildren(node("small", "Latest " + data.history.length + " revisions · newest first"));
      for (const revision of data.history.reverse()) {
        const row = node("div", "");
        row.className = "revision";
        row.append(node("strong", "Revision " + revision.revision + " · " + revision.status),
          node("p", revision.statement), node("small", revision.timestamp));
        box.append(row);
      }
    } catch (error) {
      if (version === detailRequest) box.textContent = error.message;
    }
  } else if (record) {
    box.append(node("p", record.rationale || "No rationale recorded."));
    if (record.evidence.length) {
      const list = node("ul", "");
      list.append(...record.evidence.map(value => node("li", value)));
      box.append(node("strong", "Evidence"), list);
    }
    box.append(node("small", "Revision " + record.revision + " · " + record.timestamp));
  } else {
    box.append(node("p", "Report stored in this workspace."),
      node("small", workspace.selectedOptions[0].title));
  }
}

async function loadWorkspace() {
  const version = ++workspaceRequest;
  selected = null;
  items = [];
  filter.value = "";
  filter.disabled = true;
  el("items").replaceChildren();
  drawDetail();
  el("message").textContent = "Loading workspace…";
  try {
    const data = await read({workspace: workspace.value});
    if (version !== workspaceRequest) return;
    items = [
      ...data.records.map(record => ({kind: "Records", key: record.id, title: record.statement, record})),
      ...data.reports.map(path => ({kind: "Reports", key: path, title: path.split("/").pop()}))
    ];
    filter.disabled = false;
    drawItems();
  } catch (error) {
    if (version === workspaceRequest) el("message").textContent = error.message;
  }
}

workspace.onchange = loadWorkspace;
filter.oninput = drawItems;
for (const button of el("views").children) {
  button.onclick = () => {
    view = button.dataset.view;
    for (const choice of el("views").children) choice.setAttribute("aria-pressed", String(choice === button));
    if (!filter.disabled) drawItems();
  };
}
for (const button of el("sections").children) {
  button.onclick = () => { pane = button.dataset.pane; drawDetail(); };
}

async function start() {
  filter.disabled = true;
  try {
    const {workspaces} = await read();
    for (const entry of workspaces) {
      const duplicate = workspaces.some(other => other.id !== entry.id && other.name === entry.name);
      const option = new Option(duplicate ? entry.path : entry.name, entry.id);
      option.title = entry.path;
      workspace.append(option);
    }
    if (workspaces.length) await loadWorkspace();
    else el("message").textContent = "No workspaces available.";
  } catch (error) {
    el("message").textContent = error.message;
  }
}

start();
