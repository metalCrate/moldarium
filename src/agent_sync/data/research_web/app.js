"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("import-form");
const fields = byId("fields");
const workspace = byId("workspace");
const report = byId("report");
const dropArea = byId("drop-area");
const submit = byId("submit");
const token = window.location.hash.slice(1);
byId("library-link").hash = window.location.hash;
const allowedTypes = /\.(md|markdown|txt|pdf|docx)$/i;
let workspaces = [];
let maxBytes = 32 * 1024 * 1024;
let selectedFile = null;
let busy = false;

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
  submit.disabled = busy || !workspace.value || !selectedFile;
  byId("selected").hidden = !selectedFile;
  byId("filename").textContent = selectedFile?.name ?? "";
  const selected = workspaces.find((entry) => entry.id === workspace.value);
  byId("destination").textContent = selected ? selected.path : "Choose the workspace that should own this report.";
}

function chooseFile(file) {
  selectedFile = null;
  showStatus("", "");
  if (file && (!allowedTypes.test(file.name) || file.size === 0 || file.size > maxBytes)) {
    showStatus("error", "This file cannot be imported.", "Choose a non-empty report in a supported format within the size limit.");
    report.value = "";
  } else {
    selectedFile = file ?? null;
  }
  updateControls();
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
    if (workspaces.length === 1) workspace.value = workspaces[0].id;
    fields.disabled = false;
    updateControls();
  } catch (error) {
    byId("destination").textContent = "The workspace list is unavailable.";
    showStatus("error", "Cannot connect to Moldarium.", error.message);
  }
}

workspace.addEventListener("change", updateControls);
report.addEventListener("change", () => chooseFile(report.files[0]));
byId("remove").addEventListener("click", () => {
  report.value = "";
  chooseFile(null);
  report.focus();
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
    chooseFile(event.dataTransfer.files[0]);
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  busy = true;
  fields.disabled = true;
  submit.textContent = "Importing…";
  showStatus("", "");
  const query = new URLSearchParams({ workspace: workspace.value, name: selectedFile.name });
  try {
    const result = await request(`/api/import?${query}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: selectedFile,
    });
    const title = result.copied ? "Report saved" : "Report already saved";
    if (result.index_error) {
      showStatus("warning", `${title}. Retry to refresh the search index.`, result.path);
    } else {
      const state = result.indexed ? "Available in document search." : "Stored as a source file.";
      showStatus("", `${title}. ${state}`, result.path);
      report.value = "";
      selectedFile = null;
    }
  } catch (error) {
    showStatus("error", "Import could not be completed.", error.message);
  } finally {
    busy = false;
    fields.disabled = false;
    submit.textContent = "Import report";
    updateControls();
  }
});

loadWorkspaces();
