# Coding Standards

Review-time invariants for `parse_hub_bot` (used by `code-review`; automated lint/type/compose rules live in `pyproject.toml` and `scripts/check.py`).

## Asyncio & Subprocesses
- **Cancellation-safe cleanup:** Release stream leases, locks, or refcounts synchronously inside `finally:` (or `asyncio.shield` if async cleanup is unavoidable) so client disconnects never leak pinned state.
- **Process-tree teardown:** On `TimeoutError` or `BaseException`, shield subprocess tree termination (`asyncio.shield`) and issue synchronous `proc.kill()` on `CancelledError` so `ffmpeg`/`yt-dlp` never orphan.
- **Thread-worker & startup lifecycle:** Shield `asyncio.to_thread` work (`await asyncio.shield(task)` + `threading.Event`) before removing temp dirs in `finally:`; wipe shared runtime dirs only after session/port locks succeed and skip destructive dir cleanup on failed startup.
- **Narrow fallback boundaries:** Keep `try/except` fallback blocks scoped strictly to the fallback-eligible step (such as `media_group` upload) so follow-up caption or button sends outside `try:` never re-trigger media fallbacks.

## Media & FFmpeg
- **Exact stream mapping:** Pass probed `ffprobe` stream indices (`-map 0:{idx}`) instead of positional `0:v:0` so embedded `attached_pic` cover streams are never selected as video.
- **Target client compatibility:** Gate video stream-copy on pixel format (`pix_fmt` 4:2:0 for iOS Photos) as well as codec; decode animated WebP frame-by-frame via Pillow rather than assuming single-pass `ffmpeg` WebP support.
- **ISOBMFF images & FFmpeg alpha:** Exclude ISOBMFF still-image brands (`mif1`/`heic`/`avif`) from video container detection; drop alpha (`format=rgb24`) on synthetic backgrounds before overlay, and fall back from stream-copy errors to H.264/AAC transcoding.

## Bounded State & Eviction
- **Self-eviction guard:** Protect the just-completed or currently served job (`protect_job_id`) when enforcing capacity/TTL caps so a `200 ready` response never immediately `404`s.
- **Bounded external buckets:** Cap every in-memory map keyed by external input (client IPs, pending prompts, jobs) and prune expired empty entries.

## Secrets & Test Isolation
- **Atomic secret files:** On POSIX, create secret temp files with `os.open(..., 0o600)` + `O_NOFOLLOW` + `fchmod` before writing (skip trailing path-based `os.chmod`, which follows symlinks); on Windows, unlink `.tmp` on write failure. Strip raw values from YAML/Pydantic errors (`include_input=False`) and keep secrets out of panel notices and exports.
- **Client-safe error boundary:** Return static or path/stderr-scrubbed messages in HTTP JSON errors and keep full redacted diagnostics in server logs using `redact_error(exc, extras)` (never `redact_secrets(f"...: {exc}")`, which misses chained `__cause__`/`__context__` secrets); attach `SecretCookie(cookie)` to `LoginRequiredError` only after a request was actually sent to a cookie-eligible host (`cookie_sent`).
- **Fail-closed headers & error sealing:** Inspect only the single rightmost non-empty proxy header token (failing closed to peer IP), check `.isascii()` before `hmac.compare_digest(str, str)`, and raise sanitized YAML/config errors outside `except` blocks to clear `__cause__` and `__context__`.
- **Global test isolation:** Every new live-managed config store must register an `autouse` isolation fixture in `test/conftest.py` so host `.env` or `data/config/*.yaml` never leak into `pytest`.
