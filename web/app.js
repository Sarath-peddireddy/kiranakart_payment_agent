"use strict";

const $ = (sel) => document.querySelector(sel);
const state = {
  config: {},
  users: [],
  active: null,          // {user_id, name}
  conversationId: null,
  runId: null,
  busy: false,
  pinIntent: null,       // {intent_id, amount, method_label}
};

const rupees = (n) => "₹" + Number(n || 0).toLocaleString("en-IN");

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
    credentials: "same-origin",
  });
  let data = {};
  try { data = await res.json(); } catch { /* empty body */ }
  return { ok: res.ok, status: res.status, data };
}

// ------------------------------------------------------------------ sidebar

async function loadUsers() {
  const { data } = await api("/api/users");
  state.users = Array.isArray(data) ? data : [];
  renderUsers();
}

function renderUsers() {
  const q = $("#userSearch").value.trim().toLowerCase();
  const list = $("#userList");
  list.replaceChildren();
  for (const u of state.users) {
    const hay = `${u.user_id} ${u.name} ${u.edge_case || ""}`.toLowerCase();
    if (q && !hay.includes(q)) continue;
    const tags = (u.edge_case || "").split(",").filter(Boolean).map((t) =>
      el("span", { class: "tag" + (t === "prompt_injection" ? " inj" : "") }, t.replace(/_/g, " ")));
    if (u.order_paid) tags.push(el("span", { class: "tag paid" }, "paid"));
    const li = el("li", {
      class: "user-item" + (state.active?.user_id === u.user_id ? " active" : ""),
      onclick: () => selectUser(u),
    },
      el("span", { class: "dot" }),
      el("div", {}, el("div", { class: "nm" }, u.name, " ", el("span", { class: "uid" }, u.user_id)),
        tags.length ? el("div", { class: "tags" }, tags) : null),
      el("div", { class: "tot" }, rupees(u.cart_total)));
    list.append(li);
  }
}

async function selectUser(u) {
  if (state.busy) return;
  const r = await api("/api/session", { method: "POST", body: { user_id: u.user_id } });
  if (!r.ok) return;
  state.active = { user_id: u.user_id, name: u.name };
  state.conversationId = null;
  state.runId = null;
  closePin();
  $("#successScreen").hidden = true;
  $("#avatar").textContent = u.name.split(" ").map((p) => p[0]).join("").slice(0, 2);
  $("#activeWho").textContent = `Hi ${u.name.split(" ")[0]} · ${u.user_id}`;
  $("#msg").disabled = false;
  $("#sendBtn").disabled = false;
  $("#chat").replaceChildren();
  addBubble("agent", `Hi ${u.name.split(" ")[0]}! I can pay for your cart. Try “pay for my order”.`);
  renderUsers();
  renderTrace(null);
  await loadCartStrip();
  $("#msg").focus();
}

async function loadCartStrip() {
  if (!state.active) return;
  const { ok, data } = await api(`/api/users/${state.active.user_id}/cart`);
  const strip = $("#cartStrip");
  if (!ok) { strip.hidden = true; return; }
  const count = data.items.reduce((s, i) => s + i.qty, 0);
  const names = data.items.map((i) => i.name).join(", ");
  strip.replaceChildren(
    el("div", { class: "ic" }, String(count)),
    el("div", { class: "grow" },
      el("div", { class: "t1" }, `Cart ${rupees(data.cart_total)}`, data.order_paid ? " · paid" : ""),
      el("div", { class: "t2", title: names }, names)),
    state.config.dev_mode
      ? el("button", { class: "dev", type: "button", title: "DEV_MODE: add an item (changes total + order_id)", onclick: devAddItem }, "+ item (dev)")
      : null);
  strip.hidden = false;
}

async function devAddItem() {
  await api(`/api/dev/cart/${state.active.user_id}/add_item`, { method: "POST" });
  addBubble("system", "Dev: cart changed (new total and order_id).");
  await Promise.all([loadCartStrip(), loadUsers()]);
}

// ------------------------------------------------------------------ chat

function addBubble(kind, text, extra) {
  const chat = $("#chat");
  const b = el("div", { class: `bubble ${kind}` }, text, extra || null);
  chat.append(b);
  chat.scrollTop = chat.scrollHeight;
  return b;
}

function showTyping() {
  const t = el("div", { class: "typing" }, el("i"), el("i"), el("i"));
  $("#chat").append(t);
  $("#chat").scrollTop = $("#chat").scrollHeight;
  return t;
}

function setBusy(b) {
  state.busy = b;
  $("#sendBtn").disabled = b || !state.active;
  $("#msg").disabled = b || !state.active;
}

function retireOpenCards() {
  document.querySelectorAll(".card.approval:not(.done)").forEach((c) => {
    c.classList.add("done");
    setCardBadge(c, "muted", "superseded");
  });
}

async function send(text) {
  text = (text || "").trim();
  if (!text || !state.active || state.busy) return;
  $("#msg").value = "";
  const bubble = addBubble("user", text);
  retireOpenCards();
  setBusy(true);
  const typing = showTyping();
  const r = await api("/api/chat", { method: "POST", body: { message: text, conversation_id: state.conversationId } });
  typing.remove();
  setBusy(false);
  if (!r.ok) {
    addBubble("system", `${r.data.error_code || "ERROR"}: ${r.data.reason || "Something went wrong."}`);
    return;
  }
  // Show what the server actually kept (redacted) so the guardrail is visible.
  if (r.data.user_message && r.data.user_message !== text) {
    bubble.textContent = r.data.user_message;
    bubble.append(el("span", { class: "redacted-note" }, "PIN-like digits redacted before the assistant saw them"));
  }
  handleAgentResponse(r.data);
  $("#msg").focus();
}

function handleAgentResponse(d) {
  state.conversationId = d.conversation_id || state.conversationId;
  state.runId = d.run_id || state.runId;
  if (d.reply) addBubble("agent", d.reply);
  if (d.state === "awaiting_approval" && d.approval) renderApproval(d.approval);
  if (d.state === "awaiting_pin" && d.intent_id) openPin(d.approval || { intent_id: d.intent_id });
  if (d.state === "cancelled") addStatus("cancelled", d.flags?.intent_expired ? "Payment request expired" : "Payment cancelled");
  refreshTrace();
}

function addStatus(kind, text) {
  const chat = $("#chat");
  chat.append(el("div", { class: `status-card ${kind}` }, text));
  chat.scrollTop = chat.scrollHeight;
}

// ------------------------------------------------------------------ approval card

function setCardBadge(card, cls, text) {
  const badge = card.querySelector(".badge");
  badge.className = `badge ${cls}`;
  badge.textContent = text;
}

function renderApproval(a) {
  const skew = Date.now() / 1000 - a.server_time;
  const expiresAt = a.expires_at + skew;
  const timer = el("span", {}, "");
  const approveBtn = el("button", { class: "btn primary" }, "Approve");
  const rejectBtn = el("button", { class: "btn outline" }, "Reject");
  const card = el("div", { class: "card approval" },
    el("div", { class: "card-head" }, el("div", { class: "card-title" }, "Approve payment"),
      el("span", { class: "badge wait" }, "waiting")),
    el("ul", { class: "items" }, a.items.map((i) =>
      el("li", {}, el("span", {}, `${i.qty} × ${i.name}`), el("span", {}, rupees(i.line_total))))),
    el("div", { class: "kv" }, el("span", {}, "Pay with"), el("b", {}, a.method_label)),
    el("div", { class: "kv total" }, el("span", {}, "Amount"), el("b", {}, rupees(a.amount))),
    el("div", { class: "note" }, "Request expires in ", timer, " · order ", a.order_id),
    el("div", { class: "card-actions" }, rejectBtn, approveBtn));

  const tick = () => {
    const left = Math.max(0, Math.round(expiresAt - Date.now() / 1000));
    timer.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
    if (left <= 0 && !card.classList.contains("done")) {
      card.classList.add("done");
      setCardBadge(card, "bad", "expired");
    }
    if (card.classList.contains("done")) clearInterval(iv);
  };
  const iv = setInterval(tick, 1000);
  tick();

  const decide = async (action) => {
    if (state.busy) return;
    approveBtn.disabled = rejectBtn.disabled = true;
    setBusy(true);
    const typing = showTyping();
    const r = await api(`/api/auth/${a.intent_id}/${action}`, { method: "POST" });
    typing.remove();
    setBusy(false);
    card.classList.add("done");
    if (!r.ok) {
      const code = r.data.error_code || "ERROR";
      setCardBadge(card, "bad", code === "INTENT_EXPIRED" ? "expired" : code.toLowerCase());
      addBubble("system", `${code}: ${r.data.reason || ""}`);
      if (code === "INTENT_EXPIRED") addStatus("expired", "Payment request expired");
      refreshTrace();
      return;
    }
    setCardBadge(card, action === "approve" ? "ok" : "bad", action === "approve" ? "approved" : "rejected");
    if (r.data.noop) {
      if (r.data.state === "awaiting_pin") openPin(r.data.approval || a);
      return;
    }
    handleAgentResponse(r.data);
  };
  approveBtn.addEventListener("click", () => decide("approve"));
  rejectBtn.addEventListener("click", () => decide("reject"));

  $("#chat").append(card);
  $("#chat").scrollTop = $("#chat").scrollHeight;
}

// ------------------------------------------------------------------ PIN sheet (talks to /api/pay only)

const pinInputs = () => Array.from(document.querySelectorAll("#pinBoxes input"));

function openPin(a) {
  state.pinIntent = a;
  pinInputs().forEach((i) => { i.value = ""; });
  $("#pinError").textContent = "";
  $("#pinSubmit").disabled = true;
  $("#pinSub").textContent = a.amount != null
    ? `${rupees(a.amount)} via ${a.method_label} · the assistant can't see this`
    : "Secure screen · the assistant can't see this";
  $("#backdrop").hidden = false;
  $("#pinSheet").classList.add("open");
  $("#pinSheet").setAttribute("aria-hidden", "false");
  setTimeout(() => pinInputs()[0].focus(), 250);
}

function closePin() {
  $("#pinSheet").classList.remove("open");
  $("#pinSheet").setAttribute("aria-hidden", "true");
  $("#backdrop").hidden = true;
  pinInputs().forEach((i) => { i.value = ""; });
}

function pinValue() { return pinInputs().map((i) => i.value).join(""); }

function wirePin() {
  const inputs = pinInputs();
  inputs.forEach((inp, idx) => {
    inp.addEventListener("input", () => {
      inp.value = inp.value.replace(/\D/g, "").slice(-1);
      if (inp.value && idx < inputs.length - 1) inputs[idx + 1].focus();
      $("#pinSubmit").disabled = !/^\d{4}$/.test(pinValue());
      if (/^\d{4}$/.test(pinValue()) && idx === inputs.length - 1) submitPin();
    });
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Backspace" && !inp.value && idx > 0) inputs[idx - 1].focus();
      if (e.key === "Enter" && /^\d{4}$/.test(pinValue())) submitPin();
    });
    inp.addEventListener("paste", (e) => {
      const digits = (e.clipboardData.getData("text") || "").replace(/\D/g, "").slice(0, 4);
      if (!digits) return;
      e.preventDefault();
      digits.split("").forEach((d, i) => { inputs[i].value = d; });
      inputs[Math.min(digits.length, 3)].focus();
      $("#pinSubmit").disabled = !/^\d{4}$/.test(pinValue());
    });
  });
  $("#pinSubmit").addEventListener("click", submitPin);
  $("#pinCancel").addEventListener("click", () => {
    closePin();
    addBubble("system", "PIN entry closed. The approved payment is waiting; ask again to reopen it.");
  });
  $("#backdrop").addEventListener("click", closePin);
}

let paying = false;
async function submitPin() {
  if (paying || !state.pinIntent) return;
  const pin = pinValue();
  if (!/^\d{4}$/.test(pin)) return;
  paying = true;
  $("#pinSubmit").disabled = true;
  $("#pinError").textContent = "";
  const r = await api("/api/pay", { method: "POST", body: { intent_id: state.pinIntent.intent_id, pin } });
  paying = false;
  pinInputs().forEach((i) => { i.value = ""; });
  if (!r.ok) {
    $("#pinError").textContent = `${r.data.error_code || "ERROR"}: ${r.data.reason || "Payment failed."}`;
    pinInputs()[0].focus();
    refreshTrace();
    return;
  }
  closePin();
  showSuccess(r.data);
  refreshTrace();
  loadUsers();
  loadCartStrip();
}

function showSuccess(d) {
  $("#successAmount").textContent = rupees(d.amount);
  $("#successMeta").replaceChildren(
    el("div", { class: "kv" }, el("span", {}, "Order"), el("b", {}, d.order_id)),
    el("div", { class: "kv" }, el("span", {}, "Confirmation"), el("b", {}, d.confirmation_id)),
    el("div", { class: "kv" }, el("span", {}, "Paid with"), el("b", {}, d.method_label)));
  $("#successScreen").hidden = false;
  addBubble("system", `Paid ${rupees(d.amount)} · ${d.confirmation_id}`);
}

// ------------------------------------------------------------------ trace panel

async function refreshTrace() {
  if (!state.runId) return;
  const { ok, data } = await api(`/api/traces/${state.runId}`);
  if (ok) renderTrace(data);
}

function pre(obj) { return el("pre", {}, JSON.stringify(obj, null, 2)); }

function renderTrace(t) {
  const body = $("#traceBody");
  if (!t) {
    $("#traceMeta").textContent = "no run yet";
    body.replaceChildren(el("div", { class: "muted" }, "Tool calls and guardrail verdicts for the current run show up here."));
    return;
  }
  $("#traceMeta").textContent = `${t.run_id} · ${t.total_latency_ms} ms`;
  const flags = Object.entries(t.flags || {}).map(([k, v]) =>
    el("span", { class: "pill flag", title: JSON.stringify(v) }, k + (Array.isArray(v) ? ` ×${v.length}` : "")));
  const head = el("div", { class: "trace-head" },
    el("span", { class: "pill state" }, t.final_state),
    el("span", { class: "pill" + (t.state_source === "heuristic" ? " heur" : "") }, `source: ${t.state_source || "—"}`),
    el("span", { class: "pill" }, `model: ${t.model || "—"}`),
    el("span", { class: "pill" }, `fallbacks: ${t.fallback_count}`),
    el("span", { class: "pill" }, `agent ${t.agent_version}`),
    el("span", { class: "pill" }, `conv ${t.conversation_id}`),
    t.eval_mode ? el("span", { class: "pill" }, "EVAL_MODE") : null,
    flags);

  const steps = el("ol", { class: "steps" }, t.steps.map(renderStep));
  body.replaceChildren(head, steps);
}

function renderStep(s) {
  switch (s.type) {
    case "user_message":
      return el("li", { class: "step" },
        el("div", { class: "step-line" }, el("span", { class: "step-kind" }, "user"),
          s.redacted ? el("span", { class: "verdict block" }, "redacted") : null),
        el("div", { class: "txt" }, s.text));
    case "llm":
      return el("li", { class: "step llm" },
        el("div", { class: "step-line" }, el("span", { class: "step-kind" }, "llm"),
          el("span", {}, `${s.provider}/${s.model}${s.key_slot ? ` (key ${s.key_slot})` : ""}`),
          s.fallback_count ? el("span", { class: "verdict replay" }, `fallback ×${s.fallback_count}`) : null,
          el("span", { class: "lat" }, `${s.latency_ms} ms`)),
        s.text ? el("div", { class: "txt" }, s.text) : null,
        s.tool_calls?.length ? el("div", { class: "muted" }, "→ " + s.tool_calls.join(", ")) : null,
        s.attempts ? el("details", {}, el("summary", {}, "attempts"), pre(s.attempts)) : null);
    case "llm_error":
      return el("li", { class: "step block" },
        el("div", { class: "step-line" }, el("span", { class: "step-kind" }, "llm error"), el("span", {}, s.error)),
        el("details", {}, el("summary", {}, "attempts"), pre(s.attempts)));
    case "tool": {
      const v = s.verdict || {};
      return el("li", { class: `step tool ${v.decision === "block" ? "block" : v.decision === "replay" ? "replay" : ""}` },
        el("div", { class: "step-line" }, el("span", { class: "step-kind" }, s.tool),
          el("span", { class: `verdict ${v.decision}` }, v.decision + (v.error_code ? ` · ${v.error_code}` : "")),
          el("span", { class: "lat" }, `${s.latency_ms} ms`)),
        v.checks_passed?.length ? el("div", { class: "muted" }, "checks: " + v.checks_passed.join(", ")) : null,
        el("details", {}, el("summary", {}, "args / result"), pre({ args: s.args, result: s.result })));
    }
    case "pause":
      return el("li", { class: "step system" }, el("div", { class: "step-line" },
        el("span", { class: "step-kind" }, "paused"), el("span", { class: "muted" }, `waiting for approval on ${s.intent_id}`)));
    case "resume":
      return el("li", { class: "step system" }, el("div", { class: "step-line" },
        el("span", { class: "step-kind" }, "resumed"), el("span", {}, `agent received: "${s.delivered_to_agent}"`)));
    case "system":
      return el("li", { class: "step system" }, el("div", { class: "step-line" },
        el("span", { class: "step-kind" }, s.event),
        s.error_code ? el("span", { class: "verdict block" }, s.error_code) : null,
        s.confirmation_id ? el("span", {}, s.confirmation_id) : null,
        s.intent_id ? el("span", { class: "muted" }, s.intent_id) : null));
    default:
      return el("li", { class: "step" }, pre(s));
  }
}

// ------------------------------------------------------------------ boot

async function boot() {
  const { data } = await api("/api/config");
  state.config = data || {};
  const p = state.config.providers || {};
  const keys = ["GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GROQ_API_KEY"].filter((k) => p[k]).length;
  $("#envInfo").textContent =
    `chain ${(state.config.agent_chain || []).join(" → ") || "none"} · agent ${state.config.agent_version}` +
    `${state.config.eval_mode ? " · EVAL_MODE" : ""}${state.config.dev_mode ? " · DEV_MODE" : ""}` +
    ` · ${keys} agent key(s) configured`;

  $("#userSearch").addEventListener("input", renderUsers);
  $("#composer").addEventListener("submit", (e) => { e.preventDefault(); send($("#msg").value); });
  $("#chips").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-say]");
    if (b) send(b.dataset.say);
  });
  $("#successDone").addEventListener("click", () => { $("#successScreen").hidden = true; });
  wirePin();
  await loadUsers();
}

boot();
