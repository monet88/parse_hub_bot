import asyncio
import hashlib
import io
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from parsehub.types import DownloadResult, ImageFile, VideoFile
from parsehub.utils import downloader as ph_downloader
from parsehub.utils.media_info import MediaInfo
from pyrogram import raw, types

from repo.settings.schema import SettingsConfig
from services.media import ProcessedMedia, process_media_files, resolve_media_info
from services.pipeline import ParsePipeline, PipelineProgressCallback
from utils.fast_upload import (
    BIG_POOL_THRESHOLD,
    PART_SIZE,
    MediaUploadPool,
    fast_save_file,
    fast_send_media_group,
)
from utils.parsehub_speed import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_MIN_SPLIT_SIZE,
    _inproc_run_ytdlp_download,
    _inproc_run_ytdlp_json,
    _parse_cli_to_ydl_opts,
    configure_parsehub_speed,
)


class _FakeSession:
    def __init__(self, name: str, *, delay: float = 0.0, fail_on_part: int | None = None) -> None:
        self.name = name
        self.delay = delay
        self.fail_on_part = fail_on_part
        self.calls: list[Any] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.stopped = False
        self._must_stay_stopped = False
        self.is_started = asyncio.Event()
        self.is_started.set()

    async def invoke(self, rpc: Any) -> bool:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.fail_on_part is not None and getattr(rpc, "file_part", None) == self.fail_on_part:
                raise RuntimeError("dc reset")
            self.calls.append(rpc)
            return True
        finally:
            self.in_flight -= 1

    async def stop(self) -> None:
        self.stopped = True
        self._must_stay_stopped = True
        self.is_started.clear()


class _FakeClient:
    def __init__(self, *, delay: float = 0.0, fail_on_part: int | None = None) -> None:
        self.save_file_semaphore = asyncio.Semaphore(4)
        self.me = SimpleNamespace(is_premium=False)
        self.executor = None
        self._next_id = 100
        self.main_media = _FakeSession("main", delay=delay, fail_on_part=fail_on_part)
        self.temp_sessions: list[_FakeSession] = []
        self._delay = delay
        self._fail_on_part = fail_on_part

        class _Storage:
            async def dc_id(self) -> int:
                return 5

        self.storage = _Storage()

    def rnd_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def get_session(self, dc_id: int, *, is_media: bool = False, temporary: bool = False) -> _FakeSession:
        if not temporary:
            return self.main_media
        sess = _FakeSession(
            f"temp-{len(self.temp_sessions)}",
            delay=self._delay,
            fail_on_part=self._fail_on_part if not self.temp_sessions else None,
        )
        self.temp_sessions.append(sess)
        return sess


def test_fast_save_file_small_file_uses_4_workers_on_single_session_and_valid_md5() -> None:
    payload = b"a" * (PART_SIZE * 6 + 123)
    client = _FakeClient(delay=0.01)
    pool = MediaUploadPool(client)  # type: ignore[arg-type]
    bio = io.BytesIO(payload)
    bio.name = "clip.mp4"

    res = asyncio.run(fast_save_file(client, pool, bio))  # type: ignore[arg-type]
    assert isinstance(res, raw.types.InputFile)
    assert res.parts == 7
    assert res.md5_checksum == hashlib.md5(payload).hexdigest()
    assert len(client.temp_sessions) == 0
    assert client.main_media.max_in_flight > 1
    assert sorted(c.file_part for c in client.main_media.calls) == list(range(7))


def test_fast_save_file_big_file_uses_reusable_pool_and_closes_cleanly() -> None:
    payload = b"x" * (BIG_POOL_THRESHOLD + PART_SIZE)
    client = _FakeClient(delay=0.002)
    pool = MediaUploadPool(client, pool_size=4)  # type: ignore[arg-type]
    bio = io.BytesIO(payload)
    bio.name = "big.mp4"

    async def run() -> tuple[Any, int, int]:
        out1 = await fast_save_file(client, pool, bio)  # type: ignore[arg-type]
        created_after_first = len(client.temp_sessions)
        bio.seek(0)
        await fast_save_file(client, pool, bio)  # type: ignore[arg-type]
        created_after_second = len(client.temp_sessions)
        await pool.close()
        return out1, created_after_first, created_after_second

    out, first_n, second_n = asyncio.run(run())
    assert isinstance(out, raw.types.InputFileBig)
    assert first_n == 4
    assert second_n == 4
    assert all(s.stopped for s in client.temp_sessions)
    assert sum(len(s.calls) for s in client.temp_sessions) == out.parts * 2


def test_fast_save_file_discards_failed_pooled_session_and_raises() -> None:
    payload = b"y" * (BIG_POOL_THRESHOLD + PART_SIZE)
    client = _FakeClient(delay=0.001, fail_on_part=0)
    pool = MediaUploadPool(client, pool_size=4)  # type: ignore[arg-type]
    bio = io.BytesIO(payload)
    bio.name = "fail.mp4"

    with pytest.raises(RuntimeError, match="dc reset"):
        asyncio.run(fast_save_file(client, pool, bio))  # type: ignore[arg-type]
    assert client.temp_sessions[0].stopped is True


def test_fast_send_media_group_uploads_concurrently_and_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    max_active = 0
    sent_rpc: list[Any] = []

    class FakeItem(types.InputMediaPhoto):
        def __init__(self, idx: int) -> None:
            super().__init__(media=f"p{idx}.jpg", caption=f"cap-{idx}")
            self._idx = idx

        async def write(self, *, client: Any, chat_id: Any = None, **kwargs: Any) -> Any:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.02 if self._idx == 0 else 0.005)
                return f"uploaded-{self._idx}"
            finally:
                active -= 1

    class FakeGroupClient:
        _id = 0

        def rnd_id(self) -> int:
            self._id += 1
            return self._id

        async def resolve_peer(self, chat_id: Any) -> str:
            return f"peer-{chat_id}"

        async def invoke(self, rpc: Any, **kwargs: Any) -> Any:
            sent_rpc.append(rpc)
            return "raw_resp"

    async def fake_parse_entities(client: Any, text: str, parse_mode: Any, entities: Any) -> dict[str, Any]:
        return {"message": text or "", "entities": []}

    async def fake_get_reply_to(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_parse_messages(client: Any, messages: Any) -> list[str]:
        return ["m0", "m1", "m2"]

    monkeypatch.setattr("utils.fast_upload.utils.parse_text_entities", fake_parse_entities)
    monkeypatch.setattr("utils.fast_upload.utils.get_reply_to", fake_get_reply_to)
    monkeypatch.setattr("utils.fast_upload.utils.parse_messages", fake_parse_messages)

    items = [FakeItem(0), FakeItem(1), FakeItem(2)]
    res = asyncio.run(fast_send_media_group(FakeGroupClient(), 42, items))  # type: ignore[arg-type]
    assert res == ["m0", "m1", "m2"]
    assert max_active >= 2
    assert [m.media for m in sent_rpc[0].multi_media] == ["uploaded-0", "uploaded-1", "uploaded-2"]
    assert [m.message for m in sent_rpc[0].multi_media] == ["cap-0", "cap-1", "cap-2"]


def test_parsehub_speed_tunes_segment_downloader_and_inproc_ytdlp(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_parsehub_speed()
    sd_default = ph_downloader.SegmentDownloader("https://cdn.example/v.mp4")
    assert sd_default.min_split_size == DEFAULT_MIN_SPLIT_SIZE
    assert sd_default.chunk_size == DEFAULT_CHUNK_SIZE

    sd_custom = ph_downloader.SegmentDownloader(
        "https://cdn.example/v.mp4", min_split_size=512 * 1024, chunk_size=16 * 1024
    )
    assert sd_custom.min_split_size == 512 * 1024
    assert sd_custom.chunk_size == 16 * 1024

    captured: list[dict[str, Any]] = []

    class FakeYDL:
        validate_outtmpl = staticmethod(lambda tmpl: None)

        def __init__(self, opts: dict[str, Any]) -> None:
            captured.append(dict(opts))

        def __enter__(self) -> "FakeYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            return {"title": "t", "url": url}

        def sanitize_info(self, info: dict[str, Any]) -> dict[str, Any]:
            return info

        def process_ie_result(self, info: dict[str, Any], download: bool = True) -> None:
            captured[-1]["processed"] = info["title"]

    monkeypatch.setattr("utils.parsehub_speed.yt_dlp.YoutubeDL", FakeYDL)
    info = asyncio.run(_inproc_run_ytdlp_json("https://example.com/v", ["--quiet", "--no-playlist"]))
    assert info["title"] == "t"
    assert captured[0]["proxy"] == ""

    asyncio.run(
        _inproc_run_ytdlp_download(
            info,
            ["--quiet", "-S", "vcodec:h264"],
            outtmpl="/tmp/v.%(ext)s",
            connections=8,
        )
    )
    assert captured[1]["concurrent_fragment_downloads"] == 8
    assert captured[1]["format_sort"] == ["res", "vcodec:h264"]
    assert captured[1]["processed"] == "t"


def test_pipeline_progress_callback_is_non_blocking_and_coalesces() -> None:
    gate = asyncio.Event()
    reported: list[str] = []

    class SlowReporter:
        async def report(self, text: str) -> None:
            reported.append(text)
            if len(reported) == 1:
                await gate.wait()

        async def report_error(self, stage: str, error: Exception) -> None:
            pass

        async def dismiss(self) -> None:
            pass

    async def scenario() -> None:
        cb = PipelineProgressCallback(SlowReporter(), _t=lambda s: s)  # type: ignore[arg-type]
        await cb(25, 100, "bytes")
        await asyncio.sleep(0)
        # Subsequent rapid updates must return immediately while the first report is blocked.
        await asyncio.wait_for(cb(50, 100, "bytes"), timeout=0.05)
        await asyncio.wait_for(cb(75, 100, "bytes"), timeout=0.05)
        gate.set()
        await asyncio.sleep(0.02)
        await cb.close()

    asyncio.run(scenario())
    assert reported == ["下 载 中... | 25%", "下 载 中... | 75%"]


def test_resolve_media_info_skips_probe_for_unchanged_file_and_process_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    p = tmp_path / "video.mp4"
    p.write_bytes(b"mp4")
    vf = VideoFile(path=p, width=1080, height=1920, duration=15)
    pm = ProcessedMedia(vf, [p])

    probe_calls: list[str] = []

    def fake_read(path: str) -> MediaInfo:
        probe_calls.append(path)
        return MediaInfo(width=720, height=1280, duration=9)

    monkeypatch.setattr("services.media.MediaInfoReader.read", staticmethod(fake_read))
    assert resolve_media_info(pm, str(p)) == (1080, 1920, 15)
    assert probe_calls == []

    # Converted file path triggers probe.
    remuxed = tmp_path / "video_remux.mp4"
    assert resolve_media_info(ProcessedMedia(vf, [remuxed]), str(remuxed)) == (720, 1280, 9)
    assert probe_calls == [str(remuxed)]

    # Multi-file process_media_files runs concurrently while preserving order.
    active = 0
    max_active = 0

    class FakeUnit:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def process(self, file_path: Path) -> Any:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.02 if file_path.name == "a.mp4" else 0.005)
                return SimpleNamespace(output_paths=[file_path], temp_dir=None)
            finally:
                active -= 1

    monkeypatch.setattr("services.media.MediaProcessingUnit", FakeUnit)
    dr = DownloadResult(
        [VideoFile(path=tmp_path / "a.mp4"), VideoFile(path=tmp_path / "b.mp4"), VideoFile(path=tmp_path / "c.mp4")],
        tmp_path,
    )
    out = asyncio.run(process_media_files(dr))
    assert [Path(item.source.path).name for item in out] == ["a.mp4", "b.mp4", "c.mp4"]
    assert max_active >= 2


def test_parsehub_speed_disables_ignoreerrors_and_cleans_partial_on_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parsed_opts = _parse_cli_to_ydl_opts(["--quiet", "-S", "vcodec:h264"])
    assert parsed_opts["ignoreerrors"] is False
    assert parsed_opts["format_sort"] == ["res", "vcodec:h264"]

    keep_file = tmp_path / "keep.txt"
    keep_file.write_bytes(b"keep")
    captured: dict[str, Any] = {}
    partial_seen_in_fallback: list[bool] = []

    class FallbackYDL:
        validate_outtmpl = staticmethod(lambda tmpl: None)

        def __init__(self, opts: dict[str, Any]) -> None:
            captured["opts"] = dict(opts)
            self._out_dir = Path(opts["outtmpl"]).parent

        def __enter__(self) -> "FallbackYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def process_ie_result(self, info: dict[str, Any], download: bool = True) -> None:
            (self._out_dir / "video.f137.mp4.part").write_bytes(b"partial")
            raise RuntimeError("HTTP 403 expired")

        def download(self, urls: list[str]) -> None:
            captured["fallback_urls"] = list(urls)
            partial_seen_in_fallback.append((self._out_dir / "video.f137.mp4.part").exists())

    monkeypatch.setattr("utils.parsehub_speed.yt_dlp.YoutubeDL", FallbackYDL)
    asyncio.run(
        _inproc_run_ytdlp_download(
            {"title": "ig", "webpage_url": "https://www.instagram.com/reel/abc/"},
            ["--quiet", "-S", "vcodec:h264"],
            outtmpl=str(tmp_path / "video.%(ext)s"),
            connections=8,
        )
    )
    assert captured["opts"]["ignoreerrors"] is False
    assert captured["opts"]["noplaylist"] is True
    assert captured["fallback_urls"] == ["https://www.instagram.com/reel/abc/"]
    assert partial_seen_in_fallback == [False]
    assert keep_file.exists()


def test_media_upload_pool_concurrent_discard_partial_failure_and_idle_close() -> None:
    async def scenario() -> None:
        # 1. Concurrent leases: discarding a session while another lease holds it defers stop().
        client = _FakeClient()
        pool = MediaUploadPool(client, pool_size=2, idle_timeout=0.05)  # type: ignore[arg-type]
        async with pool.lease(5) as s_a:
            async with pool.lease(5) as s_b:
                assert s_a[0] is s_b[0]
                await pool.discard(s_a[0])
                assert s_a[0].stopped is False
            # Lease B exited, Lease A still holds s_a[0].
            assert s_a[0].stopped is False
        # Both leases exited -> retired session is now stopped.
        assert s_a[0].stopped is True
        assert s_a[1].stopped is False

        # 2. Idle timer automatically closes remaining healthy pooled session.
        await asyncio.sleep(0.09)
        assert s_a[1].stopped is True

        # 3. Partial get_session failure stops already-created temporary sessions.
        created: list[_FakeSession] = []

        class PartialFailClient(_FakeClient):
            async def get_session(self, dc_id: int, *, is_media: bool = False, temporary: bool = False) -> _FakeSession:
                if len(created) == 2:
                    raise RuntimeError("dc connect failed")
                sess = _FakeSession(f"partial-{len(created)}")
                created.append(sess)
                return sess

        fail_pool = MediaUploadPool(PartialFailClient(), pool_size=4)
        with pytest.raises(RuntimeError, match="dc connect failed"):
            async with fail_pool.lease(5):
                pass
        assert len(created) == 2
        assert all(s.stopped for s in created)

    asyncio.run(scenario())


def test_fast_save_file_cancellation_cancels_workers_immediately() -> None:
    async def scenario() -> None:
        payload = b"z" * (PART_SIZE * 6)
        client = _FakeClient(delay=2.0)
        pool = MediaUploadPool(client)  # type: ignore[arg-type]
        bio = io.BytesIO(payload)
        bio.name = "slow.mp4"

        task = asyncio.create_task(fast_save_file(client, pool, bio))  # type: ignore[arg-type]
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=0.3)

    asyncio.run(scenario())


def test_fast_send_media_group_and_process_media_files_cancel_siblings_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sibling_cancelled = False

    class FailingItem(types.InputMediaPhoto):
        def __init__(self, idx: int) -> None:
            super().__init__(media=f"p{idx}.jpg")
            self._idx = idx

        async def write(self, *, client: Any, chat_id: Any = None, **kwargs: Any) -> Any:
            nonlocal sibling_cancelled
            if self._idx == 0:
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    sibling_cancelled = True
                    raise
            await asyncio.sleep(0.01)
            raise ValueError("bad media item")

    with pytest.raises(ValueError, match="bad media item"):
        asyncio.run(fast_send_media_group(SimpleNamespace(), 1, [FailingItem(0), FailingItem(1)]))  # type: ignore[arg-type]
    assert sibling_cancelled is True

    proc_cancelled = False

    class FailingUnit:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def process(self, file_path: Path) -> Any:
            nonlocal proc_cancelled
            if file_path.name == "a.mp4":
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    proc_cancelled = True
                    raise
            await asyncio.sleep(0.01)
            raise RuntimeError("ffmpeg boom")

    monkeypatch.setattr("services.media.MediaProcessingUnit", FailingUnit)
    dr = DownloadResult(
        [
            VideoFile(path=tmp_path / "a.mp4", width=640, height=360, duration=5),
            VideoFile(path=tmp_path / "b.mp4", width=640, height=360, duration=5),
        ],
        tmp_path,
    )
    with pytest.raises(RuntimeError, match="ffmpeg boom"):
        asyncio.run(process_media_files(dr))
    assert proc_cancelled is True


def test_resolve_media_info_probes_video_missing_duration_and_skips_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vid = tmp_path / "threads.mp4"
    vid.write_bytes(b"mp4")
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"jpg")
    probes: list[str] = []

    def fake_read(path: str) -> MediaInfo:
        probes.append(path)
        return MediaInfo(width=1080, height=1920, duration=14)

    monkeypatch.setattr("services.media.MediaInfoReader.read", staticmethod(fake_read))

    # Video with width/height but duration=0 (e.g. Threads / failed initial probe) must still probe for duration.
    vf = VideoFile(path=vid, width=1080, height=1920, duration=1)
    vf.duration = 0
    threads_vid = ProcessedMedia(vf, [vid])
    assert resolve_media_info(threads_vid, str(vid)) == (1080, 1920, 14)
    assert probes == [str(vid)]

    # Unchanged image with width/height must NOT probe for duration.
    unchanged_img = ProcessedMedia(ImageFile(path=img, width=1080, height=1920), [img])
    assert resolve_media_info(unchanged_img, str(img)) == (1080, 1920, 0)
    assert probes == [str(vid)]


def test_pipeline_progress_callback_ignores_calls_after_close() -> None:
    reported: list[str] = []

    class RecordingReporter:
        async def report(self, text: str) -> None:
            reported.append(text)

        async def report_error(self, stage: str, error: Exception) -> None:
            pass

        async def dismiss(self) -> None:
            pass

    async def scenario() -> None:
        cb = PipelineProgressCallback(RecordingReporter(), _t=lambda s: s)  # type: ignore[arg-type]
        await cb.close()
        await cb(50, 100, "bytes")
        await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert reported == []


def test_fast_save_file_basename_boolfalse_and_session_cancelled_error(tmp_path: Path) -> None:
    # 1. File path uses basename (no local directory leak); nameless BytesIO falls back to file.jpg.
    clip = tmp_path / "nested" / "clip.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"a" * 1024)
    client = _FakeClient()
    pool = MediaUploadPool(client)  # type: ignore[arg-type]

    res_path = asyncio.run(fast_save_file(client, pool, clip))  # type: ignore[arg-type]
    assert isinstance(res_path, raw.types.InputFile)
    assert res_path.name == "clip.mp4"

    res_nameless = asyncio.run(fast_save_file(client, pool, io.BytesIO(b"b" * 512)))  # type: ignore[arg-type]
    assert isinstance(res_nameless, raw.types.InputFile)
    assert res_nameless.name == "file.jpg"

    # 2. BoolFalse return value fails fast instead of silently uploading corrupt chunks.
    class RejectingSession(_FakeSession):
        async def invoke(self, rpc: Any) -> bool:
            return False

    reject_client = _FakeClient()
    reject_client.main_media = RejectingSession("reject")
    with pytest.raises(RuntimeError, match="rejected file part"):
        asyncio.run(fast_save_file(reject_client, pool, io.BytesIO(b"c" * 512)))  # type: ignore[arg-type]

    # 3. External CancelledError from session.invoke() fails fast without deadlocking producer.
    class DisconnectedSession(_FakeSession):
        async def invoke(self, rpc: Any) -> bool:
            raise asyncio.CancelledError("session stopped")

    disc_client = _FakeClient()
    disc_client.main_media = DisconnectedSession("disc")
    with pytest.raises(RuntimeError, match="cancelled by session"):
        asyncio.run(
            asyncio.wait_for(
                fast_save_file(disc_client, pool, io.BytesIO(b"d" * (PART_SIZE * 6))),  # type: ignore[arg-type]
                timeout=1.0,
            )
        )


def test_media_upload_pool_reusable_after_idle_close_and_rejects_after_permanent_close() -> None:
    async def scenario() -> None:
        client = _FakeClient()
        pool = MediaUploadPool(client, pool_size=2, idle_timeout=0.04)  # type: ignore[arg-type]
        async with pool.lease(5) as first:
            assert len(first) == 2
        await asyncio.sleep(0.08)
        assert all(s.stopped for s in first)

        # Idle drain does NOT permanently close the pool.
        async with pool.lease(5) as second:
            assert len(second) == 2
            assert second[0] is not first[0]

        # Permanent close stops sessions and rejects future leases.
        await pool.close()
        assert all(s.stopped for s in second)
        with pytest.raises(RuntimeError, match="closed"):
            async with pool.lease(5):
                pass

    asyncio.run(scenario())


def test_parsehub_speed_redacts_secrets_in_errors_and_cleans_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class SecretFailYDL:
        validate_outtmpl = staticmethod(lambda tmpl: None)

        def __init__(self, opts: dict[str, Any]) -> None:
            self._logger = opts["logger"]

        def __enter__(self) -> "SecretFailYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            self._logger.error("proxy http://alice:topsecretpass@proxy.example:8080 cookie supersecretcookie123")
            raise RuntimeError("boom")

    monkeypatch.setattr("utils.parsehub_speed.yt_dlp.YoutubeDL", SecretFailYDL)
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(
            _inproc_run_ytdlp_json(
                "https://example.com/v",
                ["--quiet"],
                proxy="http://alice:topsecretpass@proxy.example:8080",
                cookie_text="sessionid=supersecretcookie123",
            )
        )
    msg = str(exc_info.value)
    assert "topsecretpass" not in msg
    assert "supersecretcookie123" not in msg
    assert "[REDACTED]@" in msg

    keep = tmp_path / "keep.txt"
    keep.write_bytes(b"keep")
    worker_done = threading.Event()

    def slow_dl(*args: Any, **kwargs: Any) -> None:
        cancel_event = kwargs["cancel_event"]
        cancel_event.wait(timeout=2.0)
        (tmp_path / "partial.mp4.part").write_bytes(b"late")
        worker_done.set()

    monkeypatch.setattr("utils.parsehub_speed._download_info_sync", slow_dl)

    async def cancel_scenario() -> None:
        task = asyncio.create_task(
            _inproc_run_ytdlp_download(
                {"title": "v"},
                ["--quiet"],
                outtmpl=str(tmp_path / "video.%(ext)s"),
                connections=4,
            )
        )
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(worker_done.wait, 2.0)
        await asyncio.sleep(0.05)

    asyncio.run(cancel_scenario())
    assert not (tmp_path / "partial.mp4.part").exists()
    assert keep.exists()


def test_pipeline_cleans_output_dir_on_post_download_cancel_and_preserves_inner_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dl_dir = tmp_path / "post_dl_cancel"
    dl_dir.mkdir()
    vid = dl_dir / "v.mp4"
    vid.write_bytes(b"mp4")

    class FakeParseResult:
        platform = None
        type = None
        media = [SimpleNamespace(path=vid)]

        async def download(self, *args: Any, **kwargs: Any) -> DownloadResult:
            return DownloadResult(VideoFile(path=vid, width=640, height=360, duration=5), dl_dir)

    class FakeReporter:
        def __init__(self) -> None:
            self.errors: list[tuple[str, Exception]] = []

        async def report(self, text: str) -> None:
            pass

        async def report_error(self, stage: str, error: Exception) -> None:
            self.errors.append((stage, error))

        async def dismiss(self) -> None:
            pass

    async def cancel_process(_dr: Any) -> list[ProcessedMedia]:
        raise asyncio.CancelledError

    monkeypatch.setattr("services.pipeline.process_media_files", cancel_process)
    monkeypatch.setattr("services.pipeline.bs", SimpleNamespace(download_dir=tmp_path, debug_skip_cleanup=False))
    monkeypatch.setattr(
        "services.pipeline.pl_cfg", SimpleNamespace(roll_downloader_proxy=lambda _pid: None)
    )
    monkeypatch.setattr(
        "services.pipeline.ParseService",
        lambda: SimpleNamespace(get_platform=lambda _u: SimpleNamespace(id="other")),
    )

    reporter = FakeReporter()
    with pytest.raises(asyncio.CancelledError):
        with ParsePipeline(
            "https://example.com/1",
            "https://example.com/1",
            reporter,
            parse_result=FakeParseResult(),
            singleflight=False,
            t=lambda s: s,  # type: ignore[arg-type]
        ) as pipe:
            asyncio.run(pipe.run())
    assert not dl_dir.exists()

    # Inner TimeoutError must NOT be rewritten to "[stage] 超时 (>1800s)".
    async def inner_timeout_scenario() -> None:
        rep = FakeReporter()
        pipe = ParsePipeline(
            "https://example.com/2",
            "https://example.com/2",
            rep,
            singleflight=False,
            t=lambda s: s,  # type: ignore[arg-type]
        )

        async def raise_inner() -> int:
            raise TimeoutError("upstream CDN read timed out after 10s")

        res = await pipe._step("下载", raise_inner, timeout=1800, retries=0)
        assert res is None
        assert len(rep.errors) == 1
        assert "1800" not in str(rep.errors[0][1])
        assert "upstream CDN read timed out" in str(rep.errors[0][1])

    asyncio.run(inner_timeout_scenario())
    assert SettingsConfig().video_cover is False
