import sys
from types import SimpleNamespace
from typing import Any

import pytest

import core
from log import formatter
from utils.redaction import redact_error, redact_secrets


def test_sync_redaction_does_not_read_removed_token_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = "legacy-sync-token-9f3a7c"
    monkeypatch.setattr(core, "bs", SimpleNamespace(cookie_sync_token=legacy))
    assert redact_secrets(f"plain={legacy}") == f"plain={legacy}"


def test_redacts_bearer_authorization_headers() -> None:
    text = (
        "Authorization: Bearer header-secret-1\n"
        "authorization: bearer header-secret-2\n"
        "AUTHORIZATION:   Bearer    header-secret-3\n"
        "first Authorization: Bearer aaa then Authorization: Bearer bbb"
    )
    out = redact_secrets(text)
    for secret in ("header-secret-1", "header-secret-2", "header-secret-3", "aaa", "bbb"):
        assert secret not in out
    assert out.count("[REDACTED]") == 5


def test_bearer_redaction_keeps_cookie_and_proxy_redaction() -> None:
    cookie = "c_user=123456; xs=secret-cookie-value"
    text = (
        f"Authorization: Bearer other-token-123 proxy=http://alice:proxypass@proxy.example:8080 "
        f"cookie={cookie}"
    )
    out = redact_secrets(text, [cookie])
    assert "other-token-123" not in out
    assert "proxypass" not in out
    assert "secret-cookie-value" not in out
    assert "http://[REDACTED]@proxy.example:8080" in out
    assert "[REDACTED]" in out


def test_log_formatter_redacts_bearer() -> None:
    try:
        raise RuntimeError("Authorization: Bearer bearer-secret-777")
    except RuntimeError:
        exc_info = sys.exc_info()
    record: dict[str, Any] = {
        "extra": {},
        "message": "failed with Authorization: Bearer bearer-secret-888",
        "exception": exc_info,
    }
    formatter(record)
    rendered = str(record["message"])
    assert "bearer-secret-777" not in rendered
    assert "bearer-secret-888" not in rendered
    assert record["exception"] is None


def test_redact_error_redacts_bearer() -> None:
    out = redact_error(ValueError("Authorization: Bearer raw-bearer-555"))
    assert "raw-bearer-555" not in out
