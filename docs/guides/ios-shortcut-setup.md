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

> **Quick install (pre-signed `.shortcut`):**
> - Locally, run `uv run python scripts/build_ios_shortcut.py --sign` (produces a placeholder-only `AEA1`-signed `dist/ParseHubBot.shortcut` via HubSign), or download it from **GitHub Actions -> `iOS Shortcut Build & Sign`** (or the **Releases** page).
> - Send `ParseHubBot.shortcut` to your iPhone (Telegram Saved Messages / iCloud Drive / Files) and tap to import: iOS will automatically prompt for **`Server URL`** and **`Bearer Token`** via Import Questions.
> - **HubSign note:** `scripts/build_ios_shortcut.py --sign` automatically retries once on transient HubSign (`hubsign.routinehub.services/sign`) timeouts/5xx responses. If both attempts time out, rerun locally or click **Re-run failed jobs** in GitHub Actions. Only set `ROUTINEHUB_API_KEY` if you have a valid HubSign key (an invalid key causes `401` on `routinehub.co/api/v1/sign-shortcut`).

To assemble the Shortcut manually in the iOS **Shortcuts** app instead, follow the steps below:

### Share Sheet & Clipboard Fallback

In shortcut details (`ⓘ`), enable **Show in Share Sheet**. On the **`Receive ... from Share Sheet`** block at the top:
- Restrict accepted types to **`URLs`** and **`Text`**.
- Change **`If there's no input`** from `Continue` to **`Get Clipboard`** (so `Shortcut Input` automatically falls back to the Clipboard when launched directly).

### Actions Recipe

1. **Continue in Shortcuts App**
   - Place this right below the input block so large downloads and Photos saves are not killed by Share Sheet memory limits.
2. **Declare `ServerURL` and `Token`**
   - **Text** (`https://<node>.<tailnet>.ts.net`, no trailing slash) -> **Set Variable** `ServerURL` to `Text`.
   - **Text** (the secret from `/admin`) -> **Set Variable** `Token` to `Text`.
3. **Submit Download Job (`POST /api/v1/jobs?wait=15`)**
   - **URL**: `ServerURL` + `/api/v1/jobs?wait=15` (no spaces).
   - **Get Contents of URL**:
     - URL: the `URL` action output above
     - Method: `POST`
     - Headers: `Authorization`: `Bearer <Token>`
     - Request Body: `JSON` -> `text`: **Shortcut Input**
   - **Get Dictionary from Input** (`Contents of URL`) -> **Set Variable** `Job` to `Dictionary`.
4. **Extract `job_id` / `status` via `Text` & Check Immediate Error**
   - **Get Dictionary Value** for `job_id` in `Job` -> **Text** (`Dictionary Value`) -> **Set Variable** `JobId` to `Text`.
   - **Get Dictionary Value** for `status` in `Job` -> **Text** (`Dictionary Value`) -> **Set Variable** `Status` to `Text`.
   - *(Coercing through `Text` prevents iOS Shortcuts from blanking out string comparisons in `If`.)*
   - `If` **`JobId`** `does not have any value`:
     - **Get Dictionary Value** for `message` in `Job`
     - **Show Alert** (title: `Download Failed`, body: `Dictionary Value`) and **Stop This Shortcut**
   - `End If`
5. **Poll While `queued` or `running` (`202` Polling Loop)**
   - `Repeat` `20` times:
     - `If` **`Status`** `is not` `ready`:
       - `If` **`Status`** `is not` `failed`:
         - `Wait` `3` seconds
         - **URL**: `ServerURL` + `/api/v1/jobs/` + `JobId`
         - **Get Contents of URL** (`GET` on the `URL` output above, Header `Authorization: Bearer <Token>`)
         - **Get Dictionary from Input** (`Contents of URL`) -> **Set Variable** `Job` to `Dictionary`
         - **Get Dictionary Value** for `status` in `Job` -> **Text** (`Dictionary Value`) -> **Set Variable** `Status` to `Text`
       - `End If`
     - `End If`
   - `End Repeat`
   - `If` **`Status`** `is not` `ready`:
     - **Get Dictionary Value** for `message` in `Job`
     - **Show Alert** (`Download Failed`, `Dictionary Value`) and **Stop This Shortcut**
   - `End If`
6. **Save Media (`Repeat with Each` over `Items`)**
   - **Get Dictionary Value** for `items` in `Job` -> **Set Variable** `Items` to `Dictionary Value`
   - **Count** `Items` in **`Items`** -> **Set Variable** `ItemCount` to `Count`
   - `Repeat with Each` item in **`Items`**:
     - **Get Dictionary Value** for `save_target` in `Repeat Item` -> **Text** (`Dictionary Value`) -> **Set Variable** `Target` to `Text`
     - **Get Dictionary Value** for `ticket_download_path` in `Repeat Item` -> **Text** (`Dictionary Value`) -> **Set Variable** `DlPath` to `Text`
     - **URL**: `ServerURL` + `DlPath` (no spaces)
     - `If` **`Target`** `is` `photos` (`<= 250 MB`):
       - **Get Contents of URL** (`GET` on the `URL` output above; `?dl=<ticket>` authenticates the download without an extra `Authorization` header)
       - **Save to Photo Album** -> `Recents`
     - `Otherwise` (`files`, `> 250 MB`):
       - **Open URLs** -> the `URL` output above (opens in Safari / Files using the short-lived `?dl=<ticket>`)
     - `End If`
   - `End Repeat`
7. **Completion Menu (Open Photos or Done)**
   - **Choose from Menu** (Prompt: `Saved <ItemCount> item(s).`, items: **`Open Photos`**, **`Done`**):
     - **`Open Photos`**: **URL** (`photos-redirect://`) -> **Open URLs** (`URL`).
     - **`Done`**: **Nothing**.
   - **End Menu**

### Optional: Import Questions (Settings -> Import Questions)

After adding the two `Text` actions in step 2, open `ⓘ -> Setup -> Import Questions -> Add New Question` and bind the two `Text` fields (`ServerURL` and `Token`). Sharing via iCloud Link will strip your personal values and prompt each recipient to paste theirs.

## 5. Share via iCloud Shortcut Link

1. In the Shortcuts app, tap **Share** -> **Copy iCloud Link**.
2. Send the iCloud Shortcut Link together with each guest's own **Shortcut token** (created in `/admin`).
3. When a guest imports the link, iOS prompts for `ServerURL` and `Token` via the Import Questions.
