## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues at `monet88/parse_hub_bot`. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles use the default label strings. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context domain docs under the repo root. See `docs/agents/domain.md`.

### Upstream sync

Safe cherry-pick/merge workflow and fork invariants for pulling changes from `z-mio/parse_hub_bot`. See `docs/agents/upstream-sync.md`.

## Local checks and live E2E

- Runtime deployment: `parse_bot` runs locally in Windows Docker Desktop with named `data`/`logs` volumes (`pancake-vps` container & timer are stopped/standby; see `docs/guides/vps-deployment.md`); host `data/` can lag behind live CookieSync, so reproduce live URL bugs inside the container (`docker exec parse_bot python ...`). If Docker Desktop is stopped, start it detached with `explorer.exe "C:\Program Files\Docker\Docker\Docker Desktop.exe"` (check recovery logs in `%LOCALAPPDATA%\parse-hub-bot\watchdog.log` from Scheduled Task `ParseHubBot-Watchdog`).
- Run `uv run python scripts/check.py` for `uv.lock`, fork branding, ruff, mypy, pytest, extension node tests, and compose contract validation.
- Never print plain `docker compose config` output when `.env` holds live secrets; use `uv run python scripts/check_compose.py` (redacted) or `docker compose config --quiet`.
- Cookie sync manual Chrome checklist: `docs/testing/cookie-sync-manual-e2e.md`. `scripts/cookie_sync_smoke.py` uses isolated temporary data by default; `--live` snapshots `data/config/platform_config.yaml` first and prints the backup path.
- iOS Shortcut builder & guides: edit `scripts/build_ios_shortcut.py` (HubSign release workflow in `.github/workflows/ios-shortcut.yml`), keep `docs/guides/ios-shortcut-setup.md` and `docs/guides/ios-shortcut-setup.vi.md` in sync, and run `uv run python scripts/shortcut_smoke.py` for live endpoint smoke checks without printing secrets.
- Facebook feed-post routing: photo-only posts are classified from the post's own SSR Story before `yt-dlp`; `yt-dlp` can return an unrelated feed video for a photo album post. See `docs/adr/0005-video-first-facebook-scope.md`. Verify live behavior with `scripts/facebook_live_smoke.py --url URL` (runs 3 parses by default; use `docker exec parse_bot python scripts/...` for the deployed container) and inspect SSR/yt-dlp/cache with `scripts/facebook_debug.py --url URL`.
- Persistent cache contract: bump `CACHE_FORMAT_VERSION` in `services/cache.py` when a parser change alters the media kind, media count, or `CacheEntry` payload contract; old rows then miss automatically. Clear one URL (all users or `--user-id ID`) with `uv run python scripts/cache_clear.py --url URL` (`--dry-run` first when unsure).
- Place temporary `git worktree` directories outside the repo root (`mypy`/`ruff`/`ASTParser` scan `./`), and reserve `_t()`/`t_()` strictly for `zh-hans` UI strings paired with `i18n/en-us.yaml` and `i18n/vi-vn.yaml`.
