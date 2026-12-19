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
  clearShot();
  resetBriefs();
  $("chat").hidden = true;
  $("briefs").hidden = true;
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
  if (current !== id) clearShot();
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
      $("message").textContent = pending.message;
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

let shotRevision = 0;
const editor = $("message");
function clearShot() {
  shotRevision++;
  $("preview").replaceChildren();
  refreshPreview();
  $("preview").hidden = true;
  $("image-file").value = "";
}

function refreshPreview() {
  $("preview").hidden = !$("preview").childElementCount;
  $("task-help").textContent = $("preview").hidden
    ? "Shift+Enter for a new line" : "Only image descriptions are saved";
}

async function pasteImage(file) {
  const item = document.createElement("div");
  item.className = "shot";
  item.textContent = "Loading…";
  $("preview").append(item);
  refreshPreview();
  try {
    const bitmap = await createImageBitmap(file);
    if (!item.isConnected) { bitmap.close(); return; }
    const canvas = document.createElement("canvas");
    canvas.setAttribute("aria-label", file.name || "Pasted screenshot");
    const scale = Math.min(1, 2400 / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "white";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.setAttribute("aria-label", "Remove screenshot");
    remove.onclick = () => {
      shotRevision++;
      item.remove();
      refreshPreview();
      status("");
      editor.focus();
    };
    item.replaceChildren(canvas, remove);
  } catch {
    item.remove();
    refreshPreview();
    status("Unable to read that screenshot. Try pasting a PNG or JPEG.");
  }
}

function insertImages(files) {
  if (submitting) return;
  for (const file of files) pasteImage(file);
  editor.focus();
}

$("composer").onclick = e => {
  if (!e.target.closest("button, input, #message")) editor.focus();
};
$("attach").onclick = () => $("image-file").click();
$("image-file").onchange = e => {
  insertImages(Array.from(e.target.files));
  e.target.value = "";
};
editor.addEventListener("input", () => {
  if (!editor.textContent) editor.replaceChildren();
});
$("composer").addEventListener("paste", event => {
  const data = event.clipboardData;
  if (!data) return;
  const files = Array.from(data.files).filter(f => f.type.startsWith("image/"));
  if (!files.length) {
    for (const item of data.items) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    }
  }
  if (files.length) {
    event.preventDefault();
    insertImages(files);
  }
});

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  let message = editor.innerText;
  const shots = Array.from($("preview").querySelectorAll("canvas"));
  if (shots.length !== $("preview").childElementCount) return;
  const attached = shots.length > 0;
  if (submitting || busy || waitingForReply || (!message.trim() && !attached)) return;
  submitting = true;
  const revision = shotRevision;
  $("send").disabled = true;
  editor.contentEditable = "false";
  $("attach").disabled = true;
  try {
    if (attached) {
      const descriptions = [];
      for (const [index, canvas] of shots.entries()) {
        status("Reading screenshot " + (index + 1) + " of " + shots.length + "…");
        const jpeg = canvas.toDataURL("image/jpeg", 0.9).split(",")[1];
        const res = await api("/api/screenshot", {method: "POST", body: JSON.stringify({jpeg})});
        if (!res.ok) throw Error("Screenshot could not be read. Try a smaller crop.");
        const {description} = await res.json();
        if (revision !== shotRevision) return;
        descriptions.push(description);
      }
      message += "\n\n[Screenshot evidence]\n" + descriptions.join("\n\n---\n\n");
    }
    if (new TextEncoder().encode(JSON.stringify({message})).length > 65000)
      throw Error("Message too long. Shorten the text or crop the image.");
    const conversation = current || (await newConversation());
    const pending = { conversation, message_id: crypto.randomUUID(), message };
    localStorage.setItem(PENDING, JSON.stringify(pending));
    clearShot();
    $("message").textContent = "";
    status("");
    await submit(pending);
  } catch (error) {
    status(error.message);
  } finally {
    submitting = false;
    $("send").disabled = busy || waitingForReply;
    editor.contentEditable = "plaintext-only";
    $("attach").disabled = false;
    if (!$("chat").hidden && revision + 1 === shotRevision) editor.focus();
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
  $("message").textContent = "";
  localStorage.removeItem(PENDING);
  location.hash = "";
  showLogin();
}));

async function start() {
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
