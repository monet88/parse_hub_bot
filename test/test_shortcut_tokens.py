import asyncio
import errno
import os
from pathlib import Path
from typing import Any

import pytest

from core.config import BotSettings
from core.shortcut_tokens import (
    MIN_TOKEN_LENGTH,
    ShortcutTokenDuplicateError,
    ShortcutTokenError,
    ShortcutTokensConfig,
    ShortcutTokenStore,
)


def make_settings(**overrides: Any) -> BotSettings:
    kwargs: dict[str, Any] = {
        "bot_token": "123456:TEST_PLACEHOLDER_TOKEN",
        "api_id": "12345",
        "api_hash": "0123456789abcdef0123456789abcdef",
        "_env_file": None,
        **overrides,
    }
    return BotSettings(**kwargs)


def test_bot_settings_parses_and_validates_shortcut_api_tokens() -> None:
    assert make_settings(shortcut_api_tokens="").shortcut_api_tokens == {}
    assert make_settings(shortcut_api_tokens=None).shortcut_api_tokens == {}

    valid_secret = "s" * MIN_TOKEN_LENGTH
    settings = make_settings(shortcut_api_tokens=f'{{" alice ": "{valid_secret}"}}')
    assert settings.shortcut_api_tokens == {"alice": valid_secret}

    for bad in (
        "not-json",
        '["list"]',
        '{"": "aaaaaaaaaaaaaaaa"}',
        f'{{"{"a" * 65}": "aaaaaaaaaaaaaaaa"}}',
        '{"bad|name": "aaaaaaaaaaaaaaaa"}',
        '{"bad\\nname": "aaaaaaaaaaaaaaaa"}',
        '{"alice": "short"}',
        '{"alice": "has space 12345678"}',
        '{"alice": "has\\nctrl123456789"}',
        '{"alice": "aaaaaaaaaaaaaaaa", " alice ": "bbbbbbbbbbbbbbbb"}',
    ):
        with pytest.raises(ValueError):
            make_settings(shortcut_api_tokens=bad)


def test_token_store_crud_env_merge_and_non_ascii_verify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tokens_file = tmp_path / "shortcut_tokens.yaml"
    env_secret = "env-secret-0123456789"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr("core.shortcut_tokens.bs.shortcut_api_tokens", {"env-user": env_secret})

    store = ShortcutTokenStore()
    assert store.has_tokens() is True
    assert store.verify(env_secret) is not None
    assert store.verify("wrong-secret-012345") is None
    assert store.verify("non-ascii-🔑-secret-012345") is None

    info, secret = asyncio.run(store.create("  iphone-16  "))
    assert info.name == "iphone-16"
    assert info.source == "panel"
    assert len(secret) >= MIN_TOKEN_LENGTH
    assert tokens_file.exists()

    assert store.verify(secret) == info.token_id
    assert store.is_active(info.token_id) is True
    assert set(store.active_secrets()) == {env_secret, secret}
    assert [(t.name, t.source) for t in store.list()] == [
        ("iphone-16", "panel"),
        ("env-user", "env"),
    ]

    with pytest.raises(ShortcutTokenDuplicateError):
        asyncio.run(store.create("iphone-16"))
    with pytest.raises(ShortcutTokenDuplicateError):
        asyncio.run(store.create("env-user"))

    # Reload into a fresh store instance from persisted YAML
    reloaded = ShortcutTokenStore()
    asyncio.run(reloaded.reload())
    assert reloaded.verify(secret) == info.token_id

    # Revoke panel token; env token remains active and cannot be revoked via panel
    revoked = asyncio.run(store.revoke(["iphone-16", "env-user", "missing"]))
    assert revoked == ["iphone-16"]
    assert store.verify(secret) is None
    assert store.is_active(info.token_id) is False
    assert store.verify(env_secret) is not None


def test_token_store_yaml_syntax_error_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    store = ShortcutTokenStore()

    leaked = "super-secret-value-123456"
    tokens_file.write_text(f"tokens:\n  alice: {leaked}\n  [broken", encoding="utf-8")

    with pytest.raises(ShortcutTokenError) as exc_info:
        asyncio.run(store.reload())
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert leaked not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_token_store_errors_never_leak_short_quoted_or_list_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    store = ShortcutTokenStore()

    cases: list[tuple[str, list[str]]] = [
        ('tokens:\n  alice: "short secret"\n  [broken', ["short secret"]),
        ('tokens:\n  - shortsec\n  - "quoted sec"\n  [broken', ["shortsec", "quoted sec"]),
        (
            'tokens:\n  alice: tiny123\n  bob: "has space 12345678"\n  carol: valid-sibling-secret-999999',
            ["tiny123", "has space 12345678", "valid-sibling-secret-999999", "sibling-secret-999999"],
        ),
        (
            'tokens:\n  - list-secret-1\n  - "spaced list secret"',
            ["list-secret-1", "spaced list secret"],
        ),
        ('tokens:\n  alice: *myaliassecret999\n', ["myaliassecret999"]),
        ("tokens: {alice: flowsecretval1, bob: [}", ["flowsecretval1"]),
        ('supersecretkeyname: "secret extra value"', ["supersecretkeyname", "secret extra value"]),
    ]
    for content, forbidden in cases:
        tokens_file.write_text(content, encoding="utf-8")
        with pytest.raises(ShortcutTokenError) as exc_info:
            asyncio.run(store.reload())
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        msg = str(exc_info.value)
        assert "[REDACTED]" in msg
        for secret in forbidden:
            assert secret not in msg


def test_token_config_save_posix_uses_atomic_0600_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "shortcut_tokens.yaml"
    cfg = ShortcutTokensConfig(tokens={"iphone": "a" * MIN_TOKEN_LENGTH})
    calls: list[tuple[Path, int, int]] = []
    real_open = os.open

    def tracking_open(path: Any, flags: int, mode: int = 0o777) -> int:
        calls.append((Path(path), flags, mode))
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "open", tracking_open)
    cfg.save(target)

    assert len(calls) == 1
    opened_path, flags, mode = calls[0]
    assert opened_path.name.startswith(".shortcut_tokens.yaml.") and opened_path.name.endswith(".tmp")
    assert flags == (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0))
    assert mode == 0o600
    assert target.exists()
    assert not opened_path.exists()


def test_token_config_save_posix_ebusy_fallback_uses_0600_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "shortcut_tokens.yaml"
    secret = "b" * MIN_TOKEN_LENGTH
    cfg = ShortcutTokensConfig(tokens={"iphone": secret})
    calls: list[tuple[Path, int, int]] = []
    real_open = os.open

    def tracking_open(path: Any, flags: int, mode: int = 0o777) -> int:
        calls.append((Path(path), flags, mode))
        return real_open(path, flags, mode)

    def busy_replace(src: Path | str, dst: Path | str) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "replace", busy_replace)
    cfg.save(target)

    assert len(calls) == 2
    tmp_path_opened, tmp_flags, tmp_mode = calls[0]
    fallback_path_opened, fallback_flags, fallback_mode = calls[1]
    assert tmp_path_opened.name.startswith(".shortcut_tokens.yaml.") and tmp_path_opened.name.endswith(".tmp")
    assert tmp_flags == (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0))
    assert tmp_mode == 0o600
    assert fallback_path_opened.as_posix() == target.as_posix()
    assert fallback_flags == (os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    assert fallback_mode == 0o600
    assert not tmp_path_opened.exists()
    assert secret in target.read_text(encoding="utf-8")


def test_bot_settings_hides_shortcut_secret_input_on_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from core.config import BotSettings

    bad_secret = "short-sec"
    monkeypatch.setenv("SHORTCUT_API_TOKENS", f'{{"iphone": "{bad_secret}"}}')
    with pytest.raises(ValidationError) as exc_info:
        BotSettings(_env_file=None)  # type: ignore[call-arg]
    assert bad_secret not in str(exc_info.value)


def test_redact_secrets_scrubs_shortcut_tokens_and_dl_tickets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from core import bs, shortcut_tokens
    from utils.redaction import redact_secrets

    monkeypatch.setattr(shortcut_tokens, "SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    monkeypatch.setattr(shortcut_tokens.shortcut_token_store, "_panel_tokens", {})
    panel_info, panel_secret = asyncio.run(shortcut_tokens.shortcut_token_store.create("panel-user"))
    assert panel_info.name == "panel-user"

    env_secret = "env-shortcut-secret-9876543210"
    monkeypatch.setattr(bs, "shortcut_api_tokens", {"env-user": env_secret})

    text = (
        f"panel={panel_secret} env={env_secret} "
        "url1=https://host/api/v1/jobs/abc/files/0?dl=ticket-secret-1 "
        "url2=https://host/api/v1/jobs/abc/files/0?foo=bar&dl=ticket-secret-2&x=1"
    )
    redacted = redact_secrets(text)
    assert panel_secret not in redacted
    assert env_secret not in redacted
    assert "ticket-secret-1" not in redacted
    assert "ticket-secret-2" not in redacted
    assert "?dl=[REDACTED]" in redacted
    assert "&dl=[REDACTED]&x=1" in redacted


def test_shortcut_tokens_read_file_invalid_utf8_redacts_raw_bytes(tmp_path: Path) -> None:
    bad_file = tmp_path / "shortcut_tokens.yaml"
    bad_file.write_bytes(b"tokens:\n  iphone: super-secret-shortcut-token\xff\xfe\n")
    with pytest.raises(ShortcutTokenError) as exc_info:
        ShortcutTokensConfig.read_file(bad_file)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "super-secret-shortcut-token" not in str(exc_info.value)


def test_shortcut_tokens_save_posix_skips_path_chmod_and_nt_cleans_failed_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "shortcut_tokens.yaml"
    cfg = ShortcutTokensConfig(tokens={"iphone": "a" * MIN_TOKEN_LENGTH})

    chmod_calls: list[Path] = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "chmod", lambda p, mode: chmod_calls.append(Path(p)))
    cfg.save(target)
    assert chmod_calls == []

    monkeypatch.setattr(os, "name", "nt")
    nt_target = tmp_path / "nt_fail" / "shortcut_tokens.yaml"
    real_write_text = Path.write_text

    def fail_after_create(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        real_write_text(self, "partial-token", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", fail_after_create)
    with pytest.raises(OSError, match="disk full"):
        cfg.save(nt_target)
    assert list(nt_target.parent.glob("*.tmp")) == []
