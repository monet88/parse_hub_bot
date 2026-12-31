# VPS Deployment & Cookie Watchdog (`pancake-vps`)

`parse_bot` runs 24/7 in Docker on `pancake-vps` (Ubuntu 24.04 x86_64, 2 vCPU, 3.8 GiB RAM, shared with the host's `pancake-*` POS services) under `/opt/parse-hub-bot`.

## Runtime Layout & Compose Invariants

- **Compose file:** `docker-compose.vps.yaml` (tracked in git alongside the GPU/local `docker-compose.yaml`).
- **Persistent volumes:** `parse_hub_bot_data` (`/app/data`) and `parse_hub_bot_logs` (`/app/logs`).
- **No GPU / no `tmpfs`:** Omit NVIDIA GPU device reservations (the VPS has no GPU; video transcodes fall back to `libx264` CPU) and keep `/app/downloads` disk-backed instead of `tmpfs: 2G` so large downloads do not starve the 3.8 GiB host.
- **Resource & log caps:** `cpus: "1.0"`, `mem_limit: 1500m`, `memswap_limit: 2g`, and `json-file` log rotation (`max-size: "10m"`, `max-file: "3"`) protect co-located `pancake-*` services and the 33 GB disk.
- **Loopback-only ports:** `127.0.0.1:8787:8787` (Cookie Sync) and `127.0.0.1:8788:8788` (Shortcut API / `/health`).
- **Single-poller rule:** Keep the local Windows `parse_bot` container (`restart=no`) and Scheduled Task `ParseHubBot-Watchdog` disabled while the VPS bot is active to avoid `BOT_TOKEN` polling conflicts.

## iOS Shortcut HTTPS Ingress (`cloudflared`)

- **Tunnel routing:** Expose only `127.0.0.1:8788` through the host's `cloudflared` ingress (`/etc/cloudflared/config.yml`) under a dedicated subdomain (`https://<shortcut-domain>` -> `http://127.0.0.1:8788`). Never route `127.0.0.1:8787` (`/cookie-sync`) through `cloudflared`.
- **Trusted client IP:** Set `SHORTCUT_TRUST_CF_HEADER=true` in `/opt/parse-hub-bot/.env` and recreate `parse_bot` so rate limiting reads `CF-Connecting-IP`.
- **Validate before reload:** Run `/usr/bin/cloudflared tunnel --config /etc/cloudflared/config.yml ingress validate` before `systemctl restart pancake-cloudflared`, then verify end-to-end with `uv run python scripts/shortcut_smoke.py --base-url https://<shortcut-domain> --url <URL>`.

## Proactive Cookie Watchdog & Renewal

- **12-hour expiry check:** `parse-bot-cookie-check.timer` triggers `/opt/parse-hub-bot/scripts/vps_cookie_watchdog.py` (symlinked at `/usr/local/bin/parse-cookie-check`) every 12 hours, tracking alert state in `/opt/parse-hub-bot/.cookie_watchdog_state.json`.
- **Probe & deduplication:** Inside `parse_bot`, it runs `ParseService.probe_<platform>_session` for `facebook`, `instagram`, and `threads`. Only `422`/missing sessions send a deduplicated Vietnamese Telegram alert to `ADMIN_IDS`; transient `503`/network errors do not alert or clear state, and recovery sends a single notice once `ok` returns.
- **Renewal (keep secondary Meta accounts on the VPS IP):**
  - Run `%LOCALAPPDATA%\parse-hub-bot\Sync-Cookie-VPS.cmd` on Windows: it opens SSH `-D 127.0.0.1:1089` (SOCKS5 through `pancake-vps`) and `-L 127.0.0.1:8787:127.0.0.1:8787`, launches the isolated Chrome profile `vps-chrome-profile` with `extension/cookie-sync`, and closes the tunnels when Chrome exits.
  - Fallback: paste refreshed cookies directly in Telegram via `/admin`.

## Common Operations

```bash
# Tail live bot logs
ssh pancake-vps "docker logs parse_bot --tail 50"

# Run in-container diagnostics / smoke scripts
ssh pancake-vps "docker exec parse_bot python scripts/facebook_live_smoke.py --url <URL>"

# Trigger cookie expiry check immediately
ssh pancake-vps "parse-cookie-check"

# Pull latest code and rebuild on VPS
ssh pancake-vps "cd /opt/parse-hub-bot && git pull && docker compose -f docker-compose.vps.yaml up -d --build && docker builder prune -f"
```
