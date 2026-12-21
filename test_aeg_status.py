"""Read-only AEG status tests. Author: Ralf.

Uses a synthetic telemetry store built to the collector's schema; no real
collector data is touched.
"""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from http import HTTPStatus

from aeg_status import (AegStatus, AegUnavailable, DEFAULT_LIVE_WINDOW_S,
                        DEFAULT_OBSERVE_CADENCE_S, aeg_route)

NOW = time.time()  # live reference: ages/modes must be relative to actual now


class TestAegStatus(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "telemetry.db")
        db = sqlite3.connect(self.path)
        db.executescript("""
            create table observations(
                id integer primary key autoincrement, source text not null,
                field text not null, value real, unit text,
                observed_at real not null, confidence real, availability text,
                ingested_at real not null);
            create table quota_windows(
                id integer primary key autoincrement, provider text not null,
                window_id text not null, kind text not null, "limit" real,
                used real, reset_at real, pool text,
                observed_at real not null, ingested_at real not null);
            create table governor_decisions(
                id integer primary key autoincrement, collected_at real not null,
                action text not null, severity integer not null, reason text not null,
                details text not null default '{}');
            create table forecasts(
                id integer primary key autoincrement, collected_at real not null,
                provider text not null, window_id text not null, kind text not null,
                utilization real, time_to_exhaustion_s real,
                resets_before_exhaustion integer, mode text not null, rate real,
                predicted_exhaustion_at real, reset_at real,
                unique(collected_at, provider, window_id) on conflict ignore);
            create table forecast_outcomes(
                id integer primary key autoincrement, forecast_id integer not null,
                compared_at real not null, outcome text not null,
                status text not null default 'evaluated',
                observed text not null default 'nothing_observed',
                assessment text not null default 'undecidable',
                evidence text not null default 'insufficient',
                evidence_at real, evidence_detail text not null default '{}',
                error_s real,
                unique(forecast_id, compared_at) on conflict ignore);
            create table ingest_state(key text primary key, value text not null);
        """)
        # health state
        db.execute("insert into ingest_state values('last_run_at', ?)", (NOW - 60,))
        db.execute("insert into ingest_state values('last_success_at', ?)", (NOW - 60,))
        db.execute("insert into ingest_state values('last_error_count', '0')")
        db.execute("insert into ingest_state values('last_errors', '')")
        # semantics: non-default values so we can prove they are READ
        db.execute("insert into ingest_state values('semantics.live_window_s', '7200')")
        db.execute("insert into ingest_state values('semantics.observe_cadence_s', '600')")
        db.execute("insert into ingest_state values('semantics.schema_version', '2')")
        # windows: one live, one historical, one unknown-capacity
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit", used,'
            ' reset_at, observed_at, ingested_at)'
            " values('codex', 'w-live', '5h', 100, 42, ?, ?, ?)",
            (NOW + 3600, NOW - 100, NOW - 100))
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit", used,'
            ' reset_at, observed_at, ingested_at)'
            " values('codex', 'w-old', '5h', 100, 9, ?, ?, ?)",
            (NOW - 999999, NOW - 200000, NOW - 200000))
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit", used,'
            ' reset_at, observed_at, ingested_at)'
            " values('claude', 'w-unknown', '5h', NULL, NULL, ?, ?, ?)",
            (NOW + 3600, NOW - 10, NOW - 10))
        # context observations for two sessions; latest per field wins.
        # sess-b is recent enough to count as ACTIVE under the collector's
        # 10-minute cadence (2*600s = 1200s); sess-a's latest field is 100s old
        # (active); we also add an epoch observation to sess-a.
        for session, current, threshold, util, age in (
                ("sess-a", 250000.0, 320000.0, 0.78, 100),
                ("sess-b", 95000.0, 245760.0, 0.39, 500)):
            db.execute(
                "insert into observations(source, field, value, observed_at,"
                " ingested_at) values(?,?,?,?,?)",
                (f"hermes-agent-log:{session}", "context.current_tokens",
                 current, NOW - age, NOW))
            db.execute(
                "insert into observations(source, field, value, observed_at,"
                " ingested_at) values(?,?,?,?,?)",
                (f"hermes-agent-log:{session}", "context.threshold_tokens",
                 threshold, NOW - age, NOW))
            db.execute(
                "insert into observations(source, field, value, observed_at,"
                " ingested_at) values(?,?,?,?,?)",
                (f"hermes-agent-log:{session}", "context.utilization",
                 util, NOW - age, NOW))
        # older value for sess-a must lose to the newer one above
        db.execute(
            "insert into observations(source, field, value, observed_at,"
            " ingested_at) values(?,?,?,?,?)",
            ("hermes-agent-log:sess-a", "context.current_tokens",
             100000.0, NOW - 5000, NOW))
        # epoch observation for sess-a (model identity)
        db.execute(
            "insert into observations(source, field, value, observed_at,"
            " ingested_at) values(?,?,?,?,?)",
            ("hermes-agent-log:sess-a", "context.main_model_epoch",
             12345.0, NOW - 100, NOW))
        # stale reading BEFORE the epoch for sess-b (must be dropped as
        # incompatible once an epoch exists) — sess-b has no epoch row, so
        # its fields are all kept but flagged epoch_scoped=False
        db.execute(
            "insert into observations(source, field, value, observed_at,"
            " ingested_at) values(?,?,?,?,?)",
            ("hermes-agent-log:sess-b", "context.current_tokens",
             1.0, NOW - 50000, NOW))
        # budget pseudo-session
        db.execute(
            "insert into observations(source, field, value, observed_at,"
            " ingested_at) values(?,?,?,?,?)",
            ("hermes-agent-log:budget", "context.utilization",
             0.5, NOW - 30, NOW))
        # decisions + outcomes (layered)
        db.execute(
            "insert into governor_decisions(collected_at, action, severity, reason)"
            " values(?,?,?,?)", (NOW - 30, "alert_projected_exhaustion", 1, "test"))
        db.execute(
            "insert into forecasts(collected_at, provider, window_id, kind,"
            " mode) values(?,?,?,?,?)",
            (NOW - 100, "codex", "w-live", "5h", "live"))
        db.execute(
            "insert into forecasts(collected_at, provider, window_id, kind,"
            " mode) values(?,?,?,?,?)",
            (NOW - 100, "claude", "w-unknown", "5h", "live"))
        db.execute(
            "insert into forecast_outcomes(forecast_id, compared_at, outcome,"
            " status, observed, assessment, evidence) values(?,?,?,?,?,?,?)",
            (1, NOW - 10, "reset_confirmed", "evaluated", "reset_confirmed",
             "undecidable", "insufficient"))
        # second verdict for forecast 1 — latest must win
        db.execute(
            "insert into forecast_outcomes(forecast_id, compared_at, outcome,"
            " status, observed, assessment, evidence) values(?,?,?,?,?,?,?)",
            (1, NOW - 5, "exhaustion_confirmed", "evaluated", "exhaustion_confirmed",
             "correct", "sufficient"))
        # forecast 2: single unevidenced verdict
        db.execute(
            "insert into forecast_outcomes(forecast_id, compared_at, outcome,"
            " status, observed, assessment, evidence) values(?,?,?,?,?,?,?)",
            (2, NOW - 10, "no_evidence", "evaluated", "nothing_observed",
             "undecidable", "insufficient"))
        db.commit()
        db.close()
        self.aeg = AegStatus(self.path)

    def tearDown(self):
        pass

    # ---- health ------------------------------------------------------------

    def test_health_reads_ingest_state(self):
        h = self.aeg.health()
        # ingest_state.value has TEXT affinity: SQLite versions differ in how
        # many digits they keep when converting the float (3.45.1 truncates to
        # 15 significant digits). Assert a timestamp-appropriate tolerance,
        # not bit-exact equality — this test verifies health() reads the right
        # state, not SQLite's float formatting.
        self.assertAlmostEqual(h["last_run_at"], NOW - 60, delta=1e-3)
        self.assertEqual(h["error_count"], 0)
        self.assertIsNotNone(h["ingestion_lag_s"])

    # ---- semantics ---------------------------------------------------------

    def test_semantics_read_from_collector_not_hardcoded(self):
        sem = self.aeg.semantics()
        self.assertEqual(sem["live_window_s"], 7200.0)
        self.assertEqual(sem["observe_cadence_s"], 600.0)
        self.assertEqual(sem["source"], "collector")

    def test_semantics_fallback_when_unavailable(self):
        aeg = AegStatus(os.path.join(self.tmp, "missing.db"),
                        busy_timeout_ms=50)
        sem = aeg.semantics()
        self.assertEqual(sem["live_window_s"], DEFAULT_LIVE_WINDOW_S)
        self.assertEqual(sem["observe_cadence_s"], DEFAULT_OBSERVE_CADENCE_S)
        self.assertEqual(sem["source"], "fallback")

    def test_window_mode_uses_collector_semantics(self):
        # a window observed 90 minutes ago: historical under the collector's
        # 7200s live window, but LIVE under the old hardcoded 24h rule
        self.tmp2 = tempfile.mkdtemp()
        path2 = os.path.join(self.tmp2, "t2.db")
        db = sqlite3.connect(path2)
        db.executescript("""
            create table ingest_state(key text primary key, value text not null);
            create table quota_windows(
                id integer primary key autoincrement, provider text not null,
                window_id text not null, kind text not null, "limit" real,
                used real, reset_at real, pool text,
                observed_at real not null, ingested_at real not null);
        """)
        db.execute("insert into ingest_state values('semantics.live_window_s', '3600')")
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit", used,'
            ' reset_at, observed_at, ingested_at)'
            " values('codex', 'w-90m', '5h', 100, 1, ?, ?, ?)",
            (NOW + 3600, NOW - 5400, NOW - 5400))  # 90 minutes old
        db.commit()
        db.close()
        aeg2 = AegStatus(path2)
        modes = {w["window_id"]: w["mode"] for w in aeg2.windows()}
        self.assertEqual(modes["w-90m"], "historical")

    # ---- windows -----------------------------------------------------------

    def test_window_modes(self):
        modes = {w["window_id"]: w["mode"] for w in self.aeg.windows()}
        self.assertEqual(modes["w-live"], "live")
        self.assertEqual(modes["w-old"], "historical")
        self.assertEqual(modes["w-unknown"], "unknown")

    def test_windows_latest_per_key_no_duplicates(self):
        # insert an older observation for w-live; latest-per-window must win
        db = sqlite3.connect(self.path)
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit", used,'
            ' reset_at, observed_at, ingested_at)'
            " values('codex', 'w-live', '5h', 100, 1, ?, ?, ?)",
            (NOW + 3600, NOW - 100000, NOW - 100000))
        db.commit()
        db.close()
        ids = [w["window_id"] for w in self.aeg.windows(limit=50)]
        self.assertEqual(len(ids), len(set(ids)))
        live = [w for w in self.aeg.windows() if w["window_id"] == "w-live"][0]
        self.assertEqual(live["used"], 42)  # the newer observation, not 1

    def test_windows_dormant_window_not_dropped_by_row_cap(self):
        """Regression: a global row cap (limit N ordered by observed_at) would
        silently drop a dormant window whose latest row falls outside the
        newest rows overall — absence-as-confirmation. Latest-per-key must be
        computed first; the cap applies to window count, not raw rows."""
        db = sqlite3.connect(self.path)
        # 600 newer rows from a busy window push any older row out of a
        # global top-500 cap
        for i in range(600):
            db.execute(
                'insert into quota_windows(provider, window_id, kind, "limit",'
                ' used, reset_at, observed_at, ingested_at)'
                " values('busy', 'w-busy', '5h', 100, ?, ?, ?, ?)",
                (float(i), NOW + 3600, NOW - i, NOW - i))
        # dormant window: last observed long before all of the above
        db.execute(
            'insert into quota_windows(provider, window_id, kind, "limit",'
            ' used, reset_at, observed_at, ingested_at)'
            " values('dormant', 'w-dormant', '5h', 100, 5, ?, ?, ?)",
            (NOW - 500000, NOW - 600000, NOW - 600000))
        db.commit()
        db.close()
        windows = self.aeg.windows(limit=500)
        ids = {w["window_id"] for w in windows}
        self.assertIn("w-dormant", ids)
        dormant = [w for w in windows if w["window_id"] == "w-dormant"][0]
        self.assertEqual(dormant["mode"], "historical")  # surfaced, not vanished
        self.assertIn("w-live", ids)  # existing windows still present

    # ---- sessions ----------------------------------------------------------

    def test_sessions_latest_per_field_and_grouping(self):
        sessions = self.aeg.sessions()
        self.assertEqual(set(sessions), {"sess-a", "sess-b", "budget"})
        a = sessions["sess-a"]["fields"]
        self.assertEqual(a["context.current_tokens"]["value"], 250000.0)
        self.assertEqual(a["context.threshold_tokens"]["value"], 320000.0)
        self.assertAlmostEqual(a["context.utilization"]["value"], 0.78)
        self.assertAlmostEqual(a["context.current_tokens"]["age_s"], 100, delta=2)

    def test_sessions_freshness_classification(self):
        sessions = self.aeg.sessions()
        # collector cadence 600s -> active threshold 1200s
        self.assertEqual(sessions["sess-a"]["classification"], "active")
        self.assertEqual(sessions["sess-b"]["classification"], "active")
        self.assertEqual(sessions["sess-a"]["kind"], "session")
        self.assertEqual(sessions["budget"]["kind"], "budget")

    def test_sessions_epoch_scoping(self):
        sessions = self.aeg.sessions()
        self.assertTrue(sessions["sess-a"]["epoch_scoped"])
        self.assertEqual(sessions["sess-a"]["model_epoch"], 12345.0)
        self.assertFalse(sessions["sess-b"]["epoch_scoped"])
        self.assertIsNone(sessions["sess-b"]["model_epoch"])

    # ---- forecast outcomes -------------------------------------------------

    def test_forecast_outcomes_latest_per_forecast(self):
        fo = self.aeg.forecast_outcomes()
        self.assertEqual(fo["summary"]["total"], 2)
        # forecast 1 has two verdicts; only the latest counts
        latest = {r["forecast_id"]: r for r in fo["latest"]}
        self.assertEqual(latest[1]["observed"], "exhaustion_confirmed")
        self.assertEqual(latest[1]["assessment"], "correct")
        self.assertEqual(latest[2]["observed"], "nothing_observed")
        self.assertEqual(fo["summary"]["counts"]["observed"]["exhaustion_confirmed"], 1)

    def test_forecast_outcome_transitions(self):
        fo = self.aeg.forecast_outcomes()
        # forecast 1: initial verdict + one change; forecast 2: initial only
        f1 = [t for t in fo["transitions"] if t["forecast_id"] == 1]
        self.assertEqual(len(f1), 2)

    # ---- snapshot passthrough ----------------------------------------------

    def test_snapshot_passthrough_and_trim(self):
        snap_path = os.path.join(self.tmp, "snapshot.json")
        with open(snap_path, "w") as stream:
            import json
            json.dump({
                "schema_version": 2,
                "rates": {"codex": {"rate": 1.2}},
                "reserves": {"continuity": 100},
                "ingested_this_run": {"file": 999},
                "health": {"stale": True},
                "errors": "",
            }, stream)
        aeg = AegStatus(self.path, snapshot_path=snap_path)
        snap = aeg.snapshot()
        self.assertTrue(snap["snapshot_available"])
        doc = snap["collector_snapshot"]
        self.assertIn("rates", doc)
        self.assertIn("reserves", doc)
        self.assertNotIn("ingested_this_run", doc)  # operational noise trimmed
        self.assertNotIn("health", doc)  # served live instead
        self.assertIn("health", snap)  # live health present
        self.assertEqual(snap["errors"], "")

    def test_snapshot_degrades_when_missing(self):
        snap = self.aeg.snapshot()  # no snapshot.json next to the store
        self.assertFalse(snap["snapshot_available"])
        self.assertIsNotNone(snap["health"])  # DB fallback still works
        self.assertIsNotNone(snap["windows"])

    # ---- routes ------------------------------------------------------------

    def test_route_snapshot_and_sessions(self):
        snap = aeg_route(self.aeg, "developer", "GET", "/api/aeg/snapshot", {})
        self.assertEqual(snap[0], HTTPStatus.OK)
        self.assertIn("health", snap[1])
        self.assertIn("windows", snap[1])
        self.assertIn("forecast_outcomes", snap[1])
        sess = aeg_route(self.aeg, "developer", "GET", "/api/aeg/sessions", {})
        self.assertEqual(sess[0], HTTPStatus.OK)
        self.assertIn("sess-a", sess[1]["sessions"])

    def test_route_rejects_non_get_and_unknown_paths(self):
        self.assertEqual(
            aeg_route(self.aeg, "developer", "POST", "/api/aeg/snapshot", {})[0],
            HTTPStatus.METHOD_NOT_ALLOWED)
        self.assertEqual(
            aeg_route(self.aeg, "developer", "GET", "/api/aeg/other", {})[0],
            HTTPStatus.NOT_FOUND)
        # non-AEG paths return None (fall through to other subsystems)
        self.assertIsNone(
            aeg_route(self.aeg, "developer", "GET", "/api/conversations", {}))

    def test_route_degrades_503_when_store_unavailable(self):
        aeg = AegStatus(os.path.join(self.tmp, "missing.db"), busy_timeout_ms=50)
        status, body = aeg_route(aeg, "developer", "GET", "/api/aeg/snapshot", {})
        self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(body["error"], "aeg_unavailable")

    # ---- concurrency ---------------------------------------------------------

    def test_concurrent_readers_do_not_block_or_corrupt(self):
        # hammer reads from several threads while a separate connection
        # commits writes; every read must succeed and see consistent state
        errors: list = []
        stop = threading.Event()

        def writer():
            db = sqlite3.connect(self.path)
            try:
                for i in range(60):
                    db.execute(
                        "insert into observations(source, field, value,"
                        " observed_at, ingested_at) values(?,?,?,?,?)",
                        (f"hermes-agent-log:load-{i}", "context.utilization",
                         float(i) / 60, NOW, NOW))
                    db.commit()
                    time.sleep(0.01)
            except Exception as e:  # noqa: BLE001
                errors.append(("writer", e))
            finally:
                db.close()

        def reader():
            aeg = AegStatus(self.path, busy_timeout_ms=2000)
            try:
                for _ in range(120):
                    aeg.sessions()
                    time.sleep(0.005)
            except Exception as e:  # noqa: BLE001
                errors.append(("reader", e))

        threads = [threading.Thread(target=writer)]
        threads += [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()