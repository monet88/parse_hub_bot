<div align="center">

# 🔗 ParseHubBot

**Private Self-Hosted Telegram Multi-Platform Media Parser Bot**

<p align="center">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-5D6D7E?style=flat-square" alt="License">
  </a>
  <a href="https://www.python.org/">
    <img src="https://img.shields.io/badge/Python-3.12+-blue?style=flat-square&logo=python&logoColor=white" alt="Python">
  </a>
  <a href="https://github.com/astral-sh/uv">
    <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json&style=flat-square" alt="uv">
  </a>
</p>

[Tiếng Việt](README.md) |
English

[**📚 ParseHub Core**](https://github.com/z-mio/ParseHub) ·
[**🐛 Report an Issue**](https://github.com/monet88/parse_hub_bot/issues)

</div>

---

## 📌 About

`monet88/parse_hub_bot` is a private, self-hosted fork of [Parse_Hub_Bot](https://github.com/z-mio/Parse_Hub_Bot) built on [ParseHub](https://github.com/z-mio/ParseHub). It is tailored for single-owner and small allowlisted-team deployments, adding fail-closed user access control (`ALLOWED_USER_IDS` + live `/admin` allowlist management), a dedicated Facebook video/Reels `yt-dlp` adapter, `/help` command menu with a private-chat admin guide, full English and Vietnamese UI (including `/admin`), and zero-config local Chrome cookie sync for Facebook and Threads.

## ✨ Features

- 🎬 **Multi-platform parsing** — Parse content from 20+ major platforms including Douyin, TikTok, Xiaohongshu,
  Facebook video/Reels, Instagram, Threads, Bilibili, and YouTube, with a dedicated `yt-dlp` adapter for Facebook
  videos/Reels (short/share link resolution, `.facebook.com`-scoped cookies, H.264/MP4 output)
- 🔐 **Private allowlist & per-user cache isolation** — Fail-closed access control via `ALLOWED_USER_IDS` and
  `/admin` live user management (numeric IDs or forwarded messages, no restart required), with persistent cache and
  single-flight deduplication scoped by `(user_id, canonical_url)`
- 📖 **Built-in `/help` & localized UI** — `/help` in the Telegram command menu lists supported commands and shows
  admins (in private chat) step-by-step instructions to add/remove allowed users; full English (`en-us`, default) and
  Vietnamese (`vi-vn`) translations including `/admin`
- 🔄 **Zero-config local Chrome cookie sync** — Unpacked MV3 extension (`extension/cookie-sync/`) syncs logged-in
  Facebook and Threads session cookies to the bot's local `127.0.0.1:8787` endpoint after metadata-only validation
- 📱 **iOS Shortcut HTTP download API** — Token-gated HTTP endpoint (`127.0.0.1:8788`, exposed via Tailscale Funnel) to save photos and videos directly into iOS Photos; see the [iOS Shortcut setup guide](docs/guides/ios-shortcut-setup.md)
- ⚡ **Inline & guest modes** — Parse a link from any chat via `@BotUsername <link>` (all inline answers set
  `is_personal=True`; enable `/setinline` and `/setinlinefeedback` in `@BotFather`) or mention `@BotUsername`
- 🖼️ **Telegram-ready media & clean result UX** — Automatic transcoding, long-image splitting, large-video
  segmentation, and automatic cleanup of temporary downloaded files after upload; clean chat defaults (auto-delete
  shared URL, hide source/title/description, direct send) with inline `Tải chất lượng cao nhất` (expiry-checked direct
  download) and `URL gốc` action buttons
- 📦 **Multiple delivery modes** — Online preview (`/jx`), original file (`/raw`), packaged download (`/zip`), cache
  bypass (`/jxjx`)
- 🐳 **Docker deployment** — Local `docker compose up -d --build` (with `restart: unless-stopped`, persistent `data`
  and `logs` volumes, and loopback-only cookie sync) or GHCR image ready to use out of the box

## 📦 Supported Platforms

| Platform            | Video | Image Posts | Other                                       |
|---------------------|:-----:|:-----------:|---------------------------------------------|
| **Twitter / X**     |  ✅   |     ✅      | 📝 Articles                                 |
| **Instagram**       |  ✅   |     ✅      |                                             |
| **YouTube**         |  ✅   |             | 🎵 Music                                    |
| **Facebook**        |  ✅   |             |                                             |
| **Threads**         |  ✅   |     ✅      |                                             |
| **Bilibili**        |  ✅   |             | 📝 Updates, 🎵 Music                        |
| **Douyin**          |  ✅   |     ✅      | ☀️ Daily posts                              |
| **TikTok**          |  ✅   |     ✅      |                                             |
| **Weibo**           |  ✅   |     ✅      |                                             |
| **Xiaohongshu**     |  ✅   |     ✅      |                                             |
| **Tieba**           |  ✅   |     ✅      |                                             |
| **WeChat OA**       |       |     ✅      |                                             |
| **WeChat Channels** |  ✅   |             |                                             |
| **Kuaishou**        |  ✅   |     ✅      |                                             |
| **Coolapk**         |       |     ✅      |                                             |
| **Pipixia**         |  ✅   |     ✅      |                                             |
| **Zuiyou**          |  ✅   |     ✅      |                                             |
| **Xiaoheihe**       |  ✅   |     ✅      |                                             |
| **Snapchat**        |  ✅   |             |                                             |
| **Zhihu**           |  ✅   |     ✅      | 🐶 Questions, columns, circles, Daily       |
| **Douban**          |  ✅   |     ✅      | 👥 Group topics                             |
| **Bangumi**         |       |     ✅      | 💬 Subject discussions, blogs, group topics |
| **Toutiao**         |  ✅   |     ✅      | 📰 Articles, Weitoutiao posts               |
| **Medium**          |  ✅   |     ✅      | 📰 Articles                                 |
| **Jandan**          |       |     ✅      | 📰 Articles, 💬 Topics                      |

## 🚀 Quick Start

### 🐳 Run with Docker (recommended)

Build and run locally with the repository's `docker-compose.yaml` (recommended):

```bash
cp .env.exa .env   # Fill in API_ID, API_HASH, BOT_TOKEN, ADMIN_IDS
docker compose up -d --build
```

Or run the published container image directly:

```bash
mkdir parse_hub_bot && cd parse_hub_bot

docker run -d \
  --restart=unless-stopped \
  -p 127.0.0.1:8787:8787 \
  -e API_ID=YOUR_API_ID \
  -e API_HASH=YOUR_API_HASH \
  -e BOT_TOKEN=YOUR_BOT_TOKEN \
  -e ADMIN_IDS=YOUR_TG_USER_ID \
  -v ./logs:/app/logs \
  -v ./data:/app/data \
  --name parse-hub-bot \
  ghcr.io/monet88/parse_hub_bot:latest \
  python bot.py --cookie-sync-bind-all
```

### 💻 Run from Source

```bash
uv sync
uv run bot.py
```

---

## ⚙️ Configuration

- **Environment variables:** Required base configuration
- **Platform configuration (optional):** Per-platform proxies and cookies

### 📝 Environment Variables

```dotenv
# ✅ Required
API_ID=        # Telegram API ID; obtain it at https://my.telegram.org
API_HASH=      # Telegram API Hash; obtain it at the same place
BOT_TOKEN=     # Bot token; create one via @BotFather

# 🔲 Optional
BOT_PROXY=     # Proxy for the bot's Telegram connection, e.g. http://127.0.0.1:7890
ADMIN_IDS=     # Telegram user IDs of admins, comma-separated, e.g. 123456789,987654321
               # Admins can use /admin in private chat to manage platform config and allowed users, and receive cookie failure alerts
ALLOWED_USER_IDS= # Telegram user IDs allowed to use parsing, inline, guest and user settings, comma-separated, e.g. 123456789,987654321
                  # Merged with panel-managed IDs stored in data/config/access.yaml via /admin
                  # Falls back to ADMIN_IDS when both are empty; when all lists are empty every parse request is denied
                  # Administrator status only controls /admin and does not bypass a non-empty allowlist
```

> 💡 For inline mode (`@BotUsername <link>`), enable both `/setinline` and `/setinlinefeedback` (`Enabled`) for your bot in `@BotFather` so uncached video downloads can edit inline results in place.

### 🌐 Platform & Access Configuration

Configure per-platform **proxies** and **cookies**, and manage **allowed users** online via `/admin` — changes take
effect immediately, no restart required. Admins can also send `/help` in a private chat for a quick reminder on adding
and removing users.

#### 🛠️ Online Management

1. Set `ADMIN_IDS` in `.env`
2. Send `/admin` to the bot in a private chat to open the config panel

- **Allowed users (`👥 Allowed Users`)** — View allowed users, add IDs in batches (comma/space/newline-separated) or forward
  a message from the target user to extract their ID, and remove panel-managed IDs immediately (persisted atomically to
  `data/config/access.yaml`)
- **Global default proxies** — Set the default parser / downloader proxy pools
- **Platform config** — Choose a proxy mode per platform (global / dedicated / direct) and manage dedicated proxy pools
  and cookies
- **One-click testing** — Test proxy connectivity; send a link to parse it with each selected cookie and check whether
  it works (including Facebook short/share links)
- **Failure alerts** — Admins are notified when a cookie fails to parse 3 times in a row, with shortcuts to replace it
  and retry the original link (cookies and proxy credentials are redacted from logs and error replies)
- **Import / Export** — Export a full platform config backup, or import a file / YAML to replace the whole config; after
  editing `platform_config.yaml` or `access.yaml` manually, tap "Reload Configuration" to apply it

### 🔀 Proxy Priority

Parser and downloader proxies each use the same priority order:

```
Disable proxy (disable_*_proxy: true)
  ↓ if not disabled
Platform-specific proxy (parser_proxies / downloader_proxies)
  ↓ if not configured
Global default proxy (default_parser_proxies / default_downloader_proxies)
  ↓ if not configured
Direct connection (no proxy)
```

> 💡 When a proxy pool contains multiple addresses, one is **selected at random** for every request.

### 🍪 Platforms Supporting Cookies

- `Facebook` (video / Reels via the dedicated `yt-dlp` adapter with `.facebook.com`-scoped cookies)
- `Twitter / X`
- `Instagram`
- `Threads`
- `YouTube`
- `Bilibili`
- `Douyin`
- `TikTok`
- `Kuaishou`
- `Xiaohongshu`
- `Zhihu`
- `Douban`
- `WeChat Channels` (requires the Cookie from Tencent Yuanbao yuanbao.tencent.com after logging in)

### 🔄 Cookie Sync (Chrome extension)

Facebook and Threads cookies can be kept in sync with the repository's unpacked Chrome MV3 extension in `extension/cookie-sync/`. The extension reads session cookies from your logged-in Chrome profile and submits them to the bot's local loopback endpoint; after validation succeeds, only that platform's cookie pool in `data/config/platform_config.yaml` is replaced. It supports only `facebook` and `threads`; the endpoint is enabled automatically when the bot starts, with no token, port, or extension settings to configure — just load the extension once. Once a platform has a stored cookie and the bot fails on a content link because of that cookie (a login/authentication failure on Facebook, or a cookie-attributed parse failure on Threads), validation automatically prefers that last failed URL, including a recorded Facebook short/share link when its resolution fails. A fresh install with no stored cookie, or a restart before any cookie-attributed failure exists, still needs a seed cookie via `/admin` or the optional validation URLs below when a changed cookie must be validated proactively.

#### Usage

1. Start the bot (see Startup below). Once the bot starts successfully, the endpoint listens automatically on `127.0.0.1:8787`.
2. In Chrome open `chrome://extensions`, enable Developer mode, click "Load unpacked", and select `extension/cookie-sync/` from this repository (you only need to load it once).
3. Click the extension icon in the toolbar and click **Sync now** in the popup. The extension always posts to `http://127.0.0.1:8787/cookie-sync`; there are no settings to fill in.

#### Startup

- **Native**: run `uv sync` then `uv run bot.py`. Once the bot starts successfully, the endpoint listens on `127.0.0.1:8787` automatically — no other configuration is needed. Port `8787` on host loopback must be free; if it is busy, the bind failure aborts startup and triggers teardown of the already-started runtime resources.
- **Docker Compose (recommended)**: run `docker compose up -d --build`. `docker-compose.yaml` passes the explicit container-only command flag `--cookie-sync-bind-all` so the container listens on `0.0.0.0` for Docker forwarding, and publishes the port as `127.0.0.1:8787:8787`. The host publishes the port exclusively on `127.0.0.1`, so it is not exposed to the LAN or public internet. Native runs do not read any host-bind environment variable and always bind `127.0.0.1`.
- **`docker run`**: to use cookie sync, add `-p 127.0.0.1:8787:8787` and run `python bot.py --cookie-sync-bind-all` after the image name; the endpoint is then reachable at `127.0.0.1:8787` on the host.

> 🔒 Local trust boundary: cookie sync is designed for a single owner on one local machine and is reachable only through host loopback at `127.0.0.1:8787`, with no token. The endpoint still checks `Host`/`Origin`, enforces strict header/body size limits and framing, validates the cookie schema and required session cookies, and runs metadata-only validation before replacing anything. Do not publish the port on `0.0.0.0` or the public internet, and do not expose it through a reverse proxy.

#### Optional validation URLs

`COOKIE_SYNC_TEST_URLS` can stay empty during normal recovery: once the bot has recorded a cookie-attributed failure for a platform (a login/authentication failure on Facebook, or a cookie-attributed parse failure on Threads), validation automatically prefers that platform's last failed URL. On a fresh start or after a restart before any failed URL exists, a changed cookie needs at least one configured validation URL for that platform to sync proactively; otherwise **Sync now** returns a sanitized unavailable/not-configured result and leaves the existing cookie untouched. To configure it, set a JSON object mapping platform IDs to URLs in `.env` (e.g. `'{"facebook":"https://www.facebook.com/...","threads":"https://www.threads.com/@user/post/..."}'`); unset or blank means `{}`. URLs must point to real content that requires login (public pages cannot validate a cookie), and Threads URLs must be full `https://www.threads.com/...` or `https://threads.com/...` URLs — `threads.net` and scheme-less `threads.com/...` are not accepted.

#### Validation, fallback, and limits

- A new cookie replaces the platform's cookie pool only after validation succeeds; on rejection or an unavailable validation service the existing cookie stays in place and the extension popup shows a sanitized result. Cookie sync never modifies `data/config/access.yaml` (`/admin` Allowed Users), so allowed users are unaffected; it also leaves proxies and other platforms untouched.
- The manual fallback is unchanged: you can still replace cookies in `/admin` and use one-click testing, and **Failure alerts** (Cookie health) still notify admins after 3 consecutive parse failures.
- Automatic triggers only post when the browser cookie payload changes; if only the bot configuration changed (cookies replaced in `/admin`, `platform_config.yaml` reset, or Cookie health entered a failing state) while the browser cookies stayed the same, click **Sync now** once to re-push.
- Cookie sync only copies the session cookies of a Chrome profile that is already logged in. It cannot log in, create refresh tokens, or auto-renew an expired browser session — log in again in Chrome when the session expires. Sync pauses while Chrome is closed and catches up when it next starts; the extension also syncs on relevant cookie changes (about a 4-second debounce) and a 5-minute alarm.

<details>
<summary>📄 Edit the config file manually</summary>

The platform config file is located at `data/config/platform_config.yaml` (and panel-managed allowed user IDs are stored
in `data/config/access.yaml` as `allowed_user_ids: [123456789]`). Both can be edited directly; tap "Reload Configuration"
in `/admin` or restart the bot to apply manual edits.

```yaml
# ═══════════════════════ Global default proxies ═══════════════════════
# A platform without an individual proxy configuration uses the global default.
# A proxy may be a single address (string) or a pool of addresses (list, selected at random).
# Supported schemes: http://, https://, socks5://, socks5h://

default_parser_proxies: http://127.0.0.1:7890        # Parser proxy (single)
default_downloader_proxies: # Downloader proxy (pool)
  - http://127.0.0.1:7890
  - http://127.0.0.1:7891

# ═══════════════════════ Per-platform configuration ═══════════════════════
platforms:
  <platform_id>: # Platform ID; see the supported-platform list below
    disable_parser_proxy: false          # Disable parser proxy (use direct connection)
    disable_downloader_proxy: false      # Disable downloader proxy (use direct connection)
    parser_proxies: # Dedicated parser proxy pool for this platform
      - http://proxy1:port
    downloader_proxies: # Dedicated downloader proxy pool for this platform
      - http://proxy2:port
    cookies: # Cookie list for this platform (selected at random)
      - "cookie_string_1"
      - "cookie_string_2"
```

#### 🔑 Supported Platform IDs

`<platform_id>` must be one of the following valid platform IDs:

| Platform ID       | Platform        | Platform ID | Platform    |
|:------------------|:----------------|:------------|:------------|
| `twitter`         | Twitter / X     | `instagram` | Instagram   |
| `youtube`         | YouTube         | `facebook`  | Facebook    |
| `threads`         | Threads         | `bilibili`  | Bilibili    |
| `douyin`          | Douyin          | `tiktok`    | TikTok      |
| `weibo`           | Weibo           | `xhs`       | Xiaohongshu |
| `tieba`           | Baidu Tieba     | `weixin`    | WeChat OA   |
| `weixin_channels` | WeChat Channels | `kuaishou`  | Kuaishou    |
| `coolapk`         | Coolapk         | `pipix`     | Pipixia     |
| `zuiyou`          | Zuiyou          | `xiaoheihe` | Xiaoheihe   |
| `snapchat`        | Snapchat        | `zhihu`     | Zhihu       |
| `douban`          | Douban          | `bangumi`   | Bangumi     |
| `toutiao`         | Toutiao         | `medium`    | Medium      |
| `jandan`          | Jandan          |             |             |

#### 📌 Configuration Examples

##### Example 1: Use direct connections for mainland Chinese platforms and a proxy for overseas platforms

```yaml
default_parser_proxies: http://127.0.0.1:7890
default_downloader_proxies: http://127.0.0.1:7890

platforms:
  bilibili:
    disable_parser_proxy: true
    disable_downloader_proxy: true
  douyin:
    disable_parser_proxy: true
    disable_downloader_proxy: true
  xhs:
    disable_parser_proxy: true
    disable_downloader_proxy: true
```

##### Example 2: Configure a Twitter cookie and use the global proxy

```yaml
default_parser_proxies: http://127.0.0.1:7890
default_downloader_proxies: http://127.0.0.1:7890

platforms:
  twitter:
    cookies:
      - "auth_token=your_token_here; ct0=your_ct0_here"
```

##### Example 3: Use a dedicated proxy pool for YouTube

```yaml
platforms:
  youtube:
    parser_proxies:
      - http://proxy-us-1:8080
      - http://proxy-us-2:8080
      - http://proxy-eu-1:8080
    downloader_proxies:
      - http://proxy-us-1:8080
      - http://proxy-eu-1:8080
```

##### Example 4: Rotate Bilibili cookies, parse directly, and use a proxy for downloads

```yaml
platforms:
  bilibili:
    disable_parser_proxy: true
    downloader_proxies:
      - http://127.0.0.1:7890
    cookies:
      - "SESSDATA=xxx; bili_jct=xxx; buvid3=xxx"
      - "SESSDATA=yyy; bili_jct=yyy; buvid3=yyy"
```

</details>

## 🤝 Contributing

Pull requests and issues are welcome!

- Track bot issues and changes at [monet88/parse_hub_bot/issues](https://github.com/monet88/parse_hub_bot/issues).
- For upstream core parsing issues, see [ParseHub](https://github.com/z-mio/ParseHub).
- When reporting a bug, please include the relevant URL and sanitized log information.

### Development Guidelines

After `uv sync`, run the local gate before submitting code:

```bash
uv run python scripts/check.py
```

This runs `ruff check`, `mypy`, `pytest`, the extension `node --test` suite, and a redacted Docker Compose contract check. Use `uv run python scripts/check_compose.py` instead of printing plain `docker compose config` output when `.env` contains live secrets.

## 📄 License

This project is released under the [MIT License](LICENSE).
