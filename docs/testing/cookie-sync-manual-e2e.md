# Cookie sync manual Chrome E2E

Use this checklist for the owner-level check of the extension against the real Python endpoint.

1. For an isolated smoke run, start `uv run python scripts/cookie_sync_smoke.py` (it copies `data/config/platform_config.yaml` into a temporary directory and cleans it up on exit). For live credential replacement, stop it and run `uv run python scripts/cookie_sync_smoke.py --live`; the command prints the backup path of `data/config/platform_config.yaml` before starting. Alternatively back up that file first and run `uv run bot.py`.
2. Open `chrome://extensions`, reload (or load unpacked once) `extension/cookie-sync/`, and confirm the extension shows no error.
3. Open the popup. It has no token or endpoint fields; click **Sync now** and confirm the Facebook/Threads rows show `Synced (updated)`, `Synced (unchanged)`, or a sanitized error.
4. Stop the endpoint and click **Sync now** to confirm a sanitized network error appears; start it again and confirm sync recovers.
5. Check `logs/bot.log` and the popup contain no cookie value, token, or `Authorization` header; confirm `data/config/access.yaml` is unchanged.
6. For a `--live` run, either keep the refreshed cookies or restore the printed backup:
   `Copy-Item <backup-path> data/config/platform_config.yaml`
