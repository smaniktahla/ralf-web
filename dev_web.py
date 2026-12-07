"""Private development browser chat for the Ralf identity. Author: Claude.

The browser talks only to this loopback server. It authenticates the developer,
persists conversations in SQLite, deduplicates submissions by browser message
ID and relays the dev_chat worker's stream. The worker bearer stays here.
"""

import argparse
from hmac import compare_digest
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
import http.client
import json
import os
from pathlib import Path
import queue
import re
import secrets
from socketserver import ThreadingMixIn
import sqlite3
import sys
import threading
import time
from wsgiref.simple_server import WSGIServer, make_server

from dev_backend import read_object, read_sse, response, sse
from dev_chat import MAX_HISTORY


HOST = "127.0.0.1"
STATIC = Path(__file__).resolve().parent / "dev_web_static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
CONVERSATION = re.compile(r"/api/conversations/([A-Za-z0-9_-]{1,64})")
MESSAGES = re.compile(r"/api/conversations/([A-Za-z0-9_-]{1,64})/messages")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
COOKIE = "ralf_dev_session"
MODEL_HISTORY_BYTES = 32 * 1024
HEADERS = [
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"),
]
SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, principal TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS turns (
    principal TEXT NOT NULL, message_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    message TEXT NOT NULL, reply TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (principal, message_id));
"""


class Store:
    """SQLite conversation history. Turn status: streaming, complete or interrupted."""

    def __init__(self, path):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # A reply still marked streaming was cut off by a backend restart.
            self._db.execute("UPDATE turns SET status = 'interrupted' WHERE status = 'streaming'")

    def _rows(self, sql, args=()):
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, args).fetchall()]

    def create_conversation(self, principal):
        conversation = secrets.token_urlsafe(12)
        self._rows("INSERT INTO conversations (id, principal, created) VALUES (?, ?, ?)",
                   (conversation, principal, time.time()))
        return conversation

    def conversations(self, principal):
        return self._rows(
            "SELECT c.id, c.created, (SELECT t.message FROM turns t WHERE t.conversation_id = c.id"
            " ORDER BY t.rowid LIMIT 1) AS title FROM conversations c WHERE c.principal = ?"
            " ORDER BY c.created DESC", (principal,))

    def owns(self, principal, conversation):
        return bool(self._rows("SELECT 1 FROM conversations WHERE id = ? AND principal = ?",
                               (conversation, principal)))

    def turns(self, conversation):
        return self._rows("SELECT message_id, message, reply, status FROM turns"
                          " WHERE conversation_id = ? ORDER BY rowid", (conversation,))

    def begin_turn(self, principal, conversation, message_id, message):
        """Record a new turn, or return the existing turn for a repeated message ID."""
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO turns (principal, message_id, conversation_id, message, reply, status)"
                " SELECT ?, ?, ?, ?, '', 'streaming' WHERE NOT EXISTS ("
                " SELECT 1 FROM turns WHERE conversation_id = ? AND status = 'streaming')"
                " ON CONFLICT (principal, message_id) DO NOTHING",
                (principal, message_id, conversation, message, conversation))
            row = self._db.execute(
                "SELECT conversation_id, message_id, message, reply, status FROM turns"
                " WHERE principal = ? AND message_id = ?", (principal, message_id)).fetchone()
        return cursor.rowcount == 1, dict(row) if row else None

    def history(self, conversation):
        """Return a recent, wire-size-bounded suffix without shortening the stored transcript."""
        pairs = []
        remaining = MODEL_HISTORY_BYTES
        for turn in self._rows("SELECT message, reply FROM turns WHERE conversation_id = ?"
                               " AND status = 'complete' ORDER BY rowid DESC LIMIT ?",
                               (conversation, MAX_HISTORY // 2)):
            pair = [{"role": "user", "content": turn["message"]},
                    {"role": "assistant", "content": turn["reply"]}]
            # Use the same JSON escaping as the upstream transport.
            remaining -= len(json.dumps(pair)) + 2
            if remaining < 0:
                break
            pairs.append(pair)
        return [message for pair in reversed(pairs) for message in pair]

    def update_turn(self, principal, message_id, reply, status="streaming"):
        self._rows("UPDATE turns SET reply = ?, status = ? WHERE principal = ? AND message_id = ?",
                   (reply, status, principal, message_id))


class PasswordSessions:
    """Single-developer login. Tokens live in memory; a restart requires sign-in."""

    def __init__(self, password, principal="developer"):
        if not password or not password.strip():
            raise ValueError("Set RALF_DEV_WEB_PASSWORD to a development-only password")
        self._password = password.encode()
        self._principal = principal
        self._tokens = set()

    def login(self, candidate):
        if not isinstance(candidate, str) or not compare_digest(candidate.encode(), self._password):
            return None
        token = secrets.token_urlsafe(32)
        self._tokens.add(token)
        return token

    def verify(self, environ):
        cookie = SimpleCookie()
        try:
            cookie.load(environ.get("HTTP_COOKIE", ""))
        except CookieError:
            return None
        morsel = cookie.get(COOKIE)
        return self._principal if morsel is not None and morsel.value in self._tokens else None


def hermes_upstream(port, chat_key, *, timeout=600):
    """Relay the loopback dev_chat worker stream as ("delta"|"done", text) pairs.

    The persisted history travels with each turn, so the worker holds no state.
    """
    def upstream(session, message, history):
        connection = http.client.HTTPConnection(HOST, port, timeout=timeout)
        try:
            connection.request(
                "POST", f"/api/sessions/{session}/chat/stream",
                json.dumps({"message": message, "history": history}),
                {"Authorization": f"Bearer {chat_key}", "Content-Type": "application/json",
                 "Accept": "text/event-stream"})
            reply = connection.getresponse()
            if reply.status != 200:
                raise RuntimeError(f"Chat worker returned HTTP {reply.status}")
            for event, data in read_sse(reply):
                if event == "delta":
                    yield "delta", data["text"]
                elif event == "done":
                    yield "done", data["message"]
                    return
                elif event == "error":
                    raise RuntimeError("Chat worker failed the turn")
            raise RuntimeError("Chat worker stream ended early")
        finally:
            connection.close()

    return upstream


class Relay:
    """Run each model turn in the background so it finishes even if the browser leaves."""

    def __init__(self, store, upstream):
        self.store = store
        self.upstream = upstream
        self.threads = []

    def start(self, principal, conversation, message_id, message):
        events = queue.Queue()
        # Read before the thread starts; the new turn is still 'streaming' and is excluded.
        history = self.store.history(conversation)

        def work():
            reply, status = "", "interrupted"
            try:
                for kind, text in self.upstream(conversation, message, history):
                    if kind == "done":
                        reply, status = text, "complete"
                        break
                    reply += text
                    self.store.update_turn(principal, message_id, reply)
                    events.put(("delta", text))
            except Exception as error:  # Keep the partial reply and mark it interrupted.
                print(f"chat relay interrupted: {type(error).__name__}", file=sys.stderr)
            self.store.update_turn(principal, message_id, reply, status)
            events.put(("done", {"status": status, "reply": reply}))

        thread = threading.Thread(target=work, daemon=True)
        self.threads.append(thread)
        thread.start()
        return events


def _stream(events):
    yield b": open\n\n"
    while True:
        kind, value = events.get()
        if kind == "delta":
            yield sse("delta", {"text": value})
        else:
            yield sse("done", value)
            return


def web_app(store, relay, verify_session, login):
    def reply(start_response, status, body=None, headers=()):
        return response(start_response, status, body or {}, [*HEADERS, *headers])

    def application(environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if method == "GET" and path in STATIC_FILES:
            name, kind = STATIC_FILES[path]
            payload = (STATIC / name).read_bytes()
            start_response("200 OK", [("Content-Type", kind),
                                      ("Content-Length", str(len(payload))), *HEADERS])
            return [payload]
        if not path.startswith("/api/"):
            return reply(start_response, HTTPStatus.NOT_FOUND)
        # A cross-origin page cannot send a JSON POST without a CORS preflight we never grant.
        if method == "POST" and not environ.get("CONTENT_TYPE", "").startswith("application/json"):
            return reply(start_response, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        if (method, path) == ("POST", "/api/login"):
            try:
                token = login(read_object(environ).get("password"))
            except ValueError:
                return reply(start_response, HTTPStatus.BAD_REQUEST)
            if token is None:
                return reply(start_response, HTTPStatus.UNAUTHORIZED)
            return reply(start_response, HTTPStatus.OK, {}, [
                ("Set-Cookie", f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/")])

        principal = verify_session(environ)
        if not isinstance(principal, str) or not principal.strip():
            return reply(start_response, HTTPStatus.UNAUTHORIZED)
        if path == "/api/conversations" and method == "GET":
            return reply(start_response, HTTPStatus.OK,
                         {"conversations": store.conversations(principal)})
        if path == "/api/conversations" and method == "POST":
            return reply(start_response, HTTPStatus.CREATED,
                         {"id": store.create_conversation(principal)})

        match = MESSAGES.fullmatch(path)
        if method == "POST" and match and store.owns(principal, match[1]):
            try:
                body = read_object(environ)
            except ValueError:
                return reply(start_response, HTTPStatus.BAD_REQUEST)
            message_id, message = body.get("message_id"), body.get("message")
            if (body.keys() != {"message_id", "message"} or not isinstance(message_id, str)
                    or not MESSAGE_ID.fullmatch(message_id) or not isinstance(message, str)
                    or not message.strip()):
                return reply(start_response, HTTPStatus.BAD_REQUEST)
            created, turn = store.begin_turn(principal, match[1], message_id, message)
            if not created:
                if turn is None:
                    return reply(start_response, HTTPStatus.CONFLICT, {"error": "turn_in_progress"})
                if (turn.pop("conversation_id"), turn["message"]) != (match[1], message):
                    return reply(start_response, HTTPStatus.CONFLICT)
                return reply(start_response, HTTPStatus.OK, {"duplicate": True, "turn": turn})
            events = relay.start(principal, match[1], message_id, message)
            start_response("200 OK", [("Content-Type", "text/event-stream"), *HEADERS])
            return _stream(events)

        match = CONVERSATION.fullmatch(path)
        if method == "GET" and match and store.owns(principal, match[1]):
            return reply(start_response, HTTPStatus.OK,
                         {"id": match[1], "turns": store.turns(match[1])})
        return reply(start_response, HTTPStatus.NOT_FOUND)

    return application


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description="Run the private development browser chat")
    parser.add_argument("--port", type=int, default=8644)
    parser.add_argument("--chat-port", type=int, default=8643)
    parser.add_argument("--db", type=Path, default=Path.home() / ".ralf-dev" / "chat.sqlite3")
    args = parser.parse_args()
    chat_key = os.environ.get("RALF_DEV_CHAT_KEY", "")
    if not chat_key or not chat_key.isascii() or not chat_key.strip():
        raise SystemExit("Set RALF_DEV_CHAT_KEY to the development chat worker key")
    sessions = PasswordSessions(os.environ.get("RALF_DEV_WEB_PASSWORD", ""))
    args.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = Store(args.db)
    app = web_app(store, Relay(store, hermes_upstream(args.chat_port, chat_key)),
                  sessions.verify, sessions.login)
    with make_server(HOST, args.port, app, server_class=ThreadingWSGIServer) as server:
        print(f"Ralf development chat on http://{HOST}:{args.port}/", file=sys.stderr)
        server.serve_forever()


if __name__ == "__main__":
    main()
