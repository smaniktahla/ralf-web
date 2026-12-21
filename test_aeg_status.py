"""Read-only AEG status tests. Author: Ralf.

Uses a synthetic telemetry store built to the collector's schema; no real
collector data is touched.
"""

import os
import sqlite3
import tempfile
import time
import unittest
from http import HTTPStatus

from aeg_status import AegStatus, aeg_route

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
            create table forecast_outcomes(
                id integer primary key autoincrement, forecast_id integer not null,
                compared_at real not null, outcome text not null,
                evidence_at real, evidence_detail text not null default '{}',
                error_s real);
            create table ingest_state(key text primary key, value text not null);
        """)
        # health state
        db.execute("insert into ingest_state values('last_run_at', ?)", (NOW - 60,))
        db.execute("insert into ingest_state values('last_success_at', ?)", (NOW - 60,))
        db.execute("insert into ingest_state values('last_error_count', '0')")
        db.execute("insert into ingest_state values('last_errors', '')")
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
        # context observations for two sessions; latest per field wins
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
        # decisions + outcomes
        db.execute(
            "insert into governor_decisions(collected_at, action, severity, reason)"
            " values(?,?,?,?)", (NOW - 30, "alert_projected_exhaustion", 1, "test"))
        db.execute(
            "insert into forecast_outcomes(forecast_id, compared_at, outcome)"
            " values(?,?,?)", (1, NOW - 10, "reset_confirmed"))
        db.execute(
            "insert into forecast_outcomes(forecast_id, compared_at, outcome)"
            " values(?,?,?)", (2, NOW - 10, "no_evidence"))
        db.commit()
        db.close()
        self.aeg = AegStatus(self.path)

    def tearDown(self):
        self.aeg._db.close()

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

    def test_window_modes(self):
        modes = {w["window_id"]: w["mode"] for w in self.aeg.windows()}
        self.assertEqual(modes["w-live"], "live")
        self.assertEqual(modes["w-old"], "historical")
        self.assertEqual(modes["w-unknown"], "unknown")

    def test_sessions_latest_per_field_and_grouping(self):
        sessions = self.aeg.sessions()
        self.assertEqual(set(sessions), {"sess-a", "sess-b"})
        a = sessions["sess-a"]["fields"]
        self.assertEqual(a["context.current_tokens"]["value"], 250000.0)
        self.assertEqual(a["context.threshold_tokens"]["value"], 320000.0)
        self.assertAlmostEqual(a["context.utilization"]["value"], 0.78)
        self.assertAlmostEqual(a["context.current_tokens"]["age_s"], 100, delta=2)

    def test_route_snapshot_and_sessions(self):
        snap = aeg_route(self.aeg, "developer", "GET", "/api/aeg/snapshot", {})
        self.assertEqual(snap[0], HTTPStatus.OK)
        self.assertIn("health", snap[1])
        self.assertIn("windows", snap[1])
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

    def test_store_is_opened_read_only(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.aeg._db.execute(
                "insert into ingest_state(key, value) values('x', 'y')")


if __name__ == "__main__":
    unittest.main()