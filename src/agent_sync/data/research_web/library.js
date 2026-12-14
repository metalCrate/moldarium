"use strict";

const el = id => document.getElementById(id);
const workspace = el("workspace");
const folderScope = el("library-folder");

function inFolder(path) {
  return path.replaceAll("\\", "/").startsWith("Docs/Reports/" + folderScope.value + "/");
}
const filter = el("filter");
let documentMatches = new Set();
let searchTimer;
let searchVersion = 0;
el("import").hash = location.hash;
el("telemetry-link").hash = location.hash;
el("hub-link").hash = location.hash;
let items = [];
let selected = null;
let view = "list";
let pane = "details";
let workspaceRequest = 0;
let detailRequest = 0;
let listButtons = new Map();
let graphData = null;
let graphRequest = 0;
let selectedEdge = null;
let selectedClusterId = null;
let activeSuperId = null;
let detailOpenInGraph = false;
let graphScope = "all";
let viewBox = {x: 0, y: 0, w: 960, h: 640};
const simPos = new Map();
let simAlpha = 0;
let simRaf = 0;
let simPaused = false;
let simActiveNodes = [];
let simActiveEdges = [];
let simActiveClusters = [];
let simNodeDegree = new Map();
let hoveredNodeId = null;
let svgNodeEls = new Map();
let svgEdgeEls = [];
let svgHullLayer = null;
const HULL_COLORS = ["#2b6cb0", "#2f855a", "#805ad5", "#c05621", "#2c7a7b", "#b83280", "#b7791f", "#4c51bf"];
let workspaceMeta = new Map();
const collapsed = new Set();
const backStack = [];
const moveDialog = el("move-dialog");
const moveFolder = el("move-folder");
const confirmMove = el("confirm-move");
let reportPaths = new Set();
let moveTarget = null;
let moving = false;
let experimentalNli = false;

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

const DOC_KIND_META = {
  report: {label: "Report", group: "Reports"},
  handoff: {label: "Handoff", group: "Handoffs"},
  task: {label: "Task", group: "Tasks"},
  knowledge_note: {label: "Knowledge note", group: "Knowledge notes"},
  doc: {label: "Document", group: "Docs"},
};
const TREE_GROUPS = ["Records", "Reports", "Handoffs", "Tasks", "Knowledge notes", "Docs"];

function itemButton(item, onClick = () => select(item), markCurrent = true) {
  const button = node("button", item.title);
  button.type = "button";
  button.className = "item";
  const meta = item.record
    ? [item.key, item.record.category, item.record.status].join(" · ")
    : [item.docLabel, item.key].join(" · ");
  button.append(node("small", meta));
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
  const isGraph = view === "graph";
  el("app-main").classList.toggle("graph-mode", isGraph);
  el("items").hidden = isGraph;
  el("graph-wrap").hidden = !isGraph;
  el("detail-close").hidden = !isGraph || !selected;
  el("detail-panel").classList.toggle("island-hidden", isGraph && (!selected || !detailOpenInGraph));
  if (isGraph) {
    ensureGraph();
    return;
  }
  const query = filter.value.trim().toLowerCase();
  const matches = items.filter(item => [
    item.title, item.key, item.docKind || "", item.docLabel || "",
    item.record?.category || "", item.record?.status || "",
    ...(item.record?.files || []), ...(item.record?.evidence || [])
  ].some(value => value.toLowerCase().includes(query)) || (!item.record && documentMatches.has(item.key)));
  const scopedMatches = matches.filter(item =>
    !folderScope.value || (item.record ? item.record.files.some(inFolder) : inFolder(item.key))
  );
  const box = el("items");
  box.replaceChildren();
  listButtons = new Map();
  el("message").textContent = scopedMatches.length + " of " + items.length + " items";
  const makeListButton = item => {
    const button = itemButton(item);
    listButtons.set(item, button);
    return button;
  };
  if (!scopedMatches.length) {
    box.append(node("p", query ? "No matching items." : "No records or documents in this workspace."));
  } else if (view === "tree") {
    const root = branch("root", workspace.selectedOptions[0].textContent);
    for (const kind of TREE_GROUPS) {
      const subset = scopedMatches.filter(item => item.kind === kind);
      if (!subset.length) continue;
      const group = branch(kind, kind + " (" + subset.length + ")");
      const branches = new Map();
      for (const item of subset) {
        let parent = group;
        if (!item.record && item.key.startsWith("Docs/Reports/")) {
          const parts = item.key.split("/").slice(2, -1);
          let path = "";
          for (const part of parts) {
            path += "/" + part;
            if (!branches.has(path)) {
              const sub = branch("reports" + path, part);
              branches.set(path, sub);
              parent.append(sub);
            }
            parent = branches.get(path);
          }
        }
        parent.append(makeListButton(item));
      }
      root.append(group);
    }
    box.append(root);
  } else {
    for (const item of scopedMatches) box.append(makeListButton(item));
  }
  el("nli-panel").hidden = true;
  el("nli-controls").hidden = !experimentalNli;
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
  detailOpenInGraph = true;
  if (!item.record && pane === "history") pane = "details";
  for (const button of el("items").querySelectorAll("[aria-current]")) button.removeAttribute("aria-current");
  const current = listButtons.get(item);
  if (current) {
    current.setAttribute("aria-current", "true");
    if (fromEdge || fromBack) revealInList(item);
  }
  if (view === "graph") {
    el("detail-close").hidden = false;
    el("detail-panel").classList.remove("island-hidden");
  }
  el("nli-panel").hidden = true;
  el("nli-controls").hidden = !experimentalNli;
  drawDetailNav();
  drawDetail();
  if (view === "graph" && graphData) drawGraph();
  if (fromEdge || fromBack) {
    el("title").focus({preventScroll: false});
  } else if (view !== "graph" && window.matchMedia("(max-width: 680px)").matches) {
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
  el("subtitle").textContent = record
    ? [record.id, record.category, record.status].join(" · ")
    : item ? [item.docLabel, item.key].join(" · ") : "";
  el("sections").hidden = !item;
  el("report-actions").hidden = !item || Boolean(record) || !reportPaths.has(item.key);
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
    box.append(node("small", `${item.docLabel || "Document"} · ${workspace.selectedOptions[0].title}`));
    const pre = node("pre", "Loading file contents…");
    pre.className = "file-preview";
    box.append(pre);
    try {
      const data = await read({workspace: workspace.value, file: item.key});
      if (version !== detailRequest) return;
      pre.textContent = data.content + (data.truncated ? "\n\n[Truncated at 200 KiB]" : "");
    } catch (error) {
      if (version === detailRequest) pre.textContent = error.message;
    }
  }
}

async function loadWorkspace({reopen = null} = {}) {
  const version = ++workspaceRequest;
  folderScope.replaceChildren(new Option("Entire workspace", ""));
  selected = null;
  experimentalNli = false;
  reportPaths.clear();
  items = [];
  graphData = null;
  selectedEdge = null;
  selectedClusterId = null;
  activeSuperId = null;
  simPos.clear();
  stopSim();
  listButtons = new Map();
  collapsed.clear();
  backStack.length = 0;
  filter.value = "";
  ++searchVersion;
  clearTimeout(searchTimer);
  documentMatches.clear();
  filter.disabled = true;
  el("items").replaceChildren();
  el("graph-svg").replaceChildren();
  el("graph-info").textContent = "";
  el("graph-progress").hidden = true;
  el("nli-panel").hidden = true;
  el("nli-controls").hidden = !experimentalNli;
  drawDetailNav();
  drawDetail();
  el("message").textContent = "Loading workspace…";
  try {
    const data = await read({workspace: workspace.value});
    if (version !== workspaceRequest) return;
    experimentalNli = data.experimental_nli === true;
    el("nli-controls").hidden = !experimentalNli;
    reportPaths = new Set(data.reports || []);
    folderScope.append(...(data.folders || []).map(path => new Option(path, path)));
    const docs = data.documents || (data.reports || []).map(path => ({
      path, title: path.split("/").pop(), doc_kind: "report"
    }));
    items = [
      ...data.records.map(record => ({kind: "Records", key: record.id, title: record.statement, record})),
      ...docs.map(doc => {
        const meta = DOC_KIND_META[doc.doc_kind] || DOC_KIND_META.doc;
        return {
          kind: meta.group,
          key: doc.path,
          title: doc.title || doc.path.split("/").pop(),
          docKind: doc.doc_kind || "doc",
          docLabel: meta.label,
        };
      })
    ];
    filter.disabled = false;
    if (reopen) {
      const moved = items.find(item => !item.record && item.key === reopen);
      if (moved) select(moved);
    }
    drawItems();
  } catch (error) {
    if (version === workspaceRequest) el("message").textContent = error.message;
  }
}

workspace.onchange = () => {
  document.cookie = "moldarium-library-workspace=" + encodeURIComponent(workspace.value) +
    "; Max-Age=31536000; Path=/; SameSite=Strict";
  return loadWorkspace();
};
el("move-report").onclick = () => {
  if (!selected || !reportPaths.has(selected.key)) return;
  moveTarget = {workspace: workspace.value, source: selected.key};
  el("move-source").textContent = selected.key;
  const currentFolder = selected.key.split("/").slice(2, -1).join("/");
  const folders = ["", ...Array.from(folderScope.options).slice(1).map(option => option.value)];
  moveFolder.replaceChildren(...folders.filter(path => path !== currentFolder)
    .map(path => new Option(path ? "Reports / " + path : "Reports", path)));
  confirmMove.disabled = !moveFolder.options.length;
  el("move-error").textContent = confirmMove.disabled
    ? "Create a destination folder in Import research first." : "";
  moveDialog.showModal();
};
el("cancel-move").onclick = () => moveDialog.close();
moveDialog.oncancel = event => { if (moving) event.preventDefault(); };
confirmMove.onclick = async () => {
  if (!moveTarget || moving || !moveFolder.options.length) return;
  moving = true;
  confirmMove.disabled = true;
  el("cancel-move").disabled = true;
  moveFolder.disabled = true;
  el("move-error").textContent = "";
  try {
    const query = new URLSearchParams({...moveTarget, folder: moveFolder.value});
    const response = await fetch("/api/report-move?" + query, {
      method: "POST", headers: {"X-Moldarium-Import": location.hash.slice(1)}
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    moveDialog.close();
    if (workspace.value === moveTarget.workspace) {
      await loadWorkspace({reopen: result.source_ref});
    }
    el("move-notice").textContent = "Moved to " + result.source_ref
      + (result.index_error ? ". Index refresh failed: " + result.index_error : "");
  } catch (error) {
    el("move-error").textContent = error.message;
  } finally {
    moving = false;
    confirmMove.disabled = false;
    el("cancel-move").disabled = false;
    moveFolder.disabled = false;
  }
};
filter.oninput = () => {
  const version = ++searchVersion;
  const search = filter.value.trim();
  clearTimeout(searchTimer);
  documentMatches.clear();
  const redraw = () => view === "graph" && graphData ? drawGraph() : drawItems();
  redraw();
  if (!search) return;
  searchTimer = setTimeout(async () => {
    try {
      const data = await read({workspace: workspace.value, search});
      if (version !== searchVersion) return;
      documentMatches = new Set(data.matches);
      redraw();
    } catch (error) {
      if (version === searchVersion) el("message").textContent = "Could not search report text. " + error.message;
    }
  }, 250);
};
folderScope.onchange = () => {
  if (view === "graph" && graphData) drawGraph({reheat: 0.6, fit: true});
  else drawItems();
};
el("graph-folder-groups").onchange = () => drawGraph({reheat: 0.6, fit: true});
for (const button of el("views").children) {
  button.onclick = () => {
    view = button.dataset.view;
    for (const choice of el("views").children) choice.setAttribute("aria-pressed", String(choice === button));
    if (!filter.disabled) drawItems();
  };
}
for (const id of ["graph-assoc", "graph-doclinks", "graph-groups", "graph-inactive"]) {
  el(id).onchange = () => { if (view === "graph" && graphData) drawGraph({reheat: 0.35}); };
}
el("graph-recency").onchange = () => { if (view === "graph" && graphData) drawGraph({reheat: 0.25, fit: true}); };
el("graph-score").oninput = () => {
  el("graph-score-val").textContent = Number(el("graph-score").value).toFixed(2);
  if (view === "graph" && graphData) drawGraph({reheat: 0.25});
};
el("graph-group-strength").oninput = () => {
  el("graph-group-val").textContent = Number(el("graph-group-strength").value).toFixed(1);
  activeSuperId = null;
  selectedClusterId = null;
  if (view === "graph" && graphData) drawGraph({reheat: 0.35});
};

function setGraphScope(scope) {
  graphScope = scope;
  el("graph-scope-all").setAttribute("aria-pressed", String(scope === "all"));
  el("graph-scope-ego").setAttribute("aria-pressed", String(scope === "ego"));
  el("graph-show-all").hidden = scope !== "ego";
  if (view === "graph" && graphData) drawGraph({reheat: 0.45, fit: true});
}

function showWholeGraph() {
  selected = null;
  selectedEdge = null;
  selectedClusterId = null;
  activeSuperId = null;
  detailOpenInGraph = false;
  el("detail-panel").classList.add("island-hidden");
  el("detail-close").hidden = true;
  el("nli-panel").hidden = true;
  el("nli-controls").hidden = !experimentalNli;
  drawDetailNav();
  drawDetail();
  setGraphScope("all");
}

el("graph-scope-all").onclick = () => setGraphScope("all");
el("graph-scope-ego").onclick = () => setGraphScope("ego");
el("graph-show-all").onclick = showWholeGraph;
el("graph-layout-toggle").onclick = () => {
  if (simAlpha > 0.025 && !simPaused) {
    simPaused = true;
    stopSim();
    el("graph-layout-toggle").textContent = "Resume layout";
  } else {
    simPaused = false;
    reheatSim(0.75);
  }
};
window.addEventListener("keydown", event => {
  if (event.key === "Escape" && view === "graph") showWholeGraph();
});

el("detail-close").onclick = () => {
  detailOpenInGraph = false;
  el("detail-panel").classList.add("island-hidden");
};
el("graph-zoom-in").onclick = () => zoomGraph(0.8);
el("graph-zoom-out").onclick = () => zoomGraph(1.25);
el("graph-zoom-reset").onclick = () => {
  activeSuperId = null;
  selectedClusterId = null;
  if (view === "graph" && graphData) drawGraph({fit: true});
  else fitGraphViewBox();
};

function applyViewBox() {
  const svg = el("graph-svg");
  svg.setAttribute("viewBox", `${viewBox.x.toFixed(1)} ${viewBox.y.toFixed(1)} ${viewBox.w.toFixed(1)} ${viewBox.h.toFixed(1)}`);
  svg.classList.toggle("zoomed-out", viewBox.w > 1150);
}

function fitGraphViewBox(memberIds = null) {
  const targetNodes = memberIds
    ? simActiveNodes.filter(n => memberIds.includes(n.id))
    : simActiveNodes;
  if (!targetNodes.length) {
    viewBox = {x: 0, y: 0, w: 960, h: 640};
    applyViewBox();
    return;
  }
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const n of targetNodes) {
    const p = simPos.get(n.id);
    if (!p) continue;
    if (p.x < minX) minX = p.x;
    if (p.x > maxX) maxX = p.x;
    if (p.y < minY) minY = p.y;
    if (p.y > maxY) maxY = p.y;
  }
  const pad = 95;
  const w = Math.max(420, (maxX - minX) + pad * 2);
  const h = Math.max(300, (maxY - minY) + pad * 2);
  const ratio = 960 / 640;
  let fw = w, fh = h;
  if (fw / fh < ratio) fw = fh * ratio;
  else fh = fw / ratio;
  const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2;
  viewBox = {x: cx - fw / 2, y: cy - fh / 2, w: fw, h: fh};
  applyViewBox();
}

function zoomGraph(factor, cx = viewBox.x + viewBox.w / 2, cy = viewBox.y + viewBox.h / 2) {
  const nw = Math.max(220, Math.min(3600, viewBox.w * factor));
  const nh = Math.max(150, Math.min(2400, viewBox.h * factor));
  viewBox.x = cx - ((cx - viewBox.x) / viewBox.w) * nw;
  viewBox.y = cy - ((cy - viewBox.y) / viewBox.h) * nh;
  viewBox.w = nw;
  viewBox.h = nh;
  applyViewBox();
}

let draggedNode = null;
(() => {
  const svg = el("graph-svg");
  let pan = null;
  let moved = false;
  svg.addEventListener("wheel", event => {
    if (view !== "graph") return;
    event.preventDefault();
    const rect = svg.getBoundingClientRect();
    const fx = (event.clientX - rect.left) / Math.max(1, rect.width);
    const fy = (event.clientY - rect.top) / Math.max(1, rect.height);
    zoomGraph(event.deltaY > 0 ? 1.12 : 0.88, viewBox.x + fx * viewBox.w, viewBox.y + fy * viewBox.h);
  }, {passive: false});
  svg.addEventListener("pointerdown", event => {
    moved = false;
    const nodeGroup = event.target.closest(".g-node");
    if (nodeGroup && nodeGroup.dataset.nid) {
      const p = simPos.get(nodeGroup.dataset.nid);
      if (p) {
        draggedNode = {id: nodeGroup.dataset.nid, startX: event.clientX, startY: event.clientY, nx: p.x, ny: p.y};
      }
      return;
    }
    if (event.target.closest(".g-edge-group, .g-hull")) return;
    pan = {x: event.clientX, y: event.clientY, vx: viewBox.x, vy: viewBox.y};
    svg.classList.add("dragging");
  });
  window.addEventListener("pointermove", event => {
    const rect = svg.getBoundingClientRect();
    if (draggedNode) {
      const dx = event.clientX - draggedNode.startX;
      const dy = event.clientY - draggedNode.startY;
      if (Math.hypot(dx, dy) > 4) moved = true;
      const p = simPos.get(draggedNode.id);
      if (p && moved) {
        p.x = draggedNode.nx + (dx / Math.max(1, rect.width)) * viewBox.w;
        p.y = draggedNode.ny + (dy / Math.max(1, rect.height)) * viewBox.h;
        p.vx = 0; p.vy = 0;
        updateSvgPositions();
        if (!simPaused) reheatSim(0.22);
      }
      return;
    }
    if (!pan) return;
    const dx = event.clientX - pan.x, dy = event.clientY - pan.y;
    if (Math.hypot(dx, dy) > 4) moved = true;
    viewBox.x = pan.vx - (dx / Math.max(1, rect.width)) * viewBox.w;
    viewBox.y = pan.vy - (dy / Math.max(1, rect.height)) * viewBox.h;
    applyViewBox();
  });
  window.addEventListener("pointerup", () => {
    if (pan && !moved && (selected || selectedEdge || selectedClusterId || activeSuperId)) {
      if (graphScope === "ego") showWholeGraph();
      else {
        selectedEdge = null;
        selectedClusterId = null;
        activeSuperId = null;
        drawGraph({fit: true});
      }
    }
    draggedNode = null;
    pan = null;
    svg.classList.remove("dragging");
  });
})();

function svgEl(tag, attrs = {}) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) element.setAttribute(k, String(v));
  return element;
}

function nodeIdForItem(item) {
  if (!item) return null;
  return item.record ? "record:" + item.key : "doc:" + item.key;
}

let embeddingsBusy = false;

function updateEmbeddingButtons() {
  el("embed-run").disabled = embeddingsBusy || !workspace.value;
  el("embed-all").disabled = embeddingsBusy || !workspaceMeta.size;
}

async function buildEmbeddings(workspaceId) {
  const response = await fetch("/api/embeddings?" + new URLSearchParams({workspace: workspaceId}), {
    method: "POST",
    headers: {"X-Moldarium-Import": location.hash.slice(1)}
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

async function refreshEmbedStatus() {
  if (!workspace.value) return;
  const requested = workspace.value;
  const label = el("embed-status");
  try {
    const response = await fetch("/api/embeddings?" + new URLSearchParams({workspace: requested}), {
      headers: {"X-Moldarium-Import": location.hash.slice(1)}
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    if (requested !== workspace.value) return;
    const ready = `${data.embedded_chunks}/${data.total_chunks}`;
    if (!data.backend && data.missing_chunks > 0) {
      label.textContent = `Embeddings: ${ready} (install fastembed)`;
    } else if (data.missing_chunks === 0 && data.total_chunks > 0) {
      label.textContent = `Embeddings: ${ready} ready (${data.model})`;
    } else {
      label.textContent = `Embeddings: ${ready} chunks`;
    }
  } catch (error) {
    if (requested === workspace.value) label.textContent = error.message;
  } finally {
    updateEmbeddingButtons();
  }
}

el("embed-run").onclick = async () => {
  if (!workspace.value || embeddingsBusy) return;
  const requested = workspace.value;
  const label = el("embed-status");
  embeddingsBusy = true;
  updateEmbeddingButtons();
  label.textContent = "Computing embeddings…";
  try {
    const data = await buildEmbeddings(requested);
    if (requested !== workspace.value) return;
    label.textContent = `Embedded ${data.embedded} new, ${data.cached} cached (${data.model})`;
    graphData = null;
    await ensureGraph();
  } catch (error) {
    if (requested === workspace.value) label.textContent = error.message;
  } finally {
    embeddingsBusy = false;
    updateEmbeddingButtons();
  }
};

el("embed-all").onclick = async () => {
  if (embeddingsBusy || !workspaceMeta.size) return;
  const targets = Array.from(workspaceMeta.entries());
  const label = el("embed-batch-status");
  const failures = [];
  let embedded = 0;
  let cached = 0;
  embeddingsBusy = true;
  updateEmbeddingButtons();
  label.hidden = false;
  try {
    for (const [index, [id, entry]] of targets.entries()) {
      label.textContent = `Computing ${index + 1} of ${targets.length} · ${entry.name}`;
      try {
        const result = await buildEmbeddings(id);
        embedded += result.embedded;
        cached += result.cached;
      } catch (error) {
        failures.push(`${entry.name} (${error.message})`);
      }
    }
    label.textContent = `${targets.length - failures.length}/${targets.length} workspaces completed · ${embedded} new · ${cached} cached`;
    if (failures.length) label.textContent += ` · Failed: ${failures.join(", ")}`;
    graphData = null;
    await refreshEmbedStatus();
    if (view === "graph") await ensureGraph();
  } finally {
    embeddingsBusy = false;
    updateEmbeddingButtons();
  }
};

function setProgress(text) {
  const pill = el("graph-progress");
  if (!text) {
    pill.hidden = true;
    pill.textContent = "";
  } else {
    pill.textContent = text;
    pill.hidden = false;
  }
}

el("nli-close").onclick = () => { el("nli-panel").hidden = true; };
el("compare-close").onclick = () => { el("compare-modal").hidden = true; };

async function loadNodeText(nodeId) {
  if (nodeId.startsWith("record:")) {
    const recId = nodeId.slice(7);
    const it = items.find(i => i.record && i.key === recId);
    if (!it) return "(Record not loaded)";
    return [it.record.statement, it.record.rationale || "", ...(it.record.evidence || [])].filter(Boolean).join("\n\n");
  }
  if (nodeId.startsWith("doc:")) {
    const rel = nodeId.slice(4);
    try {
      const data = await read({workspace: workspace.value, file: rel});
      return data.content + (data.truncated ? "\n\n[Truncated at 200 KiB]" : "");
    } catch (error) {
      return error.message;
    }
  }
  return nodeId;
}

async function openCompare(title, nodeA, labelA, claimA, nodeB, labelB, claimB) {
  el("compare-title").textContent = title;
  el("compare-head-a").textContent = labelA;
  el("compare-head-b").textContent = labelB;
  el("compare-claim-a").textContent = claimA || "";
  el("compare-claim-a").hidden = !claimA;
  el("compare-claim-b").textContent = claimB || "";
  el("compare-claim-b").hidden = !claimB;
  el("compare-body-a").textContent = "Loading…";
  el("compare-body-b").textContent = "Loading…";
  el("compare-modal").hidden = false;
  const [textA, textB] = await Promise.all([loadNodeText(nodeA), loadNodeText(nodeB)]);
  el("compare-body-a").textContent = textA;
  el("compare-body-b").textContent = textB;
}

function renderNliResults(data) {
  const panel = el("nli-panel");
  const list = el("nli-list");
  list.replaceChildren();
  const pairs = data.pairs || [];
  const contradictions = pairs.filter(p => p.label === "contradiction");
  const entailments = pairs.filter(p => p.label === "entailment");
  el("nli-summary").textContent = `${pairs.length} model predictions · ${contradictions.length} potential conflicts · ${entailments.length} potential support pairs. Compare sources before drawing conclusions.`;
  if (!pairs.length) {
    list.append(node("p", "No candidate pairs above threshold yet (run embeddings first)."));
  }
  const byKey = new Map(items.map(it => [nodeIdForItem(it), it]));
  for (const p of pairs.slice(0, 15)) {
    const row = document.createElement("div");
    row.className = `nli-row ${p.label}`;
    const prediction = `Potential ${p.label === "contradiction" ? "conflict" : "support"} (${Math.round(p[p.label] * 100)}% model score)`;
    const head = node("strong", prediction);
    const cmpBtn = node("button", "Compare side-by-side");
    cmpBtn.type = "button";
    cmpBtn.className = "compare-btn";
    cmpBtn.onclick = () => openCompare(
      prediction,
      p.source, p.source_title || p.source, p.excerpt_a,
      p.target, p.target_title || p.target, p.excerpt_b
    );
    const linkA = node("button", p.source_title || p.source);
    linkA.type = "button"; linkA.className = "item";
    linkA.onclick = () => { const it = byKey.get(p.source); if (it) select(it); };
    const linkB = node("button", p.target_title || p.target);
    linkB.type = "button"; linkB.className = "item";
    linkB.onclick = () => { const it = byKey.get(p.target); if (it) select(it); };
    row.append(head, cmpBtn, linkA, node("p", p.excerpt_a), linkB, node("p", p.excerpt_b));
    list.append(row);
  }
  panel.hidden = false;
}

el("nli-run").onclick = async () => {
  if (!workspace.value || !experimentalNli) return;
  const btn = el("nli-run");
  btn.disabled = true;
  setProgress("Running local NLI conflict check…");
  try {
    const response = await fetch("/api/nli?" + new URLSearchParams({workspace: workspace.value}), {
      method: "POST",
      headers: {"X-Moldarium-Import": location.hash.slice(1)}
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "NLI check failed.");
    renderNliResults(data);
    if (graphData) {
      const NLI_THRESHOLD = 0.70;
      const nonNli = graphData.edges.filter(e => e.method !== "nli");
      const nliEdges = [];
      for (const p of data.pairs || []) {
        if (p.label === "contradiction" && p.contradiction >= NLI_THRESHOLD) {
          nliEdges.push({
            source: p.source, target: p.target, layer: "association",
            type: "nli_contradiction", method: "nli", score: Number(p.contradiction.toFixed(3)),
            explanation: `Experimental conflict candidate (${Math.round(p.contradiction * 100)}% model score): ${p.excerpt_a.slice(0, 80)} ↔ ${p.excerpt_b.slice(0, 80)}`,
          });
        } else if (p.label === "entailment" && p.entailment >= NLI_THRESHOLD) {
          nliEdges.push({
            source: p.source, target: p.target, layer: "association",
            type: "nli_corroboration", method: "nli", score: Number(p.entailment.toFixed(3)),
            explanation: `Experimental support candidate (${Math.round(p.entailment * 100)}% model score): ${p.excerpt_a.slice(0, 80)} ↔ ${p.excerpt_b.slice(0, 80)}`,
          });
        }
      }
      graphData.edges = [...nonNli, ...nliEdges];
      drawGraph({reheat: 0.2});
    }
  } catch (error) {
    el("graph-info").textContent = error.message;
  } finally {
    setProgress("");
    btn.disabled = false;
  }
};

async function ensureGraph() {
  if (!workspace.value) return;
  refreshEmbedStatus();
  if (graphData) {
    drawGraph();
    return;
  }
  const version = ++graphRequest;
  const wsVersion = workspaceRequest;
  setProgress("Loading direct graph…");
  el("graph-info").textContent = "Loading direct links…";
  try {
    const direct = await read({workspace: workspace.value, view: "graph", stage: "direct"});
    if (version !== graphRequest || wsVersion !== workspaceRequest) return;
    graphData = {
      nodes: direct.nodes,
      edges: direct.edges,
      clusters: [],
      super_clusters: [],
      stats: direct.stats,
    };
    drawGraph({reheat: 0.75, fit: true});
    setProgress("Direct graph ready — computing associations & groups…");
    const assoc = await read({workspace: workspace.value, view: "graph", stage: "associations"});
    if (version !== graphRequest || wsVersion !== workspaceRequest) return;
    graphData = {
      nodes: graphData.nodes,
      edges: [...direct.edges, ...assoc.edges],
      clusters: assoc.clusters || [],
      super_clusters: assoc.super_clusters || [],
      stats: assoc.stats,
    };
    setProgress("");
    drawGraph({reheat: 0.6});
  } catch (error) {
    if (version === graphRequest) {
      setProgress("");
      el("graph-info").textContent = error.message;
    }
  }
}

function stopSim() {
  if (simRaf) {
    cancelAnimationFrame(simRaf);
    simRaf = 0;
  }
}

function reheatSim(alpha = 0.6) {
  simAlpha = Math.max(simAlpha, alpha);
  if (simPaused || simRaf || !simActiveNodes.length) return;
  el("graph-layout-toggle").textContent = "Pause layout";
  const step = () => {
    simRaf = 0;
    if (simPaused || view !== "graph" || simAlpha < 0.02) {
      el("graph-layout-toggle").textContent = "Re-layout";
      return;
    }
    const deadline = performance.now() + 8;
    for (let t = 0; t < 2; t++) {
      tickPhysics();
      simAlpha *= 0.982;
      if (performance.now() > deadline) break;
    }
    updateSvgPositions();
    if (simAlpha >= 0.02) simRaf = requestAnimationFrame(step);
    else el("graph-layout-toggle").textContent = "Re-layout";
  };
  simRaf = requestAnimationFrame(step);
}

function tickPhysics() {
  const nodes = simActiveNodes;
  const n = nodes.length;
  if (n < 2) return;
  const showGroups = el("graph-groups").checked;
  const cx = 480, cy = 320;
  const pinnedId = draggedNode ? draggedNode.id : null;

  // Repulsion & label-aware elliptical collision avoidance.
  for (let i = 0; i < n; i++) {
    const a = simPos.get(nodes[i].id);
    for (let j = i + 1; j < n; j++) {
      const b = simPos.get(nodes[j].id);
      const dx = b.x - a.x, dy = b.y - a.y;
      const distSq = dx * dx + dy * dy + 0.01;
      const dist = Math.sqrt(distSq);
      let rep = 44000 / (distSq + 140);
      // Elliptical label-box push so adjacent labels stay readable.
      const nx = dx / 118, ny = dy / 40;
      const ellip = Math.hypot(nx, ny);
      if (ellip < 1.0 && dist > 0.01) {
        rep += (1.0 - ellip) * 18;
      }
      const fx = (dx / dist) * rep * simAlpha;
      const fy = (dy / dist) * rep * simAlpha;
      a.vx -= fx; a.vy -= fy;
      b.vx += fx; b.vy += fy;
    }
  }

  // Degree-normalized edge springs so high-degree hubs don't collapse neighbors.
  for (const e of simActiveEdges) {
    const a = simPos.get(e.source), b = simPos.get(e.target);
    if (!a || !b) continue;
    const dx = b.x - a.x, dy = b.y - a.y;
    const dist = Math.sqrt(dx * dx + dy * dy) + 0.01;
    const isDirect = e.layer === "direct";
    const maxDeg = Math.max(1, simNodeDegree.get(e.source) || 1, simNodeDegree.get(e.target) || 1);
    const hubScale = 1 / Math.sqrt(maxDeg);
    const score = isDirect ? 1 : Math.max(0.15, Number(e.score) || 0.3);
    const targetLen = isDirect ? (125 + 14 * Math.sqrt(maxDeg)) : (210 - 65 * score);
    const k = (isDirect ? 0.048 * hubScale : 0.032 * score * hubScale) * simAlpha;
    const force = (dist - targetLen) * k;
    const fx = (dx / dist) * force, fy = (dy / dist) * force;
    a.vx += fx; a.vy += fy;
    b.vx -= fx; b.vy -= fy;
  }

  // Soft cluster cohesion + inter-group centroid repulsion so hulls stay separated.
  if (showGroups && simActiveClusters.length) {
    const centroids = [];
    for (const cluster of simActiveClusters) {
      let mx = 0, my = 0, count = 0;
      for (const nid of cluster.members) {
        const p = simPos.get(nid);
        if (p) { mx += p.x; my += p.y; count++; }
      }
      if (count < 2) continue;
      mx /= count; my /= count;
      centroids.push({cluster, mx, my, r: 75 + Math.sqrt(count) * 32});
      for (const nid of cluster.members) {
        const p = simPos.get(nid);
        if (!p) continue;
        p.vx += (mx - p.x) * 0.018 * simAlpha;
        p.vy += (my - p.y) * 0.018 * simAlpha;
      }
    }
    for (let i = 0; i < centroids.length; i++) {
      for (let j = i + 1; j < centroids.length; j++) {
        const ca = centroids[i], cb = centroids[j];
        const dx = cb.mx - ca.mx, dy = cb.my - ca.my;
        const dist = Math.hypot(dx, dy) + 0.01;
        const minSep = ca.r + cb.r;
        if (dist < minSep) {
          const push = ((minSep - dist) / minSep) * 2.2 * simAlpha;
          const fx = (dx / dist) * push, fy = (dy / dist) * push;
          for (const nid of ca.cluster.members) {
            const p = simPos.get(nid);
            if (p) { p.vx -= fx; p.vy -= fy; }
          }
          for (const nid of cb.cluster.members) {
            const p = simPos.get(nid);
            if (p) { p.vx += fx; p.vy += fy; }
          }
        }
      }
    }
  }

  // Gentle centering gravity & velocity integration.
  for (const node of nodes) {
    const p = simPos.get(node.id);
    if (node.id === pinnedId) { p.vx = 0; p.vy = 0; continue; }
    p.vx += (cx - p.x) * 0.0028 * simAlpha;
    p.vy += (cy - p.y) * 0.0028 * simAlpha;
    p.vx *= 0.78;
    p.vy *= 0.78;
    const maxStep = 28;
    const mag = Math.hypot(p.vx, p.vy);
    if (mag > maxStep) { p.vx = (p.vx / mag) * maxStep; p.vy = (p.vy / mag) * maxStep; }
    p.x += p.vx;
    p.y += p.vy;
  }
}

function convexHull(pts) {
  if (pts.length <= 2) return pts;
  const sorted = [...pts].sort((a, b) => a.x - b.x || a.y - b.y);
  const cross = (o, a, b) => (a.x - o.x) * (b.y - o.y) - (a.y - o.y) * (b.x - o.x);
  const lower = [];
  for (const p of sorted) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop();
    lower.push(p);
  }
  const upper = [];
  for (let i = sorted.length - 1; i >= 0; i--) {
    const p = sorted[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop();
    upper.push(p);
  }
  lower.pop(); upper.pop();
  return lower.concat(upper);
}

function renderHulls() {
  if (!svgHullLayer) return;
  svgHullLayer.replaceChildren();
  if (!el("graph-groups").checked || !simActiveClusters.length) return;
  simActiveClusters.forEach((cluster, idx) => {
    const pts = cluster.members.map(id => simPos.get(id)).filter(Boolean);
    if (pts.length < 2) return;
    const color = HULL_COLORS[idx % HULL_COLORS.length];
    const cx = pts.reduce((s, p) => s + p.x, 0) / pts.length;
    const cy = pts.reduce((s, p) => s + p.y, 0) / pts.length;
    let shape;
    if (pts.length === 2) {
      const r = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y) / 2 + 30;
      shape = svgEl("circle", {cx: cx.toFixed(1), cy: cy.toFixed(1), r: r.toFixed(1)});
    } else {
      const hull = convexHull(pts).map(p => {
        const dx = p.x - cx, dy = p.y - cy, d = Math.hypot(dx, dy) || 1;
        return {x: p.x + (dx / d) * 30, y: p.y + (dy / d) * 30};
      });
      shape = svgEl("polygon", {points: hull.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ")});
    }
    shape.setAttribute("class", ["g-hull", selectedClusterId === cluster.id ? "active" : ""].filter(Boolean).join(" "));
    shape.setAttribute("fill", color);
    shape.setAttribute("stroke", color);
    shape.onclick = () => {
      if (cluster.subgroups && cluster.subgroups.length && activeSuperId !== cluster.id) {
        activeSuperId = cluster.id;
        selectedClusterId = cluster.id;
        el("graph-info").textContent = `Super-group: ${cluster.label} (${cluster.size} items, ${cluster.subgroups.length} sub-groups) — click Fit or canvas to zoom out`;
        drawGraph();
        fitGraphViewBox(cluster.members);
        return;
      }
      const deselecting = selectedClusterId === cluster.id;
      selectedClusterId = deselecting ? null : cluster.id;
      if (deselecting) {
        activeSuperId = null;
        el("graph-info").textContent = `${graphData.stats.node_count} total nodes · ${graphData.stats.direct_edges} direct · ${graphData.stats.association_edges} associations`;
        drawGraph({fit: true});
      } else {
        el("graph-info").textContent = `Group: ${cluster.label} (${cluster.size} items)`;
        renderHulls();
        fitGraphViewBox(cluster.members);
      }
    };
    const minY = Math.min(...pts.map(p => p.y)) - 34;
    const text = svgEl("text", {x: cx.toFixed(1), y: minY.toFixed(1), class: "g-hull-label"});
    text.textContent = `${cluster.label} (${cluster.size})`;
    svgHullLayer.append(shape, text);
  });
}

function edgePathD(a, b, idx) {
  const dx = b.x - a.x, dy = b.y - a.y;
  const dist = Math.hypot(dx, dy) || 1;
  const sign = idx % 2 === 0 ? 1 : -1;
  const curve = Math.min(26, dist * 0.11) * sign;
  const mx = (a.x + b.x) / 2 - (dy / dist) * curve;
  const my = (a.y + b.y) / 2 + (dx / dist) * curve;
  return `M${a.x.toFixed(1)},${a.y.toFixed(1)} Q${mx.toFixed(1)},${my.toFixed(1)} ${b.x.toFixed(1)},${b.y.toFixed(1)}`;
}

function updateHoverHighlight() {
  const active = hoveredNodeId;
  const neighbors = new Set();
  if (active) {
    neighbors.add(active);
    for (const entry of svgEdgeEls) {
      const e = entry.edge;
      const match = e.source === active || e.target === active;
      entry.group.classList.toggle("highlighted", match);
      entry.group.classList.toggle("dimmed", !match);
      if (match) {
        neighbors.add(e.source);
        neighbors.add(e.target);
      }
    }
  } else {
    for (const entry of svgEdgeEls) {
      entry.group.classList.remove("highlighted", "dimmed");
    }
  }
  const query = filter.value.trim().toLowerCase();
  for (const [nid, g] of svgNodeEls.entries()) {
    g.classList.toggle("hovered", nid === active);
    g.classList.toggle("neighbor", Boolean(active && nid !== active && neighbors.has(nid)));
    if (active) {
      g.classList.toggle("dimmed", !neighbors.has(nid));
    } else {
      const n = simActiveNodes.find(item => item.id === nid);
      g.classList.toggle("dimmed", Boolean(query && n && !graphSearchMatch(n, query)));
    }
  }
}

function updateSvgPositions() {
  for (const [id, g] of svgNodeEls.entries()) {
    const p = simPos.get(id);
    if (p) g.setAttribute("transform", `translate(${p.x.toFixed(1)},${p.y.toFixed(1)})`);
  }
  svgEdgeEls.forEach((entry, idx) => {
    const a = simPos.get(entry.edge.source), b = simPos.get(entry.edge.target);
    if (!a || !b) return;
    const d = edgePathD(a, b, idx);
    entry.hit.setAttribute("d", d);
    entry.line.setAttribute("d", d);
  });
  renderHulls();
}

const _LABEL_NOISE = new Set([
  "docs", "doc", "handoff", "handoffs", "task", "tasks", "report", "reports",
  "test", "tests", "pytest", "passed", "skipped", "failed", "file", "files",
  "json", "src", "agent_sync", "moldarium", "agentsync",
  "and", "the", "are", "not", "but", "all", "can", "how", "our", "use",
  "used", "using", "was", "were", "what", "when", "where", "which", "who",
  "why", "you", "your", "from", "that", "this", "into", "over", "under",
  "have", "will", "should", "for", "with", "its", "also", "more", "than",
  "then", "only", "very", "just", "about", "between", "through",
]);

function clientLouvainClusters(nodes, edges, resolution) {
  const nodeIds = new Set(nodes.map(n => n.id));
  const nodeMap = new Map(nodes.map(n => [n.id, n]));
  const adj = new Map();
  const kDeg = new Map();
  let totalW = 0;
  for (const e of edges) {
    if (e.source === e.target || !nodeIds.has(e.source) || !nodeIds.has(e.target)) continue;
    const w = e.layer === "direct" ? 1.0 : (e.method === "embedding_cosine" ? 0.7 : 0.4) * (Number(e.score) || 0.3);
    if (w <= 0) continue;
    if (!adj.has(e.source)) adj.set(e.source, new Map());
    if (!adj.has(e.target)) adj.set(e.target, new Map());
    adj.get(e.source).set(e.target, (adj.get(e.source).get(e.target) || 0) + w);
    adj.get(e.target).set(e.source, (adj.get(e.target).get(e.source) || 0) + w);
    kDeg.set(e.source, (kDeg.get(e.source) || 0) + w);
    kDeg.set(e.target, (kDeg.get(e.target) || 0) + w);
    totalW += w;
  }
  if (totalW <= 0) return [];
  const m2 = 2 * totalW;
  const order = Array.from(adj.keys()).sort();
  const comm = new Map(order.map(id => [id, id]));
  const tot = new Map(order.map(id => [id, kDeg.get(id)]));

  for (let pass = 0; pass < 12; pass++) {
    let moved = false;
    for (const u of order) {
      const ku = kDeg.get(u);
      const curC = comm.get(u);
      const neighW = new Map();
      for (const [v, w] of adj.get(u).entries()) {
        if (v !== u) {
          const cv = comm.get(v);
          neighW.set(cv, (neighW.get(cv) || 0) + w);
        }
      }
      tot.set(curC, tot.get(curC) - ku);
      const curIn = neighW.get(curC) || 0;
      let bestC = curC, bestGain = 0;
      for (const candC of Array.from(neighW.keys()).sort()) {
        if (candC === curC) continue;
        const gain = (neighW.get(candC) - curIn) - resolution * (ku * (tot.get(candC) - tot.get(curC))) / m2;
        if (gain > bestGain + 1e-6) {
          bestGain = gain;
          bestC = candC;
        }
      }
      comm.set(u, bestC);
      tot.set(bestC, tot.get(bestC) + ku);
      if (bestC !== curC) moved = true;
    }
    if (!moved) break;
  }

  const byComm = new Map();
  for (const [nid, c] of comm.entries()) {
    if (!byComm.has(c)) byComm.set(c, []);
    byComm.get(c).push(nid);
  }
  const groups = Array.from(byComm.values()).filter(m => m.length >= 2).map(m => m.sort());
  groups.sort((a, b) => b.length - a.length || a[0].localeCompare(b[0]));

  return groups.map((members, idx) => {
    const counts = new Map();
    for (const nid of members) {
      const n = nodeMap.get(nid);
      if (!n) continue;
      for (const word of `${n.label} ${n.key}`.toLowerCase().match(/[a-z][a-z0-9-]{2,20}/g) || []) {
        if (_LABEL_NOISE.has(word)) continue;
        counts.set(word, (counts.get(word) || 0) + 1);
      }
    }
    const top = Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 2).map(e => e[0]);
    const label = top.length ? top.map(w => w[0].toUpperCase() + w.slice(1)).join(" · ") : (nodeMap.get(members[0])?.label || "").slice(0, 24);
    return {id: `dyn-${idx}`, label, members, size: members.length};
  });
}

function graphSearchMatch(node, query) {
  return (node.label + " " + node.key).toLowerCase().includes(query)
    || (node.kind === "doc" && documentMatches.has(node.key));
}

function drawGraph({reheat = 0, fit = false} = {}) {
  const svg = el("graph-svg");
  svg.replaceChildren();
  svgNodeEls = new Map();
  svgEdgeEls = [];
  if (!graphData) return;

  const showAssoc = el("graph-assoc").checked;
  const showDocLinks = el("graph-doclinks").checked;
  const showInactive = el("graph-inactive").checked;
  const recencyMode = el("graph-recency").value;
  const nowSec = Date.now() / 1000;
  const recencyHours = recencyMode.endsWith("24h") ? 24 : recencyMode.endsWith("7d") ? 24 * 7 : recencyMode.endsWith("30d") ? 24 * 30 : 0;
  const cutoffSec = recencyHours ? nowSec - recencyHours * 3600 : 0;
  const filterByRecency = recencyMode.startsWith("only-");
  const highlightRecency = recencyMode.startsWith("hl-");
  const isRecentNode = n => Boolean(cutoffSec && n.updated_epoch && n.updated_epoch >= cutoffSec);
  const egoMode = graphScope === "ego";
  const minScore = Number(el("graph-score").value);
  const selectedId = nodeIdForItem(selected);
  const query = filter.value.trim().toLowerCase();

  el("graph-show-all").hidden = !egoMode;

  const nodeMap = new Map(graphData.nodes.map(n => [n.id, n]));
  const activeEdges = graphData.edges.filter(e => {
    if (e.method === "nli") return showAssoc;
    if (e.layer === "association") return showAssoc && e.score >= minScore;
    if (e.type === "md_link" && !showDocLinks) return false;
    return true;
  });

  // Determine visible node set.
  let visibleIds = new Set();
  const scopedRecords = new Set(folderScope.value ? items.filter(item =>
    item.record?.files.some(inFolder)).map(item => item.key) : []);
  const matchesFolder = n => !folderScope.value || (
    n.kind === "doc" ? inFolder(n.key) : scopedRecords.has(n.key)
  );
  const hopDepth = new Map();
  if (egoMode && selectedId && nodeMap.has(selectedId)) {
    visibleIds.add(selectedId);
    hopDepth.set(selectedId, 0);
    for (let hop = 1; hop <= 2; hop++) {
      const frontier = [];
      for (const e of activeEdges) {
        if (visibleIds.has(e.source) && !visibleIds.has(e.target)) frontier.push(e.target);
        if (visibleIds.has(e.target) && !visibleIds.has(e.source)) frontier.push(e.source);
      }
      for (const id of frontier) {
        visibleIds.add(id);
        hopDepth.set(id, hop);
      }
    }
  } else {
    for (const n of graphData.nodes) {
      if (!matchesFolder(n)) continue;
      if (!showInactive && n.inactive && n.id !== selectedId) continue;
      if (filterByRecency && !isRecentNode(n) && n.id !== selectedId) continue;
      visibleIds.add(n.id);
    }
    if (visibleIds.size > 90) {
      const candidates = graphData.nodes.filter(n => visibleIds.has(n.id));
      const first = query ? candidates.filter(n => graphSearchMatch(n, query)) : [];
      visibleIds = new Set([...new Set([...first.map(n => n.id), ...visibleIds])].slice(0, 90));
    }
  }

  const visibleNodes = graphData.nodes.filter(n =>
    visibleIds.has(n.id)
    && matchesFolder(n)
    && (showInactive || !n.inactive || n.id === selectedId || egoMode)
    && (!filterByRecency || isRecentNode(n) || n.id === selectedId)
  );
  const visSet = new Set(visibleNodes.map(n => n.id));
  const visibleEdges = activeEdges.filter(e => visSet.has(e.source) && visSet.has(e.target));
  const groupStrength = Number(el("graph-group-strength").value);
  const useClientClusters = Math.abs(groupStrength - 1.0) > 0.01 || Math.abs(minScore - 0.15) > 0.01 || !showAssoc || !el("graph-doclinks").checked;

  let visibleClusters;
  if (el("graph-folder-groups").checked) {
    const folders = new Map();
    for (const n of visibleNodes) {
      if (n.kind !== "doc" || !n.key.startsWith("Docs/Reports/")) continue;
      const path = n.key.split("/").slice(2, -1).join("/") || "Reports";
      if (!folders.has(path)) folders.set(path, []);
      folders.get(path).push(n.id);
    }
    visibleClusters = Array.from(folders, ([label, members]) => ({
      id: "folder:" + label, label, members, size: members.length
    }));
  } else if (useClientClusters) {
    visibleClusters = clientLouvainClusters(visibleNodes, visibleEdges, groupStrength);
  } else {
    const fineClusters = (graphData.clusters || [])
      .map(c => ({...c, members: c.members.filter(id => visSet.has(id))}))
      .filter(c => c.members.length >= 2);
    const superClusters = (graphData.super_clusters || [])
      .map(c => ({...c, members: c.members.filter(id => visSet.has(id))}))
      .filter(c => c.members.length >= 2);

    visibleClusters = fineClusters;
    if (superClusters.length && fineClusters.length >= 12) {
      if (activeSuperId) {
        const activeSuper = superClusters.find(s => s.id === activeSuperId);
        if (activeSuper && activeSuper.subgroups && activeSuper.subgroups.length) {
          const subIds = new Set(activeSuper.subgroups);
          const subs = fineClusters.filter(c => subIds.has(c.id));
          visibleClusters = subs.length ? subs : [activeSuper];
        } else {
          visibleClusters = superClusters;
        }
      } else {
        visibleClusters = superClusters;
      }
    }
  }

  // Seed any unpositioned nodes deterministically with sqrt(N) spacing.
  const cx = 480, cy = 320;
  const count = visibleNodes.length;
  visibleNodes.forEach((n, i) => {
    if (!simPos.has(n.id)) {
      const angle = (2 * Math.PI * i) / Math.max(1, count) - Math.PI / 2;
      const r = count <= 1 ? 0 : (140 + Math.sqrt(count) * 65);
      simPos.set(n.id, {x: cx + r * Math.cos(angle), y: cy + r * 0.78 * Math.sin(angle), vx: 0, vy: 0});
    }
  });
  if (egoMode && selectedId && simPos.has(selectedId)) {
    const p = simPos.get(selectedId);
    p.x = cx; p.y = cy; p.vx = 0; p.vy = 0;
  }

  simNodeDegree = new Map();
  for (const e of visibleEdges) {
    simNodeDegree.set(e.source, (simNodeDegree.get(e.source) || 0) + 1);
    simNodeDegree.set(e.target, (simNodeDegree.get(e.target) || 0) + 1);
  }

  simActiveNodes = visibleNodes;
  simActiveEdges = visibleEdges;
  simActiveClusters = visibleClusters;

  svgHullLayer = svgEl("g", {class: "g-hulls"});
  svg.append(svgHullLayer);

  const edgeText = e => {
    if (e.method === "nli") return e.explanation;
    if (e.layer === "association") return `${e.type} (${e.method}, ${e.score}): ${e.explanation}`;
    return `Direct (${e.type}): ${e.provenance}`;
  };

  visibleEdges.forEach((e, idx) => {
    const a = simPos.get(e.source), b = simPos.get(e.target);
    if (!a || !b) return;
    const d = edgePathD(a, b, idx);
    const group = svgEl("g", {class: ["g-edge-group", selectedEdge === e ? "selected" : ""].filter(Boolean).join(" ")});
    const hit = svgEl("path", {d, class: "g-edge-hit"});
    const line = svgEl("path", {
      d,
      class: ["g-edge", e.layer, e.type, e.method || ""].filter(Boolean).join(" ")
    });
    const tip = svgEl("title");
    tip.textContent = edgeText(e);
    group.append(tip, hit, line);
    group.onmouseenter = () => { if (!selectedEdge) el("graph-info").textContent = edgeText(e); };
    group.onmouseleave = () => {
      if (!selectedEdge) {
        const s = graphData.stats;
        el("graph-info").textContent = `${s.node_count} total nodes · ${s.direct_edges} direct · ${s.association_edges} associations`;
      }
    };
    group.onclick = () => {
      selectedEdge = selectedEdge === e ? null : e;
      const info = el("graph-info");
      info.replaceChildren();
      if (selectedEdge) {
        info.append(document.createTextNode(edgeText(e)));
        if (e.type === "nli_contradiction" || e.type === "nli_corroboration" || e.type === "contradicts") {
          const btn = node("button", "Compare side-by-side");
          btn.type = "button";
          btn.className = "compare-btn";
          btn.onclick = () => openCompare(edgeText(e), e.source, e.source, "", e.target, e.target, "");
          info.append(btn);
        }
      }
      drawGraph();
    };
    svg.append(group);
    svgEdgeEls.push({edge: e, group, hit, line});
  });

  const itemByKey = new Map(items.map(it => [nodeIdForItem(it), it]));
  for (const n of visibleNodes) {
    const p = simPos.get(n.id);
    if (!p) continue;
    const deg = simNodeDegree.get(n.id) || 0;
    const recent = isRecentNode(n);
    const cls = ["g-node", n.kind === "doc" ? (n.doc_kind || "doc") : n.kind];
    if (deg >= 6) cls.push("hub");
    if (n.inactive) cls.push("inactive");
    if (highlightRecency && recent) cls.push("recent");
    if (highlightRecency && !recent && n.id !== selectedId) cls.push("stale-dim");
    if (n.id === selectedId) cls.push("selected");
    if (query && !graphSearchMatch(n, query)) cls.push("dimmed");
    const g = svgEl("g", {class: cls.join(" "), transform: `translate(${p.x.toFixed(1)},${p.y.toFixed(1)})`});
    g.dataset.nid = n.id;
    const radius = n.id === selectedId ? 13 : (deg >= 6 ? 11 : 8.5);
    const circle = svgEl("circle", {r: radius});
    const shortLabel = (n.label || n.key).length > 22 ? (n.label || n.key).slice(0, 22) + "…" : (n.label || n.key);
    const label = svgEl("text", {y: 22});
    label.textContent = shortLabel;
    const titleEl = svgEl("title");
    titleEl.textContent = `${n.key}\n${n.label}` + (n.updated_at ? `\nUpdated: ${n.updated_at}` : "");
    if (highlightRecency && recent) {
      g.append(titleEl, svgEl("circle", {r: radius + 4.5, class: "g-halo"}), circle, label);
    } else {
      g.append(titleEl, circle, label);
    }
    g.onmouseenter = () => {
      hoveredNodeId = n.id;
      updateHoverHighlight();
    };
    g.onmouseleave = () => {
      if (hoveredNodeId === n.id) hoveredNodeId = null;
      updateHoverHighlight();
    };
    g.onclick = () => {
      const targetItem = itemByKey.get(n.id);
      if (targetItem) {
        selectedEdge = null;
        select(targetItem);
      } else {
        el("graph-info").textContent = `Unresolved path: ${n.key}`;
      }
    };
    svg.append(g);
    svgNodeEls.set(n.id, g);
  }
  if (hoveredNodeId) updateHoverHighlight();

  renderHulls();
  if (fit) fitGraphViewBox();
  else applyViewBox();
  if (reheat > 0 && !simPaused) reheatSim(reheat);

  const cCount = visibleClusters.length;
  const matches = query ? `${visibleNodes.filter(n => graphSearchMatch(n, query)).length} matching nodes · ` : "";
  el("message").textContent = matches + `${visibleNodes.length} nodes · ${visibleEdges.length} edges` + (cCount ? ` · ${cCount} groups` : "");
  if (!selectedEdge && !selectedClusterId) {
    const s = graphData.stats;
    el("graph-info").textContent = `${s.node_count} total nodes · ${s.direct_edges} direct · ${s.association_edges} associations`;
  }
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
    workspaceMeta = new Map(workspaces.map(w => [String(w.id), w]));
    updateEmbeddingButtons();
    for (const entry of workspaces) {
      const option = new Option(workspaceLabel(entry, workspaces), entry.id);
      option.title = entry.path;
      workspace.append(option);
    }
    if (workspaces.length) {
      const remembered = workspaces.find((entry) => document.cookie.split(/;\s*/).includes(
        "moldarium-library-workspace=" + encodeURIComponent(entry.id)
      ));
      if (remembered) workspace.value = remembered.id;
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
  el("telemetry-link").hash = location.hash;
  el("hub-link").hash = location.hash;
  if (!workspace.options.length && location.hash.length > 1) start();
});

start();
