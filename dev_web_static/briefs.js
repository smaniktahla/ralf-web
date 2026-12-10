// Cockpit brief intake, editing and explicit ATQ admission. Author: Claude.
// Loaded after app.js and reuses its `$` and `api` helpers.
"use strict";

let brief = null; // The brief in the editor, exactly as last returned by the server.
let briefBusy = false;
let briefSession = new AbortController();

function briefResult(text, kind = "") {
  $("brief-result").textContent = text;
  $("brief-result").dataset.kind = kind;
}

function when(seconds) {
  return new Date(seconds * 1000).toLocaleString();
}

function briefHasEdits() {
  return brief !== null && $("brief-content").value !== brief.content;
}

function confirmBriefNavigation() {
  return !briefHasEdits() || confirm("Discard unsaved edits to this brief?");
}

window.addEventListener("beforeunload", event => {
  if (!briefHasEdits()) return;
  event.preventDefault();
  event.returnValue = "";
});

function resetBriefs() {
  briefSession.abort();
  briefSession = new AbortController();
  brief = null;
  $("brief-editor").hidden = true;
  $("brief-content").value = "";
  $("brief-meta").textContent = "";
  $("brief-history").replaceChildren();
  $("brief-list").replaceChildren();
  $("brief-new").reset();
  $("brief-spec").hidden = true;
  $("brief-paste").hidden = false;
  briefResult("");
}

function showView(name) {
  $("chat").hidden = name !== "chat";
  $("briefs").hidden = name !== "briefs";
  $("portfolio").hidden = name !== "portfolio";
  if (name === "briefs") briefAction(loadBriefs);
  if (name === "portfolio" && typeof loadPortfolio === "function") loadPortfolio();
}

async function briefApi(path, options) {
  const signal = briefSession.signal;
  const res = await api(path, { ...options, signal });
  const data = await res.json();
  signal.throwIfAborted();
  return { res, data };
}

async function loadBriefs() {
  const { res, data: { briefs } } = await briefApi("/api/briefs");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const list = $("brief-list");
  list.replaceChildren();
  for (const item of briefs) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `${item.title.slice(0, 50)} (v${item.version})`;
    button.setAttribute("aria-current", String(item.id === brief?.id));
    button.addEventListener("click", () => openBrief(item.id));
    li.append(button);
    list.append(li);
  }
}

function renderBrief(data) {
  brief = data;
  $("brief-editor").hidden = false;
  $("brief-content").value = data.content;
  const origin = data.source === "spec"
    ? `pinned spec ${data.spec_ref} (version ${data.spec_version})`
    : "pasted text";
  $("brief-meta").textContent =
    `From ${origin}, by ${data.author} at ${when(data.created)}. ` +
    `Version ${data.version}, last edited by ${data.last_editor} at ${when(data.updated)}.`;
  const history = $("brief-history");
  history.replaceChildren();
  for (const admission of data.admissions) {
    const li = document.createElement("li");
    li.textContent = `Admitted v${admission.version} as ATQ task ${admission.task_id} at ${when(admission.admitted)}`;
    history.append(li);
  }
  for (const version of data.history) {
    const li = document.createElement("li");
    li.textContent = `v${version.version} saved by ${version.editor} at ${when(version.saved)}`;
    history.append(li);
  }
}

function openBrief(id) {
  return briefAction(async () => {
    if (!confirmBriefNavigation()) return;
    const { res, data } = await briefApi(`/api/briefs/${encodeURIComponent(id)}`);
    if (!res.ok) return briefResult("Brief not found.", "error");
    renderBrief(data);
    briefResult("");
    await loadBriefs();
  });
}

async function briefAction(work) {
  if (briefBusy) return;
  briefBusy = true;
  const signal = briefSession.signal;
  $("brief-busy").textContent = "Busy…";
  // Freeze every input the response may overwrite, so nothing typed mid-request is lost.
  const buttons = ["brief-save", "brief-admit", "logout"];
  const fields = ["brief-content", "brief-paste", "brief-spec"];
  for (const id of buttons) $(id).disabled = true;
  for (const id of fields) $(id).readOnly = true;
  try {
    await work();
  } catch (error) {
    if (!signal.aborted) briefResult(`Request did not complete (${error.message}). Reload the brief before retrying.`, "error");
  } finally {
    briefBusy = false;
    $("brief-busy").textContent = "";
    for (const id of buttons) $(id).disabled = false;
    for (const id of fields) $(id).readOnly = false;
  }
}

for (const radio of document.querySelectorAll('input[name="brief-source"]')) {
  radio.addEventListener("change", () => {
    const spec = radio.value === "spec" && radio.checked;
    $("brief-spec").hidden = !spec;
    $("brief-paste").hidden = spec;
  });
}

$("show-chat").addEventListener("click", () => showView("chat"));
$("show-briefs").addEventListener("click", () => showView("briefs"));

$("brief-new").addEventListener("submit", (event) => {
  event.preventDefault();
  briefAction(async () => {
    if (!confirmBriefNavigation()) return;
    const source = document.querySelector('input[name="brief-source"]:checked').value;
    const body = source === "spec"
      ? { source, spec_ref: $("brief-spec").value.trim() }
      : { source, content: $("brief-paste").value };
    const { res, data } = await briefApi("/api/briefs", { method: "POST", body: JSON.stringify(body) });
    if (!res.ok) return briefResult(`Brief not created: ${data.detail || `HTTP ${res.status}`}`, "error");
    $("brief-paste").value = "";
    $("brief-spec").value = "";
    renderBrief(data);
    briefResult("Brief created as version 1. It is not admitted until you choose Admit to ATQ.");
    await loadBriefs();
  });
});

$("brief-save").addEventListener("click", () => briefAction(async () => {
  const { res, data } = await briefApi(`/api/briefs/${encodeURIComponent(brief.id)}/versions`, {
    method: "POST",
    body: JSON.stringify({ base_version: brief.version, content: $("brief-content").value }),
  });
  if (res.status === 409) {
    return briefResult(`Not saved: this brief is now at version ${data.current_version}. ` +
                       "Copy your edits, reload the brief, and save again.", "error");
  }
  if (!res.ok) return briefResult(`Not saved: ${data.detail || `HTTP ${res.status}`}`, "error");
  const changed = data.version !== brief.version;
  renderBrief(data);
  briefResult(changed ? `Saved as version ${data.version}.` : "No changes to save.");
  await loadBriefs();
}));

$("brief-admit").addEventListener("click", () => briefAction(async () => {
  if (briefHasEdits()) {
    return briefResult("Save your edits first; admission sends the saved version only.", "error");
  }
  if (!confirm(`Admit version ${brief.version} of this brief to ATQ?`)) return;
  const { res, data } = await briefApi(`/api/briefs/${encodeURIComponent(brief.id)}/admissions`, {
    method: "POST",
    body: JSON.stringify({ version: brief.version }),
  });
  const origin = data.brief_id === brief.id && data.brief_version === brief.version
    ? ""
    : ` From brief ${data.brief_id}, version ${data.brief_version}.`;
  if (res.status === 201) {
    briefResult(`Admitted to ATQ as task ${data.task_id}.${origin}`);
  } else if (res.status === 200) {
    briefResult(`Already admitted within the dedup window; existing ATQ task ${data.task_id}.${origin}`);
  } else if (data.error === "admission_in_progress") {
    return briefResult("Not admitted yet: this brief is already being admitted. Retry shortly.", "error");
  } else if (res.status === 409) {
    return briefResult(`Not admitted: the brief is now at version ${data.current_version}. Reload it first.`, "error");
  } else if (res.status === 503) {
    return briefResult("Not admitted: ATQ admission is not configured on this backend.", "error");
  } else if (res.status === 502) {
    return briefResult(`Not admitted: ATQ admission failed (${data.detail}). Retrying is safe; it reuses the same request key.`, "error");
  } else {
    return briefResult(`Not admitted: ${data.detail || `HTTP ${res.status}`}`, "error");
  }
  const refreshed = await briefApi(`/api/briefs/${encodeURIComponent(brief.id)}`);
  if (refreshed.res.ok) renderBrief(refreshed.data);
}));
