/*
 * AgentSync hub: agent prompts (TASK-044, D32).
 *
 * Polls /api/prompts and shows each pending permission prompt or question
 * of a delegated Claude agent, with Allow / Deny / "ask in console" and, for
 * questions, every option. Answers are POSTed to /api/prompts/answer. All
 * agent-authored text reaches the DOM through textContent only.
 */
"use strict";

(function () {
  if (window.location.pathname === "/hub/") return;
  var POLL_MS = 1500;
  var TOKEN_HEADER = "X-AgentSync-Token";
  var baseTitle = document.title;
  var panel = document.getElementById("prompts-panel");
  var list = document.getElementById("prompts-list");
  var note = document.getElementById("prompts-note");
  if (!panel || !list) return;

  var cards = {};      // request id -> {el, sig}
  var busy = {};       // request id -> true while its answer is in flight
  var inFlight = false;

  function token() {
    var hash = window.location.hash || "";
    if (hash.charAt(0) === "#") hash = hash.slice(1);
    return new URLSearchParams(hash).get("t");
  }

  function headers(json) {
    var h = { Accept: "application/json" };
    var t = token();
    if (t) h[TOKEN_HEADER] = t;
    if (json) h["Content-Type"] = "application/json";
    return h;
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function button(label, cls, onClick) {
    var b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }

  function send(id, body, card) {
    if (busy[id]) return;
    busy[id] = true;
    card.classList.add("prompt--busy");
    body.id = id;
    fetch("/api/prompts/answer", {
      method: "POST", headers: headers(true), body: JSON.stringify(body)
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (doc) {
        if (!res.ok) throw new Error(doc.error || "HTTP " + res.status);
      });
    }).then(function () {
      removeCard(id);
    }).catch(function (err) {
      busy[id] = false;
      card.classList.remove("prompt--busy");
      var msg = card.querySelector(".prompt-error");
      if (msg) msg.textContent = "Not sent: " + err.message;
      poll();
    });
  }

  function removeCard(id) {
    var c = cards[id];
    if (c && c.el.parentNode) c.el.parentNode.removeChild(c.el);
    delete cards[id];
    delete busy[id];
    render();
  }

  function questionBlock(q, qi) {
    var set = el("fieldset", "prompt-q");
    var legend = el("legend", null, (q.header ? q.header + ": " : "") + q.question);
    set.appendChild(legend);
    var type = q.multi_select ? "checkbox" : "radio";
    (q.options || []).forEach(function (opt, oi) {
      var label = el("label", "prompt-opt");
      var input = document.createElement("input");
      input.type = type;
      input.name = "q" + qi;
      input.value = opt.label;
      input.dataset.q = q.question;
      label.appendChild(input);
      var text = el("span", "prompt-opt-text");
      text.appendChild(el("strong", null, opt.label));
      if (opt.description) text.appendChild(el("span", "prompt-opt-desc", opt.description));
      label.appendChild(text);
      set.appendChild(label);
    });
    var other = el("label", "prompt-opt prompt-other");
    var oin = document.createElement("input");
    oin.type = "text";
    oin.placeholder = "Other (type your own answer)";
    oin.className = "prompt-other-input";
    oin.dataset.q = q.question;
    other.appendChild(oin);
    set.appendChild(other);
    return set;
  }

  function collectAnswers(card, item) {
    var answers = {};
    for (var i = 0; i < item.questions.length; i++) {
      var q = item.questions[i];
      var picked = [];
      card.querySelectorAll("input[data-q]").forEach(function (input) {
        if (input.dataset.q !== q.question) return;
        if ((input.type === "radio" || input.type === "checkbox") && input.checked) {
          picked.push(input.value);
        } else if (input.type === "text" && input.value.trim()) {
          picked.push(input.value.trim());
        }
      });
      if (!picked.length) return { missing: q.question };
      // A typed "other" replaces a single-choice pick.
      answers[q.question] = q.multi_select ? picked : picked[picked.length - 1];
    }
    return { answers: answers };
  }

  function buildCard(item) {
    var card = el("details", "card prompt");
    card.open = true;
    card.dataset.id = item.id;
    var sum = el("summary", "prompt-summary");
    sum.appendChild(el("span", "badge " + (item.kind === "question" ? "badge--accent" : "badge--warn"),
      item.kind === "question" ? "Question" : "Permission"));
    sum.appendChild(el("span", "prompt-tool", item.tool));
    var who = [item.route, item.task].filter(Boolean).join(" - ") || "delegated agent";
    sum.appendChild(el("span", "prompt-who", who));
    card.appendChild(sum);

    var body = el("div", "prompt-body");
    body.appendChild(el("p", "prompt-meta",
      "Delegation " + (item.delegation || "?") + " in " + item.project_root));
    var pre = el("pre", "prompt-input", item.input || "");
    pre.tabIndex = 0;
    body.appendChild(pre);

    var actions = el("div", "prompt-actions");
    var err = el("p", "prompt-error");
    err.setAttribute("role", "alert");

    if (item.kind === "question") {
      (item.questions || []).forEach(function (q, qi) {
        body.appendChild(questionBlock(q, qi));
      });
      actions.appendChild(button("Send answers", "prompt-allow", function () {
        var res = collectAnswers(card, item);
        if (res.missing) { err.textContent = "Answer: " + res.missing; return; }
        send(item.id, { behavior: "allow", answers: res.answers }, card);
      }));
    } else {
      actions.appendChild(button("Allow", "prompt-allow", function () {
        send(item.id, { behavior: "allow" }, card);
      }));
    }
    var reason = document.createElement("input");
    reason.type = "text";
    reason.placeholder = "Reason for Claude (optional)";
    reason.className = "prompt-reason";
    reason.setAttribute("aria-label", "Reason for denying");
    actions.appendChild(button("Deny", "prompt-deny", function () {
      send(item.id, { behavior: "deny", message: reason.value }, card);
    }));
    actions.appendChild(reason);
    actions.appendChild(button("Ask in console", "prompt-console", function () {
      send(item.id, { behavior: "console" }, card);
    }));
    body.appendChild(actions);
    body.appendChild(err);
    card.appendChild(body);
    return card;
  }

  function render() {
    var n = Object.keys(cards).length;
    panel.hidden = n === 0;
    document.title = n ? "(" + n + ") " + baseTitle : baseTitle;
    if (note) note.textContent = n === 1 ? "1 agent is waiting for you." : n + " agents are waiting for you.";
  }

  function sync(items) {
    var seen = {};
    items.forEach(function (item) {
      seen[item.id] = true;
      if (cards[item.id]) return; // keep typed text and the open state
      var card = buildCard(item);
      cards[item.id] = { el: card };
      list.appendChild(card);
      var live = document.getElementById("announcer");
      if (live) live.textContent = "An agent is waiting for you: " + item.tool;
    });
    Object.keys(cards).forEach(function (id) {
      if (!seen[id] && !busy[id]) removeCard(id);
    });
    render();
  }

  function poll() {
    if (inFlight) return;
    inFlight = true;
    fetch("/api/prompts", { cache: "no-store", headers: headers(false) })
      .then(function (res) {
        return res.json().then(function (doc) {
          if (!res.ok || !Array.isArray(doc.items)) throw new Error("HTTP " + res.status);
          return doc.items;
        });
      })
      .then(sync)
      .catch(function () { /* the overview poll reports connection problems */ })
      .then(function () { inFlight = false; });
  }

  poll();
  window.setInterval(poll, POLL_MS);
})();
