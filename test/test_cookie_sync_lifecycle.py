import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram import Client

import bot as bot_module
import plugins.parse.handlers as parse_handlers
from bot import Bot


def make_bot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    bind_all: bool = False,
    shortcut_bind_all: bool = False,
    **cfg_overrides: Any,
) -> Bot:
    def fake_client_init(self: Any, *args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(Client, "__init__", fake_client_init)
    bot = Bot(cookie_sync_bind_all=bind_all, shortcut_bind_all=shortcut_bind_all)
    cfg = SimpleNamespace(
        download_dir=tmp_path / "downloads",
        debug_skip_cleanup=True,
    )
    for key, value in cfg_overrides.items():
        setattr(cfg, key, value)
    bot.cfg = cfg  # type: ignore[assignment]
    return bot


def install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    fail_menu: bool = False,
    fail_admin_menu: bool = False,
    fail_super_start: bool = False,
    fail_super_stop: bool = False,
) -> None:
    async def fake_init_db() -> None:
        events.append("init_db")

    def fake_start_cleanup() -> None:
        events.append("cleanup_start")

    async def fake_stop_cleanup() -> None:
        events.append("cleanup_stop")

    def fake_set_notifier(fn: Any) -> None:
        events.append("set_notifier")

    async def fake_super_start(self: Any, *args: Any, **kwargs: Any) -> None:
        events.append("super.start")
        if fail_super_start:
            raise RuntimeError("super start failed")

    async def fake_super_stop(self: Any, *args: Any, **kwargs: Any) -> None:
        events.append("super.stop")
        if fail_super_stop:
            raise RuntimeError("super stop failed")

    async def fake_cancel_background_tasks() -> None:
        events.append("cancel_background")

    async def fake_cancel_tracked_tasks() -> None:
        events.append("cancel_tracked")

    async def fake_close_db() -> None:
        events.append("close_db")

    monkeypatch.setattr(bot_module, "init_db", fake_init_db)
    monkeypatch.setattr(bot_module.parse_cache, "start_cleanup", fake_start_cleanup)
    monkeypatch.setattr(bot_module.parse_cache, "stop_cleanup", fake_stop_cleanup)
    monkeypatch.setattr(bot_module.cookie_health, "set_notifier", fake_set_notifier)
    monkeypatch.setattr(Client, "start", fake_super_start)
    monkeypatch.setattr(Client, "stop", fake_super_stop)
    monkeypatch.setattr(bot_module, "cancel_tracked_tasks", fake_cancel_tracked_tasks)
    monkeypatch.setattr(bot_module, "close_db", fake_close_db)
    monkeypatch.setattr(parse_handlers, "cancel_background_tasks", fake_cancel_background_tasks)

    async def fake_set_menu(self: Any) -> None:
        events.append("set_menu")
        if fail_menu:
            raise RuntimeError("menu failed")

    async def fake_set_admin_menu(self: Any) -> None:
        events.append("set_admin_menu")
        if fail_admin_menu:
            raise RuntimeError("admin menu failed")

    monkeypatch.setattr(Bot, "set_menu", fake_set_menu)
    monkeypatch.setattr(Bot, "set_admin_menu", fake_set_admin_menu)


def make_endpoint_class(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    fail_start: bool = False,
    fail_stop: bool = False,
) -> type[Any]:
    class RecordingEndpoint:
        instances: list[Any] = []

        def __init__(
            self,
            host: str = "127.0.0.1",
            port: int = 8787,
            service: Any = None,
        ) -> None:
            self.host = host
            self.port = port
            self.service = service
            self.stop_calls = 0
            RecordingEndpoint.instances.append(self)

        async def start(self) -> None:
            events.append("endpoint.start")
            if fail_start:
                raise RuntimeError("endpoint start failed")

        async def stop(self) -> None:
            self.stop_calls += 1
            events.append("endpoint.stop")
            if fail_stop:
                raise RuntimeError("endpoint stop failed")

    monkeypatch.setattr(bot_module, "CookieSyncEndpoint", RecordingEndpoint)
    return RecordingEndpoint


def make_shortcut_endpoint_class(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    fail_start: bool = False,
    fail_stop: bool = False,
) -> type[Any]:
    class RecordingShortcutEndpoint:
        instances: list[Any] = []

        def __init__(
            self,
            host: str = "127.0.0.1",
            port: int = 8788,
            *,
            bind_all: bool = False,
            **kwargs: Any,
        ) -> None:
            self.host = host
            self.port = port
            self.bind_all = bind_all
            self.stop_calls = 0
            RecordingShortcutEndpoint.instances.append(self)

        async def start(self) -> None:
            events.append("shortcut.start")
            if fail_start:
                raise RuntimeError("shortcut start failed")

        async def stop(self) -> None:
            self.stop_calls += 1
            events.append("shortcut.stop")
            if fail_stop:
                raise RuntimeError("shortcut stop failed")

    monkeypatch.setattr(bot_module, "ShortcutEndpoint", RecordingShortcutEndpoint)
    return RecordingShortcutEndpoint


def test_start_starts_endpoint_by_default_only_after_menus(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    shortcut_cls = make_shortcut_endpoint_class(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path)

    result = asyncio.run(bot.start())

    assert result is bot
    assert events == [
        "init_db",
        "cleanup_start",
        "set_notifier",
        "super.start",
        "set_menu",
        "set_admin_menu",
        "endpoint.start",
        "shortcut.start",
    ]
    assert len(endpoint_cls.instances) == 1
    endpoint = endpoint_cls.instances[0]
    assert endpoint.host == "127.0.0.1"
    assert endpoint.port == 8787
    assert endpoint.service is bot_module.cookie_sync_service
    assert bot.cookie_sync_endpoint is endpoint
    assert not hasattr(endpoint, "token")
    assert len(shortcut_cls.instances) == 1
    shortcut = shortcut_cls.instances[0]
    assert shortcut.host == "127.0.0.1"
    assert shortcut.port == 8788
    assert shortcut.bind_all is False
    assert bot.shortcut_endpoint is shortcut


def test_native_start_fixed_loopback_ignoring_legacy_host_token_and_port_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    make_shortcut_endpoint_class(monkeypatch, events)
    monkeypatch.setenv("COOKIE_SYNC_HOST", "0.0.0.0")
    monkeypatch.setenv("COOKIE_SYNC_TOKEN", "legacy-secret")
    monkeypatch.setenv("COOKIE_SYNC_PORT", "9999")
    bot = make_bot(monkeypatch, tmp_path)

    asyncio.run(bot.start())

    assert len(endpoint_cls.instances) == 1
    endpoint = endpoint_cls.instances[0]
    assert endpoint.host == "127.0.0.1"
    assert endpoint.port == 8787
    assert endpoint.service is bot_module.cookie_sync_service
    assert not hasattr(endpoint, "token")


def test_container_bind_all_flag_uses_all_interfaces_on_fixed_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    shortcut_cls = make_shortcut_endpoint_class(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path, bind_all=True)

    asyncio.run(bot.start())

    assert len(endpoint_cls.instances) == 1
    endpoint = endpoint_cls.instances[0]
    assert endpoint.host == "0.0.0.0"
    assert endpoint.port == 8787
    assert endpoint.service is bot_module.cookie_sync_service
    assert shortcut_cls.instances[0].host == "127.0.0.1"
    assert shortcut_cls.instances[0].bind_all is False


@pytest.mark.parametrize(
    ("fail_menu", "fail_admin_menu", "expected_events"),
    [
        (True, False, ["super.start", "set_menu"]),
        (False, True, ["super.start", "set_menu", "set_admin_menu"]),
    ],
)
def test_start_does_not_start_endpoint_when_menu_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail_menu: bool,
    fail_admin_menu: bool,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events, fail_menu=fail_menu, fail_admin_menu=fail_admin_menu)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError):
        asyncio.run(bot.start())

    assert endpoint_cls.instances == []
    assert bot.cookie_sync_endpoint is None
    start_prefix = ["init_db", "cleanup_start", "set_notifier", "super.start", "set_menu"]
    if not fail_menu:
        start_prefix.append("set_admin_menu")
    assert events[: len(start_prefix)] == start_prefix
    assert events[-5:] == ["cancel_background", "cancel_tracked", "super.stop", "cleanup_stop", "close_db"]
    assert "endpoint.start" not in events


def test_start_leaves_endpoint_unset_when_listener_bind_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    make_endpoint_class(monkeypatch, events, fail_start=True)
    bot = make_bot(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match="endpoint start failed"):
        asyncio.run(bot.start())

    assert bot.cookie_sync_endpoint is None
    assert events[-6:] == [
        "endpoint.start",
        "cancel_background",
        "cancel_tracked",
        "super.stop",
        "cleanup_stop",
        "close_db",
    ]


def test_start_cleans_up_when_super_start_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events, fail_super_start=True, fail_super_stop=True)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match="super start failed"):
        asyncio.run(bot.start())

    assert endpoint_cls.instances == []
    assert bot.cookie_sync_endpoint is None
    assert events == [
        "init_db",
        "cleanup_start",
        "set_notifier",
        "super.start",
        "cancel_background",
        "cancel_tracked",
        "cleanup_stop",
        "close_db",
    ]


def test_stop_continues_teardown_when_super_stop_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events, fail_super_stop=True)
    bot = make_bot(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match="super stop failed"):
        asyncio.run(bot.stop())

    assert events == [
        "cancel_background",
        "cancel_tracked",
        "super.stop",
        "cleanup_stop",
        "close_db",
    ]


def test_stop_stops_listener_first_in_try_finally_and_preserves_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "residue.bin").write_bytes(b"residue")
    bot = make_bot(
        monkeypatch,
        tmp_path,
        download_dir=downloads,
        debug_skip_cleanup=False,
    )
    endpoint = endpoint_cls(host="127.0.0.1", port=0, service=None)
    bot.cookie_sync_endpoint = endpoint

    result = asyncio.run(bot.stop())

    assert result is bot
    assert events == [
        "endpoint.stop",
        "cancel_background",
        "cancel_tracked",
        "super.stop",
        "cleanup_stop",
        "close_db",
    ]
    assert endpoint.stop_calls == 1
    assert bot.cookie_sync_endpoint is None
    assert not downloads.exists()

    events.clear()
    asyncio.run(bot.stop())
    assert events == ["cancel_background", "cancel_tracked", "super.stop", "cleanup_stop", "close_db"]
    assert endpoint.stop_calls == 1


def test_stop_continues_teardown_when_endpoint_stop_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events, fail_stop=True)
    bot = make_bot(monkeypatch, tmp_path)
    endpoint = endpoint_cls(host="127.0.0.1", port=0, service=None)
    bot.cookie_sync_endpoint = endpoint

    with pytest.raises(RuntimeError, match="endpoint stop failed"):
        asyncio.run(bot.stop())

    assert events == [
        "endpoint.stop",
        "cancel_background",
        "cancel_tracked",
        "super.stop",
        "cleanup_stop",
        "close_db",
    ]
    assert bot.cookie_sync_endpoint is None


def test_stop_without_endpoint_keeps_existing_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path)

    asyncio.run(bot.stop())

    assert events == ["cancel_background", "cancel_tracked", "super.stop", "cleanup_stop", "close_db"]


def test_shortcut_bind_all_and_independent_start_stop_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    shortcut_cls = make_shortcut_endpoint_class(monkeypatch, events, fail_start=True)
    bot = make_bot(monkeypatch, tmp_path, shortcut_bind_all=True)

    with pytest.raises(RuntimeError, match="shortcut start failed"):
        asyncio.run(bot.start())

    assert endpoint_cls.instances[0].host == "127.0.0.1"
    assert shortcut_cls.instances[0].host == "0.0.0.0"
    assert shortcut_cls.instances[0].bind_all is True
    assert bot.cookie_sync_endpoint is None
    assert bot.shortcut_endpoint is None
    assert "endpoint.stop" in events

    # Independent stop error capture: failing cookie_sync_endpoint.stop still stops shortcut_endpoint
    events.clear()
    endpoint_cls2 = make_endpoint_class(monkeypatch, events, fail_stop=True)
    shortcut_cls2 = make_shortcut_endpoint_class(monkeypatch, events)
    bot2 = make_bot(monkeypatch, tmp_path)
    bot2.cookie_sync_endpoint = endpoint_cls2()
    bot2.shortcut_endpoint = shortcut_cls2()

    with pytest.raises(RuntimeError, match="endpoint stop failed"):
        asyncio.run(bot2.stop())

    assert "endpoint.stop" in events
    assert "shortcut.stop" in events
    assert bot2.cookie_sync_endpoint is None
    assert bot2.shortcut_endpoint is None


def test_failed_start_preserves_existing_downloads_and_shortcut_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events, fail_super_start=True)
    downloads = tmp_path / "downloads"
    spool_item = downloads / ".shortcut_spool" / "job1" / "item.mp4"
    spool_item.parent.mkdir(parents=True)
    spool_item.write_bytes(b"active-video")
    other_file = downloads / "existing.mp4"
    other_file.write_bytes(b"other")

    bot = make_bot(monkeypatch, tmp_path, download_dir=downloads, debug_skip_cleanup=False)
    with pytest.raises(RuntimeError, match="super start failed"):
        asyncio.run(bot.start())

    assert spool_item.read_bytes() == b"active-video"
    assert other_file.read_bytes() == b"other"

    # Failing later at _start_shortcut_api (e.g. port 8788 EADDRINUSE) must also preserve .shortcut_spool
    events2: list[str] = []
    install_fakes(monkeypatch, events2)
    make_endpoint_class(monkeypatch, events2)
    make_shortcut_endpoint_class(monkeypatch, events2, fail_start=True)
    bot2 = make_bot(monkeypatch, tmp_path, download_dir=downloads, debug_skip_cleanup=False)
    with pytest.raises(RuntimeError, match="shortcut start failed"):
        asyncio.run(bot2.start())

    assert spool_item.read_bytes() == b"active-video"
    assert other_file.read_bytes() == b"other"


def test_stop_cancels_tasks_before_closing_upload_pool_and_super_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    install_fakes(monkeypatch, events)
    endpoint_cls = make_endpoint_class(monkeypatch, events)
    shortcut_cls = make_shortcut_endpoint_class(monkeypatch, events)
    bot = make_bot(monkeypatch, tmp_path)
    bot.cookie_sync_endpoint = endpoint_cls()
    bot.shortcut_endpoint = shortcut_cls()

    async def fake_pool_close() -> None:
        events.append("upload_pool.close")

    monkeypatch.setattr(bot._upload_pool, "close", fake_pool_close)

    asyncio.run(bot.stop())

    assert events == [
        "endpoint.stop",
        "shortcut.stop",
        "cancel_background",
        "cancel_tracked",
        "upload_pool.close",
        "super.stop",
        "cleanup_stop",
        "close_db",
    ]


def test_start_cleans_up_db_and_cache_when_init_db_or_start_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Case 1: init_db raises -> cleanup runs without calling super.stop
    events1: list[str] = []
    install_fakes(monkeypatch, events1, fail_super_stop=True)

    async def failing_init_db() -> None:
        events1.append("init_db")
        raise RuntimeError("db init boom")

    monkeypatch.setattr(bot_module, "init_db", failing_init_db)
    bot1 = make_bot(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="db init boom"):
        asyncio.run(bot1.start())
    assert "super.stop" not in events1
    assert "close_db" in events1
    assert "cleanup_stop" in events1

    # Case 2: parse_cache.start_cleanup raises -> init_db is cleaned up via close_db without super.stop
    events2: list[str] = []
    install_fakes(monkeypatch, events2, fail_super_stop=True)

    def failing_start_cleanup() -> None:
        events2.append("cleanup_start")
        raise RuntimeError("cache cleanup boom")

    monkeypatch.setattr(bot_module.parse_cache, "start_cleanup", failing_start_cleanup)
    bot2 = make_bot(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="cache cleanup boom"):
        asyncio.run(bot2.start())
    assert "super.stop" not in events2
    assert "close_db" in events2
    assert "cleanup_stop" in events2


def test_stop_logs_secondary_failures_and_does_not_mask_cancelled_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    warnings: list[str] = []
    install_fakes(monkeypatch, events, fail_super_stop=True)
    endpoint_cls = make_endpoint_class(monkeypatch, events, fail_stop=True)
    monkeypatch.setattr(bot_module.logger, "warning", lambda msg: warnings.append(str(msg)))

    bot = make_bot(monkeypatch, tmp_path)
    bot.cookie_sync_endpoint = endpoint_cls()
    with pytest.raises(RuntimeError, match="endpoint stop failed"):
        asyncio.run(bot.stop())
    assert any("super.stop" in w for w in warnings)

    # An earlier ordinary Exception must not mask a subsequent CancelledError
    warnings.clear()

    async def cancelling_super_stop(self: Any, *args: Any, **kwargs: Any) -> None:
        events.append("super.stop")
        raise asyncio.CancelledError

    monkeypatch.setattr(Client, "stop", cancelling_super_stop)
    bot2 = make_bot(monkeypatch, tmp_path)
    bot2.cookie_sync_endpoint = endpoint_cls()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot2.stop())
    assert any("superseded" in w for w in warnings)


def test_set_menu_continues_on_per_locale_rpc_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyrogram.errors import RPCError
    from pyrogram.types import BotCommand

    warnings: list[str] = []
    set_langs: list[str] = []

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(bot_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(bot_module.logger, "warning", lambda msg: warnings.append(str(msg)))

    class FakeBot:
        cfg = SimpleNamespace(language="en-us")

        async def get_bot_commands(self, language_code: str = "") -> list[BotCommand]:
            if language_code == "vi":
                raise RPCError("FLOOD_WAIT")
            return []

        async def set_bot_commands(self, commands: list[BotCommand], language_code: str = "") -> None:
            set_langs.append(language_code)

    asyncio.run(Bot.set_menu(FakeBot()))  # type: ignore[arg-type]
    assert "vi" not in set_langs
    assert "" in set_langs and "ja" in set_langs
    assert any("vi" in w for w in warnings)
