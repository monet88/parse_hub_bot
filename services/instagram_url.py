from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlsplit

from parsehub.errors import InvalidUrlError

INSTAGRAM_STORY_HOSTS: frozenset[str] = frozenset(
    {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
    }
)
CANONICAL_INSTAGRAM_ORIGIN = "https://www.instagram.com"

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_DIGITS_RE = re.compile(r"^\d+$")
_STORY_MEDIA_ID_RE = re.compile(r"^(\d+)(?:_\d+)?$")
_HIGHLIGHT_PAYLOAD_RE = re.compile(r"^highlight:(\d+)$")
_BASE64_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}$")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


@dataclass(frozen=True)
class InstagramStoryTarget:
    kind: Literal["story_item", "user_bucket", "highlight"]
    canonical_url: str
    username: str | None = None
    story_pk: str | None = None
    highlight_id: str | None = None


def _normalize_input_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise InvalidUrlError("Instagram 链接格式无效")
    if _SCHEME_RE.match(raw):
        return raw
    if raw.startswith("//"):
        return f"https:{raw}"
    return f"https://{raw}"


def _extract_story_media_id(query: str) -> str | None:
    if not query:
        return None
    normalized_values: set[str] = set()
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key.lower() != "story_media_id":
            continue
        match = _STORY_MEDIA_ID_RE.fullmatch(value.strip())
        if match is None:
            raise InvalidUrlError("Instagram Highlight story_media_id 参数无效")
        normalized_values.add(match.group(1))
    if len(normalized_values) > 1:
        raise InvalidUrlError("Instagram Highlight story_media_id 参数冲突")
    return next(iter(normalized_values)) if normalized_values else None


def _decode_highlight_share_token(raw_token: str) -> str:
    token = unquote(raw_token).strip()
    if not token or not _BASE64_TOKEN_RE.fullmatch(token) or len(token) % 4 == 1:
        raise InvalidUrlError("Instagram Highlight 短链接格式无效")
    normalized = token.replace("-", "+").replace("_", "/")
    padded = normalized + ("=" * ((-len(normalized)) % 4))
    try:
        raw_bytes = base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidUrlError("Instagram Highlight 短链接解码失败") from exc
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidUrlError("Instagram Highlight 短链接编码无效") from exc
    match = _HIGHLIGHT_PAYLOAD_RE.fullmatch(decoded)
    if match is None:
        raise InvalidUrlError("Instagram /s/ 链接不是有效的 Highlight")
    return match.group(1)


def parse_instagram_story_target(url: str) -> InstagramStoryTarget:
    """Parse and canonicalize a direct Instagram Story, User Bucket, Highlight, or /s/ Highlight URL."""
    normalized = _normalize_input_url(url)
    try:
        parts = urlsplit(normalized)
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError("Instagram 链接格式无效") from exc

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidUrlError("Instagram 链接必须使用 HTTP(S)")
    if (scheme == "https" and port not in (None, 443)) or (scheme == "http" and port not in (None, 80)):
        raise InvalidUrlError("Instagram 链接端口无效")
    if parts.username is not None or parts.password is not None:
        raise InvalidUrlError("Instagram 链接不允许包含凭据")

    host = (parts.hostname or "").lower().rstrip(".")
    if host not in INSTAGRAM_STORY_HOSTS:
        raise InvalidUrlError("非 Instagram Story 域名")

    segments = [seg for seg in parts.path.split("/") if seg]
    if not segments:
        raise InvalidUrlError("非 Instagram Story 链接")

    head = segments[0].lower()

    if head == "s":
        if len(segments) != 2:
            raise InvalidUrlError("Instagram /s/ 链接格式无效")
        highlight_id = _decode_highlight_share_token(segments[1])
        story_media_id = _extract_story_media_id(parts.query)
        canonical = f"{CANONICAL_INSTAGRAM_ORIGIN}/stories/highlights/{highlight_id}"
        if story_media_id is not None:
            canonical = f"{canonical}?story_media_id={story_media_id}"
        return InstagramStoryTarget(
            kind="highlight",
            canonical_url=canonical,
            highlight_id=highlight_id,
            story_pk=story_media_id,
        )

    if head != "stories":
        raise InvalidUrlError("非 Instagram Story 链接")

    if len(segments) == 2:
        username = segments[1].lower()
        if username == "highlights" or not _USERNAME_RE.fullmatch(username):
            raise InvalidUrlError("Instagram Story 用户名无效")
        return InstagramStoryTarget(
            kind="user_bucket",
            canonical_url=f"{CANONICAL_INSTAGRAM_ORIGIN}/stories/{username}",
            username=username,
        )

    if len(segments) == 3:
        second = segments[1].lower()
        third = segments[2]
        if second == "highlights":
            if not _DIGITS_RE.fullmatch(third):
                raise InvalidUrlError("Instagram Highlight ID 无效")
            story_media_id = _extract_story_media_id(parts.query)
            canonical = f"{CANONICAL_INSTAGRAM_ORIGIN}/stories/highlights/{third}"
            if story_media_id is not None:
                canonical = f"{canonical}?story_media_id={story_media_id}"
            return InstagramStoryTarget(
                kind="highlight",
                canonical_url=canonical,
                highlight_id=third,
                story_pk=story_media_id,
            )

        if not _USERNAME_RE.fullmatch(second) or not _DIGITS_RE.fullmatch(third):
            raise InvalidUrlError("Instagram Story 链接格式无效")
        return InstagramStoryTarget(
            kind="story_item",
            canonical_url=f"{CANONICAL_INSTAGRAM_ORIGIN}/stories/{second}/{third}",
            username=second,
            story_pk=third,
        )

    raise InvalidUrlError("Instagram Story 链接格式无效")


def canonicalize_instagram_story_url(url: str) -> str:
    """Return the canonical https://www.instagram.com/... URL for a Story, Highlight, or /s/ Highlight link."""
    return parse_instagram_story_target(url).canonical_url


def is_instagram_story_url(url: str | None) -> bool:
    """Return True iff url is a valid direct Instagram Story, User Bucket, Highlight, or /s/ Highlight URL."""
    if not url:
        return False
    try:
        parse_instagram_story_target(url)
    except InvalidUrlError:
        return False
    return True


def is_instagram_user_bucket_url(url: str | None) -> bool:
    """Return True iff url is a bare mutable /stories/<username> user story bucket URL."""
    if not url:
        return False
    try:
        return parse_instagram_story_target(url).kind == "user_bucket"
    except InvalidUrlError:
        return False
