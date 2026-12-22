from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from parsehub.types import AniFile, ImageFile, LivePhotoFile, MusicFile, VideoFile
from PIL import Image

from services.gallery_media import (
    GalleryMediaError,
    GalleryMediaNormalizer,
    UnsupportedGalleryMediaError,
)


def _ffprobe_json(path: Path) -> dict[str, Any]:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    data: dict[str, Any] = json.loads(res.stdout)
    return data


def test_heif_opener_registered_and_music_rejected(tmp_path: Path) -> None:
    assert "HEIF" in Image.OPEN

    audio_path = tmp_path / "track.mp3"
    audio_path.write_bytes(b"fake-mp3")
    normalizer = GalleryMediaNormalizer(tmp_path / "out")

    with pytest.raises(UnsupportedGalleryMediaError):
        asyncio.run(normalizer.normalize_media_file(MusicFile(path=audio_path)))


@pytest.mark.parametrize(
    ("fmt", "ext", "expected_ct", "size"),
    [
        ("JPEG", ".jpg", "image/jpeg", (1200, 4000)),
        ("PNG", ".png", "image/png", (3000, 100)),
        ("GIF", ".gif", "image/gif", (400, 400)),
    ],
)
def test_passthrough_preserves_full_resolution_jpeg_png_gif(
    tmp_path: Path,
    fmt: str,
    ext: str,
    expected_ct: str,
    size: tuple[int, int],
) -> None:
    src = tmp_path / f"sample{ext}"
    img = Image.new("RGB", size, (12, 34, 56))
    img.save(src, format=fmt)

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_media_file(ImageFile(path=src), index=2))

    assert item.kind == "image"
    assert item.content_type == expected_ct
    assert item.path.exists()
    assert item.size_bytes == item.path.stat().st_size
    with Image.open(item.path) as out_img:
        assert out_img.format == fmt
        assert out_img.size == size


def test_static_webp_exif_and_alpha_converted_to_white_bg_full_res_jpeg(tmp_path: Path) -> None:
    src = tmp_path / "tall_alpha.webp"
    # 80x2800 RGBA image; top half transparent, bottom half red; EXIF Orientation=6 (90 deg CW -> 2800x80)
    img = Image.new("RGBA", (80, 2800), (0, 0, 0, 0))
    for x in range(80):
        for y in range(1400, 2800):
            img.putpixel((x, y), (255, 0, 0, 255))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW
    img.save(src, format="WEBP", exif=exif.tobytes())

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_image(src, index=0))

    assert item.kind == "image"
    assert item.content_type == "image/jpeg"
    assert item.path.suffix == ".jpg"
    with Image.open(item.path) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert out.size == (2800, 80)
        # Transparent region composited onto white (255, 255, 255)
        # After 90 CW rotation (transpose ROTATE_270), top half (y < 1400) moves to right half (x >= 1400)
        px1 = out.getpixel((2700, 40))
        assert isinstance(px1, tuple)
        assert px1 > (240, 240, 240)
        px2 = out.getpixel((100, 40))
        assert isinstance(px2, tuple)
        assert px2[0] > 200 and px2[1] < 30 and px2[2] < 30


@pytest.mark.parametrize(("fmt", "ext"), [("HEIF", ".heic"), ("AVIF", ".avif")])
def test_heif_and_avif_converted_to_full_res_jpeg(tmp_path: Path, fmt: str, ext: str) -> None:
    src = tmp_path / f"photo{ext}"
    img = Image.new("RGB", (120, 90), (10, 120, 220))
    img.save(src, format=fmt)

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_image(src, index=1))

    assert item.kind == "image"
    assert item.content_type == "image/jpeg"
    with Image.open(item.path) as out:
        assert out.format == "JPEG"
        assert out.size == (120, 90)


def test_broken_image_uses_ffmpeg_fallback_and_garbage_cleans_temp(tmp_path: Path) -> None:
    # Create a valid BMP (not in passthrough) or a JPEG with corrupted/non-Pillow-openable wrapper?
    # Even simpler: create a valid PNG, then test a file that Pillow cannot open (e.g. raw BMP or monkeypatched)
    # Wait: BMP IS openable by Pillow and will convert via Pillow!
    # To exercise ffmpeg fallback deterministically: create a 1-frame MP4/PPM or corrupt Pillow open?
    # Actually, a 1-frame .y4m or .yuv? No, ffmpeg reads .ppm/.bmp; or we can write a valid JPEG and truncate
    # a trailing byte or test with a valid image where Image.open raises OSError.
    # Let's test real ffmpeg fallback with a valid Y4M (YUV4MPEG2) single-frame file (ffmpeg decodes it, Pillow cannot)!
    src = tmp_path / "broken.jpg"
    # Valid 4x4 YUV4MPEG2 frame (Pillow cannot identify Y4M, ffmpeg decodes it to JPEG)
    y4m_header = b"YUV4MPEG2 W4 H4 F25:1 Ip A0:0 C420\nFRAME\n"
    y4m_data = bytes([128] * (4 * 4 + 2 * 2 + 2 * 2))
    src.write_bytes(y4m_header + y4m_data)

    out_dir = tmp_path / "out"
    normalizer = GalleryMediaNormalizer(out_dir)
    item = asyncio.run(normalizer.normalize_image(src, index=3))

    assert item.kind == "image"
    assert item.content_type == "image/jpeg"
    with Image.open(item.path) as out:
        assert out.format == "JPEG"
        assert out.size == (4, 4)

    # Completely unreadable garbage raises GalleryMediaError and leaves no temp files
    bad = tmp_path / "garbage.jpg"
    bad.write_bytes(b"not an image at all")
    with pytest.raises(GalleryMediaError):
        asyncio.run(normalizer.normalize_image(bad, index=4))
    assert not list(out_dir.glob(".tmp_*"))


def test_animated_webp_transcoded_to_even_h264_mp4(tmp_path: Path) -> None:
    src = tmp_path / "anim.webp"
    f1 = Image.new("RGB", (65, 49), (255, 0, 0))
    f2 = Image.new("RGB", (65, 49), (0, 255, 0))
    f1.save(src, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_image(src, index=5))

    assert item.kind == "video"
    assert item.content_type == "video/mp4"
    assert item.path.suffix == ".mp4"
    info = _ffprobe_json(item.path)
    assert "mp4" in info["format"]["format_name"]
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert vstream["codec_name"] == "h264"
    assert vstream["pix_fmt"] == "yuv420p"
    assert vstream["width"] % 2 == 0
    assert vstream["height"] % 2 == 0
    count_probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(item.path)],
        capture_output=True,
        text=True,
        check=True,
    )
    counted_v = next(s for s in json.loads(count_probe.stdout)["streams"] if s["codec_type"] == "video")
    assert int(counted_v["nb_read_frames"]) >= 2


def _gen_video(path: Path, *ffmpeg_args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *ffmpeg_args, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )


def _has_faststart(mp4_path: Path) -> bool:
    data = mp4_path.read_bytes()
    moov = data.find(b"moov")
    mdat = data.find(b"mdat")
    return moov != -1 and mdat != -1 and moov < mdat


def test_video_h264_aac_and_silent_stream_copy(tmp_path: Path) -> None:
    h264_aac = tmp_path / "h264_aac.mkv"
    _gen_video(
        h264_aac,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
    )
    h264_silent = tmp_path / "h264_silent.mkv"
    _gen_video(
        h264_silent,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
    )

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item1 = asyncio.run(normalizer.normalize_media_file(VideoFile(path=h264_aac), index=0))
    item2 = asyncio.run(normalizer.normalize_media_file(VideoFile(path=h264_silent), index=1))

    for item, expect_audio in [(item1, True), (item2, False)]:
        assert item.kind == "video"
        assert item.content_type == "video/mp4"
        assert _has_faststart(item.path)
        info = _ffprobe_json(item.path)
        vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
        assert vstream["codec_name"] == "h264"
        assert vstream["pix_fmt"] == "yuv420p"
        astreams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        if expect_audio:
            assert astreams and astreams[0]["codec_name"] == "aac"
        else:
            assert not astreams


def test_video_hevc_hev1_retagged_to_hvc1(tmp_path: Path) -> None:
    hevc_hev1 = tmp_path / "hevc_hev1.mp4"
    _gen_video(
        hevc_hev1,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libx265", "-pix_fmt", "yuv420p", "-tag:v", "hev1", "-an",
    )
    src_info = _ffprobe_json(hevc_hev1)
    src_v = next(s for s in src_info["streams"] if s["codec_type"] == "video")
    assert src_v["codec_tag_string"] == "hev1"

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_video(hevc_hev1, index=2))

    assert item.kind == "video"
    assert _has_faststart(item.path)
    out_info = _ffprobe_json(item.path)
    out_v = next(s for s in out_info["streams"] if s["codec_type"] == "video")
    assert out_v["codec_name"] == "hevc"
    assert out_v["codec_tag_string"] == "hvc1"


def test_video_compatible_video_with_incompatible_audio_transcodes_audio_only(tmp_path: Path) -> None:
    src = tmp_path / "h264_opus.mkv"
    _gen_video(
        src,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "libopus",
    )

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_video(src, index=3))

    assert item.kind == "video"
    assert _has_faststart(item.path)
    info = _ffprobe_json(item.path)
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    astream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert vstream["codec_name"] == "h264"
    assert astream["codec_name"] == "aac"


def test_video_vp9_opus_odd_dimensions_transcodes_to_even_h264_aac(tmp_path: Path) -> None:
    src = tmp_path / "vp9_odd.webm"
    _gen_video(
        src,
        "-f", "lavfi", "-i", "testsrc=size=65x49:rate=10:duration=0.3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
        "-c:v", "libvpx-vp9", "-c:a", "libopus",
    )

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_video(src, index=4))

    assert item.kind == "video"
    assert _has_faststart(item.path)
    info = _ffprobe_json(item.path)
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    astream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (
        vstream["codec_name"] == "h264"
        or (vstream["codec_name"] == "hevc" and vstream.get("codec_tag_string") == "hvc1")
    )
    assert vstream["pix_fmt"] == "yuv420p"
    assert vstream["width"] % 2 == 0
    assert vstream["height"] % 2 == 0
    assert astream["codec_name"] == "aac"


def test_live_photo_selects_video_path_and_ani_file_routes_by_container(tmp_path: Path) -> None:
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (64, 64), (0, 128, 255)).save(cover, format="JPEG")
    motion = tmp_path / "motion.mov"
    _gen_video(
        motion,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
    )
    ani_mp4 = tmp_path / "ani.mp4"
    _gen_video(
        ani_mp4,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
    )

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    live_item = asyncio.run(
        normalizer.normalize_media_file(LivePhotoFile(path=cover, video_path=motion), index=5)
    )
    assert live_item.kind == "video"
    assert live_item.content_type == "video/mp4"

    ani_item = asyncio.run(normalizer.normalize_media_file(AniFile(path=ani_mp4), index=6))
    assert ani_item.kind == "video"
    assert ani_item.content_type == "video/mp4"

    with pytest.raises(UnsupportedGalleryMediaError):
        asyncio.run(normalizer.normalize_media_file(LivePhotoFile(path=cover, video_path=None, duration=1), index=7))


def test_ffmpeg_timeout_terminates_process_and_cleans_temp_artifacts(tmp_path: Path) -> None:
    src = tmp_path / "vp9.webm"
    _gen_video(
        src,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libvpx-vp9", "-an",
    )
    out_dir = tmp_path / "out"
    normalizer = GalleryMediaNormalizer(out_dir, probe_timeout=10.0, ffmpeg_timeout=0.001)

    with pytest.raises(GalleryMediaError, match="timed out"):
        asyncio.run(normalizer.normalize_video(src, index=8))

    assert not list(out_dir.glob(".tmp_*"))
    assert not (out_dir / "item_008.mp4").exists()


def test_video_attached_pic_at_index_zero_maps_real_video_and_audio_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (64, 64), (200, 50, 50)).save(cover, format="JPEG")
    src = tmp_path / "with_cover.mkv"
    _gen_video(
        src,
        "-i", str(cover),
        "-f", "lavfi", "-i", "testsrc=size=128x96:rate=10:duration=0.3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
        "-map", "0:v:0",
        "-map", "1:v:0",
        "-map", "2:a:0",
        "-c:v:0", "mjpeg",
        "-c:v:1", "libx264",
        "-pix_fmt:v:1", "yuv420p",
        "-c:a", "aac",
    )
    src_info = _ffprobe_json(src)
    assert src_info["streams"][0]["codec_name"] == "mjpeg"
    assert src_info["streams"][1]["codec_name"] == "h264"
    assert src_info["streams"][1]["width"] == 128
    assert src_info["streams"][2]["codec_name"] == "aac"

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    orig_probe = normalizer._probe_media

    async def probe_with_attached_pic(path: Path) -> dict[str, Any]:
        data = await orig_probe(path)
        data["streams"][0].setdefault("disposition", {})["attached_pic"] = 1
        return data

    monkeypatch.setattr(normalizer, "_probe_media", probe_with_attached_pic)
    item = asyncio.run(normalizer.normalize_video(src, index=9))

    out_info = _ffprobe_json(item.path)
    vstreams = [s for s in out_info["streams"] if s["codec_type"] == "video"]
    astreams = [s for s in out_info["streams"] if s["codec_type"] == "audio"]
    assert len(vstreams) == 1
    assert not (vstreams[0].get("disposition") or {}).get("attached_pic")
    assert vstreams[0]["codec_name"] == "h264"
    assert vstreams[0]["width"] == 128
    assert vstreams[0]["height"] == 96
    assert len(astreams) == 1
    assert astreams[0]["codec_name"] == "aac"


def test_video_non_420_hevc_falls_back_to_h264_yuv420p(tmp_path: Path) -> None:
    hevc_444 = tmp_path / "hevc_444.mp4"
    _gen_video(
        hevc_444,
        "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=0.3",
        "-c:v", "libx265", "-pix_fmt", "yuv444p", "-an",
    )
    src_info = _ffprobe_json(hevc_444)
    src_v = next(s for s in src_info["streams"] if s["codec_type"] == "video")
    assert src_v["codec_name"] == "hevc"
    assert src_v["pix_fmt"] == "yuv444p"

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    item = asyncio.run(normalizer.normalize_video(hevc_444, index=10))

    out_info = _ffprobe_json(item.path)
    out_v = next(s for s in out_info["streams"] if s["codec_type"] == "video")
    assert (
        out_v["codec_name"] == "h264"
        or (out_v["codec_name"] == "hevc" and out_v.get("codec_tag_string") == "hvc1")
    )
    assert out_v["pix_fmt"] == "yuv420p"


def test_run_subprocess_double_cancel_kills_process_synchronously(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import services.gallery_media as gm

    async def scenario() -> None:
        normalizer = GalleryMediaNormalizer(tmp_path / "out")
        proc_started = asyncio.Event()
        term_started = asyncio.Event()
        term_release = asyncio.Event()
        kill_calls: list[int] = []
        orig_create = asyncio.create_subprocess_exec
        orig_term = gm._terminate_process_tree

        async def wrapped_create(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            proc = await orig_create(*args, **kwargs)
            orig_kill = proc.kill

            def tracked_kill() -> None:
                kill_calls.append(proc.pid)
                orig_kill()

            monkeypatch.setattr(proc, "kill", tracked_kill)
            proc_started.set()
            return proc

        async def slow_term(proc: asyncio.subprocess.Process) -> None:
            term_started.set()
            await term_release.wait()
            await orig_term(proc)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", wrapped_create)
        monkeypatch.setattr(gm, "_terminate_process_tree", slow_term)

        task = asyncio.create_task(
            normalizer._run_subprocess(sys.executable, "-c", "import time; time.sleep(30)", timeout=10.0)
        )
        await proc_started.wait()
        task.cancel()
        await term_started.wait()

        # Second cancellation during shielded termination must still kill synchronously
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(kill_calls) >= 1

        term_release.set()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())


def test_isobmff_still_image_not_routed_to_video_and_ffmpeg_jpeg_alpha_white(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    normalizer = GalleryMediaNormalizer(tmp_path / "out")

    async def fake_probe(path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "tags": {"major_brand": "avif"}},
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "av1"}],
        }

    fake_avif = tmp_path / "pic.avif"
    fake_avif.write_bytes(b"not-valid-for-pillow")
    monkeypatch.setattr(normalizer, "_probe_media", fake_probe)
    assert asyncio.run(normalizer._is_video_container(fake_avif)) is False

    # RGBA PNG directly through _ffmpeg_image_to_jpeg composites translucent alpha onto white
    rgba_png = tmp_path / "alpha.png"
    img = Image.new("RGBA", (24, 16), (0, 0, 0, 1))
    for x in range(8, 16):
        for y in range(16):
            img.putpixel((x, y), (0, 0, 0, 128))
    for x in range(16, 24):
        for y in range(16):
            img.putpixel((x, y), (255, 0, 0, 255))
    img.save(rgba_png, format="PNG")
    out_item = asyncio.run(normalizer._ffmpeg_image_to_jpeg(rgba_png, index=11))
    with Image.open(out_item.path) as out_img:
        assert out_img.format == "JPEG"
        a1_px = out_img.getpixel((4, 8))
        a128_px = out_img.getpixel((12, 8))
        red_px = out_img.getpixel((20, 8))
        assert isinstance(a1_px, tuple) and a1_px >= (245, 245, 245)
        assert isinstance(a128_px, tuple) and all(115 <= c <= 140 for c in a128_px)
        assert isinstance(red_px, tuple) and red_px[0] > 230 and red_px[1] < 20


def test_animated_webp_cancel_waits_for_thread_before_rmtree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import threading

    out_dir = tmp_path / "out_cancel"
    normalizer = GalleryMediaNormalizer(out_dir)
    src = tmp_path / "anim.webp"
    src.write_bytes(b"stub")

    entered = threading.Event()
    frames_still_existed = [False]

    def slow_extract(
        _src: Path, frames_dir: Path, cancel_event: threading.Event | None = None, *, max_frames: int = 600
    ) -> Path:
        entered.set()
        assert cancel_event is not None and cancel_event.wait(timeout=5.0)
        frames_still_existed[0] = frames_dir.exists()
        raise GalleryMediaError("cancelled in worker")

    monkeypatch.setattr(normalizer, "_extract_webp_frames_sync", slow_extract)

    async def scenario() -> None:
        task = asyncio.create_task(normalizer._animated_webp_to_mp4(src, index=0))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert frames_still_existed[0] is True
    assert not list(out_dir.glob(".tmp_frames_*"))


def test_hevc_copy_fallback_empty_audio_codec_and_decompression_bomb(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import services.gallery_media as gm

    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"stub")

    async def probe_hevc_empty_audio(path: Path) -> dict[str, Any]:
        return {
            "format": {"format_name": "mov,mp4"},
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p"},
                {"index": 1, "codec_type": "audio", "codec_name": ""},
            ],
        }

    calls: list[tuple[str, ...]] = []

    async def fake_run(*cmd: str, timeout: float, capture_stdout: bool = False) -> bytes:
        calls.append(cmd)
        if "-c" in cmd and "copy" in cmd:
            raise GalleryMediaError("ffmpeg failed (code=1): invalid bitstream")
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"MP4DATA")
        return b""

    monkeypatch.setattr(normalizer, "_probe_media", probe_hevc_empty_audio)
    monkeypatch.setattr(normalizer, "_run_subprocess", fake_run)
    item = asyncio.run(normalizer.normalize_video(src, index=12))
    assert item.kind == "video"
    assert len(calls) == 2
    assert "-c" in calls[0] and "copy" in calls[0]
    assert "-map" in calls[0] and calls[0].count("-map") == 1  # empty audio codec skipped
    assert "hevc_nvenc" in calls[1] and "hvc1" in calls[1]

    # Missing ffmpeg executable wraps OSError cleanly in GalleryMediaError
    async def missing_exec(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("no such binary")

    normalizer2 = GalleryMediaNormalizer(tmp_path / "out2")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_exec)
    with pytest.raises(GalleryMediaError, match="Failed to execute"):
        asyncio.run(normalizer2._run_subprocess("nonexistent-bin", timeout=5.0))

    # DecompressionBombError raises GalleryMediaError directly (no ffmpeg fallback)
    def raise_bomb(_src: Path) -> tuple[str, bool]:
        raise Image.DecompressionBombError("too many pixels")

    monkeypatch.setattr(gm.GalleryMediaNormalizer, "_inspect_image_sync", staticmethod(raise_bomb))
    with pytest.raises(GalleryMediaError, match="safe pixel limit"):
        asyncio.run(normalizer.normalize_image(src, index=13))

    # Animated WebP frame cap raises GalleryMediaError
    webp = tmp_path / "anim_cap.webp"
    frames = [Image.new("RGB", (8, 8), (i * 50, 0, 0)) for i in range(4)]
    frames[0].save(webp, format="WEBP", save_all=True, append_images=frames[1:], duration=50, loop=0)
    frames_dir = tmp_path / "frames_out"
    frames_dir.mkdir()
    with pytest.raises(GalleryMediaError, match="maximum of 2 frames"):
        normalizer._extract_webp_frames_sync(webp, frames_dir, max_frames=2)


def test_gallery_media_errors_strip_host_paths_and_stderr_and_offload_rmtree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import services.gallery_media as gm

    secret_dir = tmp_path / "secret_host_folder"
    secret_dir.mkdir()
    normalizer = GalleryMediaNormalizer(secret_dir / "out")

    with pytest.raises(GalleryMediaError) as vid_exc:
        asyncio.run(normalizer.normalize_video(secret_dir / "missing_vid.mp4"))
    assert "missing_vid.mp4" in str(vid_exc.value)
    assert "secret_host_folder" not in str(vid_exc.value)
    assert str(secret_dir) not in str(vid_exc.value)

    with pytest.raises(GalleryMediaError) as img_exc:
        asyncio.run(normalizer.normalize_image(secret_dir / "missing_img.jpg"))
    assert "missing_img.jpg" in str(img_exc.value)
    assert "secret_host_folder" not in str(img_exc.value)
    assert str(secret_dir) not in str(img_exc.value)

    # Subprocess non-zero exit does not include raw stderr or host paths in exception message
    with pytest.raises(GalleryMediaError) as sub_exc:
        asyncio.run(
            normalizer._run_subprocess(
                sys.executable,
                "-c",
                f"import sys; sys.stderr.write({str(secret_dir / 'leak.mp4')!r}); sys.exit(2)",
                timeout=5.0,
            )
        )
    assert "failed (code=2)" in str(sub_exc.value)
    assert "secret_host_folder" not in str(sub_exc.value)
    assert "leak.mp4" not in str(sub_exc.value)

    # _animated_webp_to_mp4 offloads shutil.rmtree via asyncio.to_thread
    webp = secret_dir / "mini_anim.webp"
    f1 = Image.new("RGB", (16, 16), (255, 0, 0))
    f2 = Image.new("RGB", (16, 16), (0, 255, 0))
    f1.save(webp, format="WEBP", save_all=True, append_images=[f2], duration=80, loop=0)

    to_thread_funcs: list[Any] = []
    orig_to_thread = asyncio.to_thread

    async def tracked_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        to_thread_funcs.append(func)
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(gm.asyncio, "to_thread", tracked_to_thread)
    item = asyncio.run(normalizer.normalize_image(webp, index=0))
    assert item.kind == "video"
    assert shutil.rmtree in to_thread_funcs


def test_terminate_process_tree_skips_already_exited_process(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.gallery_media as gm

    called: list[str] = []

    async def fail_create_subprocess(*args: Any, **kwargs: Any) -> Any:
        called.append("taskkill")
        raise AssertionError("should not spawn taskkill")

    class ExitedProc:
        returncode = 0
        pid = 99999

        def kill(self) -> None:
            called.append("kill")

        async def wait(self) -> int:
            called.append("wait")
            return 0

    monkeypatch.setattr(gm.asyncio, "create_subprocess_exec", fail_create_subprocess)
    if hasattr(gm.os, "killpg"):
        monkeypatch.setattr(gm.os, "killpg", lambda *_args: called.append("killpg"))

    asyncio.run(gm._terminate_process_tree(ExitedProc()))  # type: ignore[arg-type]
    assert called == []


def test_video_av1_tries_hevc_nvenc_then_falls_back_to_cpu_libx264(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    normalizer = GalleryMediaNormalizer(tmp_path / "out")
    src = tmp_path / "reel_av1.mp4"
    src.write_bytes(b"stub")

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

    calls: list[tuple[str, ...]] = []

    async def nvenc_fail_then_cpu_ok(*cmd: str, timeout: float, capture_stdout: bool = False) -> bytes:
        calls.append(cmd)
        out_path = Path(cmd[-1])
        if "hevc_nvenc" in cmd:
            out_path.write_bytes(b"partial")
            raise GalleryMediaError("ffmpeg failed (code=1)")
        out_path.write_bytes(b"CPU_MP4")
        return b""

    monkeypatch.setattr(normalizer, "_probe_media", probe_av1)
    monkeypatch.setattr(normalizer, "_run_subprocess", nvenc_fail_then_cpu_ok)
    item = asyncio.run(normalizer.normalize_video(src, index=14))
    assert item.kind == "video"
    assert item.path.read_bytes() == b"CPU_MP4"
    assert len(calls) == 2
    assert "hevc_nvenc" in calls[0] and "p4" in calls[0] and "26" in calls[0] and "hvc1" in calls[0]
    assert "-c:a" in calls[0] and "copy" in calls[0]
    assert "libx264" in calls[1] and "veryfast" in calls[1] and "20" in calls[1]
    assert "-c:a" in calls[1] and "aac" in calls[1]

    # Timeout and missing-binary errors on NVENC must not trigger CPU fallback.
    for err_msg in ("ffmpeg timed out after 180.0s", "Failed to execute ffmpeg"):
        calls.clear()

        async def nvenc_non_fallback(
            *cmd: str, timeout: float, capture_stdout: bool = False, _msg: str = err_msg
        ) -> bytes:
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"partial")
            raise GalleryMediaError(_msg)

        monkeypatch.setattr(normalizer, "_run_subprocess", nvenc_non_fallback)
        with pytest.raises(GalleryMediaError, match=err_msg):
            asyncio.run(normalizer.normalize_video(src, index=15))
        assert len(calls) == 1
        assert not list((tmp_path / "out").glob(".tmp_*"))

    # Empty MP4 output from NVENC exit-0 must still fall back to CPU libx264.
    calls.clear()

    async def nvenc_empty_then_cpu_ok(*cmd: str, timeout: float, capture_stdout: bool = False) -> bytes:
        calls.append(cmd)
        out_path = Path(cmd[-1])
        if "hevc_nvenc" in cmd:
            out_path.write_bytes(b"")
            return b""
        out_path.write_bytes(b"CPU_AFTER_EMPTY")
        return b""

    monkeypatch.setattr(normalizer, "_run_subprocess", nvenc_empty_then_cpu_ok)
    item2 = asyncio.run(normalizer.normalize_video(src, index=16))
    assert item2.path.read_bytes() == b"CPU_AFTER_EMPTY"
    assert len(calls) == 2
