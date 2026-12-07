"""Private development smoke test for the C3 browser chat. Author: Claude.

Run against a live dev_chat worker (started with the real Ralf --identity) and
dev_web.py on loopback. Reads the development password from RALF_DEV_WEB_PASSWORD.
It exercises the same HTTP contract the browser uses and prints a JSON report.

Exit status is non-zero if any automated check fails. The "identity" check is a
heuristic (the reply mentions Ralf); read the printed reply to confirm it.
"""

import argparse
import http.client
import json
import os
import secrets
import sys
import time
from urllib.parse import urlsplit

from dev_backend import read_sse


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8644")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("The smoke test only targets a loopback development server")
    password = os.environ.get("RALF_DEV_WEB_PASSWORD", "")
    if not password:
        raise SystemExit("Set RALF_DEV_WEB_PASSWORD")

    cookie = None

    def request(method, path, body=None):
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=600)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        return connection, connection.getresponse()

    def send(conversation, message_id, message):
        start = time.monotonic()
        connection, reply = request("POST", f"/api/conversations/{conversation}/messages",
                                    {"message_id": message_id, "message": message})
        try:
            if reply.status != 200:
                return {"http": reply.status}
            if reply.getheader("Content-Type", "").startswith("application/json"):
                return {"http": 200, "duplicate": True, **json.loads(reply.read())["turn"]}
            deltas, first, result = 0, None, {}
            for event, data in read_sse(reply):
                if event == "delta":
                    deltas += 1
                    first = first if first is not None else round(time.monotonic() - start, 2)
                elif event == "done":
                    result = data
            return {"http": 200, "deltas": deltas, "first_delta_s": first,
                    "total_s": round(time.monotonic() - start, 2), **result}
        finally:
            connection.close()

    report, checks = {}, {}
    connection, reply = request("POST", "/api/conversations", {})
    checks["unauthenticated_rejected"] = reply.status == 401
    connection.close()

    connection, reply = request("POST", "/api/login", {"password": password})
    if reply.status != 200:
        raise SystemExit(f"Login failed with HTTP {reply.status}")
    cookie = reply.getheader("Set-Cookie").split(";")[0]
    connection.close()

    connection, reply = request("POST", "/api/conversations", {})
    conversation = json.loads(reply.read())["id"]
    connection.close()
    report["conversation"] = conversation

    word = "smoke" + secrets.token_hex(3)
    first_id = "smoke-" + secrets.token_hex(8)
    report["first"] = send(conversation, first_id,
                           f"In one sentence, who are you? Also remember the word {word}.")
    checks["streamed_incrementally"] = report["first"].get("deltas", 0) > 1
    checks["first_complete"] = report["first"].get("status") == "complete"
    checks["identity_mentions_ralf"] = "ralf" in report["first"].get("reply", "").lower()

    report["duplicate"] = send(conversation, first_id,
                               f"In one sentence, who are you? Also remember the word {word}.")
    checks["duplicate_not_rerun"] = (report["duplicate"].get("duplicate") is True
                                     and report["duplicate"].get("reply")
                                     == report["first"].get("reply"))

    report["follow_up"] = send(conversation, "smoke-" + secrets.token_hex(8),
                               "What word did I ask you to remember? Reply with the word only.")
    checks["session_context"] = word in report["follow_up"].get("reply", "")

    connection, reply = request("GET", f"/api/conversations/{conversation}")
    turns = json.loads(reply.read())["turns"]
    connection.close()
    checks["history_persisted"] = [turn["status"] for turn in turns] == ["complete", "complete"]

    connection, reply = request("POST", "/atq/tasks", {"title": "smoke"})
    checks["no_enqueue_route"] = reply.status == 404
    connection.close()

    report["checks"] = checks
    print(json.dumps(report, indent=2))
    print(f"Reopen http://{url.hostname}:{url.port}/#{conversation} in a browser to check "
          "restored history and to take a screenshot.", file=sys.stderr)
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
