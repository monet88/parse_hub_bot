from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from core.config import bs
from core.shortcut_tokens import ShortcutTokenStore
from services.shortcut_api import create_shortcut_app
from services.shortcut_jobs import ShortcutJobManager, create_jobs_extension
from services.shortcut_rate_limit import (
    SlidingWindowRateLimiter,
    extract_client_ip,
    make_post_job_rate_limit_guard,
)


def _mock_request(peer: str, headers: dict[str, str]) -> Any:
    return make_mocked_request("POST", "/api/v1/jobs", headers=headers).clone(remote=peer)


def test_extract_client_ip_trust_and_header_rules() -> None:
    # Loopback peer (Tailscale Funnel): rightmost valid X-Forwarded-For, ignores CF-Connecting-IP
    req = _mock_request(
        "127.0.0.1",
        {
            "X-Forwarded-For": "198.51.100.10, bad-ip, 203.0.113.5",
            "CF-Connecting-IP": "192.0.2.99",
        },
    )
    assert extract_client_ip(req, bind_all=False, trust_cf_header=False) == "203.0.113.5"
    assert extract_client_ip(req, bind_all=False, trust_cf_header=True) == "192.0.2.99"

    # IPv4-mapped IPv6 loopback peer
    req_v6_mapped = _mock_request("::ffff:127.0.0.1", {"X-Forwarded-For": "203.0.113.8"})
    assert extract_client_ip(req_v6_mapped, bind_all=False, trust_cf_header=False) == "203.0.113.8"

    # Private Docker-bridge peer: trusted ONLY when bind_all=True
    req_private = _mock_request(
        "172.17.0.2",
        {"X-Forwarded-For": "203.0.113.7", "CF-Connecting-IP": "192.0.2.50"},
    )
    assert extract_client_ip(req_private, bind_all=False, trust_cf_header=True) == "172.17.0.2"
    assert extract_client_ip(req_private, bind_all=True, trust_cf_header=False) == "203.0.113.7"
    assert extract_client_ip(req_private, bind_all=True, trust_cf_header=True) == "192.0.2.50"

    # Untrusted public peer: ignores all forwarding headers
    req_public = _mock_request(
        "8.8.8.8",
        {"X-Forwarded-For": "203.0.113.9", "CF-Connecting-IP": "192.0.2.77"},
    )
    assert extract_client_ip(req_public, bind_all=True, trust_cf_header=True) == "8.8.8.8"


def test_sliding_window_rate_limiter_token_and_ip_limits() -> None:
    now = [100.0]
    limiter = SlidingWindowRateLimiter(token_limit=10, ip_limit=20, window_seconds=60.0, clock=lambda: now[0])

    # 10 requests for token_a from ip_1 succeed
    for _ in range(10):
        assert limiter.check("token_a", "198.51.100.1") is None

    # 11th for token_a is blocked (and must NOT consume ip_1 capacity)
    retry = limiter.check("token_a", "198.51.100.1")
    assert retry is not None and 59.0 <= retry <= 60.0

    # 10 requests for token_b from same ip_1 succeed (total 20 on ip_1)
    for _ in range(10):
        assert limiter.check("token_b", "198.51.100.1") is None

    # 21st on ip_1 (even with fresh token_c) is blocked by IP limit
    retry_ip = limiter.check("token_c", "198.51.100.1")
    assert retry_ip is not None and 59.0 <= retry_ip <= 60.0

    # Advancing past window resets both limits and prunes inactive buckets
    now[0] += 60.0
    assert limiter.check("token_a", "198.51.100.1") is None
    assert limiter.check("token_c", "198.51.100.1") is None
    assert "token_b" not in limiter._token_hits


def test_sliding_window_rate_limiter_validation_and_ip_bucket_cap() -> None:
    for kwargs in (
        {"token_limit": 0},
        {"token_limit": -1},
        {"ip_limit": 0},
        {"window_seconds": 0.0},
        {"window_seconds": -5.0},
        {"window_seconds": float("nan")},
        {"window_seconds": float("inf")},
        {"max_ip_buckets": 0},
    ):
        with pytest.raises(ValueError):
            SlidingWindowRateLimiter(**kwargs)

    now = [100.0]
    limiter = SlidingWindowRateLimiter(
        token_limit=100,
        ip_limit=10,
        window_seconds=60.0,
        clock=lambda: now[0],
        max_ip_buckets=3,
    )
    assert limiter.check("tok", "198.51.100.1") is None
    now[0] = 101.0
    assert limiter.check("tok", "198.51.100.2") is None
    now[0] = 102.0
    assert limiter.check("tok", "198.51.100.3") is None
    # Refresh ip1 so ip2 becomes the oldest inactive bucket
    now[0] = 103.0
    assert limiter.check("tok", "198.51.100.1") is None

    # Adding ip4 at cap evicts oldest inactive (ip2) and keeps len <= max_ip_buckets
    now[0] = 104.0
    assert limiter.check("tok", "198.51.100.4") is None
    assert len(limiter._ip_hits) == 3
    assert "198.51.100.2" not in limiter._ip_hits
    assert set(limiter._ip_hits) == {"198.51.100.1", "198.51.100.3", "198.51.100.4"}

    # When an older bucket expires (102 + 60 = 162), adding ip5 drops expired ip3 first
    now[0] = 162.5
    assert limiter.check("tok", "198.51.100.5") is None
    assert len(limiter._ip_hits) <= 3
    assert "198.51.100.3" not in limiter._ip_hits
    assert "198.51.100.4" in limiter._ip_hits
    assert "198.51.100.5" in limiter._ip_hits


def test_http_rate_limit_per_token_per_ip_and_cf_header(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    monkeypatch.setattr(bs, "shortcut_trust_cf_header", False)
    store = ShortcutTokenStore()

    async def scenario() -> None:
        _, tok1 = await store.create("tok1")
        _, tok2 = await store.create("tok2")
        _, tok3 = await store.create("tok3")

        # Test default create_jobs_extension() wiring (no explicit manager)
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension()])
        async with TestClient(TestServer(app)) as client:
            # 10 requests with tok1 succeed (422 invalid/empty URL, not rate limited)
            for i in range(10):
                resp = await client.post(
                    "/api/v1/jobs",
                    json={"url": ""},
                    headers={
                        "Authorization": f"Bearer {tok1}",
                        "X-Forwarded-For": "203.0.113.10",
                        "CF-Connecting-IP": f"192.0.2.{i + 1}",
                    },
                )
                assert resp.status == 422

            # 11th request with tok1 returns 429 + Retry-After + sanitized JSON
            blocked = await client.post(
                "/api/v1/jobs",
                json={"url": ""},
                headers={
                    "Authorization": f"Bearer {tok1}",
                    "X-Forwarded-For": "203.0.113.10",
                    "CF-Connecting-IP": "192.0.2.99",
                },
            )
            assert blocked.status == 429
            assert int(blocked.headers["Retry-After"]) >= 1
            body = await blocked.json()
            assert body == {
                "ok": False,
                "error": "rate_limited",
                "message": "Rate limit exceeded. Please retry later.",
            }
            assert tok1 not in str(body)

            # Rotating CF-Connecting-IP under SHORTCUT_TRUST_CF_HEADER=false does NOT bypass per-IP 20/min
            for i in range(10):
                resp = await client.post(
                    "/api/v1/jobs",
                    json={"url": ""},
                    headers={
                        "Authorization": f"Bearer {tok2}",
                        "X-Forwarded-For": "203.0.113.10",
                        "CF-Connecting-IP": f"192.0.2.{50 + i}",
                    },
                )
                assert resp.status == 422

            # 21st request from same X-Forwarded-For IP with tok3 is blocked by IP limit
            ip_blocked = await client.post(
                "/api/v1/jobs",
                json={"url": ""},
                headers={
                    "Authorization": f"Bearer {tok3}",
                    "X-Forwarded-For": "203.0.113.10",
                    "CF-Connecting-IP": "192.0.2.200",
                },
            )
            assert ip_blocked.status == 429
            assert int(ip_blocked.headers["Retry-After"]) >= 1

            # When SHORTCUT_TRUST_CF_HEADER=true, CF-Connecting-IP is trusted so a distinct CF IP succeeds
            monkeypatch.setattr(bs, "shortcut_trust_cf_header", True)
            cf_ok = await client.post(
                "/api/v1/jobs",
                json={"url": ""},
                headers={
                    "Authorization": f"Bearer {tok3}",
                    "X-Forwarded-For": "203.0.113.10",
                    "CF-Connecting-IP": "192.0.2.201",
                },
            )
            assert cf_ok.status == 422

    asyncio.run(scenario())


def test_shortcut_job_manager_injectable_post_job_guard(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()

    async def scenario() -> None:
        _, tok = await store.create("tok")
        limiter = SlidingWindowRateLimiter(token_limit=1, ip_limit=5, window_seconds=60.0)
        manager = ShortcutJobManager(
            token_store=store,
            download_dir=tmp_path / "dl",
            post_job_guard=make_post_job_rate_limit_guard(limiter),
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            r1 = await client.post("/api/v1/jobs", json={"url": ""}, headers={"Authorization": f"Bearer {tok}"})
            assert r1.status == 422
            r2 = await client.post("/api/v1/jobs", json={"url": ""}, headers={"Authorization": f"Bearer {tok}"})
            assert r2.status == 429

    asyncio.run(scenario())


def test_multi_header_xff_uses_last_header_and_429_refreshes_lru() -> None:
    from multidict import CIMultiDict

    headers = CIMultiDict(
        [
            ("X-Forwarded-For", "198.51.100.99"),
            ("X-Forwarded-For", "203.0.113.50, 203.0.113.51"),
        ]
    )
    fake_req = SimpleNamespace(remote="127.0.0.1", headers=headers)
    assert extract_client_ip(fake_req, bind_all=False, trust_cf_header=False) == "203.0.113.51"  # type: ignore[arg-type]

    now = [100.0]
    limiter = SlidingWindowRateLimiter(
        token_limit=100, ip_limit=1, window_seconds=60.0, clock=lambda: now[0], max_ip_buckets=2
    )
    assert limiter.check("tok1", "10.0.0.1") is None
    assert limiter.check("tok1", "10.0.0.2") is None
    now[0] = 110.0
    # 10.0.0.1 hits 429 and refreshes its LRU position ahead of 10.0.0.2
    assert limiter.check("tok1", "10.0.0.1") is not None
    # New IP 10.0.0.3 evicts 10.0.0.2 (least recently active), keeping throttled 10.0.0.1
    assert limiter.check("tok1", "10.0.0.3") is None
    assert "10.0.0.1" in limiter._ip_hits
    assert "10.0.0.2" not in limiter._ip_hits
    assert limiter.check("tok1", "10.0.0.1") is not None


def test_extract_client_ip_fails_closed_on_malformed_rightmost_xff_and_duplicate_cf() -> None:
    from multidict import CIMultiDict

    bad_xff_unknown = _mock_request("127.0.0.1", {"X-Forwarded-For": "198.51.100.10, unknown"})
    assert extract_client_ip(bad_xff_unknown, bind_all=False, trust_cf_header=False) == "127.0.0.1"

    bad_xff_port = _mock_request("127.0.0.1", {"X-Forwarded-For": "198.51.100.10, 203.0.113.5:4321"})
    assert extract_client_ip(bad_xff_port, bind_all=False, trust_cf_header=False) == "127.0.0.1"

    multi_bad_xff = CIMultiDict(
        [
            ("X-Forwarded-For", "198.51.100.10"),
            ("X-Forwarded-For", "unknown"),
        ]
    )
    fake_multi_xff = SimpleNamespace(remote="127.0.0.1", headers=multi_bad_xff)
    assert extract_client_ip(fake_multi_xff, bind_all=False, trust_cf_header=False) == "127.0.0.1"  # type: ignore[arg-type]

    dup_cf_valid = CIMultiDict(
        [
            ("CF-Connecting-IP", "198.51.100.10"),
            ("CF-Connecting-IP", "192.0.2.88"),
        ]
    )
    fake_cf_valid = SimpleNamespace(remote="127.0.0.1", headers=dup_cf_valid)
    assert extract_client_ip(fake_cf_valid, bind_all=False, trust_cf_header=True) == "192.0.2.88"  # type: ignore[arg-type]

    dup_cf_invalid = CIMultiDict(
        [
            ("CF-Connecting-IP", "198.51.100.10"),
            ("CF-Connecting-IP", "not-an-ip"),
            ("X-Forwarded-For", "203.0.113.44"),
        ]
    )
    fake_cf_invalid = SimpleNamespace(remote="127.0.0.1", headers=dup_cf_invalid)
    assert extract_client_ip(fake_cf_invalid, bind_all=False, trust_cf_header=True) == "127.0.0.1"  # type: ignore[arg-type]
