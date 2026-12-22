# Upstream Sync (`z-mio/parse_hub_bot`)

This repository is a standalone private fork (`monet88/parse_hub_bot`) that tracks `z-mio/parse_hub_bot` read-only via the `upstream` remote (`push` disabled).

## Safe Sync Procedure

1. Keep `upstream` push-disabled: `git remote set-url --push upstream DISABLED`.
2. Fetch and inspect incoming commits first:
   - `git fetch upstream`
   - `git log main..upstream/main --oneline`
3. Create a dedicated sync branch from `main` (never `git rebase upstream/main` onto `main`, which rewrites published history and multiplies conflicts):
   - `git switch -c sync/upstream-YYYYMMDD`
4. Prefer `git cherry-pick <sha>` for targeted upstream bug fixes (e.g., platform parser fixes). Use `git merge --no-ff upstream/main` only when intentionally absorbing a broader upstream release.

## Fork Invariants (Never Let Upstream Overwrite)

Resolve conflicts by preserving these fork contracts:

- **Access control & cache isolation (`ADR-0001`, `ADR-0002`):** Keep the **Parse allowlist** (`core/access.py`, `plugins/filters.py`) and per-user **User cache scope** across message, inline, and guest flows.
- **Facebook/Instagram Stories, photo posts & shared SSR (`ADR-0003`–`ADR-0005`):** Keep the Facebook URL resolver/canonicalizer, dedicated `yt-dlp` video/Reel adapter (`services/facebook_video.py`), Facebook Stories SSR adapter (`services/facebook_story.py`), Facebook photo-post/album SSR adapter (`services/facebook_photo_post.py`), Instagram Stories/Highlights SSR adapter (`services/instagram_url.py`, `services/instagram_story.py`), shared SSR/CDN/DASH modules (`services/story_ssr.py`, `services/story_media.py`), and amended video-first + Stories + photo-post scope.
- **Single-container pinned stack (`ADR-0006`):** Review every diff in `pyproject.toml`, `uv.lock`, `Dockerfile`, and `docker-compose.yaml`; keep local builds, `container_name: parse_bot`, and named `data`/`logs` volumes rather than upstream `ghcr.io/z-mio/...` images.
- **Loopback cookie sync & Shortcut API (`ADR-0007`, `ADR-0008`):** Keep `127.0.0.1:8787` strictly isolated and tokenless for **Cookie sync** (zero-config cold-start viewer checks for `facebook`, `threads` via `services/threads_session.py`, and `instagram`; volatile cookie filtering in `extension/cookie-sync/lib.js`; synchronous `loguru` redaction patcher + `%3A`/`:` token redaction), and keep `127.0.0.1:8788` isolated and token-authenticated for the **Shortcut endpoint**.
- **Fork branding & i18n:** Keep `monet88/parse_hub_bot` URLs, Vietnamese `README.md` / `README.en.md`, and complete `i18n/vi-vn.yaml` coverage; never reintroduce `@ParseHubot`, `@MisakaSisters`, or `z-mio/parse_hub_bot` links into `plugins/` or `i18n/`.

## Required Verification Before Merging to `main`

- Run `uv run python scripts/check.py` (ruff, mypy, pytest, extension tests, and Compose contract).
- Confirm zero leftover references to `MisakaSisters`, `ParseHubot`, or `z-mio/parse_hub_bot` in `plugins/` and `i18n/`.
- Run `ponytail-review` on the branch diff before merging or pushing to `origin/main`.
