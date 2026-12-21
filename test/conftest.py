import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

# Offline tests must not depend on shell credentials. These values are inert
# placeholders and are set before any test module can import core.config.
os.environ["BOT_TOKEN"] = "123456:TEST_PLACEHOLDER_TOKEN"
os.environ["API_ID"] = "12345"
os.environ["API_HASH"] = "0123456789abcdef0123456789abcdef"
# Keep a local .env COOKIE_SYNC_TEST_URLS from leaking into offline tests now
# that core.config loads .env into os.environ again.
os.environ.setdefault("COOKIE_SYNC_TEST_URLS", "")
os.environ.setdefault("SHORTCUT_API_TOKENS", "")


@pytest.fixture(autouse=True)
def _isolate_access_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from core import access, bs, shortcut_tokens

    monkeypatch.setattr(access, "ACCESS_CONFIG_FILE", tmp_path / "access.yaml")
    monkeypatch.setattr(access.access_cfg, "allowed_user_ids", [])
    monkeypatch.setattr(shortcut_tokens, "SHORTCUT_TOKENS_FILE", tmp_path / "shortcut_tokens.yaml")
    monkeypatch.setattr(shortcut_tokens.shortcut_token_store, "_panel_tokens", {})
    monkeypatch.setattr(bs, "shortcut_api_tokens", {})


@pytest.fixture(autouse=True)
def _reset_admin_handler_state() -> Iterator[None]:
    def _clear() -> None:
        mod = sys.modules.get("plugins.admin.handlers")
        if mod is None:
            return
        for attr in ("PENDING", "STALE_PROMPTS", "PANEL_GEN", "CLOSED_PANELS", "SELECTIONS"):
            container = getattr(mod, attr, None)
            if container is not None:
                container.clear()

    _clear()
    yield
    _clear()
