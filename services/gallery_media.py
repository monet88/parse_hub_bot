from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pillow_heif
from parsehub.types import AnyMediaFile, LivePhotoFile, MusicFile, VideoFile
from PIL import Image, ImageOps, ImageSequence

from log import logger
from utils.media_processing_unit import CPU_H264_VIDEO_ARGS, NVENC_HEVC_VIDEO_ARGS, inspect_video_probe
from utils.redaction import redact_secrets

logger = logger.bind(name="GalleryMedia")

pillow_heif.register_heif_opener()

_PASSTHROUGH_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "GIF": (".gif", "image/gif"),
}

_VIDEO_CONTAINERS = frozenset(
    {"mp4", "mov", "m4a", "3gp", "3g2", "mj2", "matroska", "webm", "avi", "flv", "mpegts", "asf", "ogg"}
)
_ISOBMFF_IMAGE_BRANDS = frozenset({"mif1", "heic", "heix", "heim", "heis", "avif"})
_STILL_IMAGE_CODECS = frozenset({"mjpeg", "png", "bmp", "webp", "tiff", "gif"})
MAX_ANIMATED_WEBP_FRAMES = 600
_FFMPEG_JPEG_VF = (
    "format=rgba,split=2[bg][fg];"
    "[bg]format=rgb24,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill[w];"
    "[w][fg]overlay=format=auto,format=yuvj420p"
)


def _safe_unlink(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


_BACKGROUND_CLEANUP_TASKS: set[asyncio.Task[Any]] = set()


def _track_cleanup_task(task: asyncio.Task[Any], *, label: str) -> asyncio.Task[Any]:
    _BACKGROUND_CLEANUP_TASKS.add(task)

    def _on_done(done_task: asyncio.Task[Any]) -> None:
        _BACKGROUND_CLEANUP_TASKS.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            err_msg = redact_secrets(str(exc)) or type(exc).__name__
            logger.warning(f"Background cleanup task failed ({label}): {err_msg}")

    task.add_done_callback(_on_done)
    return task


async def _rmtree_shielded(path: Path) -> None:
    rm_task = _track_cleanup_task(
        asyncio.create_task(asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)),
        label=f"rmtree({path.name})",
    )
    await asyncio.shield(rm_task)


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
    if proc.returncode is not None:
        return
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
            raise GalleryMediaError(f"Video file not found: {src.name}")

        info = inspect_video_probe(await self._probe_media(src))
        if not info.has_video:
            raise UnsupportedGalleryMediaError(f"No video stream found in {src.name}")

        dest = self._output_path(index, ".mp4")
        tmp = self._temp_path(index, ".mp4")

        try:
            if info.video_compat:
                cmd = self._build_video_cmd(
                    src,
                    tmp,
                    info.v_map,
                    info.a_map,
                    video_compat=True,
                    audio_compat=info.audio_compat,
                    is_hevc=info.hevc_copy_ok,
                )
                try:
                    await self._run_video_cmd(cmd, tmp, src_name=src.name)
                except GalleryMediaError as exc:
                    if self._is_non_fallback_error(exc):
                        raise
                    _safe_unlink(tmp)
                    await self._run_transcode(src, tmp, info.v_map, info.a_map, copy_audio=False)
            else:
                await self._run_transcode(
                    src,
                    tmp,
                    info.v_map,
                    info.a_map,
                    copy_audio=info.audio_compat and info.is_mp4,
                )
            os.replace(tmp, dest)
            return self._build_item(dest, kind="video", content_type="video/mp4")
        except OSError as exc:
            _safe_unlink(tmp)
            logger.warning(f"Failed to finalize normalized video for {src.name}: {redact_secrets(exc)}")
            raise GalleryMediaError(f"Failed to finalize normalized video for {src.name}") from exc
        except BaseException:
            _safe_unlink(tmp)
            raise

    @staticmethod
    def _is_non_fallback_error(exc: GalleryMediaError) -> bool:
        msg = str(exc)
        return "timed out" in msg or "Failed to execute" in msg

    async def _run_video_cmd(self, cmd: list[str], tmp: Path, *, src_name: str) -> None:
        await self._run_subprocess(*cmd, timeout=self.ffmpeg_timeout)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise GalleryMediaError(f"ffmpeg produced empty MP4 output for {src_name}")

    async def _run_transcode(
        self,
        src: Path,
        tmp: Path,
        v_map: str,
        a_map: str | None,
        *,
        copy_audio: bool,
    ) -> None:
        nvenc_cmd = self._build_video_cmd(
            src,
            tmp,
            v_map,
            a_map,
            video_compat=False,
            audio_compat=copy_audio,
            is_hevc=False,
            use_nvenc=True,
        )
        try:
            await self._run_video_cmd(nvenc_cmd, tmp, src_name=src.name)
            logger.info(
                f"[GalleryMedia] Video transcode done: file={src.name}, encoder=hevc_nvenc, copy_audio={copy_audio}"
            )
        except GalleryMediaError as exc:
            if self._is_non_fallback_error(exc):
                raise
            logger.warning(f"[GalleryMedia] hevc_nvenc failed for {src.name}, falling back to libx264 CPU: {exc}")
            _safe_unlink(tmp)
            cpu_cmd = self._build_video_cmd(
                src,
                tmp,
                v_map,
                a_map,
                video_compat=False,
                audio_compat=False,
                is_hevc=False,
                use_nvenc=False,
            )
            await self._run_video_cmd(cpu_cmd, tmp, src_name=src.name)
            logger.info(f"[GalleryMedia] Video transcode done: file={src.name}, encoder=libx264, copy_audio=False")

    @staticmethod
    def _build_video_cmd(
        src: Path,
        tmp: Path,
        v_map: str,
        a_map: str | None,
        *,
        video_compat: bool,
        audio_compat: bool,
        is_hevc: bool,
        use_nvenc: bool = False,
    ) -> list[str]:
        cmd = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", "-i", str(src), "-map", v_map]
        if a_map is not None:
            cmd.extend(["-map", a_map])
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
            cmd.extend(NVENC_HEVC_VIDEO_ARGS if use_nvenc else CPU_H264_VIDEO_ARGS)
            if a_map is None:
                cmd.append("-an")
            elif use_nvenc and audio_compat:
                cmd.extend(["-c:a", "copy"])
            else:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        cmd.extend(["-movflags", "+faststart", "-y", str(tmp)])
        return cmd

    async def _is_video_container(self, src: Path) -> bool:
        if not src.exists():
            return False
        try:
            await asyncio.to_thread(self._inspect_image_sync, src)
            return False
        except Image.DecompressionBombError:
            return False
        except (OSError, SyntaxError, ValueError):
            pass
        try:
            probe = await self._probe_media(src)
        except GalleryMediaError:
            return False
        fmt = probe.get("format") or {}
        major_brand = str((fmt.get("tags") or {}).get("major_brand") or "").strip().lower()
        if major_brand in _ISOBMFF_IMAGE_BRANDS:
            return False
        streams: list[dict[str, Any]] = probe.get("streams") or []
        vstream = next(
            (
                s
                for s in streams
                if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
            ),
            None,
        )
        if vstream is None or str(vstream.get("codec_name") or "").strip().lower() in _STILL_IMAGE_CODECS:
            return False
        fmt_name = str(fmt.get("format_name") or "").lower()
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
            raise GalleryMediaError(f"Image file not found: {src.name}")

        try:
            fmt, is_animated = await asyncio.to_thread(self._inspect_image_sync, src)
        except Image.DecompressionBombError as exc:
            raise GalleryMediaError(f"Image exceeds safe pixel limit: {src.name}") from exc
        except (OSError, SyntaxError, ValueError):
            return await self._ffmpeg_image_to_jpeg(src, index=index)

        if fmt == "WEBP" and is_animated:
            return await self._animated_webp_to_mp4(src, index=index)

        if fmt in _PASSTHROUGH_FORMATS:
            ext, content_type = _PASSTHROUGH_FORMATS[fmt]
            dest = self._output_path(index, ext)
            try:
                await asyncio.to_thread(self._atomic_copy_sync, src, dest, index=index)
                return self._build_item(dest, kind="image", content_type=content_type)
            except OSError as exc:
                logger.warning(f"Failed to copy image {src.name}: {redact_secrets(exc)}")
                raise GalleryMediaError(f"Failed to copy image {src.name}") from exc

        dest = self._output_path(index, ".jpg")
        try:
            await asyncio.to_thread(self._convert_image_to_jpeg_sync, src, dest, index=index)
            return self._build_item(dest, kind="image", content_type="image/jpeg")
        except Image.DecompressionBombError as exc:
            raise GalleryMediaError(f"Image exceeds safe pixel limit: {src.name}") from exc
        except (OSError, SyntaxError, ValueError):
            return await self._ffmpeg_image_to_jpeg(src, index=index)

    async def _animated_webp_to_mp4(self, src: Path, *, index: int) -> NormalizedGalleryItem:
        dest = self._output_path(index, ".mp4")
        tmp = self._temp_path(index, ".mp4")
        frames_dir = self.output_dir / f".tmp_frames_{uuid.uuid4().hex[:8]}"
        frames_dir.mkdir(parents=True, exist_ok=True)
        cancel_event = threading.Event()
        extract_task = asyncio.create_task(
            asyncio.to_thread(self._extract_webp_frames_sync, src, frames_dir, cancel_event)
        )
        extract_task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        try:
            concat_file = await asyncio.shield(extract_task)
            await self._run_subprocess(
                *self._build_h264_mp4_cmd(["-f", "concat", "-safe", "0", "-i", str(concat_file)], tmp),
                timeout=self.ffmpeg_timeout,
            )
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise GalleryMediaError(f"ffmpeg produced empty MP4 for animated WebP {src.name}")
            os.replace(tmp, dest)
            return self._build_item(dest, kind="video", content_type="video/mp4")
        except OSError as exc:
            _safe_unlink(tmp)
            logger.warning(f"Failed to finalize animated WebP {src.name}: {redact_secrets(exc)}")
            raise GalleryMediaError(f"Failed to finalize animated WebP {src.name}") from exc
        except BaseException:
            _safe_unlink(tmp)
            raise
        finally:
            cancel_event.set()
            if not extract_task.done():
                try:
                    await asyncio.shield(extract_task)
                except asyncio.CancelledError:
                    def _cleanup_on_done(_t: asyncio.Task[Path]) -> None:
                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            shutil.rmtree(frames_dir, ignore_errors=True)
                            return
                        _track_cleanup_task(
                            loop.create_task(asyncio.to_thread(shutil.rmtree, frames_dir, ignore_errors=True)),
                            label=f"rmtree({frames_dir.name})",
                        )

                    extract_task.add_done_callback(_cleanup_on_done)
                    raise
                except Exception:
                    pass
            await _rmtree_shielded(frames_dir)

    @staticmethod
    def _build_h264_mp4_cmd(input_args: list[str], output: Path) -> list[str]:
        return [
            "ffmpeg",
            "-nostats",
            "-loglevel",
            "error",
            *input_args,
            *CPU_H264_VIDEO_ARGS,
            "-an",
            "-movflags",
            "+faststart",
            "-y",
            str(output),
        ]

    @staticmethod
    def _extract_webp_frames_sync(
        src: Path,
        frames_dir: Path,
        cancel_event: threading.Event | None = None,
        *,
        max_frames: int = MAX_ANIMATED_WEBP_FRAMES,
    ) -> Path:
        lines = ["ffconcat version 1.0"]
        last_name: str | None = None
        try:
            with Image.open(src) as img:
                for idx, frame in enumerate(ImageSequence.Iterator(img)):
                    if cancel_event is not None and cancel_event.is_set():
                        raise GalleryMediaError(f"Animated WebP extraction cancelled for {src.name}")
                    if idx >= max_frames:
                        raise GalleryMediaError(f"Animated WebP exceeds maximum of {max_frames} frames: {src.name}")
                    rgba = frame.convert("RGBA")
                    dur_ms = int(frame.info.get("duration") or img.info.get("duration") or 100)
                    dur_sec = max(0.016, dur_ms / 1000.0)
                    name = f"frame_{idx:05d}.png"
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    Image.alpha_composite(bg, rgba).convert("RGB").save(frames_dir / name)
                    lines.append(f"file '{name}'")
                    lines.append(f"duration {dur_sec:.3f}")
                    last_name = name
        except Image.DecompressionBombError as exc:
            raise GalleryMediaError(f"Image exceeds safe pixel limit: {src.name}") from exc
        except (OSError, SyntaxError, ValueError) as exc:
            logger.warning(f"Failed to decode animated WebP {src.name}: {redact_secrets(exc)}")
            raise GalleryMediaError(f"Failed to decode animated WebP {src.name}") from exc
        if last_name is None:
            raise GalleryMediaError(f"No frames extracted from animated WebP {src.name}")
        lines.append(f"file '{last_name}'")
        concat_file = frames_dir / "frames.txt"
        concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return concat_file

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
                "-vf",
                _FFMPEG_JPEG_VF,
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
            return self._build_item(dest, kind="image", content_type="image/jpeg")
        except OSError as exc:
            _safe_unlink(tmp)
            logger.warning(f"Failed to finalize JPEG output for {src.name}: {redact_secrets(exc)}")
            raise GalleryMediaError(f"Failed to finalize JPEG output for {src.name}") from exc
        except BaseException:
            _safe_unlink(tmp)
            raise

    @staticmethod
    async def _cleanup_subprocess(
        proc: asyncio.subprocess.Process,
        tasks: list[asyncio.Task[bytes]],
    ) -> None:
        for t in tasks:
            t.cancel()
        term_task = _track_cleanup_task(
            asyncio.create_task(_terminate_process_tree(proc)),
            label=f"terminate({getattr(proc, 'pid', '?')})",
        )
        try:
            await asyncio.shield(term_task)
        except asyncio.CancelledError:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            raise
        await asyncio.gather(*tasks, return_exceptions=True)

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

        tool_name = Path(cmd[0]).name if cmd else "subprocess"
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        except OSError as exc:
            logger.warning(f"Failed to execute {tool_name}: {redact_secrets(exc)}")
            raise GalleryMediaError(f"Failed to execute {tool_name}") from exc
        stdout_task = (
            asyncio.create_task(_drain_stream(proc.stdout, max_bytes=1024 * 1024)) if capture_stdout else None
        )
        stderr_task = asyncio.create_task(_drain_stream(proc.stderr, max_bytes=4096))
        tasks = [t for t in (stdout_task, stderr_task) if t is not None]

        try:
            await asyncio.wait_for(asyncio.gather(proc.wait(), *tasks), timeout=timeout)
        except TimeoutError:
            await self._cleanup_subprocess(proc, tasks)
            raise GalleryMediaError(f"{tool_name} timed out after {timeout}s") from None
        except BaseException:
            await self._cleanup_subprocess(proc, tasks)
            raise

        stderr_bytes = await stderr_task
        stdout_bytes = await stdout_task if stdout_task is not None else b""
        if proc.returncode != 0:
            detail = stderr_bytes.decode("utf-8", errors="replace").strip()[-300:]
            if detail:
                logger.warning(f"{tool_name} failed (code={proc.returncode}): {redact_secrets(detail)}")
            raise GalleryMediaError(f"{tool_name} failed (code={proc.returncode})")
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

    def _atomic_copy_sync(self, src: Path, dest: Path, *, index: int = 0) -> None:
        tmp = self._temp_path(index, dest.suffix)
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
        except BaseException:
            _safe_unlink(tmp)
            raise

    def _convert_image_to_jpeg_sync(self, src: Path, dest: Path, *, index: int = 0) -> None:
        tmp = self._temp_path(index, ".jpg")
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
            _safe_unlink(tmp)
            raise
