// Private development chat client. Author: Claude.
// Last revised by: Codex.
"use strict";

const $ = (id) => document.getElementById(id);
const PENDING = "ralf-dev-pending";
let current = null;
let busy = false;
let waitingForReply = false;
let submitting = false;

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json" },
  });
  if (res.status === 401) {
    showLogin();
    throw new Error("Sign in required");
  }
  return res;
}

function showLogin() {
  resetBriefs();
  if (typeof resetPortfolio === "function") resetPortfolio();
  $("chat").hidden = true;
  $("briefs").hidden = true;
  $("portfolio").hidden = true;
  $("views").hidden = true;
  $("login").hidden = false;
}

function status(text) {
  $("status").textContent = text;
}

function bubble(role, text, state) {
  const item = document.createElement("li");
  item.className = role;
  const body = document.createElement("span");
  body.textContent = text;
  item.append(body);
  if (role === "assistant") setState(item, state);
  $("log").append(item);
  item.scrollIntoView({ block: "end" });
  return item;
}

function setState(item, state) {
  item.classList.toggle("streaming", state === "streaming");
  item.querySelector(".note")?.remove();
  if (state === "interrupted") {
    const note = document.createElement("span");
    note.className = "note";
    note.textContent = "Reply interrupted. Partial text shown; the model was not re-run.";
    item.append(note);
  }
}

async function loadConversations() {
  const { conversations } = await (await api("/api/conversations")).json();
  const list = $("conversations");
  list.replaceChildren();
  for (const conversation of conversations) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = (conversation.title || "New conversation").slice(0, 60);
    button.setAttribute("aria-current", String(conversation.id === current));
    button.addEventListener("click", () => open(conversation.id));
    item.append(button);
    list.append(item);
  }
}

let pollTimer = null;
let openSeq = 0;
let shown = null;

async function open(id) {
  // Only the latest open() may render, so the transcript always matches `current`.
  const seq = ++openSeq;
  current = id;
  location.hash = id;
  clearTimeout(pollTimer);
  waitingForReply = true;
  $("send").disabled = true;
  if (shown !== id) {
    $("log").replaceChildren();
    shown = id;
  }
  const res = await api(`/api/conversations/${encodeURIComponent(id)}`);
  if (seq !== openSeq) return;
  if (!res.ok) {
    status("Conversation not found.");
    return;
  }
  const { turns } = await res.json();
  if (seq !== openSeq) return;
  $("log").replaceChildren();
  for (const turn of turns) {
    bubble("user", turn.message);
    bubble("assistant", turn.reply, turn.status);
  }
  // A reply still running on the server (for example after a refresh) is polled until it settles.
  waitingForReply = turns.some((turn) => turn.status === "streaming");
  $("send").disabled = busy || waitingForReply;
  if (!busy && waitingForReply) {
    status("Reply in progress on the server…");
    pollTimer = setTimeout(() => current === id && open(id), 1000);
  } else if (!busy) {
    status("");
  }
  await loadConversations();
}

async function submit(pending) {
  busy = true;
  $("send").disabled = true;
  bubble("user", pending.message);
  const reply = bubble("assistant", "", "streaming");
  const text = reply.querySelector("span");
  let finished = false;
  try {
    const res = await api(`/api/conversations/${encodeURIComponent(pending.conversation)}/messages`, {
      method: "POST",
      body: JSON.stringify({ message_id: pending.message_id, message: pending.message }),
    });
    if (res.status === 409 && (await res.json()).error === "turn_in_progress") {
      $("message").value = pending.message;
      finished = true;
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    if (res.headers.get("Content-Type").startsWith("application/json")) {
      status("This message was already sent; showing the stored reply.");
      finished = true;
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let end;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const event = /^event: (.*)$/m.exec(block)?.[1];
        const data = /^data: (.*)$/m.exec(block)?.[1];
        if (!event || data === undefined) continue;
        const payload = JSON.parse(data);
        if (event === "delta") {
          text.textContent += payload.text;
          reply.scrollIntoView({ block: "end" });
        } else if (event === "done") {
          text.textContent = payload.reply;
          setState(reply, payload.status);
          finished = true;
        }
      }
    }
    status(finished ? "" : "Connection lost; restoring from server history.");
  } catch (error) {
    status(`Send problem (${error.message}); restoring from server history.`);
  } finally {
    if (finished) localStorage.removeItem(PENDING);
    busy = false;
    $("send").disabled = waitingForReply;
    if (current === pending.conversation) await open(current);
  }
}

async function newConversation() {
  const { id } = await (await api("/api/conversations", { method: "POST", body: "{}" })).json();
  await open(id);
  return id;
}

$("new").addEventListener("click", () => newConversation());

$("message").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing || event.shiftKey ||
      event.ctrlKey || event.altKey || event.metaKey) return;
  event.preventDefault();
  if (!event.repeat) $("composer").requestSubmit();
});

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = $("message").value;
  if (submitting || busy || waitingForReply || !message.trim()) return;
  submitting = true;
  try {
    const conversation = current || (await newConversation());
    const pending = { conversation, message_id: crypto.randomUUID(), message };
    // Saved before sending so a refresh can resubmit the same ID without a second model call.
    localStorage.setItem(PENDING, JSON.stringify(pending));
    $("message").value = "";
    await submit(pending);
  } finally {
    submitting = false;
  }
});

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const res = await fetch("/api/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username: $("username").value, password: $("password").value }),
  });
  $("password").value = "";
  if (!res.ok) {
    $("login-error").textContent = "Sign-in failed.";
    return;
  }
  $("login-error").textContent = "";
  await start();
});

$("logout").addEventListener("click", () => briefAction(async () => {
  if (!confirmBriefNavigation()) return;
  try {
    const res = await fetch("/api/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (!res.ok && res.status !== 401) throw new Error(`HTTP ${res.status}`);
  } catch (error) {
    status(`Sign-out failed (${error.message}). Try again.`);
    return;
  }
  clearTimeout(pollTimer);
  openSeq++;
  current = null;
  shown = null;
  $("log").replaceChildren();
  $("conversations").replaceChildren();
  $("message").value = "";
  localStorage.removeItem(PENDING);
  location.hash = "";
  showLogin();
}));

async function start() {
  let config = null;
  try {
    const cfgRes = await fetch("/api/config", { credentials: "same-origin" });
    if (cfgRes.ok) config = await cfgRes.json();
  } catch {
    config = null;
  }
  if (config && config.mode === "portfolio_only") {
    document.title = "Ralf · Master Portfolio Dashboard";
    const sub = $("header-subtitle");
    if (sub) sub.textContent = "Master Portfolio Dashboard (read-only)";
    if ($("show-chat")) $("show-chat").hidden = true;
    if ($("show-briefs")) $("show-briefs").hidden = true;
    if ($("logout") && !config.auth_required) $("logout").hidden = true;
    $("chat").hidden = true;
    $("briefs").hidden = true;
    if (config.auth_required) {
      try {
        await api("/api/portfolio");
      } catch {
        return;
      }
    }
    $("login").hidden = true;
    $("views").hidden = false;
    $("portfolio").hidden = false;
    if (typeof loadPortfolio === "function") await loadPortfolio();
    if (typeof loadPortfolioExceptions === "function") {
      await loadPortfolioExceptions({ forceOpen: true });
    }
    return;
  }
  try {
    await loadConversations();
  } catch {
    return;
  }
  $("login").hidden = true;
  $("views").hidden = false;
  $("chat").hidden = false;
  const pending = JSON.parse(localStorage.getItem(PENDING) || "null");
  const id = pending?.conversation || location.hash.slice(1);
  if (id) await open(id);
  if (pending) await submit(pending);
}

window.addEventListener("DOMContentLoaded", start);
