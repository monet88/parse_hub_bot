import asyncio
from pathlib import Path

import aiohttp
import pytest

from core.shortcut_tokens import ShortcutTokenStore
from services.shortcut_api import (
    AUTHENTICATED_TOKEN_ID_KEY,
    ShortcutEndpoint,
    ShortcutExtension,
)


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
