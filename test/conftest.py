import os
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


@pytest.fixture(autouse=True)
def _isolate_access_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from core import access

    monkeypatch.setattr(access, "ACCESS_CONFIG_FILE", tmp_path / "access.yaml")
    monkeypatch.setattr(access.access_cfg, "allowed_user_ids", [])
