import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from parsehub.errors import ParseHubError
from parsehub.utils.helpers import SecretCookie
from pyrogram.enums import ChatType as TgChatType
from pyrogram.errors import Forbidden, MediaInvalid
from pyrogram.types import BotCommand
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.base import Base
from db.models.chat import ChatType
from log import formatter
from plugins.helpers import COMMANDS
from plugins.parse import handlers as parse_handlers
from plugins.parse.context import ParseRequest
from plugins.parse.rich import rich_media_messages
from repo.cache import CacheRepo
from repo.chat import ChatRepo
from repo.forum_topic import ForumTopicRepo
from repo.settings import ParseMode, SettingsConfig, SettingsRepo
from repo.settings.repo import SettingsTarget
from repo.user import UserRepo
from services.cache import CacheEntry, CacheParseResult
from services.facebook_video import _build_ydl_opts, _YdlLogCapture
from services.pipeline import _inflight
from utils.media_processing_unit import MediaProcessingUnit


def test_ytdlp_inprocess_opts_disable_ambient_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    import yt_dlp
    from yt_dlp.networking import Request

    monkeypatch.setenv("HTTP_PROXY", "http://u:p@ambient:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://u:p@ambient:8080")
    opts = _build_ydl_opts(cookie_file=None, proxy=None, log_capture=_YdlLogCapture())
    assert opts["proxy"] == ""
    with yt_dlp.YoutubeDL(opts) as ydl:
        handlers = ydl._request_director._get_handlers(Request("https://example.com"))
        assert handlers
        assert all(handler.proxies == {"all": None} for handler in handlers)


def test_log_formatter_redacts_unconfigured_exception_cookie() -> None:
    cookie = "c_user=88888; xs=unconfigured_test_secret_value"
    error = ParseHubError(f"failed with {cookie}", cookie=SecretCookie(cookie))
    try:
        raise error
    except ParseHubError:
        exc_info = sys.exc_info()
    record: dict[str, object] = {
        "extra": {},
        "message": f"oops {cookie}",
        "exception": exc_info,
    }
    formatter(record)
    rendered = str(record["message"])
    assert "unconfigured_test_secret_value" not in rendered
    assert "88888" not in rendered


def test_settings_repo_migrate_terminates_and_get_raw_config_runs_migration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migrate.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)

        async with maker() as session:
            user = await UserRepo(session).get_or_create(1001)
            target = SettingsTarget.user(user.id)
            await SettingsRepo(session).patch_config(target, hide_title=False)
            await session.commit()

        monkeypatch.setattr("repo.settings.repo.CURRENT_SCHEMA_VERSION", 3)
        monkeypatch.setattr(
            "repo.settings.repo.REGISTRY",
            {
                1: lambda cfg: {**cfg, "v2_flag": True},
                2: lambda cfg: {**cfg, "v3_flag": True},
            },
        )
        async with maker() as session:
            user = await UserRepo(session).get_or_create(1001)
            target = SettingsTarget.user(user.id)
            raw = await SettingsRepo(session).get_raw_config(target)
            row = await SettingsRepo(session).get(target)
            await session.commit()
            assert raw["v2_flag"] is True
            assert raw["v3_flag"] is True
            assert row is not None and row.schema_version == 3

        await engine.dispose()

    asyncio.run(scenario())


def test_db_repos_handle_concurrent_inserts_and_stale_cache_eviction(tmp_path: Path) -> None:
    from db.engine import configure_sqlite_engine

    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'concurrent.db'}")
        configure_sqlite_engine(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)

        async def ensure_user() -> int:
            async with maker() as s:
                u = await UserRepo(s).get_or_create(42)
                await s.commit()
                return u.id

        async def ensure_chat_and_topic() -> tuple[int, int]:
            async with maker() as s:
                c = await ChatRepo(s).get_or_create(-10042, ChatType.GROUP)
                t = await ForumTopicRepo(s).get_or_create(c.id, 7)
                await s.commit()
                return c.id, t.id

        async def upsert_cache(idx: int) -> None:
            async with maker() as s:
                await CacheRepo(s).upsert(
                    key="same_key",
                    url="https://example.com/v",
                    entry_json={"v": idx},
                    accessed_at=datetime.now(UTC),
                )
                await s.commit()

        user_ids = await asyncio.gather(*(ensure_user() for _ in range(5)))
        assert len(set(user_ids)) == 1

        ct_pairs = await asyncio.gather(*(ensure_chat_and_topic() for _ in range(5)))
        assert len(set(ct_pairs)) == 1

        await asyncio.gather(*(upsert_cache(i) for i in range(5)))

        now = datetime.now(UTC)
        async with maker() as s:
            repo = CacheRepo(s)
            await repo.upsert(key="old1", url="u1", entry_json={}, accessed_at=now - timedelta(days=10))
            await repo.upsert(key="old2", url="u2", entry_json={}, accessed_at=now - timedelta(days=8))
            await repo.upsert(key="fresh", url="u3", entry_json={}, accessed_at=now)
            await s.commit()

        async with maker() as s:
            repo = CacheRepo(s)
            removed_stale = await repo.remove_stale(now - timedelta(days=7))
            removed_oldest = await repo.remove_oldest(1)
            remaining = await repo.count()
            await s.commit()
            assert removed_stale == 2
            assert removed_oldest == 1
            assert remaining == 1

        await engine.dispose()

    asyncio.run(scenario())


def test_configured_sqlite_engine_rolls_back_released_savepoint(tmp_path: Path) -> None:
    from db.engine import configure_sqlite_engine

    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'savepoint.db'}")
        configure_sqlite_engine(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)

        with pytest.raises(RuntimeError, match="force rollback"):
            async with maker() as session:
                async with session.begin():
                    await UserRepo(session).get_or_create(42)
                    raise RuntimeError("force rollback")

        async with maker() as session:
            assert await UserRepo(session).get_by_tg_user_id(42) is None

        await engine.dispose()

    asyncio.run(scenario())


def test_settings_repo_concurrent_first_patch_keeps_both_fields(tmp_path: Path) -> None:
    from db.engine import configure_sqlite_engine

    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings_race.db'}")
        configure_sqlite_engine(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with maker() as s:
            user = await UserRepo(s).get_or_create(77)
            await s.commit()
            target = SettingsTarget.user(user.id)

        async def patch_one(field: str, value: Any) -> None:
            async with maker() as s:
                await SettingsRepo(s).patch_config(target, **{field: value})
                await s.commit()

        await asyncio.gather(
            patch_one("hide_title", False),
            patch_one("nopreview", True),
        )
        await asyncio.gather(
            patch_one("hide_desc", False),
            patch_one("reply_msg", True),
        )
        async with maker() as s:
            raw = await SettingsRepo(s).get_raw_config(target)
        assert raw.get("hide_title") is False
        assert raw.get("nopreview") is True
        assert raw.get("hide_desc") is False
        assert raw.get("reply_msg") is True
        await engine.dispose()

    asyncio.run(scenario())


def test_settings_repo_retries_stale_data_error_on_overlapping_update(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stale.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with maker() as s:
            user = await UserRepo(s).get_or_create(88)
            target = SettingsTarget.user(user.id)
            await SettingsRepo(s).patch_config(target, hide_title=False)
            await s.commit()

        # Pre-load the row in session 1, commit a bump in session 2, then patch via session 1
        async with maker() as s1:
            repo1 = SettingsRepo(s1)
            loaded = await repo1.get(target)
            assert loaded is not None

            async with maker() as s2:
                await SettingsRepo(s2).patch_config(target, nopreview=True)
                await s2.commit()

            await repo1.patch_config(target, reply_msg=True)
            await s1.commit()

        async with maker() as s:
            raw = await SettingsRepo(s).get_raw_config(target)
        assert raw.get("hide_title") is False
        assert raw.get("nopreview") is True
        assert raw.get("reply_msg") is True
        await engine.dispose()

    asyncio.run(scenario())


def test_raw_and_zip_failure_do_not_delete_original_message(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[int] = []

    class FakeMsg:
        id = 10
        from_user = SimpleNamespace(id=1)
        chat = SimpleNamespace(id=1, type=TgChatType.PRIVATE)
        command = ["raw", "https://www.tiktok.com/@u/video/1"]
        text = "/raw https://www.tiktok.com/@u/video/1"
        caption = None

        async def delete(self) -> None:
            deleted.append(self.id)

    class FakeSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            return url

    class FakePipeline:
        waited = False

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "FakePipeline":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            return SimpleNamespace(
                parse_result=SimpleNamespace(title="t", content="c", media=[], raw_url="https://www.tiktok.com/@u/video/1"),
                processed_list=[object()],
                output_dir=None,
            )

    async def fail_send(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[1], admin_ids=[]))
    monkeypatch.setattr(parse_handlers, "ParseService", FakeSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)
    monkeypatch.setattr(parse_handlers, "send_raw", fail_send)
    monkeypatch.setattr(parse_handlers, "send_zip", fail_send)

    for mode in (ParseMode.RAW, ParseMode.ZIP):
        req = ParseRequest(
            cli=None,  # type: ignore[arg-type]
            msg=FakeMsg(),  # type: ignore[arg-type]
            url="https://www.tiktok.com/@u/video/1",
            mode=mode,
            config=SettingsConfig(auto_delete_url=True),
            t_=lambda s: s,  # type: ignore[arg-type]
            delete_share_url_msg=True,
        )
        async def _invoke(r: ParseRequest = req) -> bool:
            return await parse_handlers._handle_parse_request(r)

        ok = asyncio.run(_invoke())
        assert ok is False
    assert deleted == []


def test_multi_url_batch_deletes_once_only_when_all_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[int] = []

    class FakeMsg:
        id = 77
        chat = SimpleNamespace(id=1)

        async def delete(self) -> None:
            deleted.append(self.id)

    outcomes = [True, False]

    async def fake_req(req: ParseRequest) -> bool:
        return outcomes.pop(0)

    monkeypatch.setattr(parse_handlers, "_handle_parse_request", fake_req)
    msg = FakeMsg()
    reqs = [SimpleNamespace(), SimpleNamespace()]
    asyncio.run(parse_handlers._handle_parse_batch(reqs, msg, delete_on_success=True))  # type: ignore[arg-type]
    assert deleted == []

    outcomes = [True, True]
    asyncio.run(parse_handlers._handle_parse_batch(reqs, msg, delete_on_success=True))  # type: ignore[arg-type]
    assert deleted == [77]

    # Unexpected exception in one URL must not abort sibling URLs or delete message
    completed: list[int] = []

    async def exploding_then_ok(req: Any) -> bool:
        if req.idx == 0:
            raise RuntimeError("boom")
        completed.append(req.idx)
        return True

    deleted.clear()
    monkeypatch.setattr(parse_handlers, "_handle_parse_request", exploding_then_ok)
    asyncio.run(
        parse_handlers._handle_parse_batch(
            [SimpleNamespace(idx=0), SimpleNamespace(idx=1)],  # type: ignore[list-item]
            msg,  # type: ignore[arg-type]
            delete_on_success=True,
        )
    )
    assert completed == [1]
    assert deleted == []


def test_broken_persistent_cache_is_evicted_and_falls_back_to_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[str] = []
    pipeline_runs = 0
    sent_text: list[str] = []

    class FakeCache:
        async def get(self, key: str) -> CacheEntry:
            return CacheEntry(parse_result=CacheParseResult(title="t", content="c"))

        async def remove(self, key: str) -> None:
            removed.append(key)

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

    class FakeSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            return url

    class FakePipeline:
        waited = False

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "FakePipeline":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> Any:
            nonlocal pipeline_runs
            pipeline_runs += 1
            return SimpleNamespace(
                parse_result=SimpleNamespace(title="t", content="c", media=[], raw_url="https://example.com/1"),
                processed_list=[],
                output_dir=None,
            )

    class FakeSender:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def typing(self) -> None:
            pass

        async def text_no_preview(self, text: str, **kwargs: Any) -> None:
            sent_text.append(text)

    async def fail_cached(*args: Any, **kwargs: Any) -> None:
        raise MediaInvalid("FILE_REFERENCE_EXPIRED")

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[1], admin_ids=[]))
    monkeypatch.setattr(parse_handlers, "persistent_cache", FakeCache())
    monkeypatch.setattr(parse_handlers, "ParseService", FakeSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)
    monkeypatch.setattr(parse_handlers, "MessageSender", FakeSender)
    monkeypatch.setattr(parse_handlers, "send_cached", fail_cached)

    msg = SimpleNamespace(
        id=1,
        from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(id=1, type=TgChatType.PRIVATE),
        command=None,
    )
    req = ParseRequest(
        cli=None,  # type: ignore[arg-type]
        msg=msg,  # type: ignore[arg-type]
        url="https://example.com/1",
        mode=ParseMode.PREVIEW,
        config=SettingsConfig(),
        t_=lambda s: s,  # type: ignore[arg-type]
    )
    assert asyncio.run(parse_handlers.handle_parse(req)) is True
    assert removed == ["1:https://example.com/1"]
    assert pipeline_runs == 1
    assert len(sent_text) == 1

    # Forbidden must NOT evict cache or retry pipeline
    removed.clear()
    pipeline_runs = 0

    async def forbid_cached(*args: Any, **kwargs: Any) -> None:
        raise Forbidden("bot blocked")

    monkeypatch.setattr(parse_handlers, "send_cached", forbid_cached)
    assert asyncio.run(parse_handlers.handle_parse(req)) is False
    assert removed == []
    assert pipeline_runs == 0

    # Transient send errors must NOT evict cache or re-send media
    removed.clear()
    pipeline_runs = 0

    async def transient_cached(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError("network blip")

    monkeypatch.setattr(parse_handlers, "send_cached", transient_cached)
    assert asyncio.run(parse_handlers.handle_parse(req)) is False
    assert removed == []
    assert pipeline_runs == 0


def test_singleflight_waiter_does_not_re_resolve_url_on_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    _inflight.clear()
    resolve_calls = 0
    pipeline_calls = 0

    class FakeCache:
        async def get(self, key: str) -> None:
            return None

        async def set(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def remove(self, key: str) -> None:
            pass

    class FakeSvc:
        def is_facebook(self, url: str | None) -> bool:
            return False

        async def get_raw_url(self, url: str) -> str:
            nonlocal resolve_calls
            resolve_calls += 1
            return url

    class FakePipeline:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.waited = pipeline_calls == 0

        def __enter__(self) -> "FakePipeline":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        async def run(self) -> None:
            nonlocal pipeline_calls
            pipeline_calls += 1
            return None

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[1], admin_ids=[]))
    monkeypatch.setattr(parse_handlers, "persistent_cache", FakeCache())
    monkeypatch.setattr(parse_handlers, "ParseService", FakeSvc)
    monkeypatch.setattr(parse_handlers, "ParsePipeline", FakePipeline)

    msg = SimpleNamespace(
        id=1,
        from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(id=1, type=TgChatType.PRIVATE),
        command=None,
    )
    req = ParseRequest(
        cli=None,  # type: ignore[arg-type]
        msg=msg,  # type: ignore[arg-type]
        url="https://example.com/1",
        mode=ParseMode.PREVIEW,
        config=SettingsConfig(),
        t_=lambda s: s,  # type: ignore[arg-type]
    )
    assert asyncio.run(parse_handlers.handle_parse(req)) is False
    assert resolve_calls == 1
    assert pipeline_calls == 2


def test_media_processing_remux_checks_exit_code_and_split_video_advances(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mpu = MediaProcessingUnit(output_dir=tmp_path / "out", logger=lambda *_: None)
    src = tmp_path / "clip.webm"
    src.write_bytes(b"fake")

    class FailProc:
        returncode = 1

        def __init__(self) -> None:
            self._stderr = [b"Invalid mux"]
            self.stderr = self

        async def read(self, size: int) -> bytes:
            return self._stderr.pop(0) if self._stderr else b""

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return 1

    async def fake_fail_exec(*cmd: str, **kwargs: Any) -> FailProc:
        return FailProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_fail_exec)
    with pytest.raises(RuntimeError, match="ffmpeg"):
        asyncio.run(mpu.remux_to_mp4(src))
    assert not (tmp_path / "out" / "clip_remux.mp4").exists()

    # split_video with 1s chunks and keep_sec=1.0 must strictly advance and never loop infinitely
    created: list[Path] = []

    class OkProc:
        returncode = 0

        def __init__(self) -> None:
            self._stderr: list[bytes] = []
            self.stderr = self

        async def read(self, size: int) -> bytes:
            return self._stderr.pop(0) if self._stderr else b""

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return 0

    async def fake_ok_exec(*cmd: str, **kwargs: Any) -> OkProc:
        out = Path(cmd[-1])
        out.write_bytes(b"chunk")
        created.append(out)
        return OkProc()

    async def fake_duration(path: Path) -> float:
        return 3.0 if path == src else 1.0

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_ok_exec)
    monkeypatch.setattr(MediaProcessingUnit, "get_duration", staticmethod(fake_duration))
    parts, _ = asyncio.run(mpu.split_video(src, tmp_path / "out", size_limit=100, keep_sec=1.0))
    assert len(parts) == 3
    assert len(created) == 3

    # A failed probe or zero-duration segment after part 1 must abort and clean up instead of truncating
    probe_calls = 0

    async def failing_second_duration(path: Path) -> float:
        nonlocal probe_calls
        if path == src:
            return 3.0
        probe_calls += 1
        return 1.0 if probe_calls == 1 else 0.0

    monkeypatch.setattr(MediaProcessingUnit, "get_duration", staticmethod(failing_second_duration))
    with pytest.raises(RuntimeError, match="时长无效"):
        asyncio.run(mpu.split_video(src, tmp_path / "out_fail", size_limit=100, keep_sec=1.0))
    assert not (tmp_path / "out_fail" / "clip_split").exists()


def test_facebook_download_cancellation_during_metadata_read_cleans_output_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from services.facebook_video import FacebookVideoParseResult

    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/456", title="T")
    output_dir = tmp_path / "fb_cancel_meta"

    async def ok_download(
        url: str,
        *,
        output_dir: Path,
        cookie: Any,
        proxy: str | None,
        connections: int,
        info_dict: dict[str, Any] | None,
        timeout: float,
        on_progress: Any = None,
    ) -> None:
        (output_dir / "video.mp4").write_bytes(b"video bytes")

    async def cancel_to_thread(*args: Any, **kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr("services.facebook_video._download_facebook_video", ok_download)
    monkeypatch.setattr("services.facebook_video.asyncio.to_thread", cancel_to_thread)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(result._do_download(output_dir=output_dir))
    assert not output_dir.exists()


def test_bot_set_menu_skips_when_default_en_us_commands_match() -> None:
    from bot import Bot
    from i18n import ISO639_MAP

    set_calls: list[Any] = []

    class FakeBot:
        cfg = SimpleNamespace(language="en-us")

        async def get_bot_commands(self, language_code: str = "") -> list[BotCommand]:
            locale = "en-us" if language_code == "" else ISO639_MAP[language_code]
            return [BotCommand(command=k, description=str(v[locale])) for k, v in COMMANDS.items()]

        async def set_bot_commands(self, *args: Any, **kwargs: Any) -> None:
            set_calls.append((args, kwargs))

    asyncio.run(Bot.set_menu(FakeBot()))  # type: ignore[arg-type]
    assert set_calls == []


def test_bot_set_menu_updates_stale_non_default_language_when_default_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot import Bot
    from i18n import ISO639_MAP

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("bot.asyncio.sleep", no_sleep)
    set_langs: list[str] = []

    class FakeBot:
        cfg = SimpleNamespace(language="en-us")

        async def get_bot_commands(self, language_code: str = "") -> list[BotCommand]:
            if language_code == "vi":
                return []
            if language_code == "ja":
                return [BotCommand(command="start", description="stale")]
            locale = "en-us" if language_code == "" else ISO639_MAP[language_code]
            return [BotCommand(command=k, description=str(v[locale])) for k, v in COMMANDS.items()]

        async def set_bot_commands(self, commands: list[BotCommand], language_code: str = "") -> None:
            set_langs.append(language_code)

    asyncio.run(Bot.set_menu(FakeBot()))  # type: ignore[arg-type]
    assert set(set_langs) == {"vi", "ja"}


def test_lang_callback_validates_locale_and_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugins import lang as lang_mod

    answers: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    edits: list[str] = []
    set_calls: list[tuple[int, str]] = []

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    class FakeUserService:
        def __init__(self, session: object) -> None:
            pass

        async def set_lang(self, user_id: int, code: str) -> SimpleNamespace:
            set_calls.append((user_id, code))
            return SimpleNamespace(language_code=code)

    async def answer(*args: Any, **kwargs: Any) -> None:
        answers.append((args, kwargs))

    async def edit(text: str) -> None:
        edits.append(text)

    monkeypatch.setattr("core.access.bs", SimpleNamespace(allowed_user_ids=[10], admin_ids=[]))
    monkeypatch.setattr(lang_mod, "get_session", FakeSession)
    monkeypatch.setattr(lang_mod, "UserService", FakeUserService)

    bad_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        data="lang|10|invalid-locale",
        message=SimpleNamespace(edit=edit),
        answer=answer,
    )
    asyncio.run(lang_mod.selected_lang(None, bad_cq))  # type: ignore[arg-type]
    assert set_calls == []
    assert edits == []
    assert len(answers) == 1

    ok_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=10),
        data="lang|10|en-us",
        message=SimpleNamespace(edit=edit),
        answer=answer,
    )
    asyncio.run(lang_mod.selected_lang(None, ok_cq))  # type: ignore[arg-type]
    assert set_calls == [(10, "en-us")]
    assert len(edits) == 1
    assert len(answers) == 2


def test_rich_media_messages_localizes_fold_label() -> None:
    from pyrogram.types import InputMediaPhoto, InputRichBlock, InputRichBlockDetails, InputRichBlockPhoto

    from i18n import t_

    blocks: list[InputRichBlock] = [InputRichBlockPhoto(InputMediaPhoto(f"p{i}")) for i in range(11)]
    messages = rich_media_messages(blocks, [], slideshow=False, limit=50, _t=t_["en-us"])
    assert messages[0].blocks is not None
    details = messages[0].blocks[0]
    assert isinstance(details, InputRichBlockDetails)
    assert str(details.summary) == "Expand media (11)"


def test_ttl_cache_stop_cleanup_cancels_and_can_restart() -> None:
    from services.cache import TTLCache

    async def scenario() -> None:
        cache = TTLCache(cleanup_interval=60)
        cache.start_cleanup()
        first = cache._cleanup_task
        assert first is not None
        await cache.stop_cleanup()
        assert first.done()
        assert cache._cleanup_task is None

        cache.start_cleanup()
        second = cache._cleanup_task
        assert second is not None and second is not first
        await cache.stop_cleanup()
        assert second.done()

    asyncio.run(scenario())


def test_platforms_config_save_posix_atomic_0600_and_ebusy_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import errno
    import os

    from core.platform_config import PlatformsConfig

    target = tmp_path / "nested" / "platform_config.yaml"
    cfg = PlatformsConfig.from_data({"platforms": {"facebook": {"cookies": ["c_user=1; xs=secret_val"]}}})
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
    assert opened_path.name.startswith(".platform_config.yaml.") and opened_path.name.endswith(".tmp")
    assert flags == (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0))
    assert mode == 0o600
    assert target.exists() and not opened_path.exists()

    # EBUSY fallback preserves 0o600
    calls.clear()

    def busy_replace(src: Path | str, dst: Path | str) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", busy_replace)
    cfg.save(target)
    assert len(calls) == 2
    assert calls[1][0].as_posix() == target.as_posix()
    assert calls[1][1] == (os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    assert calls[1][2] == 0o600
    assert "xs=secret_val" in target.read_text(encoding="utf-8")


def test_platforms_config_rejects_non_mapping_platforms_and_invalid_utf8(tmp_path: Path) -> None:
    from core.platform_config import PlatformConfigError, PlatformsConfig

    for bad_platforms in (["youtube"], [], "youtube", 123):
        with pytest.raises(PlatformConfigError):
            PlatformsConfig.from_data({"platforms": bad_platforms})

    bad_file = tmp_path / "platform_config.yaml"
    bad_file.write_bytes(b"platforms:\n  facebook:\n    cookies:\n      - xs=top-secret-cookie\xff\xfe\n")
    with pytest.raises(PlatformConfigError) as exc_info:
        PlatformsConfig.read_file(bad_file)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "top-secret-cookie" not in str(exc_info.value)

    # YAMLError & ValidationError must also drop __cause__ / __context__
    bad_yaml = "platforms:\n  facebook:\n    cookies: [xs=secret-yaml-cookie\n"
    bad_file.write_text(bad_yaml, encoding="utf-8")
    for call in (lambda: PlatformsConfig.read_file(bad_file), lambda: PlatformsConfig.parse_text(bad_yaml)):
        with pytest.raises(PlatformConfigError) as yaml_exc:
            call()
        assert yaml_exc.value.__cause__ is None
        assert yaml_exc.value.__context__ is None
        assert "secret-yaml-cookie" not in str(yaml_exc.value)

    for snippet_yaml, secret in (
        ('platforms:\n  facebook:\n    cookies:\n- "sessionid=SUPERSECRET111111" junk\n', "SUPERSECRET111111"),
        ('platforms:\n  facebook:\n    cookies: "sessionid=SUPERSECRET444444; ds=1" junk\n', "SUPERSECRET444444"),
    ):
        bad_file.write_text(snippet_yaml, encoding="utf-8")
        calls = (
            lambda y=snippet_yaml: PlatformsConfig.read_file(bad_file),
            lambda y=snippet_yaml: PlatformsConfig.parse_text(y),
        )
        for call in calls:
            with pytest.raises(PlatformConfigError) as snippet_exc:
                call()
            assert secret not in str(snippet_exc.value)
            assert snippet_exc.value.__cause__ is None

    with pytest.raises(PlatformConfigError) as val_exc:
        PlatformsConfig.from_data({"platforms": {"facebook": {"cookies": ["xs=val-secret"], "unknown_key": 1}}})
    assert val_exc.value.__cause__ is None
    assert val_exc.value.__context__ is None
    assert "val-secret" not in str(val_exc.value)

    with pytest.raises(PlatformConfigError) as top_exc:
        PlatformsConfig.from_data(
            {"default_parser_proxies": ["not-a-url"], "platforms": {"facebook": {"cookies": ["xs=top-secret"]}}}
        )
    assert top_exc.value.__cause__ is None
    assert top_exc.value.__context__ is None
    assert "top-secret" not in str(top_exc.value)


def test_platforms_config_save_posix_skips_path_chmod_and_nt_cleans_failed_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    from core.platform_config import PlatformsConfig

    target = tmp_path / "platform_config.yaml"
    cfg = PlatformsConfig.from_data({"platforms": {"facebook": {"cookies": ["c_user=1; xs=secret_val"]}}})

    chmod_calls: list[Path] = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "chmod", lambda p, mode: chmod_calls.append(Path(p)))
    cfg.save(target)
    assert chmod_calls == []

    # Windows failed write cleans up partial .tmp file
    monkeypatch.setattr(os, "name", "nt")
    nt_target = tmp_path / "nt_fail" / "platform_config.yaml"
    real_write_text = Path.write_text

    def fail_after_create(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        real_write_text(self, "partial-secret", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", fail_after_create)
    with pytest.raises(OSError, match="disk full"):
        cfg.save(nt_target)
    assert list(nt_target.parent.glob("*.tmp")) == []


def test_process_video_passthrough_retag_and_av1_nvenc_cpu_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mpu = MediaProcessingUnit(output_dir=tmp_path / "out", logger=lambda *_: None)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"0" * 128)

    ffmpeg_cmds: list[tuple[str, ...]] = []

    async def no_ffmpeg(*cmd: str, timeout: float = 600) -> None:
        ffmpeg_cmds.append(cmd)
        raise AssertionError(f"ffmpeg should not run: {cmd}")

    # 1. Compatible H.264 8-bit + AAC MP4 passes through untouched.
    async def probe_h264(_path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "bits_per_raw_sample": "8",
                },
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
            ],
        }

    monkeypatch.setattr(MediaProcessingUnit, "probe_video", staticmethod(probe_h264))
    monkeypatch.setattr(MediaProcessingUnit, "_run_ffmpeg", staticmethod(no_ffmpeg))
    res_h264 = asyncio.run(mpu.process_video(src))
    assert res_h264.output_paths == [src]

    # 2. Compatible HEVC hvc1 + AAC MP4 passes through untouched.
    async def probe_hevc_hvc1(_path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "codec_tag_string": "hvc1",
                    "pix_fmt": "yuv420p",
                },
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
            ],
        }

    monkeypatch.setattr(MediaProcessingUnit, "probe_video", staticmethod(probe_hevc_hvc1))
    res_hevc = asyncio.run(mpu.process_video(src))
    assert res_hevc.output_paths == [src]

    # 3. HEVC hev1 MP4 stream-copies with -tag:v hvc1 (no re-encode).
    async def probe_hevc_hev1(_path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "codec_tag_string": "hev1",
                    "pix_fmt": "yuv420p",
                },
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
            ],
        }

    async def ok_ffmpeg(*cmd: str, timeout: float = 600) -> None:
        ffmpeg_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"mp4-out")

    monkeypatch.setattr(MediaProcessingUnit, "probe_video", staticmethod(probe_hevc_hev1))
    monkeypatch.setattr(MediaProcessingUnit, "_run_ffmpeg", staticmethod(ok_ffmpeg))
    res_retag = asyncio.run(mpu.process_video(src))
    assert len(res_retag.output_paths) == 1
    assert res_retag.output_paths[0].parent == tmp_path / "out"
    assert res_retag.output_paths[0].name.startswith("clip_") and res_retag.output_paths[0].name.endswith("_compat.mp4")
    assert "-c:v" in ffmpeg_cmds[-1] and "copy" in ffmpeg_cmds[-1]
    assert "-tag:v" in ffmpeg_cmds[-1] and "hvc1" in ffmpeg_cmds[-1]

    # Concurrent calls on identical stems must write to distinct output paths.
    res_retag_2 = asyncio.run(mpu.process_video(src))
    assert res_retag_2.output_paths[0] != res_retag.output_paths[0]

    # 4. AV1 + AAC MP4 tries hevc_nvenc p4 cq 26 first (with audio copy) and falls back to libx264 CPU on failure.
    async def probe_av1(_path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "av1",
                    "codec_tag_string": "av01",
                    "pix_fmt": "yuv420p",
                },
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
            ],
        }

    ffmpeg_cmds.clear()

    async def nvenc_fail_then_cpu_ok(*cmd: str, timeout: float = 600) -> None:
        ffmpeg_cmds.append(cmd)
        out = Path(cmd[-1])
        if "hevc_nvenc" in cmd:
            out.write_bytes(b"partial")
            raise RuntimeError("ffmpeg 失败 (code=1): Cannot load libcuda.so.1")
        out.write_bytes(b"cpu-h264-out")

    monkeypatch.setattr(MediaProcessingUnit, "probe_video", staticmethod(probe_av1))
    monkeypatch.setattr(MediaProcessingUnit, "_run_ffmpeg", staticmethod(nvenc_fail_then_cpu_ok))
    res_av1 = asyncio.run(mpu.process_video(src))
    assert len(res_av1.output_paths) == 1
    assert res_av1.output_paths[0].name.startswith("clip_") and res_av1.output_paths[0].name.endswith("_compat.mp4")
    assert res_av1.output_paths[0].read_bytes() == b"cpu-h264-out"
    assert len(ffmpeg_cmds) == 2
    assert "hevc_nvenc" in ffmpeg_cmds[0] and "p4" in ffmpeg_cmds[0] and "26" in ffmpeg_cmds[0]
    assert "hvc1" in ffmpeg_cmds[0] and "-c:a" in ffmpeg_cmds[0] and "copy" in ffmpeg_cmds[0]
    assert "libx264" in ffmpeg_cmds[1] and "veryfast" in ffmpeg_cmds[1] and "20" in ffmpeg_cmds[1]
    assert "-c:a" in ffmpeg_cmds[1] and "aac" in ffmpeg_cmds[1]

    # 5. TimeoutError on NVENC is not swallowed into CPU fallback and cleans up output.
    ffmpeg_cmds.clear()

    async def nvenc_timeout(*cmd: str, timeout: float = 600) -> None:
        ffmpeg_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"partial")
        raise TimeoutError("ffmpeg 超时 (>600s)")

    monkeypatch.setattr(MediaProcessingUnit, "_run_ffmpeg", staticmethod(nvenc_timeout))
    with pytest.raises(TimeoutError, match="超时"):
        asyncio.run(mpu.process_video(src))
    assert len(ffmpeg_cmds) == 1
    assert not list((tmp_path / "out").glob(Path(ffmpeg_cmds[0][-1]).name))
