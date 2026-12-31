from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.cache_clear import summarize_cache_row  # noqa: E402
from scripts.facebook_live_smoke import format_summary, summarize_result  # noqa: E402
from utils.redaction import redact_error  # noqa: E402


def _error_detail(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {redact_error(exc)}"


async def _facebook_credentials() -> tuple[str | None, str | None]:
    from core import pl_cfg

    platform = pl_cfg.platforms.get("facebook")
    cookie = platform.cookies[0].get_secret_value() if platform and platform.cookies else None
    return cookie, pl_cfg.roll_parser_proxy("facebook")


async def classify_ssr_story(canonical_url: str, *, cookie: str | None, proxy: str | None) -> dict[str, Any]:
    from parsehub.errors import UnsupportedError

    from services.facebook_photo_post import (
        FacebookVideoOnlyPostError,
        is_facebook_post_url,
        parse_facebook_photo_post,
    )

    if not is_facebook_post_url(canonical_url):
        return {"applicable": False, "classification": "not-a-feed-post"}
    try:
        result = await parse_facebook_photo_post(canonical_url, cookie=cookie, proxy=proxy)
        summary = summarize_result(result)
        return {"applicable": True, "classification": "photo", **summary}
    except FacebookVideoOnlyPostError as exc:
        return {"applicable": True, "classification": "video-only", "video_url": exc.video_url}
    except UnsupportedError as exc:
        return {"applicable": True, "classification": "unsupported", "error": _error_detail(exc)}
    except Exception as exc:
        return {"applicable": True, "classification": "error", "error": _error_detail(exc)}


async def probe_ytdlp(canonical_url: str, *, cookie: str | None, proxy: str | None) -> dict[str, Any]:
    from services.facebook_video import _extract_facebook_info, _is_reel_url, _select_video_entry

    try:
        data = await _extract_facebook_info(canonical_url, cookie=cookie, proxy=proxy, timeout=60)
        entry, _ = _select_video_entry(data, canonical_url=canonical_url, is_reel=_is_reel_url(canonical_url))
        return {
            "ok": True,
            "id": entry.get("id"),
            "uploader": entry.get("uploader") or entry.get("channel"),
            "duration": entry.get("duration"),
            "width": entry.get("width"),
            "height": entry.get("height"),
            "extractor": entry.get("extractor"),
        }
    except Exception as exc:
        return {"ok": False, "error": _error_detail(exc)}


async def read_cache_entries(canonical_url: str) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from db import get_session
    from db.models.cache import Cache

    try:
        async with get_session() as session:
            rows = list((await session.scalars(select(Cache).where(Cache.url == canonical_url))).all())
    except Exception as exc:
        return [{"error": _error_detail(exc)}]
    return [summarize_cache_row(row) for row in rows]


async def debug_facebook(url: str, *, attempts: int = 3) -> dict[str, Any]:
    from services.facebook_url import resolve_facebook_url
    from services.parser import ParseService

    cookie, proxy = await _facebook_credentials()
    try:
        canonical = await resolve_facebook_url(url, cookie=cookie, proxy=proxy)
    except Exception as exc:
        return {"url": url, "error": _error_detail(exc)}

    ssr = await classify_ssr_story(canonical, cookie=cookie, proxy=proxy)
    cache_entries = await read_cache_entries(canonical)
    svc = ParseService()
    probes: list[dict[str, Any]] = []
    parsed: list[dict[str, Any]] = []
    no_cookie_probe: dict[str, Any] | None = None
    for _ in range(attempts):
        probe = await probe_ytdlp(canonical, cookie=cookie, proxy=proxy)
        probes.append(probe)
        if cookie and not probe.get("ok") and no_cookie_probe is None:
            no_cookie_probe = await probe_ytdlp(canonical, cookie=None, proxy=proxy)
        try:
            result = await svc.parse(url)
            parsed.append(summarize_result(result))
        except Exception as exc:
            parsed.append({"error": _error_detail(exc)})
    return {
        "url": url,
        "canonical_url": canonical,
        "ssr": ssr,
        "cache": cache_entries,
        "ytdlp": probes,
        "ytdlp_no_cookie": no_cookie_probe,
        "parse": parsed,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inspect Facebook SSR Story, yt-dlp, parse routing, and cache.")
    parser.add_argument("--url", required=True, help="Facebook post/share URL.")
    parser.add_argument("--attempts", type=int, default=3, help="Probe/parse repetitions (default: 3).")
    args = parser.parse_args(argv)
    if args.attempts < 1:
        parser.error("--attempts must be >= 1")
    return args


def print_report(report: dict[str, Any]) -> None:
    print(f"URL: {report['url']}")
    if report.get("error"):
        print(f"Canonical: ERROR {report['error']}")
        return
    print(f"Canonical: {report['canonical_url']}")
    ssr = report["ssr"]
    if not ssr.get("applicable"):
        print("SSR Story: n/a (not a feed post)")
    elif ssr["classification"] == "photo":
        print(f"SSR Story: {format_summary(ssr)}")
    elif ssr["classification"] == "video-only" and ssr.get("video_url"):
        print(f"SSR Story: video-only -> {ssr['video_url']}")
    else:
        suffix = f": {ssr['error']}" if ssr.get("error") else ""
        print(f"SSR Story: {ssr['classification']}{suffix}")
    print(f"Cache entries: {len(report['cache'])}")
    for entry in report["cache"]:
        if entry.get("error"):
            print(f"  ERROR {entry['error']}")
        else:
            media = ",".join(entry["media_types"]) or "none"
            print(f"  key={entry['key_prefix']} media={media}")
    no_cookie = report.get("ytdlp_no_cookie")
    if isinstance(no_cookie, dict):
        if no_cookie.get("ok"):
            print(
                f"yt-dlp (no_cookie): video id={no_cookie['id']} uploader={no_cookie['uploader']} "
                f"duration={no_cookie['duration']} {no_cookie['width']}x{no_cookie['height']} "
                f"extractor={no_cookie['extractor']}"
            )
        else:
            print(f"yt-dlp (no_cookie): ERROR {no_cookie['error']}")
    total = len(report["parse"])
    for index, (probe, parsed) in enumerate(zip(report["ytdlp"], report["parse"], strict=True), start=1):
        if probe.get("ok"):
            print(
                f"Attempt {index}/{total} yt-dlp: video id={probe['id']} uploader={probe['uploader']} "
                f"duration={probe['duration']} {probe['width']}x{probe['height']} extractor={probe['extractor']}"
            )
        else:
            print(f"Attempt {index}/{total} yt-dlp: ERROR {probe['error']}")
        if parsed.get("error"):
            print(f"Attempt {index}/{total} parse: ERROR {parsed['error']}")
        else:
            print(f"Attempt {index}/{total} parse: {format_summary(parsed)}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = asyncio.run(debug_facebook(args.url, attempts=args.attempts))
    except Exception as exc:
        print(f"Debug failed: {redact_error(exc)}", file=sys.stderr)
        return 1
    print_report(report)
    return 1 if report.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
