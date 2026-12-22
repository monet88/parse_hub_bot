from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import httpx
from parsehub import DownloadResult, Platform
from parsehub.errors import (
    ContentUnavailableError,
    DownloadError,
    InvalidUrlError,
    LoginRequiredError,
    ParseError,
    UnsupportedError,
)
from parsehub.types import (
    AnyParseResult,
    ImageFile,
    ImageParseResult,
    ImageRef,
    VideoFile,
    VideoParseResult,
    VideoRef,
)
from parsehub.utils.helpers import SecretCookie
from parsehub.utils.media_info import MediaInfoReader
from pydantic import SecretStr

from log import logger
from services.facebook_url import (
    _CANONICAL_HOSTS,
    _is_login_or_checkpoint_url,
    canonicalize_facebook_url,
    extract_html_facebook_target,
    is_facebook_story_url,
)
from services.facebook_video import CookieInput, _cookie_text, parse_facebook_video
from services.gallery_media import _rmtree_shielded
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
    extract_script_json_payloads,
    fetch_ssr_html,
    iter_json_nodes,
)

logger = logger.bind(name="FacebookStory")

_STORY_CONTAINER_KEYS: tuple[str, ...] = (
    "unified_stories_with_notes",
    "unified_stories",
    "unified_stories_with_seen_state",
    "story_bucket",
)
_UNIFIED_STORY_LIST_KEYS = frozenset(
    {
        "unified_stories_with_notes",
        "unified_stories",
        "unified_stories_with_seen_state",
    }
)
_RELAY_STORY_ID_RE = re.compile(r"^S:_I([^:]+):(.+)$")
_BASE64_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}$")
_CROPPED_THUMB_RE = re.compile(
    r"(?i)(?:^|[_/&-])(?:c\d+\.\d+\.\d+\.\d+|"
    r"[ps](?:50|64|75|80|100|120|130|150|160|200|240|320)x\d+)(?:[_/.&-]|$)"
)
_IMAGE_TIER_BY_KEY: dict[str, int] = {
    "viewer_image": 4,
    "photo_image": 3,
    "full_image": 3,
    "large_image": 3,
    "image": 2,
    "thumbnail": 1,
    "preview_image": 1,
    "blurred_image": 1,
}
_IGNORED_IMAGE_BRANCH_KEYS = frozenset(
    {
        "owner",
        "story_bucket_owner",
        "actors",
        "actor",
        "author",
        "profile_picture",
        "profile_pic",
        "feedback",
        "comments",
        "reactions",
        "story_overlays",
    }
)
_RESHARED_STICKER_TYPENAMES = frozenset(
    {
        "StoryOverlayResharedFbShortsSticker",
        "StoryOverlayResharedReelSticker",
    }
)
_RESHARED_VIDEO_TYPENAMES = frozenset({"Video", "FbShortsVideo", "Reel"})
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "webp"})


@dataclass(frozen=True)
class _ProgressiveCandidate:
    url: str
    width: int
    height: int
    is_hd: bool


@dataclass(frozen=True)
class _VideoMediaPlan:
    dash: DashSelection | None
    progressive: _ProgressiveCandidate | None
    width: int
    height: int
    duration: int
    thumbnail: str | None


@dataclass(frozen=True)
class _PhotoCandidate:
    url: str
    tier: int
    width: int
    height: int


def _int_value(value: Any) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, parsed)


def _decode_base64_id(token: str) -> str | None:
    if not token or not _BASE64_TOKEN_RE.fullmatch(token):
        return None
    padded = token + ("=" * ((-len(token)) % 4))
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            raw = decoder(padded.encode("ascii"))
        except Exception:
            continue
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if decoded and all(32 <= ord(ch) < 127 for ch in decoded):
            return decoded
    return None


def _expand_story_id_forms(raw_id: str, *, bucket: str | None = None) -> set[str]:
    forms: set[str] = set()
    clean = (raw_id or "").strip()
    if not clean:
        return forms
    unquoted = unquote(clean)
    for item in (clean, unquoted):
        if item:
            forms.add(item)

    to_inspect = [unquoted]
    decoded = _decode_base64_id(unquoted)
    if decoded:
        forms.add(decoded)
        to_inspect.append(decoded)

    for candidate in to_inspect:
        relay_match = _RELAY_STORY_ID_RE.match(candidate)
        if relay_match:
            relay_parts = [p.strip() for p in relay_match.group(2).split(":") if p.strip()]
            # Skip short Relay type tags (e.g. "VK" in S:_I<bucket>:VK:<story_id>).
            if relay_parts and relay_parts[0].isalpha() and len(relay_parts[0]) <= 3 and len(relay_parts) > 1:
                story_part = relay_parts[1]
            elif relay_parts:
                story_part = relay_parts[0]
            else:
                story_part = ""
            if story_part and not (story_part.isalpha() and len(story_part) <= 3):
                forms.add(story_part)
            continue
        if ":" in candidate:
            tail = candidate.rsplit(":", 1)[-1].strip()
            if tail and tail != bucket and not (tail.isalpha() and len(tail) <= 3):
                forms.add(tail)
    return forms


def _extract_story_url_parts(canonical_url: str) -> tuple[str, str]:
    segments = [seg for seg in urlsplit(canonical_url).path.split("/") if seg]
    if len(segments) != 3 or segments[0].lower() != "stories":
        raise InvalidUrlError("链接格式无效")
    return segments[1], segments[2]


def _collect_story_nodes(payloads: list[Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    def add_node(node: Any) -> None:
        if isinstance(node, dict) and id(node) not in seen_ids:
            seen_ids.add(id(node))
            candidates.append(node)

    def harvest_container(container: Any) -> None:
        if not isinstance(container, dict):
            return
        edges = container.get("edges")
        if isinstance(edges, list):
            for edge in edges:
                if isinstance(edge, dict):
                    add_node(edge.get("node"))
        nodes = container.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                add_node(node)
        story_card = container.get("story_card")
        if isinstance(story_card, dict):
            add_node(story_card)

    for payload in payloads:
        for node in iter_json_nodes(payload):
            if not isinstance(node, dict):
                continue
            for key in _UNIFIED_STORY_LIST_KEYS:
                if key in node:
                    harvest_container(node[key])
            if "story_bucket" in node:
                bucket_obj = node["story_bucket"]
                for sub in iter_json_nodes(bucket_obj, max_depth=16, max_nodes=20_000):
                    if not isinstance(sub, dict):
                        continue
                    for key in _UNIFIED_STORY_LIST_KEYS:
                        if key in sub:
                            harvest_container(sub[key])
                    if "edges" in sub or "nodes" in sub or "story_card" in sub:
                        harvest_container(sub)
    return candidates


def _node_story_ids(node: dict[str, Any], *, bucket: str) -> set[str]:
    ids: set[str] = set()
    for key in ("id", "story_id", "legacy_story_id", "post_id"):
        val = node.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            ids.update(_expand_story_id_forms(str(val), bucket=bucket))
    feedback = node.get("feedback")
    if isinstance(feedback, dict):
        fb_sid = feedback.get("story_id")
        if isinstance(fb_sid, (str, int)) and not isinstance(fb_sid, bool) and str(fb_sid).strip():
            ids.update(_expand_story_id_forms(str(fb_sid), bucket=bucket))
    return ids


def _find_target_story_node(payloads: list[Any], *, bucket: str, token: str) -> dict[str, Any] | None:
    target_ids = _expand_story_id_forms(token, bucket=bucket)
    if not target_ids:
        return None
    for candidate in _collect_story_nodes(payloads):
        if _node_story_ids(candidate, bucket=bucket) & target_ids:
            return candidate
    return None


def _extract_story_caption(story_node: dict[str, Any]) -> tuple[str, str]:
    title = ""
    content = ""
    owner = story_node.get("owner") or story_node.get("story_bucket_owner")
    if isinstance(owner, dict):
        name = owner.get("name")
        if isinstance(name, str) and name.strip():
            title = name.strip()
    message = story_node.get("message")
    if isinstance(message, dict):
        text = message.get("text")
        if isinstance(text, str) and text.strip():
            content = text.strip()
    elif isinstance(message, str) and message.strip():
        content = message.strip()
    return title, content


def _try_canonical_reel_url(candidate: str) -> str | None:
    if not candidate or not isinstance(candidate, str):
        return None
    text = candidate.strip()
    if not text:
        return None
    try:
        canonical = canonicalize_facebook_url(text)
    except (InvalidUrlError, UnsupportedError):
        return None
    if urlsplit(canonical).path.startswith("/reel/"):
        return canonical
    return None


def _extract_reshared_reel_url(story_node: dict[str, Any]) -> str | None:
    for node in iter_json_nodes(story_node, max_depth=32, max_nodes=20_000):
        if not isinstance(node, dict):
            continue
        typename = str(node.get("__typename") or "")
        is_reshared_sticker = typename in _RESHARED_STICKER_TYPENAMES
        for key in ("url", "target_url", "reshared_url", "permalink_url", "story_overlay_link"):
            val = node.get(key)
            if isinstance(val, str):
                reel = _try_canonical_reel_url(val)
                if reel is not None:
                    return reel
        if is_reshared_sticker:
            sticker_subs = [
                sub for sub in iter_json_nodes(node, max_depth=12, max_nodes=2_000) if isinstance(sub, dict)
            ]
            # Pass 1: explicit Reel URLs anywhere in the sticker subtree.
            for sub in sticker_subs:
                for key in ("url", "target_url", "permalink_url", "reshared_url", "story_overlay_link"):
                    val = sub.get(key)
                    if isinstance(val, str):
                        reel = _try_canonical_reel_url(val)
                        if reel is not None:
                            return reel
            # Pass 2: explicit Reel ID keys, or generic "id" only on video/reel typed sub-objects.
            for sub in sticker_subs:
                id_keys: tuple[str, ...] = (
                    ("reel_id", "video_id", "fb_shorts_id", "id")
                    if str(sub.get("__typename") or "") in _RESHARED_VIDEO_TYPENAMES
                    else ("reel_id", "video_id", "fb_shorts_id")
                )
                for id_key in id_keys:
                    raw_id = sub.get(id_key)
                    if (
                        isinstance(raw_id, (str, int))
                        and not isinstance(raw_id, bool)
                        and _NUMERIC_ID_RE.fullmatch(str(raw_id).strip())
                    ):
                        reel = _try_canonical_reel_url(f"https://www.facebook.com/reel/{str(raw_id).strip()}")
                        if reel is not None:
                            return reel
    return None


def _is_static_or_cropped_image_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    host = (parts.hostname or "").lower().rstrip(".")
    path = parts.path.lower()
    if host.startswith(("static.", "static-")):
        return True
    if "/rsrc.php" in path or "/images/emoji" in path or "safe_image.php" in path or "emoji.php" in path:
        return True
    if path.endswith((".svg", ".ico")):
        return True
    if "thumbnail" in path:
        return True
    if _CROPPED_THUMB_RE.search(path):
        return True
    if parts.query:
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() == "stp" and _CROPPED_THUMB_RE.search(value):
                return True
    return False


def _extract_image_candidate_from_obj(obj: Any, *, tier: int) -> _PhotoCandidate | None:
    if isinstance(obj, str):
        uri = obj.strip()
        width = 0
        height = 0
    elif isinstance(obj, dict):
        raw_uri = obj.get("uri") or obj.get("url")
        if not isinstance(raw_uri, str) or not raw_uri.strip():
            return None
        uri = raw_uri.strip()
        width = _int_value(obj.get("width"))
        height = _int_value(obj.get("height"))
    else:
        return None

    if not is_allowed_cdn_url(uri):
        return None
    if _is_static_or_cropped_image_url(uri):
        return None
    return _PhotoCandidate(url=uri, tier=tier, width=width, height=height)


def _extract_best_photo(story_node: dict[str, Any]) -> _PhotoCandidate | None:
    candidates: list[_PhotoCandidate] = []
    stack: list[tuple[Any, int]] = [(story_node, 0)]
    visited = 0
    while stack and visited < 20_000:
        node, depth = stack.pop()
        visited += 1
        if depth >= 32:
            continue
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _IGNORED_IMAGE_BRANCH_KEYS:
                    continue
                if key in _IMAGE_TIER_BY_KEY:
                    cand = _extract_image_candidate_from_obj(value, tier=_IMAGE_TIER_BY_KEY[key])
                    if cand is not None:
                        candidates.append(cand)
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            for item in reversed(node):
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))

    if not candidates:
        return None
    return max(candidates, key=lambda c: (c.tier, c.width * c.height, max(c.width, c.height)))


def _best_dash_key(selection: DashSelection) -> tuple[int, int, int, int, int]:
    v = selection.video
    is_compat_audio = 1 if (selection.audio is None or selection.audio.is_aac) else 0
    return (1 if v.is_8bit_h264 else 0, is_compat_audio, v.width * v.height, max(v.width, v.height), v.bandwidth)


def _extract_video_plan(story_node: dict[str, Any]) -> _VideoMediaPlan | None:
    progressives: list[_ProgressiveCandidate] = []
    dash_selections: list[DashSelection] = []
    node_width = 0
    node_height = 0
    duration_s = 0

    def add_progressive(url: Any, *, width: int = 0, height: int = 0, is_hd: bool = False) -> None:
        if isinstance(url, str) and is_allowed_cdn_url(url.strip()):
            progressives.append(_ProgressiveCandidate(url=url.strip(), width=width, height=height, is_hd=is_hd))

    def add_dash_xml(xml: Any) -> None:
        if not isinstance(xml, str) or not xml.strip():
            return
        try:
            dash_selections.append(parse_dash_mpd(xml))
        except ParseError:
            return

    for node in iter_json_nodes(story_node, max_depth=32, max_nodes=25_000):
        if not isinstance(node, dict):
            continue

        w = _int_value(node.get("original_width") or node.get("width"))
        h = _int_value(node.get("original_height") or node.get("height"))
        if w * h > node_width * node_height:
            node_width, node_height = w, h

        if (dur_ms := _int_value(node.get("playable_duration_in_ms"))) > 0:
            duration_s = max(duration_s, max(1, round(dur_ms / 1000)))
        elif (dur_sec := _int_value(node.get("length_in_second"))) > 0:
            duration_s = max(duration_s, dur_sec)
        elif (dur_raw := _int_value(node.get("duration"))) > 0:
            duration_s = max(duration_s, dur_raw)

        legacy = node.get("videoDeliveryLegacyFields")
        if isinstance(legacy, dict):
            lw = _int_value(legacy.get("width"))
            lh = _int_value(legacy.get("height"))
            add_progressive(legacy.get("browser_native_hd_url"), width=lw, height=lh, is_hd=True)
            add_progressive(legacy.get("browser_native_sd_url"), width=0, height=0, is_hd=False)
            add_dash_xml(legacy.get("dash_manifest_xml_string") or legacy.get("dash_manifest"))

        frag = node.get("videoDeliveryResponseFragment")
        if isinstance(frag, dict):
            containers: list[dict[str, Any]] = [frag]
            nested = frag.get("videoDeliveryResponseResult")
            if isinstance(nested, dict):
                containers.append(nested)
            for container in containers:
                prog_list = container.get("progressive_urls")
                if isinstance(prog_list, list):
                    for item in prog_list:
                        if not isinstance(item, dict):
                            continue
                        raw_meta = item.get("metadata")
                        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                        quality = str(meta.get("quality") or item.get("quality") or "").upper()
                        pw = _int_value(item.get("width") or meta.get("width"))
                        ph = _int_value(item.get("height") or meta.get("height"))
                        add_progressive(
                            item.get("progressive_url") or item.get("url"),
                            width=pw,
                            height=ph,
                            is_hd=(quality == "HD"),
                        )
                manifests = container.get("dash_manifests")
                if isinstance(manifests, list):
                    for item in manifests:
                        if isinstance(item, str):
                            add_dash_xml(item)
                        elif isinstance(item, dict):
                            add_dash_xml(
                                item.get("manifest_xml")
                                or item.get("dash_manifest_xml_string")
                                or item.get("xml")
                            )

        if "playable_url_quality_hd" in node:
            add_progressive(node.get("playable_url_quality_hd"), is_hd=True)
        if "playable_url" in node:
            add_progressive(node.get("playable_url"), is_hd=False)
        if "dash_manifest" in node:
            add_dash_xml(node.get("dash_manifest"))
        if "dash_manifest_xml_string" in node:
            add_dash_xml(node.get("dash_manifest_xml_string"))

    if not progressives and not dash_selections:
        return None

    best_prog = (
        max(progressives, key=lambda p: (1 if p.is_hd else 0, p.width * p.height, max(p.width, p.height)))
        if progressives
        else None
    )
    best_dash = max(dash_selections, key=_best_dash_key) if dash_selections else None

    use_dash = False
    if best_dash is not None:
        if best_prog is None:
            use_dash = True
        elif best_dash.video.is_8bit_h264 and best_dash.audio is not None and best_dash.audio.is_aac:
            dash_area = best_dash.video.width * best_dash.video.height
            prog_area = best_prog.width * best_prog.height
            if not best_prog.is_hd:
                use_dash = dash_area > prog_area or dash_area > 0
            elif prog_area > 0:
                use_dash = dash_area > prog_area
            else:
                use_dash = max(best_dash.video.width, best_dash.video.height) > 1280

    chosen_dash = best_dash if use_dash else None
    chosen_prog = None if use_dash else best_prog
    if chosen_dash is not None:
        final_w = chosen_dash.video.width or node_width
        final_h = chosen_dash.video.height or node_height
    elif chosen_prog is not None:
        final_w = chosen_prog.width or node_width
        final_h = chosen_prog.height or node_height
    else:
        return None

    thumb = _extract_best_photo(story_node)
    return _VideoMediaPlan(
        dash=chosen_dash,
        progressive=chosen_prog,
        width=final_w,
        height=final_h,
        duration=duration_s,
        thumbnail=thumb.url if thumb else None,
    )


async def _fetch_story_node(
    canonical_url: str,
    *,
    cookie: str,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    bucket, token = _extract_story_url_parts(canonical_url)
    ssr = await fetch_ssr_html(
        f"{canonical_url}?view_single=1",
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
            cookie=SecretCookie(cookie) if ssr.cookie_sent else None,
        )
    html_target = extract_html_facebook_target(ssr.html)
    if html_target and _is_login_or_checkpoint_url(urljoin(ssr.url, html_target)):
        raise LoginRequiredError(
            "Facebook 需要登录",
            cookie=SecretCookie(cookie) if ssr.cookie_sent else None,
        )

    payloads = extract_script_json_payloads(ssr.html, required_keys=_STORY_CONTAINER_KEYS)
    story_node = _find_target_story_node(payloads, bucket=bucket, token=token)
    if story_node is None:
        if ssr.cookie_sent and is_logged_out_facebook_html(ssr.html):
            raise LoginRequiredError("Facebook 需要登录", cookie=SecretCookie(cookie))
        raise ContentUnavailableError("Facebook Story 不存在或已过期")
    return story_node


_FB_ZERO_USER_ID_RE = re.compile(r'"(?:USER_ID|ACCOUNT_ID)"\s*:\s*"0"')
_FB_LOGGED_OUT_RE = re.compile(r'"is_logged_in"\s*:\s*false\b', re.IGNORECASE)
_FB_NONZERO_USER_ID_RE = re.compile(r'"(?:USER_ID|ACCOUNT_ID)"\s*:\s*"[1-9]\d*"')


def is_logged_out_facebook_html(html: str) -> bool:
    """Return True when Facebook SSR HTML carries explicit logged-out viewer markers."""
    return bool(html) and bool(_FB_LOGGED_OUT_RE.search(html) or _FB_ZERO_USER_ID_RE.search(html))


def _is_root_path_url(url: str) -> bool:
    return (urlsplit(url).path or "/") in ("", "/")


def has_authenticated_facebook_viewer(html: str) -> bool:
    """Positively verify authenticated Facebook viewer markers in SSR HTML/JSON."""
    if not html:
        return False
    if _FB_LOGGED_OUT_RE.search(html) or _FB_ZERO_USER_ID_RE.search(html):
        return False
    return bool(_FB_NONZERO_USER_ID_RE.search(html))


async def probe_facebook_session(
    cookie: CookieInput,
    *,
    url: str = "https://www.facebook.com/settings",
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Metadata-only authenticated session probe for zero-config Facebook Cookie Sync."""
    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Facebook 需要登录", cookie=None)

    treat_root_as_login = not _is_root_path_url(url)

    def _is_login_redirect(next_url: str) -> bool:
        return _is_login_or_checkpoint_url(next_url) or (treat_root_as_login and _is_root_path_url(next_url))

    ssr = await fetch_ssr_html(
        url,
        allowlist=HostAllowlist(exact_hosts=_CANONICAL_HOSTS),
        cookie=cookie_text,
        cookie_domain=".facebook.com",
        proxy=proxy,
        max_bytes=MAX_SSR_HTML_BYTES,
        is_login_url=_is_login_redirect,
        transport=transport,
    )
    if _is_login_redirect(ssr.url):
        raise LoginRequiredError(
            "Facebook 需要登录",
            cookie=SecretCookie(cookie_text) if ssr.cookie_sent else None,
        )
    html_target = extract_html_facebook_target(ssr.html)
    if html_target and _is_login_redirect(urljoin(ssr.url, html_target)):
        raise LoginRequiredError(
            "Facebook 需要登录",
            cookie=SecretCookie(cookie_text) if ssr.cookie_sent else None,
        )
    return has_authenticated_facebook_viewer(ssr.html)


def _photo_extension(url: str) -> str:
    path = urlsplit(url).path
    suffix = Path(path).suffix.lower().lstrip(".")
    if suffix in _IMAGE_EXTS:
        return "jpg" if suffix == "jpeg" else suffix
    return "jpg"


class FacebookStoryVideoParseResult(VideoParseResult):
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
        self.platform = Platform.FACEBOOK
        self.raw_url = url
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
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
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        if not cookie_value:
            raise LoginRequiredError("Facebook Story 需要登录", cookie=None)

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            story_node = await _fetch_story_node(
                self.raw_url,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            plan = _extract_video_plan(story_node)
            if plan is None:
                raise ContentUnavailableError("Facebook Story 视频已不可用")

            dest = output_dir / "story_video.mp4"
            if plan.dash is not None:
                await download_and_mux_dash(
                    plan.dash,
                    dest,
                    proxy=proxy,
                    transport=self._cdn_transport,
                )
            elif plan.progressive is not None:
                await download_cdn_file(
                    plan.progressive.url,
                    dest,
                    proxy=proxy,
                    transport=self._cdn_transport,
                )
            else:
                raise DownloadError("未找到可用的 Facebook Story 视频流")

            width = plan.width
            height = plan.height
            duration = plan.duration
            try:
                info = await asyncio.to_thread(MediaInfoReader.read, dest)
            except Exception:
                info = None
            if info is not None:
                width = info.width or width
                height = info.height or height
                duration = info.duration or duration

            return DownloadResult(VideoFile(path=dest, width=width, height=height, duration=duration), output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


class FacebookStoryPhotoParseResult(ImageParseResult):
    def __init__(
        self,
        *,
        url: str,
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
        self.platform = Platform.FACEBOOK
        self.raw_url = url
        self._parser_proxy = parser_proxy
        self._ssr_transport = ssr_transport
        self._cdn_transport = cdn_transport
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
        callback_args: tuple[Any, ...] = (),
        callback_kwargs: dict[str, Any] | None = None,
        proxy: str | None = None,
        headers: dict[str, Any] | None = None,
        connections: int = 4,
        concurrency: int = 4,
    ) -> DownloadResult:
        cookie_value = self.selected_cookie.get_secret_value() if self.selected_cookie else None
        if not cookie_value:
            raise LoginRequiredError("Facebook Story 需要登录", cookie=None)

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            ssr_proxy = self._parser_proxy if self._parser_proxy is not None else proxy
            story_node = await _fetch_story_node(
                self.raw_url,
                cookie=cookie_value,
                proxy=ssr_proxy,
                transport=self._ssr_transport,
            )
            photo = _extract_best_photo(story_node)
            if photo is None:
                raise ContentUnavailableError("Facebook Story 图片已不可用")

            ext = _photo_extension(photo.url)
            dest = output_dir / f"story_photo.{ext}"
            await download_cdn_file(
                photo.url,
                dest,
                proxy=proxy,
                transport=self._cdn_transport,
            )
            return DownloadResult([ImageFile(path=dest, width=photo.width, height=photo.height)], output_dir)
        except BaseException:
            await _rmtree_shielded(output_dir)
            raise


async def parse_facebook_story(
    url: str,
    *,
    cookie: CookieInput = None,
    proxy: str | None = None,
    ssr_transport: httpx.AsyncBaseTransport | None = None,
    cdn_transport: httpx.AsyncBaseTransport | None = None,
) -> AnyParseResult:
    """Parse a canonical Facebook Story permalink via authenticated SSR HTML extraction."""
    canonical = canonicalize_facebook_url(url)
    if not is_facebook_story_url(canonical):
        raise InvalidUrlError("链接格式无效")

    cookie_text = _cookie_text(cookie)
    if not cookie_text:
        raise LoginRequiredError("Facebook Story 需要登录", cookie=None)

    story_node = await _fetch_story_node(
        canonical,
        cookie=cookie_text,
        proxy=proxy,
        transport=ssr_transport,
    )
    title, content = _extract_story_caption(story_node)

    reshared_reel = _extract_reshared_reel_url(story_node)
    if reshared_reel is not None:
        try:
            reel_result = await parse_facebook_video(reshared_reel, cookie=cookie_text, proxy=proxy)
            reel_result.platform = Platform.FACEBOOK
            if not getattr(reel_result, "download_url", None):
                reel_result.download_url = reshared_reel
            reel_result.raw_url = canonical
            reel_result.selected_cookie = SecretStr(cookie_text)
            return reel_result
        except LoginRequiredError:
            raise
        except (ContentUnavailableError, UnsupportedError):
            bg_photo = _extract_best_photo(story_node)
            if bg_photo is not None:
                return FacebookStoryPhotoParseResult(
                    url=canonical,
                    photo_url=bg_photo.url,
                    title=title,
                    content=content,
                    width=bg_photo.width,
                    height=bg_photo.height,
                    selected_cookie=cookie_text,
                    parser_proxy=proxy,
                    ssr_transport=ssr_transport,
                    cdn_transport=cdn_transport,
                )
            raise

    video_plan = _extract_video_plan(story_node)
    if video_plan is not None:
        return FacebookStoryVideoParseResult(
            url=canonical,
            title=title,
            content=content,
            thumbnail=video_plan.thumbnail,
            width=video_plan.width,
            height=video_plan.height,
            duration=video_plan.duration,
            selected_cookie=cookie_text,
            parser_proxy=proxy,
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )

    photo = _extract_best_photo(story_node)
    if photo is not None:
        return FacebookStoryPhotoParseResult(
            url=canonical,
            photo_url=photo.url,
            title=title,
            content=content,
            width=photo.width,
            height=photo.height,
            selected_cookie=cookie_text,
            parser_proxy=proxy,
            ssr_transport=ssr_transport,
            cdn_transport=cdn_transport,
        )

    raise ContentUnavailableError("Facebook Story 不包含可下载的媒体")
