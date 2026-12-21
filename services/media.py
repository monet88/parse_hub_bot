import asyncio
import io
from dataclasses import dataclass
from pathlib import Path

import httpx
from easy_ai18n import PreLocaleSelector
from parsehub.types import AniFile, AnyMediaFile, DownloadResult, ProgressUnit, VideoFile
from parsehub.utils.media_info import MediaInfoReader
from PIL import Image

from log import logger
from utils.helpers import to_list
from utils.media_processing_unit import MediaProcessingUnit
from utils.redaction import redact_error


@dataclass
class ProcessedMedia:
    source: AnyMediaFile
    output_paths: list[Path] | None = None
    output_dir: Path | None = None


def make_thumb(src: bytes | str | Path, out_path: str | Path) -> str | None:
    """压到 TG thumb 规格(≤320px JPEG), 失败返回 None"""
    try:
        with Image.open(io.BytesIO(src) if isinstance(src, bytes) else src) as opened:
            img = opened.convert("RGB")
            img.thumbnail((320, 320))
            img.save(out_path, "JPEG", quality=85)
        return str(out_path)
    except Exception as e:
        logger.debug(f"缩略图处理失败: {redact_error(e)}")
        return None


async def fetch_thumb(url: str, out_path: str | Path) -> str | None:
    """下载缩略图并压到 TG thumb 规格, 失败返回 None"""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        return await asyncio.to_thread(make_thumb, resp.content, out_path)
    except Exception as e:
        logger.warning(f"缩略图获取失败, 跳过({url}): {redact_error(e)}")
        return None


def resolve_media_info(processed: ProcessedMedia, file_path: str) -> tuple[int, int, int]:
    """获取媒体的宽、高、时长。仅当文件经过转换/切分或源元数据缺失时才重新 probe。"""
    src_w = getattr(processed.source, "width", 0) or 0
    src_h = getattr(processed.source, "height", 0) or 0
    src_dur = getattr(processed.source, "duration", 0) or 0
    changed = Path(file_path) != Path(processed.source.path)
    needs_duration = isinstance(processed.source, (VideoFile, AniFile)) and src_dur <= 0
    if changed or src_w <= 0 or src_h <= 0 or needs_duration:
        info = MediaInfoReader.read(file_path)
        return info.width or src_w, info.height or src_h, info.duration or src_dur
    return src_w, src_h, src_dur


def progress(current: int, total: int, unit: ProgressUnit, _t: PreLocaleSelector) -> str | None:
    if unit == "bytes":
        if total <= 0:
            return None

        text = _t(f"下 载 中... | {current * 100 / total:.0f}%")
        if round(current * 100 / total, 1) % 25 == 0:
            return str(text)
    else:
        text = _t(f"下 载 中... | {current}/{total}")
        if (current + 1) % 3 == 0 or (current + 1) == total:
            return str(text)
    return None


async def process_media_files(download_result: DownloadResult) -> list[ProcessedMedia]:
    """对下载结果中的媒体文件进行处理，返回 ProcessedMedia 列表"""
    processed_dir = download_result.output_dir.joinpath("processed")
    processor = MediaProcessingUnit(processed_dir, segment_height=1920, logger=logger.bind(name="MediaProcessor").debug)
    media_files = to_list(download_result.media)
    logger.debug(f"开始媒体处理: 文件数={len(media_files)}, output_dir={processed_dir}")
    if len(media_files) <= 1:
        processed_list: list[ProcessedMedia] = []
        for media_file in media_files:
            logger.debug(f"处理文件: {media_file.path}")
            result = await processor.process(media_file.path)
            logger.debug(f"处理结果: output_paths={result.output_paths}")
            processed_list.append(ProcessedMedia(media_file, result.output_paths, result.temp_dir))
    else:
        sem = asyncio.Semaphore(4)

        async def _one(media_file: AnyMediaFile) -> ProcessedMedia:
            async with sem:
                logger.debug(f"处理文件: {media_file.path}")
                result = await processor.process(media_file.path)
                logger.debug(f"处理结果: output_paths={result.output_paths}")
                return ProcessedMedia(media_file, result.output_paths, result.temp_dir)

        tasks = [asyncio.create_task(_one(mf)) for mf in media_files]
        try:
            processed_list = list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                if not task.done() and task.cancelling() == 0:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    logger.debug(f"媒体处理完成: 处理数={len(processed_list)}")
    return processed_list
