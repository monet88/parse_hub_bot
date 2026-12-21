import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import httpx
from parsehub.errors import InvalidUrlError, ParseError, UnsupportedError
from parsehub.utils.helpers import UA, SecretCookie

FACEBOOK_ORIGIN = "https://www.facebook.com"
MAX_RESOLVE_HOPS = 5

_IDENTITY_PARAMS = frozenset({"v", "fbid", "set", "story_fbid", "id"})
_FB_ID_RE = re.compile(r"(?:pfbid[A-Za-z0-9]+|\d+)")
_REEL_ID_RE = re.compile(r"\d+")
_GROUP_SUBPATH_RE = re.compile(r"[\da-f]+")
_CANONICAL_HOSTS = frozenset(
    {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com", "mbasic.facebook.com"}
)

_RESOLVER_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def _invalid() -> InvalidUrlError:
    return InvalidUrlError("链接格式无效")


def _unsupported() -> UnsupportedError:
    return UnsupportedError("链接不支持")


def _with_scheme(url: str) -> str:
    url = url.strip()
    return url if "://" in url else f"https://{url}"


def _host_is_facebook(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == "facebook.com" or host.endswith(".facebook.com") or host in ("fb.watch", "fb.me")


def is_facebook_url(url: str | None) -> bool:
    """Static, network-free check whether the URL points at a Facebook-owned host."""
    if not url:
        return False
    text = url.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parts = urlsplit(_with_scheme(text))
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and _host_is_facebook(host)


def is_short_share_url(url: str) -> bool:
    try:
        parts = urlsplit(_with_scheme(url))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host in ("fb.watch", "fb.me"):
        return _normalize_path(parts.path) != "/"
    return _host_is_facebook(host) and _normalize_path(parts.path).lower().startswith("/share/")


def _normalize_path(path: str) -> str:
    normalized = re.sub(r"/+", "/", path or "/")
    if normalized != "/":
        normalized = normalized.rstrip("/") or "/"
    return normalized


def _is_static_photo_or_profile(lower_path: str) -> bool:
    if lower_path in (
        "/photo.php",
        "/photo",
        "/photos",
        "/profile.php",
        "/profile",
        "/people",
        "/people.php",
        "/album",
        "/albums",
    ):
        return True
    return (
        lower_path.startswith(("/photo/", "/photos/", "/profile/", "/people/", "/album/", "/albums/"))
        or "/photos/" in lower_path
        or "/photo.php" in lower_path
    )


def _watch_url(watch_id: str, params: list[tuple[str, str]]) -> str:
    if not _FB_ID_RE.fullmatch(watch_id):
        raise _invalid()
    extras = [(key, value) for key, value in params if key not in ("v", "story_fbid")]
    query = urlencode(sorted([("v", watch_id), *extras]))
    return f"{FACEBOOK_ORIGIN}/watch/?{query}"


def canonicalize_facebook_url(url: str) -> str:
    """Return the deterministic canonical URL for a Facebook video identity."""
    try:
        parts = urlsplit(_with_scheme(url))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError as e:
        raise _invalid() from e

    if parts.scheme.lower() not in ("http", "https") or not _host_is_facebook(host):
        raise _invalid()
    if host in ("fb.watch", "fb.me") or host not in _CANONICAL_HOSTS:
        raise _invalid()

    path = _normalize_path(parts.path)
    lower_path = path.lower()
    if lower_path in ("/", "/login", "/login.php") or lower_path.startswith("/checkpoint"):
        raise _invalid()
    if lower_path.startswith("/share/"):
        raise _invalid()
    if _is_static_photo_or_profile(lower_path):
        raise _unsupported()

    segments = [segment for segment in path.split("/") if segment]
    params = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=False)
        if key in _IDENTITY_PARAMS and value
    )

    if lower_path == "/watch" or lower_path.startswith("/watch/"):
        rest = segments[1:]
        if len(rest) == 1 and rest[0].lower() != "live":
            return _watch_url(rest[0], params)
        if len(rest) <= 1:
            watch_id = next((value for key, value in params if key == "v"), None)
            if watch_id is not None:
                return _watch_url(watch_id, params)
        raise _invalid()

    if segments and segments[0].lower() == "videos":
        if len(segments) == 2:
            return _watch_url(segments[1], params)
        raise _invalid()

    if lower_path in ("/video.php", "/video/video.php", "/video/embed"):
        watch_id = next((value for key, value in params if key == "v"), None)
        if watch_id is None:
            raise _invalid()
        return _watch_url(watch_id, params)

    if segments and segments[0].lower() == "reel":
        if len(segments) == 2 and _REEL_ID_RE.fullmatch(segments[1]):
            query = f"?{urlencode(params)}" if params else ""
            return f"{FACEBOOK_ORIGIN}/reel/{segments[1]}{query}"
        raise _invalid()

    if lower_path in ("/story.php", "/permalink.php"):
        story_fbid = next((value for key, value in params if key == "story_fbid"), None)
        owner_id = next((value for key, value in params if key == "id"), None)
        if (
            story_fbid is None
            or owner_id is None
            or not _FB_ID_RE.fullmatch(story_fbid)
            or not _FB_ID_RE.fullmatch(owner_id)
        ):
            raise _invalid()
        return f"{FACEBOOK_ORIGIN}{lower_path}?{urlencode(params)}"

    reserved = ("watch", "reel", "videos", "share")
    if (
        len(segments) in (3, 4)
        and segments[1].lower() == "videos"
        and segments[0].lower() not in reserved
        and _FB_ID_RE.fullmatch(segments[-1])
    ):
        query = f"?{urlencode(params)}" if params else ""
        return f"{FACEBOOK_ORIGIN}/{segments[0]}/videos/{segments[-1]}{query}"

    if (
        len(segments) == 3
        and segments[1].lower() == "posts"
        and segments[0].lower() not in reserved
        and _FB_ID_RE.fullmatch(segments[2])
    ):
        query = f"?{urlencode(params)}" if params else ""
        return f"{FACEBOOK_ORIGIN}/{segments[0]}/posts/{segments[2]}{query}"

    if (
        len(segments) in (4, 5)
        and segments[0].lower() == "groups"
        and segments[2].lower() in ("posts", "permalink")
        and _FB_ID_RE.fullmatch(segments[-1])
        and (len(segments) == 4 or _GROUP_SUBPATH_RE.fullmatch(segments[3]))
    ):
        query = f"?{urlencode(params)}" if params else ""
        return f"{FACEBOOK_ORIGIN}/groups/{segments[1]}/{segments[2].lower()}/{segments[-1]}{query}"

    if len(segments) == 1:
        raise _unsupported()
    raise _invalid()


class _MetaTargetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refresh: str | None = None
        self.canonical: str | None = None
        self.og_url: str | None = None
        self._noscript_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name == "noscript":
            self._noscript_depth += 1
            return
        if name in ("head", "body"):
            self._noscript_depth = 0
        if self._noscript_depth > 0:
            return
        attributes = {key.lower(): (value or "") for key, value in attrs}
        if name == "meta":
            if attributes.get("http-equiv", "").lower() == "refresh" and self.refresh is None:
                match = re.search(r"url\s*=\s*(['\"]?)([^'\";]+)\1", attributes.get("content", ""), re.IGNORECASE)
                if match:
                    self.refresh = match.group(2).strip()
            if attributes.get("property", "").lower() == "og:url" and self.og_url is None:
                content = attributes.get("content", "").strip()
                if content:
                    self.og_url = content
        elif name == "link" and self.canonical is None:
            if "canonical" in attributes.get("rel", "").lower().split():
                href = attributes.get("href", "").strip()
                if href:
                    self.canonical = href

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name == "noscript" and self._noscript_depth > 0:
            self._noscript_depth -= 1
        elif name in ("head", "body"):
            self._noscript_depth = 0


def extract_html_facebook_target(html_text: str) -> str | None:
    parser = _MetaTargetParser()
    try:
        parser.feed(html_text)
    except Exception:
        pass
    return parser.refresh or parser.canonical or parser.og_url


def _cookie_jar(cookie: str | None) -> httpx.Cookies:
    jar = httpx.Cookies()
    if not cookie:
        return jar
    try:
        normalized = SecretCookie.normalize_cookie(cookie) or {}
    except Exception as e:
        raise ParseError("Cookie 格式无效") from e
    for name, secret in normalized.items():
        clean_name = str(name).replace("\t", "").replace("\r", "").replace("\n", "")
        if not clean_name:
            continue
        clean_val = secret.get_secret_value().replace("\t", "").replace("\r", "").replace("\n", "")
        jar.set(clean_name, clean_val, domain=".facebook.com", path="/")
    for jar_cookie in jar.jar:
        jar_cookie.secure = True
    return jar


def _validate_owned_target(url: str) -> None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError as e:
        raise _invalid() from e
    if parts.scheme.lower() not in ("http", "https") or not _host_is_facebook(host):
        raise _invalid()


async def resolve_facebook_url(
    url: str,
    *,
    cookie: str | None = None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Resolve Facebook short/share links and return the canonical content URL."""
    current = _with_scheme(url)
    _validate_owned_target(current)
    if not is_short_share_url(current):
        return canonicalize_facebook_url(current)
    jar = _cookie_jar(cookie)
    visited: set[str] = set()
    hops = 0

    async with httpx.AsyncClient(
        cookies=jar,
        proxy=proxy,
        follow_redirects=False,
        timeout=30.0,
        headers=dict(_RESOLVER_HEADERS),
        transport=transport,
    ) as client:
        while True:
            if not is_short_share_url(current):
                return canonicalize_facebook_url(current)
            key = current.split("#", 1)[0]
            if key in visited:
                raise _invalid()
            visited.add(key)

            try:
                response = await client.get(current)
            except httpx.HTTPError as e:
                raise ParseError("解析 Facebook 链接网络失败") from e

            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise _invalid()
                next_url = urljoin(current, location)
                _validate_owned_target(next_url)
                hops += 1
                if hops > MAX_RESOLVE_HOPS:
                    raise _invalid()
                current = next_url
                continue

            if response.status_code == 429 or response.status_code >= 500:
                raise ParseError(f"解析 Facebook 链接失败 (HTTP {response.status_code})")
            if response.status_code >= 400:
                raise _invalid()

            content_type = response.headers.get("content-type", "").lower()
            text = response.text
            is_html = "html" in content_type or "<" in text[:500]
            target = extract_html_facebook_target(text) if is_html else None
            if target is None:
                raise _invalid()
            try:
                base_url = str(response.url)
            except RuntimeError:
                base_url = current
            next_url = urljoin(base_url, target)
            _validate_owned_target(next_url)
            hops += 1
            if hops > MAX_RESOLVE_HOPS:
                raise _invalid()
            current = next_url
