# Cookie sync manual Chrome E2E

Use this checklist for the owner-level check of the extension against the real Python endpoint and optional live Story/Highlight smoke verification.

## Cookie sync round-trip (Facebook, Threads, Instagram)

1. For an isolated smoke run, start `uv run python scripts/cookie_sync_smoke.py` (it copies `data/config/platform_config.yaml` into a temporary directory and cleans it up on exit). For live credential replacement, stop it and run `uv run python scripts/cookie_sync_smoke.py --live`; the command prints the backup path of `data/config/platform_config.yaml` before starting. Alternatively back up that file first and run `uv run bot.py`.
2. Ensure Chrome is logged in to Facebook, Threads, and Instagram in the Owner profile. Open `chrome://extensions`, reload (or load unpacked once) `extension/cookie-sync/`, and confirm the extension shows no error.
3. Open the popup. Confirm it has no token, endpoint, or port fields; click **Sync now** and confirm the Facebook, Threads, and Instagram rows each show `Synced (updated)`, `Synced (unchanged)`, or a sanitized error.
4. Browse several Instagram pages/tabs without logging out, wait through a five-minute alarm or restart Chrome, and confirm Instagram does not emit spurious re-syncs when `sessionid` is unchanged.
5. Stop the endpoint and click **Sync now** to confirm a sanitized network error appears for all three platforms; start it again and confirm sync recovers.
6. Check `logs/bot.log` and the popup contain no cookie value (including raw `%3A` and percent-decoded `:` `sessionid` forms), token, or `Authorization` header; confirm `data/config/access.yaml` is unchanged.
7. For a `--live` run, either keep the refreshed cookies or restore the printed backup:
   `Copy-Item <backup-path> data/config/platform_config.yaml`

## Opt-in live Story and Highlight smoke verification

Run these checks only with a live bot instance (`uv run bot.py`) after confirming the Facebook and Instagram rows synced cleanly:

1. **Facebook Story**: submit 1 live Facebook Story link to the bot and confirm the media downloads and delivers cleanly without an auth prompt.
2. **Instagram Story permalink**: submit 1 live Instagram Story permalink (`https://www.instagram.com/stories/<username>/<story_id>/`) and confirm the Story item downloads cleanly; optionally verify an expired (>24h) Story permalink returns the expired-story message without clearing valid Instagram credentials.
3. **Instagram Highlight**: submit 1 live Instagram Highlight link (`https://www.instagram.com/stories/highlights/<highlight_id>/` or `/s/...`) and confirm the Highlight items download cleanly.
