import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import pl_cfg
from core.shortcut_tokens import ShortcutTokenStore
from i18n import t_
from plugins.admin.inputs import InputError, parse_shortcut_token_name


def _dump_rich(obj: object) -> str:
    return json.dumps(obj, default=lambda o: getattr(o, "__dict__", str(o)), ensure_ascii=False)


def test_parse_shortcut_token_name_strips_and_rejects_invalid() -> None:
    assert parse_shortcut_token_name(lambda s: s, "  iPhone-15  ") == "iPhone-15"  # type: ignore[arg-type]
    for bad in ("", "   ", "a\nb", "a\rb", "a\x00b", "a\x7fb", "a|b", "x" * 65):
        with pytest.raises(InputError):
            parse_shortcut_token_name(lambda s: s, bad)  # type: ignore[arg-type]


def test_render_shortcut_tokens_home_and_page_never_leak_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from plugins.admin.render import HOME, SHORTCUT_TOKEN_LIST, SHORTCUT_TOKENS, build_page, list_values

    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr("core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={}))
    store = ShortcutTokenStore()
    monkeypatch.setattr("plugins.admin.render.shortcut_token_store", store)

    # Empty state
    empty_home = _dump_rich(build_page(t_["en-us"], HOME))
    assert "adm|open|stokens" in empty_home
    assert "(0)" in empty_home

    empty_page = _dump_rich(build_page(t_["en-us"], SHORTCUT_TOKENS))
    assert "adm|addst|stokens" in empty_page
    assert "adm|open|home" in empty_page

    # Add a panel token and an env token
    _info, panel_secret = asyncio.run(store.create("iPhone-15", file=tokens_file))
    env_secret = "env-secret-value-1234567890"
    monkeypatch.setattr("core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={"Guest-Env": env_secret}))

    assert list_values(pl_cfg, SHORTCUT_TOKENS, SHORTCUT_TOKEN_LIST) == ["iPhone-15"]

    home_text = _dump_rich(build_page(t_["en-us"], HOME))
    assert "(2)" in home_text
    assert panel_secret not in home_text
    assert env_secret not in home_text

    page_text = _dump_rich(build_page(t_["en-us"], SHORTCUT_TOKENS))
    assert "iPhone-15" in page_text
    assert "Guest-Env" in page_text
    assert "adm|sel|stokens|st|0" in page_text
    assert "adm|sel|stokens|st|1" not in page_text
    assert panel_secret not in page_text
    assert env_secret not in page_text


def test_admin_shortcut_tokens_lifecycle_and_live_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from plugins.admin import handlers as admin
    from plugins.admin.render import SHORTCUT_TOKEN_LIST, SHORTCUT_TOKENS
    from services.shortcut_api import ShortcutExtension, create_shortcut_app

    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr(
        "core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={"Env-Seed": "env-seed-secret-123456"})
    )
    store = ShortcutTokenStore()
    monkeypatch.setattr("plugins.admin.render.shortcut_token_store", store)
    monkeypatch.setattr(admin, "shortcut_token_store", store)

    async def fake_get_t(user_id: int) -> object:
        return t_["en-us"]

    monkeypatch.setattr(admin, "_get_t", fake_get_t)

    sent_messages: list[tuple[int, str, dict[str, object]]] = []
    sent_docs: list[tuple[int, str]] = []
    deleted: list[tuple[int, int]] = []
    edited_pages: list[object] = []

    class FakeClient:
        async def send_message(self, chat_id: int, text: str, **kwargs: object) -> SimpleNamespace:
            sent_messages.append((chat_id, text, kwargs))
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=800 + len(sent_messages))

        async def send_document(self, chat_id: int, file: object) -> None:
            content = file.getvalue().decode("utf-8")  # type: ignore[attr-defined]
            sent_docs.append((chat_id, content))

        async def delete_messages(self, chat_id: int, message_id: int) -> None:
            deleted.append((chat_id, message_id))

        async def edit_message_text(self, chat_id: int, message_id: int, *, rich_message: object) -> None:
            edited_pages.append(rich_message)

    cli = FakeClient()
    admin.PENDING.clear()
    admin.STALE_PROMPTS.clear()
    admin.PANEL_GEN.clear()
    admin.CLOSED_PANELS.clear()
    admin.SELECTIONS.clear()

    answers: list[tuple[str, dict[str, object]]] = []

    async def answer(text: str = "", **kwargs: object) -> None:
        answers.append((text, kwargs))

    panel_edits: list[object] = []

    async def edit_text(*, rich_message: object) -> None:
        panel_edits.append(rich_message)

    panel_msg = SimpleNamespace(id=50, chat=SimpleNamespace(id=10), edit_text=edit_text)

    # 1. Open addst prompt
    cq_add = SimpleNamespace(
        data=f"adm|addst|{SHORTCUT_TOKENS}",
        from_user=SimpleNamespace(id=10),
        message=panel_msg,
        answer=answer,
    )
    asyncio.run(admin.admin_callback(cli, cq_add))  # type: ignore[arg-type]
    assert len(sent_messages) == 1
    prompt_msg_id = 801
    assert (10, prompt_msg_id) in admin.PENDING

    # 2. Submit token name -> secret delivered ONCE in separate message, absent from panel notice/listing
    msg_create = SimpleNamespace(
        id=101,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=prompt_msg_id,
        forward_origin=None,
        document=None,
        text="  iPhone-Shortcut  ",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_create))  # type: ignore[arg-type]
    assert len(sent_messages) == 2
    secret_msg = sent_messages[-1][1]
    assert "iPhone-Shortcut" in secret_msg
    secret = store.active_secrets()[0]
    assert f"<code>{secret}</code>" in secret_msg
    assert str(sent_messages[-1][2].get("parse_mode")) == "ParseMode.HTML"
    assert len(edited_pages) == 1
    rendered_after_create = _dump_rich(edited_pages[-1])
    assert "iPhone-Shortcut" in rendered_after_create
    assert secret not in rendered_after_create

    # 3. Live HTTP check: created token is accepted (200), then after revoke via delsel -> immediately 401
    async def ping_handler(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def register_ping(app: web.Application) -> None:
        app.router.add_get("/api/v1/ping", ping_handler)

    app = create_shortcut_app(token_store=store, extensions=[ShortcutExtension(register_routes=register_ping)])

    async def scenario() -> None:
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/v1/ping", headers={"Authorization": f"Bearer {secret}"})
            assert resp.status == 200

            # 4. Duplicate name is rejected cleanly with re-prompt
            await admin.admin_callback(cli, cq_add)  # type: ignore[arg-type]
            dup_prompt_id = 800 + len(sent_messages)
            msg_dup = SimpleNamespace(
                id=102,
                chat=SimpleNamespace(id=10),
                from_user=SimpleNamespace(id=10),
                reply_to_message_id=dup_prompt_id,
                forward_origin=None,
                document=None,
                text="iPhone-Shortcut",
                caption=None,
            )
            await admin._handle_input(cli, msg_dup)  # type: ignore[arg-type]
            assert "iPhone-Shortcut" in sent_messages[-1][1]
            assert secret not in sent_messages[-1][1]
            admin.PENDING.clear()

            # 5. Select and revoke panel token via delsel -> immediately 401 on live app; Env-Seed stays active
            cq_sel = SimpleNamespace(
                data=f"adm|sel|{SHORTCUT_TOKENS}|{SHORTCUT_TOKEN_LIST}|0",
                from_user=SimpleNamespace(id=10),
                message=panel_msg,
                answer=answer,
            )
            await admin.admin_callback(cli, cq_sel)  # type: ignore[arg-type]
            cq_del = SimpleNamespace(
                data=f"adm|delsel|{SHORTCUT_TOKENS}|{SHORTCUT_TOKEN_LIST}",
                from_user=SimpleNamespace(id=10),
                message=panel_msg,
                answer=answer,
            )
            await admin.admin_callback(cli, cq_del)  # type: ignore[arg-type]

            resp_after = await client.get("/api/v1/ping", headers={"Authorization": f"Bearer {secret}"})
            assert resp_after.status == 401
            assert [info.name for info in store.list()] == ["Env-Seed"]

    asyncio.run(scenario())

    # 6. adm|reload picks up external YAML changes
    tokens_file.write_text("tokens:\n  External-Token: external-secret-123456\n", encoding="utf-8")
    monkeypatch.setattr(admin.platform_config_service, "reload", lambda: asyncio.sleep(0))

    async def fake_reload_access() -> None:
        return None

    monkeypatch.setattr(admin, "reload_access_config", fake_reload_access)
    cq_reload = SimpleNamespace(
        data="adm|reload",
        from_user=SimpleNamespace(id=10),
        message=panel_msg,
        answer=answer,
    )
    asyncio.run(admin.admin_callback(cli, cq_reload))  # type: ignore[arg-type]
    assert any(info.name == "External-Token" for info in store.list())

    # 7. adm|export excludes Shortcut tokens
    cq_export = SimpleNamespace(
        data="adm|export",
        from_user=SimpleNamespace(id=10),
        message=panel_msg,
        answer=answer,
    )
    asyncio.run(admin.admin_callback(cli, cq_export))  # type: ignore[arg-type]
    assert len(sent_docs) == 1
    assert "External-Token" not in sent_docs[0][1]
    assert "external-secret-123456" not in sent_docs[0][1]
    assert "env-seed-secret-123456" not in sent_docs[0][1]


def test_admin_shortcut_tokens_non_admin_denied_and_en_vi_rendering(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import re

    from pyrogram.types import CallbackQuery, User

    from plugins.admin import handlers as admin
    from plugins.admin.render import HOME, SHORTCUT_TOKENS, build_page

    # Non-admin denied by admin_filter
    admin_only = admin.filters.user([10])
    non_admin_cq = CallbackQuery(
        id="1",
        from_user=User(id=999, is_self=False, first_name="Guest"),
        chat_instance="1",
        data="adm|open|stokens",
    )
    admin_cq = CallbackQuery(
        id="2",
        from_user=User(id=10, is_self=False, first_name="Admin"),
        chat_instance="1",
        data="adm|open|stokens",
    )
    assert asyncio.run(admin_only(None, non_admin_cq)) is False  # type: ignore[arg-type]
    assert asyncio.run(admin_only(None, admin_cq)) is True  # type: ignore[arg-type]
    assert set(admin.bs.admin_ids) <= set(admin.admin_filter)

    # EN & VI rendering check without CJK leftovers
    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr(
        "core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={"Env-Seed": "env-seed-secret-123456"})
    )
    store = ShortcutTokenStore()
    asyncio.run(store.create("Panel-Token", file=tokens_file))
    monkeypatch.setattr("plugins.admin.render.shortcut_token_store", store)

    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    for lang, expected_heading in (("en-us", "Shortcut Tokens"), ("vi-vn", "Shortcut Tokens")):
        home_dump = _dump_rich(build_page(t_[lang], HOME))
        page_dump = _dump_rich(build_page(t_[lang], SHORTCUT_TOKENS))
        assert expected_heading in home_dump
        assert expected_heading in page_dump
        assert "Panel-Token" in page_dump
        assert "Env-Seed" in page_dump
        assert not cjk_re.search(home_dump)
        assert not cjk_re.search(page_dump)


def test_admin_shortcut_token_html_escaping_and_rpcerror_rollback(monkeypatch: Any, tmp_path: Path) -> None:
    from pyrogram.errors import RPCError

    from plugins.admin import handlers as admin
    from plugins.admin.render import SHORTCUT_TOKENS

    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr("core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={}))
    store = ShortcutTokenStore()
    monkeypatch.setattr("plugins.admin.render.shortcut_token_store", store)
    monkeypatch.setattr(admin, "shortcut_token_store", store)

    async def fake_get_t(user_id: int) -> object:
        return t_["en-us"]

    monkeypatch.setattr(admin, "_get_t", fake_get_t)

    sent_messages: list[tuple[int, str, dict[str, object]]] = []
    edited_pages: list[object] = []
    fail_secret_send = [False]

    class FakeClient:
        async def send_message(self, chat_id: int, text: str, **kwargs: object) -> SimpleNamespace:
            if fail_secret_send[0] and "<code>" in text:
                raise RPCError("flood wait")
            sent_messages.append((chat_id, text, kwargs))
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=900 + len(sent_messages))

        async def delete_messages(self, chat_id: int, message_id: int) -> None:
            return None

        async def edit_message_text(self, chat_id: int, message_id: int, *, rich_message: object) -> None:
            edited_pages.append(rich_message)

    cli = FakeClient()
    admin.PENDING.clear()
    admin.STALE_PROMPTS.clear()
    admin.PANEL_GEN.clear()
    admin.CLOSED_PANELS.clear()

    # 1. Backticks and <tag> in token name are HTML-escaped cleanly without corrupting secret
    admin.PENDING[(10, 900)] = admin.PendingInput("shortcut_token", SHORTCUT_TOKENS, 10, 50, "prompt")
    msg_special = SimpleNamespace(
        id=1,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=900,
        forward_origin=None,
        document=None,
        text="Alice`s_<iPhone>",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_special))  # type: ignore[arg-type]
    secret = store.active_secrets()[0]
    secret_msg = sent_messages[-1][1]
    assert "Alice`s_&lt;iPhone&gt;" in secret_msg
    assert f"<code>{secret}</code>" in secret_msg

    # 2. RPCError during secret send rolls back token and re-prompts without leaking secret
    fail_secret_send[0] = True
    admin.PENDING[(10, 950)] = admin.PendingInput("shortcut_token", SHORTCUT_TOKENS, 10, 50, "prompt")
    msg_fail = SimpleNamespace(
        id=2,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=950,
        forward_origin=None,
        document=None,
        text="Rollback-Token",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_fail))  # type: ignore[arg-type]
    assert [info.name for info in store.list()] == ["Alice`s_<iPhone>"]
    assert "Rollback-Token" not in [info.name for info in store.list()]
    assert len(edited_pages) == 1  # not refreshed with false success notice
    assert len(sent_messages) >= 2
    assert secret not in sent_messages[-1][1]

    # 3. Non-RPCError (TimeoutError) during secret send still rolls back created token
    async def timeout_send(chat_id: int, text: str, **kwargs: object) -> SimpleNamespace:
        if "<code>" in text:
            raise TimeoutError("telegram send timeout")
        sent_messages.append((chat_id, text, kwargs))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=900 + len(sent_messages))

    cli.send_message = timeout_send  # type: ignore[method-assign]
    admin.PENDING[(10, 960)] = admin.PendingInput("shortcut_token", SHORTCUT_TOKENS, 10, 50, "prompt")
    msg_timeout = SimpleNamespace(
        id=3,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=960,
        forward_origin=None,
        document=None,
        text="Timeout-Rollback-Token",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_timeout))  # type: ignore[arg-type]
    assert "Timeout-Rollback-Token" not in [info.name for info in store.list()]
    assert len(store.list()) == 1


def test_admin_shortcut_token_accepts_direct_reply_without_reply_to_message_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from plugins.admin import handlers as admin
    from plugins.admin.render import SHORTCUT_TOKENS

    tokens_file = tmp_path / "shortcut_tokens.yaml"
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tokens_file)
    monkeypatch.setattr("core.shortcut_tokens.bs", SimpleNamespace(shortcut_api_tokens={}))
    store = ShortcutTokenStore()
    monkeypatch.setattr("plugins.admin.render.shortcut_token_store", store)
    monkeypatch.setattr(admin, "shortcut_token_store", store)

    async def fake_get_t(user_id: int) -> object:
        return t_["en-us"]

    monkeypatch.setattr(admin, "_get_t", fake_get_t)

    sent_messages: list[tuple[int, str, dict[str, object]]] = []
    deleted: list[tuple[int, int]] = []
    edited_pages: list[object] = []

    class FakeClient:
        async def send_message(self, chat_id: int, text: str, **kwargs: object) -> SimpleNamespace:
            sent_messages.append((chat_id, text, kwargs))
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=700 + len(sent_messages))

        async def delete_messages(self, chat_id: int, message_id: int) -> None:
            deleted.append((chat_id, message_id))

        async def edit_message_text(self, chat_id: int, message_id: int, *, rich_message: object) -> None:
            edited_pages.append(rich_message)

    cli = FakeClient()
    admin.PENDING[(10, 700)] = admin.PendingInput("shortcut_token", SHORTCUT_TOKENS, 10, 50, "prompt")

    slash_cmd = SimpleNamespace(
        id=10, chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=10),
        reply_to_message_id=None, forward_origin=None, document=None, text="/admin", caption=None,
    )
    unrelated_reply = SimpleNamespace(
        id=11, chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=10),
        reply_to_message_id=12345, forward_origin=None, document=None, text="hello", caption=None,
    )
    assert asyncio.run(admin._pending_input(None, cli, slash_cmd)) is False  # type: ignore[arg-type]
    assert asyncio.run(admin._pending_input(None, cli, unrelated_reply)) is False  # type: ignore[arg-type]

    direct_msg = SimpleNamespace(
        id=12, chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=10),
        reply_to_message_id=None, forward_origin=None, document=None, text="Iphone-monet", caption=None,
    )
    assert asyncio.run(admin._pending_input(None, cli, direct_msg)) is True  # type: ignore[arg-type]
    asyncio.run(admin._handle_input(cli, direct_msg))  # type: ignore[arg-type]
    assert [info.name for info in store.list()] == ["Iphone-monet"]
    secret = store.active_secrets()[0]
    assert f"<code>{secret}</code>" in sent_messages[-1][1]
    assert (10, 12) in deleted and (10, 700) in deleted
    assert len(edited_pages) == 1
