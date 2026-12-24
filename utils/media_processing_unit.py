"""媒体处理器 — 将图片/视频转换为 Telegram 兼容格式"""

import asyncio
import json
import math
import mimetypes
import os
import shutil
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from haishoku.haishoku import Haishoku
from loguru import logger
from PIL import Image, ImageOps
from PIL.Image import Resampling

from utils.helpers import run_cmd

_HEVC_COPY_CONTAINERS = frozenset({"mp4", "mov", "matroska"})
NVENC_HEVC_VIDEO_ARGS = (
    "-vf",
    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
    "-c:v",
    "hevc_nvenc",
    "-preset",
    "p4",
    "-rc",
    "vbr",
    "-cq",
    "26",
    "-b:v",
    "0",
    "-pix_fmt",
    "yuv420p",
    "-tag:v",
    "hvc1",
)
CPU_H264_VIDEO_ARGS = (
    "-vf",
    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
    "-c:v",
    "libx264",
    "-preset",
    "veryfast",
    "-crf",
    "20",
    "-pix_fmt",
    "yuv420p",
)


@dataclass(frozen=True)
class VideoProbeInfo:
    container: str
    is_mp4: bool
    has_video: bool
    vcodec: str
    acodec: str | None
    v_map: str
    a_map: str | None
    video_compat: bool
    audio_compat: bool
    hevc_copy_ok: bool
    needs_hevc_retag: bool


def _stream_map(stream: dict[str, Any], fallback: str) -> str:
    idx = stream.get("index")
    return f"0:{idx}" if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0 else fallback


def inspect_video_probe(probe: dict[str, Any]) -> VideoProbeInfo:
    """Classify ffprobe format/stream metadata for iOS-compatible MP4 delivery."""
    container = str((probe.get("format") or {}).get("format_name") or "").lower()
    fmt_parts = {part.strip() for part in container.split(",") if part.strip()}
    streams: list[dict[str, Any]] = probe.get("streams") or []
    vstream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    astream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "audio"
            and str(s.get("codec_name") or "").strip().lower() not in ("", "none")
        ),
        None,
    )
    acodec = str(astream.get("codec_name") or "").strip().lower() if astream is not None else None
    a_map = _stream_map(astream, "0:a:0") if astream is not None else None
    is_mp4 = "mp4" in fmt_parts
    if vstream is None:
        return VideoProbeInfo(
            container=container,
            is_mp4=is_mp4,
            has_video=False,
            vcodec="",
            acodec=acodec,
            v_map="0:v:0",
            a_map=a_map,
            video_compat=False,
            audio_compat=acodec in (None, "aac"),
            hevc_copy_ok=False,
            needs_hevc_retag=False,
        )

    vcodec = str(vstream.get("codec_name") or "").lower()
    pix_fmt = str(vstream.get("pix_fmt") or "").lower()
    bits = str(vstream.get("bits_per_raw_sample") or "")
    vtag = str(vstream.get("codec_tag_string") or "").lower()
    is_h264_8bit = vcodec == "h264" and pix_fmt == "yuv420p" and bits in ("", "8")
    is_hevc = vcodec in ("hevc", "h265") and pix_fmt in ("yuv420p", "yuv420p10le", "p010le")
    hevc_copy_ok = is_hevc and bool(fmt_parts & _HEVC_COPY_CONTAINERS)
    return VideoProbeInfo(
        container=container,
        is_mp4=is_mp4,
        has_video=True,
        vcodec=vcodec,
        acodec=acodec,
        v_map=_stream_map(vstream, "0:v:0"),
        a_map=a_map,
        video_compat=is_h264_8bit or hevc_copy_ok,
        audio_compat=acodec in (None, "aac"),
        hevc_copy_ok=hevc_copy_ok,
        needs_hevc_retag=hevc_copy_ok and vtag != "hvc1",
    )


@dataclass
class MediaProcessResult:
    """统一处理结果"""

    output_paths: list[Path]
    temp_dir: Path | None = None


class MediaProcessingUnit:
    """媒体处理器，将媒体转换为 Telegram 兼容的格式

    Telegram 限制：
    - 图片宽高比 / 高宽比不能超过 20:1
    - 单次最多发送 10 张图片
    - 单个视频最大 2000 MB

    用法：
        mpu = MediaProcessingUnit(output_dir=Path("./output"))
        result = await mpu.process("media.mp4")
    """

    TG_MAX_VIDEO_SIZE = 2000 * 1000**2

    def __init__(
        self,
        output_dir: str | Path,
        segment_height: int = 1400,
        medium_threshold: int = 2,
        overlap: int = 100,
        logger: Callable = logger.info,
    ):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.segment_height = segment_height
        self.medium_threshold = medium_threshold
        self.overlap = overlap
        self.logger = logger

    # ------------------------------------------------------------------ #
    #  公共入口
    # ------------------------------------------------------------------ #

    async def process(self, file_path: str | Path) -> MediaProcessResult:
        media_type = self.get_media_type_by_mime(file_path)
        self.logger(f"开始处理媒体: path={file_path}, type={media_type}")
        if media_type == "image":
            return await self.process_image(Path(file_path))
        elif media_type == "video":
            return await self.process_video(Path(file_path))
        elif media_type == "audio":
            self.logger("音频无需处理")
            return MediaProcessResult(output_paths=[Path(file_path)])
        else:
            raise ValueError(f"Unsupported media type: {file_path}")

    # ------------------------------------------------------------------ #
    #  图片处理
    # ------------------------------------------------------------------ #

    async def process_image(self, file_path: Path) -> MediaProcessResult:
        image_format, is_broken, image_mode = await self._detect_image_format(file_path)
        if image_format == "GIF":
            self.logger("图片为 GIF 格式，无需处理")
            return MediaProcessResult(output_paths=[file_path])
        needs_convert = image_format not in {"PNG", "JPEG"}
        needs_rgb = image_mode == "RGBA"
        source = file_path
        intermediates: list[Path] = []  # 统一收集中间文件

        try:
            if needs_convert or is_broken or needs_rgb:
                self.logger(f"图片需转换: format={image_format}, mode={image_mode}, broken={is_broken}")
                source = await self._img2jpg(file_path)
                intermediates.append(source)

            if result := await asyncio.to_thread(self._adapt_image, source):
                return result

            # _adapt_image 无需处理，尝试 downscale
            if downscaled := await asyncio.to_thread(self._downscale_image, source):
                intermediates.append(downscaled)
                source = downscaled

            intermediates = [p for p in intermediates if p != source]
            return MediaProcessResult(output_paths=[source])
        finally:
            for p in intermediates:
                if p.exists():
                    self.logger(f"删除中间文件: {p}")
                    os.remove(p)

    @staticmethod
    def _inspect_image_sync(file_path: Path) -> tuple[str, str]:
        with Image.open(file_path) as img:
            return (img.format or "").upper(), img.mode

    @staticmethod
    async def _detect_image_format(file_path: Path) -> tuple[str, bool, str]:
        try:
            fmt, mode = await asyncio.to_thread(MediaProcessingUnit._inspect_image_sync, file_path)
            return fmt, False, mode
        except OSError:
            return await MediaProcessingUnit._probe_image_format(file_path), True, ""

    @staticmethod
    async def _probe_image_format(file_path: Path) -> str:
        codec = await run_cmd(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        )
        return {"mjpeg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}.get(
            codec.strip().lower(), codec.strip().upper()
        )

    def _adapt_image(self, file_path: Path) -> MediaProcessResult | None:
        """分析图片尺寸并做填充 / 切割，返回 None 表示无需处理"""
        with Image.open(file_path) as img:
            w, h = img.width, img.height

        wh_ratio = w / h
        hw_ratio = h / w
        self.logger(f"图片尺寸: {w}x{h}, wh_ratio={wh_ratio:.2f}, hw_ratio={hw_ratio:.2f}")

        if w >= h:
            # 横图
            if wh_ratio <= 20:
                self.logger("横图比例正常，跳过处理")
                return None
            self.logger("横图比例超限，需要填充")
            padding = self._calc_padding_horizontal(w, h)
            with Image.open(file_path) as img:
                return self._pad_image(file_path, img, padding)
        else:
            # 竖图
            if hw_ratio <= 5 or (w < 200 and hw_ratio < 20):
                self.logger("竖图比例正常，跳过处理")
                return None
            if w < 200 and hw_ratio > 20:
                self.logger("窄竖图比例超限，需要填充")
                padding = self._calc_padding_vertical(w, h)
                with Image.open(file_path) as img:
                    return self._pad_image(file_path, img, padding)
            # 长图切割
            segments = h // self.segment_height
            seg_h = h // 2 if segments < self.medium_threshold else self.segment_height
            self.logger(f"长图切割: segments={segments}, seg_h={seg_h}")
            return self._split_image(file_path, seg_h)

    @staticmethod
    def _save_jpg_sync(file_path: Path, output: Path) -> None:
        with Image.open(file_path) as pil_img:
            img = pil_img.convert("RGB") if pil_img.mode != "RGB" else pil_img
            img.save(output, format="JPEG")

    async def _img2jpg(self, file_path: Path) -> Path:
        output = self.output_dir / file_path.with_suffix(".jpg").name
        try:
            await asyncio.to_thread(self._save_jpg_sync, file_path, output)
        except OSError as e:
            self.logger(f"Pillow 转换失败，尝试 ffmpeg: {e}")
            await run_cmd(
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(file_path),
                "-frames:v",
                "1",
                "-q:v",
                "1",
                "-y",
                str(output),
                timeout=60,
            )
            if not output.exists() or output.stat().st_size == 0:
                raise
        self.logger(f"图片转换完成: {output}")
        return output

    def _downscale_image(self, file_path: Path, max_side: int = 2560) -> Path | None:
        """若图片任一边超过 max_side，等比缩放至长边为 max_side，返回新文件路径；无需缩放返回 None"""
        with Image.open(file_path) as img:
            w, h = img.size
            if max(w, h) <= max_side:
                return None
            scale = max_side / max(w, h)
            new_w, new_h = int(w * scale), int(h * scale)
            self.logger(f"图片长边超限({max(w, h)}px > {max_side}px)，缩放: {w}x{h} -> {new_w}x{new_h}")
            resized = img.resize((new_w, new_h), Resampling.LANCZOS)
            ext = file_path.suffix
            out_path = self.output_dir / f"{file_path.stem}_downscaled{ext}"
            resized.save(out_path)
        return out_path

    # -- 图片辅助 --------------------------------------------------------- #

    @staticmethod
    def _calc_padding_horizontal(w: int, h: int) -> tuple[int, int, int, int]:
        h_padding = w // 20 - h // 2
        return 0, h_padding, 0, h_padding

    @staticmethod
    def _calc_padding_vertical(w: int, h: int) -> tuple[int, int, int, int]:
        w_padding = h // 20 - w // 2
        return w_padding, 0, w_padding, 0

    @staticmethod
    def _get_dominant_color(file_path: Path) -> tuple[int, ...]:
        haishoku = Haishoku.loadHaishoku(str(file_path))
        return tuple(int(v * 0.8) for v in haishoku.palette[0][1])

    def _pad_image(
        self,
        file_path: Path,
        img: Image.Image,
        padding: tuple[int, int, int, int],
    ) -> MediaProcessResult:
        fill_color = self._get_dominant_color(file_path)
        padded = ImageOps.expand(img, padding, fill=fill_color)
        out_path = self.output_dir / f"padded_{time.time_ns()}.png"
        padded.save(out_path)
        self.logger(f"填充完成: padding={padding}, color={fill_color}, output={out_path}")
        return MediaProcessResult(output_paths=[out_path])

    def _split_image(self, file_path: Path, segment_height: int) -> MediaProcessResult:
        temp_dir = self.output_dir / f"split_{time.time_ns()}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        segments = self._do_split(file_path, temp_dir, segment_height)
        self.logger(f"图片切割完成: {len(segments)} 段, output_dir={temp_dir}")
        return MediaProcessResult(output_paths=segments, temp_dir=temp_dir)

    def _do_split(
        self,
        input_path: Path,
        output_dir: Path,
        segment_height: int,
    ) -> list[Path]:
        with Image.open(input_path) as img:
            width, height = img.size
            num_segments = math.ceil(height / segment_height)
            self.logger(f"切割参数: size={width}x{height}, segment_h={segment_height}, num={num_segments}")
            result: list[Path] = []
            for i in range(num_segments):
                top = i * segment_height - (self.overlap if i != 0 else 0)
                bottom = min((i + 1) * segment_height, height)
                segment = img.crop((0, top, width, bottom))
                out_path = output_dir / f"segment_{i + 1:03d}.png"
                segment.save(out_path)
                result.append(out_path)
        return result

    # ------------------------------------------------------------------ #
    #  视频处理
    # ------------------------------------------------------------------ #

    async def process_video(self, file_path: Path) -> MediaProcessResult:
        info = inspect_video_probe(await self.probe_video(file_path))
        self.logger(
            f"视频探针: container={info.container}, vcodec={info.vcodec or 'none'}, "
            f"acodec={info.acodec or 'none'}, path={file_path}"
        )

        converted: Path | None = None
        if not info.has_video:
            if not info.is_mp4:
                self.logger("容器非 mp4，开始重新封装")
                converted = await self.remux_to_mp4(file_path)
                self.logger(f"封装完成: {converted}")
        elif not info.is_mp4 or not info.video_compat or not info.audio_compat or info.needs_hevc_retag:
            converted = await self._normalize_video(file_path, info)
            self.logger(f"视频兼容处理完成: {converted}")

        source = converted or file_path
        video_size = source.stat().st_size
        self.logger(f"视频大小: {video_size / 1000 / 1000:.1f} MB ({video_size / 1024 / 1024:.1f} MiB)")

        if video_size > self.TG_MAX_VIDEO_SIZE:
            self.logger(f"视频超过 {self.TG_MAX_VIDEO_SIZE / 1000 / 1000:.0f} MB 限制，开始分割")
            output_paths, output_dir = await self.split_video(source, self.output_dir, self.TG_MAX_VIDEO_SIZE)
            if converted:
                os.remove(converted)
            return MediaProcessResult(output_paths=output_paths, temp_dir=output_dir)

        return MediaProcessResult(output_paths=[source])

    @staticmethod
    def _build_video_cmd(
        src: Path,
        out: Path,
        v_map: str,
        a_map: str | None,
        *,
        video_args: Sequence[str],
        copy_audio: bool,
    ) -> list[str]:
        cmd = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", "-i", str(src), "-map", v_map]
        if a_map is not None:
            cmd.extend(["-map", a_map])
        cmd.extend(video_args)
        if a_map is None:
            cmd.append("-an")
        elif copy_audio:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        cmd.extend(["-movflags", "+faststart", "-y", str(out)])
        return cmd

    async def _run_video_to_output(self, cmd: list[str], out: Path) -> Path:
        try:
            await self._run_ffmpeg(*cmd)
            if not out.exists() or out.stat().st_size == 0:
                raise RuntimeError(f"ffmpeg 未生成有效文件: {out.name}")
            return out
        except BaseException:
            out.unlink(missing_ok=True)
            raise

    async def _transcode_video(
        self,
        file_path: Path,
        out: Path,
        *,
        v_map: str,
        a_map: str | None,
        copy_audio: bool,
    ) -> Path:
        nvenc_cmd = self._build_video_cmd(
            file_path,
            out,
            v_map,
            a_map,
            video_args=NVENC_HEVC_VIDEO_ARGS,
            copy_audio=copy_audio,
        )
        try:
            self.logger("视频 codec 不兼容 iOS，尝试 hevc_nvenc 转码")
            res = await self._run_video_to_output(nvenc_cmd, out)
            logger.info(
                f"[Media] Video transcode done: file={file_path.name}, encoder=hevc_nvenc, copy_audio={copy_audio}"
            )
            return res
        except RuntimeError as exc:
            self.logger(f"hevc_nvenc 不可用或失败，回退 libx264 CPU 转码: {exc}")
            logger.warning(f"[Media] hevc_nvenc failed for {file_path.name}, falling back to libx264 CPU: {exc}")
            cpu_cmd = self._build_video_cmd(
                file_path,
                out,
                v_map,
                a_map,
                video_args=CPU_H264_VIDEO_ARGS,
                copy_audio=False,
            )
            res = await self._run_video_to_output(cpu_cmd, out)
            logger.info(f"[Media] Video transcode done: file={file_path.name}, encoder=libx264, copy_audio=False")
            return res

    async def _normalize_video(self, file_path: Path, info: VideoProbeInfo) -> Path:
        out = self.output_dir / f"{file_path.stem}_{uuid.uuid4().hex[:8]}_compat.mp4"
        if info.video_compat:
            copy_args = ("-c:v", "copy", "-tag:v", "hvc1") if info.hevc_copy_ok else ("-c:v", "copy")
            copy_cmd = self._build_video_cmd(
                file_path,
                out,
                info.v_map,
                info.a_map,
                video_args=copy_args,
                copy_audio=info.audio_compat,
            )
            try:
                self.logger("视频流兼容，执行无损封装/音频修正")
                res = await self._run_video_to_output(copy_cmd, out)
                logger.info(
                    f"[Media] Video normalize done: file={file_path.name}, encoder=copy, "
                    f"vcodec={info.vcodec}, acodec={info.acodec or 'none'}, copy_audio={info.audio_compat}"
                )
                return res
            except RuntimeError as exc:
                self.logger(f"无损封装失败，回退转码: {exc}")
                logger.warning(f"[Media] Stream copy failed for {file_path.name}, falling back to transcode: {exc}")
                return await self._transcode_video(
                    file_path, out, v_map=info.v_map, a_map=info.a_map, copy_audio=False
                )
        return await self._transcode_video(
            file_path,
            out,
            v_map=info.v_map,
            a_map=info.a_map,
            copy_audio=info.audio_compat and info.is_mp4,
        )

    @staticmethod
    async def probe_video(file_path: Path) -> dict[str, Any]:
        result = await run_cmd(
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(file_path),
        )
        r: Any = json.loads(result)
        if not isinstance(r, dict) or not (r.get("format") or {}).get("format_name"):
            raise ValueError(f"ffprobe failed to get container: {result}")
        return r

    @staticmethod
    async def get_container(file_path: Path) -> str:
        r = await MediaProcessingUnit.probe_video(file_path)
        return str(r["format"]["format_name"])

    @staticmethod
    async def get_duration(file_path: Path) -> float:
        out = await run_cmd(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        )
        return float(out.strip()) if out else 0.0

    @staticmethod
    async def _run_ffmpeg(*cmd: str, timeout: float = 600) -> None:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr = proc.stderr
        assert stderr is not None
        tail = bytearray()

        async def drain_stderr() -> None:
            while chunk := await stderr.read(4096):
                tail.extend(chunk)
                if len(tail) > 4096:
                    del tail[:-4096]

        drain_task = asyncio.create_task(drain_stderr())
        try:
            await asyncio.wait_for(asyncio.gather(proc.wait(), drain_task), timeout=timeout)
        except TimeoutError:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            drain_task.cancel()
            await asyncio.gather(drain_task, return_exceptions=True)
            raise TimeoutError(f"ffmpeg 超时 (>{timeout}s)") from None
        except BaseException:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            drain_task.cancel()
            await asyncio.gather(drain_task, return_exceptions=True)
            raise
        if proc.returncode != 0:
            detail = bytes(tail).decode("utf-8", errors="replace").strip()[-300:] if tail else ""
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"ffmpeg 失败 (code={proc.returncode}){suffix}")

    async def remux_to_mp4(self, file_path: Path) -> Path:
        out = self.output_dir / (file_path.stem + "_remux" + ".mp4")
        cmd = [
            "ffmpeg",
            "-nostats",
            "-loglevel",
            "error",
            "-i",
            str(file_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-y",
            str(out),
        ]
        try:
            await self._run_ffmpeg(*cmd)
        except BaseException:
            out.unlink(missing_ok=True)
            raise
        if not out.exists() or out.stat().st_size == 0:
            out.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg remux 未生成有效文件: {out.name}")
        return out

    async def split_video(
        self,
        file_path: Path,
        output_dir: Path,
        size_limit: int = TG_MAX_VIDEO_SIZE,
        ffmpeg_args: list[str] | None = None,
        keep_sec: float = 1.0,
    ) -> tuple[list[Path], Path]:
        if ffmpeg_args is None:
            ffmpeg_args = ["-c", "copy"]

        base = file_path.stem
        split_dir = output_dir / f"{base}_split"
        split_dir.mkdir(parents=True, exist_ok=True)
        ext = file_path.suffix.lstrip(".")
        total_duration = await self.get_duration(file_path)
        if total_duration <= 0:
            shutil.rmtree(split_dir, ignore_errors=True)
            raise RuntimeError(f"无法获取视频时长: {file_path.name}")
        self.logger(
            f"视频分割: duration={total_duration:.1f}s, "
            f"size_limit={size_limit / 1000 / 1000:.0f} MB ({size_limit / 1024 / 1024:.1f} MiB)"
        )

        cur, part, output_paths = 0, 1, []
        overlap = max(int(keep_sec), 0)
        try:
            while cur < total_duration:
                out_file = split_dir / f"{base}_part_{part:03d}.{ext}"
                cmd = [
                    "ffmpeg",
                    "-nostats",
                    "-loglevel",
                    "error",
                    "-ss",
                    str(cur),
                    "-i",
                    str(file_path),
                    "-fs",
                    str(size_limit),
                    *ffmpeg_args,
                    "-y",
                    str(out_file),
                ]
                await self._run_ffmpeg(*cmd)
                if not out_file.exists() or out_file.stat().st_size == 0:
                    raise RuntimeError(f"视频分割第 {part} 段生成失败")

                part_dur = await self.get_duration(out_file)
                self.logger(f"分割 part {part}: offset={cur}s, duration={part_dur:.1f}s, file={out_file}")
                if part_dur <= 0:
                    raise RuntimeError(f"视频分割第 {part} 段时长无效")
                output_paths.append(out_file)
                if cur + part_dur >= total_duration:
                    break
                cur += max(int(part_dur) - overlap, 1)
                part += 1
        except BaseException:
            shutil.rmtree(split_dir, ignore_errors=True)
            raise

        self.logger(f"视频分割完成: {len(output_paths)} 段")
        return output_paths, split_dir

    # ------------------------------------------------------------------ #
    #  工具方法
    # ------------------------------------------------------------------ #

    @staticmethod
    def get_media_type_by_mime(file_path: str | Path) -> str:
        mime, _ = mimetypes.guess_type(str(file_path))
        if mime:
            if mime.startswith("image/"):
                return "image"
            if mime.startswith("video/"):
                return "video"
            if mime.startswith("audio/"):
                return "audio"
        return "unknown"
