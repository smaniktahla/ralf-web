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

## Cockpit overview (read-only)

Open **Overview** after signing in. It lists the admitted ATQ tasks with
status, title, repo and last activity. When ATQ explicitly links a task to a
PR, that PR is shown in the task's row. A linked PR the
listing did not return, such as an older merged PR, is then fetched by number
(at most 25 lookups per refresh). If it still cannot be fetched, the view says it is
missing. Without `pr_numbers` the task's PR link shows as unavailable; it is
never inferred from the task's branch, because branch names can be reused.
Open PRs not linked by ATQ are listed separately as unlinked. A PR whose state
GitHub did not report is named, and that repo's open PR list is not claimed
complete. Tasks are shown 25 per page; **Previous tasks** and
**Next tasks** fetch other pages (`GET /api/overview?page=N`), and PRs are
fetched for every repo on the shown page. Open PRs are listed in their own
pass, so they appear even when older than the fetched history. The open list
is claimed complete only when it fit in one page or the full history was
fetched, since a PR closing between page reads can shift another out of view.
If a repo has more PRs than the fetch limit (10 pages of 100 per pass), or
GitHub returns PR records the view cannot read, that repo's list is marked
incomplete. If a later page of a repo's open-PR listing fails (including
when the request budget or rate limit runs out), the PRs already fetched are
still shown and linked, and that repo's list is marked incomplete with the
reason. If an ATQ read fails after returning records for the current ledger
page, those records stay visible and further records are marked unavailable.
If every ATQ record on a page lacks a task ID,
the view says so instead of reporting no tasks. Every refresh fetches live from both
sources; nothing is cached. The view shows when each source was last
successfully read. By-number PR lookups show their own time and never
refresh the time shown for a repo's PR list.
Values a source did not return are shown as *not reported* or *unavailable*;
the view never infers them. The only route is `GET /api/overview`, and other
methods return HTTP 405. The view offers no actions that change ATQ or GitHub.

Enable the built-in read-only readers (contracts in `cockpit_overview.py`):

```sh
RALF_ATQ_TASKS_URL=https://ATQ-HOST/tasks python3 -B dev_web.py \
  --atq-reader cockpit_overview:atq_http_tasks \
  --github-reader cockpit_overview:github_public_pulls
```

`atq_http_tasks` reads the [ATQ task endpoint](https://github.com/smaniktahla/atq/blob/main/main.py#L172-L197)
using `GET /tasks?limit=2000&include_deferred=true`. The reader consumes
the `tasks` list in the response and leaves out proposed and backlog tasks.
It uses the first line of `instructions` (up to 140 characters, as on the ATQ
board) as the title, `updated_at` as last activity, and `context.repo` as the
repository. It links a PR when the dispatcher's `result.pr_url` names a
GitHub PR in that same repository. If the ATQ listing reaches its task limit,
the end of the ledger is marked unavailable. A custom `--atq-reader
MODULE:CALLABLE` can supply the normalized fields described in
`cockpit_overview.py`.
`github_public_pulls` sends only unauthenticated GETs, one per page per
pass per repo, plus one GET per ATQ-linked PR looked up by number, so private
repos show as unavailable. Neither reader uses credentials. The built-in GitHub
readers share a budget of 30 requests per refresh, half of GitHub's
unauthenticated hourly quota. They send no more requests after GitHub reports
the quota spent. Repos and lookups past that point show as unavailable or
incomplete. The view states how many requests were used and why they stopped.
Any other lister with the same contract can be passed as `MODULE:CALLABLE`.
Without a flag, or if a read fails before returning records, that source shows as unavailable. Without
ATQ data, the overview fetches nothing from GitHub. A merge is shown only when
GitHub reports a `merged_at` timestamp.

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
