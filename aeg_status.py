"""Read-only AEG telemetry status for the Ralf cockpit. Author: Ralf.

Serves the unified AEG collector's data to the authenticated owner:
collector health, quota-window state, recent advisory decisions,
forecast-vs-actual outcomes, and per-session context utilization.

Read-only by construction: the SQLite connection is opened mode=ro, so any
write attempt fails at the driver. No secrets, no new listeners, no writes
to the collector's store. Unknown capacity is reported as None and never
zero-filled; every value carries its observed_at so the UI can render age.
"""

from __future__ import annotations

import json
import sqlite3
import time
from http import HTTPStatus

LIVE_WINDOW_SECONDS = 24 * 3600  # matches the collector's rate window


class AegStatus:
    """Queries the AEG collector's telemetry store, read-only."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._db = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row

    # ---- health -----------------------------------------------------------
    def health(self) -> dict:
        state = {r["key"]: r["value"] for r in
                 self._db.execute("select key, value from ingest_state")}
        now = time.time()
        last_run = _float(state.get("last_run_at"))
        last_success = _float(state.get("last_success_at"))
        newest = self._db.execute(
            "select max(observed_at) from observations").fetchone()[0]
        return {
            "last_run_at": last_run,
            "last_success_at": last_success,
            "latest_observation_at": newest,
            "ingestion_lag_s": (now - newest) if newest else None,
            "error_count": int(state.get("last_error_count") or 0),
            "last_errors": state.get("last_errors") or "",
            "age_s": (now - last_run) if last_run else None,
        }

    # ---- windows ----------------------------------------------------------
    def windows(self, limit: int = 40) -> list[dict]:
        now = time.time()
        rows = self._db.execute(
            'select provider, window_id, kind, "limit", used, reset_at,'
            ' observed_at from quota_windows order by observed_at desc'
            ' limit ?', (limit,)).fetchall()
        out = []
        for r in rows:
            w = dict(r)
            age = now - (w["observed_at"] or 0)
            w["age_s"] = age
            # Display-mode heuristic mirroring the snapshot builder: a window
            # is LIVE only if observed recently AND its reset is still ahead.
            if w["observed_at"] is None:
                w["mode"] = "unknown"
            elif age > LIVE_WINDOW_SECONDS:
                w["mode"] = "historical"
            elif w["reset_at"] is not None and w["reset_at"] <= now:
                w["mode"] = "historical"
            elif w["limit"] is None or w["used"] is None:
                w["mode"] = "unknown"
            else:
                w["mode"] = "live"
            out.append(w)
        return out

    # ---- decisions & forecast outcomes ------------------------------------
    def decisions(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "select collected_at, action, severity, reason from governor_decisions"
            " order by collected_at desc, id desc limit ?", (limit,)).fetchall()]

    def forecast_outcomes(self) -> dict:
        rows = self._db.execute(
            "select outcome, count(*) as n from forecast_outcomes"
            " group by outcome").fetchall()
        return {r["outcome"]: r["n"] for r in rows}

    # ---- per-session context ----------------------------------------------
    def sessions(self) -> dict:
        """Latest context telemetry per observed session (active inference).

        Source format is 'hermes-agent-log:<session-id>'. Fields are the
        context.* observations the collector extracts from agent.log.
        """
        now = time.time()
        rows = self._db.execute(
            "select source, field, value, observed_at from observations"
            " where source like 'hermes-agent-log:%' and field like 'context.%'"
            " order by observed_at desc").fetchall()
        sessions: dict[str, dict] = {}
        for r in rows:
            session = r["source"].split(":", 1)[1]
            entry = sessions.setdefault(session, {"fields": {}})
            field = r["field"]
            if field not in entry["fields"]:  # ordered desc: first wins = latest
                entry["fields"][field] = {
                    "value": r["value"],
                    "observed_at": r["observed_at"],
                    "age_s": now - (r["observed_at"] or 0),
                }
        return sessions

    def snapshot_summary(self) -> dict:
        return {
            "health": self.health(),
            "windows": self.windows(),
            "decisions": self.decisions(),
            "forecast_outcomes": self.forecast_outcomes(),
        }


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def aeg_route(aeg, principal, method, path, environ):
    """Serve /api/aeg/* for an already authenticated principal.

    Returns (HTTPStatus, body), or None when the request is not an AEG route.
    Read-only: only GET is ever handled.
    """
    if not path.startswith("/api/aeg/"):
        return None
    if method != "GET":
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only"}
    if path == "/api/aeg/snapshot":
        return HTTPStatus.OK, aeg.snapshot_summary()
    if path == "/api/aeg/sessions":
        return HTTPStatus.OK, {"sessions": aeg.sessions()}
    return HTTPStatus.NOT_FOUND, {"error": "unknown_route"}