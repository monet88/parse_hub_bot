import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from parsehub import DownloadResult, Platform
from parsehub.errors import ContentUnavailableError, DownloadError, LoginRequiredError, ParseError, UnsupportedError
from parsehub.types import VideoFile
from parsehub.utils.helpers import SecretCookie
from parsehub.utils.media_info import MediaInfo
from pydantic import SecretStr
from yt_dlp.cookies import YoutubeDLCookieJar

from core.platform_config import MaskedSecretStr
from services import ParseService
from services.cookie_health import CookieHealth
from services.facebook_video import (
    FacebookVideoParseResult,
    _int_value,
    _normalized_cookie_pairs,
    _terminate_process_tree,
    _write_cookie_file,
    parse_facebook_video,
)
from services.pipeline import ParsePipeline

COOKIE = "c_user=100000000000001; xs=secretvalue123"
PROXY = "http://alice:proxypass@proxy.example:8080"


class FakeProc:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, hang: bool = False) -> None:
        self.returncode: int | None = None
        self._stdout = stdout
        self._stderr = stderr
        self._returncode = returncode
        self._hang = hang
        self.pid = None
        self.killed = False
        self.waited = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.Event().wait()
        self.returncode = self._returncode
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        self.waited = True
        if self.returncode is None:
            self.returncode = -9
        return self.returncode


def direct_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "_type": "video",
        "title": "My Reel",
        "description": "desc",
        "thumbnail": "https://cdn.example/thumb.jpg",
        "width": 720,
        "height": 1280,
        "duration": 12.7,
        "formats": [{"format_id": "hd", "ext": "mp4", "vcodec": "h264"}],
    }
    payload.update(overrides)
    return payload


def patch_metadata(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str, stderr: str = ""
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_run(args: list[str], url: str, *, cookie: str | None, timeout: float) -> tuple[int, str, str]:
        calls.append({"args": args, "url": url, "cookie": cookie, "timeout": timeout})
        return returncode, stdout, stderr

    monkeypatch.setattr("services.facebook_video._run_ytdlp", fake_run)
    return calls


def test_metadata_command_materializes_cookie_file_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    created: dict[str, Any] = {}

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProc:
        captured["args"] = args
        captured["kwargs"] = kwargs
        idx = args.index("--cookies")
        path = Path(args[idx + 1])
        created["path"] = path
        created["dir"] = path.parent
        created["content"] = path.read_text(encoding="utf-8")
        created["existed"] = path.exists()
        return FakeProc(stdout=json.dumps(direct_payload()).encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    canonical = "https://www.facebook.com/watch/?v=1"
    result = asyncio.run(parse_facebook_video(canonical, cookie=f"Cookie: {COOKIE}", proxy=PROXY))
    args = captured["args"]
    assert list(args[:3]) == [sys.executable, "-m", "yt_dlp"]
    assert "--ignore-config" in args
    assert "--dump-single-json" in args
    assert "--skip-download" in args
    assert "--no-playlist" not in args
    assert "--proxy" in args and args[args.index("--proxy") + 1] == PROXY
    assert args[-2] == "--"
    assert args[-1] == canonical
    assert COOKIE not in " ".join(args)
    assert created["existed"] is True
    assert created["content"].splitlines()[0] == "# Netscape HTTP Cookie File"
    assert ".facebook.com\tTRUE\t/\tTRUE\t0\tc_user\t100000000000001" in created["content"]
    assert ".facebook.com\tTRUE\t/\tTRUE\t0\txs\tsecretvalue123" in created["content"]
    assert not created["dir"].exists()
    assert result.platform is Platform.FACEBOOK
    assert result.raw_url == canonical
    assert result.title == "My Reel"
    assert result.content == "desc"
    assert result.media.width == 720
    assert result.media.height == 1280
    assert result.media.duration == 12
    assert result.media.thumb_url == "https://cdn.example/thumb.jpg"
    assert isinstance(result.selected_cookie, SecretStr)
    assert result.selected_cookie.get_secret_value() == f"Cookie: {COOKIE}"
    assert "secretvalue123" not in repr(result)
    assert "secretvalue123" not in json.dumps(result.to_dict())


@pytest.mark.parametrize(
    "cookie",
    [
        "c_user=1; xs=2",
        "Cookie: c_user=1; xs=2",
        '{"c_user":"1","xs":"2"}',
        {"c_user": "1", "xs": "2"},
    ],
)
def test_normalized_cookie_formats(cookie: Any) -> None:
    pairs = _normalized_cookie_pairs(cookie)
    assert pairs == {"c_user": "1", "xs": "2"}


def test_cookie_fields_strip_control_characters() -> None:
    pairs = _normalized_cookie_pairs("c_user=12\n34; xs=ab\tcd\r")
    assert pairs == {"c_user": "1234", "xs": "abcd"}


def test_direct_video_payload_returns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = patch_metadata(monkeypatch, 0, json.dumps(direct_payload()))
    canonical = "https://www.facebook.com/reel/123"
    result = asyncio.run(parse_facebook_video(canonical, cookie=COOKIE, proxy=PROXY))
    assert result.download_url == canonical
    assert calls[0]["url"] == canonical
    assert calls[0]["cookie"] == COOKIE
    assert calls[0]["args"][:2] == ["--no-warnings", "--no-progress"]


def test_metadata_prefers_direct_hd_url(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = direct_payload(
        formats=[
            {"format_id": "sd", "ext": "mp4", "vcodec": "h264", "url": "https://cdn.example/sd.mp4"},
            {"format_id": "hd", "ext": "mp4", "vcodec": "h264", "url": "https://cdn.example/hd.mp4"},
        ]
    )
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    result = asyncio.run(parse_facebook_video("https://www.facebook.com/reel/123"))
    assert result.direct_url == "https://cdn.example/hd.mp4"


def test_non_reel_playlist_with_two_entries_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "_type": "playlist",
        "entries": [
            {"formats": [{"ext": "mp4", "vcodec": "h264"}]},
            {"formats": [{"ext": "mp4", "vcodec": "h264"}]},
        ],
    }
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))


def test_non_reel_playlist_with_one_entry_uses_entry_webpage_url(monkeypatch: pytest.MonkeyPatch) -> None:
    entry_url = "https://m.facebook.com/watch/?v=1&_rdr"
    payload = {
        "_type": "playlist",
        "entries": [{"title": "Entry", "formats": [{"ext": "mp4", "vcodec": "h264"}], "webpage_url": entry_url}],
    }
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    result = asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))
    assert result.download_url == entry_url
    assert result.title == "Entry"


def test_playlist_entry_rejects_non_facebook_webpage_url(monkeypatch: pytest.MonkeyPatch) -> None:
    canonical = "https://www.facebook.com/watch/?v=1"
    payload = {
        "_type": "playlist",
        "entries": [
            {
                "title": "Entry",
                "formats": [{"ext": "mp4", "vcodec": "h264"}],
                "webpage_url": "https://evil.example/watch/?v=1",
            }
        ],
    }
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    result = asyncio.run(parse_facebook_video(canonical))
    assert result.download_url == canonical


def test_reel_playlist_selects_first_usable_video_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    entry_url = "https://www.facebook.com/reel/specific"
    payload = {
        "_type": "playlist",
        "entries": [
            {"formats": [{"ext": "jpg", "vcodec": "none"}]},
            {"title": "First video", "formats": [{"ext": "mp4", "vcodec": "h264"}], "webpage_url": entry_url},
            {"title": "Second video", "formats": [{"ext": "mp4", "vcodec": "h264"}]},
        ],
    }
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    result = asyncio.run(parse_facebook_video("https://www.facebook.com/reel/123"))
    assert result.title == "First video"
    assert result.download_url == entry_url


def test_empty_playlist_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_metadata(monkeypatch, 0, json.dumps({"_type": "playlist", "entries": []}))
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/reel/123"))


@pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
def test_live_or_upcoming_is_rejected(monkeypatch: pytest.MonkeyPatch, live_status: str) -> None:
    patch_metadata(monkeypatch, 0, json.dumps(direct_payload(live_status=live_status)))
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))


def test_photo_only_payload_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"_type": "video", "title": "Photo", "formats": [{"ext": "jpg", "vcodec": "none"}]}
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))


def test_login_failure_raises_typed_error_with_cookie_and_sanitized_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = f"ERROR: You must log in to view this content\n使用的 Cookie: c_user=1; xs=secretvalue123\nproxy {PROXY}"
    patch_metadata(monkeypatch, 1, "", stderr)
    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1", cookie=COOKIE))
    err = exc_info.value
    assert err.cookie is not None
    assert err.cookie.get_value() is not None and err.cookie.get_value()["xs"] == "secretvalue123"
    message = err.message
    assert "secretvalue123" not in message
    assert "proxypass" not in message
    assert "[REDACTED]@" in message
    assert "使用的 Cookie" not in message


def test_generic_metadata_failure_raises_parse_error_with_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_metadata(monkeypatch, 1, "", "ERROR: something unexpected happened")
    with pytest.raises(ParseError) as exc_info:
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))
    assert "something unexpected happened" in exc_info.value.message


def test_metadata_timeout_terminates_process_and_removes_cookie_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("services.facebook_video.METADATA_TIMEOUT", 0.05)
    created: dict[str, Path] = {}
    procs: list[FakeProc] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProc:
        idx = args.index("--cookies")
        created["dir"] = Path(args[idx + 1]).parent
        proc = FakeProc(hang=True)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(ParseError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1", cookie=COOKIE))
    assert procs[0].killed is True
    assert procs[0].waited is True
    assert not created["dir"].exists()


def test_metadata_cancellation_terminates_process_and_removes_cookie_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    created: dict[str, Path] = {}
    procs: list[FakeProc] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProc:
        idx = args.index("--cookies")
        created["dir"] = Path(args[idx + 1]).parent
        proc = FakeProc(hang=True)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def run() -> None:
        await asyncio.wait_for(parse_facebook_video("https://www.facebook.com/watch/?v=1", cookie=COOKIE), timeout=0.05)

    with pytest.raises(TimeoutError):
        asyncio.run(run())
    assert procs[0].killed is True
    assert procs[0].waited is True
    assert not created["dir"].exists()


def test_download_cancellation_removes_partial_output_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T")
    output_dir = tmp_path / "downloads" / "video"

    async def cancel_run(
        args: list[str], url: str, *, cookie: str | None, timeout: float
    ) -> tuple[int, str, str]:
        template = args[args.index("-o") + 1]
        Path(template.replace("%(ext)s", "mp4")).write_bytes(b"partial")
        raise asyncio.CancelledError

    monkeypatch.setattr("services.facebook_video._run_ytdlp", cancel_run)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(result._do_download(output_dir=output_dir))
    assert not output_dir.exists()


def test_download_builds_h264_mp4_command_and_returns_verified_video(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = FacebookVideoParseResult(
        url="https://www.facebook.com/reel/123",
        title="Title",
        width=1920,
        height=1080,
        duration=30,
        selected_cookie=COOKIE,
    )
    captured: dict[str, Any] = {}

    async def fake_run(args: list[str], url: str, *, cookie: str | None, timeout: float) -> tuple[int, str, str]:
        captured.update(args=list(args), url=url, cookie=cookie, timeout=timeout)
        template = args[args.index("-o") + 1]
        target = Path(template.replace("%(ext)s", "mp4"))
        target.write_bytes(b"fake video bytes")
        return 0, "", ""

    monkeypatch.setattr("services.facebook_video._run_ytdlp", fake_run)
    monkeypatch.setattr(
        "services.facebook_video.MediaInfoReader.read",
        staticmethod(lambda path: MediaInfo(width=640, height=360, duration=12)),
    )
    download_result = asyncio.run(result.download(tmp_path))
    assert isinstance(download_result.media, VideoFile)
    assert download_result.media.width == 640
    assert download_result.media.height == 360
    assert download_result.media.duration == 12
    assert Path(download_result.media.path).name == "video.mp4"
    assert Path(download_result.media.path).parent == download_result.output_dir
    assert download_result.output_dir.parent == tmp_path
    args = captured["args"]
    assert captured["url"] == "https://www.facebook.com/reel/123"
    assert captured["cookie"] == COOKIE
    assert "-S" in args and args[args.index("-S") + 1] == "vcodec:h264"
    assert "--merge-output-format" in args and args[args.index("--merge-output-format") + 1] == "mp4"
    assert "--load-info-json" not in args
    assert "--no-playlist" not in args
    assert str(download_result.output_dir) in args[args.index("-o") + 1]
    assert "%(" in args[args.index("-o") + 1]


def test_download_login_failure_has_cookie_and_sanitized_tail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = FacebookVideoParseResult(
        url="https://www.facebook.com/reel/123",
        title="Title",
        selected_cookie=COOKIE,
    )

    async def fake_run(args: list[str], url: str, *, cookie: str | None, timeout: float) -> tuple[int, str, str]:
        return 1, "", f"ERROR: Login required\nxs=secretvalue123\n{PROXY}"

    monkeypatch.setattr("services.facebook_video._run_ytdlp", fake_run)
    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(result.download(tmp_path))
    assert exc_info.value.cookie is not None
    assert "secretvalue123" not in exc_info.value.message
    assert "proxypass" not in exc_info.value.message
    assert "[REDACTED]@" in exc_info.value.message


class RecordingReporter:
    def __init__(self) -> None:
        self.reports: list[str] = []
        self.errors: list[tuple[str, Exception]] = []

    async def report(self, text: str) -> None:
        self.reports.append(text)

    async def report_error(self, stage: str, error: Exception) -> None:
        self.errors.append((stage, error))

    async def dismiss(self) -> None:
        pass


def run_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    result: FacebookVideoParseResult,
    health: CookieHealth,
) -> tuple[Any, RecordingReporter]:
    class FakeParseService:
        async def parse(self, url: str) -> FacebookVideoParseResult:
            return result

        def get_platform(self, url: str) -> Platform:
            return Platform.FACEBOOK

    monkeypatch.setattr("services.pipeline.ParseService", FakeParseService)
    monkeypatch.setattr("services.pipeline.cookie_health", health)
    reporter = RecordingReporter()
    with ParsePipeline(
        result.raw_url,
        result.raw_url,
        reporter,
        singleflight=False,
        skip_media_processing=True,
        t=lambda s: s,  # type: ignore[arg-type]
    ) as pipeline:
        out = asyncio.run(pipeline.run())
    return out, reporter


def test_pipeline_stops_immediately_on_login_required_and_records_one_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_sleep(delay: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    health = CookieHealth()
    calls = 0
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)

    async def fake_download(path: Any = None, **kwargs: Any) -> DownloadResult:
        nonlocal calls
        calls += 1
        raise LoginRequiredError("login", cookie=SecretCookie(COOKIE))

    result.download = fake_download
    out, reporter = run_pipeline(monkeypatch, result, health)
    assert out is None
    assert calls == 1
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 1
    assert stat.last_error is not None and "secretvalue123" not in stat.last_error
    assert len(reporter.errors) == 1
    assert health.last_failed_url("facebook") == result.raw_url


def test_pipeline_retries_generic_download_failure_then_records_one_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_sleep(delay: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    health = CookieHealth()
    calls = 0
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)

    async def fake_download(path: Any = None, **kwargs: Any) -> DownloadResult:
        nonlocal calls
        calls += 1
        raise DownloadError("boom")

    result.download = fake_download
    out, reporter = run_pipeline(monkeypatch, result, health)
    assert out is None
    assert calls == 3
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 1
    assert stat.last_error is not None and "boom" in stat.last_error
    assert len(reporter.errors) == 1
    assert health.last_failed_url("facebook") is None


def test_pipeline_records_success_only_after_download_succeeds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    health = CookieHealth()
    health.record_failure("facebook", COOKIE, ParseError("seed"), "https://www.facebook.com/watch/?v=0", alert=False)
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)
    fake_video = VideoFile(path=tmp_path / "video.mp4", width=640, height=360, duration=12)

    async def fake_download(path: Any = None, **kwargs: Any) -> DownloadResult:
        return DownloadResult(fake_video, tmp_path)

    result.download = fake_download
    out, reporter = run_pipeline(monkeypatch, result, health)
    assert out is not None
    stat = health.get(COOKIE)
    assert stat is not None
    assert stat.last_success_at is not None
    assert stat.fail_streak == 0
    assert health.last_failed_url("facebook") is None
    assert reporter.errors == []


def test_parse_service_metadata_does_not_record_success(monkeypatch: pytest.MonkeyPatch) -> None:
    health = CookieHealth()
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)
    calls: list[dict[str, Any]] = []

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        calls.append({"step": "resolve", "url": url, "cookie": cookie, "proxy": proxy})
        return url

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> FacebookVideoParseResult:
        calls.append({"step": "parse", "url": url, "cookie": cookie, "proxy": proxy})
        return result

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr(COOKIE)

        def roll_parser_proxy(self, platform_id: str) -> str:
            return PROXY

    svc = ParseService()
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    out = asyncio.run(svc.parse("https://www.facebook.com/reel/123"))
    assert out is result
    assert out.platform is Platform.FACEBOOK
    assert health.get(COOKIE) is None
    assert [call["step"] for call in calls] == ["parse"]
    assert calls[0]["url"] == "https://www.facebook.com/reel/123"
    assert calls[0]["cookie"] == COOKIE
    assert calls[0]["proxy"] == PROXY


def test_parse_service_records_metadata_login_failure_before_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    health = CookieHealth()
    calls = 0

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        return url

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> FacebookVideoParseResult:
        nonlocal calls
        calls += 1
        raise LoginRequiredError("login", cookie=SecretCookie(cookie))

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> MaskedSecretStr:
            return MaskedSecretStr(COOKIE)

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.parse("https://www.facebook.com/reel/123"))
    assert calls == 1
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 1
    assert stat.last_error is not None and "secretvalue123" not in stat.last_error


def test_test_cookie_facebook_uses_supplied_cookie_for_resolver_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    health = CookieHealth()
    supplied = "c_user=123456; xs=suppliedsecret123"
    captured: list[dict[str, Any]] = []

    async def fake_resolve(url: str, *, cookie: str | None, proxy: str | None, transport: object = None) -> str:
        captured.append({"step": "resolve", "url": url, "cookie": cookie, "proxy": proxy})
        return "https://www.facebook.com/reel/123"

    async def fake_parse(url: str, *, cookie: str | None, proxy: str | None) -> FacebookVideoParseResult:
        captured.append({"step": "parse", "url": url, "cookie": cookie, "proxy": proxy})
        return FacebookVideoParseResult(url=url, title="T", selected_cookie=cookie)

    class FakeCfg:
        def roll_cookie(self, platform_id: str) -> None:
            raise AssertionError("test_cookie must not roll a different cookie")

        def roll_parser_proxy(self, platform_id: str) -> str:
            return PROXY

    svc = ParseService()
    monkeypatch.setattr("services.parser.parse_facebook_video", fake_parse)
    monkeypatch.setattr("services.parser.resolve_facebook_url", fake_resolve)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)
    asyncio.run(svc.test_cookie("@Bot https://www.facebook.com/share/r/abc/ xem ngay!", supplied))
    assert captured[0] == {
        "step": "resolve",
        "url": "https://www.facebook.com/share/r/abc/",
        "cookie": supplied,
        "proxy": PROXY,
    }
    assert captured[1] == {
        "step": "parse",
        "url": "https://www.facebook.com/reel/123",
        "cookie": supplied,
        "proxy": PROXY,
    }
    stat = health.get(supplied)
    assert stat is not None and stat.last_success_at is not None


@pytest.mark.parametrize(
    "raw_cookie",
    [
        'Cookie: c_user=100; xs="quoted_val"; datr=abc\tdef\n',
        '{"c_user":"100","xs":"quoted_val"}',
        {"c_user": "100", "xs": "quoted_val"},
    ],
)
def test_netscape_cookie_file_loads_with_ytdlp_cookie_jar(tmp_path: Path, raw_cookie: Any) -> None:
    pairs = _normalized_cookie_pairs(raw_cookie)
    cookie_path = _write_cookie_file(tmp_path, pairs)
    jar = YoutubeDLCookieJar(str(cookie_path))
    jar.load(ignore_discard=True, ignore_expires=True)
    loaded = {c.name: c.value for c in jar}
    assert loaded["c_user"] == "100"
    assert "quoted_val" in loaded["xs"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"title": "Empty stub"},
        {"formats": [{"ext": "m4a", "vcodec": None}]},
        {"formats": [{"ext": "mhtml", "vcodec": None}]},
        direct_payload(is_live=True),
    ],
)
def test_unusable_and_is_live_payloads_are_rejected(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    patch_metadata(monkeypatch, 0, json.dumps(payload))
    with pytest.raises(UnsupportedError):
        asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))


def test_was_live_vod_replay_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_metadata(monkeypatch, 0, json.dumps(direct_payload(live_status="was_live")))
    result = asyncio.run(parse_facebook_video("https://www.facebook.com/watch/?v=1"))
    assert result.platform is Platform.FACEBOOK


def test_int_value_handles_infinity_and_nan() -> None:
    assert _int_value(float("inf")) == 0
    assert _int_value(float("-inf")) == 0
    assert _int_value(float("nan")) == 0


def test_terminate_process_tree_uses_async_taskkill_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[tuple[Any, ...]] = []

    class FakeKiller:
        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            pass

    async def fake_exec(*args: Any, **kwargs: Any) -> FakeKiller:
        called.append(args)
        return FakeKiller()

    proc = FakeProc()
    proc.pid = 4321  # type: ignore[assignment]
    monkeypatch.setattr("services.facebook_video.os.name", "nt")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(_terminate_process_tree(proc))
    assert called == [("taskkill", "/F", "/T", "/PID", "4321")]
    assert proc.killed is True
    assert proc.waited is True


def test_pipeline_forwards_downloader_proxy_and_prefers_result_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    health = CookieHealth()
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)
    captured_args: list[str] = []
    proxy_pids: list[str] = []

    async def fake_run(args: list[str], url: str, *, cookie: str | None, timeout: float) -> tuple[int, str, str]:
        captured_args.extend(args)
        template = args[args.index("-o") + 1]
        Path(template.replace("%(ext)s", "mp4")).write_bytes(b"video")
        return 0, "", ""

    class FakeParseService:
        async def parse(self, url: str) -> FacebookVideoParseResult:
            return result

        def get_platform(self, url: str) -> Platform:
            raise AssertionError("pipeline must prefer parse_result.platform")

    class FakeCfg:
        def roll_downloader_proxy(self, platform_id: str) -> str:
            proxy_pids.append(platform_id)
            return PROXY

    monkeypatch.setattr("services.facebook_video._run_ytdlp", fake_run)
    monkeypatch.setattr(
        "services.facebook_video.MediaInfoReader.read",
        staticmethod(lambda path: MediaInfo(width=640, height=360, duration=10)),
    )
    monkeypatch.setattr("services.pipeline.ParseService", FakeParseService)
    monkeypatch.setattr("services.pipeline.pl_cfg", FakeCfg())
    fake_bs = type("B", (), {"download_dir": tmp_path, "debug_skip_cleanup": False})()
    monkeypatch.setattr("services.pipeline.bs", fake_bs)
    monkeypatch.setattr("services.pipeline.cookie_health", health)
    reporter = RecordingReporter()
    with ParsePipeline(
        result.raw_url,
        result.raw_url,
        reporter,
        singleflight=False,
        skip_media_processing=True,
        t=lambda s: s,  # type: ignore[arg-type]
    ) as pipeline:
        out = asyncio.run(pipeline.run())
        assert out is not None
    assert proxy_pids == ["facebook"]
    assert "--proxy" in captured_args and captured_args[captured_args.index("--proxy") + 1] == PROXY


def test_pipeline_retries_transient_content_unavailable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_sleep(delay: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    health = CookieHealth()
    calls = 0
    result = FacebookVideoParseResult(url="https://www.facebook.com/reel/123", title="T", selected_cookie=COOKIE)

    async def fake_download(path: Any = None, **kwargs: Any) -> DownloadResult:
        nonlocal calls
        calls += 1
        raise ContentUnavailableError("Service Unavailable")

    result.download = fake_download
    out, _ = run_pipeline(monkeypatch, result, health)
    assert out is None
    assert calls == 3
    stat = health.get(COOKIE)
    assert stat is not None and stat.fail_streak == 1
    assert health.last_failed_url("facebook") is None
