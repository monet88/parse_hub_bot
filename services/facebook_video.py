"""yt-dlp-backed Facebook video and Reel adapter.

Use this only for video/Reel URLs or feed posts whose own SSR Story has video
attachments. yt-dlp can return an unrelated feed video for a photo album post,
so feed-post callers classify the post first (see docs/adr/0005-video-first-facebook-scope.md).
"""

import asyncio
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import yt_dlp
from parsehub import DownloadResult, Platform
from parsehub.errors import (
    ContentUnavailableError,
    DownloadError,
    LoginRequiredError,
    ParseError,
    UnsupportedError,
)
from parsehub.types import VideoFile, VideoParseResult, VideoRef
from parsehub.utils.helpers import SecretCookie
from parsehub.utils.media_info import MediaInfoReader
from pydantic import SecretStr
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from log import logger
from utils.parsehub_speed import (
    YdlCancelled as _YdlCancelled,
)
from utils.parsehub_speed import (
    YdlLogCapture as _YdlLogCapture,
)
from utils.parsehub_speed import (
    make_ytdlp_progress_bridge,
    prepare_info_for_download,
    remove_new_files,
    snapshot_dir_names,
)
from utils.redaction import redact_error, redact_secrets

from .facebook_url import is_facebook_url

logger = logger.bind(name="FacebookVideo")

METADATA_TIMEOUT = 60.0
DOWNLOAD_TIMEOUT = 60 * 30
SOCKET_TIMEOUT = 20.0
INFO_REUSE_TTL = 60.0
DEFAULT_FRAGMENT_CONNECTIONS = 6

_LIVE_STATUSES = {"is_live", "is_upcoming"}
_PHOTO_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "heic", "bmp", "avif"}
_VIDEO_EXTS = {"mp4", "mkv", "webm", "mov", "m4v", "avi", "flv", "ts", "3gp"}

_ACTIVE_DOWNLOAD_DIRS: set[Path] = set()

_LOGIN_RE = re.compile(
    r"(?i)(?:log[ -]?in|sign[ -]?in|not logged in|logged out|requires? (?:a )?cookies?|"
    r"cookies? (?:are |is )?required|registered users|login_required|checkpoint)"
)
_PROXY_AUTH_RE = re.compile(
    r"(?i)(?:proxy authentication required|\b407\b.*proxy|proxy.*\b407\b|socks5?\s+authentication)"
)
_YTDLP_COOKIE_HINT_RE = re.compile(
    r"(?is)use --cookies(?:-from-browser)?\b[^\n]*(?:\n|$)"
)
_UNSUPPORTED_RE = re.compile(
    r"(?i)(?:no video|no video formats|no downloadable video|not a video|is a photo|photo post|"
    r"only available for photos|images? only|unsupported url|no media found|there is no video|"
    r"cannot find video|no playable|no formats)"
)
_UNAVAILABLE_RE = re.compile(
    r"(?i)(?:private|unavailable|not available|removed|deleted|does not exist|no longer exists|"
    r"content isn't available|content is not available|video is unavailable|expired)"
)


def _tail(text: str, limit: int = 500) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def _sanitized_detail(text: str, cookie: str | None) -> str:
    clean = redact_secrets(text, [cookie] if cookie else [])
    return _tail(clean)


def _is_login_failure(text: str) -> bool:
    return bool(_LOGIN_RE.search(text or ""))


def _is_unsupported_failure(text: str) -> bool:
    return bool(_UNSUPPORTED_RE.search(text or ""))


def _is_unavailable_failure(text: str) -> bool:
    return bool(_UNAVAILABLE_RE.search(text or ""))


def _failure_error(
    stdout: str,
    stderr: str,
    *,
    cookie: str | None,
    fallback: Callable[[str], Exception],
) -> Exception:
    raw = f"{stderr or ''}\n{stdout or ''}"
    detail = _sanitized_detail(stderr or stdout, cookie)
    if _PROXY_AUTH_RE.search(raw):
        return fallback(detail)
    cleaned_for_login = _YTDLP_COOKIE_HINT_RE.sub("", raw)
    if _is_unsupported_failure(raw) and "no video formats" in raw.lower():
        return cast(Exception, UnsupportedError(detail or "链接不支持"))
    if _is_login_failure(cleaned_for_login):
        return cast(
            Exception,
            LoginRequiredError(detail or "Facebook 需要登录", cookie=SecretCookie(cookie) if cookie else None),
        )
    if _is_unsupported_failure(raw):
        return cast(Exception, UnsupportedError(detail or "链接不支持"))
    if _is_unavailable_failure(raw):
        return cast(Exception, ContentUnavailableError(detail or "作品不可用"))
    return fallback(detail)


def _metadata_failure(stdout: str, stderr: str, *, cookie: str | None) -> Exception:
    return _failure_error(
        stdout, stderr, cookie=cookie, fallback=lambda detail: ParseError(detail or "Facebook 解析失败")
    )


def _download_failure(stdout: str, stderr: str, *, cookie: str | None) -> Exception:
    return _failure_error(
        stdout, stderr, cookie=cookie, fallback=lambda detail: DownloadError(detail or "Facebook 下载失败")
    )


def _sanitize_cookie_field(value: str) -> str:
    return value.replace("\t", "").replace("\r", "").replace("\n", "")


type CookieInput = str | dict[str, Any] | SecretCookie | None


def _normalized_cookie_pairs(cookie: CookieInput) -> dict[str, str]:
    if cookie is None:
        return {}
    if isinstance(cookie, SecretCookie):
        cookie = cookie.get_value()
    try:
        normalized = SecretCookie.normalize_cookie(cookie) or {}
    except Exception:
        raise ParseError("Cookie 格式无效") from None
    pairs: dict[str, str] = {}
    for name, secret in normalized.items():
        key = _sanitize_cookie_field(str(name))
        if not key:
            continue
        pairs[key] = _sanitize_cookie_field(secret.get_secret_value())
    return pairs


def _cookie_text(cookie: CookieInput) -> str | None:
    if cookie is None:
        return None
    if isinstance(cookie, str):
        return cookie or None
    pairs = _normalized_cookie_pairs(cookie)
    return "; ".join(f"{name}={value}" for name, value in pairs.items()) or None


def _write_cookie_file(directory: Path, pairs: dict[str, str]) -> Path:
    path = directory / "cookies.txt"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for name, value in pairs.items():
            f.write(f".facebook.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _cleanup_tmpdir_sync(path: Path) -> None:
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05 * (attempt + 1))
    try:
        (path / "cookies.txt").unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"临时 cookie 文件清理失败: {redact_error(e)}")
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning(f"临时 cookie 目录清理失败: {redact_error(e)}")


def _build_ydl_opts(
    *,
    cookie_file: Path | None,
    proxy: str | None,
    log_capture: _YdlLogCapture,
    output_dir: Path | None = None,
    connections: int = DEFAULT_FRAGMENT_CONNECTIONS,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    # proxy="" explicitly disables ambient HTTP_PROXY/HTTPS_PROXY in yt-dlp handlers.
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ignoreerrors": False,
        "proxy": proxy or "",
        "socket_timeout": SOCKET_TIMEOUT,
        "logger": log_capture,
    }
    if cookie_file is not None:
        opts["cookiefile"] = str(cookie_file)
    if output_dir is not None:
        def hook(data: dict[str, Any]) -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise _YdlCancelled("cancelled")
            if on_progress is not None:
                on_progress(data)

        opts.update(
            {
                "noplaylist": True,
                "format_sort": ["res", "vcodec:h264"],
                "merge_output_format": "mp4",
                "concurrent_fragment_downloads": max(1, connections),
                "postprocessor_args": {"merger+ffmpeg": ["-movflags", "+faststart"]},
                "outtmpl": str(output_dir / "video.%(ext)s"),
                "progress_hooks": [hook],
            }
        )
    return opts


def _extract_facebook_info_sync(
    url: str,
    *,
    cookie: CookieInput,
    proxy: str | None,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    tmpdir = Path(tempfile.mkdtemp(prefix="ph-fb-"))
    log_capture = _YdlLogCapture()
    try:
        pairs = _normalized_cookie_pairs(cookie)
        cookie_file = _write_cookie_file(tmpdir, pairs) if pairs else None
        opts = _build_ydl_opts(cookie_file=cookie_file, proxy=proxy, log_capture=log_capture)
        if cancel_event.is_set():
            raise _YdlCancelled("cancelled")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise RuntimeError("解析 yt-dlp JSON 失败")
            return cast(dict[str, Any], ydl.sanitize_info(info))
    except _YdlCancelled:
        raise
    except (YtDlpDownloadError, Exception) as exc:
        detail = log_capture.tail() or str(exc)
        raise _metadata_failure("", detail, cookie=_cookie_text(cookie)) from exc
    finally:
        _cleanup_tmpdir_sync(tmpdir)


def _download_facebook_sync(
    url: str,
    *,
    output_dir: Path,
    cookie: CookieInput,
    proxy: str | None,
    connections: int,
    info_dict: dict[str, Any] | None,
    cancel_event: threading.Event,
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> None:
    tmpdir = Path(tempfile.mkdtemp(prefix="ph-fb-"))
    log_capture = _YdlLogCapture()
    cookie_text = _cookie_text(cookie)
    existing_names = snapshot_dir_names(output_dir)
    try:
        pairs = _normalized_cookie_pairs(cookie)
        cookie_file = _write_cookie_file(tmpdir, pairs) if pairs else None
        opts = _build_ydl_opts(
            cookie_file=cookie_file,
            proxy=proxy,
            log_capture=log_capture,
            output_dir=output_dir,
            connections=connections,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        if cancel_event.is_set():
            raise _YdlCancelled("cancelled")
        with yt_dlp.YoutubeDL(opts) as ydl:
            if info_dict is not None:
                try:
                    prepared = prepare_info_for_download(info_dict)
                    ydl.process_ie_result(prepared, download=True)
                    return
                except _YdlCancelled:
                    raise
                except Exception as exc:
                    detail = log_capture.tail() or str(exc)
                    if _is_login_failure(detail):
                        raise _download_failure("", detail, cookie=cookie_text) from exc
                    logger.debug(
                        f"Facebook 复用解析元数据下载失败, 回退重新提取: "
                        f"{redact_error(exc, [cookie_text] if cookie_text else ())}"
                    )
                    remove_new_files(output_dir, existing_names)
                    log_capture.lines.clear()
                    if cancel_event.is_set():
                        raise _YdlCancelled("cancelled") from None
            ydl.download([url])
    except (_YdlCancelled, LoginRequiredError, UnsupportedError, ContentUnavailableError, DownloadError):
        raise
    except (YtDlpDownloadError, Exception) as exc:
        detail = log_capture.tail() or str(exc)
        raise _download_failure("", detail, cookie=cookie_text) from exc
    finally:
        _cleanup_tmpdir_sync(tmpdir)


async def _extract_facebook_info(
    url: str,
    *,
    cookie: CookieInput,
    proxy: str | None,
    timeout: float,
) -> dict[str, Any]:
    cancel_event = threading.Event()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _extract_facebook_info_sync,
                url,
                cookie=cookie,
                proxy=proxy,
                cancel_event=cancel_event,
            ),
            timeout=timeout,
        )
    except BaseException:
        cancel_event.set()
        raise


async def _download_facebook_video(
    url: str,
    *,
    output_dir: Path,
    cookie: CookieInput,
    proxy: str | None,
    connections: int,
    info_dict: dict[str, Any] | None,
    timeout: float,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    cancel_event = threading.Event()
    thread_task = asyncio.create_task(
        asyncio.to_thread(
            _download_facebook_sync,
            url,
            output_dir=output_dir,
            cookie=cookie,
            proxy=proxy,
            connections=connections,
            info_dict=info_dict,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
    )
    try:
        await asyncio.wait_for(asyncio.shield(thread_task), timeout=timeout)
    except BaseException:
        cancel_event.set()

        def _cleanup_after_thread(task: asyncio.Task[None]) -> None:
            if not task.cancelled():
                task.exception()
            _ACTIVE_DOWNLOAD_DIRS.discard(output_dir)
            shutil.rmtree(output_dir, ignore_errors=True)

        if thread_task.done():
            _cleanup_after_thread(thread_task)
        else:
            _ACTIVE_DOWNLOAD_DIRS.add(output_dir)
            thread_task.add_done_callback(_cleanup_after_thread)
        raise


def _is_live_item(item: dict[str, Any]) -> bool:
    return bool(item.get("is_live")) or item.get("live_status") in _LIVE_STATUSES


def _is_usable_video(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if _is_live_item(item):
        return False
    formats = item.get("formats")
    if isinstance(formats, list):
        if not formats:
            return False
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            vcodec = fmt.get("vcodec")
            ext = str(fmt.get("ext") or "").lower()
            if vcodec and str(vcodec).lower() != "none":
                return True
            if vcodec is None and ext in _VIDEO_EXTS:
                return True
        return False
    vcodec = item.get("vcodec")
    ext = str(item.get("ext") or "").lower()
    if vcodec is not None and str(vcodec).lower() == "none":
        return False
    if ext in _PHOTO_EXTS:
        return False
    if vcodec and str(vcodec).lower() != "none":
        return True
    if ext in _VIDEO_EXTS:
        return True
    return item.get("_type") == "video" and not ext


def _is_reel_url(url: str) -> bool:
    from urllib.parse import urlsplit

    return urlsplit(url).path.lower().startswith("/reel/")


def _select_video_entry(data: dict[str, Any], *, canonical_url: str, is_reel: bool) -> tuple[dict[str, Any], str]:
    if _is_live_item(data):
        raise UnsupportedError("不支持直播")
    entries = data.get("entries")
    is_playlist = data.get("_type") == "playlist" or isinstance(entries, list)
    if is_playlist:
        items = list(entries or [])
        if not is_reel:
            if len(items) != 1:
                raise UnsupportedError("链接不支持")
            entry = items[0]
            if not _is_usable_video(entry):
                raise UnsupportedError("链接不支持")
        else:
            entry = next((item for item in items if _is_usable_video(item)), None)
            if entry is None:
                raise UnsupportedError("链接不支持")
        webpage_url = entry.get("webpage_url")
        download_url = (
            webpage_url
            if isinstance(webpage_url, str)
            and webpage_url
            and webpage_url != canonical_url
            and is_facebook_url(webpage_url)
            else canonical_url
        )
        return entry, download_url
    if not _is_usable_video(data):
        raise UnsupportedError("链接不支持")
    return data, canonical_url


class FacebookVideoParseResult(VideoParseResult):
    def __init__(
        self,
        *,
        url: str,
        title: str = "",
        content: str = "",
        thumbnail: str | None = None,
        width: int = 0,
        height: int = 0,
        duration: int = 0,
        download_url: str | None = None,
        direct_url: str | None = None,
        selected_cookie: str | SecretStr | None = None,
        info_dict: dict[str, Any] | None = None,
        extracted_at: float | None = None,
        extracted_proxy: str | None = None,
    ) -> None:
        video = VideoRef(
            url=download_url or url,
            thumb_url=thumbnail,
            width=width,
            height=height,
            duration=duration,
        )
        super().__init__(title=title, video=video, content=content)
        self.platform = Platform.FACEBOOK
        self.raw_url = url
        self.download_url = download_url or url
        self.direct_url = direct_url
        self._info_dict: dict[str, Any] | None = info_dict
        self._extracted_at: float | None = extracted_at
        self._extracted_proxy: str | None = extracted_proxy
        if isinstance(selected_cookie, SecretStr):
            self.selected_cookie: SecretStr | None = selected_cookie
        elif selected_cookie:
            self.selected_cookie = SecretStr(selected_cookie)
        else:
            self.selected_cookie = None

    def _fresh_info_for_download(self, proxy: str | None) -> dict[str, Any] | None:
        if self._info_dict is None or self._extracted_at is None:
            return None
        if proxy != self._extracted_proxy:
            return None
        if (time.monotonic() - self._extracted_at) > INFO_REUSE_TTL:
            return None
        return self._info_dict

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = DEFAULT_FRAGMENT_CONNECTIONS,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        url = self.download_url or self.raw_url
        fresh_info = self._fresh_info_for_download(proxy)
        loop = asyncio.get_running_loop()
        stop_progress = threading.Event()
        on_progress, pending_cb = make_ytdlp_progress_bridge(
            loop=loop,
            cancel_event=stop_progress,
            callback=callback,
            callback_args=callback_args,
            callback_kwargs=callback_kwargs,
        )

        aborted = False
        try:
            try:
                await _download_facebook_video(
                    url,
                    output_dir=output_dir,
                    cookie=cookie_value,
                    proxy=proxy,
                    connections=max(1, connections),
                    info_dict=fresh_info,
                    timeout=DOWNLOAD_TIMEOUT,
                    on_progress=on_progress,
                )
            except TimeoutError as e:
                aborted = True
                raise DownloadError("Facebook 视频下载超时") from e
            except BaseException:
                aborted = True
                raise
            finally:
                stop_progress.set()
                if aborted:
                    for task in list(pending_cb):
                        if not task.done() and task.cancelling() == 0:
                            task.cancel()
                if pending_cb:
                    await asyncio.gather(*list(pending_cb), return_exceptions=True)

            path = _find_downloaded_file(output_dir)
            if path is None:
                raise DownloadError("yt-dlp 未生成视频文件")

            ref = self.media if isinstance(self.media, VideoRef) else None
            width = ref.width if ref else 0
            height = ref.height if ref else 0
            duration = ref.duration if ref else 0
            try:
                info = await asyncio.to_thread(MediaInfoReader.read, path)
            except Exception:
                info = None
            if info is not None:
                width = info.width or width
                height = info.height or height
                duration = info.duration or duration
            video = VideoFile(path=path, width=width, height=height, duration=duration)
            return DownloadResult(video, output_dir)
        except BaseException:
            if output_dir not in _ACTIVE_DOWNLOAD_DIRS:
                shutil.rmtree(output_dir, ignore_errors=True)
            raise


def _find_downloaded_file(output_dir: Path) -> Path | None:
    try:
        candidates = [
            path
            for path in output_dir.iterdir()
            if path.is_file()
            and path.name.startswith("video.")
            and not path.name.endswith((".part", ".ytdl", ".json", ".temp", ".tmp"))
        ]
    except OSError:
        return None
    if not candidates:
        return None
    mp4 = [path for path in candidates if path.suffix.lower() == ".mp4"]
    pool = mp4 or candidates
    return max(pool, key=lambda path: path.stat().st_size)


def _int_value(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _float_value(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return num if num == num and num not in (float("inf"), float("-inf")) else 0.0


def _direct_video_url(entry: dict[str, Any]) -> str | None:
    direct = entry.get("url")
    if isinstance(direct, str) and direct:
        return direct
    formats = entry.get("formats")
    if not isinstance(formats, list):
        return None
    candidates = [
        item for item in formats if isinstance(item, dict) and isinstance(item.get("url"), str) and item.get("url")
    ]
    by_id = {str(item.get("format_id", "")).lower(): item for item in candidates}
    for format_id in ("hd", "sd"):
        if format_id in by_id:
            return str(by_id[format_id]["url"])
    video_formats = [
        item
        for item in candidates
        if item.get("video_ext") not in (None, "", "none")
        or (item.get("vcodec") not in (None, "", "none"))
    ]
    muxed_formats = [item for item in video_formats if item.get("acodec") not in (None, "", "none")]
    pool = muxed_formats or video_formats or candidates
    if not pool:
        return None
    best = max(
        pool,
        key=lambda item: (
            _int_value(item.get("height")),
            _int_value(item.get("width")),
            _float_value(item.get("tbr")),
            _int_value(item.get("filesize") or item.get("filesize_approx")),
        ),
    )
    url = best.get("url")
    return str(url) if isinstance(url, str) else None


async def parse_facebook_video(
    url: str,
    *,
    cookie: CookieInput = None,
    proxy: str | None = None,
) -> FacebookVideoParseResult:
    """Extract Facebook video/Reel metadata through in-process yt-dlp."""
    cookie_text = _cookie_text(cookie)
    try:
        data = await _extract_facebook_info(url, cookie=cookie_text, proxy=proxy, timeout=METADATA_TIMEOUT)
    except TimeoutError as e:
        raise ParseError("解析 Facebook 视频信息超时") from e
    if not isinstance(data, dict):
        raise ParseError("解析 yt-dlp JSON 失败")

    entry, download_url = _select_video_entry(data, canonical_url=url, is_reel=_is_reel_url(url))
    title = str(entry.get("title") or data.get("title") or "")
    content = str(entry.get("description") or data.get("description") or "")
    thumbnail = entry.get("thumbnail") or data.get("thumbnail")
    return FacebookVideoParseResult(
        url=url,
        title=title,
        content=content,
        thumbnail=str(thumbnail) if thumbnail else None,
        width=_int_value(entry.get("width") or data.get("width")),
        height=_int_value(entry.get("height") or data.get("height")),
        duration=_int_value(entry.get("duration") or data.get("duration")),
        download_url=download_url,
        direct_url=_direct_video_url(entry) or _direct_video_url(data),
        selected_cookie=cookie_text,
        info_dict=entry,
        extracted_at=time.monotonic(),
        extracted_proxy=proxy,
    )
