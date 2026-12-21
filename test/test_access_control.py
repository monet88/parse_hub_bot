import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.access import (
    AccessConfig,
    AccessConfigError,
    add_allowed_users,
    effective_allowed_user_ids,
    is_parse_allowed,
    reload_access_config,
    remove_allowed_users,
)
from core.config import BotSettings


def test_allowed_user_ids_parses_like_admin_ids() -> None:
    kwargs: dict[str, Any] = {
        "bot_token": "123:placeholder",
        "api_id": "123",
        "api_hash": "abc",
        "admin_ids": "30, 40",
        "allowed_user_ids": "10, 20",
        "_env_file": None,
    }
    settings = BotSettings(**kwargs)
    assert settings.admin_ids == [30, 40]
    assert settings.allowed_user_ids == [10, 20]


def test_is_parse_allowed_prefers_allowed_ids_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[99])
    )
    assert is_parse_allowed(10) is True
    assert is_parse_allowed(99) is False
    assert is_parse_allowed(None) is False
    assert is_parse_allowed(0) is False

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[], admin_ids=[99]))
    assert is_parse_allowed(99) is True
    assert is_parse_allowed(10) is False

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[], admin_ids=[]))
    assert is_parse_allowed(99) is False
    assert is_parse_allowed(10) is False


def deny_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[], admin_ids=[]))


class NoCall:
    def __init__(self) -> None:
        self.called = False

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.called = True
        raise AssertionError("unauthorized handler must not call this")


def test_unauthorized_parse_handler_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.parse.handlers import parse

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        chat=SimpleNamespace(type="private", id=1),
        text="https://www.tiktok.com/@u/video/1",
        caption=None,
        command=None,
    )
    asyncio.run(parse(None, msg))  # type: ignore[arg-type]


def test_missing_from_user_parse_handler_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[], admin_ids=[10]))
    from plugins.parse.handlers import parse

    msg = SimpleNamespace(
        from_user=None,
        chat=SimpleNamespace(type="supergroup", id=-1),
        text="https://www.tiktok.com/@u/video/1",
        caption=None,
        command=None,
    )
    asyncio.run(parse(None, msg))  # type: ignore[arg-type]


def test_unauthorized_inline_handlers_are_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.parse.inline import call_inline_parse, inline_parse_tip, inline_result_download

    answer = NoCall()
    inline_query = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        query="https://www.tiktok.com/@u/video/1",
        answer=answer,
    )
    asyncio.run(inline_parse_tip(None, inline_query))  # type: ignore[arg-type]
    asyncio.run(call_inline_parse(None, inline_query))  # type: ignore[arg-type]
    chosen = SimpleNamespace(from_user=SimpleNamespace(id=123), result_id="download_0", inline_message_id="x")
    asyncio.run(inline_result_download(None, chosen))  # type: ignore[arg-type]
    assert answer.called is False


def test_unauthorized_guest_handler_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.parse.guest import call_guest_parse

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        guest_query_id="q",
        text="https://www.tiktok.com/@u/video/1",
        caption=None,
    )
    asyncio.run(call_guest_parse(None, message))  # type: ignore[arg-type]


def test_unauthorized_start_handler_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.start import start

    send = NoCall()
    cli = SimpleNamespace(send_rich_message=send)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=123), chat=SimpleNamespace(id=1, type="private"))
    asyncio.run(start(cli, msg))  # type: ignore[arg-type]
    assert send.called is False


def test_help_menu_and_admin_user_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyrogram.enums import ChatType

    from plugins import start as start_mod
    from plugins.helpers import COMMANDS, GITHUB_REPO_URL, build_help_rich_message, build_start_text

    assert GITHUB_REPO_URL == "https://github.com/monet88/parse_hub_bot"
    assert "https://github.com/monet88/parse_hub_bot" in str(build_start_text()["en-us"])
    assert "https://github.com/monet88/parse_hub_bot" in str(build_start_text()["vi-vn"])
    assert "z-mio" not in str(build_start_text()["en-us"])
    assert "help" in COMMANDS
    assert str(COMMANDS["help"]["en-us"]) == "Help & usage guide"
    assert str(COMMANDS["help"]["vi-vn"]) == "Hướng dẫn sử dụng"

    user_doc = build_help_rich_message("en-us", is_admin=False)
    admin_doc = build_help_rich_message("en-us", is_admin=True)
    vi_admin_doc = build_help_rich_message("vi-vn", is_admin=True)

    assert "How to add allowed users" not in repr(user_doc)
    assert "/admin" not in repr(user_doc)
    assert "/help" in repr(user_doc)
    assert "How to add allowed users" in repr(admin_doc)
    assert "https://github.com/monet88/parse_hub_bot" in repr(admin_doc)
    assert "z-mio" not in repr(admin_doc)
    assert "/admin" in repr(admin_doc)
    assert "Send /admin in a private chat" in repr(admin_doc)
    assert 'Open "Allowed Users" → tap "Add User"' in repr(admin_doc)
    assert "Cách thêm người khác dùng Bot" in repr(vi_admin_doc)
    assert 'Vào "Người dùng được phép" → bấm "Thêm người dùng"' in repr(vi_admin_doc)

    from i18n import t_
    from plugins.admin.render import build_users

    vi_users_panel = repr(build_users(t_["vi-vn"], None, {}))
    assert "Người dùng được phép" in vi_users_panel
    assert "Thêm người dùng" in vi_users_panel

    sent: list[object] = []

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    class FakeUserService:
        def __init__(self, session: object) -> None:
            pass

        async def get_lang(self, user_id: int) -> str:
            return "en-us"

    async def send_rich_message(*, chat_id: int, rich_message: object) -> None:
        sent.append(rich_message)

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10, 20], admin_ids=[10]))
    monkeypatch.setattr(start_mod, "bs", SimpleNamespace(admin_ids=[10]))
    monkeypatch.setattr(start_mod, "get_session", FakeSession)
    monkeypatch.setattr(start_mod, "UserService", FakeUserService)
    cli = SimpleNamespace(send_rich_message=send_rich_message)

    for uid, chat_id, chat_type in (
        (20, 1, ChatType.PRIVATE),
        (10, 1, ChatType.PRIVATE),
        (10, -1001, ChatType.GROUP),
    ):
        msg = SimpleNamespace(from_user=SimpleNamespace(id=uid), chat=SimpleNamespace(id=chat_id, type=chat_type))
        asyncio.run(start_mod.start(cli, msg))  # type: ignore[arg-type]

    assert len(sent) == 3
    assert "How to add allowed users" not in repr(sent[0])
    assert "How to add allowed users" in repr(sent[1])
    assert "How to add allowed users" not in repr(sent[2])
    assert "/admin" not in repr(sent[2])


def test_unauthorized_lang_command_and_callback_are_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.lang import select_lang, selected_lang

    reply = NoCall()
    answer = NoCall()
    edit = NoCall()
    msg = SimpleNamespace(from_user=SimpleNamespace(id=123), reply_text=reply)
    cq = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        data="lang|123|en-us",
        message=SimpleNamespace(edit=edit, delete=NoCall()),
        answer=answer,
    )
    asyncio.run(select_lang(None, msg))  # type: ignore[arg-type]
    asyncio.run(selected_lang(None, cq))  # type: ignore[arg-type]
    assert reply.called is False
    assert answer.called is False
    assert edit.called is False


def test_unauthorized_cfg_command_and_callbacks_are_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_all(monkeypatch)
    from plugins.settings.handlers import cfg_callback, cfg_command

    reply = NoCall()
    answer = NoCall()
    edit = NoCall()
    msg = SimpleNamespace(from_user=SimpleNamespace(id=123), reply=reply)
    cq = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        data="cfg|...",
        message=SimpleNamespace(edit=edit, edit_text=NoCall(), delete=NoCall()),
        answer=answer,
    )
    asyncio.run(cfg_command(None, msg, legacy=False))  # type: ignore[arg-type]
    asyncio.run(cfg_command(None, msg, legacy=True))  # type: ignore[arg-type]
    asyncio.run(cfg_callback(None, cq))  # type: ignore[arg-type]
    assert reply.called is False
    assert answer.called is False
    assert edit.called is False


@pytest.mark.parametrize("cmd", ["jx", "jxjx", "raw", "zip"])
def test_unauthorized_parse_commands_are_silent(monkeypatch: pytest.MonkeyPatch, cmd: str) -> None:
    deny_all(monkeypatch)
    from plugins.parse.handlers import parse

    spawned: list[object] = []
    monkeypatch.setattr("plugins.parse.handlers.spawn", lambda coro: spawned.append(coro))
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        chat=SimpleNamespace(type="private", id=1),
        text=f"/{cmd} https://www.tiktok.com/@u/video/1",
        caption=None,
        command=[cmd, "https://www.tiktok.com/@u/video/1"],
    )
    asyncio.run(parse(None, msg))  # type: ignore[arg-type]
    assert spawned == []


def test_filters_and_admin_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyrogram import filters as pyro_filters
    from pyrogram.types import Message, User
    from pyrogram.types.messages_and_media.message import Str

    from plugins.filters import allow_channel_auto_forward_parse_filter, platform_filter

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[99]))
    flt = platform_filter(False)
    sample = Str("https://www.tiktok.com/@u/video/1")
    allowed_msg = Message(id=1, from_user=User(id=10, is_self=False, first_name="A"), text=sample)
    admin_only_msg = Message(id=2, from_user=User(id=99, is_self=False, first_name="B"), text=sample)
    anonymous_msg = Message(id=3, from_user=None, text=sample)

    assert asyncio.run(flt(None, allowed_msg)) is True  # type: ignore[arg-type]
    assert asyncio.run(flt(None, admin_only_msg)) is False  # type: ignore[arg-type]
    assert asyncio.run(flt(None, anonymous_msg)) is False  # type: ignore[arg-type]
    assert asyncio.run(allow_channel_auto_forward_parse_filter(None, admin_only_msg)) is False  # type: ignore[arg-type]
    assert asyncio.run(allow_channel_auto_forward_parse_filter(None, anonymous_msg)) is False  # type: ignore[arg-type]

    admin_flt = pyro_filters.user([99])
    assert asyncio.run(admin_flt(None, admin_only_msg)) is True  # type: ignore[arg-type]
    assert asyncio.run(admin_flt(None, allowed_msg)) is False  # type: ignore[arg-type]


def test_authorized_inline_answers_always_set_is_personal_true(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.inline import call_inline_parse, inline_parse_tip
    from repo.settings import SettingsConfig
    from services.cache import CacheEntry, CacheParseResult

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))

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

    answers: list[dict[str, Any]] = []

    async def answer(*args: Any, **kwargs: Any) -> None:
        answers.append(kwargs)

    monkeypatch.setattr("plugins.parse.inline.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.inline.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.inline.SettingsService", FakeSettingsService)

    iq = SimpleNamespace(from_user=SimpleNamespace(id=10), query="https://www.tiktok.com/@u/video/1", answer=answer)
    asyncio.run(inline_parse_tip(None, iq))  # type: ignore[arg-type]

    class FakeSvc:
        def looks_like_facebook(self, text: str | None) -> bool:
            return False

        def is_facebook(self, text: str | None) -> bool:
            return False

        async def get_raw_url(self, text: str) -> str:
            return text

        async def parse(self, text: str) -> object:
            return SimpleNamespace(raw_url=text)

    class FakePersistentCache:
        def __init__(self, hit: CacheEntry | None) -> None:
            self.hit = hit

        async def get(self, key: str) -> CacheEntry | None:
            return self.hit

    class FakeParseCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, key: str, value: object) -> None:
            pass

    async def fake_build_inline(*args: Any, **kwargs: Any) -> list[object]:
        return []

    monkeypatch.setattr("plugins.parse.inline.ParseService", FakeSvc)
    monkeypatch.setattr("plugins.parse.inline.parse_cache", FakeParseCache())
    monkeypatch.setattr("plugins.parse.inline.build_cached_inline_results", lambda *a, **kw: [])
    monkeypatch.setattr("plugins.parse.inline.build_inline_results", fake_build_inline)

    entry = CacheEntry(parse_result=CacheParseResult(title="T", content="C"))
    monkeypatch.setattr("plugins.parse.inline.persistent_cache", FakePersistentCache(entry))
    asyncio.run(call_inline_parse(None, iq))  # type: ignore[arg-type]

    monkeypatch.setattr("plugins.parse.inline.persistent_cache", FakePersistentCache(None))
    asyncio.run(call_inline_parse(None, iq))  # type: ignore[arg-type]

    assert len(answers) == 3
    assert all(call.get("is_personal") is True for call in answers)


def test_dynamic_access_config_add_remove_reload_and_admin_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    access_file = tmp_path / "access.yaml"
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[], admin_ids=[99]))

    # Adding the first panel user when ALLOWED_USER_IDS is empty seeds ADMIN_IDS to prevent self-lockout.
    added = asyncio.run(add_allowed_users([200, 200, 300], file=access_file))
    assert added == [200, 300]
    assert effective_allowed_user_ids() == [99, 200, 300]
    assert is_parse_allowed(99) is True
    assert is_parse_allowed(200) is True
    assert is_parse_allowed(300) is True
    assert is_parse_allowed(400) is False
    assert AccessConfig.read_file(access_file).allowed_user_ids == [99, 200, 300]

    # Duplicate add is a no-op.
    assert asyncio.run(add_allowed_users([200, 99], file=access_file)) == []

    # Removing a panel user takes effect immediately and persists.
    assert asyncio.run(remove_allowed_users([200], file=access_file)) == 1
    assert is_parse_allowed(200) is False
    assert AccessConfig.read_file(access_file).allowed_user_ids == [99, 300]

    # External edit is picked up by reload_access_config.
    access_file.write_text("allowed_user_ids:\n  - 777\n", encoding="utf-8")
    asyncio.run(reload_access_config(file=access_file))
    assert is_parse_allowed(777) is True
    assert is_parse_allowed(300) is False


def test_dynamic_access_config_merges_with_env_without_duplicating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    access_file = tmp_path / "access.yaml"
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[99]))

    assert asyncio.run(add_allowed_users([10], file=access_file)) == []
    assert not access_file.exists()

    assert asyncio.run(add_allowed_users([10, 20], file=access_file)) == [20]
    assert effective_allowed_user_ids() == [10, 20]
    assert is_parse_allowed(99) is False
    assert AccessConfig.read_file(access_file).allowed_user_ids == [20]


def test_access_config_rejects_invalid_yaml_and_non_positive_ids(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("allowed_user_ids: [true]\n", encoding="utf-8")
    with pytest.raises(AccessConfigError):
        AccessConfig.read_file(bad_yaml)

    bad_neg = tmp_path / "neg.yaml"
    bad_neg.write_text("allowed_user_ids:\n  - -5\n", encoding="utf-8")
    with pytest.raises(AccessConfigError):
        AccessConfig.read_file(bad_neg)
