/* AgentSync hub browser interface (TASK-011B).
 *
 * Read-only: only GET /api/overview (light periodic poll) and GET /api/history
 * (on demand). All untrusted text goes through textContent / createTextNode /
 * setAttribute — never innerHTML. No external assets, no actions that change
 * data. Honest labels: a lock-held delegation may be queued, an "active"
 * session is not proven running, reports and verification are self-reported
 * claims, and reviews are separate records.
 *
 * TASK-011D: the JSON APIs require this server run's access token. It is
 * bootstrapped from the launch URL fragment (#t=...), which the browser
 * never sends to the server, and attached as the X-AgentSync-Token header.
 * The fragment stays in the address bar so a page refresh keeps working;
 * the token is never placed in a request URL or stored anywhere else.
 *
 * TASK-041: a poll rebuilds the overview and the history panel. Expanded
 * <details> rows are remembered in memory by (project, section, record ID),
 * so they stay open when rows are reordered or their content changes. The
 * history panel is not rebuilt at all while its rendered state is unchanged.
 */
"use strict";

(function () {
  var OVERVIEW_POLL_MS = 5000;
  var HISTORY_LIMIT = 25;
  var embedded = window.location.pathname === "/hub/";
  var apiBase = embedded ? "/hub/api/" : "/api/";
  var TOKEN_HEADER = embedded ? "X-Moldarium-Import" : "X-AgentSync-Token";
  var apiToken = null;

  function bootstrapToken() {
    var hash = window.location.hash || "";
    if (hash.charAt(0) === "#") hash = hash.slice(1);
    var token = embedded ? (/^[\w-]{43}$/.test(hash) ? hash : null)
      : new URLSearchParams(hash).get("t");
    if (token) {
      apiToken = token;
      if (embedded) {
        document.querySelectorAll("#moldarium-hub-nav a").forEach(function (link) {
          link.hash = token;
        });
      }
    }
  }

  function apiHeaders() {
    var headers = { Accept: "application/json" };
    if (apiToken != null) headers[TOKEN_HEADER] = apiToken;
    return headers;
  }

  var SESSION_STATE_LABELS = {
    ended: "ended",
    active_unconfirmed: "active (no end recorded; liveness unconfirmed)",
    stale_candidate: "stale? (no end recorded, no recent activity)"
  };
  var DELEGATION_STATE_LABELS = {
    not_started: "not started",
    started_lock_held: "started (lock held; may be queued)",
    ended: "ended (lock released)",
    unknown: "unknown (no lock file)"
  };
  var DB_STATUS_LABELS = {
    ok: "ok",
    missing: "database missing",
    busy: "database busy",
    error: "database error",
    needs_migration: "needs migration",
    newer: "newer schema"
  };
  var KIND_LABELS = { tasks: "tasks", sessions: "sessions", events: "activity events" };

  // ------------------------------------------------------------------
  // DOM helpers — every dynamic string is text, never markup.
  // ------------------------------------------------------------------

  function h(tag, attrs) {
    var node = document.createElement(tag);
    var kids = Array.prototype.slice.call(arguments, 2);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key];
        if (value == null || value === false) return;
        if (key === "class") node.className = value;
        else if (key === "text") node.textContent = String(value);
        else if (key === "title") node.setAttribute("title", String(value));
        else if (key === "dataset") Object.assign(node.dataset, value);
        else if (key.slice(0, 2) === "on" && typeof value === "function") {
          node.addEventListener(key.slice(2), value);
        } else node.setAttribute(key, value === true ? "" : String(value));
      });
    }
    kids.forEach(function (kid) {
      if (kid == null || kid === false) return;
      if (Array.isArray(kid)) {
        kid.forEach(function (k) { if (k != null && k !== false) node.append(k); });
      } else node.append(kid);
    });
    return node;
  }

  function badge(tone, text) {
    return h("span", { class: "badge badge--" + tone, text: text });
  }

  function mono(text) {
    return h("span", { class: "mono", text: text == null ? "—" : text });
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    var date = new Date(iso);
    if (isNaN(date.getTime())) return String(iso);
    return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }

  function timeEl(iso) {
    return h("span", { class: "row-time", text: fmtTime(iso), title: iso || "" });
  }

  function authorLabel(author) {
    if (!author || typeof author !== "object") return "unknown";
    if (author.kind === "agent") {
      return "agent:" + (author.model || author.session_id || "?");
    }
    return author.kind || "unknown";
  }

  function projectId(project) {
    return project.id != null ? String(project.id) : String(project.root || "");
  }

  function metaList(pairs) {
    var dl = h("dl", { class: "meta" });
    pairs.forEach(function (pair) {
      if (pair[1] == null || pair[1] === "") return;
      dl.append(h("dt", { text: pair[0] }), h("dd", {}, pair[1]));
    });
    return dl;
  }

  function listBlock(label, items, monoItems) {
    if (!items || !items.length) return null;
    var ul = h("ul", { class: "plain-list" });
    items.forEach(function (item) {
      ul.append(h("li", monoItems ? { class: "mono", text: item } : { text: item }));
    });
    return h("div", {}, h("h4", { text: label }), ul);
  }

  function stateCard(text, isError, retry) {
    var card = h("div", { class: "card state-card" + (isError ? " state-card--error" : "") },
      h("p", { class: "state-text", text: text }));
    if (retry) {
      card.append(h("p", {}, h("button", { type: "button", onclick: retry, text: "Retry" })));
    }
    return card;
  }

  // ------------------------------------------------------------------
  // Remembered expanded rows (TASK-041)
  //
  // A row is identified by where it appears (project and section) plus its
  // record ID — never by its position — so reordering or refreshed content
  // does not lose the user's open/closed choice. State is in memory only
  // and the set of remembered open keys is bounded.
  // ------------------------------------------------------------------

  // BEGIN OPEN-ROWS-STATE
  var OPEN_ROWS_MAX = 500;   // bound on remembered expanded rows (TASK-041)
  var openRows = new Map();
  var rowIndex = null;   // key -> summary element for the render in progress

  function rowKey(projectKey, section, recordId) {
    if (projectKey == null || recordId == null || recordId === "") return null;
    return JSON.stringify([String(projectKey), section, String(recordId)]);
  }

  function isRowOpen(key) {
    return key != null && openRows.has(key);
  }

  function rememberRow(key, open) {
    if (key == null) return;
    openRows.delete(key);
    if (!open) return;
    openRows.set(key, true);
    while (openRows.size > OPEN_ROWS_MAX) {
      var oldest = openRows.keys().next();
      if (oldest.done) break;
      openRows.delete(oldest.value);   // evict the least recently opened
    }
  }

  function beginRowIndex() {
    rowIndex = new Map();
  }

  // Restore a row's open state, record later user toggles, and index its
  // summary so keyboard focus can be restored after a rebuild.
  function trackRow(details, summary, key) {
    if (key == null) return details;
    details.dataset.rowKey = key;
    summary.dataset.rowKey = key;
    if (rowIndex) rowIndex.set(key, summary);
    details.open = isRowOpen(key);
    details.addEventListener("toggle", function () {
      rememberRow(key, details.open);
    });
    return details;
  }
  // END OPEN-ROWS-STATE

  function captureViewState(container) {
    var focusedKey = null;
    var active = document.activeElement;
    if (active && active.tagName === "SUMMARY" && active.dataset &&
        active.dataset.rowKey && container.contains(active)) {
      focusedKey = active.dataset.rowKey;
    }
    return {
      focusedKey: focusedKey,
      x: window.pageXOffset || 0,
      y: window.pageYOffset || 0
    };
  }

  function restoreViewState(saved) {
    if (!saved) return;
    if (saved.focusedKey && rowIndex) {
      var summary = rowIndex.get(saved.focusedKey);
      if (summary) summary.focus({ preventScroll: true });
    }
    window.scrollTo(saved.x, saved.y);
  }

  // ------------------------------------------------------------------
  // Evidence rendering (reports, verification, reviews)
  // ------------------------------------------------------------------

  function verificationInfo(verification) {
    if (!verification) {
      return { label: "none reported (a report is a claim, not proof)", tone: "muted", counts: "", notRun: [] };
    }
    var map = {
      unverified: ["unverified (self-reported)", "warn"],
      partially_verified: ["partially verified (self-reported)", "warn"],
      verified: ["verified (self-reported claim)", "warn"],
      failed: ["FAILED (self-reported)", "bad"]
    };
    var entry = map[verification.status] || [String(verification.status || "unknown"), "muted"];
    var counts = [];
    if (verification.tests_passed != null) counts.push(verification.tests_passed + " passed");
    if (verification.tests_failed != null) counts.push(verification.tests_failed + " failed");
    return {
      label: entry[0],
      tone: entry[1],
      counts: counts.length ? "tests: " + counts.join(", ") : "",
      notRun: verification.tests_not_run || []
    };
  }

  function referenceInfo(references) {
    var handoff = null;
    var delegation = null;
    (references || []).forEach(function (ref) {
      if (typeof ref !== "string") return;
      if (ref.slice(0, 8) === "handoff:" && handoff == null) handoff = ref.slice(8);
      if (ref.slice(0, 11) === "delegation:" && delegation == null) delegation = ref.slice(11);
    });
    return { handoff: handoff, delegation: delegation };
  }

  function reviewBlock(review) {
    if (!review || typeof review !== "object") return null;
    var tones = { pass: "ok", needs_changes: "warn", blocked: "bad" };
    var outcome = String(review.outcome || "unknown");
    var block = h("div", { class: "evidence evidence--review" },
      h("h4", {}, "Review (separate record)", badge(tones[outcome] || "muted", outcome)));
    var target = review.target ? String(review.target) : "";
    block.append(metaList([
      ["Base", review.base ? mono(String(review.base).slice(0, 12)) : null],
      ["Target", target ? h("span", { class: "mono", text: target.slice(0, 12), title: target }) : null],
      ["Review event", review.event_id != null ? mono("#" + review.event_id) : null],
      ["Reviews report", review.completion_event_id != null ? mono("#" + review.completion_event_id) : null]
    ]));
    if (review.matches_latest_report === false) {
      block.append(h("p", { class: "muted", text: "This review covers an earlier report, not the latest one." }));
    }
    return block;
  }

  function reportEvidence(report, review) {
    var block = h("div", { class: "evidence" },
      h("h4", {}, "Report (agent claim)",
        report.event_id != null ? badge("muted", "event #" + report.event_id) : null));
    block.append(metaList([
      ["Reported", timeEl(report.timestamp)],
      ["By", h("span", { text: authorLabel(report.author) })],
      ["System", report.system ? h("span", { text: report.system }) : null]
    ]));
    if (report.summary) block.append(h("p", { text: report.summary }));
    if (report.details) block.append(h("pre", { class: "details-text", text: report.details }));

    var info = verificationInfo(report.verification);
    block.append(h("h4", {}, "Verification", badge(info.tone, info.label)));
    if (info.counts) block.append(h("p", { class: "muted", text: info.counts }));
    if (info.notRun.length) {
      block.append(listBlock("Tests not run", info.notRun, false));
    }

    var refs = referenceInfo(report.references);
    block.append(metaList([
      ["Handoff", refs.handoff ? mono(refs.handoff) : null],
      ["Delegation", refs.delegation ? mono(refs.delegation) : null]
    ]));
    block.append(listBlock("Changed files", report.changed_files, true));
    block.append(listBlock("References", report.references, true));
    if (review) block.append(reviewBlock(review));
    return block;
  }

  // ------------------------------------------------------------------
  // Overview rows
  // ------------------------------------------------------------------

  function sessionRow(session, projectKey) {
    var state = String(session.state || "");
    var stateLabel = SESSION_STATE_LABELS[state] || state || "unknown";
    var tone = state === "ended" ? "muted" : "warn";
    var summary = h("summary", {},
      h("span", { class: "row-id", text: session.session_id || "?" }),
      h("span", { class: "row-title", text: session.agent_label || session.agent || "", title: session.agent_label || session.agent || "" }),
      badge(tone, stateLabel));
    var row = h("details", { class: "row" }, summary);
    var worktrees = (session.worktrees_touched || []).join(", ");
    row.append(h("div", { class: "row-body" }, metaList([
      ["Model", session.model ? mono(session.model) : null],
      ["Provider", session.provider_host || session.provider ? mono(session.provider_host || session.provider) : null],
      ["Started", timeEl(session.started_at)],
      ["Ended", session.ended_at ? timeEl(session.ended_at) : null],
      ["Last activity", session.last_activity ? timeEl(session.last_activity) : null],
      ["Cursor", session.cursor != null ? mono(String(session.cursor)) : null],
      ["Notified", session.notified != null ? mono(String(session.notified)) : null],
      ["Unseen", session.unseen != null ? mono(String(session.unseen)) : null],
      ["Edits", session.edit_count != null ? mono(String(session.edit_count)) : null],
      ["Worktrees", worktrees ? h("span", { text: worktrees }) : null]
    ])));
    trackRow(row, summary, rowKey(projectKey, "overview/sessions", session.session_id));
    return h("li", {}, row);
  }

  function formatElapsed(seconds) {
    if (seconds < 60) return seconds + "s";
    if (seconds < 3600) return Math.floor(seconds / 60) + "m " + (seconds % 60) + "s";
    return Math.floor(seconds / 3600) + "h " + Math.floor((seconds % 3600) / 60) + "m";
  }

  // TASK-044 follow-up: start, source, elapsed time and approximate tokens.
  // No start record means no line at all; tokens are shown only when a
  // transcript was read, never as zero.
  function timingBlock(timing) {
    var tokens;
    if (timing.usage) {
      var u = timing.usage;
      var total = (u.input_tokens || 0) + (u.output_tokens || 0) + (u.cache_read_input_tokens || 0);
      tokens = total.toLocaleString() + " (in " + (u.input_tokens || 0).toLocaleString()
        + ", out " + (u.output_tokens || 0).toLocaleString() + ", cached "
        + (u.cache_read_input_tokens || 0).toLocaleString() + ")"
        + (u.partial ? " · partial" : "") + " · approximate";
    } else {
      tokens = timing.running ? "available after the run reports" : "no transcript found";
    }
    return h("dl", { class: "meta" },
      h("dt", { text: "Source" }), h("dd", { text: timing.source || "not recorded" }),
      h("dt", { text: "Started" }), h("dd", {}, timeEl(timing.started_at)),
      h("dt", { text: timing.running ? "Elapsed so far" : "Elapsed" }),
      h("dd", { text: formatElapsed(timing.elapsed_seconds) }),
      h("dt", { text: "Tokens" }), h("dd", { text: tokens }));
  }

  // ------------------------------------------------------------------
  // Messages tab (D33): the newest messages of a delegation's Claude session,
  // read on demand from /api/transcript. Row tab choice and fetched messages
  // are kept by row key, so the periodic overview rebuild does not lose them.
  // ------------------------------------------------------------------

  var MSG_REFRESH_MS = 4000;
  var MSG_CACHE_MAX = 60;
  var rowTabs = new Map();     // row key -> "messages" (details is the default)
  var msgCache = new Map();    // row key -> { body, error, at }
  var msgPanels = new Map();   // row key -> panel element of the latest render
  var msgInFlight = new Set();

  function rememberMessages(key, entry) {
    msgCache.delete(key);
    msgCache.set(key, entry);
    while (msgCache.size > MSG_CACHE_MAX) {
      var oldest = msgCache.keys().next();
      if (oldest.done) break;
      msgCache.delete(oldest.value);
    }
  }

  function messagePart(part) {
    if (part.kind === "tool_use") {
      return h("p", { class: "msg-tool" },
        h("span", { class: "mono", text: "▸ " + part.name }),
        part.detail ? h("span", { class: "muted", text: "  " + part.detail }) : null);
    }
    if (part.kind === "tool_result") {
      return h("p", { class: "msg-result muted" },
        part.error ? badge("bad", "error") : null,
        h("span", { text: "↳ " + (part.text || "(empty result)") }));
    }
    return h("p", { class: "msg-text", text: part.text || "" });
  }

  function renderMessages(panel, entry, onRefresh) {
    var refresh = h("button", { class: "btn", type: "button", text: "Refresh", onclick: onRefresh });
    if (!entry) {
      panel.replaceChildren(h("p", { class: "muted", text: "Loading messages…" }));
      return;
    }
    if (entry.error) {
      panel.replaceChildren(h("p", { class: "empty-note", text: "Could not load messages: " + entry.error }), refresh);
      return;
    }
    var body = entry.body || {};
    if (!body.available) {
      panel.replaceChildren(h("p", { class: "empty-note", text: body.reason || "No messages available." }), refresh);
      return;
    }
    var items = (body.messages || []).map(function (message) {
      var who = message.role === "assistant" ? "Agent" : "User / tool results";
      return h("li", { class: "msg msg-" + message.role },
        h("div", { class: "msg-head" },
          h("span", { class: "msg-role", text: who }),
          message.timestamp ? timeEl(message.timestamp) : null),
        (message.parts || []).map(messagePart));
    });
    var note = (body.truncated ? "Showing the newest messages only. " : "")
      + "Updated " + (body.updated_at || "?") + ". Transcript text is shown as recorded.";
    panel.replaceChildren(
      h("p", { class: "muted", text: note }),
      items.length ? h("ol", { class: "msg-list" }, items) : h("p", { class: "empty-note", text: "No messages yet." }),
      refresh);
  }

  function loadMessages(key, projectKey, delegationId, force) {
    var cached = msgCache.get(key);
    var panel = msgPanels.get(key);
    if (panel) renderMessages(panel, cached, function () { loadMessages(key, projectKey, delegationId, true); });
    if (!force && cached && Date.now() - cached.at < MSG_REFRESH_MS) return;
    if (msgInFlight.has(key)) return;
    msgInFlight.add(key);
    var url = apiBase + "transcript?project=" + encodeURIComponent(projectKey)
      + "&delegation=" + encodeURIComponent(delegationId) + "&limit=20";
    fetch(url, { cache: "no-store", headers: apiHeaders() })
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (body) {
          if (!res.ok || !body || body.error) {
            throw new Error((body && body.error) || "HTTP " + res.status);
          }
          return body;
        });
      })
      .then(function (body) { rememberMessages(key, { body: body, error: null, at: Date.now() }); })
      .catch(function (err) {
        rememberMessages(key, { body: null, error: String((err && err.message) || err), at: Date.now() });
      })
      .then(function () {
        msgInFlight.delete(key);
        var target = msgPanels.get(key);
        if (target && target.isConnected) {
          renderMessages(target, msgCache.get(key), function () { loadMessages(key, projectKey, delegationId, true); });
        }
      });
  }

  // TASK-053: "<Title> · <id>" when the launch recorded a deterministic task
  // title, plain "<id>" otherwise. The id stays visible so wait/review still
  // work. Every string is textContent, never markup.
  function delegationHead(delegation) {
    var id = delegation.id || "?";
    if (delegation.title) {
      var head = String(delegation.title) + " · " + id;
      return h("span", { class: "row-id row-id--titled", text: head, title: head });
    }
    return h("span", { class: "row-id", text: id });
  }

  // TASK-053: compact live-progress and self-reported milestone lines for a
  // running (lock-held) delegation. Deterministic transcript stats come from
  // live_progress; the milestone is the agent's own claim, labelled as such.
  function liveProgressLines(delegation) {
    if (String(delegation.state || "") !== "started_lock_held") return [];
    var lines = [];
    var lp = delegation.live_progress;
    if (lp && typeof lp === "object") {
      var bits = [];
      if (lp.phase) bits.push(String(lp.phase));
      if (lp.turns != null) bits.push(lp.turns + (lp.turns === 1 ? " turn" : " turns"));
      if (lp.edited_files_count != null) {
        bits.push(lp.edited_files_count + (lp.edited_files_count === 1 ? " edit" : " edits"));
      }
      if (lp.last_tool) {
        bits.push("last: " + lp.last_tool + (lp.last_detail ? " " + lp.last_detail : ""));
      }
      if (lp.clipped_tail) bits.push("tail only");
      if (bits.length) lines.push(h("span", { class: "row-live", text: bits.join(" · ") }));
    }
    var ms = delegation.milestone;
    if (ms && typeof ms === "object" && ms.summary) {
      var label = "milestone (self-reported): " + ms.summary;
      if (ms.phase) label += " [" + ms.phase + "]";
      lines.push(h("span", { class: "row-live row-live--milestone", text: label }));
    }
    return lines;
  }

  function delegationRow(delegation, projectKey) {
    var state = String(delegation.state || "");
    var stateLabel = DELEGATION_STATE_LABELS[state] || state || "unknown";
    var tones = { not_started: "muted", started_lock_held: "warn", ended: "ok", unknown: "muted" };
    var summary = h("summary", {},
      delegationHead(delegation),
      badge(tones[state] || "muted", stateLabel),
      h("span", { class: "row-title", text: delegation.task || "task unknown", title: delegation.task || "" }),
      liveProgressLines(delegation));
    var row = h("details", { class: "row" }, summary);
    var body = h("div", { class: "row-body" });
    var detailsPanel = h("div", { class: "tab-panel" });
    if (delegation.timing) detailsPanel.append(timingBlock(delegation.timing));
    if (delegation.report) {
      detailsPanel.append(reportEvidence(delegation.report, delegation.review));
      if (delegation.report_count > 1) {
        detailsPanel.append(h("p", { class: "muted", text: delegation.report_count + " reports recorded; the latest is shown. All reports are in the Tasks tab." }));
      }
    } else {
      detailsPanel.append(h("p", { class: "empty-note", text: "No report yet." }));
      if (delegation.review) detailsPanel.append(reviewBlock(delegation.review));
    }
    var key = rowKey(projectKey, "overview/delegations", delegation.id);
    var hasLive = !!(delegation.timing && delegation.timing.live_link) && key != null;
    if (hasLive) {
      var messagesPanel = h("div", { class: "tab-panel", hidden: true });
      var detailsTab = h("button", { role: "tab", type: "button", text: "Details" });
      var messagesTab = h("button", { role: "tab", type: "button", text: "Messages" });
      msgPanels.set(key, messagesPanel);
      var select = function (which) {
        var showMessages = which === "messages";
        detailsTab.setAttribute("aria-selected", showMessages ? "false" : "true");
        messagesTab.setAttribute("aria-selected", showMessages ? "true" : "false");
        detailsPanel.hidden = showMessages;
        messagesPanel.hidden = !showMessages;
        if (showMessages) rowTabs.set(key, "messages"); else rowTabs.delete(key);
        if (showMessages) loadMessages(key, projectKey, delegation.id, false);
      };
      detailsTab.addEventListener("click", function () { select("details"); });
      messagesTab.addEventListener("click", function () { select("messages"); });
      body.append(h("div", { class: "tabs", role: "tablist" }, detailsTab, messagesTab));
      body.append(detailsPanel, messagesPanel);
      select(rowTabs.get(key) === "messages" ? "messages" : "details");
    } else {
      body.append(detailsPanel);
    }
    row.append(body);
    trackRow(row, summary, key);
    return h("li", {}, row);
  }

  function eventRow(event, projectKey, section) {
    var summary = h("summary", {},
      timeEl(event.timestamp),
      badge("accent", String(event.type || "event")),
      h("span", { class: "row-title", text: event.summary || "", title: event.summary || "" }),
      h("span", { class: "row-time", text: authorLabel(event.author) }));
    var row = h("details", { class: "row" }, summary);
    var body = h("div", { class: "row-body" });
    body.append(metaList([
      ["Event", event.event_id != null ? mono("#" + event.event_id) : null],
      ["By", h("span", { text: authorLabel(event.author) })],
      ["System", event.system ? h("span", { text: event.system }) : null],
      ["Base revision", event.base_revision != null ? mono(String(event.base_revision)) : null],
      ["Priority", event.priority && event.priority !== "normal" ? mono(event.priority) : null]
    ]));
    if (event.summary) body.append(h("p", { text: event.summary }));
    if (event.details) body.append(h("pre", { class: "details-text", text: event.details }));
    body.append(listBlock("Changed files", event.changed_files, true));
    body.append(listBlock("References", event.references, true));
    body.append(listBlock("Invalidates", event.invalidates, true));
    row.append(body);
    trackRow(row, summary, rowKey(projectKey, section, event.event_id));
    return h("li", {}, row);
  }

  function sectionCard(title, count, rows, emptyText, note) {
    var card = h("section", { class: "card" },
      h("h3", {}, title, count != null ? h("span", { class: "card-count", text: String(count) }) : null));
    if (note) card.append(h("p", { class: "section-note", text: note }));
    if (rows && rows.length) {
      card.append(h("ul", { class: "rows" }, rows));
    } else {
      card.append(h("p", { class: "empty-note", text: emptyText }));
    }
    return card;
  }

  // ------------------------------------------------------------------
  // History rows
  // ------------------------------------------------------------------

  function historyTaskRow(item, projectKey) {
    var info = verificationInfo(item.verification);
    var summary = h("summary", {},
      timeEl(item.timestamp),
      h("span", { class: "row-title", text: item.summary || "(no summary)", title: item.summary || "" }),
      badge(info.tone, info.label),
      item.review ? badge("accent", "reviewed") : null);
    var row = h("details", { class: "row" }, summary);
    row.append(h("div", { class: "row-body" }, reportEvidence(item, item.review)));
    trackRow(row, summary, rowKey(projectKey, "history/tasks", item.event_id));
    return h("li", {}, row);
  }

  function historySessionRow(item) {
    var ended = !!item.ended_at;
    function cell(label, value) {
      return h("span", { class: "cell" },
        h("span", { class: "cell-label", text: label }), value);
    }
    return h("li", {}, h("div", { class: "session-grid" },
      cell("Session", h("span", { class: "mono", text: item.session_id || "?" })),
      cell("Agent", h("span", { text: item.agent || "—" })),
      cell("Model", h("span", { class: "mono", text: item.model || "—" })),
      cell("Provider", h("span", { class: "mono", text: item.provider || "—" })),
      cell("Started", timeEl(item.started_at)),
      cell("Ended", ended ? timeEl(item.ended_at) : badge("muted", "no end recorded"))));
  }

  function historyEventRow(item, projectKey) {
    return eventRow(item, projectKey, "history/events");
  }

  // ------------------------------------------------------------------
  // State
  // ------------------------------------------------------------------

  var state = {
    projects: [],
    selectedId: null,
    overview: { status: "loading", error: null, updatedAt: null, disconnected: false },
    overviewInFlight: false,
    selectSignature: null,
    overviewSignature: null,  // data last painted into the overview
    history: {
      kind: "tasks",
      q: "",
      loaded: false,
      status: "idle",       // idle | loading | ok | error
      error: null,
      items: [],
      page: 0,
      cursors: [null],      // cursors[i] fetched page i
      nextCursor: null,
      seq: 0,
      lastFetch: { cursor: null, page: 0 },
      reloadPending: false, // a token change wants the loaded page again
      lastRendered: null    // inputs of the last history-panel rebuild
    }
  };

  var dom = {};

  function announce(message) {
    dom.announcer.textContent = message;
  }

  function selectedProject() {
    for (var i = 0; i < state.projects.length; i++) {
      if (projectId(state.projects[i]) === state.selectedId) return state.projects[i];
    }
    return null;
  }

  // ------------------------------------------------------------------
  // Connection / overview rendering
  // ------------------------------------------------------------------

  function renderConnection() {
    var overview = state.overview;
    var badgeEl = dom.connBadge;
    var detail = dom.connDetail;
    if (overview.status === "loading") {
      badgeEl.className = "badge badge--muted";
      badgeEl.textContent = "Loading…";
      detail.textContent = "";
    } else if (overview.status === "error") {
      badgeEl.className = "badge badge--bad";
      badgeEl.textContent = "Unavailable";
      detail.textContent = overview.error || "Could not load the overview.";
    } else if (overview.disconnected) {
      badgeEl.className = "badge badge--warn";
      badgeEl.textContent = "Disconnected";
      detail.textContent = "Showing the last successful view from " +
        overview.updatedAt.toLocaleTimeString() + ". Retrying…";
    } else {
      badgeEl.className = "badge badge--ok";
      badgeEl.textContent = "Live";
      detail.textContent = "Updated " + overview.updatedAt.toLocaleTimeString();
    }
  }

  function renderProjectSelector() {
    var projects = state.projects;
    var signature = JSON.stringify(projects.map(function (p) {
      return [projectId(p), p.root, p.db_status, (p.roots || []).length, p.pending_review_count || 0];
    }));
    if (signature === state.selectSignature) return;
    state.selectSignature = signature;
    dom.projectSelect.replaceChildren();
    if (!projects.length) {
      dom.projectSelect.append(h("option", { value: "", text: "No projects in this hub view" }));
      dom.projectSelect.disabled = true;
      return;
    }
    projects.forEach(function (p) {
      var label = String(p.root || projectId(p));
      var extra = (p.roots || []).length - 1;
      if (p.pending_review_count) label += " · " + p.pending_review_count + " pending review"
        + (p.pending_review_count === 1 ? "" : "s");
      if (extra > 0) label += "  (+" + extra + " root" + (extra > 1 ? "s" : "") + ")";
      if (p.db_status && p.db_status !== "ok") {
        label += "  — " + (DB_STATUS_LABELS[p.db_status] || p.db_status);
      }
      dom.projectSelect.append(h("option", { value: projectId(p), text: label }));
    });
    dom.projectSelect.disabled = false;
    if (state.selectedId != null) dom.projectSelect.value = state.selectedId;
  }

  function renderProjectMeta() {
    var project = selectedProject();
    if (!project) { dom.projectMeta.textContent = ""; return; }
    var parts = [String(project.root || "")];
    var extra = (project.roots || []).filter(function (r) { return r !== project.root; });
    if (extra.length) parts.push("also: " + extra.join(", "));
    if (project.database) parts.push("database: " + project.database);
    if (project.db_status === "ok" && project.revision != null) {
      parts.push("revision " + project.revision);
    }
    dom.projectMeta.textContent = parts.join("  ·  ");
  }

  function renderOverview() {
    var overview = state.overview;
    var view = captureViewState(dom.overview);
    beginRowIndex();
    dom.overviewNote.textContent = overview.disconnected
      ? "Live refresh failed; showing the last successful snapshot."
      : "Refreshes every " + Math.round(OVERVIEW_POLL_MS / 1000) + " s.";
    renderProjectSelector();
    renderProjectMeta();

    if (overview.status === "loading") {
      state.overviewSignature = null;
      dom.overview.setAttribute("aria-busy", "true");
      dom.overview.replaceChildren(stateCard("Loading overview…", false, null));
      restoreViewState(view);
      return;
    }
    if (overview.status === "error" && !state.projects.length) {
      state.overviewSignature = null;
      dom.overview.setAttribute("aria-busy", "false");
      dom.overview.replaceChildren(stateCard(
        "Could not load the overview: " + (overview.error || "unknown error"), true, pollOverview));
      restoreViewState(view);
      return;
    }
    dom.overview.setAttribute("aria-busy", "false");
    if (!state.projects.length) {
      state.overviewSignature = null;
      dom.overview.replaceChildren(stateCard(
        "No projects to show. Register projects with 'agent-sync hub projects add DIR', or start the hub with --project / --all.", false, null));
      restoreViewState(view);
      return;
    }
    var project = selectedProject();
    if (!project) { state.overviewSignature = null; return; }

    // A poll with unchanged data must not replace the DOM: that would drop
    // focus and scroll inside rows the user is reading.
    var signature = JSON.stringify([state.selectedId, project]);
    if (signature === state.overviewSignature) return;
    state.overviewSignature = signature;

    var projectKey = projectId(project);
    var cards = [];
    var dbOk = project.db_status === "ok";
    if (!dbOk) {
      var statusLabel = DB_STATUS_LABELS[project.db_status] || String(project.db_status || "error");
      cards.push(h("div", { class: "card state-card card--error" },
        h("p", { class: "state-text" },
          badge("bad", statusLabel),
          " ",
          project.error || "This project's database is not readable."),
        h("p", { class: "section-note", text: "Delegation lock files are probed independently and may still be shown below." })));
    }
    var unavailable = dbOk ? null : "Unavailable — the database is not readable.";
    if ((project.pending_reviews || []).length) {
      cards.push(sectionCard("Pending reviews", project.pending_review_count || project.pending_reviews.length,
        project.pending_reviews.map(function (request) {
          var outcome = request.latest_outcome;
          return h("li", {}, h("div", { class: "row-body" },
            badge("warn", request.status === "awaiting_evidence" ? "Awaiting evidence"
              : request.commit ? "Awaiting review" : "Needs commit"),
            h("p", { text: request.title }),
            h("p", { class: "section-note", text: "Request #" + request.id + " · "
              + (request.reviewer || "Reviewer unassigned") + (request.commit ? " · " + request.commit : "") }),
            outcome ? h("p", { text: outcome.verdict.replace(/_/g, " ") + " · " + outcome.reviewer + " · " + outcome.report }) : "",
            outcome ? h("ul", {}, (outcome.evidence_needed || []).map(function (item) {
              return h("li", { text: item });
            })) : "",
            outcome ? findingsPeekNode(outcome.findings) : ""));
        })));
    }
    function findingsPeekNode(findings) {
      if (!Array.isArray(findings) || !findings.length) return "";
      return h("details", { class: "findings-peek" },
        h("summary", { text: "Peek findings (" + findings.length + ")" }),
        h("ul", {}, findings.map(function (f) {
          var sev = f && f.severity ? "[" + f.severity + "] " : "";
          var title = f && f.title ? f.title : String(f || "");
          var loc = f && f.location ? " — " + f.location : "";
          return h("li", { text: sev + title + loc });
        })));
    }
    var reviewRuns = (project.review_runs || []).filter(function (run) { return run.kind !== "audit"; });
    var auditRuns = (project.review_runs || []).filter(function (run) { return run.kind === "audit"; });
    function formatDuration(seconds) {
      var total = Math.max(0, Math.floor(Number(seconds) || 0));
      var h = Math.floor(total / 3600);
      var m = Math.floor((total % 3600) / 60);
      var s = total % 60;
      if (h > 0) return h + "h " + m + "m";
      if (m > 0) return m + "m " + s + "s";
      return s + "s";
    }
    function runDurationNode(run) {
      if (run.status === "running" && typeof run.started_at === "number") {
        var span = h("span", { "data-started-at": String(run.started_at), text: formatDuration(Date.now() / 1000 - run.started_at) });
        return span;
      }
      if (typeof run.duration_s === "number") {
        return h("span", { text: formatDuration(run.duration_s) });
      }
      return null;
    }
    function severitySummaryText(findings) {
      if (!Array.isArray(findings)) return "";
      if (!findings.length) return " · 0 findings";
      var order = ["critical", "high", "medium", "low", "info"];
      var counts = {};
      findings.forEach(function (f) {
        var sev = (f && f.severity) || "info";
        counts[sev] = (counts[sev] || 0) + 1;
      });
      var parts = [];
      order.forEach(function (sev) {
        if (counts[sev]) parts.push(counts[sev] + " " + sev);
      });
      return parts.length ? " · " + parts.join(", ") : "";
    }
    function handoffPreviewNode(handoffPath) {
      if (!handoffPath) return "";
      var pre = h("pre", { class: "handoff-preview", text: "Loading..." });
      var loaded = false;
      var details = h("details", {
        class: "handoff-peek",
        ontoggle: function () {
          if (!details.open || loaded) return;
          loaded = true;
          fetch(apiBase + "handoff?project=" + encodeURIComponent(projectKey)
            + "&path=" + encodeURIComponent(handoffPath), { headers: apiHeaders() })
            .then(function (res) {
              if (!res.ok) throw new Error("HTTP " + res.status);
              return res.json();
            })
            .then(function (data) {
              pre.textContent = (data && data.content) || "(empty)";
            })
            .catch(function (err) {
              pre.textContent = "Could not load handoff: " + err.message;
            });
        },
      }, h("summary", { text: "View handoff (" + handoffPath + ")" }), pre);
      return details;
    }
    function formatTokens(n) {
      var v = Number(n) || 0;
      if (v >= 1000000) return (v / 1000000).toFixed(1) + "M tok";
      if (v >= 1000) return (v / 1000).toFixed(1) + "k tok";
      return v + " tok";
    }
    function runUsageText(run) {
      var u = run && run.usage;
      if (!u || typeof u.total_tokens !== "number" || u.total_tokens <= 0) return "";
      var out = " · " + formatTokens(u.total_tokens);
      if (typeof u.cost === "number" && u.cost > 0) {
        out += " ($" + u.cost.toFixed(4) + ")";
      }
      return out;
    }
    function runUsageTitle(run) {
      var u = run && run.usage;
      if (!u || typeof u.total_tokens !== "number") return "";
      return "in: " + (u.input || 0) + " · out: " + (u.output || 0) + " · cache_read: " + (u.cache_read || 0);
    }
    if (reviewRuns.length) {
      cards.push(sectionCard("Pi reviews", reviewRuns.length,
        reviewRuns.map(function (run) {
          var label = String(run.verdict || run.status).replace(/_/g, " ");
          var kindText = run.kind === "redteam" ? "Red-team"
            : run.kind === "audit" ? "Audit" + (run.file_count ? " · " + run.file_count + " files" : "")
            : (run.request_id != null ? "Request #" + run.request_id : "Review");
          var titleText = run.title || run.scope
            || (run.kind === "review" || run.kind == null ? kindText + " (title not recorded)" : kindText);
          var toolsText = run.allow_tools ? "tools: on" : "no-tools";
          var shortCommit = run.commit ? String(run.commit).slice(0, 7) : "";
          var dur = runDurationNode(run);
          return h("li", {}, h("div", { class: "row-body" },
            badge(run.status === "completed" ? "ok" : "warn", label),
            h("p", { text: titleText }),
            h("p", {
              class: "section-note",
              title: runUsageTitle(run),
              text: kindText + " · " + run.model + " · " + run.thinking + " · " + toolsText
                + severitySummaryText(run.findings) + runUsageText(run),
            }, dur ? [" · ", dur] : []),
            shortCommit ? h("p", {
              class: "section-note",
              title: (run.commit || "") + " · " + (run.run_id || ""),
              text: "Commit " + shortCommit + " · " + String(run.run_id || "").slice(0, 8),
            }) : "",
            run.summary ? h("p", { class: "section-note", text: run.summary }) : "",
            findingsPeekNode(run.findings),
            handoffPreviewNode(run.handoff),
            run.error ? h("p", { text: run.error }) : ""));
        })));
    }
    if (auditRuns.length) {
      cards.push(sectionCard("Audits", auditRuns.length,
        auditRuns.map(function (run) {
          var progress = run.total_passes ? " · " + run.completed_passes + "/" + run.total_passes
            + " passes completed" + (run.failed_passes ? " · " + run.failed_passes + " failed" : "") : "";
          var dur = runDurationNode(run);
          return h("li", {}, h("div", { class: "row-body" },
            badge(run.status === "completed" ? "ok" : "warn",
              String(run.status === "partial" ? "partial" : run.verdict || run.status).replace(/_/g, " ")),
            h("p", { text: run.file_count + " files · " + run.model + " · " + run.thinking + progress + runUsageText(run) }, dur ? [" · ", dur] : []),
            h("p", { class: "section-note", text: run.commit + " · " + run.run_id }),
            run.handoff ? h("p", { text: run.handoff }) : "",
            (run.failure_reasons || []).length ? h("ul", {}, run.failure_reasons.map(function (failure) {
              return h("li", { text: failure.count + (failure.count === 1 ? " pass · " : " passes · ") + failure.reason });
            })) : "",
            run.consolidation_error ? h("p", { text: "Consolidation · " + run.consolidation_error }) : "",
            run.error ? h("p", { text: run.error }) : ""));
        })));
    }
    cards.push(sectionCard(
      "Sessions", (project.sessions || []).length,
      (project.sessions || []).map(function (session) { return sessionRow(session, projectKey); }),
      unavailable || "No sessions recorded."));
    cards.push(sectionCard(
      "Delegations", (project.delegations || []).length,
      (project.delegations || []).map(function (delegation) { return delegationRow(delegation, projectKey); }),
      dbOk ? "No delegations recorded." : "No delegation lock files or reports found."));
    cards.push(sectionCard(
      "Recent activity", (project.activity || []).length,
      (project.activity || []).map(function (event) { return eventRow(event, projectKey, "overview/activity"); }),
      unavailable || "No activity recorded.",
      dbOk ? "Latest events only — full history in the Activity tab below." : null));
    dom.overview.replaceChildren.apply(dom.overview, cards);
    restoreViewState(view);
  }

  // ------------------------------------------------------------------
  // History rendering
  // ------------------------------------------------------------------

  function historyViewUnchanged(history, hasProject) {
    var last = history.lastRendered;
    return !!last &&
      last.project === state.selectedId &&
      last.hasProject === hasProject &&
      last.kind === history.kind &&
      last.q === history.q &&
      last.status === history.status &&
      last.error === history.error &&
      last.page === history.page &&
      last.nextCursor === history.nextCursor &&
      last.fetchPage === history.lastFetch.page &&
      last.fetchCursor === history.lastFetch.cursor &&
      last.items === history.items &&
      last.loaded === history.loaded;
  }

  function renderHistory() {
    var history = state.history;
    var panel = dom.historyPanel;
    var hasProject = state.selectedId != null && state.projects.length > 0;

    // Polls call this every few seconds. When nothing the panel shows has
    // changed, leave the DOM — and its expanded rows and focus — untouched.
    if (historyViewUnchanged(history, hasProject)) return;
    history.lastRendered = {
      project: state.selectedId,
      hasProject: hasProject,
      kind: history.kind,
      q: history.q,
      status: history.status,
      error: history.error,
      page: history.page,
      nextCursor: history.nextCursor,
      fetchPage: history.lastFetch.page,
      fetchCursor: history.lastFetch.cursor,
      items: history.items,
      loaded: history.loaded
    };

    var view = captureViewState(panel);
    beginRowIndex();
    dom.searchInput.disabled = !hasProject;
    dom.searchButton.disabled = !hasProject;
    dom.searchClear.disabled = !hasProject || !history.q;
    panel.setAttribute("aria-busy", history.status === "loading" ? "true" : "false");

    if (!hasProject) {
      panel.replaceChildren(stateCard("Select a project to browse its history.", false, null));
      dom.pager.hidden = true;
      restoreViewState(view);
      return;
    }
    if (history.status === "idle") {
      panel.replaceChildren(stateCard(
        "History loads on demand and is never polled.", false, null));
      panel.firstChild.append(h("p", {},
        h("button", {
          type: "button",
          text: "Load " + KIND_LABELS[history.kind],
          onclick: function () { fetchHistory(null, 0); }
        })));
      dom.pager.hidden = true;
      restoreViewState(view);
      return;
    }
    if (history.status === "loading") {
      panel.replaceChildren(stateCard("Loading " + KIND_LABELS[history.kind] + "…", false, null));
      dom.pager.hidden = false;
      dom.pagePrev.disabled = true;
      dom.pageNext.disabled = true;
      dom.pagerStatus.textContent = "Page " + (history.lastFetch.page + 1);
      restoreViewState(view);
      return;
    }
    if (history.status === "error") {
      panel.replaceChildren(stateCard(
        "Could not load history: " + (history.error || "unknown error"), true,
        function () { fetchHistory(history.lastFetch.cursor, history.lastFetch.page); }));
      dom.pager.hidden = true;
      restoreViewState(view);
      return;
    }

    // status === "ok"
    if (!history.items.length) {
      var message = "No " + KIND_LABELS[history.kind] + " found";
      message += history.q ? " for “" + history.q + "”." : ".";
      if (history.q) message += " Try a different search.";
      panel.replaceChildren(stateCard(message, false, null));
    } else {
      var rowFn = history.kind === "tasks" ? historyTaskRow
        : history.kind === "sessions" ? historySessionRow : historyEventRow;
      var projectKey = state.selectedId;
      panel.replaceChildren(h("ul", { class: "history-list" },
        history.items.map(function (item) { return rowFn(item, projectKey); })));
    }
    dom.pager.hidden = false;
    dom.pagePrev.disabled = history.page === 0;
    dom.pageNext.disabled = !history.nextCursor;
    dom.pagerStatus.textContent = "Page " + (history.page + 1) + " · " +
      history.items.length + " item" + (history.items.length === 1 ? "" : "s") +
      (history.q ? " · search: “" + history.q + "”" : "");
    restoreViewState(view);
  }

  function renderTabs() {
    dom.tabs.forEach(function (tab) {
      var selected = tab.dataset.kind === state.history.kind;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.tabIndex = selected ? 0 : -1;
    });
    dom.historyPanel.setAttribute("aria-labelledby", "tab-" + state.history.kind);
  }

  // ------------------------------------------------------------------
  // Fetching
  // ------------------------------------------------------------------

  function pollOverview() {
    if (state.overviewInFlight) return;
    state.overviewInFlight = true;
    fetch(apiBase + "overview", { cache: "no-store", headers: apiHeaders() })
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (body) {
          if (!res.ok || !body || body.error || !Array.isArray(body.projects)) {
            throw new Error((body && body.error) || "HTTP " + res.status);
          }
          return body;
        });
      })
      .then(function (body) {
        var wasDisconnected = state.overview.disconnected;
        state.projects = body.projects;
        if (state.selectedId == null) {
          var remembered = state.projects.find(function (p) {
            return (document.cookie || "").split(/;\s*/).includes(
              "moldarium-hub-workspace=" + encodeURIComponent(projectId(p))
            );
          });
          if (remembered) state.selectedId = projectId(remembered);
        }
        var stillThere = state.projects.some(function (p) {
          return projectId(p) === state.selectedId;
        });
        if (!stillThere) {
          state.selectedId = state.projects.length ? projectId(state.projects[0]) : null;
          resetHistory();
        }
        state.overview = {
          status: "ok", error: null, updatedAt: new Date(), disconnected: false
        };
        renderConnection();
        renderOverview();
        renderHistory();
        if (state.history.reloadPending) {
          state.history.reloadPending = false;
          if (state.selectedId != null) fetchHistory(null, 0);
        }
        if (wasDisconnected) announce("Connection restored; overview updated.");
      })
      .catch(function (err) {
        var message = String((err && err.message) || err);
        if (state.overview.status === "ok" && state.projects.length) {
          // Keep the last successful view on disconnect.
          if (!state.overview.disconnected) {
            announce("Connection lost; showing the last successful overview.");
          }
          state.overview.disconnected = true;
          state.overview.error = message;
        } else {
          state.overview.status = "error";
          state.overview.error = message;
        }
        renderConnection();
        renderOverview();
      })
      .then(function () { state.overviewInFlight = false; });
  }

  function resetHistory() {
    var history = state.history;
    history.seq += 1;             // invalidate any in-flight response
    history.loaded = false;
    history.status = "idle";
    history.error = null;
    history.items = [];
    history.page = 0;
    history.cursors = [null];
    history.nextCursor = null;
    history.lastFetch = { cursor: null, page: 0 };
    history.lastRendered = null;
  }

  function fetchHistory(cursor, page) {
    if (state.selectedId == null) return;
    var history = state.history;
    var seq = ++history.seq;
    history.status = "loading";
    history.error = null;
    history.lastFetch = { cursor: cursor, page: page };
    renderHistory();

    var params = new URLSearchParams({
      project: state.selectedId,
      kind: history.kind,
      limit: String(HISTORY_LIMIT)
    });
    if (history.q) params.set("q", history.q);
    if (cursor) params.set("cursor", cursor);

    fetch(apiBase + "history?" + params.toString(), {
      cache: "no-store", headers: apiHeaders()
    })
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (body) {
          if (!res.ok || !body || body.error || !Array.isArray(body.items)) {
            throw new Error((body && body.error) || "HTTP " + res.status);
          }
          return body;
        });
      })
      .then(function (body) {
        if (seq !== history.seq) return;   // a newer request superseded this one
        history.items = body.items;
        history.nextCursor = body.next_cursor != null ? String(body.next_cursor) : null;
        history.page = page;
        history.cursors = history.cursors.slice(0, page);
        history.cursors[page] = cursor;
        if (history.nextCursor) history.cursors[page + 1] = history.nextCursor;
        history.status = "ok";
        history.loaded = true;
        renderHistory();
        announce("Loaded " + body.items.length + " " + KIND_LABELS[history.kind] +
          ", page " + (page + 1) + ".");
      })
      .catch(function (err) {
        if (seq !== history.seq) return;
        history.status = "error";
        history.error = String((err && err.message) || err);
        renderHistory();
        announce("History failed to load: " + history.error);
      });
  }

  // A pasted #t= fragment (a new server run's token) must take effect
  // without reloading the page: re-read it and retry the overview, then
  // reload any history the user already had on screen.
  function refreshForTokenChange() {
    var previous = apiToken;
    bootstrapToken();
    if (apiToken === previous) return;  // unrelated hash change (#main, ...)
    var reloadHistory = state.history.loaded || state.history.status === "error";
    resetHistory();
    renderHistory();
    if (reloadHistory) state.history.reloadPending = true;
    announce("Access token updated from the URL; refreshing.");
    pollOverview();
  }

  // ------------------------------------------------------------------
  // Events and init
  // ------------------------------------------------------------------

  function selectTab(kind, focus) {
    state.history.kind = kind;
    renderTabs();
    var tab = dom.tabs.filter(function (t) { return t.dataset.kind === kind; })[0];
    if (focus && tab) tab.focus();
    // A tab click is an explicit demand for that history page.
    fetchHistory(null, 0);
  }

  function init() {
    if (embedded) {
      document.title = "Hub · Moldarium";
      document.getElementById("hub-title").textContent = "Moldarium Hub";
      document.getElementById("hub-tagline").textContent = "Read-only view of workspaces";
      document.getElementById("moldarium-hub-nav").hidden = false;
    }
    bootstrapToken();
    dom.connBadge = document.getElementById("conn-badge");
    dom.connDetail = document.getElementById("conn-detail");
    dom.projectSelect = document.getElementById("project-select");
    dom.projectMeta = document.getElementById("project-meta");
    dom.overview = document.getElementById("overview");
    dom.overviewNote = document.getElementById("overview-note");
    dom.historyPanel = document.getElementById("history-panel");
    dom.searchForm = document.getElementById("search-form");
    dom.searchInput = document.getElementById("search-input");
    dom.searchButton = document.getElementById("search-button");
    dom.searchClear = document.getElementById("search-clear");
    dom.pager = document.getElementById("pager");
    dom.pagePrev = document.getElementById("page-prev");
    dom.pageNext = document.getElementById("page-next");
    dom.pagerStatus = document.getElementById("pager-status");
    dom.announcer = document.getElementById("announcer");
    dom.tabs = Array.prototype.slice.call(document.querySelectorAll('#history-tabs [role="tab"]'));

    dom.projectSelect.addEventListener("change", function () {
      state.selectedId = dom.projectSelect.value || null;
      document.cookie = "moldarium-hub-workspace=" + encodeURIComponent(state.selectedId || "") +
        "; Max-Age=31536000; Path=/; SameSite=Strict";
      var wasLoaded = state.history.loaded;
      resetHistory();
      renderOverview();
      if (wasLoaded && state.selectedId != null) {
        fetchHistory(null, 0);
      } else {
        renderHistory();
      }
    });

    dom.tabs.forEach(function (tab) {
      tab.addEventListener("click", function () { selectTab(tab.dataset.kind, false); });
      tab.addEventListener("keydown", function (event) {
        var index = dom.tabs.indexOf(tab);
        var next = null;
        if (event.key === "ArrowRight") next = (index + 1) % dom.tabs.length;
        else if (event.key === "ArrowLeft") next = (index - 1 + dom.tabs.length) % dom.tabs.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = dom.tabs.length - 1;
        if (next != null) {
          event.preventDefault();
          selectTab(dom.tabs[next].dataset.kind, true);
        }
      });
    });

    dom.searchForm.addEventListener("submit", function (event) {
      event.preventDefault();
      state.history.q = dom.searchInput.value.trim();
      fetchHistory(null, 0);
    });
    dom.searchInput.addEventListener("input", function () {
      dom.searchClear.disabled =
        state.selectedId == null || !dom.searchInput.value;
    });
    dom.searchClear.addEventListener("click", function () {
      dom.searchInput.value = "";
      state.history.q = "";
      if (state.history.loaded) fetchHistory(null, 0);
      else renderHistory();
      dom.searchInput.focus();
    });
    dom.pagePrev.addEventListener("click", function () {
      var history = state.history;
      if (history.page > 0) fetchHistory(history.cursors[history.page - 1], history.page - 1);
    });
    dom.pageNext.addEventListener("click", function () {
      var history = state.history;
      if (history.nextCursor) fetchHistory(history.nextCursor, history.page + 1);
    });

    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) pollOverview();
    });
    window.addEventListener("hashchange", refreshForTokenChange);

    // The skip link must not rewrite the URL fragment: it carries the access
    // token (#t=...), and a reload after "#main" would lose it (401 on /api).
    var skip = document.querySelector(".skip-link");
    if (skip) {
      skip.addEventListener("click", function (event) {
        event.preventDefault();
        var main = document.getElementById("main");
        if (main) {
          main.setAttribute("tabindex", "-1");
          main.focus();
        }
      });
    }

    renderTabs();
    renderConnection();
    renderHistory();
    pollOverview();
    setInterval(function () {
      if (!document.hidden) pollOverview();
    }, OVERVIEW_POLL_MS);
    setInterval(function () {
      if (document.hidden) return;
      var nodes = document.querySelectorAll("[data-started-at]");
      if (!nodes.length) return;
      var now = Date.now() / 1000;
      nodes.forEach(function (el) {
        var started = Number(el.getAttribute("data-started-at"));
        if (!started) return;
        var total = Math.max(0, Math.floor(now - started));
        var hVal = Math.floor(total / 3600);
        var mVal = Math.floor((total % 3600) / 60);
        var sVal = total % 60;
        el.textContent = hVal > 0 ? hVal + "h " + mVal + "m" : mVal > 0 ? mVal + "m " + sVal + "s" : sVal + "s";
      });
    }, 1000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
