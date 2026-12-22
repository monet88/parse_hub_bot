from __future__ import annotations

import asyncio
import json
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loguru import logger as loguru_logger
from parsehub import DownloadResult, Platform
from parsehub.errors import ContentUnavailableError, DownloadError, InvalidUrlError, LoginRequiredError, ParseError
from parsehub.types import VideoFile, VideoParseResult, VideoRef
from parsehub.utils.helpers import SecretCookie
from pydantic import SecretStr

from core.platform_config import MaskedSecretStr
from services.cookie_health import CookieHealth
from services.facebook_url import _CANONICAL_HOSTS
from services.parser import ParseService
from services.pipeline import ParsePipeline
from services.story_media import (
    MAX_MPD_BYTES,
    DashRepresentation,
    DashSelection,
    build_ffmpeg_mux_cmd,
    download_and_mux_dash,
    download_cdn_file,
    is_allowed_cdn_url,
    mux_dash_streams,
    parse_dash_mpd,
)
from services.story_ssr import (
    HostAllowlist,
    build_domain_cookie_jar,
    extract_script_json_payloads,
    fetch_ssr_html,
    find_json_values_by_key,
    iter_json_nodes,
    validate_ssr_url,
)
from utils.redaction import redact_secrets


class _RecordingReporter:
    def __init__(self) -> None:
        self.reports: list[str] = []
        self.errors: list[tuple[str, Exception]] = []

    async def report(self, text: str) -> None:
        self.reports.append(text)

    async def report_error(self, stage: str, error: Exception) -> None:
        self.errors.append((stage, error))

    async def dismiss(self) -> None:
        pass


# ── 1. DASH MPD parsing & CDN URL allowlist ────────────────────────────────────


@pytest.mark.parametrize(
    "payload",
    [
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><MPD/>',
        '<?xml version="1.0"?><!doctype mpd><MPD/>',
        '<?xml version="1.0"?><!EnTiTy x "y"><MPD/>',
    ],
)
def test_parse_dash_mpd_rejects_doctype_and_entity_before_xml_parse(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    called = False

    def fail_fromstring(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("ET.fromstring must not be called on DOCTYPE/ENTITY payloads")

    monkeypatch.setattr(ET, "fromstring", fail_fromstring)
    with pytest.raises(ParseError, match="disallowed XML declaration"):
        parse_dash_mpd(payload)
    assert called is False


def test_parse_dash_mpd_enforces_512kib_limit_before_xml_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_fromstring(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("ET.fromstring must not be called on oversized MPD")

    monkeypatch.setattr(ET, "fromstring", fail_fromstring)
    oversized = b"<MPD>" + (b"a" * MAX_MPD_BYTES) + b"</MPD>"
    with pytest.raises(ParseError, match="512 KiB"):
        parse_dash_mpd(oversized)
    with pytest.raises(ParseError, match="512 KiB"):
        parse_dash_mpd(oversized.decode("ascii"))
    assert called is False


def test_parse_dash_mpd_strips_namespaces_and_bandwidth_does_not_collide_with_width() -> None:
    mpd = """<?xml version="1.0" encoding="UTF-8"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet mimeType="video/mp4">
          <Representation id="v1" bandwidth="9000000" width="720" height="1280" codecs="avc1.64001f">
            <BaseURL>https://video.xx.fbcdn.net/v/720.mp4</BaseURL>
            <SegmentBase indexRange="0-999"/>
          </Representation>
          <Representation id="v2" bandwidth="4000000" width="1080" height="1920" codecs="avc1.640028">
            <BaseURL>https://video.xx.fbcdn.net/v/1080.mp4</BaseURL>
            <SegmentBase indexRange="0-999"/>
          </Representation>
        </AdaptationSet>
        <AdaptationSet mimeType="audio/mp4">
          <Representation id="a1" bandwidth="64000" codecs="mp4a.40.5">
            <BaseURL>https://scontent.cdninstagram.com/a/64.m4a</BaseURL>
          </Representation>
          <Representation id="a2" bandwidth="128000" codecs="mp4a.40.2">
            <BaseURL>https://scontent.cdninstagram.com/a/128.m4a</BaseURL>
          </Representation>
          <Representation id="a3" bandwidth="256000" codecs="opus" mimeType="audio/webm">
            <BaseURL>https://scontent.cdninstagram.com/a/256.webm</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """
    sel = parse_dash_mpd(mpd)
    assert sel.video.url == "https://video.xx.fbcdn.net/v/1080.mp4"
    assert sel.video.width == 1080
    assert sel.video.height == 1920
    assert sel.video.bandwidth == 4_000_000
    assert sel.video.is_8bit_h264 is True
    assert sel.audio is not None
    assert sel.audio.url == "https://scontent.cdninstagram.com/a/128.m4a"
    assert sel.audio.is_aac is True


def test_parse_dash_mpd_skips_segment_template_and_list_but_allows_segment_base_and_silent_video() -> None:
    mpd = """<MPD>
      <Period>
        <AdaptationSet mimeType="video/mp4">
          <Representation bandwidth="8000000" width="1080" height="1920" codecs="avc1.640028">
            <BaseURL>https://video.xx.fbcdn.net/template.mp4</BaseURL>
            <SegmentTemplate media="seg-$Number$.m4s"/>
          </Representation>
          <Representation bandwidth="7000000" width="1080" height="1920" codecs="avc1.640028">
            <BaseURL>https://video.xx.fbcdn.net/list.mp4</BaseURL>
            <SegmentList><SegmentURL media="seg1.m4s"/></SegmentList>
          </Representation>
          <Representation bandwidth="3000000" width="720" height="1280" codecs="avc1.4d401f">
            <BaseURL>https://lookaside.fbsbx.com/ok_segment_base.mp4</BaseURL>
            <SegmentBase indexRange="0-500"/>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>"""
    sel = parse_dash_mpd(mpd)
    assert sel.video.url == "https://lookaside.fbsbx.com/ok_segment_base.mp4"
    assert sel.video.is_8bit_h264 is True
    assert sel.audio is None

    # Period-level SegmentTemplate is skipped cleanly
    mpd_period_template = """<MPD>
      <Period>
        <SegmentTemplate media="seg-$Number$.m4s"/>
        <AdaptationSet mimeType="video/mp4">
          <Representation bandwidth="5000000" width="1080" height="1920" codecs="avc1.640028">
            <BaseURL>https://video.xx.fbcdn.net/period_template.mp4</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>"""
    with pytest.raises(ParseError, match="No valid video representation"):
        parse_dash_mpd(mpd_period_template)


def test_parse_dash_mpd_prefers_8bit_h264_over_10bit_or_vp9_and_falls_back_when_absent() -> None:
    mpd_mixed = """<MPD><Period><AdaptationSet mimeType="video/mp4">
      <Representation bandwidth="9000000" width="1080" height="1920" codecs="vp09.00.40.08">
        <BaseURL>https://video.xx.fbcdn.net/vp9.mp4</BaseURL>
      </Representation>
      <Representation bandwidth="8000000" width="1080" height="1920" codecs="avc1.6e0028">
        <BaseURL>https://video.xx.fbcdn.net/h264_10bit.mp4</BaseURL>
      </Representation>
      <Representation bandwidth="2000000" width="720" height="1280" codecs="avc1.42c01f">
        <BaseURL>https://video.xx.fbcdn.net/h264_8bit.mp4</BaseURL>
      </Representation>
    </AdaptationSet></Period></MPD>"""
    sel = parse_dash_mpd(mpd_mixed)
    assert sel.video.url == "https://video.xx.fbcdn.net/h264_8bit.mp4"
    assert sel.video.is_8bit_h264 is True

    mpd_fallback = """<MPD><Period><AdaptationSet mimeType="video/mp4">
      <Representation bandwidth="9000000" width="1080" height="1920" codecs="vp09.00.40.08">
        <BaseURL>https://video.xx.fbcdn.net/vp9.mp4</BaseURL>
      </Representation>
      <Representation bandwidth="4000000" width="720" height="1280" codecs="avc1.6e0028">
        <BaseURL>https://video.xx.fbcdn.net/h264_10bit.mp4</BaseURL>
      </Representation>
    </AdaptationSet></Period></MPD>"""
    sel_fb = parse_dash_mpd(mpd_fallback)
    assert sel_fb.video.url == "https://video.xx.fbcdn.net/h264_10bit.mp4"
    assert sel_fb.video.is_8bit_h264 is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://video.xx.fbcdn.net/v.mp4",
        "https://127.0.0.1/v.mp4",
        "https://[::1]/v.mp4",
        "https://localhost/v.mp4",
        "https://10.0.0.5/v.mp4",
        "https://192.168.1.10/v.mp4",
        "https://172.16.0.2/v.mp4",
        "https://1.2.3.4/v.mp4",
        "https://evil.example/v.mp4",
        "https://evilfbcdn.net/v.mp4",
        "https://fbcdn.net.evil.com/v.mp4",
        "https://fbcdn.net/v.mp4",
        "https://fbsbx.com/v.mp4",
        "https://cdninstagram.com/v.mp4",
        "https://video.xx.fbcdn.net:8443/v.mp4",
        "https://video.xx.fbcdn.net:99999/v.mp4",
        "https://video.xx.fbcdn.net/v.mp4?bytestart=0&byteend=999",
        "https://video.xx.fbcdn.net/v.mp4?ByteEnd=999",
        "https://user:pass@video.xx.fbcdn.net/v.mp4",
    ],
)
def test_cdn_url_and_mpd_reject_ssrf_and_byte_range_urls(bad_url: str) -> None:
    assert is_allowed_cdn_url(bad_url) is False
    safe_xml_url = bad_url.replace("&", "&amp;")
    mpd = (
        f'<MPD><Period><AdaptationSet mimeType="video/mp4">'
        f'<Representation bandwidth="1000" width="720" height="1280" codecs="avc1.64001f">'
        f"<BaseURL>{safe_xml_url}</BaseURL></Representation></AdaptationSet></Period></MPD>"
    )
    with pytest.raises(ParseError, match="No valid video representation"):
        parse_dash_mpd(mpd)


# ── 2. Cookie-less CDN downloader ──────────────────────────────────────────────


def test_download_cdn_file_is_cookieless_and_follows_valid_cdn_redirect(tmp_path: Path) -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        if request.url.host == "video.xx.fbcdn.net":
            return httpx.Response(
                302,
                headers={"Location": "https://scontent.cdninstagram.com/final.mp4"},
            )
        return httpx.Response(200, content=b"mp4-payload-bytes")

    dest = tmp_path / "out.mp4"
    out = asyncio.run(
        download_cdn_file(
            "https://video.xx.fbcdn.net/start.mp4",
            dest,
            headers={"Cookie": "sessionid=secret", "Authorization": "Bearer secret", "X-Test": "1"},
            transport=httpx.MockTransport(handler),
        )
    )
    assert out == dest
    assert dest.read_bytes() == b"mp4-payload-bytes"
    assert len(seen_headers) == 2
    for hdrs in seen_headers:
        assert "cookie" not in hdrs
        assert "authorization" not in hdrs
        assert hdrs.get("x-test") == "1"


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example/steal.mp4",
        "http://scontent.cdninstagram.com/downgrade.mp4",
        "https://127.0.0.1/local.mp4",
        "https://192.168.1.5/lan.mp4",
        "https://scontent.cdninstagram.com/range.mp4?bytestart=0&byteend=10",
    ],
)
def test_download_cdn_file_rejects_disallowed_redirect_hops(tmp_path: Path, redirect_target: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": redirect_target})

    with pytest.raises(DownloadError, match="disallowed CDN"):
        asyncio.run(
            download_cdn_file(
                "https://video.xx.fbcdn.net/start.mp4",
                tmp_path / "out.mp4",
                transport=httpx.MockTransport(handler),
            )
        )
    assert not (tmp_path / "out.mp4").exists()


def test_download_cdn_file_enforces_max_bytes_and_cleans_partial(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    with pytest.raises(DownloadError, match="maximum allowed size"):
        asyncio.run(
            download_cdn_file(
                "https://video.xx.fbcdn.net/big.mp4",
                tmp_path / "big.mp4",
                max_bytes=1024,
                transport=httpx.MockTransport(handler),
            )
        )
    assert list(tmp_path.iterdir()) == []


def test_download_cdn_file_forwards_proxy_strips_set_cookie_and_shields_write_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured_proxies: list[str | None] = []
    seen_headers: list[dict[str, str]] = []
    real_async_client = httpx.AsyncClient

    def spy_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured_proxies.append(kwargs.get("proxy"))
        kwargs["proxy"] = None
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", spy_async_client)

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        if request.url.host == "video.xx.fbcdn.net":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://scontent.cdninstagram.com/final.mp4",
                    "Set-Cookie": "tracker=leak123; Domain=.cdninstagram.com; Path=/",
                },
            )
        return httpx.Response(200, content=b"clean-payload")

    dest = tmp_path / "proxied.mp4"
    asyncio.run(
        download_cdn_file(
            "https://video.xx.fbcdn.net/start.mp4",
            dest,
            proxy="http://127.0.0.1:8080",
            transport=httpx.MockTransport(redirect_handler),
        )
    )
    assert captured_proxies == ["http://127.0.0.1:8080"]
    assert len(seen_headers) == 2
    assert "cookie" not in seen_headers[1]
    assert dest.read_bytes() == b"clean-payload"

    # Cancellation during in-flight write waits for write thread before closing/unlinking
    write_started = threading.Event()
    write_finished = threading.Event()

    def slow_write(file_obj: Any, chunk: bytes) -> None:
        write_started.set()
        time.sleep(0.05)
        file_obj.write(chunk)
        write_finished.set()

    monkeypatch.setattr("services.story_media._write_chunk_sync", slow_write)

    cancel_dir = tmp_path / "cancel_case"
    cancel_dir.mkdir()

    async def run_cancel() -> None:
        task = asyncio.create_task(
            download_cdn_file(
                "https://video.xx.fbcdn.net/slow.mp4",
                cancel_dir / "out.mp4",
                transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"chunk-data")),
            )
        )
        while not write_started.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_cancel())
    assert write_finished.is_set()
    assert list(cancel_dir.iterdir()) == []


def test_download_and_mux_dash_rejects_video_size_at_or_above_max_bytes(tmp_path: Path) -> None:
    audio_requested = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal audio_requested
        if "audio.m4a" in str(request.url):
            audio_requested = True
            return httpx.Response(200, content=b"a")
        return httpx.Response(200, content=b"v" * 16)

    selection = DashSelection(
        video=DashRepresentation(
            url="https://video.xx.fbcdn.net/video.mp4",
            mime_type="video/mp4",
            codecs="avc1.640028",
            width=720,
            height=1280,
            bandwidth=1000,
            is_video=True,
            is_audio=False,
            is_8bit_h264=True,
            is_aac=False,
        ),
        audio=DashRepresentation(
            url="https://scontent.cdninstagram.com/audio.m4a",
            mime_type="audio/mp4",
            codecs="mp4a.40.2",
            width=0,
            height=0,
            bandwidth=128,
            is_video=False,
            is_audio=True,
            is_8bit_h264=False,
            is_aac=True,
        ),
    )

    with pytest.raises(DownloadError, match="maximum allowed size"):
        asyncio.run(
            download_and_mux_dash(
                selection,
                tmp_path / "muxed.mp4",
                max_bytes=16,
                transport=httpx.MockTransport(handler),
            )
        )
    assert audio_requested is False


# ── 3. ffmpeg muxer ────────────────────────────────────────────────────────────


def test_build_ffmpeg_mux_cmd_modes(tmp_path: Path) -> None:
    v = tmp_path / "v.mp4"
    a = tmp_path / "a.m4a"
    out = tmp_path / "out.mp4"

    cmd_copy = build_ffmpeg_mux_cmd(v, out, audio_path=a, video_is_8bit_h264=True, audio_is_aac=True)
    assert cmd_copy[:4] == ["ffmpeg", "-nostdin", "-protocol_whitelist", "file"]
    assert "-c" in cmd_copy and "copy" in cmd_copy
    assert "-movflags" in cmd_copy and "+faststart" in cmd_copy

    cmd_opus = build_ffmpeg_mux_cmd(v, out, audio_path=a, video_is_8bit_h264=True, audio_is_aac=False)
    assert cmd_opus[:4] == ["ffmpeg", "-nostdin", "-protocol_whitelist", "file"]
    assert "-c:v" in cmd_opus and "copy" in cmd_opus
    assert "-c:a" in cmd_opus and "aac" in cmd_opus

    cmd_transcode = build_ffmpeg_mux_cmd(v, out, audio_path=a, video_is_8bit_h264=False, audio_is_aac=False)
    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in cmd_transcode
    assert "-c:v" in cmd_transcode and "libx264" in cmd_transcode
    assert "-pix_fmt" in cmd_transcode and "yuv420p" in cmd_transcode
    assert "-c:a" in cmd_transcode and "aac" in cmd_transcode

    cmd_nvenc = build_ffmpeg_mux_cmd(
        v, out, audio_path=a, video_is_8bit_h264=False, audio_is_aac=True, use_nvenc=True
    )
    assert "-c:v" in cmd_nvenc and "hevc_nvenc" in cmd_nvenc and "hvc1" in cmd_nvenc
    assert "-c:a" in cmd_nvenc and "copy" in cmd_nvenc

    cmd_silent = build_ffmpeg_mux_cmd(v, out, audio_path=None, video_is_8bit_h264=True)
    assert "-an" in cmd_silent


def test_mux_dash_streams_av1_tries_hevc_nvenc_then_falls_back_to_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []

    class FakeStderr:
        async def read(self, n: int = 4096) -> bytes:
            return b""

    class ResultProc:
        def __init__(self, code: int) -> None:
            self.pid = 777
            self.returncode: int | None = code
            self.stderr = FakeStderr()

        async def wait(self) -> int:
            return self.returncode or 0

        def kill(self) -> None:
            pass

    async def fake_exec(*cmd: str, **kwargs: Any) -> Any:
        calls.append(cmd)
        out_path = Path(cmd[-1])
        if "hevc_nvenc" in cmd:
            out_path.write_bytes(b"partial")
            return ResultProc(1)
        out_path.write_bytes(b"CPU_STORY_MP4")
        return ResultProc(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    out = asyncio.run(
        mux_dash_streams(
            tmp_path / "v.m4v",
            tmp_path / "out.mp4",
            audio_path=tmp_path / "a.m4a",
            video_is_8bit_h264=False,
            audio_is_aac=True,
        )
    )
    assert out.read_bytes() == b"CPU_STORY_MP4"
    assert len(calls) == 2
    assert "hevc_nvenc" in calls[0] and "hvc1" in calls[0] and "-c:a" in calls[0] and "copy" in calls[0]
    assert "libx264" in calls[1] and "veryfast" in calls[1] and "-c:a" in calls[1] and "aac" in calls[1]

    # Empty MP4 from NVENC exit-0 must fall back to CPU libx264.
    calls.clear()

    async def fake_exec_empty_nvenc(*cmd: str, **kwargs: Any) -> Any:
        calls.append(cmd)
        out_path = Path(cmd[-1])
        if "hevc_nvenc" in cmd:
            out_path.write_bytes(b"")
            return ResultProc(0)
        out_path.write_bytes(b"CPU_AFTER_EMPTY")
        return ResultProc(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_empty_nvenc)
    out_empty = asyncio.run(
        mux_dash_streams(
            tmp_path / "v.m4v",
            tmp_path / "out_empty.mp4",
            audio_path=tmp_path / "a.m4a",
            video_is_8bit_h264=False,
            audio_is_aac=True,
        )
    )
    assert out_empty.read_bytes() == b"CPU_AFTER_EMPTY"
    assert len(calls) == 2

    # Timeout and missing-binary errors during NVENC must not fall back to CPU.
    for err_msg in ("ffmpeg mux timed out after 1.0s", "Failed to execute ffmpeg"):
        calls.clear()

        async def non_fallback_once(
            cmd: list[str],
            *,
            output_path: Path,
            label: str,
            timeout: float,
            wait_timeout: float,
            _msg: str = err_msg,
        ) -> None:
            calls.append(tuple(cmd))
            raise DownloadError(_msg)

        monkeypatch.setattr("services.story_media._run_ffmpeg_mux_once", non_fallback_once)
        with pytest.raises(DownloadError, match=err_msg):
            asyncio.run(
                mux_dash_streams(
                    tmp_path / "v.m4v",
                    tmp_path / "out2.mp4",
                    audio_path=tmp_path / "a.m4a",
                    video_is_8bit_h264=False,
                    audio_is_aac=True,
                )
            )
        assert len(calls) == 1


def test_mux_dash_streams_waits_for_process_before_rmtree_and_redacts_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []

    class FakeStderr:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._sent = False

        async def read(self, n: int = 4096) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._data

    class FakeProc:
        def __init__(self, *, hang: bool = False) -> None:
            self.pid = 42424
            self.returncode: int | None = None
            self._hang = hang
            self.stderr = FakeStderr(rb"C:\secret\host\path error Bearer tok1234567890123456")

        async def wait(self) -> int:
            if self._hang:
                await asyncio.sleep(5)
            events.append("proc.wait")
            self.returncode = 1
            return 1

        def kill(self) -> None:
            events.append("proc.kill")
            self._hang = False

    async def fake_terminate(proc: Any) -> None:
        events.append("terminate_tree")
        proc.kill()
        await proc.wait()

    async def fake_rmtree(path: Path) -> None:
        events.append("rmtree")

    fake_proc = FakeProc(hang=True)

    async def fake_exec(*cmd: str, **kwargs: Any) -> Any:
        assert cmd[:4] == ("ffmpeg", "-nostdin", "-protocol_whitelist", "file")
        return fake_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("services.story_media._terminate_process_tree", fake_terminate)
    monkeypatch.setattr("services.story_media._rmtree_shielded", fake_rmtree)

    with pytest.raises(DownloadError, match="timed out"):
        asyncio.run(mux_dash_streams(tmp_path / "v.mp4", tmp_path / "out.mp4", timeout=0.05))

    assert "terminate_tree" in events
    assert "proc.wait" in events
    assert "rmtree" in events
    assert events.index("proc.wait") < events.index("rmtree")

    # Non-zero exit logs redacted stderr and raises client-safe error without host path/stderr.
    events.clear()
    fail_proc = FakeProc(hang=False)

    async def fake_exec_fail(*cmd: str, **kwargs: Any) -> Any:
        return fail_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_fail)
    records: list[Any] = []
    sink_id = loguru_logger.add(records.append, level="WARNING")
    try:
        with pytest.raises(DownloadError) as exc_info:
            asyncio.run(mux_dash_streams(tmp_path / "v.mp4", tmp_path / "out.mp4"))
    finally:
        loguru_logger.remove(sink_id)

    err_text = str(exc_info.value)
    assert "ffmpeg mux failed (code=1)" in err_text
    assert r"C:\secret" not in err_text
    assert "tok1234567890123456" not in err_text
    logged = "\n".join(r.record["message"] for r in records)
    assert "tok1234567890123456" not in logged
    assert "Bearer [REDACTED]" in logged


def test_mux_dash_streams_cancellation_drains_stderr_and_removes_work_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    stderr_finished = False
    removed_dirs: list[Path] = []
    term_started = asyncio.Event()

    class HangingStderr:
        async def read(self, n: int = 4096) -> bytes:
            nonlocal stderr_finished
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                stderr_finished = True
                events.append("stderr_drained")
                raise
            return b""

    class HangingProc:
        def __init__(self) -> None:
            self.pid = 51515
            self.returncode: int | None = None
            self.stderr = HangingStderr()

        async def wait(self) -> int:
            if self.returncode is None:
                await asyncio.sleep(10)
            events.append("proc.wait")
            return self.returncode or 0

        def kill(self) -> None:
            events.append("proc.kill")
            self.returncode = -9

    async def fake_terminate(proc: Any) -> None:
        term_started.set()
        events.append("terminate_started")
        await asyncio.sleep(10)

    async def fake_rmtree(path: Path) -> None:
        removed_dirs.append(path)
        events.append("rmtree")

    proc = HangingProc()

    async def fake_exec(*cmd: str, **kwargs: Any) -> Any:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("services.story_media._terminate_process_tree", fake_terminate)
    monkeypatch.setattr("services.story_media._rmtree_shielded", fake_rmtree)

    async def run_cancel() -> None:
        task = asyncio.create_task(
            mux_dash_streams(tmp_path / "v.mp4", tmp_path / "out.mp4", timeout=0.02, wait_timeout=1.0)
        )
        await term_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_cancel())
    assert stderr_finished is True
    assert "proc.kill" in events
    assert "stderr_drained" in events
    assert "rmtree" in events
    assert len(removed_dirs) == 1


# ── 4. Hardened SSR fetch & JSON extraction ────────────────────────────────────


def test_ssr_allowlist_cookie_jar_charset_fallback_and_size_cap() -> None:
    ig_allowlist = HostAllowlist(domain_suffixes=frozenset({"*.instagram.com"}))
    fb_allowlist = HostAllowlist(exact_hosts=_CANONICAL_HOSTS)

    assert validate_ssr_url("https://www.instagram.com/stories/u/1/", ig_allowlist).startswith("https://")
    assert validate_ssr_url("https://www.facebook.com/stories/123/", fb_allowlist).startswith("https://")

    for bad in (
        "http://www.instagram.com/stories/u/1/",
        "https://www.instagram.com:8443/stories/u/1/",
        "https://www.instagram.com:99999/stories/u/1/",
        "https://127.0.0.1/stories/u/1/",
        "https://10.0.0.1/stories/u/1/",
        "https://evilinstagram.com/stories/u/1/",
        "https://instagram.com.evil.com/stories/u/1/",
    ):
        with pytest.raises(InvalidUrlError):
            validate_ssr_url(bad, ig_allowlist)

    jar = build_domain_cookie_jar("sessionid=12345%3Aabc; ds_user_id=99", domain=".instagram.com")
    cookies = list(jar.jar)
    assert len(cookies) == 2
    assert all(c.domain == ".instagram.com" and c.secure for c in cookies)

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            content="<html><body>ok-utf8-✓</body></html>".encode(),
            headers={"Content-Type": "text/html; charset=nonexistent-bogus-charset"},
        )

    res = asyncio.run(
        fetch_ssr_html(
            "https://www.instagram.com/stories/u/1/",
            allowlist=ig_allowlist,
            cookie="sessionid=12345%3Aabc",
            cookie_domain=".instagram.com",
            headers={"Cookie": "raw=should_be_stripped"},
            transport=httpx.MockTransport(handler),
        )
    )
    assert res.cookie_sent is True
    assert "ok-utf8-✓" in res.html
    assert "raw=should_be_stripped" not in seen_requests[0].headers.get("cookie", "")
    assert "sessionid=12345%3Aabc" in seen_requests[0].headers.get("cookie", "")

    # Size cap enforced
    def big_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 2048, headers={"Content-Type": "text/html"})

    with pytest.raises(ParseError, match="体积超过限制"):
        asyncio.run(
            fetch_ssr_html(
                "https://www.instagram.com/stories/u/1/",
                allowlist=ig_allowlist,
                max_bytes=512,
                transport=httpx.MockTransport(big_handler),
            )
        )


def test_ssr_cookie_sent_false_when_redirected_before_cookie_eligible_host() -> None:
    allowlist = HostAllowlist(exact_hosts=frozenset({"fb.watch", "www.facebook.com"}))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://www.facebook.com/login/"})

    with pytest.raises(LoginRequiredError) as exc_info:
        asyncio.run(
            fetch_ssr_html(
                "https://fb.watch/abc/",
                allowlist=allowlist,
                cookie="c_user=1; xs=secret123456",
                cookie_domain=".facebook.com",
                is_login_url=lambda u: "/login" in u,
                transport=httpx.MockTransport(handler),
            )
        )
    assert getattr(exc_info.value, "cookie", None) is None


def test_ssr_script_prefilter_xssi_and_bounded_json_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    loads_calls = 0
    real_loads = json.loads

    def counting_loads(s: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    html = (
        '<script>{"unrelated": 1}</script>'
        '<script type="application/json">for (;;);{"require":[[{"target_key":{"id":"42"}}]]}</script>'
        "<script>not json at all target_key</script>"
    )
    payloads = extract_script_json_payloads(html, required_keys=("target_key",))
    assert len(payloads) == 1
    assert loads_calls == 1  # unrelated script was skipped before json.loads; non-JSON didn't start with { or [
    assert find_json_values_by_key(payloads[0], "target_key") == [{"id": "42"}]

    # Depth and node bounds
    deep: dict[str, Any] = {"leaf": "hit"}
    for _ in range(20):
        deep = {"next": deep}
    assert find_json_values_by_key(deep, "leaf", max_depth=5) == []
    assert find_json_values_by_key(deep, "leaf", max_depth=25) == ["hit"]

    wide = {"items": [{"k": i} for i in range(100)]}
    nodes = list(iter_json_nodes(wide, max_nodes=10))
    assert len(nodes) == 10


def test_ssr_rejects_disallowed_redirects_empty_cookie_sent_false_and_handles_deep_json() -> None:
    ig_allowlist = HostAllowlist(domain_suffixes=frozenset({"*.instagram.com"}))

    # Disallowed redirect target is rejected
    def bad_redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    with pytest.raises(InvalidUrlError):
        asyncio.run(
            fetch_ssr_html(
                "https://www.instagram.com/stories/u/1/",
                allowlist=ig_allowlist,
                transport=httpx.MockTransport(bad_redirect_handler),
            )
        )

    # Empty-normalizing cookie keeps cookie_sent=False
    res_empty = asyncio.run(
        fetch_ssr_html(
            "https://www.instagram.com/stories/u/1/",
            allowlist=ig_allowlist,
            cookie="   ",
            cookie_domain=".instagram.com",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=b"<html>ok</html>")),
        )
    )
    assert res_empty.cookie_sent is False

    # Deeply nested JSON script does not crash with RecursionError
    deep_html = f'<script>{"[" * 5000}{"]" * 5000}</script><script>{{"ok": 1}}</script>'
    payloads = extract_script_json_payloads(deep_html)
    assert {"ok": 1} in payloads


# ── 5. Generalized pipeline cookie health, empty-pool seeding, get_raw_url ─────


class _FakeInstagramStoryResult(VideoParseResult):
    def __init__(self, url: str, selected_cookie: str | None) -> None:
        super().__init__(title="IG Story", video=VideoRef(url=url))
        self.platform = Platform.INSTAGRAM
        self.raw_url = url
        self.selected_cookie = SecretStr(selected_cookie) if selected_cookie else None


def _run_custom_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    result: _FakeInstagramStoryResult,
    health: CookieHealth,
    tmp_path: Path,
) -> tuple[Any, _RecordingReporter]:
    class FakeParseService:
        async def parse(self, url: str) -> _FakeInstagramStoryResult:
            return result

        def get_platform(self, url: str) -> Platform:
            return Platform.INSTAGRAM

    monkeypatch.setattr("services.pipeline.ParseService", FakeParseService)
    monkeypatch.setattr("services.pipeline.pl_cfg", SimpleNamespace(roll_downloader_proxy=lambda _pid: None))
    monkeypatch.setattr("services.pipeline.bs", SimpleNamespace(download_dir=tmp_path, debug_skip_cleanup=False))
    monkeypatch.setattr("services.pipeline.cookie_health", health)
    reporter = _RecordingReporter()
    with ParsePipeline(
        result.raw_url,
        result.raw_url,
        reporter,
        singleflight=False,
        skip_media_processing=True,
        t=lambda s: s,  # type: ignore[arg-type]
    ) as pipe:
        out = asyncio.run(pipe.run())
    return out, reporter


def test_pipeline_generalized_selected_cookie_health_for_instagram(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def fake_sleep(delay: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    ig_cookie = "sessionid=123456%3Aabcdef%3A99"
    story_url = "https://www.instagram.com/stories/user/12345/"

    # 1. Success recorded only after download completes
    health = CookieHealth()
    health.record_failed_url("instagram", story_url)
    res_ok = _FakeInstagramStoryResult(story_url, ig_cookie)
    fake_video = VideoFile(path=tmp_path / "story.mp4", width=720, height=1280, duration=10)

    async def ok_dl(path: Any = None, **kwargs: Any) -> DownloadResult:
        return DownloadResult(fake_video, tmp_path)

    res_ok.download = ok_dl
    out, reporter = _run_custom_pipeline(monkeypatch, res_ok, health, tmp_path)
    assert out is not None
    assert reporter.errors == []
    stat = health.get(ig_cookie)
    assert stat is not None and stat.last_success_at is not None and stat.fail_streak == 0
    assert health.last_failed_url("instagram") is None

    # 2. LoginRequiredError stops retries immediately and updates last_failed_url
    health2 = CookieHealth()
    calls = 0
    res_login = _FakeInstagramStoryResult(story_url, ig_cookie)

    async def login_dl(path: Any = None, **kwargs: Any) -> DownloadResult:
        nonlocal calls
        calls += 1
        raise LoginRequiredError("login required", cookie=SecretCookie(ig_cookie))

    res_login.download = login_dl
    out2, _ = _run_custom_pipeline(monkeypatch, res_login, health2, tmp_path)
    assert out2 is None
    assert calls == 1
    stat2 = health2.get(ig_cookie)
    assert stat2 is not None and stat2.fail_streak == 1
    assert health2.last_failed_url("instagram") == story_url

    # 3. Expired/non-auth ContentUnavailableError and cookie-less CDN errors do NOT penalize cookie
    health3 = CookieHealth()
    calls3 = 0
    res_exp = _FakeInstagramStoryResult(story_url, ig_cookie)

    async def exp_dl(path: Any = None, **kwargs: Any) -> DownloadResult:
        nonlocal calls3
        calls3 += 1
        raise ContentUnavailableError("story expired")

    res_exp.download = exp_dl
    out3, _ = _run_custom_pipeline(monkeypatch, res_exp, health3, tmp_path)
    assert out3 is None
    assert calls3 == 3
    assert health3.get(ig_cookie) is None
    assert health3.last_failed_url("instagram") is None

    res_cdn = _FakeInstagramStoryResult(story_url, ig_cookie)

    async def cdn_dl(path: Any = None, **kwargs: Any) -> DownloadResult:
        raise DownloadError("CDN download failed (HTTP 503)")

    res_cdn.download = cdn_dl
    out_cdn, _ = _run_custom_pipeline(monkeypatch, res_cdn, health3, tmp_path)
    assert out_cdn is None
    assert health3.get(ig_cookie) is None
    assert health3.last_failed_url("instagram") is None

    # 4. Empty-pool LoginRequiredError in pipeline seeds last_failed_url
    health4 = CookieHealth()
    res_empty_pool = _FakeInstagramStoryResult(story_url, None)

    async def empty_pool_login(path: Any = None, **kwargs: Any) -> DownloadResult:
        raise LoginRequiredError("login required")

    res_empty_pool.download = empty_pool_login
    out4, _ = _run_custom_pipeline(monkeypatch, res_empty_pool, health4, tmp_path)
    assert out4 is None
    assert health4.last_failed_url("instagram") == story_url


def test_empty_cookie_pool_seeds_last_failed_url_in_parse_service(monkeypatch: pytest.MonkeyPatch) -> None:
    health = CookieHealth()

    class FakeParser:
        def get_platform(self, text: str) -> Platform:
            return Platform.INSTAGRAM

        async def parse(self, url: str, cookie: str | None = None, proxy: str | None = None) -> Any:
            raise LoginRequiredError("instagram login required")

    class EmptyCfg:
        def roll_cookie(self, platform_id: str) -> None:
            return None

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()
    monkeypatch.setattr(svc, "parser", FakeParser())
    monkeypatch.setattr("services.parser.pl_cfg", EmptyCfg())
    monkeypatch.setattr("services.parser.cookie_health", health)

    ig_url = "https://www.instagram.com/stories/user/999/"
    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.parse(ig_url))
    assert health.last_failed_url("instagram") == "https://www.instagram.com/stories/user/999"


def test_get_raw_url_records_facebook_login_failure_only_when_cookie_was_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fb_cookie = "c_user=123456; xs=fbsecret987654"
    short_url = "https://fb.watch/abc123/"

    class FakeCfg:
        def __init__(self, cookie: str | None) -> None:
            self._cookie = cookie

        def roll_cookie(self, platform_id: str) -> MaskedSecretStr | None:
            return MaskedSecretStr(self._cookie) if self._cookie else None

        def roll_parser_proxy(self, platform_id: str) -> None:
            return None

    svc = ParseService()

    # Case A: cookie was sent -> record_failure called
    health_used = CookieHealth()

    async def fail_with_cookie(url: str, *, cookie: str | None, proxy: str | None) -> str:
        raise LoginRequiredError("login", cookie=SecretCookie(cookie))

    monkeypatch.setattr("services.parser.resolve_facebook_url", fail_with_cookie)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg(fb_cookie))
    monkeypatch.setattr("services.parser.cookie_health", health_used)
    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.get_raw_url(short_url))
    stat = health_used.get(fb_cookie)
    assert stat is not None and stat.fail_streak == 1
    assert health_used.last_failed_url("facebook") == short_url

    # Case B: cookie was NOT sent (e.g. fb.watch redirect) -> healthy cookie NOT penalized
    health_unused = CookieHealth()

    async def fail_without_cookie(url: str, *, cookie: str | None, proxy: str | None) -> str:
        raise LoginRequiredError("login", cookie=None)

    monkeypatch.setattr("services.parser.resolve_facebook_url", fail_without_cookie)
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg(fb_cookie))
    monkeypatch.setattr("services.parser.cookie_health", health_unused)
    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.get_raw_url(short_url))
    assert health_unused.get(fb_cookie) is None
    assert health_unused.last_failed_url("facebook") is None

    # Case C: empty cookie pool -> seeds last_failed_url
    health_empty = CookieHealth()
    monkeypatch.setattr("services.parser.pl_cfg", FakeCfg(None))
    monkeypatch.setattr("services.parser.cookie_health", health_empty)
    with pytest.raises(LoginRequiredError):
        asyncio.run(svc.get_raw_url(short_url))
    assert health_empty.last_failed_url("facebook") == short_url


# ── 6. Percent-encoded secret redaction ────────────────────────────────────────


def test_redact_secrets_scrubs_both_percent_encoded_and_decoded_cookie_values() -> None:
    cookie = "sessionid=123456%3Aabcdef%3A99; ds_user_id=777777; short=%3A"
    text = (
        "raw=123456%3Aabcdef%3A99 "
        "decoded=123456:abcdef:99 "
        "pair_raw=sessionid=123456%3Aabcdef%3A99 "
        "pair_dec=sessionid=123456:abcdef:99 "
        "keep_colon=http://example.com:8080/path"
    )
    out = redact_secrets(text, [cookie])
    assert "123456%3Aabcdef%3A99" not in out
    assert "123456:abcdef:99" not in out
    assert "sessionid=" not in out
    assert "keep_colon=http://example.com:8080/path" in out

    # Short encoded extra secret like "%3A" must not redact ":" in URLs/logs
    assert redact_secrets("https://example.com:8080/path", ["%3A"]) == "https://example.com:8080/path"
