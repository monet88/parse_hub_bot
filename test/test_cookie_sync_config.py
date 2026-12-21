from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from core.config import BotSettings

COOKIE_ENV = (
    "COOKIE_SYNC_TEST_URLS",
)
LEGACY_COOKIE_ENV = (
    "COOKIE_SYNC_TOKEN",
    "COOKIE_SYNC_PORT",
    "COOKIE_SYNC_HOST",
)


@pytest.fixture(autouse=True)
def _clear_cookie_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*COOKIE_ENV, *LEGACY_COOKIE_ENV):
        monkeypatch.delenv(name, raising=False)


def _make_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: Any) -> BotSettings:
    kwargs: dict[str, Any] = {
        "bot_token": "123:placeholder",
        "api_id": "123",
        "api_hash": "abc",
        "data_path": tmp_path / "data",
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
        "_env_file": None,
    }
    kwargs.update(extra)
    return BotSettings(**kwargs)


def test_only_test_urls_cookie_sync_setting_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert {name for name in BotSettings.model_fields if name.startswith("cookie_sync_")} == {
        "cookie_sync_test_urls",
    }
    for name in LEGACY_COOKIE_ENV:
        monkeypatch.setenv(name, "legacy-value")
    settings = _make_settings(monkeypatch, tmp_path)
    assert not hasattr(settings, "cookie_sync_token")
    assert not hasattr(settings, "cookie_sync_port")
    assert not hasattr(settings, "cookie_sync_host")


def test_test_urls_default_blank_and_json_object(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _make_settings(monkeypatch, tmp_path).cookie_sync_test_urls == {}
    for blank in ("", "   "):
        monkeypatch.setenv("COOKIE_SYNC_TEST_URLS", blank)
        assert _make_settings(monkeypatch, tmp_path).cookie_sync_test_urls == {}
    urls = {
        "facebook": "https://www.facebook.com/watch/?v=1",
        "threads": "https://www.threads.com/@author/post/abc",
    }
    monkeypatch.setenv("COOKIE_SYNC_TEST_URLS", __import__("json").dumps(urls))
    assert _make_settings(monkeypatch, tmp_path).cookie_sync_test_urls == urls


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        '"facebook"',
        "123",
        "not-json",
        '{"facebook": 123}',
        '{"facebook": ["https://www.facebook.com/watch/?v=1"]}',
        '{"facebook": null}',
        '{"instagram": "https://www.instagram.com/p/abc/"}',
    ],
)
def test_test_urls_rejects_non_object_or_non_string_urls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    monkeypatch.setenv("COOKIE_SYNC_TEST_URLS", raw)
    with pytest.raises(ValidationError):
        _make_settings(monkeypatch, tmp_path)


def test_all_blank_optional_cookie_sync_env_lines_construct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in COOKIE_ENV:
        monkeypatch.setenv(name, "")
    settings = _make_settings(monkeypatch, tmp_path)
    assert settings.cookie_sync_test_urls == {}


def test_legacy_dotenv_values_are_ignored_and_only_test_urls_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "COOKIE_SYNC_TOKEN=host-secret-token\n"
        "COOKIE_SYNC_PORT=9999\n"
        "COOKIE_SYNC_HOST=0.0.0.0\n"
        'COOKIE_SYNC_TEST_URLS={"threads": "https://www.threads.com/@author/post/abc"}\n',
        encoding="utf-8",
    )
    settings = BotSettings()  # type: ignore[call-arg]
    assert settings.cookie_sync_test_urls == {
        "threads": "https://www.threads.com/@author/post/abc"
    }
    assert not hasattr(settings, "cookie_sync_token")
    assert not hasattr(settings, "cookie_sync_port")
    assert not hasattr(settings, "cookie_sync_host")
