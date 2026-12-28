from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Remove persistent file_id cache entries for one URL.")
    parser.add_argument("--url", required=True, help="Original or canonical URL.")
    parser.add_argument("--user-id", type=int, default=None, help="Only clear this Telegram user's scoped entry.")
    parser.add_argument("--dry-run", action="store_true", help="Show matching entries without deleting them.")
    parser.add_argument(
        "--no-resolve",
        action="store_true",
        help="Treat --url as canonical and skip network resolution.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print the result as JSON.")
    return parser.parse_args(argv)


async def resolve_cache_url(url: str, *, resolve: bool) -> str:
    raw = url.strip()
    if not resolve:
        return raw
    try:
        from services.parser import ParseService

        return await ParseService().get_raw_url(raw)
    except Exception as e:
        print(
            f"Warning: could not resolve URL ({type(e).__name__}); matching the raw URL only.",
            file=sys.stderr,
        )
        return raw


def _cache_keys(user_id: int, canonical_url: str) -> list[str]:
    from services.cache import cache_row_key, cache_scope_key

    scope = cache_scope_key(user_id, canonical_url)
    legacy = hashlib.sha256(scope.encode("utf-8")).hexdigest()
    current = cache_row_key(scope)
    return [current] if current == legacy else [current, legacy]


def summarize_cache_row(row: Any) -> dict[str, Any]:
    data = row.entry_json if isinstance(row.entry_json, dict) else {}
    media = data.get("media") or []
    types = [str(item.get("type")) for item in media if isinstance(item, dict)]
    return {"key_prefix": str(row.key)[:12], "media_types": types}


async def clear_cache_entries(
    canonical_url: str,
    *,
    user_id: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    from sqlalchemy import delete, select

    from db import get_session
    from db.models.cache import Cache

    async with get_session() as session:
        if user_id is None:
            rows = list((await session.scalars(select(Cache).where(Cache.url == canonical_url))).all())
        else:
            keys = _cache_keys(user_id, canonical_url)
            rows = list((await session.scalars(select(Cache).where(Cache.key.in_(keys)))).all())
        entries = [summarize_cache_row(row) for row in rows]
        deleted = 0
        if rows and not dry_run:
            if user_id is None:
                result = await session.execute(delete(Cache).where(Cache.url == canonical_url))
            else:
                result = await session.execute(delete(Cache).where(Cache.key.in_(keys)))
            deleted = int(getattr(result, "rowcount", 0) or 0)
    return {
        "url": canonical_url,
        "user_id": user_id,
        "dry_run": dry_run,
        "matched": len(rows),
        "deleted": deleted,
        "entries": entries,
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    canonical = await resolve_cache_url(args.url, resolve=not args.no_resolve)
    return await clear_cache_entries(canonical, user_id=args.user_id, dry_run=args.dry_run)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = asyncio.run(run(args))
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    verb = "Would clear" if result["dry_run"] else "Cleared"
    count = result["matched"] if result["dry_run"] else result["deleted"]
    if count == 0:
        print(f"No cache entries matched: {result['url']}")
        return 0
    print(f"{verb} {count} cache entries for: {result['url']}")
    for entry in result["entries"]:
        media = ",".join(entry["media_types"]) or "none"
        print(f"  key={entry['key_prefix']} media={media}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
