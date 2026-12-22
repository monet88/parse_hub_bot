from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from parsehub import DownloadResult, Platform
from parsehub.errors import (
    ContentUnavailableError,
    DownloadError,
    LoginRequiredError,
    ParseError,
    UnsupportedError,
)
from parsehub.types import (
    AnyMediaFile,
    AnyMediaRef,
    AnyParseResult,
    ImageFile,
    ImageParseResult,
    ImageRef,
    MultimediaParseResult,
    ProgressUnit,
    VideoFile,
    VideoParseResult,
    VideoRef,
)
from parsehub.utils.helpers import SecretCookie
from parsehub.utils.media_info import MediaInfoReader
from pydantic import SecretStr

from log import logger
from services.facebook_video import CookieInput, _cookie_text
from services.gallery_media import _rmtree_shielded
from services.instagram_url import (
    InstagramStoryTarget,
    canonicalize_instagram_story_url,
    is_instagram_story_url,
    is_instagram_user_bucket_url,
    parse_instagram_story_target,
)
from services.story_media import (
    DashSelection,
    download_and_mux_dash,
    download_cdn_file,
    is_allowed_cdn_url,
    parse_dash_mpd,
)
from services.story_ssr import (
    MAX_SSR_HTML_BYTES,
    HostAllowlist,
    SsrFetchResult,
    extract_script_json_payloads,
    fetch_ssr_html,
    iter_json_nodes,
)

__all__ = [
    "INSTAGRAM_ALLOWLIST",
    "MAX_INSTAGRAM_STORY_ITEMS",
    "STORY_ITEM_LIMIT_MESSAGE",
    "InstagramStoryMultimediaParseResult",
    "InstagramStoryPhotoParseResult",
    "InstagramStoryTarget",
    "InstagramStoryVideoParseResult",
    "StoryItemLimitError",
    "canonicalize_instagram_story_url",
    "has_authenticated_instagram_viewer",
    "is_instagram_story_url",
    "is_instagram_user_bucket_url",
    "parse_instagram_story",
    "parse_instagram_story_target",
    "probe_instagram_session",
    "validate_instagram_story_cookie",
]

logger = logger.bind(name="InstagramStory")

INSTAGRAM_ALLOWLIST = HostAllowlist(domain_suffixes=frozenset({"instagram.com"}))
MAX_INSTAGRAM_STORY_ITEMS = 30
STORY_ITEM_LIMIT_MESSAGE = "Instagram Story 数量超过上限 (最多 30 项)，请发送单条 Story 链接"

_STORY_CONTAINER_KEYS: tuple[str, ...] = (
    "xdt_api__v1__feed__reels_media",
    "xdt_api__v1__feed__reels_media__connection",
)
_DIGITS_RE = re.compile(r"^\d+$")
_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "webp"})

_LOGGED_OUT_RE = re.compile(r'(?:\\?"is_logged_in\\?"\s*:\s*false)')
_VIEWER_ID_RE = re.compile(
    r'(?:\\?"(?:viewerId|viewer_id|ds_user_id|USER_ID|actorID)\\?"\s*:\s*(?:\\?"([1-9]\d*)\\?"|([1-9]\d*)(?=[,\s}\]])))'
)
_VIEWER_OBJ_RE = re.compile(
    r'\\?"viewer\\?"\s*:\s*\{[^{}]{0,400}\\?"(?:id|pk)\\?"\s*:\s*\\?"?([1-9]\d*)\\?"?'
)


class StoryItemLimitError(UnsupportedError):
    """Raised when an un-targeted Instagram Story bucket or Highlight exceeds MAX_INSTAGRAM_STORY_ITEMS."""

    def __init__(self, message: str = STORY_ITEM_LIMIT_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class _ProgressiveCandidate:
    url: str
    width: int
    height: int
    index: int


@dataclass(frozen=True)
class _PhotoCandidate:
    url: str
    width: int
    height: int


@dataclass(frozen=True)
class _VideoMediaPlan:
    dash: DashSelection | None
    progressive: _ProgressiveCandidate | None
    width: int
    height: int
    duration: int
    thumbnail: str | None


@dataclass(frozen=True)
class _ExtractedStoryItem:
    story_pk: str
    media_type: int
    photo: _PhotoCandidate | None = None
    video: _VideoMediaPlan | None = None
    caption: str = ""


def _int_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, parsed)


def _photo_extension(url: str) -> str:
    path = urlsplit(url).path
    suffix = Path(path).suffix.lower().lstrip(".")
    if suffix in _IMAGE_EXTS:
        return "jpg" if suffix == "jpeg" else suffix
    return "jpg"


def _is_challenge_or_checkpoint_url(url: str) -> bool:
    path = (urlsplit(url).path or "").lower()
    return (
        path == "/challenge"
        or path.startswith("/challenge/")
        or path == "/checkpoint"
        or path.startswith("/checkpoint/")
    )


def _is_accounts_login_url(url: str) -> bool:
    path = (urlsplit(url).path or "").lower()
    return path == "/accounts/login" or path.startswith("/accounts/login/")


def _is_root_path_url(url: str) -> bool:
    path = urlsplit(url).path or ""
    return path in ("", "/")


def has_authenticated_instagram_viewer(html: str) -> bool:
    """Positively verify authenticated Instagram viewer markers in SSR HTML/JSON.

    Degraded anonymous shells, null/zero viewer IDs, and explicit is_logged_in=false
    payloads fail closed (return False).
    """
    if not html:
        return False
    if _LOGGED_OUT_RE.search(html):
        return False
    if _VIEWER_ID_RE.search(html):
        return True
    return bool(_VIEWER_OBJ_RE.search(html))


async def probe_instagram_session(
    cookie: CookieInput,
    *,
    url: str = "https://www.instagram.com/accounts/edit/",
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_404: bool = False,
) -> bool:
    """Metadata-only authenticated session probe reusable by Cookie Sync (#12) and expiry disambiguation.

    Raises LoginRequiredError (with SecretCookie only when cookie_sent is True) on
    /challenge/, /checkpoint/, /accounts/login/, or 401/403. Propagates transport,
    timeout, proxy 407, and upstream 429/5xx errors directly as ParseError/httpx.HTTPError.
    """
    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Instagram Story 需要登录", cookie=None)

    treat_root_as_login = not _is_root_path_url(url)

    def _is_login_redirect(next_url: str) -> bool:
        if _is_challenge_or_checkpoint_url(next_url) or _is_accounts_login_url(next_url):
            return True
        return treat_root_as_login and _is_root_path_url(next_url)

    ssr = await fetch_ssr_html(
        url,
        allowlist=INSTAGRAM_ALLOWLIST,
        cookie=cookie_text,
        cookie_domain=".instagram.com",
        proxy=proxy,
        max_bytes=MAX_SSR_HTML_BYTES,
        is_login_url=_is_login_redirect,
        transport=transport,
        allow_404=allow_404,
    )
    if (
        _is_challenge_or_checkpoint_url(ssr.url)
        or _is_accounts_login_url(ssr.url)
        or (treat_root_as_login and _is_root_path_url(ssr.url))
    ):
        raise LoginRequiredError(
            "Instagram 需要登录",
            cookie=SecretCookie(cookie_text) if ssr.cookie_sent else None,
        )
    return has_authenticated_instagram_viewer(ssr.html)


def _extract_item_pk(item: dict[str, Any]) -> str | None:
    for key in ("pk", "id"):
        raw = item.get(key)
        if isinstance(raw, (str, int)) and not isinstance(raw, bool):
            token = str(raw).strip().split("_", 1)[0].strip()
            if token and _DIGITS_RE.fullmatch(token):
                return token
    return None


def _extract_photo_candidate(item: dict[str, Any]) -> _PhotoCandidate | None:
    image_versions = item.get("image_versions2")
    if not isinstance(image_versions, dict):
        return None
    raw_candidates = image_versions.get("candidates")
    if not isinstance(raw_candidates, list):
        return None
    candidates: list[_PhotoCandidate] = []
    for cand in raw_candidates:
        if not isinstance(cand, dict):
            continue
        raw_url = cand.get("url")
        if not isinstance(raw_url, str):
            continue
        url = raw_url.strip()
        if not is_allowed_cdn_url(url):
            continue
        candidates.append(
            _PhotoCandidate(
                url=url,
                width=_int_value(cand.get("width")),
                height=_int_value(cand.get("height")),
            )
        )
    if not candidates:
        return None
    return max(candidates, key=lambda c: (c.width * c.height, max(c.width, c.height)))


def _extract_video_plan(item: dict[str, Any]) -> _VideoMediaPlan | None:
    item_width = _int_value(item.get("original_width"))
    item_height = _int_value(item.get("original_height"))
    duration = _int_value(item.get("video_duration"))

    progressives: list[_ProgressiveCandidate] = []
    raw_versions = item.get("video_versions")
    if isinstance(raw_versions, list):
        for idx, ver in enumerate(raw_versions):
            if not isinstance(ver, dict):
                continue
            raw_url = ver.get("url")
            if not isinstance(raw_url, str):
                continue
            url = raw_url.strip()
            if not is_allowed_cdn_url(url):
                continue
            progressives.append(
                _ProgressiveCandidate(
                    url=url,
                    width=_int_value(ver.get("width")),
                    height=_int_value(ver.get("height")),
                    index=idx,
                )
            )

    best_prog: _ProgressiveCandidate | None = None
    if progressives:
        sized = [p for p in progressives if p.width > 0 and p.height > 0]
        if sized:
            best_prog = max(sized, key=lambda p: (p.width * p.height, max(p.width, p.height), -p.index))
        else:
            # SSR video_versions frequently omits width/height; index 0 is the primary progressive MP4.
            best_prog = progressives[0]

    best_dash: DashSelection | None = None
    raw_dash = item.get("video_dash_manifest")
    if isinstance(raw_dash, str) and raw_dash.strip():
        try:
            best_dash = parse_dash_mpd(raw_dash)
        except ParseError:
            best_dash = None

    if best_prog is None and best_dash is None:
        return None

    has_audio = item.get("has_audio")
    is_silent = has_audio is False

    use_dash = False
    if best_dash is not None:
        if best_prog is None:
            use_dash = True
        elif best_dash.video.is_8bit_h264:
            audio_ok = (
                (best_dash.audio is None or best_dash.audio.is_aac)
                if is_silent
                else (best_dash.audio is not None and best_dash.audio.is_aac)
            )
            if audio_ok:
                dash_area = best_dash.video.width * best_dash.video.height
                prog_area = best_prog.width * best_prog.height
                ref_area = prog_area if prog_area > 0 else (item_width * item_height)
                if ref_area > 0:
                    use_dash = dash_area > ref_area
                else:
                    use_dash = max(best_dash.video.width, best_dash.video.height) > 1280

    chosen_dash = best_dash if use_dash else None
    chosen_prog = None if use_dash else best_prog
    if chosen_dash is not None:
        final_w = chosen_dash.video.width or item_width
        final_h = chosen_dash.video.height or item_height
    elif chosen_prog is not None:
        final_w = chosen_prog.width or item_width
        final_h = chosen_prog.height or item_height
    else:
        return None

    thumb = _extract_photo_candidate(item)
    return _VideoMediaPlan(
        dash=chosen_dash,
        progressive=chosen_prog,
        width=final_w,
        height=final_h,
        duration=duration,
        thumbnail=thumb.url if thumb else None,
    )


def _extract_item_caption(item: dict[str, Any]) -> str:
    caption = item.get("caption")
    if isinstance(caption, dict):
        text = caption.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    elif isinstance(caption, str) and caption.strip():
        return caption.strip()
    return ""


def _extract_story_item(raw_item: dict[str, Any]) -> _ExtractedStoryItem | None:
    pk = _extract_item_pk(raw_item)
    if pk is None:
        return None
    media_type = _int_value(raw_item.get("media_type"))
    caption = _extract_item_caption(raw_item)
    if media_type == 1:
        photo = _extract_photo_candidate(raw_item)
        if photo is None:
            return None
        return _ExtractedStoryItem(story_pk=pk, media_type=1, photo=photo, caption=caption)
    if media_type == 2:
        video = _extract_video_plan(raw_item)
        if video is None:
            return None
        return _ExtractedStoryItem(story_pk=pk, media_type=2, video=video, caption=caption)
    return None


def _collect_reels_from_payloads(payloads: list[Any]) -> list[dict[str, Any]]:
    reels: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add_reel(obj: Any) -> None:
        if isinstance(obj, dict) and isinstance(obj.get("items"), list) and id(obj) not in seen:
            seen.add(id(obj))
            reels.append(obj)

    def harvest_container(val: Any) -> None:
        if isinstance(val, list):
            for entry in val:
                add_reel(entry)
        elif isinstance(val, dict):
            add_reel(val)
            for key in ("reels_media", "nodes"):
                seq = val.get(key)
                if isinstance(seq, list):
                    for entry in seq:
                        add_reel(entry)
            edges = val.get("edges")
            if isinstance(edges, list):
                for edge in edges:
                    if isinstance(edge, dict):
                        add_reel(edge.get("node"))
            reels_map = val.get("reels")
            if isinstance(reels_map, dict):
                for entry in reels_map.values():
                    add_reel(entry)
            elif isinstance(reels_map, list):
                for entry in reels_map:
                    add_reel(entry)

    for payload in payloads:
        for node in iter_json_nodes(payload):
            if not isinstance(node, dict):
                continue
            for key in _STORY_CONTAINER_KEYS:
                if key in node:
                    harvest_container(node[key])
    return reels


def _select_target_reel(reels: list[dict[str, Any]], target: InstagramStoryTarget) -> dict[str, Any] | None:
    if not reels:
        return None
    if target.kind == "highlight" and target.highlight_id:
        expected_ids = {f"highlight:{target.highlight_id}", target.highlight_id}
        for reel in reels:
            reel_id = str(reel.get("id") or "").strip()
            if reel_id in expected_ids:
                return reel
        # Fall back only if a single unlabeled reel was returned without an id.
        if len(reels) == 1 and not str(reels[0].get("id") or "").strip():
            return reels[0]
        return None
    if target.story_pk:
        for reel in reels:
            items = reel.get("items")
            if isinstance(items, list) and any(
                isinstance(it, dict) and _extract_item_pk(it) == target.story_pk for it in items
            ):
                return reel
        return None
    if target.username:
        for reel in reels:
            user = reel.get("user")
            if isinstance(user, dict):
                uname = str(user.get("username") or "").strip().lower()
                if uname == target.username:
                    return reel
        if len(reels) == 1:
            user = reels[0].get("user")
            has_uname = isinstance(user, dict) and bool(str(user.get("username") or "").strip())
            if not has_uname:
                return reels[0]
        return None
    return reels[0]


def _extract_reel_title(reel: dict[str, Any], target: InstagramStoryTarget) -> str:
    user = reel.get("user")
    username = ""
    if isinstance(user, dict):
        raw_uname = user.get("username")
        if isinstance(raw_uname, str) and raw_uname.strip():
            username = raw_uname.strip()
    if not username and target.username:
        username = target.username
    raw_title = reel.get("title")
    highlight_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ""
    if highlight_title and username:
        return f"@{username} · {highlight_title}"
    if highlight_title:
        return highlight_title
    if username:
        return f"@{username}"
    return ""


async def _fetch_story_reel(
    target: InstagramStoryTarget,
    *,
    cookie: str,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any], SsrFetchResult]:
    login_redirects: list[str] = []

    def _is_primary_login_redirect(next_url: str) -> bool:
        if (
            _is_challenge_or_checkpoint_url(next_url)
            or _is_accounts_login_url(next_url)
            or _is_root_path_url(next_url)
        ):
            login_redirects.append(next_url)
            return True
        return False

    try:
        ssr = await fetch_ssr_html(
            target.canonical_url,
            allowlist=INSTAGRAM_ALLOWLIST,
            cookie=cookie,
            cookie_domain=".instagram.com",
            proxy=proxy,
            max_bytes=MAX_SSR_HTML_BYTES,
            is_login_url=_is_primary_login_redirect,
            transport=transport,
        )
    except LoginRequiredError:
        redirect_url = login_redirects[-1] if login_redirects else ""
        if _is_challenge_or_checkpoint_url(redirect_url):
            raise
        if target.kind == "story_item" and target.username and _is_accounts_login_url(redirect_url):
            probe_url = f"https://www.instagram.com/stories/{target.username}/"
            is_authed = await probe_instagram_session(
                cookie,
                url=probe_url,
                proxy=proxy,
                transport=transport,
                allow_404=True,
            )
            if is_authed:
                raise ContentUnavailableError("Instagram Story 不存在或已过期") from None
        raise

    if _is_challenge_or_checkpoint_url(ssr.url) or _is_accounts_login_url(ssr.url) or _is_root_path_url(ssr.url):
        raise LoginRequiredError(
            "Instagram Story 需要登录",
            cookie=SecretCookie(cookie) if ssr.cookie_sent else None,
        )

    payloads = extract_script_json_payloads(ssr.html, required_keys=_STORY_CONTAINER_KEYS)
    reels = _collect_reels_from_payloads(payloads)
    reel = _select_target_reel(reels, target)
    if reel is None:
        if has_authenticated_instagram_viewer(ssr.html):
            raise ContentUnavailableError("Instagram Story 不存在或已过期")
        raise LoginRequiredError(
            "Instagram Story 需要登录",
            cookie=SecretCookie(cookie) if ssr.cookie_sent else None,
        )
    return reel, ssr


async def validate_instagram_story_cookie(
    url: str,
    *,
    cookie: CookieInput,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Validate an Instagram cookie against a Story/Highlight URL without downloading media.

    Reusable by ParseService.test_cookie and Cookie Sync (#12): returns None when the
    session is positively verified (including when a previously failed story has expired
    while the cookie is authenticated). Raises LoginRequiredError on invalid/challenged
    sessions and propagates transport/407/429/5xx errors as ParseError/httpx.HTTPError.
    """
    target = parse_instagram_story_target(url)
    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Instagram Story 需要登录", cookie=None)
    try:
        _reel, ssr = await _fetch_story_reel(target, cookie=cookie_text, proxy=proxy, transport=transport)
    except LoginRequiredError:
        raise
    except ContentUnavailableError:
        return
    if not has_authenticated_instagram_viewer(ssr.html):
        raise LoginRequiredError(
            "Instagram Story 需要登录",
            cookie=SecretCookie(cookie_text) if ssr.cookie_sent else None,
        )


def _select_story_items(
    reel: dict[str, Any],
    target: InstagramStoryTarget,
) -> list[_ExtractedStoryItem]:
    raw_items = reel.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ContentUnavailableError("Instagram Story 不存在或已过期")

    if target.story_pk is not None:
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            if _extract_item_pk(raw_item) == target.story_pk:
                extracted = _extract_story_item(raw_item)
                if extracted is None:
                    raise ContentUnavailableError("Instagram Story 不包含可下载的媒体")
                return [extracted]
        raise ContentUnavailableError("Instagram Story 不存在或已过期")

    downloadable: list[_ExtractedStoryItem] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        extracted = _extract_story_item(raw_item)
        if extracted is not None:
            downloadable.append(extracted)

    if not downloadable:
        raise ContentUnavailableError("Instagram Story 不包含可下载的媒体")
    if len(downloadable) > MAX_INSTAGRAM_STORY_ITEMS:
        raise StoryItemLimitError()
    return downloadable


async def _download_single_item(
    item: _ExtractedStoryItem,
    *,
    output_dir: Path,
    file_stem: str,
    proxy: str | None = None,
    cdn_transport: httpx.AsyncBaseTransport | None = None,
) -> AnyMediaFile:
    if item.media_type == 2 and item.video is not None:
        dest = output_dir / f"{file_stem}.mp4"
        if item.video.dash is not None:
            await download_and_mux_dash(
                item.video.dash,
                dest,
                proxy=proxy,
                transport=cdn_transport,
            )
        elif item.video.progressive is not None:
            await download_cdn_file(
                item.video.progressive.url,
                dest,
                proxy=proxy,
                transport=cdn_transport,
            )
        else:
            raise DownloadError("未找到可用的 Instagram Story 视频流")

        width = item.video.width
        height = item.video.height
        duration = item.video.duration
        try:
            info = await asyncio.to_thread(MediaInfoReader.read, dest)
        except Exception:
            info = None
        if info is not None:
            width = info.width or width
            height = info.height or height
            duration = info.duration or duration
        return VideoFile(path=dest, width=width, height=height, duration=duration)

    if item.media_type == 1 and item.photo is not None:
        ext = _photo_extension(item.photo.url)
        dest = output_dir / f"{file_stem}.{ext}"
        await download_cdn_file(
            item.photo.url,
            dest,
            proxy=proxy,
            transport=cdn_transport,
        )
        return ImageFile(path=dest, width=item.photo.width, height=item.photo.height)

    raise ContentUnavailableError("Instagram Story 不包含可下载的媒体")


def _to_secret_cookie(selected_cookie: str | SecretStr | None) -> SecretStr | None:
    if isinstance(selected_cookie, SecretStr):
        return selected_cookie
    if selected_cookie:
        return SecretStr(selected_cookie)
    return None


class InstagramStoryVideoParseResult(VideoParseResult):
    def __init__(
        self,
        *,
        url: str,
        story_pk: str,
        title: str = "",
        content: str = "",
        thumbnail: str | None = None,
        width: int = 0,
        height: int = 0,
        duration: int = 0,
        selected_cookie: str | SecretStr | None = None,
        parser_proxy: str | None = None,
        ssr_transport: httpx.AsyncBaseTransport | None = None,
        cdn_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        video = VideoRef(
            url=url,
            thumb_url=thumbnail,
            width=width,
            height=height,
            duration=duration,
        )
        super().__init__(title=title, video=video, content=content)
        self.platform = Platform.INSTAGRAM
        self.raw_url = url
        self.story_pk = story_pk
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
        self.selected_cookie: SecretStr | None = _to_secret_cookie(selected_cookie)

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        if not cookie_value:
            raise LoginRequiredError("Instagram Story 需要登录", cookie=None)

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            target = parse_instagram_story_target(self.raw_url)
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            reel, _ = await _fetch_story_reel(
                target,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            fresh_map = _extract_items_by_pk(reel)
            item = fresh_map.get(self.story_pk)
            if item is None or item.media_type != 2:
                raise ContentUnavailableError("Instagram Story 视频已不可用")

            media_file = await _download_single_item(
                item,
                output_dir=output_dir,
                file_stem=f"story_{self.story_pk}",
                proxy=proxy,
                cdn_transport=self._cdn_transport,
            )
            return DownloadResult(media_file, output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


class InstagramStoryPhotoParseResult(ImageParseResult):
    def __init__(
        self,
        *,
        url: str,
        story_pk: str,
        photo_url: str,
        title: str = "",
        content: str = "",
        width: int = 0,
        height: int = 0,
        selected_cookie: str | SecretStr | None = None,
        parser_proxy: str | None = None,
        ssr_transport: httpx.AsyncBaseTransport | None = None,
        cdn_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        ext = _photo_extension(photo_url)
        ref = ImageRef(url=photo_url, ext=ext, width=width, height=height)
        super().__init__(title=title, photo=[ref], content=content)
        self.platform = Platform.INSTAGRAM
        self.raw_url = url
        self.story_pk = story_pk
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
        self.selected_cookie: SecretStr | None = _to_secret_cookie(selected_cookie)

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        if not cookie_value:
            raise LoginRequiredError("Instagram Story 需要登录", cookie=None)

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            target = parse_instagram_story_target(self.raw_url)
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            reel, _ = await _fetch_story_reel(
                target,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            fresh_map = _extract_items_by_pk(reel)
            item = fresh_map.get(self.story_pk)
            if item is None or item.media_type != 1:
                raise ContentUnavailableError("Instagram Story 图片已不可用")

            media_file = await _download_single_item(
                item,
                output_dir=output_dir,
                file_stem=f"story_{self.story_pk}",
                proxy=proxy,
                cdn_transport=self._cdn_transport,
            )
            return DownloadResult([media_file], output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


def _extract_items_by_pk(reel: dict[str, Any]) -> dict[str, _ExtractedStoryItem]:
    raw_items = reel.get("items")
    if not isinstance(raw_items, list):
        return {}
    by_pk: dict[str, _ExtractedStoryItem] = {}
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        extracted = _extract_story_item(raw_item)
        if extracted is not None and extracted.story_pk not in by_pk:
            by_pk[extracted.story_pk] = extracted
    return by_pk


class InstagramStoryMultimediaParseResult(MultimediaParseResult):
    def __init__(
        self,
        *,
        url: str,
        items: list[_ExtractedStoryItem],
        title: str = "",
        content: str = "",
        selected_cookie: str | SecretStr | None = None,
        parser_proxy: str | None = None,
        ssr_transport: httpx.AsyncBaseTransport | None = None,
        cdn_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        refs: list[AnyMediaRef] = []
        ref_to_pk: dict[int, str] = {}
        story_pks: list[str] = []
        for item in items:
            if item.media_type == 2 and item.video is not None:
                ref: AnyMediaRef = VideoRef(
                    url=url,
                    thumb_url=item.video.thumbnail,
                    width=item.video.width,
                    height=item.video.height,
                    duration=item.video.duration,
                )
            elif item.media_type == 1 and item.photo is not None:
                ref = ImageRef(
                    url=item.photo.url,
                    ext=_photo_extension(item.photo.url),
                    width=item.photo.width,
                    height=item.photo.height,
                )
            else:
                continue
            refs.append(ref)
            ref_to_pk[id(ref)] = item.story_pk
            story_pks.append(item.story_pk)

        super().__init__(title=title, media=refs, content=content)
        self.platform = Platform.INSTAGRAM
        self.raw_url = url
        self._story_pks: list[str] = story_pks
        self._ref_to_pk: dict[int, str] = ref_to_pk
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
        self.selected_cookie: SecretStr | None = _to_secret_cookie(selected_cookie)

    def _active_story_pks(self) -> list[str]:
        if isinstance(self.media, list):
            resolved: list[str] = []
            for idx, ref in enumerate(self.media):
                pk = self._ref_to_pk.get(id(ref))
                if pk is None and idx < len(self._story_pks):
                    pk = self._story_pks[idx]
                if pk is not None:
                    resolved.append(pk)
            return resolved
        return list(self._story_pks)

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: Callable[..., Any] | None = None,
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        if not cookie_value:
            raise LoginRequiredError("Instagram Story 需要登录", cookie=None)

        target_pks = self._active_story_pks()
        if not target_pks:
            raise ContentUnavailableError("Instagram Story 不包含可下载的媒体")

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            target = parse_instagram_story_target(self.raw_url)
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy

            # Coalesce sibling CDN re-extraction to at most ONE SSR fetch per download job,
            # keying items by immutable story_pk rather than mutable list index.
            refresh_lock = asyncio.Lock()
            fresh_by_pk: dict[str, _ExtractedStoryItem] | None = None

            async def get_fresh_item(pk: str) -> _ExtractedStoryItem | None:
                nonlocal fresh_by_pk
                if fresh_by_pk is None:
                    async with refresh_lock:
                        if fresh_by_pk is None:
                            reel, _ = await _fetch_story_reel(
                                target,
                                cookie=cookie_value,
                                proxy=ssr_proxy,
                                transport=self._ssr_transport,
                            )
                            fresh_by_pk = _extract_items_by_pk(reel)
                return fresh_by_pk.get(pk)

            sem = asyncio.Semaphore(max(1, concurrency))
            results: list[AnyMediaFile | None] = [None] * len(target_pks)
            completed = 0
            total = len(target_pks)
            cb_kwargs = callback_kwargs or {}

            async def worker(idx: int, pk: str) -> None:
                nonlocal completed
                async with sem:
                    fresh_item = await get_fresh_item(pk)
                    if fresh_item is None:
                        return
                    results[idx] = await _download_single_item(
                        fresh_item,
                        output_dir=output_dir,
                        file_stem=f"story_{idx:02d}_{pk}",
                        proxy=proxy,
                        cdn_transport=self._cdn_transport,
                    )
                    completed += 1
                    if callback is not None:
                        await callback(completed, total, ProgressUnit.COUNT, *callback_args, **cb_kwargs)

            worker_tasks = [asyncio.create_task(worker(idx, pk)) for idx, pk in enumerate(target_pks)]
            try:
                await asyncio.gather(*worker_tasks)
            except BaseException:
                for t in worker_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*worker_tasks, return_exceptions=True)
                raise

            downloaded = [item for item in results if item is not None]
            if not downloaded:
                raise ContentUnavailableError("Instagram Story 不存在或已过期")
            return DownloadResult(downloaded, output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


async def parse_instagram_story(
    url: str,
    *,
    cookie: CookieInput = None,
    proxy: str | None = None,
    ssr_transport: httpx.AsyncBaseTransport | None = None,
    cdn_transport: httpx.AsyncBaseTransport | None = None,
) -> AnyParseResult:
    """Parse an Instagram Story, User Bucket, Highlight, or /s/ Highlight URL via authenticated SSR HTML."""
    target = parse_instagram_story_target(url)
    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Instagram Story 需要登录", cookie=None)

    reel, _ = await _fetch_story_reel(
        target,
        cookie=cookie_text,
        proxy=proxy,
        transport=ssr_transport,
    )
    items = _select_story_items(reel, target)
    title = _extract_reel_title(reel, target)

    if len(items) == 1:
        single = items[0]
        if single.media_type == 2 and single.video is not None:
            return InstagramStoryVideoParseResult(
                url=target.canonical_url,
                story_pk=single.story_pk,
                title=title,
                content=single.caption,
                thumbnail=single.video.thumbnail,
                width=single.video.width,
                height=single.video.height,
                duration=single.video.duration,
                selected_cookie=cookie_text,
                parser_proxy=proxy,
                ssr_transport=ssr_transport,
                cdn_transport=cdn_transport,
            )
        if single.media_type == 1 and single.photo is not None:
            return InstagramStoryPhotoParseResult(
                url=target.canonical_url,
                story_pk=single.story_pk,
                photo_url=single.photo.url,
                title=title,
                content=single.caption,
                width=single.photo.width,
                height=single.photo.height,
                selected_cookie=cookie_text,
                parser_proxy=proxy,
                ssr_transport=ssr_transport,
                cdn_transport=cdn_transport,
            )
        raise ContentUnavailableError("Instagram Story 不包含可下载的媒体")

    first_caption = next((it.caption for it in items if it.caption), "")
    return InstagramStoryMultimediaParseResult(
        url=target.canonical_url,
        items=items,
        title=title,
        content=first_caption,
        selected_cookie=cookie_text,
        parser_proxy=proxy,
        ssr_transport=ssr_transport,
        cdn_transport=cdn_transport,
    )
