<!-- Author: Codex -->

# Ralf Web

Repository for the Ralf engineering cockpit.

## Private development chat

Use the Python interpreter from a separate, clean Hermes Agent installation
with `run_agent` importable in isolated Python mode. Use the AI2 local Qwen4 admission endpoint
at `127.0.0.1:8791`. Pass a development-only bearer key through
`RALF_DEV_CHAT_KEY`. The example key below is a synthetic smoke-test value.

```sh
export RALF_DEV_CHAT_KEY=synthetic-dev-key
~/hermes-agent/.venv/bin/python -B dev_chat.py \
  --model Qwen4-35B-A3B --identity "$HOME/.hermes/profiles/ralf/SOUL.md"
```

The launcher starts a dedicated worker at `127.0.0.1:8643` with a temporary
Hermes profile, plugin discovery disabled, and an empty model toolset. It
aborts if Hermes exposes any tools. Keep the private identity file outside this
repository.

In a second terminal on AI2, start the browser server:

```sh
export RALF_DEV_CHAT_KEY=synthetic-dev-key
export RALF_DEV_WEB_PASSWORD=synthetic-browser-password
python3 -B dev_web.py
```

Open **http://127.0.0.1:8644/** on AI2. From your workstation, establish a private
tunnel with `ssh -N -L 8644:127.0.0.1:8644 ai2` and open the same URL locally.
The chat worker key never goes to the browser. Use non-example development
credentials for actual conversations. The browser backend persists conversation
history and sends a bounded recent context to Hermes.

## Private LAN access

The browser service can bind a specific private IPv4 address. Use a certificate
for that address that your browser trusts and keep its private key outside this
checkout. The Hermes chat worker continues to bind loopback on port 8643.

Generate a password verifier with `python3 -B dev_web.py --hash-password`.
Put the verifier in `RALF_WEB_PASSWORD_HASH` and the named owner in
`RALF_WEB_OWNER` in the browser service's environment. Keep the worker bearer
in `RALF_DEV_CHAT_KEY` as before. Do not put the owner password or bearer in
the repository. Then start the browser service on the private interface:

```sh
python3 -B dev_web.py --host 10.10.10.226 --port 8664 \
  --tls-cert /path/to/lan-cert.pem --tls-key /path/to/lan-key.pem
```

Open **https://10.10.10.226:8664/** and sign in with the configured username
and password. The LAN listener requires HTTPS and its own owner verifier.
Loopback development still supports the existing development password.
Sessions expire after eight hours or on server restart; signing out revokes
the session immediately. Conversation history stays in the same SQLite file.

For direct development diagnostics against the chat worker:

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

The unit tests use synthetic agents, sessions, and HTTP requests. With both
servers running, use the browser server's sign-in password in the same shell
to exercise streaming, authentication, persisted history and message deduplication:

```sh
RALF_DEV_WEB_PASSWORD=synthetic-browser-password python3 -B smoke_dev_web.py
```
 For the separate
loopback smoke test, run the launch and curl commands above on a development
machine with Hermes and a local model installed. Repeat the curl command with
the same session ID to check continuation. Check the worker's listening address
with `ss -ltnp 'sport = :8643'` on Linux. The worker should appear only at
`127.0.0.1:8643`. Remove the authorization header from the curl request to
verify HTTP 401, then POST to `/atq/tasks` on the chat port with the chat key to
verify HTTP 404.
