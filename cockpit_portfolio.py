"""Read-only Master Portfolio view and management-by-exception report for Ralf Web.

Author: Antigravity (Workstream E — Master Portfolio Management).

Consumes `design-specs/portfolio/master-portfolio.yaml` deterministically on every
request with zero LLM inference and zero mutation. Designed to run alongside
`cockpit_overview.py` (PR #9) without duplicating ATQ or GitHub mutable state.
"""

from __future__ import annotations

import datetime as dt
import json
import time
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


class Portfolio:
    """Stateless, read-only reader and analyzer for master-portfolio.yaml."""

    def __init__(
        self,
        source_path: Path | str | None = None,
        *,
        clock: Callable[[], float] = time.time,
        today: Callable[[], dt.date] | None = None,
    ) -> None:
        self.source_path = Path(source_path) if source_path else None
        self.clock = clock
        self._today = today

    def _current_date(self) -> dt.date:
        if self._today is not None:
            return self._today()
        return dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc).date()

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

    def _enrich(self, raw_initiatives: list[dict[str, Any]], stale_days: int) -> list[dict[str, Any]]:
        today = self._current_date()
        known_ids = {str(item["id"]).strip() for item in raw_initiatives if item.get("id")}
        dependents_map: dict[str, list[str]] = {iid: [] for iid in known_ids}

        for item in raw_initiatives:
            iid = str(item.get("id") or "").strip()
            if not iid:
                continue
            for dep in _as_str_list(item.get("dependencies")):
                if dep in dependents_map:
                    dependents_map[dep].append(iid)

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
                    "atq_tasks": _as_dict_list(item.get("atq_tasks")),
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
        return enriched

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
        q = (one("q") or "").lower()

        source, portfolios, raw_initiatives = self._load()
        all_items = self._enrich(raw_initiatives, stale_days) if source["status"] == "ok" else []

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
            if q:
                haystack = " ".join(
                    [
                        item["id"],
                        item["name"],
                        item["description"],
                        item["owner"],
                        item["assigned_agent"],
                        item["next_action"],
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
        }

        return {
            "source": source,
            "filters": {
                "portfolio": f_portfolio,
                "state": f_state,
                "priority": f_priority,
                "verification_status": f_verification,
                "only_blocked": only_blocked,
                "only_decisions": only_decisions,
                "only_stale": only_stale,
                "stale_days": stale_days,
                "q": q,
            },
            "portfolios": portfolios,
            "summary": summary,
            "initiatives": filtered,
        }

    def exceptions_report(self, *, stale_days: int = DEFAULT_STALE_DAYS) -> dict[str, Any]:
        source, _, raw_initiatives = self._load()
        items = self._enrich(raw_initiatives, stale_days) if source["status"] == "ok" else []

        decisions: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        stale_or_unverified: list[dict[str, Any]] = []
        broken_deps: list[dict[str, Any]] = []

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

        markdown = _render_exception_markdown(
            source=source,
            stale_days=stale_days,
            decisions=decisions,
            blocked=blocked,
            stale_or_unverified=stale_or_unverified,
            broken_deps=broken_deps,
        )

        return {
            "source": source,
            "stale_days": stale_days,
            "counts": {
                "executive_decisions": len(decisions),
                "blocked_initiatives": len(blocked),
                "stale_or_unverified": len(stale_or_unverified),
                "broken_dependencies": len(broken_deps),
            },
            "executive_decisions": decisions,
            "blocked_initiatives": blocked,
            "stale_or_unverified": stale_or_unverified,
            "broken_dependencies": broken_deps,
            "markdown": markdown,
        }


def _render_exception_markdown(
    *,
    source: dict[str, Any],
    stale_days: int,
    decisions: list[dict[str, Any]],
    blocked: list[dict[str, Any]],
    stale_or_unverified: list[dict[str, Any]],
    broken_deps: list[dict[str, Any]],
) -> str:
    lines = ["# Management-by-Exception Portfolio Report", ""]
    if source["status"] != "ok":
        lines.append(f"Source unavailable: {source.get('detail') or source['status']}")
        return "\n".join(lines)

    lines.append(
        f"- Source: `{source['path']}` (reconciled `{source.get('reconciliation_date') or 'unknown'}`)"
    )
    lines.append(
        f"- Decisions: **{len(decisions)}** | Blocked/With blockers: **{len(blocked)}** | "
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
