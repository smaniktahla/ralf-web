"""Isolated development Hermes chat process. Author: Codex."""

import argparse
from hmac import compare_digest
from http import HTTPStatus
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from wsgiref.simple_server import make_server

from dev_backend import read_object, response


HOST = "127.0.0.1"
MODEL_URL = "http://127.0.0.1:8791/v1"
CHAT_PATH = re.compile(r"/api/sessions/([a-zA-Z0-9_-]{1,64})/chat")
WORKER = """
import sys
sys.path.insert(0, sys.argv[1])
from dev_chat import run_worker
run_worker(sys.argv[2], int(sys.argv[3]))
"""


def launch(model, port, chat_key, *, run=subprocess.run):
    """Start a clean child using the development Hermes installation."""
    if not chat_key or not chat_key.isascii() or not chat_key.strip():
        raise ValueError("Set RALF_DEV_CHAT_KEY to a development-only bearer key")
    with TemporaryDirectory(prefix="ralf-dev-chat-") as profile:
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


def chat_turn(agent_factory, model):
    agent = agent_factory(
        model=model, base_url=MODEL_URL, api_key="local", provider="custom",
        enabled_toolsets=[], skip_context_files=True, skip_memory=True,
        quiet_mode=True,
    )

    def turn(message, history):
        # Reject unexpected tools even if Hermes changes its toolset defaults.
        if agent.tools or agent.valid_tool_names:
            raise RuntimeError("Development Hermes must have zero tools")
        result = agent.run_conversation(message, conversation_history=history)
        if not result.get("completed") or not isinstance(result.get("final_response"), str):
            raise RuntimeError("Hermes did not complete the chat turn")
        return result["final_response"]

    if agent.tools or agent.valid_tool_names:
        raise RuntimeError("Development Hermes must have zero tools")
    return turn


def chat_app(turn, chat_key):
    sessions = {}
    expected = f"Bearer {chat_key}".encode()

    def application(environ, start_response):
        match = CHAT_PATH.fullmatch(environ["PATH_INFO"])
        if environ["REQUEST_METHOD"] != "POST" or match is None:
            return response(start_response, HTTPStatus.NOT_FOUND, {})
        authorization = environ.get("HTTP_AUTHORIZATION", "").encode("latin-1")
        if not compare_digest(authorization, expected):
            return response(start_response, HTTPStatus.UNAUTHORIZED, {})
        try:
            body = read_object(environ)
        except ValueError:
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        message = body.get("message")
        if body.keys() != {"message"} or not isinstance(message, str) or not message.strip():
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        session = match[1]
        history = sessions.get(session, [])
        answer = turn(message, history.copy())
        sessions[session] = history + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": answer},
        ]
        return response(start_response, HTTPStatus.OK, {"message": answer})

    return application


def serve(port, application, *, server_factory=make_server):
    with server_factory(HOST, port, application) as server:
        server.serve_forever()


def run_worker(model, port):
    from run_agent import AIAgent

    serve(port, chat_app(chat_turn(AIAgent, model), os.environ["RALF_DEV_CHAT_KEY"]))


def main():
    parser = argparse.ArgumentParser(description="Run the loopback development chat")
    parser.add_argument("--model", required=True)
    parser.add_argument("--port", type=int, default=8643)
    args = parser.parse_args()
    launch(args.model, args.port, os.environ.get("RALF_DEV_CHAT_KEY", ""))


if __name__ == "__main__":
    main()
