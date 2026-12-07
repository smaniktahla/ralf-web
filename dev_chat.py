"""Isolated development Hermes chat process. Author: Codex; C3 streaming by Claude."""

import argparse
from hmac import compare_digest
from http import HTTPStatus
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from wsgiref.simple_server import make_server

from dev_backend import read_object, response, sse


HOST = "127.0.0.1"
MODEL_URL = "http://127.0.0.1:8791/v1"
CHAT_PATH = re.compile(r"/api/sessions/([a-zA-Z0-9_-]{1,64})/chat(/stream)?")
IDENTITY_FILE = "ralf-identity.md"
MAX_BODY = 2 * 1024 * 1024
MAX_HISTORY = 2000
WORKER = """
import sys
sys.path.insert(0, sys.argv[1])
from dev_chat import run_worker
run_worker(sys.argv[2], int(sys.argv[3]))
"""


def launch(model, port, chat_key, *, identity=None, run=subprocess.run):
    """Start a clean child using the development Hermes installation.

    ``identity`` is an optional path to the private Ralf identity prompt. It is
    copied into the temporary profile and never stored in this repository.
    """
    if not chat_key or not chat_key.isascii() or not chat_key.strip():
        raise ValueError("Set RALF_DEV_CHAT_KEY to a development-only bearer key")
    with TemporaryDirectory(prefix="ralf-dev-chat-") as profile:
        if identity is not None:
            shutil.copyfile(identity, Path(profile, IDENTITY_FILE))
        env = {
            "PATH": os.defpath,
            "HOME": profile,
            "HERMES_HOME": profile,
            "HERMES_SAFE_MODE": "1",
            "RALF_DEV_CHAT_KEY": chat_key,
        }
        return run(
            [sys.executable, "-I", "-c", WORKER, str(Path(__file__).resolve().parent),
             model, str(port)],
            env=env, cwd=profile, check=True,
        )


def chat_turn(agent_factory, model, identity=None):
    sink = [None]

    def on_delta(text):
        if isinstance(text, str) and text and sink[0] is not None:
            sink[0](text)

    options = {}
    if identity:
        options["ephemeral_system_prompt"] = identity
    agent = agent_factory(
        model=model, base_url=MODEL_URL, api_key="local", provider="custom",
        enabled_toolsets=[], skip_context_files=True, skip_memory=True,
        quiet_mode=True, stream_delta_callback=on_delta, **options,
    )

    def turn(message, history, on_text=None):
        # Reject unexpected tools even if Hermes changes its toolset defaults.
        if agent.tools or agent.valid_tool_names:
            raise RuntimeError("Development Hermes must have zero tools")
        sink[0] = on_text
        try:
            result = agent.run_conversation(message, conversation_history=history)
        finally:
            sink[0] = None
        if not result.get("completed") or not isinstance(result.get("final_response"), str):
            raise RuntimeError("Hermes did not complete the chat turn")
        return result["final_response"]

    if agent.tools or agent.valid_tool_names:
        raise RuntimeError("Development Hermes must have zero tools")
    return turn


def valid_history(history):
    return isinstance(history, list) and len(history) <= MAX_HISTORY and all(
        isinstance(item, dict) and item.keys() == {"role", "content"}
        and item["role"] in ("user", "assistant") and isinstance(item["content"], str)
        for item in history)


def chat_app(turn, chat_key):
    # In-memory history is only for direct C2 callers. The browser backend sends its
    # persisted history with every turn, so a worker restart loses no model context.
    sessions = {}
    expected = f"Bearer {chat_key}".encode()

    def remember(session, history, message, answer):
        sessions[session] = history + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": answer},
        ]

    def stream(session, message, history, keep):
        events = queue.Queue()

        def work():
            try:
                answer = turn(message, history.copy(), lambda text: events.put(("delta", text)))
            except Exception:
                events.put(("error", None))
                return
            if keep:
                remember(session, history, message, answer)
            events.put(("done", answer))

        threading.Thread(target=work, daemon=True).start()
        yield b": open\n\n"
        while True:
            kind, value = events.get()
            if kind == "delta":
                yield sse("delta", {"text": value})
            elif kind == "done":
                yield sse("done", {"message": value})
                return
            else:
                yield sse("error", {})
                return

    def application(environ, start_response):
        match = CHAT_PATH.fullmatch(environ["PATH_INFO"])
        if environ["REQUEST_METHOD"] != "POST" or match is None:
            return response(start_response, HTTPStatus.NOT_FOUND, {})
        authorization = environ.get("HTTP_AUTHORIZATION", "").encode("latin-1")
        if not compare_digest(authorization, expected):
            return response(start_response, HTTPStatus.UNAUTHORIZED, {})
        try:
            body = read_object(environ, MAX_BODY)
        except ValueError:
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        message = body.get("message")
        if (body.keys() - {"history"} != {"message"} or not isinstance(message, str)
                or not message.strip()):
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        session = match[1]
        keep = "history" not in body
        history = sessions.get(session, []) if keep else body["history"]
        if not valid_history(history):
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        if match[2]:
            start_response("200 OK", [("Content-Type", "text/event-stream"),
                                      ("Cache-Control", "no-store")])
            return stream(session, message, history, keep)
        answer = turn(message, history.copy())
        if keep:
            remember(session, history, message, answer)
        return response(start_response, HTTPStatus.OK, {"message": answer})

    return application


def serve(port, application, *, server_factory=make_server):
    with server_factory(HOST, port, application) as server:
        server.serve_forever()


def run_worker(model, port):
    # Refuse to serve a generic agent under the Ralf label.
    identity_file = Path(os.environ["HERMES_HOME"], IDENTITY_FILE)
    identity = identity_file.read_text() if identity_file.is_file() else ""
    if not identity.strip():
        raise SystemExit("The Ralf identity prompt is missing or empty; pass --identity")

    from run_agent import AIAgent

    serve(port, chat_app(chat_turn(AIAgent, model, identity),
                         os.environ["RALF_DEV_CHAT_KEY"]))


def main():
    parser = argparse.ArgumentParser(description="Run the loopback development chat")
    parser.add_argument("--model", required=True)
    parser.add_argument("--port", type=int, default=8643)
    parser.add_argument("--identity", type=Path, required=True,
                        help="private Ralf identity prompt file (kept outside the repo)")
    args = parser.parse_args()
    launch(args.model, args.port, os.environ.get("RALF_DEV_CHAT_KEY", ""),
           identity=args.identity)


if __name__ == "__main__":
    main()
