from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loguru import logger as loguru_logger
from parsehub.errors import LoginRequiredError, ParseError

import services.cookie_sync as cookie_sync_module
import services.instagram_story as ig_story_module
import services.parser as parser_module
import services.platform_config as platform_config_module
import services.story_ssr as story_ssr_module
from core.config import BotSettings
from core.platform_config import PlatformsConfig, url_str
from log import formatter
from services.cookie_health import CookieHealth
from services.cookie_sync import CookieSyncEndpoint, CookieSyncService
from services.parser import ParseService
from services.platform_config import PlatformConfigService
from utils.redaction import ephemeral_redaction_secrets, redact_error, redact_secrets

IG_STORY_URL = "https://www.instagram.com/stories/alice/1234567890"
IG_STORY_URL_ALT = "https://www.instagram.com/stories/bob/9876543210"
IG_HIGHLIGHT_URL = "https://www.instagram.com/stories/highlights/17912345678901234"
FB_URL = "https://www.facebook.com/watch/?v=1"
THREADS_URL = "https://www.threads.com/@author/post/abc"

OLD_FB_COOKIE = "c_user=100000000000001; xs=old-fb-secret"
OLD_THREADS_COOKIE = "sessionid=old-threads-session; ds_user_id=1"
OLD_IG_COOKIE = "ds_user_id=1001; sessionid=1001%3AoldIgSecret%3A1"

IG_CANDIDATE_RAW = "sessionid=777888999%3AnewIgSecretToken%3A27%3AAYcSecret; ds_user_id=777888999"
IG_CANDIDATE = "ds_user_id=777888999; sessionid=777888999%3AnewIgSecretToken%3A27%3AAYcSecret"
IG_CANDIDATE_DECODED_VAL = "777888999:newIgSecretToken:27:AYcSecret"
IG_CANDIDATE_ENCODED_VAL = "777888999%3AnewIgSecretToken%3A27%3AAYcSecret"


def _auth_viewer_html(viewer_id: str = "777888999") -> str:
    return (
        '<!doctype html><html><body>'
        f'<script type="application/json">{{"viewerId":"{viewer_id}","is_logged_in":true}}</script>'
        "</body></html>"
    )


def _anon_shell_html() -> str:
    return (
        '<!doctype html><html><body>'
        '<script type="application/json">{"viewerId":null,"is_logged_in":false}</script>'
        "</body></html>"
    )


def _story_reel_html(
    *,
    story_pk: str = "1234567890",
    username: str = "alice",
    highlight_id: str | None = None,
    authenticated: bool = True,
) -> str:
    reel: dict[str, Any] = {
        "id": f"highlight:{highlight_id}" if highlight_id else "1001",
        "user": {"username": username},
        "items": [
            {
                "pk": story_pk,
                "media_type": 1,
                "image_versions2": {
                    "candidates": [
                        {
                            "url": "https://scontent.cdninstagram.com/v/t51.2885-15/story.jpg",
                            "width": 1080,
                            "height": 1920,
                        }
                    ]
                },
            }
        ],
    }
    payload: dict[str, Any] = {
        "xdt_api__v1__feed__reels_media": {"reels_media": [reel]},
        "is_logged_in": authenticated,
    }
    if authenticated:
        payload["viewerId"] = "777888999"
    else:
        payload["viewerId"] = None
    return (
        '<!doctype html><html><body>'
        f'<script type="application/json">{json.dumps(payload)}</script>'
        "</body></html>"
    )


def _make_settings(tmp_path: Path, urls: dict[str, str] | None = None) -> BotSettings:
    return BotSettings(  # type: ignore[call-arg]
        bot_token="123:placeholder",
        api_id="123",
        api_hash="abc",
        data_path=tmp_path / "data",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
        cookie_sync_test_urls=urls if urls is not None else {},
        _env_file=None,
    )


def _make_config(ig_cookies: list[str] | None = None) -> PlatformsConfig:
    platforms: dict[str, Any] = {
        "facebook": {
            "cookies": [OLD_FB_COOKIE],
            "parser_proxies": ["http://fb-proxy.example:8080"],
        },
        "threads": {
            "cookies": [OLD_THREADS_COOKIE],
            "downloader_proxies": ["http://threads-proxy.example:8080"],
        },
        "tiktok": {"cookies": ["tiktok=keepme"]},
    }
    if ig_cookies is not None:
        platforms["instagram"] = {
            "disable_parser_proxy": True,
            "parser_proxies": ["http://ig-proxy.example:8080"],
            "downloader_proxies": ["socks5://ig-dl.example:1080"],
            "cookies": ig_cookies,
        }
    return PlatformsConfig.from_data(
        {
            "default_parser_proxies": ["http://default.example:8080"],
            "default_downloader_proxies": ["socks5://default-dl.example:1080"],
            "platforms": platforms,
        }
    )


class StubConfigService:
    def __init__(self, config: PlatformsConfig, health: CookieHealth | None = None) -> None:
        self.config = config
        self.health = health
        self.edits = 0

    async def edit(self, fn: Any) -> None:
        draft = self.config.model_copy(deep=True)
        fn(draft)
        new = PlatformsConfig.from_data(draft.to_data())
        self.edits += 1
        self.config.update_from(new)
        if self.health is not None:
            self.health.prune(
                {c.get_secret_value() for p in self.config.platforms.values() for c in p.cookies or []}
            )


@contextlib.asynccontextmanager
async def _running_endpoint(service: Any) -> AsyncIterator[CookieSyncEndpoint]:
    endpoint = CookieSyncEndpoint("127.0.0.1", 0, service)
    await endpoint.start()
    try:
        yield endpoint
    finally:
        await endpoint.stop()


def _parse_response(raw: bytes) -> tuple[int, dict[str, str], dict[str, Any]]:
    head, sep, body = raw.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n"
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, value = line.split(":", 1)
        headers[name.lower()] = value.strip()
    return status, headers, json.loads(body.decode("utf-8"))


async def _post_cookie(port: int, platform: str, cookies: str) -> tuple[int, dict[str, str], dict[str, Any]]:
    body = json.dumps({"platform": platform, "cookies": cookies}).encode()
    raw = (
        f"POST /cookie-sync HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "\r\n"
    ).encode("latin-1")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw + body)
        await writer.drain()
        chunks: list[bytes] = []
        async with asyncio.timeout(3.0):
            while chunk := await reader.read(65536):
                chunks.append(chunk)
        return _parse_response(b"".join(chunks))
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def _patch_ig_transport(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    async def _wrapped_fetch(*args: Any, **kwargs: Any) -> Any:
        kwargs["transport"] = transport
        kwargs["proxy"] = None
        return await story_ssr_module.fetch_ssr_html(*args, **kwargs)

    monkeypatch.setattr(ig_story_module, "fetch_ssr_html", _wrapped_fetch)


@pytest.mark.parametrize(
    "cookies",
    [
        "",
        "ds_user_id=777888999",
        "sessionid=",
        "sessionid=   ; ds_user_id=777888999",
        "sessionid",
        "sessionid=abc; sessionid=def",
        '{"sessionid":"abc"}',
    ],
)
def test_instagram_missing_or_malformed_sessionid_rejected_400(tmp_path: Path, cookies: str) -> None:
    async def scenario() -> None:
        config = _make_config([OLD_IG_COOKIE])
        cfg_svc = StubConfigService(config)
        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=CookieHealth(),
            settings=_make_settings(tmp_path, {"instagram": IG_STORY_URL}),
            config=config,
        )
        async with _running_endpoint(service) as endpoint:
            status, headers, payload = await _post_cookie(endpoint.port, "instagram", cookies)
        assert status == 400
        assert payload["ok"] is False
        assert payload["error"] in ("invalid_cookie", "missing_session_cookie")
        assert headers["content-type"] == "application/json"
        assert cfg_svc.edits == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://www.instagram.com/p/C123456/",
        "https://www.instagram.com/reel/C123456/",
        "https://www.instagram.com/alice/",
        "https://www.instagram.com/accounts/edit/",
        "https://www.instagram.com/accounts/login/",
        "https://example.com/stories/alice/1234567890",
    ],
)
def test_instagram_non_story_configured_url_rejected_as_misconfigured_503(
    tmp_path: Path, bad_url: str
) -> None:
    async def scenario() -> None:
        config = _make_config([OLD_IG_COOKIE])
        cfg_svc = StubConfigService(config)
        settings = SimpleNamespace(cookie_sync_test_urls={"instagram": bad_url})
        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=CookieHealth(),
            settings=settings,  # type: ignore[arg-type]
            config=config,
        )
        assert not CookieSyncService._is_platform_url(ParseService(), bad_url, "instagram")
        result = await service.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 503
        assert result.error == "validation_not_configured"
        assert cfg_svc.edits == 0

    asyncio.run(scenario())


def test_instagram_zero_config_cold_start_probe_succeeds_and_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            assert "sessionid=777888999%3AnewIgSecretToken%3A27%3AAYcSecret" in request.headers.get("cookie", "")
            return httpx.Response(200, text=_auth_viewer_html())

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler))
        config = _make_config(ig_cookies=None)
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        health = CookieHealth()
        cfg_svc = StubConfigService(config, health)
        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=health,
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        async with _running_endpoint(service) as endpoint:
            status, _, payload = await _post_cookie(endpoint.port, "instagram", IG_CANDIDATE_RAW)
        assert status == 200
        assert payload == {"ok": True, "platform": "instagram", "changed": True}
        assert seen_urls == ["https://www.instagram.com/accounts/edit/"]
        assert cfg_svc.edits == 1
        assert [c.get_secret_value() for c in config.platforms["instagram"].cookies or []] == [IG_CANDIDATE]
        stat = health.get(IG_CANDIDATE)
        assert stat is not None and stat.fail_streak == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx.Response(302, headers={"location": "https://www.instagram.com/accounts/login/?next=/accounts/edit/"}),
        lambda: httpx.Response(302, headers={"location": "https://www.instagram.com/"}),
        lambda: httpx.Response(302, headers={"location": "https://www.instagram.com/challenge/123/"}),
        lambda: httpx.Response(302, headers={"location": "https://www.instagram.com/checkpoint/123/"}),
        lambda: httpx.Response(200, text=_anon_shell_html()),
        lambda: httpx.Response(200, text="<html><body>empty shell without viewer</body></html>"),
    ],
)
def test_instagram_zero_config_cold_start_probe_rejects_unauthenticated_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response_factory: Any
) -> None:
    async def scenario() -> None:
        _patch_ig_transport(monkeypatch, httpx.MockTransport(lambda req: response_factory()))
        config = _make_config([OLD_IG_COOKIE])
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        cfg_svc = StubConfigService(config)
        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=CookieHealth(),
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        result = await service.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 422
        assert result.error == "validation_rejected"
        assert cfg_svc.edits == 0
        assert [c.get_secret_value() for c in config.platforms["instagram"].cookies or []] == [OLD_IG_COOKIE]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "transport_handler",
    [
        lambda req: httpx.Response(407, text="Proxy auth required"),
        lambda req: httpx.Response(429, text="Rate limited"),
        lambda req: httpx.Response(503, text="Upstream unavailable"),
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("connection refused", request=req)),
    ],
)
def test_instagram_zero_config_cold_start_probe_transient_errors_return_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport_handler: Any
) -> None:
    async def scenario() -> None:
        _patch_ig_transport(monkeypatch, httpx.MockTransport(transport_handler))
        config = _make_config([OLD_IG_COOKIE])
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        cfg_svc = StubConfigService(config)
        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=CookieHealth(),
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        result = await service.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 503
        assert result.error == "validation_unavailable"
        assert cfg_svc.edits == 0

    asyncio.run(scenario())


def test_cross_seam_empty_pool_parse_seeds_last_failed_url_and_sync_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(200, text=_story_reel_html(authenticated=True))

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler))
        config = _make_config(ig_cookies=[])
        health = CookieHealth()
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        monkeypatch.setattr(parser_module, "cookie_health", health)

        parse_svc = ParseService()
        with pytest.raises(LoginRequiredError):
            await parse_svc.parse(f"{IG_STORY_URL}/?igsh=abc123")
        assert health.last_failed_url("instagram") == IG_STORY_URL
        assert seen_urls == []

        cfg_svc = StubConfigService(config, health)
        sync_svc = CookieSyncService(
            parse_service=parse_svc,
            config_service=cfg_svc,
            health=health,
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        result = await sync_svc.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert seen_urls == [IG_STORY_URL]
        assert health.last_failed_url("instagram") is None
        assert [c.get_secret_value() for c in config.platforms["instagram"].cookies or []] == [IG_CANDIDATE]

    asyncio.run(scenario())


def test_cross_seam_expired_24h_story_last_failed_url_accepts_valid_session_and_clears_stale_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            requested.append(url)
            if url == IG_STORY_URL:
                return httpx.Response(
                    302,
                    headers={"location": "https://www.instagram.com/accounts/login/?next=/stories/alice/1234567890"},
                )
            if url == "https://www.instagram.com/stories/alice/":
                return httpx.Response(200, text=_auth_viewer_html())
            raise AssertionError(f"Unexpected URL: {url}")

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler))
        config = _make_config([OLD_IG_COOKIE])
        health = CookieHealth()
        health.record_failure("instagram", OLD_IG_COOKIE, LoginRequiredError("expired"), IG_STORY_URL, alert=False)
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        cfg_svc = StubConfigService(config, health)
        sync_svc = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=health,
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        result = await sync_svc.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 200 and result.changed is True
        assert requested == [IG_STORY_URL, "https://www.instagram.com/stories/alice/"]
        assert health.last_failed_url("instagram") is None
        assert [c.get_secret_value() for c in config.platforms["instagram"].cookies or []] == [IG_CANDIDATE]

    asyncio.run(scenario())


def test_cross_seam_highlight_anonymous_shell_rejected_422_in_test_cookie_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        anon_highlight_html = _story_reel_html(
            story_pk="555555",
            highlight_id="17912345678901234",
            authenticated=False,
        )
        _patch_ig_transport(monkeypatch, httpx.MockTransport(lambda req: httpx.Response(200, text=anon_highlight_html)))
        config = _make_config([OLD_IG_COOKIE])
        health = CookieHealth()
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        parse_svc = ParseService()

        with pytest.raises(LoginRequiredError):
            await parse_svc.test_cookie(IG_HIGHLIGHT_URL, IG_CANDIDATE, record_health=False)

        cfg_svc = StubConfigService(config, health)
        sync_svc = CookieSyncService(
            parse_service=parse_svc,
            config_service=cfg_svc,
            health=health,
            settings=_make_settings(tmp_path, {"instagram": IG_HIGHLIGHT_URL}),
            config=config,
        )
        result = await sync_svc.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert result.status == 422
        assert result.error == "validation_rejected"
        assert cfg_svc.edits == 0
        assert [c.get_secret_value() for c in config.platforms["instagram"].cookies or []] == [OLD_IG_COOKIE]

    asyncio.run(scenario())


def test_instagram_422_retries_once_on_configured_fallback_and_503_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        seen_422: list[str] = []

        def handler_422(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen_422.append(url)
            if url == IG_STORY_URL:
                return httpx.Response(302, headers={"location": "https://www.instagram.com/challenge/1/"})
            if url == IG_STORY_URL_ALT:
                return httpx.Response(200, text=_story_reel_html(story_pk="9876543210", username="bob"))
            raise AssertionError(f"Unexpected URL: {url}")

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler_422))
        config = _make_config([OLD_IG_COOKIE])
        health = CookieHealth()
        health.record_failure("instagram", OLD_IG_COOKIE, ParseError("seed"), IG_STORY_URL, alert=False)
        monkeypatch.setattr(parser_module, "pl_cfg", config)
        cfg_svc = StubConfigService(config, health)
        sync_svc = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc,
            health=health,
            settings=_make_settings(tmp_path, {"instagram": IG_STORY_URL_ALT}),
            config=config,
        )
        res = await sync_svc.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert res.status == 200 and res.changed is True
        assert seen_422 == [IG_STORY_URL, IG_STORY_URL_ALT]

        seen_503: list[str] = []

        def handler_503(request: httpx.Request) -> httpx.Response:
            seen_503.append(str(request.url))
            return httpx.Response(503, text="Service Unavailable")

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler_503))
        health2 = CookieHealth()
        health2.record_failure("instagram", OLD_IG_COOKIE, ParseError("seed"), IG_STORY_URL, alert=False)
        config2 = _make_config([OLD_IG_COOKIE])
        monkeypatch.setattr(parser_module, "pl_cfg", config2)
        cfg_svc2 = StubConfigService(config2, health2)
        sync_svc2 = CookieSyncService(
            parse_service=ParseService(),
            config_service=cfg_svc2,
            health=health2,
            settings=_make_settings(tmp_path, {"instagram": IG_STORY_URL_ALT}),
            config=config2,
        )
        res503 = await sync_svc2.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert res503.status == 503
        assert seen_503 == [IG_STORY_URL]
        assert cfg_svc2.edits == 0

    asyncio.run(scenario())


def test_instagram_atomic_replacement_preserves_other_platforms_proxies_access_and_noop_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        seed_yaml = (
            "default_parser_proxies:\n"
            "- http://default.example:8080\n"
            "platforms:\n"
            "  facebook:\n"
            "    cookies:\n"
            f"    - '{OLD_FB_COOKIE}'\n"
            "    parser_proxies:\n"
            "    - http://fb-proxy.example:8080\n"
            "  threads:\n"
            "    cookies:\n"
            f"    - '{OLD_THREADS_COOKIE}'\n"
            "    downloader_proxies:\n"
            "    - http://threads-proxy.example:8080\n"
            "  instagram:\n"
            "    disable_parser_proxy: true\n"
            "    parser_proxies:\n"
            "    - http://ig-proxy.example:8080\n"
            "    downloader_proxies:\n"
            "    - socks5://ig-dl.example:1080\n"
            "    cookies:\n"
            f"    - '{OLD_IG_COOKIE}'\n"
        )
        pl_file = tmp_path / "platform_config.yaml"
        pl_file.write_text(seed_yaml, encoding="utf-8")
        access_file = tmp_path / "access.yaml"
        access_file.write_text("allowed_user_ids:\n- 10\n", encoding="utf-8")
        access_before = access_file.read_bytes()

        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, text=_auth_viewer_html())

        _patch_ig_transport(monkeypatch, httpx.MockTransport(handler))
        config = PlatformsConfig.parse_text(seed_yaml)
        health = CookieHealth()
        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)
        monkeypatch.setattr(parser_module, "pl_cfg", config)

        service = CookieSyncService(
            parse_service=ParseService(),
            config_service=PlatformConfigService(),
            health=health,
            settings=_make_settings(tmp_path, {}),
            config=config,
        )
        res = await service.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert res.status == 200 and res.changed is True
        assert calls == 1

        saved = PlatformsConfig.parse_text(pl_file.read_text(encoding="utf-8"))
        ig = saved.platforms["instagram"]
        assert [c.get_secret_value() for c in ig.cookies or []] == [IG_CANDIDATE]
        assert ig.disable_parser_proxy is True
        assert [url_str(u) for u in ig.parser_proxies or []] == ["http://ig-proxy.example:8080"]
        assert [url_str(u) for u in ig.downloader_proxies or []] == ["socks5://ig-dl.example:1080"]
        assert [c.get_secret_value() for c in saved.platforms["facebook"].cookies or []] == [OLD_FB_COOKIE]
        assert [c.get_secret_value() for c in saved.platforms["threads"].cookies or []] == [OLD_THREADS_COOKIE]
        assert access_file.read_bytes() == access_before

        written = pl_file.read_text(encoding="utf-8")
        noop = await service.handle_payload({"platform": "instagram", "cookies": IG_CANDIDATE_RAW})
        assert noop.status == 200 and noop.changed is False
        assert calls == 1
        assert pl_file.read_text(encoding="utf-8") == written

    asyncio.run(scenario())


def test_ephemeral_candidate_cookie_redaction_scrubs_encoded_and_decoded_forms_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        leaked_logs: list[str] = []
        sink_id = loguru_logger.add(
            lambda msg: leaked_logs.append(str(msg)),
            level="DEBUG",
            format=formatter,
        )

        class LeakyParseService:
            def classify(self, text: str) -> Any:
                return ParseService().classify(text)

            async def test_cookie(self, url: str, cookie: str, *, record_health: bool = True) -> None:
                loguru_logger.warning(
                    f"probe debug raw={IG_CANDIDATE_ENCODED_VAL} decoded={IG_CANDIDATE_DECODED_VAL}"
                )
                err = LoginRequiredError(
                    f"rejected raw={IG_CANDIDATE_ENCODED_VAL} decoded={IG_CANDIDATE_DECODED_VAL}"
                )
                assert IG_CANDIDATE_ENCODED_VAL not in redact_error(err)
                assert IG_CANDIDATE_DECODED_VAL not in redact_error(err)
                raise err

        config = _make_config([OLD_IG_COOKIE])
        service = CookieSyncService(
            parse_service=LeakyParseService(),
            config_service=StubConfigService(config),
            health=CookieHealth(),
            settings=_make_settings(tmp_path, {"instagram": IG_STORY_URL}),
            config=config,
        )
        try:
            async with _running_endpoint(service) as endpoint:
                status, _, payload = await _post_cookie(endpoint.port, "instagram", IG_CANDIDATE_RAW)
        finally:
            loguru_logger.remove(sink_id)

        assert status == 422
        body_json = json.dumps(payload)
        assert IG_CANDIDATE_ENCODED_VAL not in body_json
        assert IG_CANDIDATE_DECODED_VAL not in body_json
        assert "newIgSecretToken" not in body_json

        combined_logs = "\n".join(leaked_logs)
        assert "probe debug" in combined_logs
        assert IG_CANDIDATE_ENCODED_VAL not in combined_logs
        assert IG_CANDIDATE_DECODED_VAL not in combined_logs
        assert "newIgSecretToken" not in combined_logs

        # After sync() exits, the ephemeral secret must be unregistered cleanly.
        assert IG_CANDIDATE_ENCODED_VAL in redact_secrets(f"after={IG_CANDIDATE_ENCODED_VAL}")

    asyncio.run(scenario())


def test_ephemeral_redaction_secrets_refcounts_overlapping_scopes_and_both_colon_forms() -> None:
    raw_colon_cookie = "sessionid=555666777:colonSecretVal:27:AA; ds_user_id=555666777"
    encoded_val = "555666777%3AcolonSecretVal%3A27%3AAA"
    decoded_val = "555666777:colonSecretVal:27:AA"

    with ephemeral_redaction_secrets(raw_colon_cookie):
        with ephemeral_redaction_secrets(raw_colon_cookie):
            out = redact_secrets(f"a={decoded_val} b={encoded_val}")
            assert decoded_val not in out
            assert encoded_val not in out
        # Still registered by outer scope
        out2 = redact_secrets(f"a={decoded_val} b={encoded_val}")
        assert decoded_val not in out2
        assert encoded_val not in out2
    # Fully unregistered after both scopes exit
    out3 = redact_secrets(f"a={decoded_val} b={encoded_val}")
    assert decoded_val in out3
    assert encoded_val in out3


def test_cookie_health_clear_failed_url() -> None:
    health = CookieHealth()
    health.record_failed_url("instagram", IG_STORY_URL)
    assert health.last_failed_url("instagram") == IG_STORY_URL
    health.clear_failed_url("instagram")
    assert health.last_failed_url("instagram") is None
