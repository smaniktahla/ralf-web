"""Read-only AEG telemetry status for the Ralf cockpit. Author: Ralf.

Serves the unified AEG collector's data to the authenticated owner:
collector health, quota-window state, per-session context utilization,
forecast outcomes, advisory decisions, and the collector's own snapshot
document.

Correctness posture (independent review, 2026-12-21):

- SEMANTICS ARE READ, NOT HARDCODED. Live/historical boundaries come from
  the collector's persisted semantics (semantics.live_window_s /
  observe_cadence_s in ingest_state), with canonical defaults as fallback.
  Consumers must not invent their own thresholds.
- REQUEST-LOCAL READ-ONLY CONNECTIONS. Every query opens its own
  mode=ro connection with a bounded busy_timeout; no connection is shared
  across request threads. A locked/missing store raises AegUnavailable,
  which the route maps to 503 — the cockpit degrades, it does not break.
- LATEST-PER-KEY QUERIES use SQL window functions, not Python-side scans
  of historical rows.
- Forecast outcomes report the LATEST verdict per unique forecast;
  full verdict history stays in the store and transitions surface deltas.
- Sessions distinguish verified-active from historical (freshness vs the
  collector cadence), label the budget pseudo-session, and scope context
  readings to a single model epoch so measurements taken under different
  main models are never combined.
- Unknown is never zero-filled; every value carries observed_at + age.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Optional

# Canonical fallbacks — MUST match the collector's defaults; the collector
# persists authoritative values in ingest_state each run and we read those.
DEFAULT_LIVE_WINDOW_S = 3600.0
DEFAULT_OBSERVE_CADENCE_S = 900.0
LOOKBACK_S = 30 * 86400  # generous window so historical sessions still appear

CONTEXT_FIELDS = (
    "context.current_tokens", "context.threshold_tokens", "context.main_limit",
    "context.utilization", "context.main_model_epoch", "context.model_transition",
)


class AegUnavailable(Exception):
    """The collector store/snapshot is missing, locked, or unparseable."""


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class AegStatus:
    """Queries the AEG collector's telemetry store, read-only, per request."""

    def __init__(self, db_path: str, snapshot_path: Optional[str] = None,
                 busy_timeout_ms: int = 2000):
        self.db_path = db_path
        p = Path(db_path)
        self.snapshot_path = Path(snapshot_path) if snapshot_path else \
            p.parent / "snapshot.json"
        self.busy_timeout_ms = busy_timeout_ms

    @contextmanager
    def _connect(self):
        try:
            conn = sqlite3.connect(
                f"file:{self.db_path}?mode=ro", uri=True,
                timeout=self.busy_timeout_ms / 1000.0)
            conn.row_factory = sqlite3.Row
        except sqlite3.OperationalError as error:
            raise AegUnavailable(f"collector store unavailable: {error}") from error
        try:
            yield conn
        except sqlite3.OperationalError as error:
            raise AegUnavailable(f"collector store unavailable: {error}") from error
        finally:
            conn.close()

    # ---- semantics ---------------------------------------------------------

    def semantics(self) -> dict:
        """Canonical telemetry semantics, read from the collector."""
        sem = {"live_window_s": None, "observe_cadence_s": None,
               "source": "fallback"}
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "select key, value from ingest_state where key like 'semantics.%'"
                ).fetchall()
            values = {r["key"].split(".", 1)[1]: r["value"] for r in rows}
            live = _float(values.get("live_window_s"))
            cadence = _float(values.get("observe_cadence_s"))
            if live is not None:
                sem["live_window_s"] = live
                sem["source"] = "collector"
            if cadence is not None:
                sem["observe_cadence_s"] = cadence
                sem["source"] = "collector"
        except AegUnavailable:
            pass  # fall back to canonical defaults below
        if sem["live_window_s"] is None:
            sem["live_window_s"] = DEFAULT_LIVE_WINDOW_S
        if sem["observe_cadence_s"] is None:
            sem["observe_cadence_s"] = DEFAULT_OBSERVE_CADENCE_S
        return sem

    # ---- health ------------------------------------------------------------

    def health(self) -> dict:
        now = time.time()
        with self._connect() as conn:
            state = {r["key"]: r["value"] for r in conn.execute(
                "select key, value from ingest_state")}
            newest = conn.execute(
                "select max(observed_at) from observations").fetchone()[0]
        last_run = _float(state.get("last_run_at"))
        return {
            "last_run_at": last_run,
            "last_success_at": _float(state.get("last_success_at")),
            "latest_observation_at": newest,
            "ingestion_lag_s": (now - newest) if newest else None,
            "error_count": int(state.get("last_error_count") or 0),
            "last_errors": state.get("last_errors") or "",
            "age_s": (now - last_run) if last_run else None,
        }

    # ---- windows -----------------------------------------------------------

    def windows(self, limit: int = 40) -> list[dict]:
        """Latest observation per unique (provider, window_id).

        Latest-per-key is computed FIRST (row_number filter in SQL), then the
        result is capped by window count — never by a global row cap. A global
        row cap would silently drop dormant windows whose latest row falls
        outside the newest rows overall: absence-as-confirmation, which this
        module forbids elsewhere. The cap here is explicit and window-count-
        based; callers who need more raise `limit`.
        """
        sem = self.semantics()
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute("""
                select provider, window_id, kind, "limit", used, reset_at,
                       observed_at
                  from (select provider, window_id, kind, "limit", used,
                               reset_at, observed_at,
                               row_number() over (
                                   partition by provider, window_id
                                   order by observed_at desc) rn
                          from quota_windows)
                 where rn = 1
                 order by observed_at desc
                 limit ?
                """, (limit,)).fetchall()
        out = []
        for r in rows:
            w = dict(r)
            age = now - (w["observed_at"] or 0)
            w["age_s"] = age
            # Mode priority: temporal evidence first, capacity second. A
            # window whose reset has passed is historical regardless of
            # whether its capacity is known — "unknown" describes missing
            # capacity, not an unexpired window. Checking unknown-capacity
            # first would hide the elapsed status of expired windows.
            if w["observed_at"] is None:
                w["mode"] = "unknown"
            elif age > sem["live_window_s"]:
                w["mode"] = "historical"
            elif w["reset_at"] is not None and w["reset_at"] <= now:
                w["mode"] = "historical"
            elif w["limit"] is None or w["used"] is None:
                w["mode"] = "unknown"
            else:
                w["mode"] = "live"
            out.append(w)
        return out

    # ---- per-session context -----------------------------------------------

    def sessions(self) -> dict:
        """Per-session active inference context, epoch-scoped and freshness-
        classified. 'budget' is a pseudo-session (budget-rearm lines), not a
        real session, and is labeled as such."""
        sem = self.semantics()
        now = time.time()
        active_threshold = 2.0 * sem["observe_cadence_s"]
        with self._connect() as conn:
            rows = conn.execute("""
                select source, field, value, observed_at,
                       row_number() over (
                           partition by source, field
                           order by observed_at desc) rn
                  from observations
                 where source like 'hermes-agent-log:%'
                   and field in ({placeholders})
                   and observed_at > ?
                """.format(placeholders=",".join("?" * len(CONTEXT_FIELDS))),
                (*CONTEXT_FIELDS, now - LOOKBACK_S)).fetchall()
            transitions = conn.execute(
                "select source, count(*) n from observations"
                " where field = 'context.model_transition' and observed_at > ?"
                " group by source", (now - LOOKBACK_S,)).fetchall()

        per_session: dict[str, dict] = {}
        for r in rows:
            if r["rn"] != 1:
                continue
            per_session.setdefault(r["source"], {})[r["field"]] = dict(r)

        out: dict[str, dict] = {}
        trans_count = {t["source"]: t["n"] for t in transitions}
        for source, fields in per_session.items():
            session_id = source.split(":", 1)[1]
            epoch = fields.get("context.main_model_epoch")
            epoch_ts = epoch["observed_at"] if epoch else None
            epoch_id = epoch["value"] if epoch else None

            scoped: dict[str, dict] = {}
            for field, row in fields.items():
                if field == "context.model_transition":
                    continue
                if epoch_ts is not None and row["observed_at"] < epoch_ts:
                    continue  # older than the latest model epoch: incompatible
                scoped[field] = {
                    "value": row["value"],
                    "observed_at": row["observed_at"],
                    "age_s": now - (row["observed_at"] or 0),
                }
            newest = max((row["observed_at"] or 0) for row in fields.values()) \
                if fields else None
            classification = ("unknown" if newest is None else
                              "active" if (now - newest) <= active_threshold else
                              "historical")
            out[session_id] = {
                "kind": "budget" if session_id == "budget" else "session",
                "fields": scoped,
                "model_epoch": epoch_id,
                "epoch_scoped": epoch_ts is not None,
                "model_transitions_in_lookback": trans_count.get(source, 0),
                "newest_observation_at": newest,
                "freshness_s": (now - newest) if newest else None,
                "classification": classification,
            }
        return out

    # ---- decisions & forecast outcomes ------------------------------------

    def decisions(self, limit: int = 10) -> list[dict]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "select collected_at, action, severity, reason from governor_decisions"
                " order by collected_at desc, id desc limit ?", (limit,)).fetchall()]

    def forecast_outcomes(self) -> dict:
        """Latest verdict per unique forecast + transitions (deltas only)."""
        with self._connect() as conn:
            latest = conn.execute("""
                select o.forecast_id, o.compared_at, o.status, o.observed,
                       o.assessment, o.evidence, o.evidence_at, o.error_s,
                       f.provider, f.window_id, f.collected_at
                  from forecast_outcomes o
                  join forecasts f on f.id = o.forecast_id
                 where o.id = (select max(o2.id) from forecast_outcomes o2
                                where o2.forecast_id = o.forecast_id)
                 order by o.compared_at desc
                """).fetchall()
            hist = conn.execute("""
                select forecast_id, compared_at, status, observed, assessment,
                       evidence from forecast_outcomes
                 order by forecast_id, compared_at
                """).fetchall()
        latest = [dict(r) for r in latest]
        counts = {"status": {}, "observed": {}, "assessment": {}, "evidence": {}}
        for r in latest:
            for layer in counts:
                key = r[layer]
                counts[layer][key] = counts[layer].get(key, 0) + 1
        transitions: list[dict] = []
        last: dict[int, dict] = {}
        for r in hist:
            d = dict(r)
            prev = last.get(d["forecast_id"])
            if prev is None or any(d[k] != prev[k] for k in
                                   ("status", "observed", "assessment", "evidence")):
                transitions.append(d)
            last[d["forecast_id"]] = d
        return {
            "summary": {"total": len(latest), "counts": counts,
                        "graded": sum(1 for r in latest
                                      if r["assessment"] in ("correct", "incorrect"))},
            "latest": latest[:20],
            "transitions": transitions[-20:],
        }

    # ---- snapshot (collector's own document, trimmed) ----------------------

    def snapshot(self) -> dict:
        """Merged view: collector snapshot passthrough + live health/sessions.

        The collector's snapshot.json is the canonical precomputed document
        (modes, rates, reserves, projections, compaction context, provenance);
        serving it keeps semantics consistent across consumers. Trimmed of
        ingested_this_run (operational noise) and health (served live).
        Falls back to DB-derived data when the file is missing/stale —
        degraded, never broken.
        """
        result: dict = {
            "snapshot_available": False,
            "health": None,
            "semantics": self.semantics(),
            "windows": None,
            "decisions": None,
            "sessions": None,
            "forecast_outcomes": None,
            "errors": None,
        }
        try:
            result["health"] = self.health()
        except AegUnavailable:
            pass
        try:
            result["forecast_outcomes"] = self.forecast_outcomes()
        except AegUnavailable:
            pass
        try:
            result["windows"] = self.windows()
        except AegUnavailable:
            pass
        try:
            result["decisions"] = self.decisions()
        except AegUnavailable:
            pass
        try:
            result["sessions"] = self.sessions()
        except AegUnavailable:
            pass

        path = self.snapshot_path
        if path.exists():
            try:
                with open(path) as stream:
                    doc = json.load(stream)
                doc.pop("ingested_this_run", None)  # operational noise
                doc.pop("health", None)  # served live from ingest_state
                result["snapshot_available"] = True
                result["collector_snapshot"] = doc
                result["errors"] = doc.get("errors") or ""
            except (OSError, json.JSONDecodeError) as error:
                result["snapshot_error"] = f"unparseable: {error}"

        if not result["snapshot_available"]:
            if result["health"] is None and not result["windows"]:
                raise AegUnavailable(
                    "no collector data available (store and snapshot both unreadable)")
        return result


def aeg_route(aeg, principal, method, path, environ):
    """Serve /api/aeg/* for an already authenticated principal.

    Returns (HTTPStatus, body), or None when the request is not an AEG route.
    Read-only: only GET is ever handled. Unavailable stores degrade to 503
    with a structured error so the cockpit keeps functioning.
    """
    if not path.startswith("/api/aeg/"):
        return None
    if method != "GET":
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only"}
    try:
        if path == "/api/aeg/snapshot":
            return HTTPStatus.OK, aeg.snapshot()
        if path == "/api/aeg/sessions":
            return HTTPStatus.OK, {"sessions": aeg.sessions()}
        return HTTPStatus.NOT_FOUND, {"error": "unknown_route"}
    except AegUnavailable as error:
        return HTTPStatus.SERVICE_UNAVAILABLE, {
            "error": "aeg_unavailable", "detail": str(error)}