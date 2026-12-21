// AEG Governor view + persistent header indicator. Author: Ralf.
// Loaded after briefs.js; reuses app.js `$`/`api` helpers and briefs.js showView.
//
// Directive compliance:
// - Agent sessions by default; 'budget' pseudo-session labeled, not counted.
// - Header indicator labels which session it represents.
// - Effective compaction threshold shown separately from hard model capacity.
// - Freshness classification comes from the server (collector cadence),
//   never from browser polling interval.
// - Utilization values above 100% are preserved, never clamped.
// - Advisory records are labeled as advisory; nothing here executes.
// - The cockpit stays fully functional when AEG is unavailable (503/absent).
"use strict";

const AEG_POLL_MS = 60000;      // browser polling; freshness rules are server-side
let aegTimer = null;
let aegLastState = "unknown";  // ok | unavailable | no-data | error

function aegEsc(text) {
  const span = document.createElement("span");
  span.textContent = String(text ?? "");
  return span;
}

function aegNode(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function aegPct(value) {
  if (value === null || value === undefined) return "UNKNOWN";
  const pct = value * 100;
  // Values above 100% are real (overage) — preserved, not clamped.
  return pct.toFixed(1) + "%";
}

function aegAge(seconds) {
  if (seconds === null || seconds === undefined) return "UNKNOWN";
  if (seconds < 60) return Math.round(seconds) + "s";
  if (seconds < 3600) return Math.round(seconds / 60) + "m";
  return (seconds / 3600).toFixed(1) + "h";
}

function aegWhen(epochSeconds) {
  if (!epochSeconds) return "UNKNOWN";
  return new Date(epochSeconds * 1000).toLocaleString();
}

// ---- header indicator ------------------------------------------------------

function setIndicator(text, kind) {
  const el = $("aeg-indicator");
  if (!el) return;
  el.textContent = text;
  el.dataset.state = kind;
  el.hidden = text === "";
}

function indicatorFromSnapshot(snap) {
  // The header represents the most recently observed AGENT session
  // (budget pseudo-sessions excluded), labeled explicitly.
  const sessions = snap.sessions || {};
  const agent = Object.entries(sessions)
    .filter(([, s]) => s.kind === "session")
    .sort(([, a], [, b]) => (b.newest_observation_at || 0) - (a.newest_observation_at || 0));
  if (!agent.length) {
    setIndicator("AEG: no agent sessions observed", "no-data");
    return;
  }
  const [id, s] = agent[0];
  const fields = s.fields || {};
  const util = fields["context.utilization"];
  const pct = util ? aegPct(util.value) : "UNKNOWN";
  const age = s.freshness_s !== null ? aegAge(s.freshness_s) : "UNKNOWN";
  const cls = s.classification === "active" ? "live" : "historical";
  setIndicator(`AEG: ${cls} · session ${id} · ctx ${pct} · ${age} ago`, cls);
  const el = $("aeg-indicator");
  el.title = `Header represents agent session ${id} (most recent context telemetry). ` +
    `Freshness classified by the collector's cadence, not browser polling.`;
}

async function refreshAegIndicator() {
  try {
    const res = await api("/api/aeg/snapshot");
    if (res.status === 401) { setIndicator("", ""); return; }
    if (res.status === 503) {
      aegLastState = "unavailable";
      setIndicator("AEG: unavailable", "unavailable");
      return;
    }
    if (!res.ok) {
      aegLastState = "error";
      setIndicator(`AEG: HTTP ${res.status}`, "error");
      return;
    }
    aegLastState = "ok";
    indicatorFromSnapshot(await res.json());
  } catch {
    aegLastState = "error";
    setIndicator("AEG: unreachable", "error");
  }
}

// ---- Governor view ---------------------------------------------------------

function governorUnavailable(message) {
  const body = $("governor-body");
  body.replaceChildren();
  const panel = aegNode("div", "aeg-panel");
  panel.append(aegNode("h3", "", "AEG status unavailable"));
  panel.append(aegNode("p", "aeg-muted", message +
    " The rest of the cockpit is unaffected; AEG data will appear when the collector is reachable again."));
  body.append(panel);
}

function renderSessions(snap) {
  const wrap = aegNode("div");
  const sessions = Object.entries(snap.sessions || {});
  if (!sessions.length) {
    wrap.append(aegNode("p", "aeg-muted", "No agent context telemetry observed yet."));
    return wrap;
  }
  const table = aegNode("table", "aeg-table");
  const head = table.createTHead().insertRow();
  for (const col of ["Session", "Kind", "Freshness", "Context (vs effective threshold)",
                     "Hard capacity", "Utilization", "Model epoch"]) {
    head.insertCell().textContent = col;
  }
  const cadence = snap.semantics?.observe_cadence_s;
  for (const [id, s] of sessions) {
    const row = table.insertRow();
    row.insertCell().textContent = id;
    row.insertCell().textContent = s.kind === "budget"
      ? "budget (pseudo-session, not an agent)" : "agent session";
    const fresh = row.insertCell();
    fresh.textContent = `${s.classification} · ${aegAge(s.freshness_s)} ago`;
    fresh.className = s.classification === "active" ? "aeg-live" : "aeg-historical";
    if (cadence) fresh.title = `Active = observed within 2× the collector's cadence (${aegAge(2 * cadence)}).`;

    const fields = s.fields || {};
    const current = fields["context.current_tokens"];
    const threshold = fields["context.threshold_tokens"];
    const limit = fields["context.main_limit"];
    const util = fields["context.utilization"];

    const ctxCell = row.insertCell();
    ctxCell.textContent = current && threshold
      ? `${current.value.toLocaleString()} / ${threshold.value.toLocaleString()} tok`
      : "UNKNOWN";
    ctxCell.title = "Effective compaction threshold (when Hermes compacts), not the model's hard capacity.";

    const capCell = row.insertCell();
    capCell.textContent = limit ? `${limit.value.toLocaleString()} tok` : "UNKNOWN";
    capCell.title = "Hard model capacity (context window). Distinct from the effective threshold.";

    const utilCell = row.insertCell();
    utilCell.textContent = util ? aegPct(util.value) : "UNKNOWN";
    // Preserve >100%: overage is a real state, never clamped or hidden.
    utilCell.className = util && util.value > 1 ? "aeg-overage" : "";

    row.insertCell().textContent = s.epoch_scoped ? "epoch-scoped" : "epoch unverified";
  }
  wrap.append(table);
  wrap.append(aegNode("p", "aeg-muted",
    "Measurements are scoped to each session's latest model epoch; readings from before an epoch " +
    "change are marked incompatible and excluded. Utilization above 100% is preserved as overage."));
  return wrap;
}

function renderWindows(snap) {
  const wrap = aegNode("div");
  const windows = snap.windows || [];
  if (!windows.length) {
    wrap.append(aegNode("p", "aeg-muted", "No quota windows observed."));
    return wrap;
  }
  const table = aegNode("table", "aeg-table");
  const head = table.createTHead().insertRow();
  for (const col of ["Provider / window", "Mode", "Used / limit", "Reset"]) {
    head.insertCell().textContent = col;
  }
  for (const w of windows) {
    const row = table.insertRow();
    row.insertCell().textContent = `${w.provider} / ${String(w.window_id).slice(0, 28)}`;
    const modeCell = row.insertCell();
    modeCell.textContent = w.mode;
    modeCell.className = `aeg-mode-${w.mode}`;
    const used = w.limit !== null && w.used !== null
      ? `${w.used.toLocaleString()} / ${w.limit.toLocaleString()}` : "UNKNOWN";
    row.insertCell().textContent = used;
    row.insertCell().textContent = w.reset_at ? aegWhen(w.reset_at) : "UNKNOWN";
  }
  wrap.append(table);
  wrap.append(aegNode("p", "aeg-muted",
    "Modes: live = observed within the canonical window and reset still ahead; historical = past " +
    "window or reset; unknown = capacity never reported (never treated as zero)."));
  return wrap;
}

function renderForecastOutcomes(snap) {
  const wrap = aegNode("div");
  const fo = snap.forecast_outcomes;
  if (!fo) {
    wrap.append(aegNode("p", "aeg-muted", "No forecast outcome data."));
    return wrap;
  }
  const counts = fo.summary?.counts || {};
  const rows = aegNode("table", "aeg-table");
  for (const layer of ["status", "observed", "assessment", "evidence"]) {
    const row = rows.insertRow();
    row.insertCell().textContent = layer;
    const parts = Object.entries(counts[layer] || {}).map(([k, n]) => `${k}: ${n}`);
    row.insertCell().textContent = parts.length ? parts.join(" · ") : "none";
  }
  wrap.append(rows);
  if ((fo.latest || []).length) {
    const table = aegNode("table", "aeg-table");
    const head = table.createTHead().insertRow();
    for (const col of ["Window", "Status", "Observed", "Assessment", "Evidence"]) {
      head.insertCell().textContent = col;
    }
    for (const r of fo.latest.slice(0, 10)) {
      const row = table.insertRow();
      row.insertCell().textContent = `${r.provider} / ${String(r.window_id).slice(0, 24)}`;
      row.insertCell().textContent = r.status;
      row.insertCell().textContent = r.observed;
      row.insertCell().textContent = r.assessment;
      row.insertCell().textContent = r.evidence;
    }
    wrap.append(table);
  }
  wrap.append(aegNode("p", "aeg-muted",
    "Latest verdict per forecast. Undecidable means insufficient evidence — it is never " +
    "reported as correct or incorrect, and absence of data is never confirmation."));
  return wrap;
}

function renderDecisions(snap) {
  const wrap = aegNode("div");
  const decisions = snap.decisions || [];
  if (!decisions.length) {
    wrap.append(aegNode("p", "aeg-muted", "No advisory decisions recorded."));
    return wrap;
  }
  const list = aegNode("ul", "aeg-list");
  for (const d of decisions) {
    const li = aegNode("li");
    li.textContent = `${aegWhen(d.collected_at)} — ${d.action} (severity ${d.severity}): ${d.reason}`;
    list.append(li);
  }
  wrap.append(list);
  wrap.append(aegNode("p", "aeg-muted",
    "ADVISORY ONLY — these are recorded recommendations. No enforcement action is or was executed by the governor."));
  return wrap;
}

function renderSnapshotMeta(snap) {
  const wrap = aegNode("div");
  const doc = snap.collector_snapshot;
  const meta = aegNode("p", "aeg-muted");
  const parts = [];
  if (snap.health) {
    parts.push(`Collector last run ${aegWhen(snap.health.last_run_at)}, ` +
      `errors: ${snap.health.error_count}`);
  }
  if (doc) {
    parts.push(`Snapshot schema v${doc.schema_version}, generated by ${doc.generated_by}`);
    if (doc.reserves) {
      parts.push("Reserves: " + Object.entries(doc.reserves)
        .map(([k, v]) => `${k} ${v}`).join(", "));
    }
  }
  meta.textContent = parts.join(" · ") || "No snapshot metadata.";
  wrap.append(meta);
  if (snap.snapshot_available === false) {
    wrap.append(aegNode("p", "aeg-muted",
      "Collector snapshot file not readable; showing DB-derived data only (degraded view)."));
  }
  if (doc && doc.hypothetical_decisions && doc.hypothetical_decisions.length) {
    const h = aegNode("p", "aeg-muted");
    h.textContent = `Hypothetical (simulated) decisions on file: ${doc.hypothetical_decisions.length} — never executed.`;
    wrap.append(h);
  }
  return wrap;
}

async function refreshGovernor() {
  const body = $("governor-body");
  try {
    const res = await api("/api/aeg/snapshot");
    if (res.status === 503) {
      aegLastState = "unavailable";
      governorUnavailable("AEG returned 503 (collector store unavailable).");
      return;
    }
    if (!res.ok) {
      aegLastState = "error";
      governorUnavailable(`AEG returned HTTP ${res.status}.`);
      return;
    }
    const snap = await res.json();
    aegLastState = "ok";
    body.replaceChildren();
    if (snap.snapshot_available === false && !snap.windows && !snap.health) {
      governorUnavailable("No collector data available.");
      return;
    }
    body.append(renderSessions(snap));
    body.append(renderWindows(snap));
    body.append(renderForecastOutcomes(snap));
    body.append(renderDecisions(snap));
    body.append(renderSnapshotMeta(snap));
  } catch {
    aegLastState = "error";
    governorUnavailable("AEG is unreachable (network or server error).");
  }
}

function showGovernor() {
  $("chat").hidden = true;
  $("briefs").hidden = true;
  $("governor").hidden = false;
  clearInterval(aegTimer);
  refreshGovernor();
  aegTimer = setInterval(refreshGovernor, AEG_POLL_MS);
}

function hideGovernorIfVisible() {
  clearInterval(aegTimer);
  aegTimer = null;
  $("governor").hidden = true;
}

$("show-governor").addEventListener("click", showGovernor);

// Indicator refresh: on load, then every AEG_POLL_MS. Freshness shown in the
// indicator is the server's cadence-based classification — polling only
// controls how often we re-ask, never what counts as stale.
refreshAegIndicator();
setInterval(refreshAegIndicator, AEG_POLL_MS);