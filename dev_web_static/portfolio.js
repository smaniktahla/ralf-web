// Read-only Master Portfolio & Management-by-Exception client view.
// Author: Antigravity (Workstream E — Master Portfolio Management).
// Loaded after app.js and briefs.js; reuses `$` and `api`.
"use strict";

let portfolioSession = new AbortController();
let portfolioSeq = 0;
let lastExceptionMarkdown = "";
let cachedPortfolios = [];
let cachedPortfolioCounts = {};

const GITHUB_REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const PR_NUM_RE = /#(\d+)/g;

function resetPortfolio() {
  portfolioSession.abort();
  portfolioSession = new AbortController();
  portfolioSeq++;
  lastExceptionMarkdown = "";
  $("portfolio-summary").replaceChildren();
  if ($("portfolio-atq-bar")) $("portfolio-atq-bar").replaceChildren();
  if ($("portfolio-pills")) $("portfolio-pills").replaceChildren();
  $("portfolio-rows").replaceChildren();
  $("portfolio-source").textContent = "";
  $("portfolio-empty").textContent = "";
  $("portfolio-state").textContent = "";
  $("portfolio-exceptions").hidden = true;
  $("portfolio-exceptions-body").replaceChildren();
  $("portfolio-exceptions-md").textContent = "";
  if ($("pf-export-status")) $("pf-export-status").textContent = "";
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
  if ($("pf-only-atq-alerts") && $("pf-only-atq-alerts").checked) {
    params.set("only_atq_alerts", "1");
  }
  if (q) params.set("q", q);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

function clearPortfolioFilters() {
  $("pf-portfolio").value = "";
  $("pf-state").value = "";
  $("pf-priority").value = "";
  $("pf-verification").value = "";
  $("pf-only-blocked").checked = false;
  $("pf-only-decisions").checked = false;
  $("pf-only-stale").checked = false;
  if ($("pf-only-atq-alerts")) $("pf-only-atq-alerts").checked = false;
  $("pf-search").value = "";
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

function renderAtqLiveBar(atqLive) {
  const bar = $("portfolio-atq-bar");
  if (!bar) return;
  bar.replaceChildren();
  if (!atqLive || atqLive.status === "unconfigured") {
    appendChip(bar, "ATQ Live", "disabled (set --atq-url / RALF_ATQ_URL)");
    return;
  }
  if (atqLive.status !== "ok" || !atqLive.queue_summary) {
    appendChip(bar, "ATQ Live", atqLive.detail || "unavailable", "warn");
    return;
  }
  const q = atqLive.queue_summary;
  appendChip(bar, "ATQ Live", "connected", "ok");
  appendChip(bar, "Active", q.active ?? 0, (q.active || 0) > 0 ? "p0" : "");
  appendChip(bar, "Pending", q.pending ?? 0);
  appendChip(bar, "Escalated", q.escalated ?? 0, (q.escalated || 0) > 0 ? "warn" : "");
  appendChip(bar, "Failed", q.failed ?? 0, (q.failed || 0) > 0 ? "warn" : "");
  appendChip(bar, "Backlog", q.backlog ?? 0);
  appendChip(bar, "Linked Matched", atqLive.matched_tasks ?? 0);
  if ((atqLive.drifted_tasks || 0) > 0) {
    appendChip(bar, "Status Drift", atqLive.drifted_tasks, "warn");
  }
}

function makePill(label, active, onClick) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = active ? "pf-pill pf-pill-active" : "pf-pill";
  if (typeof btn.setAttribute === "function") {
    btn.setAttribute("aria-pressed", String(Boolean(active)));
  }
  btn.textContent = label;
  btn.addEventListener("click", onClick);
  return btn;
}

function renderQuickPills(data) {
  const container = $("portfolio-pills");
  if (!container) return;
  container.replaceChildren();

  const summary = data.summary || {};
  if (Array.isArray(data.portfolios) && data.portfolios.length) {
    cachedPortfolios = data.portfolios;
  }
  if (summary.by_portfolio) {
    cachedPortfolioCounts = summary.by_portfolio;
  }

  const curPortfolio = $("pf-portfolio").value;
  const curPriority = $("pf-priority").value;
  const curBlocked = $("pf-only-blocked").checked;
  const curDecisions = $("pf-only-decisions").checked;
  const curStale = $("pf-only-stale").checked;
  const curAlerts = Boolean($("pf-only-atq-alerts") && $("pf-only-atq-alerts").checked);
  const noFilters = !curPortfolio && !curPriority && !$("pf-state").value && !$("pf-verification").value
    && !curBlocked && !curDecisions && !curStale && !curAlerts && !$("pf-search").value.trim();

  container.append(
    makePill(`All (${summary.total ?? 0})`, noFilters, () => {
      clearPortfolioFilters();
      loadPortfolio();
    }),
    makePill(`P0 (${(summary.by_priority && summary.by_priority.P0) || 0})`, curPriority === "P0", () => {
      const next = $("pf-priority").value === "P0" ? "" : "P0";
      clearPortfolioFilters();
      $("pf-priority").value = next;
      loadPortfolio();
    }),
    makePill(`Blocked (${summary.with_blockers_count ?? 0})`, curBlocked, () => {
      const next = !$("pf-only-blocked").checked;
      clearPortfolioFilters();
      $("pf-only-blocked").checked = next;
      loadPortfolio();
    }),
    makePill(`Needs Decision (${summary.decisions_count ?? 0})`, curDecisions, () => {
      const next = !$("pf-only-decisions").checked;
      clearPortfolioFilters();
      $("pf-only-decisions").checked = next;
      loadPortfolio();
    }),
    makePill(`Stale (${summary.stale_count ?? 0})`, curStale, () => {
      const next = !$("pf-only-stale").checked;
      clearPortfolioFilters();
      $("pf-only-stale").checked = next;
      loadPortfolio();
    })
  );

  if ($("pf-only-atq-alerts")) {
    container.append(
      makePill(`ATQ Alerts (${summary.atq_alerts_initiatives_count ?? 0})`, curAlerts, () => {
        const next = !$("pf-only-atq-alerts").checked;
        clearPortfolioFilters();
        $("pf-only-atq-alerts").checked = next;
        loadPortfolio();
      })
    );
  }

  for (const p of cachedPortfolios) {
    if (!p.id) continue;
    const count = cachedPortfolioCounts[p.id] ?? 0;
    const label = `${p.name || p.id} (${count})`;
    container.append(
      makePill(label, curPortfolio === p.id, () => {
        const next = $("pf-portfolio").value === p.id ? "" : p.id;
        clearPortfolioFilters();
        $("pf-portfolio").value = next;
        loadPortfolio();
      })
    );
  }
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

function makeExternalLink(href, text) {
  const a = document.createElement("a");
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.textContent = text;
  return a;
}

function statusBadgeClass(status) {
  const norm = (status || "").toLowerCase();
  if (norm === "done" || norm === "completed") return "pf-atq-done";
  if (norm === "active") return "pf-atq-active";
  if (norm === "escalated" || norm === "failed" || norm === "blocked") return "pf-atq-alert";
  if (norm === "pending" || norm === "backlog") return "pf-atq-pending";
  return "pf-atq-other";
}

function makeReferencesCell(item) {
  const td = document.createElement("td");
  const tasks = item.atq_tasks || [];
  const repos = item.repos_and_prs || [];
  if (!tasks.length && !repos.length) {
    td.textContent = "—";
    return td;
  }
  const ul = document.createElement("ul");
  ul.className = "pf-list pf-ref-list";

  for (const t of tasks) {
    const li = document.createElement("li");
    const effectiveStatus = t.live_status || t.yaml_status || t.status || "unknown";
    const idCode = document.createElement("code");
    idCode.textContent = `ATQ ${t.id || "?"}`;
    const badge = document.createElement("span");
    badge.className = `pf-badge ${statusBadgeClass(effectiveStatus)}`;
    badge.textContent = t.live_status ? `${t.live_status} (live)` : `${effectiveStatus} (yaml)`;
    if (t.live_title) {
      badge.title = t.live_title;
      li.title = t.live_title;
    }
    li.append(idCode, " ", badge);
    if (t.status_drifted) {
      const drift = document.createElement("span");
      drift.className = "pf-badge pf-atq-drift";
      drift.textContent = `yaml:${t.yaml_status}`;
      li.append(" ", drift);
    }
    if (typeof t.live_pr_url === "string" && t.live_pr_url.startsWith("https://github.com/")) {
      li.append(" ", makeExternalLink(t.live_pr_url, "PR"));
    }
    ul.append(li);
  }

  for (const r of repos) {
    const li = document.createElement("li");
    const repoStr = String(r.repo || "").trim();
    const isGitHubRepo = GITHUB_REPO_RE.test(repoStr);
    if (isGitHubRepo) {
      li.append(makeExternalLink(`https://github.com/${repoStr}`, repoStr));
    } else {
      const span = document.createElement("span");
      span.textContent = repoStr || "repo";
      li.append(span);
    }
    const prs = Array.isArray(r.prs) ? r.prs : [];
    for (const rawPr of prs) {
      const prText = String(rawPr || "").trim();
      if (!prText) continue;
      li.append(" ");
      if (prText.startsWith("https://github.com/")) {
        li.append(makeExternalLink(prText, prText.split("/").slice(-2).join("/")));
        continue;
      }
      if (isGitHubRepo) {
        const matches = Array.from(prText.matchAll(PR_NUM_RE));
        if (matches.length === 1) {
          const num = matches[0][1];
          li.append(makeExternalLink(`https://github.com/${repoStr}/pull/${num}`, prText));
          continue;
        }
        if (matches.length > 1) {
          for (const m of matches) {
            li.append(makeExternalLink(`https://github.com/${repoStr}/pull/${m[1]}`, `#${m[1]}`), " ");
          }
          continue;
        }
      }
      const fallback = document.createElement("span");
      fallback.className = "pf-meta";
      fallback.textContent = prText;
      li.append(fallback);
    }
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

    const refCell = makeReferencesCell(item);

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
    renderAtqLiveBar(data.atq_live);
    renderQuickPills(data);
    renderPortfolioRows(data.initiatives);
    $("portfolio-state").textContent = "";
  } catch (err) {
    if (!signal.aborted) {
      $("portfolio-state").textContent = `Portfolio load failed (${err.message}).`;
    }
  }
}

function appendExceptionSection(body, headingText, lines, emptyText) {
  const heading = document.createElement("h3");
  heading.textContent = headingText;
  body.append(heading);
  const list = document.createElement("ul");
  list.className = "pf-list";
  if (!lines.length) {
    const li = document.createElement("li");
    li.textContent = emptyText;
    list.append(li);
  } else {
    for (const text of lines) {
      const li = document.createElement("li");
      li.textContent = text;
      list.append(li);
    }
  }
  body.append(list);
}

async function loadPortfolioExceptions(opts = {}) {
  const panel = $("portfolio-exceptions");
  if (!opts.forceOpen && !panel.hidden) {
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
    appendExceptionSection(
      body,
      `Executive Decisions Required (${decisions.length})`,
      decisions.map((d) => `[${d.priority}] ${d.initiative_id} (${d.initiative_name}): ${d.decision}`),
      "No open executive decisions."
    );

    const blocked = data.blocked_initiatives || [];
    if (blocked.length) {
      appendExceptionSection(
        body,
        `Blocked & At-Risk Initiatives (${blocked.length})`,
        blocked.map((b) => {
          const reason = (b.blockers || []).join("; ") || "marked blocked";
          return `[${b.priority}/${b.state}] ${b.id} — ${b.name}: ${reason}`;
        }),
        "None."
      );
    }

    const alerts = data.live_atq_alerts || [];
    if (alerts.length) {
      appendExceptionSection(
        body,
        `Live ATQ Escalations & Failures (${alerts.length})`,
        alerts.map((a) => {
          const title = a.live_title ? ` — ${a.live_title}` : "";
          return `[${a.priority}] ${a.initiative_id} · ATQ ${a.task_id} [${a.live_status}]${title}`;
        }),
        "None."
      );
    }

    const drift = data.atq_status_drift || [];
    if (drift.length) {
      appendExceptionSection(
        body,
        `ATQ Status Drift: YAML vs Live (${drift.length})`,
        drift.map((d) => `${d.initiative_id} · ATQ ${d.task_id}: ${d.yaml_status} → ${d.live_status}`),
        "None."
      );
    }

    lastExceptionMarkdown = data.markdown || "";
    $("portfolio-exceptions-md").textContent = lastExceptionMarkdown;
    panel.hidden = false;
    $("portfolio-state").textContent = "";
  } catch (err) {
    if (!signal.aborted) {
      $("portfolio-state").textContent = `Exception report failed (${err.message}).`;
    }
  }
}

async function copyExceptionsMarkdown() {
  const statusEl = $("pf-export-status");
  if (!lastExceptionMarkdown) {
    if (statusEl) statusEl.textContent = "Open the exception report first.";
    return;
  }
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(lastExceptionMarkdown);
      if (statusEl) statusEl.textContent = "Copied Markdown digest to clipboard.";
    } else if (statusEl) {
      statusEl.textContent = "Clipboard API unavailable in this browser context.";
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Copy failed (${err.message}).`;
  }
}

function downloadExceptionsMarkdown() {
  const statusEl = $("pf-export-status");
  if (!lastExceptionMarkdown) {
    if (statusEl) statusEl.textContent = "Open the exception report first.";
    return;
  }
  if (typeof Blob === "undefined" || typeof URL === "undefined" || !URL.createObjectURL) {
    if (statusEl) statusEl.textContent = "Download unavailable in this browser context.";
    return;
  }
  const blob = new Blob([lastExceptionMarkdown], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const stamp = new Date().toISOString().slice(0, 10);
  a.href = url;
  a.download = `portfolio-exceptions-${stamp}.md`;
  if (document.body && typeof document.body.appendChild === "function") {
    document.body.appendChild(a);
    if (typeof a.click === "function") a.click();
    if (typeof a.remove === "function") a.remove();
  }
  if (URL.revokeObjectURL) URL.revokeObjectURL(url);
  if (statusEl) statusEl.textContent = `Downloaded portfolio-exceptions-${stamp}.md.`;
}

$("show-portfolio").addEventListener("click", () => showView("portfolio"));
$("pf-refresh").addEventListener("click", loadPortfolio);
$("pf-exceptions-toggle").addEventListener("click", () => loadPortfolioExceptions());
if ($("pf-copy-md")) $("pf-copy-md").addEventListener("click", copyExceptionsMarkdown);
if ($("pf-download-md")) $("pf-download-md").addEventListener("click", downloadExceptionsMarkdown);
$("pf-reset").addEventListener("click", () => {
  clearPortfolioFilters();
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
  "pf-only-atq-alerts",
]) {
  if ($(id)) $(id).addEventListener("change", loadPortfolio);
}
$("pf-search").addEventListener("input", loadPortfolio);
