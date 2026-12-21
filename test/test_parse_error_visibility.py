import asyncio
from types import SimpleNamespace

import pytest
from parsehub.errors import InvalidUrlError
from pyrogram.enums import ChatType

from plugins.parse.reporters import MessageStatusReporter
from repo.settings import SettingsConfig


class FakeProgress:
    def __init__(self) -> None:
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


def make_reporter(
    text: str, chat_type: ChatType, *, command: list[str] | None = None
) -> MessageStatusReporter:
    msg = SimpleNamespace(text=text, caption=None, chat=SimpleNamespace(type=chat_type), command=command)
    return MessageStatusReporter(
        None,  # type: ignore[arg-type]
        msg,  # type: ignore[arg-type]
        t=lambda s: s,  # type: ignore[arg-type]
        config=SettingsConfig(hide_error=False, keep_error_log=True),
    )


def test_message_reporter_suppresses_passive_group_facebook_errors() -> None:
    reporter = make_reporter("https://fb.watch/abc/", ChatType.SUPERGROUP)
    progress = FakeProgress()
    reporter._msg = progress  # type: ignore[assignment]
    edits: list[str] = []

    async def fake_edit(text: str, **kwargs: object) -> None:
        edits.append(text)

    reporter._edit_text = fake_edit  # type: ignore[method-assign]
    asyncio.run(reporter.report_error("获取原始链接", InvalidUrlError("链接格式无效")))
    assert progress.deleted is True
    assert edits == []


def test_message_reporter_keeps_private_facebook_errors_visible() -> None:
    reporter = make_reporter("https://fb.watch/abc/", ChatType.PRIVATE)
    edits: list[str] = []

    async def fake_edit(text: str, **kwargs: object) -> None:
        edits.append(text)

    reporter._edit_text = fake_edit  # type: ignore[method-assign]
    asyncio.run(reporter.report_error("获取原始链接", InvalidUrlError("链接格式无效")))
    assert len(edits) == 1
    assert "链接格式无效" in edits[0]


def test_dismiss_clears_message_reference_so_reporter_can_report_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ReusableMsg:
        def __init__(self, text: str) -> None:
            self.text = text
            self.deleted = False

        async def delete(self) -> None:
            self.deleted = True

        async def edit_text(self, text: str, **kwargs: object) -> None:
            raise AssertionError("must not edit a deleted status message")

    created: list[ReusableMsg] = []

    class FakeSender:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def text(self, text: str, **kwargs: object) -> ReusableMsg:
            msg = ReusableMsg(text)
            created.append(msg)
            return msg

    import plugins.parse.reporters as reporters_module

    monkeypatch.setattr(reporters_module, "MessageSender", FakeSender)
    reporter = make_reporter("https://example.com/1", ChatType.PRIVATE)
    old = ReusableMsg("等待解析完成...")
    reporter._msg = old  # type: ignore[assignment]
    asyncio.run(reporter.dismiss())
    assert reporter._msg is None
    asyncio.run(reporter.report("解 析 中..."))
    assert old.deleted is True
    assert reporter._msg is created[0]


def test_guest_error_visibility_follows_resolved_query_not_reply_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.guest import call_guest_parse

    class FakeSvc:
        def classify(self, text: str | None) -> object | None:
            return object() if text and "tiktok.com" in text else None

        def looks_like_facebook(self, text: str | None) -> bool:
            return bool(text and ("facebook.com" in text or "fb.watch" in text))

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
            return SettingsConfig(hide_error=False, keep_error_log=True)

    answered: list[object] = []

    class FakeResponder:
        def __init__(self, cli: object, query_id: str) -> None:
            self.answered = False

        async def answer(self, result: object, **kwargs: object) -> None:
            self.answered = True
            answered.append(result)

    async def fail_guest(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        guest_query_id="q",
        text="https://www.tiktok.com/@u/video/1",
        caption=None,
        reply_to_message=SimpleNamespace(text="https://fb.watch/abc/", caption=None),
    )
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.guest.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.guest.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.guest.SettingsService", FakeSettingsService)
    monkeypatch.setattr("plugins.parse.guest.ParseService", FakeSvc)
    monkeypatch.setattr("plugins.parse.guest._GuestResponder", FakeResponder)
    monkeypatch.setattr("plugins.parse.guest._guest_parse", fail_guest)
    monkeypatch.setattr("plugins.parse.guest._error_result", lambda _t, e: ("error", str(e)))
    asyncio.run(call_guest_parse(None, message))  # type: ignore[arg-type]
    assert answered == [("error", "boom")]


def test_passive_group_without_candidates_does_not_send_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.handlers import parse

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

        async def get_config(self, target: object) -> SettingsConfig:
            return SettingsConfig()

    class FakeSvc:
        def extract_candidate_urls(self, text: str, limit: int = 10) -> list[str]:
            return []

        def looks_like_facebook(self, text: str | None) -> bool:
            return False

    sent: list[str] = []

    class FakeSender:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def text(self, text: str) -> None:
            sent.append(text)

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        chat=SimpleNamespace(type=ChatType.SUPERGROUP, id=-1),
        text="hello",
        caption=None,
        command=None,
    )
    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.handlers.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.handlers.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.handlers.SettingsService", FakeSettingsService)
    monkeypatch.setattr("plugins.parse.handlers.get_config_target", lambda update: None)
    monkeypatch.setattr("plugins.parse.handlers.ParseService", FakeSvc)
    monkeypatch.setattr("plugins.parse.handlers.MessageSender", FakeSender)
    asyncio.run(parse(None, msg))  # type: ignore[arg-type]
    assert sent == []


def test_message_reporter_keeps_non_facebook_group_errors_visible() -> None:
    reporter = make_reporter("https://www.tiktok.com/@u/video/1", ChatType.SUPERGROUP)
    edits: list[str] = []

    async def fake_edit(text: str, **kwargs: object) -> None:
        edits.append(text)

    reporter._edit_text = fake_edit  # type: ignore[method-assign]
    asyncio.run(reporter.report_error("解析", ValueError("boom")))
    assert len(edits) == 1
    assert "boom" in edits[0]


def test_explicit_command_in_group_keeps_facebook_errors_visible() -> None:
    reporter = make_reporter("", ChatType.SUPERGROUP, command=["raw", "https://fb.watch/abc/"])
    edits: list[str] = []

    async def fake_edit(text: str, **kwargs: object) -> None:
        edits.append(text)

    reporter._edit_text = fake_edit  # type: ignore[method-assign]
    asyncio.run(reporter.report_error("获取原始链接", InvalidUrlError("链接格式无效")))
    assert len(edits) == 1


def test_inline_and_guest_suppress_facebook_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins.parse.guest import call_guest_parse
    from plugins.parse.inline import call_inline_parse, inline_result_download

    class FakeFailingFacebookSvc:
        def classify(self, text: str | None) -> object:
            return object()

        def looks_like_facebook(self, text: str | None) -> bool:
            return True

        async def get_raw_url(self, text: str) -> str:
            raise InvalidUrlError("链接格式无效")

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
            return SettingsConfig(hide_error=False)

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr("plugins.parse.inline.ParseService", FakeFailingFacebookSvc)
    monkeypatch.setattr("plugins.parse.inline.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.inline.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.inline.SettingsService", FakeSettingsService)

    inline_answers: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def inline_answer(*args: object, **kwargs: object) -> None:
        inline_answers.append((args, kwargs))

    iq = SimpleNamespace(from_user=SimpleNamespace(id=10), query="https://fb.watch/abc/", answer=inline_answer)
    asyncio.run(call_inline_parse(None, iq))  # type: ignore[arg-type]
    assert inline_answers == [(([],), {"cache_time": 1, "is_personal": True})]

    edited: list[object] = []
    cli = SimpleNamespace(edit_inline_text=lambda *a, **kw: edited.append((a, kw)))
    chosen = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        result_id="download_0",
        inline_message_id="mid",
        query="https://fb.watch/abc/",
    )
    asyncio.run(inline_result_download(cli, chosen))  # type: ignore[arg-type]
    assert edited == []

    guest_answers: list[object] = []

    class FakeResponder:
        def __init__(self, cli: object, query_id: str) -> None:
            self.answered = False

        async def answer(self, result: object, **kwargs: object) -> None:
            guest_answers.append(result)

    monkeypatch.setattr("plugins.parse.guest.ParseService", FakeFailingFacebookSvc)
    monkeypatch.setattr("plugins.parse.guest.get_session", FakeSession)
    monkeypatch.setattr("plugins.parse.guest.UserService", FakeUserService)
    monkeypatch.setattr("plugins.parse.guest.SettingsService", FakeSettingsService)
    monkeypatch.setattr("plugins.parse.guest._GuestResponder", FakeResponder)
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        guest_query_id="q",
        text="https://fb.watch/abc/",
        caption=None,
        reply_to_message=None,
    )
    asyncio.run(call_guest_parse(None, msg))  # type: ignore[arg-type]
    assert guest_answers == []


def test_dismiss_swallows_rpc_error_and_pipeline_runs_cleanup_even_if_reporter_raises() -> None:
    from pyrogram.errors import RPCError

    from services.pipeline import ParsePipeline

    class FailingDeleteMsg:
        async def delete(self) -> None:
            raise RPCError("message not found")

    reporter = make_reporter("https://fb.watch/abc/", ChatType.SUPERGROUP)
    reporter._msg = FailingDeleteMsg()  # type: ignore[assignment]
    asyncio.run(reporter.report_error("获取原始链接", InvalidUrlError("链接格式无效")))

    cleaned = False

    class ExplodingReporter:
        async def report(self, text: str) -> None:
            pass

        async def report_error(self, stage: str, error: Exception) -> None:
            raise RuntimeError("reporter boom")

        async def dismiss(self) -> None:
            pass

    async def boom() -> None:
        raise ValueError("step boom")

    def mark_cleaned() -> None:
        nonlocal cleaned
        cleaned = True

    pipeline = ParsePipeline("u", "u", ExplodingReporter(), singleflight=False, t=lambda s: s)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="reporter boom"):
        asyncio.run(pipeline._step("处理", boom, cleanup=mark_cleaned))
    assert cleaned is True
