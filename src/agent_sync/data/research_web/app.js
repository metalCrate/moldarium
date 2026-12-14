"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("import-form");
const fields = byId("fields");
const workspace = byId("workspace");
const folder = byId("report-folder");
const report = byId("report");
const dropArea = byId("drop-area");
const submit = byId("submit");
const token = window.location.hash.slice(1);
byId("library-link").hash = window.location.hash;
byId("telemetry-link").hash = window.location.hash;
byId("hub-link").hash = window.location.hash;
const allowedTypes = /\.(md|markdown|txt|pdf|docx)$/i;
let workspaces = [];
let maxBytes = 32 * 1024 * 1024;
let queue = [];
let busy = false;
let checkEpoch = 0;

function showStatus(tone, title, detail) {
  const status = byId("status");
  status.replaceChildren();
  status.className = title ? `notice ${tone}` : "";
  if (!title) return;
  const heading = document.createElement("strong");
  heading.textContent = title;
  status.append(heading);
  if (detail) {
    const text = document.createElement("p");
    text.textContent = detail;
    status.append(text);
  }
}

function updateControls() {
  const actionable = queue.some(item => item.action && item.action !== "skip");
  submit.disabled = busy || folder.disabled || !workspace.value || !actionable;
  byId("file-list").hidden = !queue.length;
  const selected = workspaces.find((entry) => entry.id === workspace.value);
  byId("destination").textContent = selected ? selected.path : "Choose the workspace that should own these reports.";
}

function defaultAction(status) {
  if (status === "ok" || status === "segment") return "import";
  return "skip";
}

function actionOptions(status) {
  if (status === "invalid") return [["skip", "Skip (invalid)"]];
  if (status === "exact") return [["skip", "Skip (exact match)"], ["rename", "Save as new name"]];
  if (status === "near_duplicate") return [["skip", "Skip (near-duplicate)"], ["force", "Import anyway"], ["rename", "Save as new name"]];
  if (status === "name_conflict") return [["skip", "Skip (exists)"], ["rename", "Save as new name"]];
  return [["import", "Import"], ["skip", "Skip"]];
}

function renderQueue() {
  const list = byId("file-list");
  list.replaceChildren();
  for (const item of queue) {
    const row = document.createElement("div");
    const cls = ["file-row"];
    if (item.status === "invalid") cls.push("invalid");
    else if (item.status && item.status !== "ok") cls.push("collision");
    row.className = cls.join(" ");

    const meta = document.createElement("div");
    meta.className = "file-meta";
    const nameEl = document.createElement("strong");
    nameEl.textContent = item.file.name;
    const detailEl = document.createElement("small");
    detailEl.textContent = item.checking ? "Checking for collisions…" : (item.message || "Ready");
    meta.append(nameEl, detailEl);

    const select = document.createElement("select");
    select.setAttribute("aria-label", `Action for ${item.file.name}`);
    select.disabled = busy || item.checking || item.status === "invalid";
    for (const [val, label] of actionOptions(item.status)) {
      select.append(new Option(label, val));
    }
    select.value = item.action;
    select.onchange = () => {
      item.action = select.value;
      updateControls();
    };

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "remove";
    removeBtn.textContent = "Remove";
    removeBtn.disabled = busy;
    removeBtn.onclick = () => {
      queue = queue.filter(other => other !== item);
      renderQueue();
      updateControls();
    };

    row.append(meta, select, removeBtn);
    list.append(row);
  }
  updateControls();
}

async function checkItem(item, epoch) {
  if (!allowedTypes.test(item.file.name) || item.file.size === 0 || item.file.size > maxBytes) {
    item.checking = false;
    item.status = "invalid";
    item.action = "skip";
    item.message = "Unsupported format, empty file, or exceeds size limit.";
    return;
  }
  if (!workspace.value) {
    item.checking = false;
    item.status = "ok";
    item.action = "import";
    item.message = "Select a workspace to check collisions.";
    return;
  }
  try {
    const query = new URLSearchParams({workspace: workspace.value, name: item.file.name, folder: folder.value});
    const res = await request(`/api/import/check?${query}`, {
      method: "POST",
      headers: {"Content-Type": "application/octet-stream"},
      body: item.file,
    });
    if (epoch !== checkEpoch) return;
    item.checking = false;
    item.status = res.status;
    item.message = res.message;
    item.action = defaultAction(res.status);
  } catch (error) {
    if (epoch !== checkEpoch) return;
    item.checking = false;
    item.status = "invalid";
    item.action = "skip";
    item.message = error.message;
  }
}

async function chooseFiles(fileList) {
  showStatus("", "");
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const epoch = ++checkEpoch;
  queue = files.map(file => ({
    file,
    checking: true,
    status: "ok",
    action: "skip",
    message: "",
  }));
  renderQueue();
  for (const item of queue) {
    await checkItem(item, epoch);
    if (epoch !== checkEpoch) return;
    renderQueue();
  }
}

async function recheckQueue() {
  if (!queue.length) return;
  const epoch = ++checkEpoch;
  for (const item of queue) {
    item.checking = true;
    item.action = "skip";
  }
  renderQueue();
  for (const item of queue) {
    await checkItem(item, epoch);
    if (epoch !== checkEpoch) return;
    renderQueue();
  }
}

async function request(path, options = {}) {
  const headers = { ...options.headers, "X-Moldarium-Import": token };
  const response = await fetch(path, { ...options, headers });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "The local server could not complete the request.");
  return result;
}

async function loadWorkspaces() {
  try {
    if (!token) throw new Error("Open the full URL printed by Moldarium.");
    const result = await request("/api/workspaces");
    workspaces = result.workspaces;
    if (!workspaces.length) {
      byId("destination").textContent = "No research destinations available. Open with --project PATH to choose one.";
      return;
    }
    maxBytes = result.max_bytes;
    byId("limit").textContent = maxBytes / (1024 * 1024);
    workspace.append(new Option("Select a workspace", ""));
    for (const entry of workspaces) {
      workspace.append(new Option(entry.name, entry.id));
    }
    const remembered = workspaces.find((entry) => document.cookie.split(/;\s*/).includes(
      "moldarium-import-workspace=" + encodeURIComponent(entry.id)
    ));
    if (remembered) workspace.value = remembered.id;
    else if (workspaces.length === 1) workspace.value = workspaces[0].id;
    fields.disabled = false;
    await loadFolders();
    updateControls();
  } catch (error) {
    byId("destination").textContent = "The workspace list is unavailable.";
    showStatus("error", "Cannot connect to Moldarium.", error.message);
  }
}

async function loadFolders(newFolder = "") {
  const key = workspace.value;
  if (!newFolder) folder.replaceChildren(new Option("Reports", ""));
  if (!key) return;
  folder.disabled = true;
  updateControls();
  try {
    const query = new URLSearchParams({workspace: key, folder: newFolder});
    const {folders} = await request("/api/report-folders?" + query, {method: "POST"});
    if (workspace.value !== key) return;
    folder.replaceChildren(new Option("Reports", ""), ...folders.map(path => new Option(path, path)));
    folder.value = newFolder;
    if (newFolder) {
      byId("folder-name").value = "";
      showStatus("success", "Folder created.", newFolder);
    }
  } catch (error) {
    if (workspace.value === key) showStatus("error", "Could not load report folders.", error.message);
  } finally {
    if (workspace.value === key) {
      folder.disabled = false;
      updateControls();
    }
  }
}

byId("create-folder").onclick = async () => {
  const path = byId("folder-name").value.trim();
  if (!path || !workspace.value || busy) return;
  await loadFolders(path);
  recheckQueue();
};
folder.onchange = recheckQueue;
workspace.addEventListener("change", async () => {
  document.cookie = "moldarium-import-workspace=" + encodeURIComponent(workspace.value) +
    "; Max-Age=31536000; Path=/; SameSite=Strict";
  await loadFolders();
  updateControls();
  recheckQueue();
});
report.addEventListener("change", () => {
  chooseFiles(report.files);
  report.value = "";
});
dropArea.addEventListener("dragover", (event) => {
  event.preventDefault();
  if (!busy && !fields.disabled) dropArea.classList.add("dragging");
});
dropArea.addEventListener("dragleave", () => dropArea.classList.remove("dragging"));
dropArea.addEventListener("drop", (event) => {
  event.preventDefault();
  dropArea.classList.remove("dragging");
  if (!busy && !fields.disabled) {
    report.value = "";
    chooseFiles(event.dataTransfer.files);
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  busy = true;
  fields.disabled = true;
  submit.textContent = "Importing…";
  showStatus("", "");
  let imported = 0, skipped = 0, errors = [];
  for (const item of queue) {
    if (item.action === "skip") {
      skipped++;
      continue;
    }
    const params = {workspace: workspace.value, name: item.file.name, folder: folder.value};
    if (item.action === "force") params.force = "1";
    if (item.action === "rename") {
      params.rename = "1";
      params.force = "1";
    }
    const query = new URLSearchParams(params);
    try {
      const result = await request(`/api/import?${query}`, {
        method: "POST",
        headers: {"Content-Type": "application/octet-stream"},
        body: item.file,
      });
      if (result.index_error) errors.push(`${item.file.name}: ${result.index_error}`);
      else imported++;
    } catch (error) {
      errors.push(`${item.file.name}: ${error.message}`);
    }
  }
  busy = false;
  fields.disabled = false;
  submit.textContent = "Import report";
  if (errors.length) {
    showStatus("error", `Imported ${imported}, skipped ${skipped}, ${errors.length} failed.`, errors.join(" | "));
  } else {
    showStatus("", `Imported ${imported} report(s), skipped ${skipped}.`, "Available in Knowledge and document search.");
    queue = [];
    renderQueue();
  }
  updateControls();
});

loadWorkspaces();
