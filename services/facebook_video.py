import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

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

from log import logger
from utils.redaction import redact_error, redact_secrets

from .facebook_url import is_facebook_url

logger = logger.bind(name="FacebookVideo")

METADATA_TIMEOUT = 60.0
DOWNLOAD_TIMEOUT = 60 * 30

_LIVE_STATUSES = {"is_live", "is_upcoming"}
_PHOTO_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "heic", "bmp", "avif"}
_VIDEO_EXTS = {"mp4", "mkv", "webm", "mov", "m4v", "avi", "flv", "ts", "3gp"}

_LOGIN_RE = re.compile(
    r"(?i)(?:log[ -]?in|sign[ -]?in|authentication|not logged in|logged out|requires? (?:a )?cookies?|"
    r"cookies? (?:are |is )?required|use --cookies|registered users|login_required|checkpoint)"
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
    if _is_login_failure(raw):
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
    except Exception as e:
        raise ParseError("Cookie 格式无效") from e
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


async def _terminate_process_tree(proc: Any, *, group_only: bool = False) -> None:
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
        if not group_only:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
    else:
        if pid:
            try:
                # start_new_session makes the yt-dlp pid the process-group id;
                # killing the group also reaches children after the leader exits.
                killpg = getattr(os, "killpg", None)
                sigkill = getattr(signal, "SIGKILL", None)
                if killpg is not None and sigkill is not None:
                    killpg(pid, sigkill)
                elif not group_only:
                    proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                if not group_only:
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
        elif not group_only:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
    if not group_only:
        try:
            await proc.wait()
        except Exception:
            pass


async def _cleanup_tmpdir(path: Path) -> None:
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            await asyncio.sleep(0.1 * (attempt + 1))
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


def _decode(data: bytes | str | None) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data or ""


_SUBPROCESS_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "DENO_INSTALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "LANG",
    "LC_ALL",
)


def _subprocess_env() -> dict[str, str]:
    # Strip bot credentials and ambient proxy env so yt-dlp/deno only see runtime paths.
    env = {k: v for k in _SUBPROCESS_ENV_KEYS if (v := os.environ.get(k)) is not None}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


async def _run_ytdlp(args: list[str], url: str, *, cookie: CookieInput, timeout: float) -> tuple[int, str, str]:
    tmpdir = Path(tempfile.mkdtemp(prefix="ph-fb-"))
    proc: Any = None
    terminated = False
    try:
        pairs = _normalized_cookie_pairs(cookie)
        cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config"]
        if pairs:
            cookie_file = _write_cookie_file(tmpdir, pairs)
            cmd += ["--cookies", str(cookie_file)]
        cmd += [*args, "--", url]

        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "stdin": asyncio.subprocess.DEVNULL,
            "env": _subprocess_env(),
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            terminated = True
            await _terminate_process_tree(proc)
            raise TimeoutError("yt-dlp 超时") from None
        except BaseException:
            terminated = True
            await _terminate_process_tree(proc)
            raise
        return proc.returncode or 0, _decode(stdout), _decode(stderr)
    finally:
        if proc is not None and not terminated:
            if proc.returncode is None:
                await _terminate_process_tree(proc)
            elif os.name != "nt" and getattr(proc, "pid", None):
                await _terminate_process_tree(proc, group_only=True)
        await _cleanup_tmpdir(tmpdir)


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
        if isinstance(selected_cookie, SecretStr):
            self.selected_cookie: SecretStr | None = selected_cookie
        elif selected_cookie:
            self.selected_cookie = SecretStr(selected_cookie)
        else:
            self.selected_cookie = None

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple = (),
        callback_kwargs: dict | None = None,
        proxy: str | None = None,
        headers: dict | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        args = [
            "--no-warnings",
            "--no-progress",
            "-S",
            "vcodec:h264",
            "--merge-output-format",
            "mp4",
            "-o",
            str(output_dir / "video.%(ext)s"),
        ]
        if proxy:
            args += ["--proxy", proxy]
        url = self.download_url or self.raw_url
        try:
            try:
                returncode, stdout, stderr = await _run_ytdlp(
                    args, url, cookie=cookie_value, timeout=DOWNLOAD_TIMEOUT
                )
            except TimeoutError as e:
                raise DownloadError("Facebook 视频下载超时") from e
            if returncode != 0:
                raise _download_failure(stdout, stderr, cookie=cookie_value)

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
    """Extract Facebook video/Reel metadata through a dedicated yt-dlp subprocess."""
    cookie_text = _cookie_text(cookie)
    args = ["--no-warnings", "--no-progress", "--skip-download", "--dump-single-json"]
    if proxy:
        args += ["--proxy", proxy]
    try:
        returncode, stdout, stderr = await _run_ytdlp(args, url, cookie=cookie_text, timeout=METADATA_TIMEOUT)
    except TimeoutError as e:
        raise ParseError("解析 Facebook 视频信息超时") from e
    if returncode != 0:
        raise _metadata_failure(stdout, stderr, cookie=cookie_text)
    try:
        data = json.loads(stdout)
    except Exception as e:
        detail = _sanitized_detail(stderr or stdout, cookie_text)
        raise ParseError(f"解析 yt-dlp JSON 失败: {detail}") from e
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
    )
