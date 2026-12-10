"""Read-only Master Portfolio view and management-by-exception report for Ralf Web.

Author: Antigravity (Workstream E — Master Portfolio Management).

Consumes `design-specs/portfolio/master-portfolio.yaml` deterministically on every
request with zero LLM inference and zero mutation. Optionally enriches referenced
ATQ tasks and queue summary counts from a read-only ATQ HTTP endpoint (`--atq-url`
or `RALF_ATQ_URL`) with short timeouts and graceful offline fallback. Designed to
run alongside `cockpit_overview.py` (PR #9) without duplicating mutable state.
"""

from __future__ import annotations

import datetime as dt
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - surfaced explicitly in source.detail
    yaml = None

PORTFOLIO_PATH = "/api/portfolio"
PORTFOLIO_EXCEPTIONS_PATH = "/api/portfolio/exceptions"
PORTFOLIO_PATHS = (PORTFOLIO_PATH, PORTFOLIO_EXCEPTIONS_PATH)

DEFAULT_STALE_DAYS = 14
DEFAULT_ATQ_TIMEOUT = 2.0
ATQ_BULK_LIMIT = 2000
ATQ_FALLBACK_FETCH_CAP = 20
ATQ_ALERT_STATUSES = frozenset({"escalated", "failed", "blocked"})
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
STATE_ORDER = {
    "blocked": 0,
    "active": 1,
    "accepted": 2,
    "scheduled": 3,
    "idea": 4,
    "completed": 5,
    "abandoned": 6,
}


def _parse_bool(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_positive_int(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _parse_iso_date(value: Any) -> dt.date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return dt.date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def _as_dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _normalize_atq_url(atq_url: str | None) -> str | None:
    if not atq_url or not str(atq_url).strip():
        return None
    cleaned = str(atq_url).strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid ATQ URL (must be http:// or https://): {cleaned}")
    return cleaned


def _http_get_json(url: str, timeout: float) -> Any:
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "ralf-web-portfolio/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        raw = resp.read().decode(charset, errors="replace")
    return json.loads(raw)


def _extract_atq_title(task: dict[str, Any]) -> str:
    ctx = task.get("context")
    if isinstance(ctx, dict):
        title = ctx.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()[:140]
    for field in ("title", "instructions"):
        val = task.get(field)
        if isinstance(val, str) and val.strip():
            first_line = next((line.strip() for line in val.splitlines() if line.strip()), "")
            if first_line:
                return first_line[:140]
    return ""


def _extract_atq_pr_url(task: dict[str, Any]) -> str | None:
    res = task.get("result")
    if isinstance(res, dict):
        pr_url = res.get("pr_url")
        if isinstance(pr_url, str) and pr_url.startswith("https://github.com/"):
            return pr_url.strip()
    return None


def _extract_atq_error(task: dict[str, Any]) -> str | None:
    err = task.get("error")
    if isinstance(err, str) and err.strip():
        return err.strip().splitlines()[0][:200]
    return None


class Portfolio:
    """Stateless, read-only reader and analyzer for master-portfolio.yaml."""

    def __init__(
        self,
        source_path: Path | str | None = None,
        *,
        atq_url: str | None = None,
        atq_timeout: float = DEFAULT_ATQ_TIMEOUT,
        atq_fetcher: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.time,
        today: Callable[[], dt.date] | None = None,
    ) -> None:
        self.source_path = Path(source_path) if source_path else None
        self.atq_url = _normalize_atq_url(atq_url) if atq_url else None
        self.atq_timeout = max(0.2, float(atq_timeout))
        self._atq_fetcher = atq_fetcher
        self.clock = clock
        self._today = today

    def _current_date(self) -> dt.date:
        if self._today is not None:
            return self._today()
        return dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc).date()

    def _fetch_atq_json(self, url: str) -> Any:
        if self._atq_fetcher is not None:
            return self._atq_fetcher(url)
        return _http_get_json(url, self.atq_timeout)

    def _load_atq_live(
        self,
        referenced_ids: set[str],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        now = float(self.clock())
        if not self.atq_url and self._atq_fetcher is None:
            return (
                {
                    "status": "unconfigured",
                    "url": None,
                    "fetched_at": now,
                    "detail": "Live ATQ enrichment disabled; pass --atq-url or set RALF_ATQ_URL.",
                    "queue_summary": None,
                    "matched_tasks": 0,
                    "missing_tasks": 0,
                    "drifted_tasks": 0,
                },
                {},
            )

        base = self.atq_url or "http://atq.local"
        try:
            stats_payload = self._fetch_atq_json(f"{base}/stats")
            tasks_payload = self._fetch_atq_json(
                f"{base}/tasks?limit={ATQ_BULK_LIMIT}&include_deferred=true"
            )
        except Exception as exc:
            return (
                {
                    "status": "unavailable",
                    "url": base,
                    "fetched_at": now,
                    "detail": f"ATQ read-only fetch failed ({type(exc).__name__}: {exc})",
                    "queue_summary": None,
                    "matched_tasks": 0,
                    "missing_tasks": 0,
                    "drifted_tasks": 0,
                },
                {},
            )

        task_list = (
            tasks_payload.get("tasks", [])
            if isinstance(tasks_payload, dict)
            else (tasks_payload if isinstance(tasks_payload, list) else [])
        )
        task_index: dict[str, dict[str, Any]] = {}
        for entry in task_list:
            if isinstance(entry, dict) and entry.get("id"):
                task_index[str(entry["id"]).strip()] = entry

        # Targeted fallback for any referenced task IDs not in the bulk window.
        missing_before_fallback = [tid for tid in sorted(referenced_ids) if tid not in task_index]
        for tid in missing_before_fallback[:ATQ_FALLBACK_FETCH_CAP]:
            safe_tid = urllib.parse.quote(tid, safe="")
            try:
                single = self._fetch_atq_json(f"{base}/tasks/{safe_tid}")
            except Exception:
                continue
            if isinstance(single, dict) and single.get("id"):
                task_index[str(single["id"]).strip()] = single

        by_status_raw = stats_payload.get("by_status") if isinstance(stats_payload, dict) else None
        if isinstance(by_status_raw, dict):
            by_status = {str(k): int(v) for k, v in sorted(by_status_raw.items()) if isinstance(v, (int, float))}
            total = int(stats_payload.get("total", sum(by_status.values())))
        else:
            counts = Counter(str(t.get("status") or "unknown") for t in task_index.values())
            by_status = dict(sorted(counts.items()))
            total = len(task_index)

        active = by_status.get("active", 0)
        pending = by_status.get("pending", 0)
        escalated = by_status.get("escalated", 0)
        failed = by_status.get("failed", 0)
        backlog = by_status.get("backlog", 0)
        done = by_status.get("done", 0)
        blocked_explicit = by_status.get("blocked", 0)

        queue_summary = {
            "total": total,
            "active": active,
            "pending": pending,
            "escalated": escalated,
            "failed": failed,
            "backlog": backlog,
            "done": done,
            "blocked": blocked_explicit + escalated + failed,
            "by_status": by_status,
        }

        matched = sum(1 for tid in referenced_ids if tid in task_index)
        missing = len(referenced_ids) - matched

        atq_live = {
            "status": "ok",
            "url": base,
            "fetched_at": now,
            "detail": None,
            "queue_summary": queue_summary,
            "matched_tasks": matched,
            "missing_tasks": missing,
            "drifted_tasks": 0,
        }
        return atq_live, task_index

    def _load(self) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        now = float(self.clock())
        if self.source_path is None:
            return (
                {
                    "status": "unavailable",
                    "path": None,
                    "schema_version": None,
                    "generated_at": None,
                    "reconciliation_date": None,
                    "loaded_at": now,
                    "modified_at": None,
                    "detail": "Portfolio file not configured; pass --portfolio-file or set RALF_PORTFOLIO_FILE.",
                },
                [],
                [],
            )

        path_str = str(self.source_path)
        if not self.source_path.is_file():
            return (
                {
                    "status": "unavailable",
                    "path": path_str,
                    "schema_version": None,
                    "generated_at": None,
                    "reconciliation_date": None,
                    "loaded_at": now,
                    "modified_at": None,
                    "detail": f"Portfolio file not found: {path_str}",
                },
                [],
                [],
            )

        try:
            stat = self.source_path.stat()
            raw_text = self.source_path.read_text(encoding="utf-8")
            if self.source_path.suffix.lower() == ".json":
                parsed = json.loads(raw_text)
            else:
                if yaml is None:
                    return (
                        {
                            "status": "unavailable",
                            "path": path_str,
                            "schema_version": None,
                            "generated_at": None,
                            "reconciliation_date": None,
                            "loaded_at": now,
                            "modified_at": stat.st_mtime,
                            "detail": "PyYAML is not installed; cannot read YAML portfolio file.",
                        },
                        [],
                        [],
                    )
                parsed = yaml.safe_load(raw_text)
        except Exception as exc:
            return (
                {
                    "status": "invalid",
                    "path": path_str,
                    "schema_version": None,
                    "generated_at": None,
                    "reconciliation_date": None,
                    "loaded_at": now,
                    "modified_at": None,
                    "detail": f"Failed to parse portfolio file: {type(exc).__name__}: {exc}",
                },
                [],
                [],
            )

        if not isinstance(parsed, dict) or not isinstance(parsed.get("initiatives"), list):
            return (
                {
                    "status": "invalid",
                    "path": path_str,
                    "schema_version": None,
                    "generated_at": None,
                    "reconciliation_date": None,
                    "loaded_at": now,
                    "modified_at": stat.st_mtime,
                    "detail": "Portfolio file must contain a mapping with an 'initiatives' list.",
                },
                [],
                [],
            )

        portfolios = _as_dict_list(parsed.get("portfolios"))
        initiatives = _as_dict_list(parsed.get("initiatives"))
        source = {
            "status": "ok",
            "path": path_str,
            "schema_version": parsed.get("schema_version"),
            "generated_at": parsed.get("generated_at"),
            "reconciliation_date": parsed.get("reconciliation_date"),
            "loaded_at": now,
            "modified_at": stat.st_mtime,
            "detail": None,
        }
        return source, portfolios, initiatives

    def _enrich(
        self,
        raw_initiatives: list[dict[str, Any]],
        stale_days: int,
        task_index: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        today = self._current_date()
        task_index = task_index or {}
        known_ids = {str(item["id"]).strip() for item in raw_initiatives if item.get("id")}
        dependents_map: dict[str, list[str]] = {iid: [] for iid in known_ids}

        for item in raw_initiatives:
            iid = str(item.get("id") or "").strip()
            if not iid:
                continue
            for dep in _as_str_list(item.get("dependencies")):
                if dep in dependents_map:
                    dependents_map[dep].append(iid)

        drifted_unique: set[str] = set()
        enriched: list[dict[str, Any]] = []
        for item in raw_initiatives:
            iid = str(item.get("id") or "").strip()
            if not iid:
                continue
            deps = _as_str_list(item.get("dependencies"))
            unresolved = [d for d in deps if d not in known_ids]
            last_ver_str = item.get("last_verified")
            last_ver_date = _parse_iso_date(last_ver_str)
            days_since = (today - last_ver_date).days if last_ver_date is not None else None
            ver_status = str(item.get("verification_status") or "unverified")
            is_stale = (
                ver_status == "unverified"
                or days_since is None
                or days_since > stale_days
            )

            enriched_atq: list[dict[str, Any]] = []
            live_counts: Counter[str] = Counter()
            has_live_alerts = False
            has_live_drift = False
            for raw_task in _as_dict_list(item.get("atq_tasks")):
                task_entry = dict(raw_task)
                tid = str(task_entry.get("id") or "").strip()
                yaml_status = str(task_entry.get("status") or "").strip() or None
                task_entry["yaml_status"] = yaml_status
                live = task_index.get(tid) if tid else None
                if live is not None:
                    live_status = str(live.get("status") or "").strip() or None
                    drifted = bool(live_status and yaml_status and live_status != yaml_status)
                    if drifted:
                        drifted_unique.add(tid)
                        has_live_drift = True
                    if live_status:
                        live_counts[live_status] += 1
                        if live_status in ATQ_ALERT_STATUSES:
                            has_live_alerts = True
                    task_entry["live_status"] = live_status
                    task_entry["live_title"] = _extract_atq_title(live)
                    task_entry["live_assigned_to"] = live.get("assigned_to")
                    task_entry["live_updated_at"] = live.get("updated_at")
                    task_entry["live_pr_url"] = _extract_atq_pr_url(live)
                    task_entry["live_error"] = (
                        _extract_atq_error(live) if live_status in ATQ_ALERT_STATUSES else None
                    )
                    task_entry["status_drifted"] = drifted
                else:
                    task_entry["live_status"] = None
                    task_entry["live_title"] = None
                    task_entry["live_assigned_to"] = None
                    task_entry["live_updated_at"] = None
                    task_entry["live_pr_url"] = None
                    task_entry["live_error"] = None
                    task_entry["status_drifted"] = False
                enriched_atq.append(task_entry)

            enriched.append(
                {
                    "id": iid,
                    "name": str(item.get("name") or ""),
                    "description": str(item.get("description") or ""),
                    "strategic_objective": str(item.get("strategic_objective") or ""),
                    "portfolio": str(item.get("portfolio") or ""),
                    "priority": str(item.get("priority") or ""),
                    "state": str(item.get("state") or ""),
                    "verification_status": ver_status,
                    "owner": str(item.get("owner") or ""),
                    "assigned_agent": str(item.get("assigned_agent") or ""),
                    "dependencies": deps,
                    "dependents": sorted(dependents_map.get(iid, [])),
                    "unresolved_dependencies": unresolved,
                    "related_specs": _as_str_list(item.get("related_specs")),
                    "atq_tasks": enriched_atq,
                    "live_atq_summary": {
                        "by_status": dict(sorted(live_counts.items())),
                        "has_alerts": has_live_alerts,
                        "has_drift": has_live_drift,
                    },
                    "repos_and_prs": _as_dict_list(item.get("repos_and_prs")),
                    "milestones": _as_dict_list(item.get("milestones")),
                    "acceptance_criteria": _as_str_list(item.get("acceptance_criteria")),
                    "blockers": _as_str_list(item.get("blockers")),
                    "next_action": str(item.get("next_action") or ""),
                    "last_verified": str(last_ver_str) if last_ver_str else None,
                    "days_since_verified": days_since,
                    "is_stale": is_stale,
                    "executive_decisions_required": _as_str_list(item.get("executive_decisions_required")),
                }
            )

        enriched.sort(
            key=lambda x: (
                PRIORITY_ORDER.get(x["priority"], 99),
                STATE_ORDER.get(x["state"], 99),
                x["id"],
            )
        )
        return enriched, len(drifted_unique)

    def _collect_referenced_atq_ids(self, raw_initiatives: list[dict[str, Any]]) -> set[str]:
        ids: set[str] = set()
        for item in raw_initiatives:
            for t in _as_dict_list(item.get("atq_tasks")):
                tid = str(t.get("id") or "").strip()
                if tid:
                    ids.add(tid)
        return ids

    def snapshot(self, query_string: str = "") -> dict[str, Any]:
        params = parse_qs(query_string, keep_blank_values=False)

        def one(key: str) -> str | None:
            vals = params.get(key)
            if not vals:
                return None
            val = vals[0].strip()
            return val or None

        stale_days = _parse_positive_int(one("stale_days"), DEFAULT_STALE_DAYS)
        f_portfolio = one("portfolio")
        f_state = one("state")
        f_priority = one("priority")
        f_verification = one("verification_status")
        only_blocked = _parse_bool(one("only_blocked"))
        only_decisions = _parse_bool(one("only_decisions"))
        only_stale = _parse_bool(one("only_stale"))
        only_atq_alerts = _parse_bool(one("only_atq_alerts"))
        q = (one("q") or "").lower()

        source, portfolios, raw_initiatives = self._load()
        referenced_ids = self._collect_referenced_atq_ids(raw_initiatives) if source["status"] == "ok" else set()
        atq_live, task_index = self._load_atq_live(referenced_ids)
        if source["status"] == "ok":
            all_items, drifted_count = self._enrich(raw_initiatives, stale_days, task_index)
            atq_live["drifted_tasks"] = drifted_count
        else:
            all_items = []

        filtered: list[dict[str, Any]] = []
        for item in all_items:
            if f_portfolio and item["portfolio"] != f_portfolio:
                continue
            if f_state and item["state"] != f_state:
                continue
            if f_priority and item["priority"] != f_priority:
                continue
            if f_verification and item["verification_status"] != f_verification:
                continue
            if only_blocked and not (item["state"] == "blocked" or item["blockers"]):
                continue
            if only_decisions and not item["executive_decisions_required"]:
                continue
            if only_stale and not item["is_stale"]:
                continue
            if only_atq_alerts and not (
                item["live_atq_summary"]["has_alerts"] or item["live_atq_summary"]["has_drift"]
            ):
                continue
            if q:
                atq_text = " ".join(
                    f"{t.get('id', '')} {t.get('live_status') or t.get('status') or ''} {t.get('live_title') or ''}"
                    for t in item["atq_tasks"]
                )
                haystack = " ".join(
                    [
                        item["id"],
                        item["name"],
                        item["description"],
                        item["owner"],
                        item["assigned_agent"],
                        item["next_action"],
                        atq_text,
                        " ".join(item["blockers"]),
                        " ".join(item["executive_decisions_required"]),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            filtered.append(item)

        summary = {
            "total": len(all_items),
            "filtered": len(filtered),
            "by_portfolio": dict(sorted(Counter(x["portfolio"] for x in all_items).items())),
            "by_state": dict(sorted(Counter(x["state"] for x in all_items).items())),
            "by_priority": dict(sorted(Counter(x["priority"] for x in all_items).items())),
            "by_verification": dict(sorted(Counter(x["verification_status"] for x in all_items).items())),
            "blocked_count": sum(1 for x in all_items if x["state"] == "blocked"),
            "with_blockers_count": sum(1 for x in all_items if x["state"] == "blocked" or x["blockers"]),
            "decisions_count": sum(len(x["executive_decisions_required"]) for x in all_items),
            "stale_count": sum(1 for x in all_items if x["is_stale"]),
            "unverified_or_partial_count": sum(1 for x in all_items if x["verification_status"] != "verified"),
            "atq_alerts_initiatives_count": sum(
                1
                for x in all_items
                if x["live_atq_summary"]["has_alerts"] or x["live_atq_summary"]["has_drift"]
            ),
            "atq_queue": atq_live["queue_summary"],
        }

        return {
            "source": source,
            "atq_live": atq_live,
            "filters": {
                "portfolio": f_portfolio,
                "state": f_state,
                "priority": f_priority,
                "verification_status": f_verification,
                "only_blocked": only_blocked,
                "only_decisions": only_decisions,
                "only_stale": only_stale,
                "only_atq_alerts": only_atq_alerts,
                "stale_days": stale_days,
                "q": q,
            },
            "portfolios": portfolios,
            "summary": summary,
            "initiatives": filtered,
        }

    def exceptions_report(self, *, stale_days: int = DEFAULT_STALE_DAYS) -> dict[str, Any]:
        source, _, raw_initiatives = self._load()
        referenced_ids = self._collect_referenced_atq_ids(raw_initiatives) if source["status"] == "ok" else set()
        atq_live, task_index = self._load_atq_live(referenced_ids)
        if source["status"] == "ok":
            items, drifted_count = self._enrich(raw_initiatives, stale_days, task_index)
            atq_live["drifted_tasks"] = drifted_count
        else:
            items = []

        decisions: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        stale_or_unverified: list[dict[str, Any]] = []
        broken_deps: list[dict[str, Any]] = []
        live_atq_alerts: list[dict[str, Any]] = []
        atq_status_drift: list[dict[str, Any]] = []

        for item in items:
            for decision in item["executive_decisions_required"]:
                decisions.append(
                    {
                        "initiative_id": item["id"],
                        "initiative_name": item["name"],
                        "portfolio": item["portfolio"],
                        "priority": item["priority"],
                        "state": item["state"],
                        "decision": decision,
                    }
                )
            if item["state"] == "blocked" or item["blockers"]:
                blocked.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "portfolio": item["portfolio"],
                        "priority": item["priority"],
                        "state": item["state"],
                        "blockers": item["blockers"],
                        "dependents": item["dependents"],
                        "next_action": item["next_action"],
                    }
                )
            if item["verification_status"] != "verified" or item["is_stale"]:
                stale_or_unverified.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "portfolio": item["portfolio"],
                        "priority": item["priority"],
                        "verification_status": item["verification_status"],
                        "last_verified": item["last_verified"],
                        "days_since_verified": item["days_since_verified"],
                        "is_stale": item["is_stale"],
                    }
                )
            if item["unresolved_dependencies"]:
                broken_deps.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "unresolved_dependencies": item["unresolved_dependencies"],
                    }
                )
            for task in item["atq_tasks"]:
                live_status = task.get("live_status")
                if live_status in ATQ_ALERT_STATUSES:
                    live_atq_alerts.append(
                        {
                            "initiative_id": item["id"],
                            "initiative_name": item["name"],
                            "priority": item["priority"],
                            "task_id": task.get("id"),
                            "live_status": live_status,
                            "live_title": task.get("live_title"),
                            "live_assigned_to": task.get("live_assigned_to"),
                            "live_pr_url": task.get("live_pr_url"),
                            "live_error": task.get("live_error"),
                        }
                    )
                if task.get("status_drifted"):
                    atq_status_drift.append(
                        {
                            "initiative_id": item["id"],
                            "initiative_name": item["name"],
                            "task_id": task.get("id"),
                            "yaml_status": task.get("yaml_status"),
                            "live_status": live_status,
                            "live_title": task.get("live_title"),
                        }
                    )

        markdown = _render_exception_markdown(
            source=source,
            atq_live=atq_live,
            stale_days=stale_days,
            decisions=decisions,
            blocked=blocked,
            stale_or_unverified=stale_or_unverified,
            broken_deps=broken_deps,
            live_atq_alerts=live_atq_alerts,
            atq_status_drift=atq_status_drift,
        )

        return {
            "source": source,
            "atq_live": atq_live,
            "stale_days": stale_days,
            "counts": {
                "executive_decisions": len(decisions),
                "blocked_initiatives": len(blocked),
                "stale_or_unverified": len(stale_or_unverified),
                "broken_dependencies": len(broken_deps),
                "live_atq_alerts": len(live_atq_alerts),
                "atq_status_drift": len(atq_status_drift),
            },
            "executive_decisions": decisions,
            "blocked_initiatives": blocked,
            "live_atq_alerts": live_atq_alerts,
            "atq_status_drift": atq_status_drift,
            "stale_or_unverified": stale_or_unverified,
            "broken_dependencies": broken_deps,
            "markdown": markdown,
        }


def _render_exception_markdown(
    *,
    source: dict[str, Any],
    atq_live: dict[str, Any],
    stale_days: int,
    decisions: list[dict[str, Any]],
    blocked: list[dict[str, Any]],
    stale_or_unverified: list[dict[str, Any]],
    broken_deps: list[dict[str, Any]],
    live_atq_alerts: list[dict[str, Any]],
    atq_status_drift: list[dict[str, Any]],
) -> str:
    lines = ["# Management-by-Exception Portfolio Report", ""]
    if source["status"] != "ok":
        lines.append(f"Source unavailable: {source.get('detail') or source['status']}")
        return "\n".join(lines)

    lines.append(
        f"- Source: `{source['path']}` (reconciled `{source.get('reconciliation_date') or 'unknown'}`)"
    )
    if atq_live.get("status") == "ok" and isinstance(atq_live.get("queue_summary"), dict):
        q = atq_live["queue_summary"]
        lines.append(
            f"- Live ATQ (`{atq_live['url']}`): "
            f"active **{q.get('active', 0)}**, pending **{q.get('pending', 0)}**, "
            f"escalated **{q.get('escalated', 0)}**, failed **{q.get('failed', 0)}**, "
            f"backlog **{q.get('backlog', 0)}** (total **{q.get('total', 0)}**; "
            f"linked matched **{atq_live.get('matched_tasks', 0)}**, drift **{atq_live.get('drifted_tasks', 0)}**)"
        )
    elif atq_live.get("status") == "unavailable":
        lines.append(f"- Live ATQ: unavailable ({atq_live.get('detail')})")
    lines.append(
        f"- Decisions: **{len(decisions)}** | Blocked/With blockers: **{len(blocked)}** | "
        f"Live ATQ Alerts: **{len(live_atq_alerts)}** | "
        f"Stale (>{stale_days}d) or Unverified: **{len(stale_or_unverified)}** | "
        f"Broken dependencies: **{len(broken_deps)}**"
    )
    lines.append("")

    lines.append("## Executive Decisions Required")
    if not decisions:
        lines.append("- None.")
    else:
        for d in decisions:
            lines.append(f"- **[{d['priority']}] {d['initiative_id']} ({d['initiative_name']}):** {d['decision']}")
    lines.append("")

    lines.append("## Blocked Initiatives & Active Blockers")
    if not blocked:
        lines.append("- None.")
    else:
        for b in blocked:
            dep_note = f" (blocks {', '.join(b['dependents'])})" if b["dependents"] else ""
            reasons = "; ".join(b["blockers"]) if b["blockers"] else "marked blocked"
            lines.append(f"- **[{b['priority']}/{b['state']}] {b['id']} — {b['name']}**{dep_note}: {reasons}")
    lines.append("")

    if live_atq_alerts:
        lines.append("## Live ATQ Escalations & Failures")
        for alert in live_atq_alerts:
            title = f" — {alert['live_title']}" if alert.get("live_title") else ""
            err = f" ({alert['live_error']})" if alert.get("live_error") else ""
            lines.append(
                f"- **[{alert['priority']}] {alert['initiative_id']} · ATQ `{alert['task_id']}` "
                f"[{alert['live_status']}]**{title}{err}"
            )
        lines.append("")

    if atq_status_drift:
        lines.append("## ATQ Status Drift (YAML vs Live ATQ)")
        for drift in atq_status_drift:
            title = f" — {drift['live_title']}" if drift.get("live_title") else ""
            lines.append(
                f"- **{drift['initiative_id']} · ATQ `{drift['task_id']}`**: "
                f"`{drift['yaml_status']}` → `{drift['live_status']}`{title}"
            )
        lines.append("")

    lines.append(f"## Stale (>{stale_days}d) or Unverified Initiatives")
    if not stale_or_unverified:
        lines.append("- None.")
    else:
        for s in stale_or_unverified:
            ver_date = s["last_verified"] or "never"
            lines.append(
                f"- **[{s['priority']}] {s['id']} — {s['name']}**: "
                f"`{s['verification_status']}` (last verified: {ver_date})"
            )

    if broken_deps:
        lines.append("")
        lines.append("## Broken Dependency References")
        for bd in broken_deps:
            lines.append(f"- **{bd['id']}**: missing {', '.join(bd['unresolved_dependencies'])}")

    return "\n".join(lines)


def portfolio_route(
    portfolio: Portfolio,
    principal: str,  # noqa: ARG001 - authenticated principal verified by dev_web
    method: str,
    path: str,
    query_string: str = "",
):
    """Handle read-only portfolio routes; return None when path does not match."""
    if path not in PORTFOLIO_PATHS:
        return None
    if method != "GET":
        return (
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "method_not_allowed", "detail": "Portfolio routes are read-only (GET only)."},
            [("Allow", "GET")],
        )
    if path == PORTFOLIO_PATH:
        return HTTPStatus.OK, portfolio.snapshot(query_string)
    params = parse_qs(query_string, keep_blank_values=False)
    raw_days = params.get("stale_days", [None])[0]
    stale_days = _parse_positive_int(raw_days, DEFAULT_STALE_DAYS)
    return HTTPStatus.OK, portfolio.exceptions_report(stale_days=stale_days)
