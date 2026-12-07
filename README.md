<!-- Author: Codex -->

# Ralf Web

Repository for the Ralf engineering cockpit.

## Private development chat

Use the Python interpreter from a separate, clean Hermes Agent installation
with `run_agent` importable in isolated Python mode. Use the AI2 local Qwen4 admission endpoint
at `127.0.0.1:8791`. Pass a development-only bearer key through
`RALF_DEV_CHAT_KEY`. The example key below is a synthetic smoke-test value.

```sh
RALF_DEV_CHAT_KEY=synthetic-dev-key ~/hermes-agent/.venv/bin/python -B dev_chat.py --model Qwen4-35B-A3B
```

The launcher starts a dedicated worker at `127.0.0.1:8643` with a temporary
Hermes profile, plugin discovery disabled, and an empty model toolset. It
aborts if Hermes exposes any tools. The worker uses a small JSON chat endpoint
over Hermes' agent runtime. Reuse the session ID to continue a conversation
while the worker is running.

```sh
curl -fsS http://127.0.0.1:8643/api/sessions/smoke/chat \
  -H 'Authorization: Bearer synthetic-dev-key' \
  -H 'Content-Type: application/json' \
  -d '{"message":"Reply with hello."}'
```

Task admission belongs to the backend. Mount
`dev_backend.admission_app(verify_session, admit_task)` in the authenticated
backend for `POST /atq/tasks`. The injected verifier must validate the backend
session and return its principal ID. The injected ATQ adapter receives that ID
and the task object only after successful authentication. The chat key has no
authority to admit tasks.

## Verification

```sh
python3 -B -m unittest -v
```

The tests use synthetic agents, sessions, and HTTP requests. For the separate
loopback smoke test, run the launch and curl commands above on a development
machine with Hermes and a local model installed. Repeat the curl command with
the same session ID to check continuation. Check the worker's listening address
with `ss -ltnp 'sport = :8643'` on Linux. The worker should appear only at
`127.0.0.1:8643`. Remove the authorization header from the curl request to
verify HTTP 401, then POST to `/atq/tasks` on the chat port with the chat key to
verify HTTP 404.
