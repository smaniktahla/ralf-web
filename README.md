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
Hermes profile with plugin discovery disabled. The default development worker has
an empty toolset and aborts if Hermes exposes tools. Keep the private identity
file outside this repository.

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

## Owner web orchestration

On AI2, add the installed Ralf plugin directory to the **loopback chat
worker** command and restart that worker. The HTTPS browser server keeps its
owner login and existing private worker bearer.

```sh
~/hermes-agent/.venv/bin/python -B dev_chat.py \
  --model Qwen4-35B-A3B --identity "$HOME/.hermes/profiles/ralf/SOUL.md" \
  --orchestrator-plugin "$HOME/.hermes/profiles/ralf/plugins/ralf"
```

Normal chat can read the authorized ATQ queue and check GitHub merge state.
For example, ask “Verify PR #6 in smaniktahla/ralf-web on GitHub.”
Start a new message with `/work` to authorize orchestration for that turn,
for example `/work Resume ATQ task 1234abcd and inspect the saved diff`.
These turns use the installed Ralf lane for plans, queue admission and worker
lifecycle. The lane continues to own worker isolation, task authorization,
independent review, verification and PR publication. A previous message's
`/work` prefix does not authorize a later turn.

## Cockpit briefs

Open **Briefs** after signing in. Paste Markdown or enter a pinned spec as
`relative/path@<40-hex commit SHA>`. The browser server reads specs from its
local checkout by default. Use `--spec-repo /path/to/local/clone` to select
another local clone. Creation and explicit saves record provenance and version
history. **Admit to ATQ** submits the saved version in a separate request.

For admission-enabled development, add the existing ATQ adapter to either
browser server launch command, using its importable module and callable:

```sh
python3 -B dev_web.py --atq-adapter MODULE:CALLABLE
```

Without the flag, startup reports that ATQ admission is disabled and admission
requests return HTTP 503 with `atq_unavailable`. The adapter receives
`(principal, task)` and returns a nonempty task ID. It must atomically create
at most one task per `task["idempotency_key"]` and return the same ID on every
replay, including concurrent calls and retries after a lost response or
restart. If a current saved version has the same normalized text as a pending
request, admission replays the original payload and key. Successful responses
include the source `brief_id` and `brief_version` for the returned task.

For each principal, successful admissions of identical normalized text return
the same task ID for 24 hours from admission. At expiry a new admission uses
a fresh request key. The content dedup key is the hex SHA-256 of the UTF-8
prefix `ralf-brief-admission-v1\n` followed by the principal ID and normalized
text, each encoded as UTF-8 and preceded by its byte length as an unsigned
8-byte big-endian integer. Normalization uses NFC, removes an initial BOM,
converts line endings to LF, and trims surrounding empty lines before adding
one final LF. Markdown spacing is preserved.

## Master portfolio view

Open **Portfolio** after signing in (or launch directly in standalone operational
mode) to inspect the canonical strategic portfolio from
`design-specs/portfolio/master-portfolio.yaml` alongside live read-only ATQ
statuses and clickable GitHub PR references, with zero LLM inference while
viewing and no mutation routes.

Point the browser server at your local `design-specs` checkout with
`--portfolio-file` (or `RALF_PORTFOLIO_FILE`), and optionally enable live
read-only ATQ enrichment with `--atq-url` (or `RALF_ATQ_URL`):

```sh
python3 -B dev_web.py \
  --portfolio-file /path/to/design-specs/portfolio/master-portfolio.yaml \
  --atq-url http://10.10.10.226:8700
```

For a dedicated 24/7 read-only operational dashboard that does not depend on
`dev_chat` or SQLite, pass `--portfolio-only`:

```sh
python3 -B dev_web.py --portfolio-only --trust-private-network \
  --host 10.10.10.253 --port 18640 \
  --portfolio-file /path/to/design-specs/portfolio/master-portfolio.yaml \
  --atq-url http://10.10.10.226:8700
```

In `--portfolio-only` mode, the UI opens directly into the Portfolio &
Exceptions view with one-click filter pills, live ATQ status badges, clickable
GitHub PR links, and one-click Markdown copy/download. Use
`--trust-private-network` only on trusted private LAN/Tailscale interfaces
(public source IPs are rejected with `403`), or omit it and set
`RALF_PORTFOLIO_TOKEN` / owner credentials. See
`docs/portfolio-dashboard-ops.md` for the Docker Compose operational runbook.

The backend exposes read-only `GET`-only endpoints (non-`GET` requests on
portfolio routes return `405 Method Not Allowed` with `Allow: GET`):

- `GET /healthz` — lightweight liveness probe (`{"ok": true, "mode": ...}`).
- `GET /api/config` — reports server mode (`full` vs `portfolio_only`), auth
  requirement, and whether live ATQ enrichment is configured.
- `GET /api/portfolio` — reads the YAML file fresh on each request, optionally
  enriches linked ATQ tasks and queue summary counts (falling back gracefully if
  ATQ is offline), and supports query filters (`portfolio`, `state`, `priority`,
  `verification_status`, `only_blocked`, `only_decisions`, `only_stale`,
  `only_atq_alerts`, `stale_days`, `q`).
- `GET /api/portfolio/exceptions` — generates a deterministic
  management-by-exception JSON and Markdown digest listing open executive
  decisions, blocked initiatives, live ATQ escalations/failures and status
  drift, stale/unverified entries, and any broken dependency references.

Without `--portfolio-file` / `RALF_PORTFOLIO_FILE`, the view remains available
and explicitly reports the source as unavailable rather than inventing state.

## Verification

```sh
python3 -B -m unittest -v
```

The unit tests use synthetic agents, sessions, and HTTP requests. Node.js is
required for the browser script test. With both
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
