"""Offline tests for the read-only Master Portfolio dashboard in Ralf Web.

Author: Antigravity (Workstream E — Master Portfolio Management).
All portfolio data and credentials are synthetic; no network calls are made.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cockpit_portfolio import PORTFOLIO_EXCEPTIONS_PATH, PORTFOLIO_PATH, Portfolio
from dev_web import PasswordSessions, Relay, Store, main, web_app
from test_dev_web import CHAT_KEY, PASSWORD, call, scripted

SAMPLE_YAML = """
schema_version: "1.0"
generated_at: "2026-12-10"
reconciliation_date: "2026-12-09"
portfolios:
  - id: commercial_products
    name: "Commercial Products"
    description: "External apps"
  - id: shared_ai_infrastructure
    name: "Shared AI Infrastructure"
    description: "Core AI"
  - id: nina_ecosystem
    name: "Nina Ecosystem"
    description: "Voice & home"
  - id: infrastructure_reliability
    name: "Infrastructure Reliability"
    description: "Ops"
initiatives:
  - id: AI-001
    name: "Dynamic Model Router"
    description: "Capability router and llama-swap lifecycle"
    strategic_objective: "Share local VRAM safely"
    portfolio: shared_ai_infrastructure
    priority: P0
    state: blocked
    verification_status: verified
    owner: Salil
    assigned_agent: Antigravity
    dependencies: []
    related_specs: ["experiments/local-inference/model-router/README.md"]
    atq_tasks:
      - id: "935fa5e7"
        status: active
        note: "Approve AI1 GPU window"
    repos_and_prs:
      - repo: "smaniktahla/design-specs"
        prs: ["#45 (merged)"]
        status: active
    milestones:
      - name: "Phase 2 GPU suite"
        state: blocked
        evidence: "Awaiting AI1 window"
    acceptance_criteria: ["Phase 2 GPU benchmarks complete"]
    blockers: ["Needs 60m AI1 GPU maintenance window"]
    next_action: "Run Phase 2 GPU suite inside approved window"
    last_verified: "2026-12-10"
    executive_decisions_required:
      - "Approve 60m AI1 V100 GPU window"

  - id: AI-002
    name: "Local Image Backend"
    description: "MOSS-Image vs sd-server bakeoff"
    strategic_objective: "Zero-cost local illustration backend"
    portfolio: shared_ai_infrastructure
    priority: P1
    state: blocked
    verification_status: verified
    owner: Salil
    assigned_agent: Antigravity
    dependencies: ["AI-001"]
    related_specs: []
    atq_tasks: []
    repos_and_prs: []
    milestones:
      - name: "V100 bakeoff"
        state: blocked
        evidence: "Gated on AI-001"
    acceptance_criteria: ["4-scene Barnaby storybook generated"]
    blockers: ["Gated on AI-001 window"]
    next_action: "Benchmark mossimage.cpp vs sd-server"
    last_verified: "2026-12-10"
    executive_decisions_required: []

  - id: NINA-004
    name: "Nina Storytime MVP"
    description: "Interactive children's primer"
    strategic_objective: "Local illustrated bedtime stories"
    portfolio: nina_ecosystem
    priority: P1
    state: active
    verification_status: verified
    owner: Salil
    assigned_agent: Claude
    dependencies: ["AI-002"]
    related_specs: []
    atq_tasks: []
    repos_and_prs:
      - repo: "smaniktahla/nina-stories"
        prs: ["#8 (merged)"]
        status: deployed
    milestones:
      - name: "Core loop deployed"
        state: completed
        evidence: "docker2:8930"
    acceptance_criteria: ["Cutover to local routed image backend"]
    blockers: []
    next_action: "Wire OpenAI-compat image endpoint after AI-002"
    last_verified: "2026-11-01"
    executive_decisions_required: []

  - id: INF-003
    name: "Wake-on-LAN Recovery"
    description: "Remote power-on automation"
    strategic_objective: "Recover hosts remotely"
    portfolio: infrastructure_reliability
    priority: P1
    state: idea
    verification_status: unverified
    owner: Salil
    assigned_agent: Unassigned
    dependencies: ["INF-MISSING"]
    related_specs: []
    atq_tasks: []
    repos_and_prs: []
    milestones:
      - name: "BIOS/NIC audit"
        state: pending
        evidence: "Not started"
    acceptance_criteria: ["NIC WoL audited"]
    blockers: []
    next_action: "Run ethtool audit"
    last_verified: null
    executive_decisions_required: []
"""


class PortfolioHarness:
    def __init__(self, db: Path, portfolio: Portfolio):
        self.store = Store(db)
        self.sessions = PasswordSessions(PASSWORD)
        self.calls: list = []
        self.app = web_app(
            self.store,
            Relay(self.store, scripted(("ok",), self.calls)),
            self.sessions.verify,
            self.sessions.login,
            portfolio=portfolio,
        )

    def login(self) -> str:
        status, headers, _ = call(self.app, "POST", "/api/login", {"password": PASSWORD})
        assert status == 200, status
        return headers["Set-Cookie"].split(";")[0].split("=", 1)[1]


class CockpitPortfolioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="ralf-portfolio-test-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name, "chat.sqlite3")
        self.yaml_file = Path(self.tmp.name, "master-portfolio.yaml")
        self.yaml_file.write_text(SAMPLE_YAML, encoding="utf-8")
        self.today = lambda: dt.date(2026, 12, 10)
        self.clock = lambda: 1_796_875_200.0

    def _harness(self, source_path: Path | None = None) -> PortfolioHarness:
        portfolio = Portfolio(source_path, clock=self.clock, today=self.today)
        return PortfolioHarness(self.db, portfolio)

    def test_requires_authenticated_session(self):
        h = self._harness(self.yaml_file)
        for path in (PORTFOLIO_PATH, PORTFOLIO_EXCEPTIONS_PATH):
            status, _, _ = call(h.app, "GET", path)
            self.assertEqual(status, 401)

    def test_read_only_routes_reject_mutations_with_405(self):
        h = self._harness(self.yaml_file)
        cookie = h.login()
        for path in (PORTFOLIO_PATH, PORTFOLIO_EXCEPTIONS_PATH):
            for method in ("POST", "PUT", "DELETE"):
                status, headers, raw = call(
                    h.app, method, path, body=b"not-json", cookie=cookie, content_type="text/plain"
                )
                self.assertEqual(status, 405, (method, path))
                self.assertEqual(headers.get("Allow"), "GET")
                self.assertEqual(json.loads(raw)["error"], "method_not_allowed")

    def test_snapshot_enriches_dependencies_staleness_and_summary(self):
        h = self._harness(self.yaml_file)
        cookie = h.login()
        status, _, raw = call(h.app, "GET", PORTFOLIO_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        data = json.loads(raw)

        self.assertEqual(data["source"]["status"], "ok")
        self.assertEqual(data["source"]["reconciliation_date"], "2026-12-09")
        self.assertEqual(data["summary"]["total"], 4)
        self.assertEqual(data["summary"]["filtered"], 4)
        self.assertEqual(data["summary"]["blocked_count"], 2)
        self.assertEqual(data["summary"]["decisions_count"], 1)
        # NINA-004 (2026-11-01 = 39d > 14d) + INF-003 (unverified/null) = 2 stale
        self.assertEqual(data["summary"]["stale_count"], 2)

        by_id = {x["id"]: x for x in data["initiatives"]}
        self.assertEqual(by_id["AI-001"]["dependents"], ["AI-002"])
        self.assertEqual(by_id["AI-002"]["dependents"], ["NINA-004"])
        self.assertFalse(by_id["AI-001"]["is_stale"])
        self.assertTrue(by_id["NINA-004"]["is_stale"])
        self.assertEqual(by_id["NINA-004"]["days_since_verified"], 39)
        self.assertEqual(by_id["INF-003"]["unresolved_dependencies"], ["INF-MISSING"])

        # Sorted P0 first, then P1 blocked, P1 active, P1 idea
        self.assertEqual([x["id"] for x in data["initiatives"]], ["AI-001", "AI-002", "NINA-004", "INF-003"])

    def test_filters_portfolio_state_priority_blockers_decisions_stale_and_search(self):
        h = self._harness(self.yaml_file)
        cookie = h.login()

        def ids(qs: str) -> list[str]:
            status, _, raw = call(h.app, "GET", PORTFOLIO_PATH, cookie=cookie, QUERY_STRING=qs)
            self.assertEqual(status, 200)
            return [x["id"] for x in json.loads(raw)["initiatives"]]

        self.assertEqual(ids("portfolio=shared_ai_infrastructure"), ["AI-001", "AI-002"])
        self.assertEqual(ids("state=active"), ["NINA-004"])
        self.assertEqual(ids("priority=P0"), ["AI-001"])
        self.assertEqual(ids("verification_status=unverified"), ["INF-003"])
        self.assertEqual(ids("only_blocked=1"), ["AI-001", "AI-002"])
        self.assertEqual(ids("only_decisions=true"), ["AI-001"])
        self.assertEqual(ids("only_stale=1"), ["NINA-004", "INF-003"])
        self.assertEqual(ids("only_stale=1&stale_days=45"), ["INF-003"])
        self.assertEqual(ids("q=storytime"), ["NINA-004"])
        self.assertEqual(ids("q=v100"), ["AI-001"])

    def test_exceptions_report_and_markdown(self):
        h = self._harness(self.yaml_file)
        cookie = h.login()
        status, _, raw = call(h.app, "GET", PORTFOLIO_EXCEPTIONS_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        report = json.loads(raw)

        self.assertEqual(report["counts"]["executive_decisions"], 1)
        self.assertEqual(report["counts"]["blocked_initiatives"], 2)
        self.assertEqual(report["counts"]["stale_or_unverified"], 2)
        self.assertEqual(report["counts"]["broken_dependencies"], 1)
        self.assertIn("# Management-by-Exception Portfolio Report", report["markdown"])
        self.assertIn("Approve 60m AI1 V100 GPU window", report["markdown"])
        self.assertIn("INF-MISSING", report["markdown"])

    def test_unconfigured_missing_and_invalid_sources_degrade_gracefully(self):
        # Unconfigured
        h0 = self._harness(None)
        c0 = h0.login()
        status, _, raw = call(h0.app, "GET", PORTFOLIO_PATH, cookie=c0)
        self.assertEqual(status, 200)
        d0 = json.loads(raw)
        self.assertEqual(d0["source"]["status"], "unavailable")
        self.assertEqual(d0["initiatives"], [])

        # Missing file
        h1 = self._harness(Path(self.tmp.name, "missing.yaml"))
        c1 = h1.login()
        status, _, raw = call(h1.app, "GET", PORTFOLIO_PATH, cookie=c1)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["source"]["status"], "unavailable")

        # Invalid YAML
        bad = Path(self.tmp.name, "bad.yaml")
        bad.write_text("initiatives: [unclosed", encoding="utf-8")
        h2 = self._harness(bad)
        c2 = h2.login()
        status, _, raw = call(h2.app, "GET", PORTFOLIO_PATH, cookie=c2)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["source"]["status"], "invalid")

    def test_main_wires_portfolio_file_flag_and_serves_static_js(self):
        captured = {}

        class FakeServer:
            def __init__(self, addr, port, app, server_class=None):
                captured["app"] = app

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def serve_forever(self):
                pass

        env = {"RALF_DEV_CHAT_KEY": CHAT_KEY, "RALF_DEV_WEB_PASSWORD": PASSWORD}
        argv = ["dev_web.py", "--db", str(self.db), "--portfolio-file", str(self.yaml_file)]
        err = StringIO()
        with patch.dict("os.environ", env, clear=True), \
             patch("sys.argv", argv), \
             patch("dev_web.make_server", FakeServer), \
             redirect_stderr(err):
            main()

        app = captured["app"]
        status, headers, raw = call(app, "GET", "/portfolio.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers["Content-Type"])
        self.assertIn(b"loadPortfolio", raw)

        status, headers, _ = call(app, "POST", "/api/login", {"password": PASSWORD})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        status, _, raw = call(app, "GET", PORTFOLIO_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["total"], 4)

    def test_live_atq_enrichment_with_mocked_http_server(self):
        stats_payload = {
            "total": 102,
            "by_status": {
                "active": 1,
                "pending": 10,
                "escalated": 2,
                "failed": 1,
                "backlog": 3,
                "done": 85,
            },
        }
        tasks_payload = {
            "tasks": [
                {
                    "id": "935fa5e7",
                    "status": "escalated",
                    "assigned_to": "antigravity",
                    "updated_at": "2026-12-10T01:02:03",
                    "context": {"title": "Approve AI1 GPU window (live title)"},
                    "result": {"pr_url": "https://github.com/smaniktahla/design-specs/pull/45"},
                    "error": "Waiting for executive approval",
                }
            ]
        }

        class MockAtqHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/stats":
                    body = json.dumps(stats_payload).encode()
                elif self.path.startswith("/tasks?"):
                    body = json.dumps(tasks_payload).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = HTTPServer(("127.0.0.1", 0), MockAtqHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        atq_url = f"http://127.0.0.1:{server.server_port}"
        portfolio = Portfolio(self.yaml_file, atq_url=atq_url, atq_timeout=2.0,
                              clock=self.clock, today=self.today)
        h = PortfolioHarness(self.db, portfolio)
        cookie = h.login()

        status, _, raw = call(h.app, "GET", PORTFOLIO_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["atq_live"]["status"], "ok")
        self.assertEqual(data["atq_live"]["matched_tasks"], 1)
        self.assertEqual(data["atq_live"]["drifted_tasks"], 1)
        self.assertEqual(data["atq_live"]["queue_summary"]["active"], 1)
        self.assertEqual(data["atq_live"]["queue_summary"]["escalated"], 2)
        self.assertEqual(data["atq_live"]["queue_summary"]["blocked"], 3)

        by_id = {x["id"]: x for x in data["initiatives"]}
        ai001_task = by_id["AI-001"]["atq_tasks"][0]
        self.assertEqual(ai001_task["yaml_status"], "active")
        self.assertEqual(ai001_task["live_status"], "escalated")
        self.assertEqual(ai001_task["live_title"], "Approve AI1 GPU window (live title)")
        self.assertEqual(ai001_task["live_pr_url"], "https://github.com/smaniktahla/design-specs/pull/45")
        self.assertTrue(ai001_task["status_drifted"])
        self.assertTrue(by_id["AI-001"]["live_atq_summary"]["has_alerts"])

        # only_atq_alerts filter returns only AI-001
        status, _, raw = call(h.app, "GET", PORTFOLIO_PATH, cookie=cookie, QUERY_STRING="only_atq_alerts=1")
        self.assertEqual(status, 200)
        self.assertEqual([x["id"] for x in json.loads(raw)["initiatives"]], ["AI-001"])

        # Exceptions report surfaces live ATQ alerts, status drift, and queue summary
        status, _, raw = call(h.app, "GET", PORTFOLIO_EXCEPTIONS_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        report = json.loads(raw)
        self.assertEqual(report["atq_live"]["status"], "ok")
        self.assertEqual(report["counts"]["live_atq_alerts"], 1)
        self.assertEqual(report["counts"]["atq_status_drift"], 1)
        self.assertIn("Live ATQ Escalations & Failures", report["markdown"])
        self.assertIn("active` → `escalated`", report["markdown"])

    def test_live_atq_unreachable_falls_back_gracefully(self):
        def failing_fetcher(url: str):
            raise OSError("connection refused")

        portfolio = Portfolio(
            self.yaml_file,
            atq_url="http://127.0.0.1:9",
            atq_fetcher=failing_fetcher,
            clock=self.clock,
            today=self.today,
        )
        h = PortfolioHarness(self.db, portfolio)
        cookie = h.login()
        status, _, raw = call(h.app, "GET", PORTFOLIO_PATH, cookie=cookie)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["source"]["status"], "ok")
        self.assertEqual(data["atq_live"]["status"], "unavailable")
        self.assertEqual(data["summary"]["total"], 4)
        self.assertIsNone(data["initiatives"][0]["atq_tasks"][0]["live_status"])

    def test_standalone_portfolio_only_mode_private_network_and_token_auth(self):
        captured = {}

        class FakeServer:
            def __init__(self, addr, port, app, server_class=None):
                captured["addr"] = addr
                captured["port"] = port
                captured["app"] = app

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def serve_forever(self):
                pass

        # 1) Standalone --portfolio-only --trust-private-network needs NO RALF_DEV_CHAT_KEY or --db
        argv = [
            "dev_web.py",
            "--portfolio-only",
            "--trust-private-network",
            "--host", "0.0.0.0",
            "--port", "18640",
            "--portfolio-file", str(self.yaml_file),
        ]
        err = StringIO()
        with patch.dict("os.environ", {}, clear=True), \
             patch("sys.argv", argv), \
             patch("dev_web.make_server", FakeServer), \
             redirect_stderr(err):
            main()

        app = captured["app"]
        self.assertEqual(captured["addr"], "0.0.0.0")
        self.assertEqual(captured["port"], 18640)

        # Health & config endpoints
        status, _, raw = call(app, "GET", "/healthz", REMOTE_ADDR="10.10.10.225")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"ok": True, "mode": "portfolio_only"})

        status, _, raw = call(app, "GET", "/api/config", REMOTE_ADDR="100.81.241.9")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["mode"], "portfolio_only")
        self.assertFalse(json.loads(raw)["auth_required"])

        # Private LAN and Tailscale clients can read portfolio without login
        status, _, raw = call(app, "GET", PORTFOLIO_PATH, REMOTE_ADDR="10.10.10.225")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["total"], 4)

        status, _, raw = call(app, "GET", PORTFOLIO_EXCEPTIONS_PATH, REMOTE_ADDR="100.81.241.9")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["counts"]["executive_decisions"], 1)

        # Public client IP is blocked with 403
        status, _, _ = call(app, "GET", PORTFOLIO_PATH, REMOTE_ADDR="8.8.8.8")
        self.assertEqual(status, 403)

        # Chat and briefs routes are disabled (404); portfolio mutations return 405
        status, _, _ = call(app, "GET", "/api/conversations", REMOTE_ADDR="10.10.10.225")
        self.assertEqual(status, 404)
        status, _, _ = call(app, "POST", PORTFOLIO_PATH, body=b"{}", REMOTE_ADDR="10.10.10.225")
        self.assertEqual(status, 405)

        # 2) Standalone --portfolio-only with RALF_PORTFOLIO_TOKEN enforces read-only bearer auth
        argv_tok = [
            "dev_web.py",
            "--portfolio-only",
            "--host", "10.10.10.253",
            "--port", "18640",
            "--portfolio-file", str(self.yaml_file),
        ]
        with patch.dict("os.environ", {"RALF_PORTFOLIO_TOKEN": "readonly-secret-token"}, clear=True), \
             patch("sys.argv", argv_tok), \
             patch("dev_web.make_server", FakeServer), \
             redirect_stderr(StringIO()):
            main()
        tok_app = captured["app"]
        status, _, _ = call(tok_app, "GET", PORTFOLIO_PATH)
        self.assertEqual(status, 401)
        status, _, raw = call(
            tok_app, "GET", PORTFOLIO_PATH, HTTP_AUTHORIZATION="Bearer readonly-secret-token"
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["total"], 4)

        # 3) --trust-private-network without --portfolio-only is rejected
        with patch.dict("os.environ", {"RALF_DEV_CHAT_KEY": CHAT_KEY, "RALF_DEV_WEB_PASSWORD": PASSWORD}, clear=True), \
             patch("sys.argv", ["dev_web.py", "--trust-private-network"]), \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertNotEqual(cm.exception.code, 0)

    def test_browser_portfolio_script_renders_filters_exceptions_and_resets(self):
        root = Path(__file__).resolve().parent
        result = subprocess.run(
            ["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function makeEl(tag, id = "") {
  return {
    tag, id, hidden: false, value: "", checked: false, textContent: "",
    className: "", title: "", href: "", target: "", rel: "", download: "",
    options: [], children: [], listeners: {}, attrs: {},
    classList: { _s: new Set(), add(c) { this._s.add(c); } },
    setAttribute(k, v) { this.attrs[k] = v; },
    append(...nodes) {
      for (const n of nodes) {
        this.children.push(n);
        if (this.tag === "select" && n.tag === "option") this.options.push(n);
      }
    },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    trigger(ev) { return Promise.all((this.listeners[ev] || []).map(fn => fn())); },
    click() { this._clicked = true; },
    remove() { this._removed = true; },
  };
}

const ids = [
  "show-portfolio", "pf-refresh", "pf-reset", "pf-exceptions-toggle",
  "pf-copy-md", "pf-download-md", "pf-export-status",
  "pf-portfolio", "pf-state", "pf-priority", "pf-verification",
  "pf-only-blocked", "pf-only-decisions", "pf-only-stale", "pf-only-atq-alerts", "pf-search",
  "portfolio-summary", "portfolio-atq-bar", "portfolio-pills",
  "portfolio-rows", "portfolio-source",
  "portfolio-empty", "portfolio-state", "portfolio-exceptions",
  "portfolio-exceptions-body", "portfolio-exceptions-md",
];
const elements = Object.fromEntries(ids.map(id => [id, makeEl(id === "pf-portfolio" ? "select" : "div", id)]));
elements["portfolio-exceptions"].hidden = true;
const $ = id => elements[id];

const calls = [];
const sampleSnapshot = {
  source: { status: "ok", path: "/tmp/master-portfolio.yaml", reconciliation_date: "2026-12-09", modified_at: 1796875100 },
  atq_live: {
    status: "ok", url: "http://10.10.10.226:8700", matched_tasks: 1, missing_tasks: 0, drifted_tasks: 1,
    queue_summary: { total: 100, active: 1, pending: 10, escalated: 2, failed: 1, backlog: 5, blocked: 3 }
  },
  portfolios: [{ id: "shared_ai_infrastructure", name: "Shared AI Infrastructure" }],
  summary: {
    total: 1, filtered: 1, by_priority: { P0: 1 }, by_portfolio: { shared_ai_infrastructure: 1 },
    blocked_count: 1, with_blockers_count: 1, decisions_count: 1, stale_count: 0,
    unverified_or_partial_count: 0, atq_alerts_initiatives_count: 1
  },
  initiatives: [{
    id: "AI-001", name: "Router <script>alert(1)</script>", portfolio: "shared_ai_infrastructure",
    priority: "P0", state: "blocked", verification_status: "verified", last_verified: "2026-12-10",
    owner: "Salil", assigned_agent: "AGY", dependencies: [], dependents: ["AI-002"],
    unresolved_dependencies: [], blockers: ["Window approval"], executive_decisions_required: ["Approve AI1"],
    atq_tasks: [{
      id: "935fa5e7", status: "active", yaml_status: "active", live_status: "escalated",
      live_title: "Approve AI1 GPU window", status_drifted: true,
      live_pr_url: "https://github.com/smaniktahla/design-specs/pull/45"
    }],
    repos_and_prs: [{ repo: "smaniktahla/design-specs", prs: ["#45 (merged)"] }],
    next_action: "Run Phase 2", is_stale: false
  }]
};
const sampleExceptions = {
  executive_decisions: [{ priority: "P0", initiative_id: "AI-001", initiative_name: "Router", decision: "Approve AI1" }],
  blocked_initiatives: [{ priority: "P0", state: "blocked", id: "AI-001", name: "Router", blockers: ["Window approval"] }],
  live_atq_alerts: [{ priority: "P0", initiative_id: "AI-001", task_id: "935fa5e7", live_status: "escalated", live_title: "Approve AI1 GPU window" }],
  atq_status_drift: [{ initiative_id: "AI-001", task_id: "935fa5e7", yaml_status: "active", live_status: "escalated" }],
  markdown: "# Management-by-Exception Portfolio Report\n- Approve AI1"
};

let lastView = null;
let copiedText = "";
let createdDownloadEl = null;
const context = vm.createContext({
  $, URLSearchParams, AbortController, Date, Set, Array, Blob,
  URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
  navigator: { clipboard: { writeText: async (t) => { copiedText = t; } } },
  document: {
    createElement: tag => makeEl(tag),
    body: { appendChild: el => { createdDownloadEl = el; } },
  },
  showView: name => { lastView = name; },
  api: async (path) => {
    calls.push(path);
    const payload = path.startsWith("/api/portfolio/exceptions") ? sampleExceptions : sampleSnapshot;
    return { ok: true, status: 200, json: async () => payload };
  },
});

vm.runInContext(fs.readFileSync("dev_web_static/portfolio.js", "utf8"), context);

function collectLinks(node, out = []) {
  if (!node || typeof node !== "object") return out;
  if (node.tag === "a") out.push(node);
  for (const c of node.children || []) collectLinks(c, out);
  return out;
}

(async () => {
  await $("show-portfolio").trigger("click");
  assert.equal(lastView, "portfolio");

  await vm.runInContext("loadPortfolio()", context);
  assert.equal(calls.at(-1), "/api/portfolio");
  assert.equal($("portfolio-rows").children.length, 1);
  assert.equal($("pf-portfolio").options.length, 1);
  assert.ok($("portfolio-source").textContent.includes("2026-12-09"));
  assert.ok($("portfolio-atq-bar").children.some(c => c.textContent.includes("connected")));
  assert.ok($("portfolio-pills").children.length >= 6);

  // Verify clickable GitHub repo + PR links rendered in references column
  const links = collectLinks($("portfolio-rows"));
  assert.ok(links.some(a => a.href === "https://github.com/smaniktahla/design-specs"));
  assert.ok(links.some(a => a.href === "https://github.com/smaniktahla/design-specs/pull/45"));

  // Click P0 quick filter pill
  const p0Pill = $("portfolio-pills").children.find(b => b.textContent.startsWith("P0 "));
  assert.ok(p0Pill);
  await p0Pill.trigger("click");
  assert.ok(calls.at(-1).includes("priority=P0"));

  $("pf-priority").value = "P0";
  $("pf-only-blocked").checked = true;
  $("pf-search").value = "router";
  await $("pf-priority").trigger("change");
  assert.ok(calls.at(-1).includes("priority=P0"));
  assert.ok(calls.at(-1).includes("only_blocked=1"));
  assert.ok(calls.at(-1).includes("q=router"));

  await $("pf-exceptions-toggle").trigger("click");
  assert.equal(calls.at(-1), "/api/portfolio/exceptions");
  assert.equal($("portfolio-exceptions").hidden, false);
  assert.ok($("portfolio-exceptions-md").textContent.includes("Approve AI1"));

  await $("pf-copy-md").trigger("click");
  assert.ok(copiedText.includes("Approve AI1"));
  await $("pf-download-md").trigger("click");
  assert.ok(createdDownloadEl && createdDownloadEl.download.endsWith(".md") && createdDownloadEl._clicked);

  vm.runInContext("resetPortfolio()", context);
  assert.equal($("portfolio-rows").children.length, 0);
  assert.equal($("portfolio-exceptions").hidden, true);
  console.log("portfolio client checks completed");
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
"""],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip(), "portfolio client checks completed")


if __name__ == "__main__":
    unittest.main()
