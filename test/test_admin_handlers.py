import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from parsehub import Platform
from parsehub.errors import ParseHubError
from parsehub.utils.helpers import SecretCookie
from pydantic import SecretStr
from pyrogram.types import MessageOriginHiddenUser, MessageOriginUser, User

from core.access import is_parse_allowed
from i18n import t_
from plugins.admin import handlers as admin
from plugins.admin.inputs import InputError, parse_user_ids
from plugins.admin.render import USER_LIST, USERS, build_page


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
    recorded: list[tuple[str, str | None]] = []

    class FakeHealth:
        def last_failed_url(self, pid: str) -> str:
            return "https://www.facebook.com/watch/?v=1"

        def record_success(self, cookie: str, *, platform_id: str | None = None) -> None:
            recorded.append((cookie, platform_id))

    class FakeParseService:
        async def parse(self, url: str) -> object:
            return SimpleNamespace(platform=Platform.FACEBOOK, selected_cookie=SecretStr("c_user=1; xs=secret"))

    monkeypatch.setattr(admin, "cookie_health", FakeHealth())
    monkeypatch.setattr(admin, "ParseService", FakeParseService)
    asyncio.run(admin._retry(cq, lambda s: s, "facebook"))  # type: ignore[arg-type]
    assert recorded == [("c_user=1; xs=secret", "facebook")]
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


def test_parse_user_ids_accepts_batch_and_rejects_invalid() -> None:
    assert parse_user_ids(lambda s: s, " 111, 222\n333，111 444 ") == [111, 222, 333, 444]  # type: ignore[arg-type]
    for bad in ("", "   ", "@username", "-123", "0", "12²", "111, abc"):
        with pytest.raises(InputError):
            parse_user_ids(lambda s: s, bad)  # type: ignore[arg-type]


def test_admin_users_panel_add_by_text_forward_and_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[10]))
    monkeypatch.setattr("plugins.admin.render.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[10]))

    async def fake_get_t(user_id: int) -> Any:
        return t_["en-us"]

    monkeypatch.setattr(admin, "_get_t", fake_get_t)
    deleted: list[tuple[int, int]] = []
    edited_pages: list[object] = []
    prompts: list[str] = []

    class FakeClient:
        async def delete_messages(self, chat_id: int, message_id: int) -> None:
            deleted.append((chat_id, message_id))

        async def edit_message_text(self, chat_id: int, message_id: int, *, rich_message: object) -> None:
            edited_pages.append(rich_message)

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> SimpleNamespace:
            prompts.append(text)
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=999)

    cli = FakeClient()
    admin.PENDING.clear()
    admin.SELECTIONS.clear()

    # 1. Add by numeric reply text
    pending = admin.PendingInput("users", USERS, 10, 50, "prompt")
    admin.PENDING[(10, 100)] = pending
    msg_text = SimpleNamespace(
        id=101,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=100,
        forward_origin=None,
        document=None,
        text="201, 202",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_text))  # type: ignore[arg-type]
    assert is_parse_allowed(201) is True
    assert is_parse_allowed(202) is True
    assert (10, 101) in deleted and (10, 100) in deleted
    assert len(edited_pages) == 1

    # 2. Add by forwarded message WITHOUT reply_to_message_id
    admin.PENDING[(10, 200)] = pending
    msg_fwd = SimpleNamespace(
        id=201,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=None,
        forward_origin=MessageOriginUser(date=datetime.now(), sender_user=User(id=303, is_self=False, first_name="F")),
        document=None,
        text="hello from friend",
        caption=None,
    )
    assert asyncio.run(admin._pending_input(None, cli, msg_fwd)) is True  # type: ignore[arg-type]
    asyncio.run(admin._handle_input(cli, msg_fwd))  # type: ignore[arg-type]
    assert is_parse_allowed(303) is True
    assert (10, 201) in deleted and (10, 200) in deleted

    # 3. Forwarded message with hidden sender re-prompts with clear error
    admin.PENDING[(10, 300)] = pending
    msg_hidden = SimpleNamespace(
        id=301,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=None,
        forward_origin=MessageOriginHiddenUser(date=datetime.now(), sender_user_name="Hidden"),
        document=None,
        text="hidden",
        caption=None,
    )
    asyncio.run(admin._handle_input(cli, msg_hidden))  # type: ignore[arg-type]
    assert prompts and "forwarded message" in prompts[-1]
    assert (10, 999) in admin.PENDING
    admin.PENDING.clear()

    # 4. Select and delete via admin_callback
    answers: list[str] = []

    async def answer(text: str = "", **kwargs: Any) -> None:
        answers.append(text)

    panel_edits: list[object] = []

    async def edit_text(*, rich_message: object) -> None:
        panel_edits.append(rich_message)

    panel_msg = SimpleNamespace(id=50, chat=SimpleNamespace(id=10), edit_text=edit_text)
    cq_sel = SimpleNamespace(
        data=f"adm|sel|{USERS}|{USER_LIST}|0", from_user=SimpleNamespace(id=10), message=panel_msg, answer=answer
    )
    asyncio.run(admin.admin_callback(cli, cq_sel))  # type: ignore[arg-type]
    cq_del = SimpleNamespace(
        data=f"adm|delsel|{USERS}|{USER_LIST}", from_user=SimpleNamespace(id=10), message=panel_msg, answer=answer
    )
    asyncio.run(admin.admin_callback(cli, cq_del))  # type: ignore[arg-type]
    assert is_parse_allowed(201) is False
    assert is_parse_allowed(202) is True
    assert is_parse_allowed(303) is True
    assert build_page(t_["en-us"], USERS) is not None

    # 5. Navigating away with open clears and deletes lingering prompts; stale replies are deleted safely
    admin.PENDING[(10, 350)] = admin.PendingInput("users", USERS, 10, 50, "prompt")
    cq_open = SimpleNamespace(data="adm|open|home", from_user=SimpleNamespace(id=10), message=panel_msg, answer=answer)
    asyncio.run(admin.admin_callback(cli, cq_open))  # type: ignore[arg-type]
    assert (10, 350) not in admin.PENDING
    assert (10, 350) in deleted
    assert asyncio.run(admin._pending_input(None, cli, msg_fwd)) is False  # type: ignore[arg-type]

    stale_reply = SimpleNamespace(
        id=351,
        chat=SimpleNamespace(id=10),
        from_user=SimpleNamespace(id=10),
        reply_to_message_id=350,
        forward_origin=None,
        document=None,
        text="secret-cookie-leak",
        caption=None,
    )
    assert asyncio.run(admin._pending_input(None, cli, stale_reply)) is True  # type: ignore[arg-type]
    asyncio.run(admin._handle_input(cli, stale_reply))  # type: ignore[arg-type]
    assert (10, 351) in deleted

    # 6. Expired pending prompts are pruned and never intercept later forwards
    expired = admin.PendingInput("users", USERS, 10, 50, "prompt", expires_at=0.0)
    admin.PENDING[(10, 360)] = expired
    assert asyncio.run(admin._pending_input(None, cli, msg_fwd)) is False  # type: ignore[arg-type]
    assert (10, 360) not in admin.PENDING

    # 7. Closing panel with Done clears lingering prompts and marks panel closed
    admin.PENDING[(10, 400)] = admin.PendingInput("users", USERS, 10, 50, "prompt")
    panel_msg.reply_to_message = None
    panel_msg.delete = answer
    cq_done = SimpleNamespace(data="adm|done", from_user=SimpleNamespace(id=10), message=panel_msg, answer=answer)
    asyncio.run(admin.admin_callback(cli, cq_done))  # type: ignore[arg-type]
    assert (10, 400) not in admin.PENDING
    assert asyncio.run(admin._pending_input(None, cli, msg_fwd)) is False  # type: ignore[arg-type]

    # 8. _refresh_panel skips editing closed or navigated panels without spawning duplicates
    edits_before = len(edited_pages)
    stale_pending = admin.PendingInput("users", USERS, 10, 50, "prompt", panel_gen=0)
    asyncio.run(admin._refresh_panel(cli, t_["en-us"], stale_pending, "done"))  # type: ignore[arg-type]
    assert len(edited_pages) == edits_before

    # 9. _prompt HTML-escapes error strings containing <tags>
    sent_prompt_kwargs: list[dict[str, Any]] = []
    orig_send = cli.send_message

    async def capture_send(chat_id: int, text: str, **kwargs: Any) -> SimpleNamespace:
        sent_prompt_kwargs.append(kwargs)
        return await orig_send(chat_id, text, **kwargs)

    cli.send_message = capture_send  # type: ignore[method-assign]
    asyncio.run(admin._prompt(cli, t_["en-us"], admin.PendingInput("users", USERS, 10, 99, "prompt"), "<bad_tag>"))  # type: ignore[arg-type]
    assert "&lt;bad_tag&gt;" in prompts[-1]
    assert str(sent_prompt_kwargs[-1].get("parse_mode")) == "ParseMode.HTML"

    # 10. delpf clears selection, bumps PANEL_GEN, and deletes lingering prompts
    gen_before = admin.PANEL_GEN.get((10, 50), 0)
    admin.PENDING[(10, 410)] = admin.PendingInput("users", USERS, 10, 50, "prompt", panel_gen=gen_before)
    admin.SELECTIONS[(10, 50)] = ("facebook", {"c": {"abc"}})
    monkeypatch.setattr(admin.platform_config_service, "edit", lambda fn: asyncio.sleep(0))
    cq_delpf = SimpleNamespace(
        data="adm|delpf|facebook", from_user=SimpleNamespace(id=10), message=panel_msg, answer=answer
    )
    asyncio.run(admin.admin_callback(cli, cq_delpf))  # type: ignore[arg-type]
    assert (10, 410) in deleted
    assert (10, 50) not in admin.SELECTIONS
    assert admin.PANEL_GEN[(10, 50)] == gen_before + 1

    # 11. cancel records STALE_PROMPTS and suppresses RPCError when deleting prompt
    from pyrogram.errors import RPCError

    async def fail_delete() -> None:
        raise RPCError("message already deleted")

    admin.PENDING[(10, 420)] = admin.PendingInput("users", USERS, 10, 50, "prompt")
    cancel_msg = SimpleNamespace(id=420, chat=SimpleNamespace(id=10), delete=fail_delete)
    cq_cancel = SimpleNamespace(data="adm|cancel", from_user=SimpleNamespace(id=10), message=cancel_msg, answer=answer)
    asyncio.run(admin.admin_callback(cli, cq_cancel))  # type: ignore[arg-type]
    assert (10, 420) not in admin.PENDING
    assert (10, 420) in admin.STALE_PROMPTS


def test_translations_cover_all_ui_strings_without_cjk_or_broken_placeholders() -> None:
    import ast
    import re

    from easy_ai18n._parser import ASTParser
    from yaml import safe_load

    repo_root = Path(__file__).resolve().parents[1]
    locale_maps = {
        lang: safe_load((repo_root / "i18n" / f"{lang}.yaml").read_text(encoding="utf-8")) or {}
        for lang in ("en-us", "vi-vn")
    }
    parser = ASTParser(func_names=["t_", "_t"], sep=" ")
    cjk_re = re.compile(r"[\u4e00-\u9fff]")

    for py in sorted(repo_root.rglob("*.py")):
        if any(part in (".venv", ".git", "test", "__pycache__") for part in py.parts):
            continue
        src = py.read_text(encoding="utf-8")
        for item in parser.extract_all(node=ast.parse(src), source_path=py, source=src):
            key = item.string.id
            for lang, lang_map in locale_maps.items():
                assert key in lang_map, f"Missing {lang} translation for {py}: {item.string!r} ({key})"
                translated = str(lang_map[key])
                assert not cjk_re.search(translated), f"Chinese leftover in {lang} {key}: {translated!r}"
                for placeholder in item.variables:
                    assert placeholder in translated, (
                        f"Placeholder {placeholder} missing in {lang} {key}: {translated!r}"
                    )
