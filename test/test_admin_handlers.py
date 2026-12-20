import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from parsehub import Platform
from parsehub.errors import ParseHubError
from parsehub.utils.helpers import SecretCookie
from pydantic import SecretStr

from plugins.admin import handlers as admin


@pytest.mark.parametrize(
    "raw",
    [
        "fb.watch/abc/",
        "@Bot www.facebook.com/reel/12345 xem ngay!",
        "@Bot www.facebook.com/share/r/abc/",
    ],
)
def test_parse_test_url_accepts_raw_facebook_forms(raw: str) -> None:
    assert admin._parse_test_url(lambda s: s, "facebook", raw) == raw.strip()  # type: ignore[arg-type]


def test_retry_facebook_records_cookie_health_success(monkeypatch: pytest.MonkeyPatch) -> None:
    replies: list[str] = []
    answers: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def answer(*args: Any, **kwargs: Any) -> None:
        answers.append((args, kwargs))

    async def reply(text: str, **kwargs: Any) -> None:
        replies.append(text)

    cq = SimpleNamespace(message=SimpleNamespace(reply=reply), answer=answer)
    recorded: list[str] = []

    class FakeHealth:
        def last_failed_url(self, pid: str) -> str:
            return "https://www.facebook.com/watch/?v=1"

        def record_success(self, cookie: str) -> None:
            recorded.append(cookie)

    class FakeParseService:
        async def parse(self, url: str) -> object:
            return SimpleNamespace(platform=Platform.FACEBOOK, selected_cookie=SecretStr("c_user=1; xs=secret"))

    monkeypatch.setattr(admin, "cookie_health", FakeHealth())
    monkeypatch.setattr(admin, "ParseService", FakeParseService)
    asyncio.run(admin._retry(cq, lambda s: s, "facebook"))  # type: ignore[arg-type]
    assert recorded == ["c_user=1; xs=secret"]
    assert replies == ["✅ 重试成功"]
    assert len(answers) == 1


def test_retry_failure_redacts_cookie_and_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    replies: list[str] = []

    async def answer(*args: Any, **kwargs: Any) -> None:
        pass

    async def reply(text: str, **kwargs: Any) -> None:
        replies.append(text)

    cq = SimpleNamespace(message=SimpleNamespace(reply=reply), answer=answer)

    class FakeHealth:
        def last_failed_url(self, pid: str) -> str:
            return "https://www.facebook.com/watch/?v=1"

    class FakeParseService:
        async def parse(self, url: str) -> object:
            raise ParseHubError(
                "http://alice:supersecret@proxy.example:8080",
                cookie=SecretCookie("c_user=1; xs=topsecret"),
            )

    monkeypatch.setattr(admin, "cookie_health", FakeHealth())
    monkeypatch.setattr(admin, "ParseService", FakeParseService)
    asyncio.run(admin._retry(cq, lambda s: s, "facebook"))  # type: ignore[arg-type]
    text = replies[0]
    assert "supersecret" not in text
    assert "topsecret" not in text
    assert "使用的 Cookie" not in text
    assert "http://[REDACTED]@proxy.example:8080" in text
    assert "重试仍然失败" in text


def test_answer_proxy_test_redacts_proxy_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[tuple[str, dict[str, Any]]] = []

    async def answer(text: str, **kwargs: Any) -> None:
        answers.append((text, kwargs))

    cq = SimpleNamespace(answer=answer)

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def get(self, url: str) -> None:
            raise RuntimeError("failed http://alice:supersecret@proxy.example:8080")

    monkeypatch.setattr(admin, "get_proxies", lambda *args: ["http://proxy.example:8080"])
    monkeypatch.setattr(admin, "url_str", lambda url: url)
    monkeypatch.setattr(admin.httpx, "AsyncClient", FakeClient)
    asyncio.run(admin._answer_proxy_test(cq, lambda s: s, "facebook", "parser", 0))  # type: ignore[arg-type]
    assert answers
    text, kwargs = answers[0]
    assert "supersecret" not in text
    assert "http://[REDACTED]@proxy.example:8080" in text
    assert kwargs.get("show_alert") is True
