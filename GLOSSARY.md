# ParseHubBot

A private, allowlisted Telegram media inbox in which a small trusted team shares links and receives playable videos.

## Language

### Access and identity

**Owner**:
The person who operates the bot and controls its **Shared platform credentials**.
_Avoid_: operator, maintainer

**Administrator**:
A Telegram user authorized to run administrative commands and manage **Shared platform credentials** and the **Parse allowlist**, without that role implying membership in the **Parse allowlist**.
_Avoid_: admin, superuser

**Parse allowlist**:
The set of Telegram users permitted to submit media requests (the union of `.env` `ALLOWED_USER_IDS` and panel-managed `data/config/access.yaml`, falling back to `ADMIN_IDS` when both are empty); it is independent of administrative access.
_Avoid_: whitelist, user list, ACL

**Team member**:
A Telegram user in the **Parse allowlist** who can submit media requests and receive results under the **Shared fetch identity**.
_Avoid_: user, customer, client, account

**Unauthorized user**:
A Telegram user outside the **Parse allowlist**; their media requests, inline queries, guest-mode calls, ordinary commands, personal settings interactions, and settings/language callbacks are ignored.
_Avoid_: guest, banned user

**Shared platform credentials**:
The platform cookies and access settings owned by the **Owner** and shared by every **Team member** for fetches.
_Avoid_: personal cookies, per-user credentials

**Shared fetch identity**:
The common platform-facing identity used for every **Team member**'s fetches, using the **Shared platform credentials** and configured proxy policy.
_Avoid_: team account, shared login

### Credential synchronization

**Cookie-requiring platform**:
A **Supported platform** whose downloads need **Shared platform credentials**; currently Facebook and Threads.
_Avoid_: login platform, cookie platform

**Cookie sync**:
The **Owner**'s transfer of current browser session cookies from a logged-in Chrome profile for a **Cookie-requiring platform** into the bot. It replaces **Shared platform credentials** only after validation and never signs in or renews a session.
_Avoid_: cookie refresh, auto-renewal, token refresh, auto-login

**Candidate cookie**:
A browser cookie string submitted through **Cookie sync** for a **Cookie-requiring platform**, not yet accepted as **Shared platform credentials**.
_Avoid_: new cookie, pending cookie

**Validation URL**:
A login-requiring **Supported platform** content URL used to verify a **Candidate cookie** through metadata-only parsing before it can replace **Shared platform credentials**; it comes from `COOKIE_SYNC_TEST_URLS` or the platform's last cookie-attributed failed content link.
_Avoid_: test link, sample link

**Cookie sync endpoint**:
The loopback-only boundary at `127.0.0.1:8787`, requiring no token, through which the **Cookie sync extension** submits a **Candidate cookie** to the bot for the single **Owner**.
_Avoid_: webhook, public API

**Cookie sync extension**:
The unpacked Chrome MV3 extension loaded once in the **Owner**'s logged-in Chrome profile that submits **Candidate cookies** for **Cookie-requiring platforms** to the fixed **Cookie sync endpoint** (`http://127.0.0.1:8787/cookie-sync`).
_Avoid_: cookie bot, browser bot

### Media requests

**Supported platform**:
One of the media sources the bot accepts: TikTok, Douyin, Xiaohongshu, Facebook, Instagram, and Threads.
_Avoid_: provider, service

**Parse request**:
A **Team member**'s submission of a URL or **Share text** for resolution, parsing, and delivery.
_Avoid_: download request, query

**Share text**:
The full text produced by a phone's share sheet, containing one or more media URLs together with any captions, emoji, or trailing punctuation.
_Avoid_: link text, message

**Candidate URL**:
A supported HTTP(S) URL extracted from **Share text** before it is resolved.
_Avoid_: raw URL, final link

**Short/share link**:
A platform-generated link whose final content URL must be obtained before the link can be classified or cached.
_Avoid_: shortened link, redirect URL

**Resolved URL**:
The final content URL obtained after following a **Short/share link** through redirects or intermediate HTML pages.
_Avoid_: final URL, target URL

**Canonical URL**:
The stable, identity-preserving URL for a piece of media after resolution, tracking removal, and parameter normalization. It is the URL used for routing, caching, and user-visible source links.
_Avoid_: clean URL, normalized link

### Delivery and caching

**Preview**:
The default delivery mode that sends a compatible video for inline playback in Telegram.
_Avoid_: normal mode, default video

**Raw mode**:
The `/raw` delivery mode that sends the untouched downloaded file as a document, bypassing preview processing and caching.
_Avoid_: original mode, file mode

**User cache scope**:
The per-user isolation boundary for cached results across message, inline, and guest flows, identified by Telegram user and **Canonical URL**. A cached result can be replayed only inside the **Team member**'s own scope. In-flight deduplication, where enabled (currently the message preview flow), uses the same scope.
_Avoid_: global cache, shared cache key
