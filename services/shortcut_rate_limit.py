from __future__ import annotations

import ipaddress
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from core.config import bs
from services.shortcut_api import AUTHENTICATED_TOKEN_ID_KEY, BIND_ALL_KEY

type _IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse_ip(raw: str | None) -> _IPAddress | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def _header_values(headers: Any, name: str) -> list[str]:
    getall = getattr(headers, "getall", None)
    if callable(getall):
        return list(getall(name, ()))
    raw = headers.get(name)
    return [raw] if raw else []


def _rightmost_header_token(headers: Any, name: str) -> str | None:
    for raw in reversed(_header_values(headers, name)):
        for part in reversed(raw.split(",")):
            token = part.strip()
            if token:
                return token
    return None


def extract_client_ip(request: web.Request, *, bind_all: bool, trust_cf_header: bool) -> str:
    """Extract client IP from request, trusting proxy headers only from trusted peers."""
    peer = _parse_ip(request.remote)
    if peer is None:
        return request.remote or "unknown"

    trusted_peer = peer.is_loopback or (bind_all and peer.is_private)
    if not trusted_peer:
        return str(peer)

    if trust_cf_header:
        cf_token = _rightmost_header_token(request.headers, "CF-Connecting-IP")
        if cf_token is not None:
            cf_ip = _parse_ip(cf_token)
            return str(cf_ip) if cf_ip is not None else str(peer)

    xff_token = _rightmost_header_token(request.headers, "X-Forwarded-For")
    if xff_token is not None:
        xff_ip = _parse_ip(xff_token)
        return str(xff_ip) if xff_ip is not None else str(peer)

    return str(peer)


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter enforcing per-token and per-IP caps."""

    def __init__(
        self,
        token_limit: int = 10,
        ip_limit: int = 20,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        max_ip_buckets: int = 10_000,
    ) -> None:
        if token_limit < 1:
            raise ValueError("token_limit must be >= 1")
        if ip_limit < 1:
            raise ValueError("ip_limit must be >= 1")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        if max_ip_buckets < 1:
            raise ValueError("max_ip_buckets must be >= 1")
        self._token_limit = token_limit
        self._ip_limit = ip_limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._max_ip_buckets = max_ip_buckets
        self._token_hits: dict[str, deque[float]] = {}
        self._ip_hits: dict[str, deque[float]] = {}
        self._last_sweep = self._clock()

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _prune_map(self, hits: dict[str, deque[float]], cutoff: float) -> None:
        stale_keys: list[str] = []
        for key, bucket in hits.items():
            self._prune(bucket, cutoff)
            if not bucket:
                stale_keys.append(key)
        for key in stale_keys:
            del hits[key]

    def check(self, token_id: str, client_ip: str) -> float | None:
        now = self._clock()
        cutoff = now - self._window_seconds
        if now - self._last_sweep >= self._window_seconds:
            self._prune_map(self._token_hits, cutoff)
            self._prune_map(self._ip_hits, cutoff)
            self._last_sweep = now

        token_bucket = self._token_hits.get(token_id)
        if token_bucket is not None:
            self._prune(token_bucket, cutoff)
            if not token_bucket:
                del self._token_hits[token_id]
                token_bucket = None

        ip_bucket = self._ip_hits.get(client_ip)
        if ip_bucket is not None:
            self._prune(ip_bucket, cutoff)
            if not ip_bucket:
                del self._ip_hits[client_ip]
                ip_bucket = None

        waits: list[float] = []
        if token_bucket is not None and len(token_bucket) >= self._token_limit:
            waits.append(max(0.0, self._window_seconds - (now - token_bucket[0])))
        if ip_bucket is not None and len(ip_bucket) >= self._ip_limit:
            waits.append(max(0.0, self._window_seconds - (now - ip_bucket[0])))

        if waits:
            if ip_bucket is not None:
                del self._ip_hits[client_ip]
                self._ip_hits[client_ip] = ip_bucket
            return max(waits)

        if ip_bucket is None and len(self._ip_hits) >= self._max_ip_buckets:
            while self._ip_hits:
                oldest_ip = next(iter(self._ip_hits))
                oldest_bucket = self._ip_hits[oldest_ip]
                if not oldest_bucket or oldest_bucket[-1] <= cutoff:
                    del self._ip_hits[oldest_ip]
                else:
                    break
            while len(self._ip_hits) >= self._max_ip_buckets:
                oldest_ip = next(iter(self._ip_hits))
                del self._ip_hits[oldest_ip]

        if token_bucket is None:
            token_bucket = deque()
            self._token_hits[token_id] = token_bucket
        token_bucket.append(now)

        if ip_bucket is None:
            ip_bucket = deque()
        else:
            del self._ip_hits[client_ip]
        ip_bucket.append(now)
        self._ip_hits[client_ip] = ip_bucket
        return None


def make_post_job_rate_limit_guard(
    limiter: SlidingWindowRateLimiter | None = None,
    *,
    trust_cf_header: bool | None = None,
) -> Callable[[web.Request], Awaitable[web.StreamResponse | None]]:
    """Create a ShortcutJobManager post_job_guard enforcing token and IP rate limits."""
    active_limiter = limiter if limiter is not None else SlidingWindowRateLimiter()

    async def guard(request: web.Request) -> web.StreamResponse | None:
        token_id = request[AUTHENTICATED_TOKEN_ID_KEY]
        bind_all = bool(request.app.get(BIND_ALL_KEY, False))
        trust_cf = trust_cf_header if trust_cf_header is not None else bs.shortcut_trust_cf_header
        client_ip = extract_client_ip(request, bind_all=bind_all, trust_cf_header=trust_cf)
        retry_after = active_limiter.check(token_id, client_ip)
        if retry_after is None:
            return None
        retry_seconds = max(1, math.ceil(retry_after))
        return web.json_response(
            {
                "ok": False,
                "error": "rate_limited",
                "message": "Rate limit exceeded. Please retry later.",
            },
            status=429,
            headers={"Retry-After": str(retry_seconds)},
        )

    return guard
