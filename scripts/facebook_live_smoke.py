from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.redaction import redact_error  # noqa: E402


def summarize_result(result: Any) -> dict[str, Any]:
    media = getattr(result, "media", None)
    items = media if isinstance(media, list) else ([media] if media is not None else [])
    counts: dict[str, int] = {}
    for item in items:
        kind = type(item).__name__
        counts[kind] = counts.get(kind, 0) + 1
    kinds = set(counts)
    if not counts:
        kind = "empty"
    elif kinds == {"ImageRef"}:
        kind = "photo"
    elif counts == {"VideoRef": 1}:
        kind = "video"
    elif kinds == {"AniRef"}:
        kind = "animation"
    else:
        kind = "other"
    return {"result_type": type(result).__name__, "kind": kind, "media_counts": counts}


def format_summary(summary: dict[str, Any]) -> str:
    counts = summary.get("media_counts") or {}
    media = ", ".join(f"{name}={count}" for name, count in sorted(counts.items())) or "none"
    return f"result={summary.get('result_type')} kind={summary.get('kind')} media=[{media}]"


async def run_smoke(*, url: str, attempts: int = 3, expect: str = "auto") -> dict[str, Any]:
    """Run full metadata parses repeatedly; several attempts expose intermittent FB routing."""
    from services.parser import ParseService

    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    svc = ParseService()
    try:
        canonical = await svc.get_raw_url(url)
    except Exception as exc:
        raise RuntimeError(f"resolve failed: {type(exc).__name__}: {redact_error(exc)}") from None
    print(f"Canonical URL: {canonical}", flush=True)

    kinds: list[str] = []
    summaries: list[dict[str, Any]] = []
    for index in range(1, attempts + 1):
        prefix = f"Attempt {index}/{attempts}"
        try:
            result = await svc.parse(url)
            summary = summarize_result(result)
            print(f"{prefix}: {format_summary(summary)}", flush=True)
            kinds.append(str(summary["kind"]))
            summaries.append(summary)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {redact_error(exc)}"
            print(f"{prefix}: ERROR {detail}", flush=True)
            kinds.append("error")
            summaries.append({"error": detail})

    if len(set(kinds)) != 1:
        raise RuntimeError(f"inconsistent media kinds across {attempts} attempts: {kinds}")
    if kinds[0] == "error":
        raise RuntimeError(f"all {attempts} attempts failed: {summaries[0]['error']}")
    kind = kinds[0]
    if expect != "auto" and kind != expect:
        raise RuntimeError(f"expected {expect}, got {kind}")
    return {"canonical_url": canonical, "kind": kind, "attempts": attempts, "results": summaries}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manual live smoke test for Facebook feed-post parsing.")
    parser.add_argument("--url", required=True, help="Facebook post/share URL.")
    parser.add_argument("--attempts", type=int, default=3, help="Full parses to run (default: 3).")
    parser.add_argument(
        "--expect",
        choices=("auto", "photo", "video"),
        default="auto",
        help="Expected media kind; auto requires all attempts to agree.",
    )
    args = parser.parse_args(argv)
    if args.attempts < 1:
        parser.error("--attempts must be >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = asyncio.run(run_smoke(url=args.url, attempts=args.attempts, expect=args.expect))
    except Exception as exc:
        print(f"Smoke failed: {redact_error(exc)}", file=sys.stderr)
        return 1
    print(f"Smoke passed: {result['attempts']}x {result['kind']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
