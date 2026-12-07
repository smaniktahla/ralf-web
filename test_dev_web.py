"""Offline tests for the C3 private browser chat. Author: Claude.
Last revised by: Codex.

All credentials are synthetic. Hermes is replaced by a fake turn function, but the
browser backend -> worker hop runs over real loopback HTTP and SSE.
"""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

from dev_backend import read_sse
from dev_chat import chat_app, run_worker
from dev_web import (COOKIE, PasswordSessions, Relay, Store, ThreadingWSGIServer,
                     encode_password, hermes_upstream, web_app)


PASSWORD = "synthetic-password"
CHAT_KEY = "synthetic-chat-key"
MESSAGE_ID = "msg-00000001"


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
    def __init__(self, db, upstream):
        self.store = Store(db)
        self.sessions = PasswordSessions(PASSWORD)
        self.app = web_app(self.store, Relay(self.store, upstream),
                           self.sessions.verify, self.sessions.login)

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
        for path in ("/", "/app.js", "/app.css", "/api/conversations",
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


class BrowserClientTests(unittest.TestCase):
    def test_client_guards_against_stale_transcript_renders(self):
        source = (Path(__file__).resolve().parent / "dev_web_static" / "app.js").read_text()
        self.assertIn("const seq = ++openSeq;", source)
        self.assertEqual(source.count("if (seq !== openSeq) return;"), 2)


if __name__ == "__main__":
    unittest.main()
