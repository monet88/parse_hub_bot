# iOS Shortcut Setup & Operational Guide

Save photos and videos from supported platforms directly into iOS Photos (`Recents`) or Safari/Files via the **Shortcut endpoint** (`127.0.0.1:8788`), without routing media through Telegram.

## 1. Host Setup (Tailscale Funnel)

The bot exposes the **Shortcut endpoint** on `127.0.0.1:8788` (or `0.0.0.0:8788` inside Docker with `--shortcut-bind-all`, published only on `127.0.0.1:8788:8788` in `docker-compose.yaml`).

1. Start the bot (`docker compose up -d --build` or `uv run bot.py`).
2. Expose port `8788` over public HTTPS using **Tailscale Funnel**:

```bash
tailscale funnel --bg 8788
```

Check the assigned `https://<node>.<tailnet>.ts.net` URL with `tailscale funnel status`. Guests do **not** need to join your tailnet.

### Optional: Cloudflared Tunnel Alternative

If you prefer Cloudflare Tunnel instead of Tailscale Funnel:

1. Point a Cloudflared Public Hostname to `http://127.0.0.1:8788`.
2. Set `SHORTCUT_TRUST_CF_HEADER=true` in `.env` and restart the bot so per-IP rate limiting reads `CF-Connecting-IP` instead of `X-Forwarded-For` (leave `SHORTCUT_TRUST_CF_HEADER=false` under Tailscale Funnel to prevent header spoofing).
3. Update the Shortcut's `Server URL` Import Question to your Cloudflare hostname.

> **Note:** Cloudflare enforces a 100-second origin timeout per HTTP request; the `POST /api/v1/jobs?wait=15` + `202` polling flow keeps every request well under that limit.

## 2. Issue Shortcut Tokens (`/admin`)

1. Open a private chat with the bot as an **Administrator** and send `/admin`.
2. Open **Shortcut Tokens** (`🔑 Shortcut Tokens`), create a named token (for example `iphone-owner` or `guest-alice`), and copy the one-time secret.
3. Revoke any token at any time from the same `/admin` menu; polling and `?dl=<ticket>` downloads immediately return `401`.
4. Optional static seeds can also be set in `.env` via `SHORTCUT_API_TOKENS='{"iphone":"replace-with-random-secret-16plus"}'`.

## 3. Verify with `scripts/shortcut_smoke.py`

Before building the Shortcut on iPhone, verify both local and public HTTPS endpoints:

```bash
# Local loopback check
SHORTCUT_SMOKE_TOKEN="<your-token>" uv run python scripts/shortcut_smoke.py \
  --url "https://www.xiaohongshu.com/explore/<id>"

# Live Tailscale Funnel check
SHORTCUT_SMOKE_TOKEN="<your-token>" uv run python scripts/shortcut_smoke.py \
  --base-url "https://<node>.<tailnet>.ts.net" \
  --url "https://www.xiaohongshu.com/explore/<id>"
```

The smoke script checks `GET /health`, unauthenticated and invalid-token rejection, `POST /api/v1/jobs?wait=15` with `202` polling, Bearer file download, HTTP `Range` (`206`), and `?dl=<ticket>` download without printing raw secrets.

## 4. Build the iOS Shortcut (Once on iPhone)

Because iOS 15+ rejects unsigned `.shortcut` files, assemble the Shortcut once in the iOS **Shortcuts** app and share it via an iCloud Shortcut Link.

### Import Questions (Settings -> Import Questions)

Add two Import Questions so each person only pastes their URL and token on import:

1. **Server URL** — Text, e.g. `https://<node>.<tailnet>.ts.net` (no trailing slash).
2. **Bearer Token** — Text, the secret from `/admin`.

Enable **Show in Share Sheet** (accepts URLs and Text).

### Actions Recipe

1. **Continue in Shortcuts App**
   - Place this first so large downloads and Photos saves are not killed by Share Sheet memory limits.
2. **Input with Clipboard Fallback** (never overwrite the Clipboard)
   - `If` **Shortcut Input** `has any value`:
     - `Set Variable` `RawInput` to **Shortcut Input**
   - `Otherwise`:
     - `Get Clipboard`
     - `Set Variable` `RawInput` to **Clipboard**
   - `End If`
3. **Submit Download Job (`POST /api/v1/jobs?wait=15`)**
   - **Get Contents of URL**:
     - URL: `<Server URL>/api/v1/jobs?wait=15`
     - Method: `POST`
     - Headers:
       - `Authorization`: `Bearer <Bearer Token>`
       - `Content-Type`: `application/json`
     - Request Body: `JSON` -> `text`: `RawInput`
   - `Set Variable` `Job` to **Contents of URL**
4. **Check for Immediate Error**
   - `Get Dictionary Value` for `ok` in `Job`
   - `If` `ok` is `false` (or `Job` has no `job_id`):
     - `Get Dictionary Value` for `message` in `Job`
     - `Show Alert` (title: `Download Failed`, body: `message`) and `Stop This Shortcut`
   - `End If`
5. **Poll While `queued` or `running` (`202` Polling Loop)**
   - `Get Dictionary Value` for `job_id` in `Job` -> `Set Variable` `JobId`
   - `Get Dictionary Value` for `status` in `Job` -> `Set Variable` `Status`
   - `Repeat` `20` times:
     - `If` `Status` is `ready` or `Status` is `failed`:
       - (skip wait; or exit loop)
     - `Otherwise`:
       - `Wait` `3` seconds
       - **Get Contents of URL** (`GET <Server URL>/api/v1/jobs/<JobId>`, Header `Authorization: Bearer <Bearer Token>`) -> `Set Variable` `Job`
       - `Get Dictionary Value` for `status` in `Job` -> `Set Variable` `Status`
     - `End If`
   - `End Repeat`
   - `If` `Status` is not `ready`:
     - `Get Dictionary Value` for `message` in `Job`
     - `Show Alert` (`Download Failed`, `message`) and `Stop This Shortcut`
   - `End If`
6. **Save Media (`Repeat with Each` over `items`)**
   - `Get Dictionary Value` for `items` in `Job`
   - `Repeat with Each` item in `items`:
     - `Get Dictionary Value` for `save_target` in `Repeat Item` -> `Set Variable` `Target`
     - `If` `Target` is `photos` (`<= 250 MB`):
       - `Get Dictionary Value` for `download_path` in `Repeat Item` -> `Set Variable` `DlPath`
       - **Get Contents of URL** (`GET <Server URL><DlPath>`, Header `Authorization: Bearer <Bearer Token>`)
       - **Save to Photo Album** -> `Recents`
     - `Otherwise` (`files`, `> 250 MB`):
       - `Get Dictionary Value` for `ticket_download_path` in `Repeat Item` -> `Set Variable` `TicketPath`
       - **Open URLs** -> `<Server URL><TicketPath>` (opens in Safari / Files using the short-lived `?dl=<ticket>` without placing the Bearer token in a URL)
     - `End If`
   - `End Repeat`
7. **Completion Notification**
   - `Count` `items` -> `Set Variable` `ItemCount`
   - **Show Notification**: `Saved <ItemCount> item(s) from ParseHubBot.`

## 5. Share via iCloud Shortcut Link

1. In the Shortcuts app, tap **Share** -> **Copy iCloud Link**.
2. Send the iCloud Shortcut Link together with each guest's own **Shortcut token** (created in `/admin`).
3. When a guest imports the link, iOS prompts for `Server URL` and `Bearer Token` via the Import Questions.
