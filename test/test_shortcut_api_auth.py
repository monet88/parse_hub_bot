import asyncio
from pathlib import Path

import aiohttp
import pytest

from core.shortcut_tokens import ShortcutTokenStore
from services.shortcut_api import (
    AUTHENTICATED_TOKEN_ID_KEY,
    BIND_ALL_KEY,
    ShortcutEndpoint,
    ShortcutExtension,
)
from services.shortcut_jobs import ShortcutJobManager, create_jobs_extension


def make_test_extension(events: list[str] | None = None) -> ShortcutExtension:
    async def protected_handler(request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.json_response({"ok": True, "token_id": request[AUTHENTICATED_TOKEN_ID_KEY]})

    async def dl_handler(request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.json_response({"ok": True, "dl": request.query.get("dl")})

    dl_handler.allow_dl_ticket = True  # type: ignore[attr-defined]

    def register_routes(app: aiohttp.web.Application) -> None:
        app.router.add_get("/api/v1/protected", protected_handler)
        app.router.add_get("/api/v1/dl", dl_handler)

    async def on_startup(app: aiohttp.web.Application) -> None:
        if events is not None:
            events.append("startup")

    async def on_shutdown(app: aiohttp.web.Application) -> None:
        if events is not None:
            events.append("shutdown")

    async def on_cleanup(app: aiohttp.web.Application) -> None:
        if events is not None:
            events.append("cleanup")

    return ShortcutExtension(
        register_routes=register_routes,
        on_startup=on_startup,
        on_shutdown=on_shutdown,
        on_cleanup=on_cleanup,
    )


def test_health_and_fail_closed_auth_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    store = ShortcutTokenStore()
    events: list[str] = []

    async def scenario() -> None:
        endpoint = ShortcutEndpoint(
            host="127.0.0.1",
            port=0,
            token_store=store,
            extensions=[make_test_extension(events)],
        )
        await endpoint.start()
        try:
            base = f"http://127.0.0.1:{endpoint.port}"
            async with aiohttp.ClientSession() as session:
                # 1. /health is unauthenticated and returns {"ok": true} only
                async with session.get(f"{base}/health") as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True}

                # 2. Zero tokens -> fail closed with 503 (even on allow_dl_ticket routes)
                async with session.get(f"{base}/api/v1/protected") as resp:
                    assert resp.status == 503
                async with session.get(f"{base}/api/v1/dl?dl=ticket123") as resp:
                    assert resp.status == 503

                # Create a token
                info, secret = await store.create("iphone")

                # 3. Missing / malformed / non-ASCII / unknown Bearer -> 401 + WWW-Authenticate
                for headers in (
                    {},
                    {"Authorization": "Basic abc"},
                    {"Authorization": "Bearer"},
                    {"Authorization": "Bearer a b"},
                    {"Authorization": "Bearer unknown-secret-0123456789"},
                ):
                    async with session.get(f"{base}/api/v1/protected", headers=headers) as resp:
                        assert resp.status == 401
                        assert resp.headers.get("WWW-Authenticate") == "Bearer"

                # Non-ASCII Bearer header must not raise 500
                async with session.get(
                    f"{base}/api/v1/protected",
                    headers={"Authorization": "Bearer \u94a5\u5319-secret-012345"},
                ) as resp:
                    assert resp.status == 401
                    assert resp.headers.get("WWW-Authenticate") == "Bearer"

                # 4. Valid Bearer token passes token_id to handler
                async with session.get(
                    f"{base}/api/v1/protected",
                    headers={"Authorization": f"Bearer {secret}"},
                ) as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True, "token_id": info.token_id}

                # 5. ?dl= pass-through only on allow_dl_ticket=True and without Authorization header
                async with session.get(f"{base}/api/v1/protected?dl=ticket123") as resp:
                    assert resp.status == 401
                async with session.get(f"{base}/api/v1/dl?dl=ticket123") as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True, "dl": "ticket123"}
                async with session.get(
                    f"{base}/api/v1/dl?dl=ticket123",
                    headers={"Authorization": "Bearer invalid-secret-012345"},
                ) as resp:
                    assert resp.status == 401

                # 6. Revoking token immediately returns 401 (and 503 once zero tokens remain)
                await store.revoke(["iphone"])
                async with session.get(
                    f"{base}/api/v1/protected",
                    headers={"Authorization": f"Bearer {secret}"},
                ) as resp:
                    assert resp.status == 503

                # Add another token to verify 401 when store is non-empty
                await store.create("ipad")
                async with session.get(
                    f"{base}/api/v1/protected",
                    headers={"Authorization": f"Bearer {secret}"},
                ) as resp:
                    assert resp.status == 401
        finally:
            await endpoint.stop()
            await endpoint.stop()  # idempotent stop

    asyncio.run(scenario())
    assert events == ["startup", "shutdown", "cleanup"]


def test_auth_middleware_allowlists_only_get_health_and_bind_all_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    store = ShortcutTokenStore()
    observed_bind_all: list[bool] = []

    async def custom_internal(request: aiohttp.web.Request) -> aiohttp.web.Response:
        observed_bind_all.append(request.app[BIND_ALL_KEY])
        return aiohttp.web.json_response({"ok": True, "token_id": request[AUTHENTICATED_TOKEN_ID_KEY]})

    async def custom_public(_request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.json_response({"ok": True, "public": True})

    custom_public.allow_anonymous = True  # type: ignore[attr-defined]

    def register_routes(app: aiohttp.web.Application) -> None:
        app.router.add_get("/internal/status", custom_internal)
        app.router.add_get("/public/ping", custom_public)

    ext = ShortcutExtension(register_routes=register_routes)

    assert ShortcutEndpoint(host="127.0.0.1", port=0).bind_all is False
    assert ShortcutEndpoint(host="0.0.0.0", port=0).bind_all is True
    assert ShortcutEndpoint(host="0.0.0.0", port=0, bind_all=False).bind_all is False
    assert ShortcutEndpoint(host="127.0.0.1", port=0, bind_all=True).bind_all is True

    async def scenario() -> None:
        endpoint = ShortcutEndpoint(
            host="0.0.0.0",
            port=0,
            token_store=store,
            extensions=[ext],
        )
        await endpoint.start()
        try:
            base = f"http://127.0.0.1:{endpoint.port}"
            async with aiohttp.ClientSession() as session:
                # Only GET /health bypasses auth; allow_anonymous attribute is ignored
                async with session.get(f"{base}/health") as resp:
                    assert resp.status == 200
                async with session.post(f"{base}/health") as resp:
                    assert resp.status == 405
                async with session.head(f"{base}/health") as resp:
                    assert resp.status == 405
                async with session.get(f"{base}/public/ping") as resp:
                    assert resp.status == 503

                # Unmatched routes keep standard 404
                async with session.get(f"{base}/unknown/route") as resp:
                    assert resp.status == 404
                async with session.get(f"{base}/api/v1/unknown") as resp:
                    assert resp.status == 404

                # Non-/api/v1/ registered routes fail closed (503 with 0 tokens, 401 without Bearer)
                async with session.get(f"{base}/internal/status") as resp:
                    assert resp.status == 503

                _, secret = await store.create("iphone")
                async with session.get(f"{base}/public/ping") as resp:
                    assert resp.status == 401
                async with session.get(f"{base}/internal/status") as resp:
                    assert resp.status == 401
                async with session.get(
                    f"{base}/internal/status",
                    headers={"Authorization": f"Bearer {secret}"},
                ) as resp:
                    assert resp.status == 200
        finally:
            await endpoint.stop()

    asyncio.run(scenario())
    assert observed_bind_all == [True]


def test_duplicate_bind_failure_does_not_wipe_active_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"

    async def scenario() -> None:
        mgr1 = ShortcutJobManager(token_store=store, download_dir=dl_dir)
        ep1 = ShortcutEndpoint(
            host="127.0.0.1",
            port=0,
            token_store=store,
            extensions=[create_jobs_extension(mgr1)],
        )
        await ep1.start()
        try:
            active_file = mgr1.spool_dir / "job_live" / "item_000.mp4"
            active_file.parent.mkdir(parents=True, exist_ok=True)
            active_file.write_bytes(b"LIVE_SPOOL_CONTENT")

            mgr2 = ShortcutJobManager(token_store=store, download_dir=dl_dir)
            # Calling shutdown before startup must also be a safe no-op on spool_dir
            await mgr2.shutdown()
            assert active_file.read_bytes() == b"LIVE_SPOOL_CONTENT"

            ep2 = ShortcutEndpoint(
                host="127.0.0.1",
                port=ep1.port,
                token_store=store,
                extensions=[create_jobs_extension(mgr2)],
            )
            with pytest.raises(OSError):
                await ep2.start()

            assert mgr2._started is False
            assert active_file.read_bytes() == b"LIVE_SPOOL_CONTENT"
        finally:
            await ep1.stop()

    asyncio.run(scenario())


def test_job_handlers_return_503_before_startup_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        hdrs = {"Authorization": f"Bearer {secret}"}
        mgr = ShortcutJobManager(token_store=store, download_dir=dl_dir)

        from aiohttp.test_utils import TestClient, TestServer

        from services.shortcut_api import _DEFER_POST_BIND_KEY, create_shortcut_app

        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(mgr)])
        app[_DEFER_POST_BIND_KEY] = True
        async with TestClient(TestServer(app)) as client:
            assert mgr._started is False
            r_post = await client.post(
                "/api/v1/jobs",
                json={"url": "https://www.xiaohongshu.com/explore/startup_race"},
                headers=hdrs,
            )
            assert r_post.status == 503
            assert (await r_post.json())["error"] == "service_unavailable"

            r_get = await client.get("/api/v1/jobs/anyjob", headers=hdrs)
            assert r_get.status == 503
            assert (await r_get.json())["error"] == "service_unavailable"

            r_file = await client.get("/api/v1/jobs/anyjob/files/0", headers=hdrs)
            assert r_file.status == 503
            assert (await r_file.json())["error"] == "service_unavailable"

            await mgr.startup()
            assert mgr._started is True
            r_get_after = await client.get("/api/v1/jobs/anyjob", headers=hdrs)
            assert r_get_after.status == 404

    asyncio.run(scenario())
