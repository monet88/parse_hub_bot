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

- Run `uv run python scripts/check.py` for ruff, mypy, pytest, extension node tests, and compose contract validation.
- Never print plain `docker compose config` output when `.env` holds live secrets; use `uv run python scripts/check_compose.py` (redacted) or `docker compose config --quiet`.
- Cookie sync manual Chrome checklist: `docs/testing/cookie-sync-manual-e2e.md`. `scripts/cookie_sync_smoke.py` uses isolated temporary data by default; `--live` snapshots `data/config/platform_config.yaml` first and prints the backup path.
- iOS Shortcut builder & guides: edit `scripts/build_ios_shortcut.py` (HubSign release workflow in `.github/workflows/ios-shortcut.yml`), keep `docs/guides/ios-shortcut-setup.md` and `docs/guides/ios-shortcut-setup.vi.md` in sync, and run `uv run python scripts/shortcut_smoke.py` for live endpoint smoke checks without printing secrets.
- Place temporary `git worktree` directories outside the repo root (`mypy`/`ruff`/`ASTParser` scan `./`), and reserve `_t()`/`t_()` strictly for `zh-hans` UI strings paired with `i18n/en-us.yaml` and `i18n/vi-vn.yaml`.
