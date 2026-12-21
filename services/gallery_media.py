from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pillow_heif
from parsehub.types import AnyMediaFile, LivePhotoFile, MusicFile, VideoFile
from PIL import Image, ImageOps, ImageSequence

pillow_heif.register_heif_opener()

_PASSTHROUGH_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "GIF": (".gif", "image/gif"),
}

_VIDEO_CONTAINERS = frozenset(
    {"mp4", "mov", "m4a", "3gp", "3g2", "mj2", "matroska", "webm", "avi", "flv", "mpegts", "asf", "ogg"}
)


class GalleryMediaError(RuntimeError):
    """Base error for iOS gallery media normalization."""


class UnsupportedGalleryMediaError(GalleryMediaError):
    """Raised when a media item cannot be normalized for iOS Photos."""


@dataclass(frozen=True)
class NormalizedGalleryItem:
    path: Path
    kind: Literal["image", "video"]
    content_type: str
    filename: str
    size_bytes: int


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    pid = getattr(proc, "pid", None)
    if os.name == "nt":
        if pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    await asyncio.wait_for(killer.wait(), timeout=10)
                except TimeoutError:
                    killer.kill()
                    await killer.wait()
            except Exception:
                pass
        with suppress(ProcessLookupError, OSError):
            proc.kill()
    else:
        if pid:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if killpg is not None and sigkill is not None:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    killpg(pid, sigkill)
            else:
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
        else:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
    with suppress(Exception):
        await proc.wait()


async def _drain_stream(stream: asyncio.StreamReader | None, *, max_bytes: int | None = None) -> bytes:
    if stream is None:
        return b""
    buf = bytearray()
    while chunk := await stream.read(4096):
        buf.extend(chunk)
        if max_bytes is not None and len(buf) > max_bytes:
            del buf[:-max_bytes]
    return bytes(buf)


class GalleryMediaNormalizer:
    """Normalize downloaded media into iOS Photos-compatible files."""

    def __init__(
        self,
        output_dir: Path,
        *,
        probe_timeout: float = 30.0,
        ffmpeg_timeout: float = 180.0,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.probe_timeout = probe_timeout
        self.ffmpeg_timeout = ffmpeg_timeout

    async def normalize_media_file(self, media_file: AnyMediaFile, *, index: int = 0) -> NormalizedGalleryItem:
        if isinstance(media_file, MusicFile):
            raise UnsupportedGalleryMediaError("Audio/music media is not supported for iOS gallery delivery")
        if isinstance(media_file, LivePhotoFile):
            if not media_file.video_path:
                raise UnsupportedGalleryMediaError("LivePhotoFile is missing video_path")
            return await self.normalize_video(Path(media_file.video_path), index=index)
        if isinstance(media_file, VideoFile):
            return await self.normalize_video(Path(media_file.path), index=index)
        src = Path(media_file.path)
        if await self._is_video_container(src):
            return await self.normalize_video(src, index=index)
        return await self.normalize_image(src, index=index)

    async def normalize_video(self, file_path: Path, *, index: int = 0) -> NormalizedGalleryItem:
        src = Path(file_path)
        if not src.exists():
            raise GalleryMediaError(f"Video file not found: {src}")

        probe = await self._probe_media(src)
        streams: list[dict[str, Any]] = probe.get("streams", [])
        vstream = next(
            (
                s
                for s in streams
                if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
            ),
            None,
        )
        if vstream is None:
            raise UnsupportedGalleryMediaError(f"No video stream found in {src.name}")
        astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

        vcodec = str(vstream.get("codec_name") or "").lower()
        pix_fmt = str(vstream.get("pix_fmt") or "").lower()
        bits = str(vstream.get("bits_per_raw_sample") or "")
        acodec = str(astream.get("codec_name") or "").lower() if astream is not None else None

        is_h264_8bit = vcodec == "h264" and pix_fmt == "yuv420p" and bits in ("", "8")
        is_hevc = vcodec in ("hevc", "h265")
        video_compat = is_h264_8bit or is_hevc
        audio_compat = acodec in (None, "aac")

        dest = self._output_path(index, ".mp4")
        tmp = self._temp_path(index, ".mp4")
        cmd = [
            "ffmpeg",
            "-nostats",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
        ]
        if video_compat and audio_compat:
            cmd.extend(["-c", "copy"])
            if is_hevc:
                cmd.extend(["-tag:v", "hvc1"])
        elif video_compat:
            cmd.extend(["-c:v", "copy"])
            if is_hevc:
                cmd.extend(["-tag:v", "hvc1"])
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-pix_fmt", "yuv420p"])
            if acodec is not None:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            else:
                cmd.append("-an")
        cmd.extend(["-movflags", "+faststart", "-y", str(tmp)])

        try:
            await self._run_subprocess(*cmd, timeout=self.ffmpeg_timeout)
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise GalleryMediaError(f"ffmpeg produced empty MP4 output for {src.name}")
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return self._build_item(dest, kind="video", content_type="video/mp4")

    async def _is_video_container(self, src: Path) -> bool:
        if not src.exists():
            return False
        try:
            await asyncio.to_thread(self._inspect_image_sync, src)
            return False
        except (OSError, SyntaxError, ValueError):
            pass
        try:
            probe = await self._probe_media(src)
        except GalleryMediaError:
            return False
        fmt_name = str((probe.get("format") or {}).get("format_name") or "").lower()
        return any(part in _VIDEO_CONTAINERS for part in fmt_name.split(","))

    async def _probe_media(self, src: Path) -> dict[str, Any]:
        raw = await self._run_subprocess(
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(src),
            timeout=self.probe_timeout,
            capture_stdout=True,
        )
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise GalleryMediaError(f"ffprobe returned invalid JSON for {src.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise GalleryMediaError(f"ffprobe returned unexpected payload for {src.name}")
        return data

    async def normalize_image(self, file_path: Path, *, index: int = 0) -> NormalizedGalleryItem:
        src = Path(file_path)
        if not src.exists():
            raise GalleryMediaError(f"Image file not found: {src}")

        try:
            fmt, is_animated = await asyncio.to_thread(self._inspect_image_sync, src)
        except (OSError, SyntaxError, ValueError):
            return await self._ffmpeg_image_to_jpeg(src, index=index)

        if fmt == "WEBP" and is_animated:
            return await self._animated_webp_to_mp4(src, index=index)

        if fmt in _PASSTHROUGH_FORMATS:
            ext, content_type = _PASSTHROUGH_FORMATS[fmt]
            dest = self._output_path(index, ext)
            await asyncio.to_thread(self._atomic_copy_sync, src, dest)
            return self._build_item(dest, kind="image", content_type=content_type)

        dest = self._output_path(index, ".jpg")
        try:
            await asyncio.to_thread(self._convert_image_to_jpeg_sync, src, dest)
        except (OSError, SyntaxError, ValueError):
            return await self._ffmpeg_image_to_jpeg(src, index=index)
        return self._build_item(dest, kind="image", content_type="image/jpeg")

    async def _animated_webp_to_mp4(self, src: Path, *, index: int) -> NormalizedGalleryItem:
        dest = self._output_path(index, ".mp4")
        tmp = self._temp_path(index, ".mp4")
        try:
            try:
                await self._run_subprocess(
                    "ffmpeg",
                    "-nostats",
                    "-loglevel",
                    "error",
                    "-i",
                    str(src),
                    "-vf",
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    "-movflags",
                    "+faststart",
                    "-y",
                    str(tmp),
                    timeout=self.ffmpeg_timeout,
                )
            except GalleryMediaError:
                tmp.unlink(missing_ok=True)
                await self._animated_webp_frames_to_mp4(src, tmp)

            if not tmp.exists() or tmp.stat().st_size == 0:
                raise GalleryMediaError(f"ffmpeg produced empty MP4 for animated WebP {src.name}")
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return self._build_item(dest, kind="video", content_type="video/mp4")

    async def _animated_webp_frames_to_mp4(self, src: Path, tmp_mp4: Path) -> None:
        frames_dir = self.output_dir / f".tmp_frames_{uuid.uuid4().hex[:8]}"
        frames_dir.mkdir(parents=True, exist_ok=True)
        try:
            fps = await asyncio.to_thread(self._extract_webp_frames_sync, src, frames_dir)
            await self._run_subprocess(
                "ffmpeg",
                "-nostats",
                "-loglevel",
                "error",
                "-framerate",
                f"{fps:.3f}",
                "-i",
                str(frames_dir / "frame_%05d.png"),
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-an",
                "-movflags",
                "+faststart",
                "-y",
                str(tmp_mp4),
                timeout=self.ffmpeg_timeout,
            )
        finally:
            shutil.rmtree(frames_dir, ignore_errors=True)

    @staticmethod
    def _extract_webp_frames_sync(src: Path, frames_dir: Path) -> float:
        durations_ms: list[int] = []
        with Image.open(src) as img:
            for idx, frame in enumerate(ImageSequence.Iterator(img)):
                durations_ms.append(int(frame.info.get("duration", 100) or 100))
                rgba = frame.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                Image.alpha_composite(bg, rgba).convert("RGB").save(frames_dir / f"frame_{idx:05d}.png")
        avg_ms = sum(durations_ms) / max(len(durations_ms), 1)
        return max(1.0, min(60.0, 1000.0 / max(avg_ms, 16.0)))

    async def _ffmpeg_image_to_jpeg(self, src: Path, *, index: int) -> NormalizedGalleryItem:
        dest = self._output_path(index, ".jpg")
        tmp = self._temp_path(index, ".jpg")
        try:
            await self._run_subprocess(
                "ffmpeg",
                "-nostats",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-q:v",
                "1",
                "-y",
                str(tmp),
                timeout=self.ffmpeg_timeout,
            )
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise GalleryMediaError(f"ffmpeg produced empty JPEG output for {src.name}")
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return self._build_item(dest, kind="image", content_type="image/jpeg")

    async def _run_subprocess(self, *cmd: str, timeout: float, capture_stdout: bool = False) -> bytes:
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        stdout_task = asyncio.create_task(_drain_stream(proc.stdout)) if capture_stdout else None
        stderr_task = asyncio.create_task(_drain_stream(proc.stderr, max_bytes=4096))
        tasks = [t for t in (stdout_task, stderr_task) if t is not None]

        try:
            await asyncio.wait_for(asyncio.gather(proc.wait(), *tasks), timeout=timeout)
        except TimeoutError:
            await _terminate_process_tree(proc)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise GalleryMediaError(f"{cmd[0]} timed out after {timeout}s") from None
        except BaseException:
            await _terminate_process_tree(proc)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        stderr_bytes = await stderr_task
        stdout_bytes = await stdout_task if stdout_task is not None else b""
        if proc.returncode != 0:
            detail = stderr_bytes.decode("utf-8", errors="replace").strip()[-300:]
            suffix = f": {detail}" if detail else ""
            raise GalleryMediaError(f"{cmd[0]} failed (code={proc.returncode}){suffix}")
        return stdout_bytes

    @staticmethod
    def _build_item(dest: Path, *, kind: Literal["image", "video"], content_type: str) -> NormalizedGalleryItem:
        return NormalizedGalleryItem(
            path=dest,
            kind=kind,
            content_type=content_type,
            filename=dest.name,
            size_bytes=dest.stat().st_size,
        )

    def _output_path(self, index: int, ext: str) -> Path:
        return self.output_dir / f"item_{index:03d}{ext}"

    def _temp_path(self, index: int, ext: str) -> Path:
        return self.output_dir / f".tmp_{index:03d}_{uuid.uuid4().hex[:8]}{ext}"

    @staticmethod
    def _inspect_image_sync(file_path: Path) -> tuple[str, bool]:
        with Image.open(file_path) as img:
            fmt = (img.format or "").upper()
            is_animated = bool(getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1)
            return fmt, is_animated

    def _atomic_copy_sync(self, src: Path, dest: Path) -> None:
        tmp = self._temp_path(0, dest.suffix)
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _convert_image_to_jpeg_sync(self, src: Path, dest: Path) -> None:
        tmp = self._temp_path(0, ".jpg")
        try:
            with Image.open(src) as opened:
                img = ImageOps.exif_transpose(opened)
                has_alpha = (
                    img.mode in ("RGBA", "LA")
                    or (img.mode == "P" and "transparency" in img.info)
                    or bool(getattr(img, "has_transparency_data", False))
                )
                if has_alpha:
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                elif img.mode != "RGB":
                    rgb = img.convert("RGB")
                else:
                    rgb = img
                rgb.save(tmp, format="JPEG", quality=95)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
