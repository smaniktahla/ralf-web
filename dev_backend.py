"""Development backend HTTP action. Author: Codex."""

import json
from http import HTTPStatus


def response(start_response, status, body, headers=()):
    payload = json.dumps(body).encode()
    start_response(
        f"{status.value} {status.phrase}",
        [("Content-Type", "application/json"), ("Content-Length", str(len(payload))),
         *headers],
    )
    return [payload]


def sse(event, data):
    """Encode one server-sent event with a single JSON data line."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def read_sse(lines):
    """Yield (event, JSON data) pairs from an iterable of SSE byte lines."""
    event, data = "message", []
    for raw in lines:
        line = raw.decode().rstrip("\r\n")
        if not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


def read_object(environ, limit=65536):
    size = int(environ.get("CONTENT_LENGTH") or 0)
    if not 0 < size <= limit:
        raise ValueError("Invalid request size")
    body = json.loads(environ["wsgi.input"].read(size))
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object")
    return body


def admission_app(verify_session, admit_task):
    """Build a WSGI action with a trusted backend session verifier and ATQ adapter.

    The verifier returns a nonempty principal ID only for an authenticated session.
    The adapter takes the principal ID and task object and returns a task ID.
    """
    def application(environ, start_response):
        if (environ["REQUEST_METHOD"], environ["PATH_INFO"]) != ("POST", "/atq/tasks"):
            return response(start_response, HTTPStatus.NOT_FOUND, {})
        principal = verify_session(environ)
        if not isinstance(principal, str) or not principal.strip():
            return response(start_response, HTTPStatus.UNAUTHORIZED, {})
        try:
            task = read_object(environ)
        except ValueError:
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        if not task:
            return response(start_response, HTTPStatus.BAD_REQUEST, {})
        task_id = admit_task(principal, task)
        return response(start_response, HTTPStatus.ACCEPTED, {"task_id": task_id})

    return application
