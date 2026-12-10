// Read-only Master Portfolio & Management-by-Exception client view.
// Author: Antigravity (Workstream E — Master Portfolio Management).
// Loaded after app.js and briefs.js; reuses `$` and `api`.
"use strict";

let portfolioSession = new AbortController();
let portfolioSeq = 0;

function resetPortfolio() {
  portfolioSession.abort();
  portfolioSession = new AbortController();
  portfolioSeq++;
  $("portfolio-summary").replaceChildren();
  $("portfolio-rows").replaceChildren();
  $("portfolio-source").textContent = "";
  $("portfolio-empty").textContent = "";
  $("portfolio-state").textContent = "";
  $("portfolio-exceptions").hidden = true;
  $("portfolio-exceptions-body").replaceChildren();
  $("portfolio-exceptions-md").textContent = "";
}

function portfolioQuery() {
  const params = new URLSearchParams();
  const portfolio = $("pf-portfolio").value;
  const state = $("pf-state").value;
  const priority = $("pf-priority").value;
  const verification = $("pf-verification").value;
  const q = $("pf-search").value.trim();
  if (portfolio) params.set("portfolio", portfolio);
  if (state) params.set("state", state);
  if (priority) params.set("priority", priority);
  if (verification) params.set("verification_status", verification);
  if ($("pf-only-blocked").checked) params.set("only_blocked", "1");
  if ($("pf-only-decisions").checked) params.set("only_decisions", "1");
  if ($("pf-only-stale").checked) params.set("only_stale", "1");
  if (q) params.set("q", q);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

function appendChip(container, label, value, kind = "") {
  const span = document.createElement("span");
  span.className = kind ? `pf-chip pf-chip-${kind}` : "pf-chip";
  span.textContent = `${label}: ${value}`;
  container.append(span);
}

function renderPortfolioSummary(data) {
  const box = $("portfolio-summary");
  box.replaceChildren();
  const s = data.summary || {};
  appendChip(box, "Showing", `${s.filtered ?? 0}/${s.total ?? 0}`);
  appendChip(box, "P0", (s.by_priority && s.by_priority.P0) || 0, "p0");
  appendChip(box, "Blocked", s.blocked_count ?? 0, (s.blocked_count || 0) > 0 ? "warn" : "");
  appendChip(box, "Decisions", s.decisions_count ?? 0, (s.decisions_count || 0) > 0 ? "warn" : "");
  appendChip(box, "Stale", s.stale_count ?? 0, (s.stale_count || 0) > 0 ? "warn" : "");
  appendChip(box, "Partial/Unverified", s.unverified_or_partial_count ?? 0);
}

function renderPortfolioSource(source) {
  if (!source || source.status !== "ok") {
    const detail = (source && source.detail) || "Portfolio data unavailable.";
    $("portfolio-source").textContent = `Source unavailable: ${detail}`;
    return;
  }
  const mod = typeof source.modified_at === "number"
    ? new Date(source.modified_at * 1000).toLocaleString()
    : "unknown";
  $("portfolio-source").textContent =
    `Source: ${source.path} · reconciled ${source.reconciliation_date || "unknown"} · file updated ${mod}`;
}

function syncPortfolioFilterOptions(portfolios) {
  const select = $("pf-portfolio");
  const currentValue = select.value;
  const existing = new Set(Array.from(select.options).map((o) => o.value));
  for (const p of portfolios || []) {
    if (!p.id || existing.has(p.id)) continue;
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.name || p.id;
    select.append(opt);
    existing.add(p.id);
  }
  select.value = currentValue;
}

function makeListCell(items, emptyText = "—") {
  const td = document.createElement("td");
  if (!items || !items.length) {
    td.textContent = emptyText;
    return td;
  }
  const ul = document.createElement("ul");
  ul.className = "pf-list";
  for (const text of items) {
    const li = document.createElement("li");
    li.textContent = text;
    ul.append(li);
  }
  td.append(ul);
  return td;
}

function renderPortfolioRows(initiatives) {
  const tbody = $("portfolio-rows");
  tbody.replaceChildren();
  if (!initiatives || !initiatives.length) {
    $("portfolio-empty").textContent = "No initiatives match the current filters.";
    return;
  }
  $("portfolio-empty").textContent = "";
  for (const item of initiatives) {
    const tr = document.createElement("tr");
    if (item.state === "blocked") tr.classList.add("pf-row-blocked");

    const idCell = document.createElement("td");
    const idStrong = document.createElement("strong");
    idStrong.textContent = item.id;
    const priSpan = document.createElement("div");
    priSpan.className = `pf-badge pf-pri-${(item.priority || "").toLowerCase()}`;
    priSpan.textContent = item.priority || "—";
    idCell.append(idStrong, priSpan);

    const nameCell = document.createElement("td");
    const title = document.createElement("div");
    title.className = "pf-title";
    title.textContent = item.name;
    const meta = document.createElement("div");
    meta.className = "pf-meta";
    meta.textContent = `${item.portfolio} · owner: ${item.owner || "—"} · agent: ${item.assigned_agent || "—"}`;
    nameCell.append(title, meta);

    const stateCell = document.createElement("td");
    const st = document.createElement("div");
    st.textContent = item.state || "—";
    const ver = document.createElement("div");
    ver.className = "pf-meta";
    const staleTag = item.is_stale ? " · STALE" : "";
    ver.textContent = `${item.verification_status || "unverified"} (${item.last_verified || "never"})${staleTag}`;
    stateCell.append(st, ver);

    const depLines = [];
    if (item.dependencies && item.dependencies.length) {
      depLines.push(`Depends on: ${item.dependencies.join(", ")}`);
    }
    if (item.dependents && item.dependents.length) {
      depLines.push(`Unblocks: ${item.dependents.join(", ")}`);
    }
    if (item.unresolved_dependencies && item.unresolved_dependencies.length) {
      depLines.push(`MISSING: ${item.unresolved_dependencies.join(", ")}`);
    }
    const depCell = makeListCell(depLines);

    const riskLines = [];
    for (const b of item.blockers || []) riskLines.push(`Blocker: ${b}`);
    for (const d of item.executive_decisions_required || []) riskLines.push(`Decision: ${d}`);
    const riskCell = makeListCell(riskLines);

    const refLines = [];
    for (const t of item.atq_tasks || []) {
      refLines.push(`ATQ ${t.id} [${t.status}]`);
    }
    for (const r of item.repos_and_prs || []) {
      const prs = (r.prs || []).length ? ` (${r.prs.length} PR ref)` : "";
      refLines.push(`${r.repo}${prs}`);
    }
    const refCell = makeListCell(refLines);

    const nextCell = document.createElement("td");
    nextCell.textContent = item.next_action || "—";

    tr.append(idCell, nameCell, stateCell, depCell, riskCell, refCell, nextCell);
    tbody.append(tr);
  }
}

async function loadPortfolio() {
  const seq = ++portfolioSeq;
  const signal = portfolioSession.signal;
  $("portfolio-state").textContent = "Loading portfolio…";
  try {
    const res = await api(`/api/portfolio${portfolioQuery()}`, { signal });
    const data = await res.json();
    if (seq !== portfolioSeq || signal.aborted) return;
    if (!res.ok) {
      $("portfolio-state").textContent = `Could not load portfolio (HTTP ${res.status}).`;
      return;
    }
    renderPortfolioSource(data.source);
    syncPortfolioFilterOptions(data.portfolios);
    renderPortfolioSummary(data);
    renderPortfolioRows(data.initiatives);
    $("portfolio-state").textContent = "";
  } catch (err) {
    if (!signal.aborted) {
      $("portfolio-state").textContent = `Portfolio load failed (${err.message}).`;
    }
  }
}

async function loadPortfolioExceptions() {
  const panel = $("portfolio-exceptions");
  if (!panel.hidden) {
    panel.hidden = true;
    return;
  }
  const signal = portfolioSession.signal;
  $("portfolio-state").textContent = "Generating exception report…";
  try {
    const res = await api("/api/portfolio/exceptions", { signal });
    const data = await res.json();
    if (signal.aborted) return;
    if (!res.ok) {
      $("portfolio-state").textContent = `Could not load exception report (HTTP ${res.status}).`;
      return;
    }
    const body = $("portfolio-exceptions-body");
    body.replaceChildren();
    const decisions = data.executive_decisions || [];
    const heading = document.createElement("h3");
    heading.textContent = `Executive Decisions Required (${decisions.length})`;
    body.append(heading);
    const list = document.createElement("ul");
    list.className = "pf-list";
    if (!decisions.length) {
      const li = document.createElement("li");
      li.textContent = "No open executive decisions.";
      list.append(li);
    } else {
      for (const d of decisions) {
        const li = document.createElement("li");
        li.textContent = `[${d.priority}] ${d.initiative_id} (${d.initiative_name}): ${d.decision}`;
        list.append(li);
      }
    }
    body.append(list);
    $("portfolio-exceptions-md").textContent = data.markdown || "";
    panel.hidden = false;
    $("portfolio-state").textContent = "";
  } catch (err) {
    if (!signal.aborted) {
      $("portfolio-state").textContent = `Exception report failed (${err.message}).`;
    }
  }
}

$("show-portfolio").addEventListener("click", () => showView("portfolio"));
$("pf-refresh").addEventListener("click", loadPortfolio);
$("pf-exceptions-toggle").addEventListener("click", loadPortfolioExceptions);
$("pf-reset").addEventListener("click", () => {
  $("pf-portfolio").value = "";
  $("pf-state").value = "";
  $("pf-priority").value = "";
  $("pf-verification").value = "";
  $("pf-only-blocked").checked = false;
  $("pf-only-decisions").checked = false;
  $("pf-only-stale").checked = false;
  $("pf-search").value = "";
  loadPortfolio();
});

for (const id of [
  "pf-portfolio",
  "pf-state",
  "pf-priority",
  "pf-verification",
  "pf-only-blocked",
  "pf-only-decisions",
  "pf-only-stale",
]) {
  $(id).addEventListener("change", loadPortfolio);
}
$("pf-search").addEventListener("input", loadPortfolio);
