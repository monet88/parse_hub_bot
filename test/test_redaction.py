import asyncio
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger as loguru_logger
from parsehub.errors import ParseHubError
from parsehub.types import LoginRequiredError, Platform
from parsehub.utils.helpers import SecretCookie

from core import pl_cfg
from core.platform_config import MaskedSecretStr
from core.platform_config import Platform as PlatformConfig
from log import formatter
from services.cookie_health import CookieHealth
from services.parser import ParseService
from utils.redaction import redact_error, redact_secrets


def test_redact_strips_cookie_lines_and_proxy_credentials() -> None:
    text = (
        "解析失败\n\n"
        "使用的 Cookie: c_user=12***bc; xs=ab***yz\n"
        "使用的 Cookie: c_user=12345; xs=abcde\n"
        "proxy=http://alice:supersecret@proxy.example:8080 "
        "and socks5://bob:hunter2@1.2.3.4:1080 "
        "token_only=http://tokenonly@proxy2.example:8080"
    )
    out = redact_secrets(text)
    assert "使用的 Cookie" not in out
    assert "supersecret" not in out
    assert "hunter2" not in out
    assert "tokenonly" not in out
    assert "http://[REDACTED]@proxy.example:8080" in out
    assert "socks5://[REDACTED]@1.2.3.4:1080" in out
    assert "http://[REDACTED]@proxy2.example:8080" in out


def test_redact_configured_cookie_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = "c_user=987654321; xs=abcdef0123456789"
    monkeypatch.setitem(pl_cfg.platforms, "tiktok", PlatformConfig(cookies=[MaskedSecretStr(cookie)]))
    out = redact_secrets(f"whole={cookie} value=abcdef0123456789 pair=c_user=987654321 raw=987654321")
    assert cookie not in out
    assert "abcdef0123456789" not in out
    assert "987654321" not in out
    assert "[REDACTED]" in out


def test_cookie_health_sanitizes_last_error() -> None:
    health = CookieHealth()
    cookie = "c_user=123456; xs=topsecretvalue"
    error = LoginRequiredError("login wall", cookie=SecretCookie(cookie))
    health.record_failure("facebook", cookie, error, "https://www.facebook.com/watch/?v=1", alert=False)
    stat = health.get(cookie)
    assert stat is not None
    assert stat.fail_streak == 1
    assert stat.last_error is not None
    assert "topsecretvalue" not in stat.last_error
    assert "使用的 Cookie" not in stat.last_error


def test_parse_records_cookie_failure_for_login_required_and_redacts_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookie = "c_user=123456; xs=topsecretvalue"
    proxy = "http://alice:proxypass@proxy.example:8080"

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.TIKTOK

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> None:
            raise LoginRequiredError("login wall", cookie=SecretCookie(cookie))

    class FakeConfig:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr(cookie)

        def roll_parser_proxy(self, platform_id: str) -> str:
            return proxy

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    monkeypatch.setattr("services.parser.pl_cfg", FakeConfig())

    records: list = []
    sink_id = loguru_logger.add(records.append, level="DEBUG")
    try:
        with pytest.raises(LoginRequiredError):
            asyncio.run(svc.parse("https://www.tiktok.com/@u/video/1"))
    finally:
        loguru_logger.remove(sink_id)

    stat = health.get(cookie)
    assert stat is not None
    assert stat.fail_streak == 1
    messages = "\n".join(record.record["message"] for record in records)
    assert "topsecretvalue" not in messages
    assert "proxypass" not in messages
    assert "http://[REDACTED]@proxy.example:8080" in messages
    assert "使用的 Cookie" not in messages


def test_redact_error_falls_back_to_type_name() -> None:
    assert redact_error(ValueError()) == "ValueError"


def test_redact_cookie_in_json_format() -> None:
    cookie = '{"c_user":"55555","xs":"zzzzzzzzzz"}'
    out = redact_secrets(f"leak {cookie} and zzzzzzzzzz", [cookie])
    assert "zzzzzzzzzz" not in out
    assert "55555" not in out


def test_log_formatter_redacts_message_and_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = "c_user=123456; xs=topsecretvalue"
    monkeypatch.setitem(pl_cfg.platforms, "tiktok", PlatformConfig(cookies=[MaskedSecretStr(cookie)]))
    error = ParseHubError("http://tokenonly@proxy.example:8080", cookie=SecretCookie(cookie))
    try:
        raise error
    except ParseHubError:
        exc_info = sys.exc_info()
    record: dict[str, object] = {"extra": {}, "message": f"failed {cookie}", "exception": exc_info}
    formatter(record)
    rendered = str(record["message"])
    assert record["exception"] is None
    assert "topsecretvalue" not in rendered
    assert "使用的 Cookie" not in rendered
    assert "tokenonly" not in rendered
    assert "http://[REDACTED]@proxy.example:8080" in rendered


class FakeSvc:
    def __init__(self, error: ParseHubError) -> None:
        self.error = error

    def looks_like_facebook(self, text: str | None) -> bool:
        return False

    async def get_raw_url(self, text: str) -> str:
        raise self.error


class FakeLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, msg: str) -> None:
        pass

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.messages.append(msg)


def test_inline_parse_catches_parsehub_error_without_leaking(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.inline import call_inline_parse

    cookie = "c_user=123456; xs=topsecretvalue"
    error = ParseHubError("http://tokenonly@proxy.example:8080", cookie=SecretCookie(cookie))
    fake_logger = FakeLogger()
    answers: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def answer(*args: object, **kwargs: object) -> None:
        answers.append((args, kwargs))

    inline_query = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        query="https://www.tiktok.com/@u/video/1",
        answer=answer,
    )
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.inline.ParseService", lambda: FakeSvc(error))
    monkeypatch.setattr("plugins.parse.inline.logger", fake_logger)
    asyncio.run(call_inline_parse(None, inline_query))  # type: ignore[arg-type]
    assert answers == []
    logged = "\n".join(fake_logger.messages)
    assert "topsecretvalue" not in logged
    assert "使用的 Cookie" not in logged
    assert "tokenonly" not in logged


def test_inline_download_catches_parsehub_error_without_leaking(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.inline import inline_result_download
    from repo.settings import SettingsConfig

    cookie = "c_user=123456; xs=topsecretvalue"
    error = ParseHubError("http://tokenonly@proxy.example:8080", cookie=SecretCookie(cookie))
    fake_logger = FakeLogger()

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    class FakeUserService:
        def __init__(self, session: object) -> None:
            pass

        async def get_lang(self, user_id: int) -> str:
            return "zh-hans"

    class FakeSettingsService:
        def __init__(self, session: object) -> None:
            pass

        async def get_config_by_user(self, user_id: int) -> SettingsConfig:
            return SettingsConfig()

    chosen_result = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        result_id="download_0",
        inline_message_id="inline-message",
        query="https://www.tiktok.com/@u/video/1",
    )
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.inline.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.inline.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.inline.SettingsService", FakeSettingsService)
    monkeypatch.setattr("plugins.parse.inline.ParseService", lambda: FakeSvc(error))
    monkeypatch.setattr("plugins.parse.inline.logger", fake_logger)
    asyncio.run(inline_result_download(None, chosen_result))  # type: ignore[arg-type]
    logged = "\n".join(fake_logger.messages)
    assert "topsecretvalue" not in logged
    assert "使用的 Cookie" not in logged
    assert "tokenonly" not in logged


def test_redact_proxy_password_with_at_sign_preserves_handle_urls() -> None:
    text = "proxy=http://alice:p@ssword@proxy.example:8080/path url=https://www.tiktok.com/@user/video/123"
    out = redact_secrets(text)
    assert "p@ssword" not in out
    assert "ssword" not in out
    assert "http://[REDACTED]@proxy.example:8080/path" in out
    assert "https://www.tiktok.com/@user/video/123" in out


def test_redact_error_extracts_unconfigured_cookie_and_fallback_attempts() -> None:
    from parsehub.errors import FallbackError
    from parsehub.types import FallbackAttempt

    err1 = LoginRequiredError("bad uncfgsecret999", cookie=SecretCookie("c_user=77777; xs=uncfgsecret999"))
    err2 = ParseHubError("secondary failure")
    fb = FallbackError([FallbackAttempt("layer1", err1), FallbackAttempt("layer2", err2)])
    out = redact_error(fb)
    assert "uncfgsecret999" not in out
    assert "77777" not in out
    assert "使用的 Cookie" not in out
    assert "secondary failure" in out


@pytest.mark.parametrize(
    "bad_yaml",
    [
        'platforms:\n  facebook:\n    cookies:\n      - \'{"c_user":"55555","xs":"jsonyamlsecret"}\'\n    bad: [\n',
        'platforms:\n  facebook:\n    cookies: ["c_user=55555; xs=inlineyamlsecret"]\n    bad: [\n',
        'platforms:\n  facebook:\n    cookies: ["c_user=55555; xs=firstsecret", "c_user=66666; xs=unclosedsecret\n',
        'platforms:\n  facebook:\n    cookies: "c_user=55555; xs=scalaryamlsecret\n',
    ],
)
def test_malformed_platform_config_yaml_redacts_all_cookie_forms(bad_yaml: str) -> None:
    from core.platform_config import PlatformConfigError, PlatformsConfig

    with pytest.raises(PlatformConfigError) as exc_info:
        PlatformsConfig.parse_text(bad_yaml)
    msg = str(exc_info.value)
    assert "jsonyamlsecret" not in msg
    assert "inlineyamlsecret" not in msg
    assert "firstsecret" not in msg
    assert "unclosedsecret" not in msg
    assert "scalaryamlsecret" not in msg
    assert "55555" not in msg
    assert "66666" not in msg


def test_parse_fallback_warning_keeps_subsequent_attempt_after_cookie_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from parsehub.types import FallbackAttempt

    cookie = "c_user=123456; xs=topsecretvalue"
    attempt1 = FallbackAttempt("layer1", LoginRequiredError("first fail", cookie=SecretCookie(cookie)))
    attempt2 = FallbackAttempt("layer2", ParseHubError("second fail detail"))

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.TIKTOK

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> SimpleNamespace:
            return SimpleNamespace(fallback_errors=[attempt1, attempt2])

    class FakeConfig:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr(cookie)

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    health = CookieHealth()
    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.cookie_health", health)
    monkeypatch.setattr("services.parser.pl_cfg", FakeConfig())

    records: list[Any] = []
    sink_id = loguru_logger.add(records.append, level="WARNING")
    try:
        asyncio.run(svc.parse("https://www.tiktok.com/@u/video/1"))
    finally:
        loguru_logger.remove(sink_id)

    messages = "\n".join(record.record["message"] for record in records)
    assert "topsecretvalue" not in messages
    assert "使用的 Cookie" not in messages
    assert "first fail" in messages
    assert "second fail detail" in messages


def test_redact_secrets_does_not_import_shortcut_tokens_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "core.shortcut_tokens", raising=False)
    assert redact_secrets("plain log line") == "plain log line"
    assert "core.shortcut_tokens" not in sys.modules


def test_redact_secrets_scrubs_bot_token_and_api_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    import core

    monkeypatch.setattr(
        core,
        "bs",
        SimpleNamespace(
            bot_token="987654:SECRET_BOT_TOKEN_XYZ",
            api_hash="abcdef0123456789abcdef0123456789",
            shortcut_api_tokens={},
        ),
    )
    out = redact_secrets(
        "url=https://api.telegram.org/bot987654:SECRET_BOT_TOKEN_XYZ/getMe "
        "hash=abcdef0123456789abcdef0123456789"
    )
    assert "987654:SECRET_BOT_TOKEN_XYZ" not in out
    assert "abcdef0123456789abcdef0123456789" not in out
    assert out.count("[REDACTED]") == 2


def test_redaction_module_has_no_core_imports_and_secret_models_hide_input() -> None:
    import ast
    from pathlib import Path

    from core.config import BotSettings
    from core.platform_config import Platform, PlatformsConfig
    from core.shortcut_tokens import ShortcutTokensConfig

    redaction_path = Path(__file__).resolve().parents[1] / "utils" / "redaction.py"
    tree = ast.parse(redaction_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "core" and not alias.name.startswith("core.")
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module != "core" and not node.module.startswith("core.")

    for model in (BotSettings, Platform, PlatformsConfig, ShortcutTokensConfig):
        assert model.model_config.get("hide_input_in_errors") is True


def test_short_cookie_value_encoded_does_not_corrupt_unrelated_urls() -> None:
    # A 3-char cookie value like "1:2" encodes to 5-char "1%3A2" and must not scrub unrelated URLs.
    out = redact_secrets("next=https://example.com/?t=1%3A2", extra_secrets=["wd=1:2"])
    assert "1%3A2" in out


def test_enqueued_loguru_sink_redacts_ephemeral_secret_synchronously() -> None:
    import loguru

    from log import formatter
    from utils.redaction import ephemeral_redaction_secrets

    captured: list[str] = []
    sink_id = loguru.logger.add(captured.append, format=formatter, enqueue=True)
    secret = "ig_ephemeral_998877%3Atoken"
    try:
        with ephemeral_redaction_secrets(f"sessionid={secret}"):
            loguru.logger.warning(f"validation error for {secret} and ig_ephemeral_998877:token")
        loguru.logger.complete()
    finally:
        loguru.logger.remove(sink_id)

    joined = "\n".join(captured)
    assert "ig_ephemeral_998877" not in joined
    assert "[REDACTED]" in joined
