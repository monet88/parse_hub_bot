from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx
from parsehub import DownloadResult, Platform
from parsehub.errors import (
    ContentUnavailableError,
    LoginRequiredError,
    UnsupportedError,
)
from parsehub.types import (
    AnyMediaRef,
    AnyParseResult,
    ImageFile,
    ImageParseResult,
    ImageRef,
    MultimediaParseResult,
)
from parsehub.utils.helpers import SecretCookie
from parsehub.utils.media_info import MediaInfoReader
from pydantic import SecretStr

from services.facebook_story import (
    _IMAGE_TIER_BY_KEY,
    _extract_image_candidate_from_obj,
    _photo_extension,
    _PhotoCandidate,
    is_logged_out_facebook_html,
)
from services.facebook_url import (
    _CANONICAL_HOSTS,
    _is_login_or_checkpoint_url,
    canonicalize_facebook_url,
    extract_html_facebook_target,
    is_facebook_story_url,
)
from services.facebook_video import CookieInput, _cookie_text
from services.gallery_media import _rmtree_shielded
from services.story_media import download_cdn_file
from services.story_ssr import (
    MAX_SSR_HTML_BYTES,
    HostAllowlist,
    extract_script_json_payloads,
    fetch_ssr_html,
    iter_json_nodes,
)

_POST_CONTAINER_KEYS: tuple[str, ...] = (
    "attachments",
    "all_subattachments",
    "permalink_url",
)
_POST_ID_BOUNDARY_TEMPLATE = r"(?<![A-Za-z0-9]){token}(?![A-Za-z0-9])"


@dataclass(frozen=True)
class _ExtractedPostPhoto:
    media_id: str | None
    photo: _PhotoCandidate


class FacebookVideoOnlyPostError(UnsupportedError):
    """Facebook feed post carries video only; the video adapter must handle it."""

    def __init__(self, message: str = "Facebook 帖子仅包含视频", *, video_url: str | None = None) -> None:
        super().__init__(message)
        self.video_url = video_url


def _to_secret(cookie: str | SecretStr | None) -> SecretStr | None:
    if cookie is None:
        return None
    if isinstance(cookie, SecretStr):
        return cookie if cookie.get_secret_value() else None
    return SecretStr(cookie) if cookie else None


def is_facebook_post_url(url: str | None) -> bool:
    """Return True if url is a canonical or parseable Facebook feed post URL."""
    if not url:
        return False
    try:
        canonical = canonicalize_facebook_url(url)
    except Exception:
        return False
    parts = urlsplit(canonical)
    path = parts.path.lower()
    if path in ("/story.php", "/permalink.php"):
        return True
    segments = [seg for seg in path.split("/") if seg]
    if len(segments) == 3 and segments[1] == "posts":
        return True
    return len(segments) == 4 and segments[0] == "groups" and segments[2] in ("posts", "permalink")


def _extract_post_ids(canonical_url: str) -> set[str]:
    parts = urlsplit(canonical_url)
    path = parts.path
    if path.lower() in ("/story.php", "/permalink.php"):
        params = dict(parse_qsl(parts.query, keep_blank_values=False))
        story_fbid = params.get("story_fbid")
        return {story_fbid} if story_fbid else set()
    segments = [seg for seg in path.split("/") if seg]
    if segments:
        return {segments[-1]}
    return set()


def _text_matches_post_id(text: str, id_patterns: list[re.Pattern[str]]) -> bool:
    if not text:
        return False
    return any(pattern.search(text) for pattern in id_patterns)


def _story_matches_post(node: dict[str, Any], target_ids: set[str], id_patterns: list[re.Pattern[str]]) -> bool:
    if node.get("__typename") != "Story":
        return False
    attachments = node.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        return False
    post_id = node.get("post_id")
    if isinstance(post_id, (str, int)) and not isinstance(post_id, bool) and str(post_id) in target_ids:
        return True
    for key in ("permalink_url", "url", "wwwURL"):
        raw = node.get(key)
        if isinstance(raw, str) and _text_matches_post_id(raw, id_patterns):
            return True
    for att in attachments:
        if not isinstance(att, dict):
            continue
        style_att = (att.get("styles") or {}).get("attachment") if isinstance(att.get("styles"), dict) else None
        if isinstance(style_att, dict):
            raw_url = style_att.get("url")
            if isinstance(raw_url, str) and _text_matches_post_id(raw_url, id_patterns):
                return True
    return False


def _iter_subattachment_media(attachment: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield photo media from every layout-specific subattachment container."""
    for key, container in attachment.items():
        if not key.endswith("_subattachments") or not isinstance(container, dict):
            continue
        nodes = container.get("nodes")
        if not isinstance(nodes, list):
            continue
        for item in nodes:
            if isinstance(item, dict) and isinstance(item.get("media"), dict):
                yield item["media"]


def _media_photo_score(node: dict[str, Any]) -> int:
    score = 0
    for att in node.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        style_att = (att.get("styles") or {}).get("attachment") if isinstance(att.get("styles"), dict) else None
        if isinstance(style_att, dict):
            score += sum(1 for _ in _iter_subattachment_media(style_att))
            if isinstance(style_att.get("media"), dict):
                score += 1
        if isinstance(att.get("media"), dict):
            score += 1
    if isinstance(node.get("permalink_url"), str) and node["permalink_url"]:
        score += 1
    return score


def _find_target_post_node(payloads: list[Any], *, canonical_url: str) -> dict[str, Any] | None:
    target_ids = _extract_post_ids(canonical_url)
    if not target_ids:
        return None
    id_patterns = [
        re.compile(_POST_ID_BOUNDARY_TEMPLATE.format(token=re.escape(token))) for token in sorted(target_ids)
    ]
    matched: list[dict[str, Any]] = []
    for payload in payloads:
        for node in iter_json_nodes(payload):
            if isinstance(node, dict) and _story_matches_post(node, target_ids, id_patterns):
                matched.append(node)
    if not matched:
        return None
    return max(matched, key=_media_photo_score)


def _is_video_media(media: dict[str, Any]) -> bool:
    typename = str(media.get("__typename") or "")
    if typename == "Video" or media.get("is_playable") is True:
        return True
    return bool(media.get("playable_url") or media.get("playable_url_quality_hd") or media.get("video_versions"))


def _canonical_direct_video_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    try:
        canonical = canonicalize_facebook_url(raw_url)
    except Exception:
        return None
    if is_facebook_post_url(canonical) or is_facebook_story_url(canonical):
        return None
    return canonical


def _best_media_photo(media: dict[str, Any]) -> _PhotoCandidate | None:
    candidates: list[_PhotoCandidate] = []
    for key, tier in _IMAGE_TIER_BY_KEY.items():
        if key in media:
            cand = _extract_image_candidate_from_obj(media[key], tier=tier)
            if cand is not None:
                candidates.append(cand)
    if not candidates:
        return None
    return max(candidates, key=lambda c: (c.tier, c.width * c.height, max(c.width, c.height)))


def _extract_post_photos(story_node: dict[str, Any]) -> list[_ExtractedPostPhoto]:
    results: list[_ExtractedPostPhoto] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    video_ids: set[str] = set()
    video_urls: list[str] = []
    anonymous_videos = 0

    def _add_media(media: Any, container: dict[str, Any] | None = None) -> None:
        nonlocal anonymous_videos
        if not isinstance(media, dict):
            return
        if _is_video_media(media):
            raw_vid = media.get("id") or media.get("video_id")
            if isinstance(raw_vid, (str, int)) and not isinstance(raw_vid, bool) and str(raw_vid):
                video_ids.add(str(raw_vid))
            else:
                anonymous_videos += 1
            for obj in (media, container, story_node):
                if not isinstance(obj, dict):
                    continue
                for key in ("permalink_url", "url", "wwwURL"):
                    if direct := _canonical_direct_video_url(obj.get(key)):
                        if direct not in video_urls:
                            video_urls.append(direct)
            return
        if media.get("__typename") not in (None, "Photo"):
            return
        photo = _best_media_photo(media)
        if photo is None:
            return
        raw_id = media.get("id")
        if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) and str(raw_id):
            media_id: str | None = str(raw_id)
        else:
            media_id = None
        if media_id is not None:
            if media_id in seen_ids:
                return
            seen_ids.add(media_id)
        if photo.url in seen_urls:
            return
        seen_urls.add(photo.url)
        results.append(_ExtractedPostPhoto(media_id=media_id, photo=photo))

    for att in story_node.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        style_att = (att.get("styles") or {}).get("attachment") if isinstance(att.get("styles"), dict) else None
        if isinstance(style_att, dict):
            # shortcut: SSR embeds only the first 5 photos across the album layout
            # containers (all_subattachments / *_sublayout* / two..five_photos_subattachments);
            # paginate via /photo/?fbid=...&set=<mediaset_token> if >5-photo albums are needed.
            for media in _iter_subattachment_media(style_att):
                _add_media(media, style_att)
            if isinstance(style_att.get("media"), dict):
                _add_media(style_att["media"], style_att)
        if isinstance(att.get("media"), dict):
            _add_media(att["media"], style_att if isinstance(style_att, dict) else att)

    if video_ids or anonymous_videos:
        if results:
            raise UnsupportedError("Facebook 混合图文/视频帖子暂不支持")
        video_url: str | None = None
        if len(video_ids) == 1 and anonymous_videos == 0:
            vid = next(iter(video_ids))
            video_url = (
                video_urls[0]
                if video_urls
                else (f"https://www.facebook.com/watch/?v={vid}" if vid.isdigit() else None)
            )
        elif not video_ids and len(video_urls) == 1:
            video_url = video_urls[0]
        raise FacebookVideoOnlyPostError("Facebook 帖子仅包含视频", video_url=video_url)
    if not results:
        raise ContentUnavailableError("Facebook 帖子不包含可下载的图片")
    return results


def _extract_post_caption(story_node: dict[str, Any]) -> str:
    msg = story_node.get("message")
    if isinstance(msg, dict):
        text = msg.get("text")
        if isinstance(text, str):
            return text.strip()
    return ""


async def _fetch_post_photos(
    canonical_url: str,
    *,
    cookie: str | None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, list[_ExtractedPostPhoto]]:
    ssr = await fetch_ssr_html(
        canonical_url,
        allowlist=HostAllowlist(exact_hosts=_CANONICAL_HOSTS),
        cookie=cookie,
        cookie_domain=".facebook.com",
        proxy=proxy,
        max_bytes=MAX_SSR_HTML_BYTES,
        is_login_url=_is_login_or_checkpoint_url,
        transport=transport,
    )
    if _is_login_or_checkpoint_url(ssr.url):
        raise LoginRequiredError(
            "Facebook 需要登录",
            cookie=SecretCookie(cookie) if (cookie and ssr.cookie_sent) else None,
        )
    html_target = extract_html_facebook_target(ssr.html)
    if html_target and _is_login_or_checkpoint_url(urljoin(ssr.url, html_target)):
        raise LoginRequiredError(
            "Facebook 需要登录",
            cookie=SecretCookie(cookie) if (cookie and ssr.cookie_sent) else None,
        )
    if direct_video := _canonical_direct_video_url(ssr.url):
        raise FacebookVideoOnlyPostError("Facebook 帖子仅包含视频", video_url=direct_video)
    if html_target and (direct_video := _canonical_direct_video_url(urljoin(ssr.url, html_target))):
        raise FacebookVideoOnlyPostError("Facebook 帖子仅包含视频", video_url=direct_video)

    payloads = extract_script_json_payloads(ssr.html, required_keys=_POST_CONTAINER_KEYS)
    story_node = _find_target_post_node(payloads, canonical_url=canonical_url)
    if story_node is None:
        if cookie and ssr.cookie_sent and is_logged_out_facebook_html(ssr.html):
            raise LoginRequiredError("Facebook 需要登录", cookie=SecretCookie(cookie))
        raise ContentUnavailableError("Facebook 帖子不存在或不可访问")
    return _extract_post_caption(story_node), _extract_post_photos(story_node)


async def _download_photo_file(
    url: str,
    dest: Path,
    *,
    fallback_width: int,
    fallback_height: int,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ImageFile:
    await download_cdn_file(url, dest, proxy=proxy, transport=transport)
    width = fallback_width
    height = fallback_height
    try:
        info = await asyncio.to_thread(MediaInfoReader.read, dest)
    except Exception:
        info = None
    if info is not None:
        width = info.width or width
        height = info.height or height
    return ImageFile(path=dest, width=width, height=height)


class FacebookPhotoPostPhotoParseResult(ImageParseResult):
    def __init__(
        self,
        *,
        url: str,
        item: _ExtractedPostPhoto,
        content: str = "",
        selected_cookie: str | SecretStr | None = None,
        parser_proxy: str | None = None,
        ssr_transport: httpx.AsyncBaseTransport | None = None,
        cdn_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        ext = _photo_extension(item.photo.url)
        ref = ImageRef(url=item.photo.url, ext=ext, width=item.photo.width, height=item.photo.height)
        super().__init__(title="", photo=[ref], content=content)
        self.platform = Platform.FACEBOOK
        self.raw_url = url
        self.selected_cookie: SecretStr | None = _to_secret(selected_cookie)
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
        self._media_id = item.media_id
        self._fallback_photo = item.photo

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
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            _caption, items = await _fetch_post_photos(
                self.raw_url,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            chosen = items[0]
            if self._media_id is not None:
                for candidate in items:
                    if candidate.media_id == self._media_id:
                        chosen = candidate
                        break
            ext = _photo_extension(chosen.photo.url)
            dest = output_dir / f"post_photo.{ext}"
            img = await _download_photo_file(
                chosen.photo.url,
                dest,
                fallback_width=chosen.photo.width or self._fallback_photo.width,
                fallback_height=chosen.photo.height or self._fallback_photo.height,
                proxy=proxy,
                transport=self._cdn_transport,
            )
            return DownloadResult([img], output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


class FacebookPhotoPostMultimediaParseResult(MultimediaParseResult):
    def __init__(
        self,
        *,
        url: str,
        items: list[_ExtractedPostPhoto],
        content: str = "",
        selected_cookie: str | SecretStr | None = None,
        parser_proxy: str | None = None,
        ssr_transport: httpx.AsyncBaseTransport | None = None,
        cdn_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        refs: list[AnyMediaRef] = [
            ImageRef(
                url=item.photo.url,
                ext=_photo_extension(item.photo.url),
                width=item.photo.width,
                height=item.photo.height,
            )
            for item in items
        ]
        super().__init__(title="", media=refs, content=content)
        self.platform = Platform.FACEBOOK
        self.raw_url = url
        self.selected_cookie: SecretStr | None = _to_secret(selected_cookie)
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
        self._items = items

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
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            _caption, fresh_items = await _fetch_post_photos(
                self.raw_url,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            files: list[ImageFile] = []
            for idx, item in enumerate(fresh_items):
                ext = _photo_extension(item.photo.url)
                dest = output_dir / f"post_{idx:02d}.{ext}"
                files.append(
                    await _download_photo_file(
                        item.photo.url,
                        dest,
                        fallback_width=item.photo.width,
                        fallback_height=item.photo.height,
                        proxy=proxy,
                        transport=self._cdn_transport,
                    )
                )
            return DownloadResult(files, output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


async def parse_facebook_photo_post(
    url: str,
    *,
    cookie: CookieInput = None,
    proxy: str | None = None,
    ssr_transport: httpx.AsyncBaseTransport | None = None,
    cdn_transport: httpx.AsyncBaseTransport | None = None,
) -> AnyParseResult:
    """Parse a Facebook photo-only feed post (single photo or multi-photo album) via SSR HTML."""
    canonical = canonicalize_facebook_url(url)
    if not is_facebook_post_url(canonical):
        raise UnsupportedError("Facebook 链接不是帖子页面")
    cookie_text = _cookie_text(cookie) or None
    caption, items = await _fetch_post_photos(
        canonical,
        cookie=cookie_text,
        proxy=proxy,
        transport=ssr_transport,
    )
    if len(items) == 1:
        return FacebookPhotoPostPhotoParseResult(
            url=canonical,
            item=items[0],
            content=caption,
            selected_cookie=cookie_text,
            parser_proxy=proxy,
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )
    return FacebookPhotoPostMultimediaParseResult(
        url=canonical,
        items=items,
        content=caption,
        selected_cookie=cookie_text,
        parser_proxy=proxy,
        ssr_transport=ssr_transport,
        cdn_transport=cdn_transport,
    )
