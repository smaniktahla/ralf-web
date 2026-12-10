"""Private development browser chat for the Ralf identity. Author: Claude.
Last revised by: Codex.

The browser server authenticates the owner, persists conversations in SQLite,
deduplicates submissions by browser message ID and relays the loopback dev_chat
worker's stream. The worker bearer stays here.
"""

import argparse
from getpass import getpass
from hashlib import scrypt
from hmac import compare_digest
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
import http.client
import importlib
from ipaddress import IPv4Address, IPv4Network, IPv6Network, ip_address
import json
import os
from pathlib import Path
import queue
import re
import secrets
from socketserver import ThreadingMixIn
import sqlite3
import ssl
import sys
import threading
import time
from wsgiref.simple_server import WSGIServer, make_server

from cockpit_briefs import Briefs, brief_route, git_spec_resolver
from cockpit_portfolio import DEFAULT_ATQ_TIMEOUT, PORTFOLIO_PATHS, Portfolio, portfolio_route
from dev_backend import read_object, read_sse, response, sse
from dev_chat import MAX_HISTORY, STREAM_KEEPALIVE_SECONDS


HOST = "127.0.0.1"
TAILSCALE_V4 = IPv4Network("100.64.0.0/10")
TAILSCALE_V6 = IPv6Network("fd7a:115c:a1e0::/48")


def _is_private_client(raw_ip: str | None) -> bool:
    if not raw_ip:
        return False
    try:
        addr = ip_address(raw_ip.strip().split("%", 1)[0])
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_private:
        return True
    if addr.version == 4:
        return addr in TAILSCALE_V4
    return addr in TAILSCALE_V6


def _bearer_token(environ) -> str | None:
    auth = environ.get("HTTP_AUTHORIZATION", "").strip()
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()
STATIC = Path(__file__).resolve().parent / "dev_web_static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/briefs.js": ("briefs.js", "text/javascript; charset=utf-8"),
    "/portfolio.js": ("portfolio.js", "text/javascript; charset=utf-8"),
}
CONVERSATION = re.compile(r"/api/conversations/([A-Za-z0-9_-]{1,64})")
MESSAGES = re.compile(r"/api/conversations/([A-Za-z0-9_-]{1,64})/messages")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
COOKIE = "ralf_dev_session"
SESSION_TTL = 8 * 60 * 60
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


def password_digest(password, salt):
    return scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)


def encode_password(password):
    if not 16 <= len(password) <= 1024:
        raise ValueError("Use an owner password between 16 and 1024 characters")
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + password_digest(password, salt).hex()


class PasswordSessions:
    """Single-owner sessions. A restart invalidates sessions but preserves chat history."""

    def __init__(self, password="", principal="developer", *, username="", verifier=""):
        if not verifier and not password.strip():
            raise ValueError("Set an owner password verifier or a loopback-only development password")
        if bool(username) != bool(verifier):
            raise ValueError("Set both RALF_WEB_OWNER and RALF_WEB_PASSWORD_HASH")
        self._principal = principal
        self._username = username.encode()
        self._password = password.encode()
        self._verifier = None
        if verifier:
            salt, digest = (bytes.fromhex(value) for value in verifier.split(":", 1))
            if len(salt) != 16 or len(digest) != 64:
                raise ValueError("Invalid RALF_WEB_PASSWORD_HASH")
            self._verifier = salt, digest
        self._tokens = {}
        self._lock = threading.Lock()

    def login(self, candidate, username=""):
        if not isinstance(candidate, str) or not isinstance(username, str) or len(candidate) > 1024:
            return None
        if self._verifier:
            salt, digest = self._verifier
            valid = compare_digest(password_digest(candidate, salt), digest)
            valid = compare_digest(username.encode(), self._username) and valid
        else:
            valid = compare_digest(candidate.encode(), self._password)
        if not valid:
            return None
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._tokens = {key: expiry for key, expiry in self._tokens.items() if expiry > now}
            self._tokens[token] = now + SESSION_TTL
        return token

    @staticmethod
    def cookie_token(environ):
        cookie = SimpleCookie()
        try:
            cookie.load(environ.get("HTTP_COOKIE", ""))
        except CookieError:
            return None
        morsel = cookie.get(COOKIE)
        return morsel.value if morsel is not None else None

    def verify(self, environ):
        token = self.cookie_token(environ)
        with self._lock:
            if self._tokens.get(token, 0) > time.monotonic():
                return self._principal
            self._tokens.pop(token, None)
        return None

    def logout(self, environ):
        with self._lock:
            self._tokens.pop(self.cookie_token(environ), None)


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
        try:
            kind, value = events.get(timeout=STREAM_KEEPALIVE_SECONDS)
        except queue.Empty:
            yield b": keepalive\n\n"
            continue
        if kind == "delta":
            yield sse("delta", {"text": value})
        else:
            yield sse("done", value)
            return


def web_app(store, relay, verify_session, login, *, logout=None, origin=None, briefs=None,
            portfolio=None, portfolio_only=False, trust_private_network=False,
            read_only_token=None):
    auth_required = not (portfolio_only and trust_private_network)
    mode = "portfolio_only" if portfolio_only else "full"

    def cookie(value, *, clear=False):
        suffix = "; Secure" if origin and origin.startswith("https:") else ""
        age = 0 if clear else SESSION_TTL
        return ("Set-Cookie", f"{COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}{suffix}")

    def reply(start_response, status, body=None, headers=()):
        return response(start_response, status, body or {}, [*HEADERS, *headers])

    def application(environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        if portfolio_only and trust_private_network:
            remote = environ.get("REMOTE_ADDR", "")
            if remote and not _is_private_client(remote):
                return reply(start_response, HTTPStatus.FORBIDDEN,
                             {"error": "private_network_only"})
        if method == "GET" and path == "/healthz":
            return reply(start_response, HTTPStatus.OK, {"ok": True, "mode": mode})
        if method == "GET" and path in STATIC_FILES:
            name, kind = STATIC_FILES[path]
            payload = (STATIC / name).read_bytes()
            start_response("200 OK", [("Content-Type", kind),
                                      ("Content-Length", str(len(payload))), *HEADERS])
            return [payload]
        if not path.startswith("/api/"):
            return reply(start_response, HTTPStatus.NOT_FOUND)
        if method == "GET" and path == "/api/config":
            return reply(start_response, HTTPStatus.OK, {
                "mode": mode,
                "auth_required": auth_required,
                "atq_configured": bool(portfolio is not None and portfolio.atq_url),
            })
        if method == "POST":
            request_origin = environ.get("HTTP_ORIGIN")
            if request_origin and origin and request_origin != origin:
                return reply(start_response, HTTPStatus.FORBIDDEN)
            # Portfolio routes are GET-only: their route answers 405 whatever the body type.
            read_only = portfolio is not None and path in PORTFOLIO_PATHS
            if (environ.get("CONTENT_TYPE", "").split(";", 1)[0].lower() != "application/json"
                    and not read_only):
                return reply(start_response, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        if (method, path) == ("POST", "/api/login"):
            if not auth_required or login is None:
                return reply(start_response, HTTPStatus.NOT_FOUND)
            try:
                credentials = read_object(environ)
                token = login(credentials.get("password"), credentials.get("username", ""))
            except ValueError:
                return reply(start_response, HTTPStatus.BAD_REQUEST)
            if token is None:
                return reply(start_response, HTTPStatus.UNAUTHORIZED)
            return reply(start_response, HTTPStatus.OK, {}, [cookie(token)])

        if not auth_required:
            principal = "private-network-viewer"
        else:
            principal = verify_session(environ) if verify_session is not None else None
            if (not principal and read_only_token and portfolio is not None
                    and path in PORTFOLIO_PATHS):
                presented = _bearer_token(environ)
                if presented and compare_digest(presented.encode(), read_only_token.encode()):
                    principal = "portfolio-token-viewer"
        if not isinstance(principal, str) or not principal.strip():
            return reply(start_response, HTTPStatus.UNAUTHORIZED)
        if (method, path) == ("POST", "/api/logout") and logout:
            logout(environ)
            return reply(start_response, HTTPStatus.OK, {}, [cookie("", clear=True)])
        if portfolio is not None:
            handled = portfolio_route(portfolio, principal, method, path,
                                      environ.get("QUERY_STRING", ""))
            if handled is not None:
                return reply(start_response, *handled)
        if portfolio_only or store is None:
            return reply(start_response, HTTPStatus.NOT_FOUND)
        if path == "/api/conversations" and method == "GET":
            return reply(start_response, HTTPStatus.OK,
                         {"conversations": store.conversations(principal)})
        if path == "/api/conversations" and method == "POST":
            return reply(start_response, HTTPStatus.CREATED,
                         {"id": store.create_conversation(principal)})
        if briefs is not None:
            handled = brief_route(briefs, principal, method, path, environ)
            if handled is not None:
                return reply(start_response, *handled)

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


def load_adapter(spec):
    """Import the ATQ adapter named `module:callable`.

    It has the `dev_backend.admission_app` contract and must honour
    `task["idempotency_key"]` (see `cockpit_briefs.Briefs`). The browser server
    calls it only from the authenticated, explicit admission route.
    """
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise SystemExit("--atq-adapter must be MODULE:CALLABLE")
    adapter = getattr(importlib.import_module(module_name), attribute, None)
    if not callable(adapter):
        raise SystemExit(f"--atq-adapter {spec} is not callable")
    return adapter


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description="Run the private development browser chat")
    parser.add_argument("--host", default=HOST, help="Loopback or a specific private IPv4 interface")
    parser.add_argument("--port", type=int, default=8644)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--hash-password", action="store_true", help="Print an owner password verifier")
    parser.add_argument("--chat-port", type=int, default=8643)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--spec-repo", type=Path, default=Path(__file__).resolve().parent,
                        help="local git clone that pinned spec references resolve against")
    parser.add_argument("--atq-adapter", metavar="MODULE:CALLABLE",
                        help="existing idempotent ATQ adapter (admission disabled by default)")
    parser.add_argument("--portfolio-file", type=Path,
                        help="path to canonical design-specs/portfolio/master-portfolio.yaml"
                             " (or set RALF_PORTFOLIO_FILE)")
    parser.add_argument("--atq-url",
                        help="read-only ATQ base URL for live portfolio task enrichment"
                             " (e.g. http://10.10.10.226:8700, or set RALF_ATQ_URL)")
    parser.add_argument("--atq-timeout", type=float, default=DEFAULT_ATQ_TIMEOUT,
                        help="timeout in seconds for read-only ATQ HTTP requests (default 2.0)")
    parser.add_argument("--portfolio-only", action="store_true",
                        help="run standalone read-only Master Portfolio dashboard without chat"
                             " worker, SQLite database, or ATQ admission")
    parser.add_argument("--trust-private-network", action="store_true",
                        help="with --portfolio-only, allow read-only viewing from private"
                             " LAN/Tailscale/loopback clients without password sign-in")
    args = parser.parse_args()
    if args.hash_password:
        print(encode_password(getpass("Owner password: ")))
        return
    if args.trust_private_network and not args.portfolio_only:
        parser.error("--trust-private-network is only permitted with --portfolio-only")
    address = IPv4Address(args.host)
    allow_unspecified = args.portfolio_only and address.is_unspecified
    if (address.is_multicast
            or (address.is_unspecified and not allow_unspecified)
            or (not allow_unspecified and not (address.is_private or address in TAILSCALE_V4))):
        parser.error("Bind a specific private IPv4 interface")
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("Supply both --tls-cert and --tls-key")
    tls = None
    if args.tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.tls_cert, args.tls_key)
    owner = os.environ.get("RALF_WEB_OWNER", "")
    verifier = os.environ.get("RALF_WEB_PASSWORD_HASH", "")
    read_only_token = os.environ.get("RALF_PORTFOLIO_TOKEN", "").strip() or None
    portfolio_path = args.portfolio_file
    if portfolio_path is None:
        env_portfolio = os.environ.get("RALF_PORTFOLIO_FILE", "").strip()
        portfolio_path = Path(env_portfolio) if env_portfolio else None
    if portfolio_path is None:
        print("Portfolio file not configured; pass --portfolio-file or set RALF_PORTFOLIO_FILE",
              file=sys.stderr)
    atq_url = args.atq_url or os.environ.get("RALF_ATQ_URL", "").strip() or None
    try:
        portfolio = Portfolio(portfolio_path, atq_url=atq_url, atq_timeout=args.atq_timeout)
    except ValueError as exc:
        parser.error(str(exc))

    scheme = "https" if tls else "http"
    authority = str(address) if args.port == (443 if tls else 80) else f"{address}:{args.port}"
    origin = f"{scheme}://{authority}"

    if args.portfolio_only:
        if args.trust_private_network:
            verify_fn = None
            login_fn = None
            logout_fn = None
            print("Standalone portfolio-only mode: read-only private LAN/Tailscale access enabled",
                  file=sys.stderr)
        else:
            if not address.is_loopback and not (tls and owner and verifier) and not read_only_token:
                parser.error(
                    "LAN access requires HTTPS + owner verifier, RALF_PORTFOLIO_TOKEN, or"
                    " --trust-private-network in --portfolio-only mode"
                )
            has_password_auth = bool(verifier or os.environ.get("RALF_DEV_WEB_PASSWORD", "").strip())
            if has_password_auth:
                sessions = PasswordSessions(os.environ.get("RALF_DEV_WEB_PASSWORD", ""),
                                            username=owner, verifier=verifier)
                verify_fn, login_fn, logout_fn = sessions.verify, sessions.login, sessions.logout
            else:
                verify_fn, login_fn, logout_fn = None, None, None
        app = web_app(
            None, None, verify_fn, login_fn, logout=logout_fn, origin=origin,
            briefs=None, portfolio=portfolio, portfolio_only=True,
            trust_private_network=args.trust_private_network,
            read_only_token=read_only_token,
        )
        banner = f"Ralf Master Portfolio Dashboard (read-only) on {origin}/"
    else:
        if not address.is_loopback and not (tls and owner and verifier):
            parser.error("LAN access requires HTTPS and a named owner with a password verifier")
        chat_key = os.environ.get("RALF_DEV_CHAT_KEY", "")
        if not chat_key or not chat_key.isascii() or not chat_key.strip():
            raise SystemExit("Set RALF_DEV_CHAT_KEY to the development chat worker key")
        sessions = PasswordSessions(os.environ.get("RALF_DEV_WEB_PASSWORD", ""),
                                    username=owner, verifier=verifier)
        if args.db is None:
            args.db = Path.home() / ".ralf-dev" / "chat.sqlite3"
        args.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        admit_task = load_adapter(args.atq_adapter) if args.atq_adapter else None
        if admit_task is None:
            print("ATQ admission disabled; pass --atq-adapter to enable it", file=sys.stderr)
        store = Store(args.db)
        briefs = Briefs(args.db, admit_task=admit_task,
                        resolve_spec=git_spec_resolver(args.spec_repo))
        app = web_app(store, Relay(store, hermes_upstream(args.chat_port, chat_key)),
                      sessions.verify, sessions.login, logout=sessions.logout, origin=origin,
                      briefs=briefs, portfolio=portfolio, read_only_token=read_only_token)
        banner = f"Ralf development chat on {origin}/"

    with make_server(str(address), args.port, app, server_class=ThreadingWSGIServer) as server:
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
            server.base_environ["HTTPS"] = "on"
        print(banner, file=sys.stderr)
        server.serve_forever()


if __name__ == "__main__":
    main()
