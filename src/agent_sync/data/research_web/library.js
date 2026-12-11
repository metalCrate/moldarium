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
let listButtons = new Map();
const collapsed = new Set();
const backStack = [];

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

function itemButton(item, onClick = () => select(item), markCurrent = true) {
  const button = node("button", item.title);
  button.type = "button";
  button.className = "item";
  button.append(node("small", item.record ? item.key + " · " + item.record.status : item.key));
  if (markCurrent && item === selected) button.setAttribute("aria-current", "true");
  button.onclick = onClick;
  return button;
}

function branch(id, title) {
  const group = document.createElement("details");
  group.open = !collapsed.has(id);
  group.addEventListener("toggle", () => {
    if (group.open) collapsed.delete(id);
    else collapsed.add(id);
  });
  group.append(node("summary", title));
  return group;
}

function drawItems() {
  const query = filter.value.trim().toLowerCase();
  const matches = items.filter(item => [item.title, item.key, ...(item.record?.files || []),
    ...(item.record?.evidence || [])].some(value => value.toLowerCase().includes(query)));
  const box = el("items");
  box.replaceChildren();
  listButtons = new Map();
  el("message").textContent = matches.length + " of " + items.length + " items";
  const makeListButton = item => {
    const button = itemButton(item);
    listButtons.set(item, button);
    return button;
  };
  if (!matches.length) {
    box.append(node("p", query ? "No matching items." : "No records or reports in this workspace."));
  } else if (view === "tree") {
    const root = branch("root", workspace.selectedOptions[0].textContent);
    for (const kind of ["Records", "Reports"]) {
      const subset = matches.filter(item => item.kind === kind);
      if (!subset.length) continue;
      const group = branch(kind, kind + " (" + subset.length + ")");
      group.append(...subset.map(makeListButton));
      root.append(group);
    }
    box.append(root);
  } else {
    for (const item of matches) box.append(makeListButton(item));
  }
  drawDetailNav();
}

function revealInList(item) {
  const button = listButtons.get(item);
  if (!button) return;
  let parent = button.parentElement;
  while (parent && parent !== el("items")) {
    if (parent.tagName === "DETAILS" && !parent.open) parent.open = true;
    parent = parent.parentElement;
  }
  button.scrollIntoView({block: "nearest"});
}

function drawDetailNav() {
  const nav = el("detail-nav");
  nav.replaceChildren();
  if (!selected) {
    nav.hidden = true;
    return;
  }
  if (backStack.length) {
    const previous = backStack[backStack.length - 1];
    const label = previous.title.length > 48 ? previous.title.slice(0, 48) + "…" : previous.title;
    const back = node("button", "← Back to " + label);
    back.type = "button";
    back.onclick = () => select(backStack.pop(), {fromBack: true});
    nav.append(back);
  }
  if (filter.value.trim() && !listButtons.has(selected)) {
    const note = node("span", "Hidden by current filter");
    note.className = "filter-note";
    const clear = node("button", "Show in list");
    clear.type = "button";
    clear.onclick = () => {
      filter.value = "";
      drawItems();
      revealInList(selected);
    };
    nav.append(note, clear);
  }
  nav.hidden = !nav.childNodes.length;
}

function select(item, {fromEdge = false, fromBack = false} = {}) {
  if (fromEdge && selected && selected !== item) {
    backStack.push(selected);
    if (backStack.length > 50) backStack.shift();
  } else if (!fromBack) {
    backStack.length = 0;
  }
  selected = item;
  if (!item.record && pane === "history") pane = "details";
  for (const button of el("items").querySelectorAll("[aria-current]")) button.removeAttribute("aria-current");
  const current = listButtons.get(item);
  if (current) {
    current.setAttribute("aria-current", "true");
    if (fromEdge || fromBack) revealInList(item);
  }
  drawDetailNav();
  drawDetail();
  if (fromEdge || fromBack) {
    el("title").focus({preventScroll: false});
  } else if (window.matchMedia("(max-width: 680px)").matches) {
    el("detail-panel").scrollIntoView({behavior: "smooth", block: "nearest"});
  }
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
      row.append(
        node("small", edge.label),
        edge.target ? itemButton(edge.target, () => select(edge.target, {fromEdge: true}), false) : node("p", edge.key)
      );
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
  listButtons = new Map();
  collapsed.clear();
  backStack.length = 0;
  filter.value = "";
  filter.disabled = true;
  el("items").replaceChildren();
  drawDetailNav();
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

function workspaceLabel(entry, workspaces) {
  const duplicate = workspaces.some(other => other.id !== entry.id && other.name === entry.name);
  if (!duplicate) return entry.name;
  const parts = entry.path.split(/[\\/]+/).filter(Boolean);
  const parent = parts.length >= 2 ? parts[parts.length - 2] : "";
  if (parent) {
    const label = entry.name + " (" + parent + ")";
    const parentClash = workspaces.some(other => {
      if (other.id === entry.id || other.name !== entry.name) return false;
      const otherParts = other.path.split(/[\\/]+/).filter(Boolean);
      return otherParts.length >= 2 && otherParts[otherParts.length - 2] === parent;
    });
    if (!parentClash) return label;
  }
  return entry.path;
}

async function start() {
  filter.disabled = true;
  workspace.replaceChildren();
  try {
    const {workspaces} = await read();
    for (const entry of workspaces) {
      const option = new Option(workspaceLabel(entry, workspaces), entry.id);
      option.title = entry.path;
      workspace.append(option);
    }
    if (workspaces.length) {
      workspace.disabled = false;
      await loadWorkspace();
    } else {
      workspace.disabled = true;
      el("message").textContent = "No workspaces available.";
    }
  } catch (error) {
    workspace.disabled = true;
    el("message").textContent = error.message;
  }
}

window.addEventListener("hashchange", () => {
  el("import").hash = location.hash;
  if (!workspace.options.length && location.hash.length > 1) start();
});

start();
