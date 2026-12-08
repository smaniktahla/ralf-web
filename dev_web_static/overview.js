// Read-only cockpit overview: live ATQ ledger joined to GitHub pull requests. Author: Ralf.
// Loaded after app.js and briefs.js and reuses `$` and `api`. This view only issues GET requests
// and renders exactly what the server fetched; missing values are labelled, never inferred.
"use strict";

let overview = null; // The last snapshot, exactly as returned by GET /api/overview.
let overviewSeq = 0;
let overviewPage = 0;

function overviewStamp(seconds) {
  return new Date(seconds * 1000).toLocaleString();
}

function overviewAge(seconds, now) {
  const elapsed = Math.max(0, Math.round(now / 1000 - seconds));
  if (elapsed < 60) return `${elapsed}s ago`;
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)} min ago`;
  return `${Math.floor(elapsed / 3600)} h ago`;
}

function sourceFreshness(name, source, now) {
  if (source.status === "ok" && typeof source.fetched_at === "number") {
    return `${name}: fetched ${overviewStamp(source.fetched_at)} (${overviewAge(source.fetched_at, now)})`;
  }
  return `${name}: unavailable (${source.detail || "no data returned"})`;
}

function requestLines(usage) {
  // Present only when the GitHub readers count their requests against the per-refresh budget.
  if (!usage) return [];
  const remaining = typeof usage.remaining === "number"
    ? `; GitHub reports ${usage.remaining} left in the current rate-limit window` : "";
  const lines = [`GitHub requests this refresh: ${usage.used} of ${usage.limit} allowed${remaining}`];
  const effect = `${usage.not_sent} request(s) were not sent, so affected repos and PRs are shown as unavailable or incomplete, not inferred.`;
  if (usage.exhausted === "rate_limit") {
    const reset = typeof usage.reset_at === "number" ? ` (resets ${overviewStamp(usage.reset_at)})` : "";
    lines.push(`GitHub rate limit exhausted${reset}: ${effect}`);
  } else if (usage.exhausted === "budget") {
    lines.push(`GitHub request budget for this refresh spent: ${effect}`);
  }
  return lines;
}

function freshnessLines(data, now) {
  const lines = [sourceFreshness("ATQ", data.atq, now)];
  if (data.atq.status === "ok" && data.atq.detail) lines.push(`ATQ: ${data.atq.detail}`);
  if (data.atq.malformed) lines.push(`ATQ: ${data.atq.malformed} record(s) without a task ID are not shown.`);
  lines.push(...requestLines(data.github_requests));
  for (const source of data.github) {
    lines.push(sourceFreshness(`GitHub ${source.repo}`, source, now));
    const lookedUp = source.looked_up || [];
    if (lookedUp.length && typeof source.lookups_fetched_at === "number") {
      // Reported apart from the list's own fetch time, which a later lookup does not refresh.
      lines.push(`GitHub ${source.repo}: linked PR(s) ${lookedUp.map(n => `#${n}`).join(", ")} looked up ` +
        `${overviewStamp(source.lookups_fetched_at)} (${overviewAge(source.lookups_fetched_at, now)}); ` +
        "the PR list itself is as of its fetch time above.");
    }
    if (source.malformed) {
      lines.push(`GitHub ${source.repo}: ${source.malformed} PR record(s) were malformed and are not shown or matched.`);
    }
    if (source.status === "ok" && source.detail) lines.push(`GitHub ${source.repo}: ${source.detail}`);
    const stateless = source.state_unknown || [];
    if (source.status === "ok" && stateless.length) {
      lines.push(`GitHub ${source.repo}: state not reported for ${stateless.map(n => `#${n}`).join(", ")}; ` +
        "these may be open, so the open PR list is not complete.");
    }
    if (source.status === "ok" && source.complete !== true) {
      lines.push(source.open_complete === true
        ? `GitHub ${source.repo}: all open PRs fetched; older PRs beyond the fetched history are not shown or matched.`
        : `GitHub ${source.repo}: PR list incomplete; PRs beyond the fetched pages are not shown or matched.`);
    }
  }
  return lines;
}

function reported(value) {
  return value === null || value === undefined || value === "" ? "not reported" : String(value);
}

function activityText(value) {
  return typeof value === "number" ? overviewStamp(value) : reported(value);
}

function pullText(pull) {
  const state = pull.merged === true ? "merged"
    : pull.state === "open" ? (pull.draft === true ? "open (draft)" : "open")
    : pull.state === "closed" && pull.merged !== false ? "closed (merge status not reported)"
    : reported(pull.state);
  return `#${pull.number} ${state}`;
}

function pullsText(row) {
  // Only PRs ATQ itself linked are shown; a shared branch name is never treated as a link.
  if (row.pulls_status === "ok" && Array.isArray(row.pr_numbers)) {
    const partial = row.pulls_complete === true ? "" : " (GitHub PR list incomplete)";
    const parts = [...row.pulls.map(pullText),
      ...(row.pulls_missing || []).map(number => `#${number} linked by ATQ but not among fetched PRs`)];
    return (parts.length ? parts.join(", ") : "ATQ reports no linked PR") + partial;
  }
  if (row.pulls_status === "no_link" || row.pulls_status === "ok") {
    return "PR link unavailable: ATQ reported no linked PR numbers";
  }
  if (row.pulls_status === "no_repo") return "no repo reported by ATQ";
  if (row.pulls_status === "invalid_repo") return "repo is not a GitHub owner/name";
  return `GitHub unavailable (${row.pulls_detail || "no data returned"})`;
}

function overviewCells(row) {
  return [row.task_id, reported(row.status), reported(row.title), reported(row.repo),
          activityText(row.last_activity), pullsText(row)];
}

function overviewList(id, lines) {
  $(id).replaceChildren(...lines.map(line => {
    const item = document.createElement("li");
    item.textContent = line;
    return item;
  }));
}

function clearOverview() {
  overview = null;
  $("overview-rows").replaceChildren();
  overviewList("overview-freshness", []);
  overviewList("overview-open", []);
  $("overview-empty").textContent = "";
  $("overview-page").textContent = "";
}

function emptyText(atq, shown) {
  if (atq.status !== "ok") return "ATQ data unavailable: no tasks are shown and none are assumed.";
  if (shown) return "";
  if (atq.malformed) {
    return `ATQ returned ${atq.received} record(s) here but none had a task ID; no tasks are shown and none are assumed.`;
  }
  return atq.page ? "ATQ returned no admitted tasks on this page." : "ATQ returned no admitted tasks.";
}

function pageText(atq) {
  if (atq.status !== "ok" || !atq.received) return `Page ${atq.page + 1}`;
  const last = atq.first + atq.received - 1;
  const more = atq.has_more === null ? "further records unavailable" :
    atq.has_more ? "more exist on later pages" : "no later records";
  return `ATQ records ${atq.first}–${last}; ${more}`;
}

function setPagers(atq) {
  $("overview-prev").disabled = !atq || atq.page === 0;
  $("overview-next").disabled = !atq || atq.status !== "ok" || atq.has_more !== true;
}

function renderFreshness(now = Date.now()) {
  if (overview) overviewList("overview-freshness", freshnessLines(overview, now));
}

function renderOverview(data, now = Date.now()) {
  overview = data;
  renderFreshness(now);
  $("overview-rows").replaceChildren(...data.rows.map(row => {
    const tr = document.createElement("tr");
    tr.append(...overviewCells(row).map(text => {
      const td = document.createElement("td");
      td.textContent = text;
      return td;
    }));
    return tr;
  }));
  $("overview-empty").textContent = emptyText(data.atq, data.rows.length);
  $("overview-page").textContent = pageText(data.atq);
  overviewList("overview-open", data.github.flatMap(source => source.unlinked_open.map(
    pull => `${source.repo}: open PR #${pull.number} ${reported(pull.title)} is not linked by ATQ to a listed task`)));
}

async function loadOverview(page = overviewPage) {
  const seq = ++overviewSeq;
  overviewPage = page;
  $("overview-refresh").disabled = true;
  setPagers(null);
  $("overview-state").textContent = "Fetching live data…";
  try {
    const res = await api(page ? `/api/overview?page=${page}` : "/api/overview");
    const data = await res.json();
    if (seq !== overviewSeq) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    renderOverview(data);
    $("overview-state").textContent = "";
  } catch (error) {
    if (seq !== overviewSeq) return;
    // Never leave an earlier snapshot on screen as if it were current.
    clearOverview();
    $("overview-state").textContent =
      `Overview unavailable (${error.message}) at ${new Date().toLocaleString()}; no data is shown.`;
  } finally {
    if (seq === overviewSeq) {
      $("overview-refresh").disabled = false;
      setPagers(overview ? overview.atq : { page: overviewPage, status: "unavailable" });
    }
  }
}

function resetOverview() {
  overviewSeq++;
  overviewPage = 0;
  clearOverview();
  $("overview-state").textContent = "";
  $("overview-refresh").disabled = false;
  setPagers(null);
}

$("show-overview").addEventListener("click", () => showView("overview"));
$("overview-refresh").addEventListener("click", () => loadOverview());
$("overview-prev").addEventListener("click", () => loadOverview(Math.max(0, overviewPage - 1)));
$("overview-next").addEventListener("click", () => loadOverview(overviewPage + 1));
setInterval(() => renderFreshness(), 15000);
