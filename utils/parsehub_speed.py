"""Runtime speed tuning for pinned ParseHub 2.4.11 downloaders and yt-dlp helpers."""

from __future__ import annotations

import asyncio
import copy
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import yt_dlp
from parsehub.parsers.base import ytdlp as ph_ytdlp
from parsehub.utils import downloader as ph_downloader
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from log import logger
from utils.redaction import redact_secrets

DEFAULT_MIN_SPLIT_SIZE = 2 * 1024 * 1024
DEFAULT_CHUNK_SIZE = 256 * 1024
_PARSEHUB_DEFAULT_MIN_SPLIT = 10 * 1024 * 1024
_PARSEHUB_DEFAULT_CHUNK_SIZE = 64 * 1024
YTDLP_SOCKET_TIMEOUT = 20.0

_configured = False
_orig_segment_init = ph_downloader.SegmentDownloader.__init__


class YdlCancelled(Exception):
    pass


class YdlLogCapture:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        if msg:
            self.lines.append(msg)

    def error(self, msg: str) -> None:
        if msg:
            self.lines.append(msg)

    def tail(self) -> str:
        return "\n".join(self.lines[-40:]).strip()


def prepare_info_for_download(info_dict: dict[str, Any]) -> dict[str, Any]:
    """Strip stale selection keys so YoutubeDL re-applies current format_sort on reuse."""
    prepared = copy.deepcopy(info_dict)
    if prepared.get("formats"):
        for stale_key in (
            "requested_formats",
            "requested_downloads",
            "requested_subtitles",
            "format",
            "format_id",
        ):
            prepared.pop(stale_key, None)
    return prepared


def snapshot_dir_names(directory: Path) -> set[str]:
    try:
        return {entry.name for entry in directory.iterdir()}
    except OSError:
        return set()


def remove_new_files(directory: Path, existing_names: set[str]) -> None:
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name in existing_names:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def make_ytdlp_progress_bridge(
    *,
    loop: asyncio.AbstractEventLoop,
    cancel_event: threading.Event,
    callback: Callable[..., Any] | None,
    callback_args: tuple[Any, ...] = (),
    callback_kwargs: dict[str, Any] | None = None,
) -> tuple[Callable[[dict[str, Any]], None] | None, set[asyncio.Task[Any]]]:
    pending_tasks: set[asyncio.Task[Any]] = set()
    if callback is None:
        return None, pending_tasks
    cb_kwargs = callback_kwargs or {}
    progress = ph_ytdlp.MonotonicDownloadProgress(start=0, end=99)

    def on_progress(data: dict[str, Any]) -> None:
        if cancel_event.is_set():
            return
        count = progress.update(data)
        if count is None:
            return

        def schedule() -> None:
            if cancel_event.is_set():
                return
            task = loop.create_task(callback(count, 100, "bytes", *callback_args, **cb_kwargs))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            pass

    return on_progress, pending_tasks


def _parse_cli_to_ydl_opts(cli_args: list[str]) -> dict[str, Any]:
    # Strip flags that only apply to CLI stdout/progress formatting.
    filtered = [
        arg
        for arg in cli_args
        if arg not in {"--dump-single-json", "--no-download", "--skip-download", "--newline"}
    ]
    parsed = yt_dlp.parse_options(["--ignore-config", *filtered])
    opts = dict(parsed.ydl_opts)
    # yt_dlp.parse_options defaults to ignoreerrors="only_download", which swallows DownloadError.
    opts["ignoreerrors"] = False
    # Keep highest resolution (>=1080p) ahead of codec preference so -S vcodec:h264 never downgrades resolution.
    fmt_sort = list(opts.get("format_sort") or [])
    if fmt_sort and not any(item.startswith(("res", "+res")) for item in fmt_sort):
        opts["format_sort"] = ["res", *fmt_sort]
    return opts


def _extract_json_sync(
    url: str,
    cli_args: list[str],
    *,
    proxy: str | None,
    cookie_text: str | None,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    log_cap = YdlLogCapture()
    opts = _parse_cli_to_ydl_opts(cli_args)
    opts.update(
        {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "ignoreerrors": False,
            "proxy": proxy or "",
            "socket_timeout": YTDLP_SOCKET_TIMEOUT,
            "logger": log_cap,
        }
    )

    with ph_ytdlp._materialize_cookie(cookie_text) as cookie_args:
        if len(cookie_args) == 2:
            opts["cookiefile"] = cookie_args[1]
        if cancel_event.is_set():
            raise YdlCancelled("cancelled")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise RuntimeError("yt-dlp 未输出有效元数据")
                return cast(dict[str, Any], ydl.sanitize_info(info))
        except YdlCancelled:
            raise
        except Exception as exc:
            detail = redact_secrets(log_cap.tail() or str(exc), [cookie_text] if cookie_text else ())
            raise RuntimeError(f"yt-dlp extract failed: {detail}") from exc


def _download_info_sync(
    info_json: dict[str, Any],
    cli_args: list[str],
    *,
    outtmpl: str,
    connections: int,
    proxy: str | None,
    headers: dict[str, Any] | None,
    cancel_event: threading.Event,
    on_progress: Any | None,
) -> None:
    log_cap = YdlLogCapture()
    opts = _parse_cli_to_ydl_opts(cli_args)
    http_headers = dict(opts.get("http_headers") or {})
    if headers:
        http_headers.update({str(k): str(v) for k, v in headers.items()})

    postprocessor_args = dict(opts.get("postprocessor_args") or {})
    postprocessor_args.setdefault("merger+ffmpeg", ["-movflags", "+faststart"])

    def hook(d: dict[str, Any]) -> None:
        if cancel_event.is_set():
            raise YdlCancelled("cancelled")
        if on_progress is not None:
            on_progress(d)

    opts.update(
        {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "ignoreerrors": False,
            "outtmpl": outtmpl,
            "concurrent_fragment_downloads": max(1, connections),
            "proxy": proxy or "",
            "socket_timeout": YTDLP_SOCKET_TIMEOUT,
            "http_headers": http_headers,
            "postprocessor_args": postprocessor_args,
            "progress_hooks": [hook],
            "logger": log_cap,
        }
    )

    if cancel_event.is_set():
        raise YdlCancelled("cancelled")
    out_dir = Path(outtmpl).parent
    existing_names = snapshot_dir_names(out_dir)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            prepared = prepare_info_for_download(info_json)
            try:
                ydl.process_ie_result(prepared, download=True)
            except YdlCancelled:
                raise
            except Exception:
                webpage_url = prepared.get("webpage_url")
                if not isinstance(webpage_url, str) or not webpage_url or cancel_event.is_set():
                    raise
                remove_new_files(out_dir, existing_names)
                log_cap.lines.clear()
                ydl.download([webpage_url])
    except YdlCancelled:
        raise
    except (YtDlpDownloadError, Exception) as exc:
        detail = redact_secrets(log_cap.tail() or str(exc))
        raise RuntimeError(f"yt-dlp download failed: {detail}") from exc


async def _inproc_run_ytdlp_json(
    url: str,
    cli_args: list[str],
    *,
    proxy: str | None = None,
    cookie_text: str | None = None,
) -> dict[str, Any]:
    cancel_event = threading.Event()
    try:
        return await asyncio.to_thread(
            _extract_json_sync,
            url,
            cli_args,
            proxy=proxy,
            cookie_text=cookie_text,
            cancel_event=cancel_event,
        )
    except BaseException:
        cancel_event.set()
        raise


async def _inproc_run_ytdlp_download(
    info_json: dict[str, Any],
    cli_args: list[str],
    *,
    outtmpl: str,
    connections: int,
    proxy: str | None = None,
    headers: dict[str, Any] | None = None,
    callback: ph_ytdlp.ProgressCallback | None = None,
    callback_args: tuple[Any, ...] = (),
    callback_kwargs: dict[str, Any] | None = None,
) -> None:
    cancel_event = threading.Event()
    loop = asyncio.get_running_loop()
    on_progress, pending_tasks = make_ytdlp_progress_bridge(
        loop=loop,
        cancel_event=cancel_event,
        callback=callback,
        callback_args=callback_args,
        callback_kwargs=callback_kwargs,
    )
    out_dir = Path(outtmpl).parent
    existing_names = snapshot_dir_names(out_dir)
    thread_task = asyncio.create_task(
        asyncio.to_thread(
            _download_info_sync,
            info_json,
            cli_args,
            outtmpl=outtmpl,
            connections=connections,
            proxy=proxy,
            headers=headers,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
    )
    aborted = False
    try:
        await asyncio.shield(thread_task)
    except BaseException:
        aborted = True
        cancel_event.set()

        def _cleanup_after_thread(task: asyncio.Task[None]) -> None:
            if not task.cancelled():
                task.exception()
            remove_new_files(out_dir, existing_names)

        if thread_task.done():
            _cleanup_after_thread(thread_task)
        else:
            thread_task.add_done_callback(_cleanup_after_thread)
        raise
    finally:
        cancel_event.set()
        if aborted:
            for task in list(pending_tasks):
                if not task.done() and task.cancelling() == 0:
                    task.cancel()
        if pending_tasks:
            await asyncio.gather(*list(pending_tasks), return_exceptions=True)


def _tuned_segment_init(
    self: ph_downloader.SegmentDownloader,
    url: str,
    save_path: str | Path | None = None,
    *,
    headers: Any = None,
    proxy: Any = None,
    progress: Any = None,
    progress_args: tuple[Any, ...] = (),
    progress_kwargs: dict[str, Any] | None = None,
    max_retries: int = 3,
    chunk_size: int = _PARSEHUB_DEFAULT_CHUNK_SIZE,
    connections: int = 4,
    min_split_size: int = _PARSEHUB_DEFAULT_MIN_SPLIT,
    timeout: Any = None,
) -> None:
    if min_split_size == _PARSEHUB_DEFAULT_MIN_SPLIT:
        min_split_size = DEFAULT_MIN_SPLIT_SIZE
    if chunk_size == _PARSEHUB_DEFAULT_CHUNK_SIZE:
        chunk_size = DEFAULT_CHUNK_SIZE
    _orig_segment_init(
        self,
        url,
        save_path,
        headers=headers,
        proxy=proxy,
        progress=progress,
        progress_args=progress_args,
        progress_kwargs=progress_kwargs,
        max_retries=max_retries,
        chunk_size=chunk_size,
        connections=connections,
        min_split_size=min_split_size,
        timeout=timeout,
    )


def configure_parsehub_speed() -> None:
    """Apply in-process yt-dlp and tighter HTTP Range split defaults to ParseHub once."""
    global _configured
    if _configured:
        return
    # shortcut: patches pinned parsehub 2.4.11 internals; revisit if parsehub exposes native knobs.
    ph_downloader.SegmentDownloader.__init__ = _tuned_segment_init
    ph_ytdlp._run_ytdlp_json = _inproc_run_ytdlp_json
    ph_ytdlp._run_ytdlp_download = _inproc_run_ytdlp_download
    _configured = True
    logger.debug(
        f"ParseHub speed tuning active: min_split_size={DEFAULT_MIN_SPLIT_SIZE}, "
        f"chunk_size={DEFAULT_CHUNK_SIZE}, ytdlp=in-process"
    )
