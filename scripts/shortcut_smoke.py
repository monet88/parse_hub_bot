from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.redaction import redact_error, redact_secrets  # noqa: E402


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def _safe_output_filename(filename: str) -> str:
    name = Path(filename).name
    if name in ("", ".", ".."):
        return "item_0.bin"
    return name


def _extract_dl_tickets(path: str) -> list[str]:
    return [val for val in parse_qs(urlsplit(path).query).get("dl", ()) if val]


async def run_smoke(
    *,
    base_url: str,
    token: str,
    url: str,
    wait: int = 15,
    poll_timeout: float = 120.0,
    output_dir: Path | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """Run an end-to-end smoke check against the Shortcut HTTP API without printing secrets."""
    raw_token = token
    token = token.strip()
    if not token or any(ch in token for ch in ("\r", "\n")):
        raise ValueError("Invalid Shortcut token.")
    secrets_to_redact: list[str] = [raw_token, token]

    owns_session = session is None
    client = (
        session
        if session is not None
        else aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=max(30.0, poll_timeout)))
    )
    auth_headers = {"Authorization": f"Bearer {token}"}
    try:
        # 1. GET /health
        async with client.get(_join_url(base_url, "/health")) as resp:
            if resp.status != 200:
                raise RuntimeError(f"/health returned HTTP {resp.status}")
            health_body = await resp.json()
            if health_body != {"ok": True}:
                raise RuntimeError(f"/health returned unexpected body: {health_body!r}")
        print("[OK] GET /health -> 200", flush=True)

        # 2. Unauthenticated POST /api/v1/jobs -> 401 or 503
        async with client.post(_join_url(base_url, "/api/v1/jobs"), json={"url": url}) as resp:
            if resp.status not in (401, 503):
                raise RuntimeError(f"Unauthenticated POST /api/v1/jobs returned HTTP {resp.status}")
            unauth_status = resp.status
        print(f"[OK] Unauthenticated POST /api/v1/jobs -> {unauth_status}", flush=True)

        # 3. Invalid Bearer token -> 401
        async with client.post(
            _join_url(base_url, "/api/v1/jobs"),
            json={"url": url},
            headers={"Authorization": "Bearer invalid-smoke-token-0000"},
        ) as resp:
            if resp.status != 401:
                raise RuntimeError(f"Invalid Bearer POST /api/v1/jobs returned HTTP {resp.status}")
        print("[OK] Invalid Bearer POST /api/v1/jobs -> 401", flush=True)

        # 4. Authenticated POST /api/v1/jobs?wait=... + 202 polling
        async with client.post(
            _join_url(base_url, f"/api/v1/jobs?wait={wait}"),
            json={"url": url},
            headers=auth_headers,
        ) as resp:
            if resp.status not in (200, 202):
                text = redact_secrets(await resp.text(), (token,))[:500]
                raise RuntimeError(f"Authenticated POST /api/v1/jobs returned HTTP {resp.status}: {text}")
            job_data: dict[str, Any] = await resp.json()
            post_status = resp.status

        job_id = str(job_data["job_id"])
        deadline = time.monotonic() + poll_timeout
        while job_data.get("status") in ("queued", "running"):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Job {job_id} did not finish within {poll_timeout}s")
            await asyncio.sleep(0.25)
            async with client.get(_join_url(base_url, f"/api/v1/jobs/{job_id}"), headers=auth_headers) as resp:
                if resp.status not in (200, 202):
                    raise RuntimeError(f"GET /api/v1/jobs/{job_id} returned HTTP {resp.status}")
                job_data = await resp.json()

        if job_data.get("status") != "ready":
            raise RuntimeError(f"Job {job_id} failed: {job_data.get('error') or job_data.get('message')}")
        items: list[dict[str, Any]] = list(job_data.get("items") or [])
        if not items:
            raise RuntimeError(f"Job {job_id} returned no items")
        print(f"[OK] Job {job_id} ready (initial HTTP {post_status}, items={len(items)})", flush=True)

        # 5. Bearer download, Range (206), and ?dl= ticket download (without Bearer)
        first = items[0]
        download_path = str(first["download_path"])
        ticket_download_path = str(first["ticket_download_path"])
        secrets_to_redact.extend(_extract_dl_tickets(ticket_download_path))
        filename = str(first.get("filename") or "item_0.bin")

        async with client.get(_join_url(base_url, download_path), headers=auth_headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Bearer file download returned HTTP {resp.status}")
            full_bytes = await resp.read()
        if not full_bytes:
            raise RuntimeError("Downloaded file was empty")
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            resolved_dir = output_dir.resolve()
            dest = (resolved_dir / _safe_output_filename(filename)).resolve()
            if dest.parent != resolved_dir:
                raise RuntimeError("Resolved output path escapes output directory")
            dest.write_bytes(full_bytes)
        print(f"[OK] Bearer download {download_path} -> 200 ({len(full_bytes)} bytes)", flush=True)

        range_end = min(1023, len(full_bytes) - 1)
        async with client.get(
            _join_url(base_url, download_path),
            headers={**auth_headers, "Range": f"bytes=0-{range_end}"},
        ) as resp:
            if resp.status != 206:
                raise RuntimeError(f"Range download returned HTTP {resp.status}")
            range_bytes = await resp.read()
            if range_bytes != full_bytes[: range_end + 1]:
                raise RuntimeError("Range response bytes did not match full download prefix")
            range_status = resp.status
        print(f"[OK] Range download bytes=0-{range_end} -> 206", flush=True)

        async with client.get(_join_url(base_url, ticket_download_path)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Ticket download returned HTTP {resp.status}")
            ticket_bytes = await resp.read()
            if ticket_bytes != full_bytes:
                raise RuntimeError("Ticket download bytes did not match Bearer download")
            ticket_status = resp.status
        print(f"[OK] Ticket download {download_path} (ticket redacted) -> 200", flush=True)

        return {
            "job_id": job_id,
            "status": str(job_data["status"]),
            "items_count": len(items),
            "bytes": len(full_bytes),
            "range_status": range_status,
            "ticket_status": ticket_status,
        }
    except Exception as exc:
        redacted = redact_error(exc, secrets_to_redact)
        if isinstance(exc, TimeoutError):
            raise TimeoutError(redacted) from None
        raise RuntimeError(redacted) from None
    finally:
        if owns_session:
            await client.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Smoke-test the ParseHubBot Shortcut HTTP API.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8788", help="Shortcut API base URL.")
    parser.add_argument(
        "--token",
        default=None,
        help="Shortcut Bearer token (falls back to SHORTCUT_SMOKE_TOKEN env var).",
    )
    parser.add_argument("--url", required=True, help="Media URL to submit.")
    parser.add_argument("--wait", type=int, default=15, help="Initial POST wait seconds (default: 15).")
    parser.add_argument("--poll-timeout", type=float, default=120.0, help="Max poll seconds (default: 120).")
    parser.add_argument("--output-dir", type=Path, default=None, help="Optional directory to save downloaded item.")
    args = parser.parse_args(argv)
    if args.wait < 0:
        parser.error("--wait must be >= 0")
    if not math.isfinite(args.poll_timeout) or args.poll_timeout <= 0:
        parser.error("--poll-timeout must be a finite number > 0")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw_token = args.token if args.token is not None else os.environ.get("SHORTCUT_SMOKE_TOKEN", "")
    token = raw_token.strip()
    if not token:
        print("Error: missing Shortcut token (--token or SHORTCUT_SMOKE_TOKEN).", file=sys.stderr)
        return 2
    try:
        asyncio.run(
            run_smoke(
                base_url=args.base_url,
                token=token,
                url=args.url,
                wait=args.wait,
                poll_timeout=args.poll_timeout,
                output_dir=args.output_dir,
            )
        )
    except Exception as exc:
        print(f"Smoke check failed: {redact_error(exc, (raw_token, token))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
