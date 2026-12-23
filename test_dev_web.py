"""Offline tests for the C3 private browser chat. Author: Claude.
Last revised by: Codex.

All credentials are synthetic. Hermes is replaced by a fake turn function, but the
browser backend -> worker hop runs over real loopback HTTP and SSE.
"""

from contextlib import redirect_stderr
from io import BytesIO, StringIO
from ipaddress import IPv4Address
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

from cockpit_briefs import Briefs, DEDUP_WINDOW_SECONDS
from dev_backend import read_sse
from dev_chat import chat_app, run_worker
from dev_web import (COOKIE, PasswordSessions, Relay, Store, ThreadingWSGIServer,
                     encode_password, hermes_upstream, main, public_origin, web_app)


PASSWORD = "synthetic-password"
CHAT_KEY = "synthetic-chat-key"
MESSAGE_ID = "msg-00000001"


class PublicOriginTests(unittest.TestCase):
    """Author: Codex. Verify the explicit proxy origin configuration."""

    def test_https_loopback_proxy_origin(self):
        loopback = IPv4Address("127.0.0.1")
        origin = "https://10.10.10.226:8664"
        self.assertEqual(public_origin(origin, loopback, "http://127.0.0.1:19121"), origin)
        self.assertEqual(public_origin("", loopback, "http://127.0.0.1:19121"),
                         "http://127.0.0.1:19121")
        for value in ("http://example.test", "https://user@example.test",
                      "https://example.test/path", "https://example.test:99999"):
            with self.assertRaises(ValueError):
                public_origin(value, loopback, "")
        with self.assertRaises(ValueError):
            public_origin(origin, IPv4Address("10.10.10.226"), "")


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def call(app, method, path, body=None, cookie=None, content_type="application/json", **extra):
    payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_TYPE": content_type,
               "CONTENT_LENGTH": str(len(payload)), "wsgi.input": BytesIO(payload), **extra}
    if cookie:
        environ["HTTP_COOKIE"] = f"{COOKIE}={cookie}"
    start = Mock()
    raw = b"".join(app(environ, start))
    status, headers = start.call_args.args[0], dict(start.call_args.args[1])
    return int(status.split()[0]), headers, raw


def events(raw):
    return list(read_sse(raw.splitlines(keepends=True)))


def scripted(chunks, calls, fail_after=None):
    """Fake upstream: yields deltas then done, or raises after `fail_after` deltas."""
    def upstream(session, message, history):
        calls.append((session, message, history))
        for index, chunk in enumerate(chunks):
            if index == fail_after:
                raise ConnectionError("worker went away")
            yield "delta", chunk
        yield "done", "".join(chunks)
    return upstream


class Harness:
    def __init__(self, db, upstream, *, briefs=None):
        self.store = Store(db)
        self.sessions = PasswordSessions(PASSWORD)
        self.app = web_app(self.store, Relay(self.store, upstream),
                           self.sessions.verify, self.sessions.login, briefs=briefs)

    def login(self):
        status, headers, _ = call(self.app, "POST", "/api/login", {"password": PASSWORD})
        assert status == 200, status
        return headers["Set-Cookie"].split(";")[0].split("=", 1)[1]

    def conversation(self, cookie):
        status, _, raw = call(self.app, "POST", "/api/conversations", {}, cookie)
        assert status == 201, status
        return json.loads(raw)["id"]

    def send(self, cookie, conversation, message, message_id=MESSAGE_ID):
        return call(self.app, "POST", f"/api/conversations/{conversation}/messages",
                    {"message_id": message_id, "message": message}, cookie)


class BrowserChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="ralf-dev-web-test-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name, "chat.sqlite3")
        self.calls = []

    def harness(self, chunks=("Hel", "lo"), fail_after=None):
        return Harness(self.db, scripted(chunks, self.calls, fail_after))

    # --- authentication -------------------------------------------------------------

    def test_chat_routes_require_a_signed_in_session(self):
        h = self.harness()
        conversation = h.conversation(h.login())
        attempts = [("GET", "/api/conversations", None), ("POST", "/api/conversations", {}),
                    ("GET", f"/api/conversations/{conversation}", None),
                    ("POST", f"/api/conversations/{conversation}/messages",
                     {"message_id": MESSAGE_ID, "message": "hi"})]
        for credentials in ({}, {"cookie": "forged-token"},
                            {"HTTP_AUTHORIZATION": f"Bearer {CHAT_KEY}"}):
            for method, path, body in attempts:
                with self.subTest(credentials=credentials, path=path, method=method):
                    status, _, _ = call(h.app, method, path, body, **credentials)
                    self.assertEqual(status, 401)
        self.assertEqual(self.calls, [])

    def test_login_rejects_wrong_password_and_sets_a_strict_cookie(self):
        h = self.harness()
        self.assertEqual(call(h.app, "POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(call(h.app, "POST", "/api/login", {})[0], 401)
        status, headers, _ = call(h.app, "POST", "/api/login", {"password": PASSWORD})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_named_owner_requires_username_and_enforces_https_session(self):
        sessions = PasswordSessions(username="owner", verifier=encode_password(PASSWORD))
        store = Store(self.db)
        origin = "https://10.10.10.226:8664"
        app = web_app(store, Relay(store, scripted(["x"], self.calls)),
                      sessions.verify, sessions.login, logout=sessions.logout, origin=origin)
        login = {"username": "owner", "password": PASSWORD}
        self.assertEqual(call(app, "POST", "/api/login", login, HTTP_ORIGIN="https://other.test")[0], 403)
        self.assertEqual(call(app, "POST", "/api/login", {"password": PASSWORD})[0], 401)
        status, headers, _ = call(app, "POST", "/api/login", login, HTTP_ORIGIN=origin)
        self.assertEqual(status, 200)
        self.assertIn("; Secure", headers["Set-Cookie"])
        token = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        self.assertEqual(call(app, "POST", "/api/conversations", {}, token,
                              HTTP_ORIGIN="https://other.test")[0], 403)
        self.assertEqual(call(app, "GET", "/api/conversations", cookie=token)[0], 200)
        status, headers, _ = call(app, "POST", "/api/logout", {}, token, HTTP_ORIGIN=origin)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(call(app, "GET", "/api/conversations", cookie=token)[0], 401)

    def test_expired_session_cannot_open_history(self):
        sessions = PasswordSessions(PASSWORD)
        with patch("dev_web.time.monotonic", return_value=100):
            token = sessions.login(PASSWORD)
        with patch("dev_web.time.monotonic", return_value=100000):
            self.assertIsNone(sessions.verify({"HTTP_COOKIE": f"{COOKIE}={token}"}))

    def test_non_json_posts_are_refused_before_auth(self):
        h = self.harness()
        status, _, _ = call(h.app, "POST", "/api/login", b"password=" + PASSWORD.encode(),
                            content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415)

    def test_no_lifecycle_or_enqueue_routes_even_when_signed_in(self):
        h = self.harness()
        cookie = h.login()
        for path in ("/atq/tasks", "/api/atq/tasks", "/api/tools/restart", "/api/lifecycle"):
            with self.subTest(path=path):
                self.assertEqual(call(h.app, "POST", path, {"x": 1}, cookie)[0], 404)
        self.assertEqual(self.calls, [])

    def test_conversations_are_scoped_to_the_principal(self):
        store = Store(self.db)
        owner = web_app(store, Relay(store, scripted(["x"], self.calls)),
                        Mock(return_value="owner"), Mock())
        other = web_app(store, Relay(store, scripted(["x"], self.calls)),
                        Mock(return_value="other"), Mock())
        conversation = json.loads(call(owner, "POST", "/api/conversations", {})[2])["id"]
        self.assertEqual(call(other, "GET", f"/api/conversations/{conversation}")[0], 404)
        self.assertEqual(call(other, "POST", f"/api/conversations/{conversation}/messages",
                              {"message_id": MESSAGE_ID, "message": "hi"})[0], 404)
        self.assertEqual(self.calls, [])

    # --- streaming and history ------------------------------------------------------

    def test_reply_streams_and_is_persisted(self):
        h = self.harness(chunks=("Hel", "lo", " there"))
        cookie = h.login()
        conversation = h.conversation(cookie)
        status, headers, raw = h.send(cookie, conversation, "hello")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        self.assertEqual(events(raw), [
            ("delta", {"text": "Hel"}), ("delta", {"text": "lo"}), ("delta", {"text": " there"}),
            ("done", {"status": "complete", "reply": "Hello there"})])
        turns = json.loads(call(h.app, "GET", f"/api/conversations/{conversation}", None,
                                cookie)[2])["turns"]
        self.assertEqual(turns, [{"message_id": MESSAGE_ID, "message": "hello",
                                  "reply": "Hello there", "status": "complete"}])

    def test_history_and_model_context_survive_a_restart(self):
        h = self.harness(chunks=("first answer",))
        conversation = h.conversation(h.login())
        h.send(h.login(), conversation, "remember the word ochre")

        restarted = self.harness(chunks=("ochre",))  # new Store, new sessions, same SQLite file
        cookie = restarted.login()
        listed = json.loads(call(restarted.app, "GET", "/api/conversations", None, cookie)[2])
        self.assertEqual([c["id"] for c in listed["conversations"]], [conversation])
        self.assertEqual(listed["conversations"][0]["title"], "remember the word ochre")
        restarted.send(cookie, conversation, "which word?", "msg-00000002")
        # The worker receives the persisted history, not just the new message.
        self.assertEqual(self.calls[-1], (conversation, "which word?", [
            {"role": "user", "content": "remember the word ochre"},
            {"role": "assistant", "content": "first answer"}]))

    def test_repeated_message_id_returns_the_stored_turn_without_a_model_call(self):
        h = self.harness()
        cookie = h.login()
        conversation = h.conversation(cookie)
        h.send(cookie, conversation, "hello")
        status, headers, raw = h.send(cookie, conversation, "hello")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(json.loads(raw), {"duplicate": True, "turn": {
            "message_id": MESSAGE_ID, "message": "hello", "reply": "Hello",
            "status": "complete"}})
        self.assertEqual(len(self.calls), 1)
        turns = json.loads(call(h.app, "GET", f"/api/conversations/{conversation}", None,
                                cookie)[2])["turns"]
        self.assertEqual(len(turns), 1)

    def test_repeated_message_id_with_different_content_or_conversation_conflicts(self):
        h = self.harness()
        cookie = h.login()
        first, second = h.conversation(cookie), h.conversation(cookie)
        h.send(cookie, first, "hello")
        self.assertEqual(h.send(cookie, first, "something else")[0], 409)
        self.assertEqual(h.send(cookie, second, "hello")[0], 409)
        self.assertEqual(len(self.calls), 1)

    def test_duplicate_while_streaming_reports_status_and_does_not_rerun(self):
        release = threading.Event()
        started = threading.Event()

        def slow(session, message, history):
            self.calls.append(message)
            yield "delta", "partial"
            started.set()
            release.wait(5)
            yield "done", "partial reply"

        h = Harness(self.db, slow)
        cookie = h.login()
        conversation = h.conversation(cookie)
        result = {}
        sender = threading.Thread(target=lambda: result.update(
            first=h.send(cookie, conversation, "hello")))
        sender.start()
        self.assertTrue(started.wait(5))
        status, _, raw = h.send(cookie, conversation, "hello")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["turn"]["status"], "streaming")
        self.assertEqual(json.loads(raw)["turn"]["reply"], "partial")
        status, _, raw = h.send(cookie, conversation, "next", "msg-00000002")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw)["error"], "turn_in_progress")
        release.set()
        sender.join(5)
        self.assertEqual(events(result["first"][2])[-1],
                         ("done", {"status": "complete", "reply": "partial reply"}))
        self.assertEqual(self.calls, ["hello"])

    def test_long_history_keeps_full_transcript_but_bounds_wire_context(self):
        h = self.harness()
        cookie = h.login()
        conversation = h.conversation(cookie)
        for ordinal, message in enumerate(("é" * 24_000, "most recent")):
            message_id = f"history-{ordinal}"
            h.store.begin_turn("developer", conversation, message_id, message)
            h.store.update_turn("developer", message_id, "answer", "complete")
        self.assertEqual(len(h.store.turns(conversation)), 2)
        h.send(cookie, conversation, "continue", "next-message")
        self.assertEqual(self.calls[-1][2], [
            {"role": "user", "content": "most recent"},
            {"role": "assistant", "content": "answer"},
        ])

    def test_worker_failure_marks_the_reply_interrupted_and_keeps_partial_text(self):
        h = self.harness(chunks=("Hel", "lo"), fail_after=1)
        cookie = h.login()
        conversation = h.conversation(cookie)
        _, _, raw = h.send(cookie, conversation, "hello")
        self.assertEqual(events(raw)[-1], ("done", {"status": "interrupted", "reply": "Hel"}))
        self.assertEqual(h.store.turns(conversation)[0]["status"], "interrupted")
        self.assertEqual(h.store.history(conversation), [])  # not fed back as model context
        # Retrying the same ID reports the interruption rather than re-running the model.
        self.assertEqual(json.loads(h.send(cookie, conversation, "hello")[2])["turn"]["status"],
                         "interrupted")
        self.assertEqual(len(self.calls), 1)

    def test_turn_in_flight_during_a_backend_restart_is_marked_interrupted(self):
        store = Store(self.db)
        conversation = store.create_conversation("developer")
        store.begin_turn("developer", conversation, MESSAGE_ID, "hello")
        store.update_turn("developer", MESSAGE_ID, "par")
        self.assertEqual(Store(self.db).turns(conversation), [{
            "message_id": MESSAGE_ID, "message": "hello", "reply": "par",
            "status": "interrupted"}])

    # --- end-to-end relay over loopback HTTP ---------------------------------------

    def serve(self, app):
        server = make_server("127.0.0.1", 0, app, server_class=ThreadingWSGIServer,
                             handler_class=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_relay_streams_from_worker_over_loopback_with_the_bearer_kept_server_side(self):
        seen = []

        def turn(message, history, on_text=None):
            seen.append((message, history))
            for chunk in ("Ralf ", "here."):
                on_text(chunk)
            return "Ralf here."

        port = self.serve(chat_app(turn, CHAT_KEY))
        h = Harness(self.db, hermes_upstream(port, CHAT_KEY, timeout=10))
        cookie = h.login()
        conversation = h.conversation(cookie)
        _, _, raw = h.send(cookie, conversation, "who are you?")
        self.assertEqual(events(raw), [
            ("delta", {"text": "Ralf "}), ("delta", {"text": "here."}),
            ("done", {"status": "complete", "reply": "Ralf here."})])
        h.send(cookie, conversation, "and again?", "msg-00000002")
        self.assertEqual(seen[-1], ("and again?", [
            {"role": "user", "content": "who are you?"},
            {"role": "assistant", "content": "Ralf here."}]))
        # Nothing the browser can fetch carries the worker bearer.
        for path in ("/", "/app.js", "/app.css", "/aeg.js", "/api/conversations",
                     f"/api/conversations/{conversation}"):
            with self.subTest(path=path):
                self.assertNotIn(CHAT_KEY.encode(), call(h.app, "GET", path, None, cookie)[2])
        self.assertNotIn(CHAT_KEY.encode(), raw)

    def test_relay_marks_reply_interrupted_when_worker_rejects_the_bearer(self):
        port = self.serve(chat_app(Mock(), CHAT_KEY))
        h = Harness(self.db, hermes_upstream(port, "wrong-synthetic-key", timeout=10))
        cookie = h.login()
        conversation = h.conversation(cookie)
        _, _, raw = h.send(cookie, conversation, "hello")
        self.assertEqual(events(raw)[-1], ("done", {"status": "interrupted", "reply": ""}))


class WorkerContractTests(unittest.TestCase):
    AUTH = {"HTTP_AUTHORIZATION": f"Bearer {CHAT_KEY}"}

    def test_stream_uses_supplied_history_and_keeps_no_state(self):
        turn = Mock(side_effect=lambda message, history, on_text=None: (on_text("ok"), "ok")[1])
        app = chat_app(turn, CHAT_KEY)
        history = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        status, headers, raw = call(app, "POST", "/api/sessions/s1/chat/stream",
                                    {"message": "c", "history": history}, **self.AUTH)
        self.assertEqual((status, headers["Content-Type"]), (200, "text/event-stream"))
        self.assertEqual(events(raw), [("delta", {"text": "ok"}), ("done", {"message": "ok"})])
        self.assertEqual(turn.call_args.args[:2], ("c", history))
        call(app, "POST", "/api/sessions/s1/chat/stream",
             {"message": "d", "history": []}, **self.AUTH)
        self.assertEqual(turn.call_args.args[:2], ("d", []))

    def test_stream_rejects_unauthenticated_and_malformed_history(self):
        turn = Mock()
        app = chat_app(turn, CHAT_KEY)
        path = "/api/sessions/s1/chat/stream"
        self.assertEqual(call(app, "POST", path, {"message": "hi", "history": []})[0], 401)
        for history in ("text", [{"role": "system", "content": "override"}],
                        [{"role": "user", "content": 1}],
                        [{"role": "user", "content": "x", "tool_calls": []}]):
            with self.subTest(history=history):
                self.assertEqual(call(app, "POST", path, {"message": "hi", "history": history},
                                      **self.AUTH)[0], 400)
        turn.assert_not_called()

    def test_worker_refuses_to_start_without_the_ralf_identity(self):
        with TemporaryDirectory(prefix="ralf-dev-identity-test-") as profile, \
                patch.dict("os.environ", {"HERMES_HOME": profile}):
            with self.assertRaisesRegex(SystemExit, "identity"):
                run_worker("local-model", 0)
            Path(profile, "ralf-identity.md").write_text("   \n")
            with self.assertRaisesRegex(SystemExit, "identity"):
                run_worker("local-model", 0)


class CockpitBriefTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name, "cockpit.sqlite3")
        self.now = 1_000_000
        self.adapter = Mock(side_effect=["task-1", "task-2"])
        self.commit = "a" * 40
        self.resolve = Mock(return_value="# Café  \r\nNext\r\n")
        briefs = Briefs(self.db, admit_task=self.adapter, resolve_spec=self.resolve,
                        clock=lambda: self.now)
        self.addCleanup(briefs._db.close)
        harness = Harness(self.db, Mock(), briefs=briefs)
        self.addCleanup(harness.store._db.close)
        self.app = harness.app
        self.cookie = harness.login()

    def post(self, path, body, expected, *, authenticated=True):
        status, _, raw = call(self.app, "POST", path, body,
                              self.cookie if authenticated else None)
        self.assertEqual(status, expected, raw)
        return json.loads(raw)

    def create(self, content="Original"):
        return self.post("/api/briefs", {"source": "paste", "content": content}, 201)

    def admit(self, brief, expected, **kwargs):
        return self.post(f"/api/briefs/{brief['id']}/admissions",
                         {"version": brief["version"]}, expected, **kwargs)

    def test_authenticated_intake_explicit_saves_and_admission(self):
        self.post("/api/briefs", {"source": "paste", "content": "draft"}, 401,
                  authenticated=False)
        ref = f"docs/spec.md@{self.commit}"
        brief = self.post("/api/briefs", {"source": "spec", "spec_ref": ref}, 201)
        self.resolve.assert_called_once_with("docs/spec.md", self.commit)
        self.assertEqual(brief["spec_ref"], ref)
        self.assertEqual(brief["spec_version"], self.commit)
        self.assertEqual(brief["content"], "# Café  \nNext\n")
        self.assertEqual((brief["author"], brief["created"]), ("developer", self.now))
        self.admit(brief, 401, authenticated=False)
        path = f"/api/briefs/{brief['id']}/versions"
        saved = self.post(path, {"base_version": 1, "content": "Edited"}, 200)
        self.assertEqual(saved["version"], 2)
        self.assertEqual([item["version"] for item in saved["history"]], [2, 1])
        self.post(path, {"base_version": 1, "content": "Stale"}, 409)
        self.admit(brief, 409)
        self.adapter.assert_not_called()
        self.assertEqual(self.admit(saved, 201),
                         {"task_id": "task-1", "duplicate": False,
                          "brief_id": saved["id"], "brief_version": 2})
        principal, task = self.adapter.call_args.args
        self.assertEqual((principal, task["brief"]), ("developer", "Edited\n"))
        self.assertEqual(task["provenance"]["brief_version"], 2)
        self.assertEqual(task["provenance"]["spec_ref"], ref)

    def test_normalized_dedup_expires_at_window_boundary(self):
        brief = self.create("\ufeff\r\nCafe\u0301\r\n")
        other = self.create("Café")
        self.assertEqual(brief["content"], other["content"])
        self.assertEqual(self.admit(brief, 201)["task_id"], "task-1")
        self.now += DEDUP_WINDOW_SECONDS - 1
        self.assertEqual(self.admit(other, 200),
                         {"task_id": "task-1", "duplicate": True,
                          "brief_id": brief["id"], "brief_version": 1})
        self.assertEqual(self.adapter.call_count, 1)
        self.now += 1
        self.assertEqual(self.admit(other, 201)["task_id"], "task-2")
        first, second = (entry.args[1] for entry in self.adapter.call_args_list)
        self.assertEqual(first["dedup_key"], second["dedup_key"])
        self.assertNotEqual(first["idempotency_key"], second["idempotency_key"])

    def test_failed_admission_replays_original_payload_after_edits(self):
        self.adapter.side_effect = [TimeoutError(), "", "task-1"]
        brief = self.create()
        other = self.create()
        self.assertEqual(self.admit(brief, 502)["error"], "atq_admission_failed")
        path = f"/api/briefs/{brief['id']}/versions"
        self.post(path, {"base_version": 1, "content": "Edited"}, 200)
        reverted = self.post(path, {"base_version": 2, "content": "Original"}, 200)
        self.admit(brief, 409)
        self.assertEqual(self.admit(other, 502)["detail"], "ATQ returned no task ID")
        self.assertEqual(self.admit(reverted, 201),
                         {"task_id": "task-1", "duplicate": False,
                          "brief_id": brief["id"], "brief_version": 1})
        calls = self.adapter.call_args_list
        self.assertEqual(calls, [calls[0]] * 3)
        self.assertEqual(self.admit(other, 200)["task_id"], "task-1")

    def test_launch_wires_configured_adapter_and_reports_unconfigured_admission(self):
        for configured in (False, True):
            with self.subTest(configured=configured):
                args = ["dev_web.py", "--db", str(self.db)]
                if configured:
                    args += ["--atq-adapter", f"{__name__}:launch_adapter"]
                stderr = StringIO()
                env = {"RALF_DEV_CHAT_KEY": CHAT_KEY, "RALF_DEV_WEB_PASSWORD": PASSWORD}
                with (patch.dict("os.environ", env, clear=True), patch("sys.argv", args),
                      patch(f"{__name__}.launch_adapter", self.adapter, create=True),
                      patch("dev_web.make_server") as server, redirect_stderr(stderr)):
                    main()
                self.app = server.call_args.args[2]
                status, headers, _ = call(self.app, "POST", "/api/login", {"password": PASSWORD})
                self.assertEqual(status, 200)
                self.cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
                brief = self.create()
                if configured:
                    self.assertEqual(self.admit(brief, 201)["task_id"], "task-1")
                else:
                    self.assertIn("ATQ admission disabled", stderr.getvalue())
                    self.assertEqual(self.admit(brief, 503)["error"], "atq_unavailable")
                    self.adapter.assert_not_called()


class BrowserClientTests(unittest.TestCase):
    def test_brief_navigation_preserves_edits_and_waits_for_save_or_admit(self):
        result = subprocess.run(["node", "-"], cwd=Path(__file__).resolve().parent, check=True,
                                stdout=subprocess.PIPE, timeout=10, input=r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {
    dataset: {},
    addEventListener(type, handler) { this[type] = handler; },
    append() {},
    reset() {},
    replaceChildren() {},
  });
  return elements.get(id);
};
const data = {
  id: "first", content: "Saved", version: 1, history: [], admissions: [],
};
const response = body => ({ ok: true, status: 201, json: async () => body });
const requests = [];
let release;
let allowDiscard = false;
let beforeUnload;
const context = vm.createContext({
  AbortController,
  window: { addEventListener: (_, handler) => { beforeUnload = handler; } },
  $, document: { querySelectorAll: () => [] },
  confirm: () => allowDiscard,
  api: async path => {
    requests.push(path);
    if (path.endsWith("/versions") || path.endsWith("/admissions")) {
      return new Promise(resolve => { release = resolve; });
    }
    return response(path === "/api/briefs" ? { briefs: [] } : data);
  },
});
vm.runInContext(fs.readFileSync("dev_web_static/briefs.js", "utf8"), context);
const run = expression => vm.runInContext(expression, context);

(async () => {
  context.first = data;
  run("renderBrief(first)");
  $("brief-content").value = "Unsaved";
  let prevented = false;
  const unload = { preventDefault() { prevented = true; } };
  beforeUnload(unload);
  assert.equal(prevented, true);
  assert.equal(unload.returnValue, "");
  await run("openBrief('second')");
  assert.equal($("brief-content").value, "Unsaved");
  assert.deepEqual(requests, []);

  allowDiscard = true;
  const save = $("brief-save").click();
  await run("openBrief('second')");
  assert.deepEqual(requests, ["/api/briefs/first/versions"]);
  assert.equal($("brief-content").readOnly, true);
  assert.equal($("brief-busy").textContent, "Busy…");
  Object.assign(data, { content: "Unsaved", version: 2 });
  release(response(data));
  await save;
  assert.equal(run("brief.version"), 2);

  const admit = $("brief-admit").click();
  await run("openBrief('second')");
  assert.equal(requests.at(-1), "/api/briefs/first/admissions");
  release(response({ task_id: "task-1", brief_id: "first", brief_version: 2 }));
  await admit;
  assert.equal($("brief-result").textContent, "Admitted to ATQ as task task-1.");
  assert.equal(requests.includes("/api/briefs/second"), false);
  assert.equal($("brief-busy").textContent, "");
  prevented = false;
  beforeUnload(unload);
  assert.equal(prevented, false);

  $("brief-content").value = "Old session edit";
  const oldSave = $("brief-save").click();
  run("resetBriefs()");
  release(response(data));
  await oldSave;
  assert.equal(run("brief"), null);
  assert.equal($("brief-content").value, "");
  assert.equal($("brief-result").textContent, "");
  console.log("brief navigation checks completed");
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
""", text=True)
        self.assertEqual(result.stdout.strip(), "brief navigation checks completed")

    def test_client_guards_against_stale_transcript_renders(self):
        source = (Path(__file__).resolve().parent / "dev_web_static" / "app.js").read_text()
        self.assertIn("const seq = ++openSeq;", source)
        self.assertEqual(source.count("if (seq !== openSeq) return;"), 2)

    def test_aeg_indicator_preserves_overage_and_labels_session(self):
        """Bits frontend directives: agent sessions by default (budget pseudo-
        sessions excluded), header labels the session it represents, and
        utilization above 100% is preserved rather than clamped."""
        result = subprocess.run(["node", "-"], cwd=Path(__file__).resolve().parent, check=True,
                                stdout=subprocess.PIPE, timeout=10, input=r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {
    dataset: {}, textContent: "", hidden: false, title: "",
    addEventListener() {},
  });
  return elements.get(id);
};
const snapshot = {
  sessions: {
    budget: { kind: "budget", newest_observation_at: 1, freshness_s: 1,
              classification: "active", fields: {} },
    "sess-a": { kind: "session", newest_observation_at: 2, freshness_s: 100,
                classification: "active",
                fields: { "context.utilization": { value: 1.25 } } },
  },
  semantics: { observe_cadence_s: 900 },
};
const context = vm.createContext({
  $,
  document: { createElement: () => ({}) },
  api: async () => ({ ok: true, status: 200, json: async () => snapshot }),
  setInterval: () => 0,
  clearInterval: () => {},
});
vm.runInContext(fs.readFileSync("dev_web_static/aeg.js", "utf8"), context);
(async () => {
  await vm.runInContext("refreshAegIndicator()", context);
  const indicator = $("aeg-indicator");
  const text = indicator.textContent;
  assert.ok(text.includes("125.0%"), "overage preserved, not clamped: " + text);
  assert.ok(text.includes("sess-a"), "header labels the session it represents: " + text);
  assert.ok(!text.includes("budget"), "budget pseudo-session excluded from header");
  assert.equal(indicator.dataset.state, "live");
  console.log("aeg indicator checks completed");
})().catch(error => { console.error(error); process.exitCode = 1; });
""",
                                text=True)
        self.assertEqual(result.stdout.strip(), "aeg indicator checks completed")


if __name__ == "__main__":
    unittest.main()
