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

- Runtime deployment: `parse_bot` runs on `pancake-vps` (`/opt/parse-hub-bot`, `docker-compose.vps.yaml`) with named `parse_hub_bot_data`/`parse_hub_bot_logs` volumes; inspect logs or reproduce live URL bugs via `ssh pancake-vps "docker exec parse_bot python ..."`. See `docs/guides/vps-deployment.md` for VPS resource caps, `parse-bot-cookie-check.timer`, and `Sync-Cookie-VPS.cmd` cookie renewal. Keep local Windows `parse_bot` (`restart=no`) and `ParseHubBot-Watchdog` disabled while VPS is live.
- Run `uv run python scripts/check.py` for `uv.lock`, fork branding, ruff, mypy, pytest, extension node tests, and compose contract validation.
- Never print plain `docker compose config` output when `.env` holds live secrets; use `uv run python scripts/check_compose.py` (redacted) or `docker compose config --quiet`.
- Cookie sync manual Chrome checklist: `docs/testing/cookie-sync-manual-e2e.md`. `scripts/cookie_sync_smoke.py` uses isolated temporary data by default; `--live` snapshots `data/config/platform_config.yaml` first and prints the backup path.
- iOS Shortcut builder & guides: edit `scripts/build_ios_shortcut.py` (HubSign release workflow in `.github/workflows/ios-shortcut.yml`), keep `docs/guides/ios-shortcut-setup.md` and `docs/guides/ios-shortcut-setup.vi.md` in sync, and run `uv run python scripts/shortcut_smoke.py` for live endpoint smoke checks without printing secrets.
- Facebook feed-post routing: photo-only posts are classified from the post's own SSR Story before `yt-dlp`; `yt-dlp` can return an unrelated feed video for a photo album post. See `docs/adr/0005-video-first-facebook-scope.md`. Verify live behavior with `scripts/facebook_live_smoke.py --url URL` (runs 3 parses by default; run inside the deployed container via `ssh pancake-vps "docker exec parse_bot python scripts/..."`) and inspect SSR/yt-dlp/cache with `scripts/facebook_debug.py --url URL`.
- Persistent cache contract: bump `CACHE_FORMAT_VERSION` in `services/cache.py` when a parser change alters the media kind, media count, or `CacheEntry` payload contract; old rows then miss automatically. Clear one URL (all users or `--user-id ID`) with `uv run python scripts/cache_clear.py --url URL` (`--dry-run` first when unsure).
- Place temporary `git worktree` directories outside the repo root (`mypy`/`ruff`/`ASTParser` scan `./`), and reserve `_t()`/`t_()` strictly for `zh-hans` UI strings paired with `i18n/en-us.yaml` and `i18n/vi-vn.yaml`.
