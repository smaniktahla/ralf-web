<!-- Author: Antigravity (Workstream E — Master Portfolio Management) -->

# Master Portfolio Dashboard — Operational Runbook

The Ralf Web Master Portfolio Dashboard runs in two supported modes:

1. **Embedded inside full Ralf Web** (`dev_web.py --portfolio-file ... --atq-url ...`): authenticated behind Ralf Web's owner login and HTTPS alongside Chat, Briefs, and Overview (PR #9).
2. **Standalone Operational Mode** (`dev_web.py --portfolio-only`): strictly read-only, zero LLM inference, zero SQLite DB, zero chat worker (`RALF_DEV_CHAT_KEY` not required), and zero ATQ write/admission routes. Stays up 24/7 even when the LLM chat backend or GPU inference services restart.

## Live Homelab Deployment (`docker2:18640`)

- **Host:** `docker2` (LAN `10.10.10.253`, Tailscale `100.81.241.9`)
- **LAN URL:** `http://10.10.10.253:18640/`
- **Tailscale URL:** `http://100.81.241.9:18640/`
- **Health endpoint:** `GET /healthz` (`{"ok": true, "mode": "portfolio_only"}`)
- **API endpoints (strictly `GET`-only; mutations return `405`):**
  - `GET /api/config`
  - `GET /api/portfolio` (supports `portfolio`, `state`, `priority`, `verification_status`, `only_blocked`, `only_decisions`, `only_stale`, `only_atq_alerts`, `stale_days`, `q`)
  - `GET /api/portfolio/exceptions` (JSON + Markdown digest)
- **Live ATQ read-only enrichment:** `RALF_ATQ_URL=http://10.10.10.226:8700` (2s timeout; degrades gracefully to YAML-only if ATQ is unreachable).
- **Stack directory on `docker2`:** `/home/salil/docker/ralf-portfolio-dashboard/`

## Security & Network Boundary

- **NEVER expose to the public internet** (no Cloudflare Tunnel, no public NPM proxy host).
- Docker publishes port `18640` **only** to `10.10.10.253` (LAN), `100.81.241.9` (Tailscale), and `127.0.0.1`.
- Container runs non-root (`ralfweb`), `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, and mounts `./data:/data:ro`.
- `--trust-private-network` is only permitted together with `--portfolio-only` and enforces a source-IP allowlist (loopback, RFC1918 private LAN, and Tailscale `100.64.0.0/10` / `fd7a:115c:a1e0::/48`; public IPs receive `403 Forbidden`).
- For token-protected automation/access in standalone mode, omit `--trust-private-network` and set `RALF_PORTFOLIO_TOKEN=<read-only-token>` (`Authorization: Bearer ...`) or standard owner verifier (`RALF_WEB_OWNER` + `RALF_WEB_PASSWORD_HASH` + TLS).

## Refreshing `master-portfolio.yaml` (Zero Downtime / No Rebuild)

Because `/home/salil/docker/ralf-portfolio-dashboard/data` is bind-mounted read-only into `/data`, updating the YAML file refreshes the dashboard immediately on the next request:

```sh
# From workstation / ai1 after editing design-specs/portfolio/master-portfolio.yaml:
scp design-specs/portfolio/master-portfolio.yaml docker2:/tmp/master-portfolio.yaml
ssh docker2 '/home/salil/docker/ralf-portfolio-dashboard/sync-portfolio.sh /tmp/master-portfolio.yaml && rm -f /tmp/master-portfolio.yaml'
```

## Updating Dashboard Code / Restarting

```sh
ssh docker2 'cd /home/salil/docker/ralf-portfolio-dashboard && docker compose up -d --build'
ssh docker2 'docker logs --tail 30 ralf-portfolio-dashboard'
```

## Note on `ai2` `ralf-web.service` (Observed 2026-12-10)

Read-only inspection of `ralf-web.service` on `ai2` showed it failed at boot (`2026-12-09 03:03:46`, 7s after boot) with `OSError: [Errno 99] Cannot assign requested address` because the `lan.conf` drop-in binds explicitly to `--host 10.10.10.226` (DHCP `enp5s0`) without `RestartSec=` or `After=network-online.target`, exhausting systemd's 5-restart burst limit before DHCP finished acquiring the IP. Running the standalone Portfolio Dashboard on `docker2:18640` avoids touching `ai2` services; when ready to restore `ai2`'s `ralf-web.service`, add `RestartSec=5` (and `StartLimitIntervalSec=120`) to `~/.config/systemd/user/ralf-web.service.d/lan.conf` and restart the user unit.
