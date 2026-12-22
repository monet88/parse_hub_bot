import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import httpx
from parsehub.errors import InvalidUrlError, LoginRequiredError, ParseError, UnsupportedError
from parsehub.utils.helpers import UA, SecretCookie

FACEBOOK_ORIGIN = "https://www.facebook.com"
MAX_RESOLVE_HOPS = 5
MAX_RESOLVE_HTML_BYTES = 2 * 1024 * 1024

_FB_ID_RE = re.compile(r"(?:pfbid[A-Za-z0-9]+|\d+)")
_REEL_ID_RE = re.compile(r"\d+")
_GROUP_SUBPATH_RE = re.compile(r"[\da-f]+")
_STORY_BUCKET_RE = re.compile(r"[A-Za-z0-9._-]+")
_STORY_TOKEN_RE = re.compile(r"[A-Za-z0-9._~:+%=-]+")
_LOCALE_SUBDOMAINS = frozenset(
    {
        "ar-ar",
        "bg-bg",
        "bn-in",
        "cs-cz",
        "da-dk",
        "de-de",
        "el-gr",
        "en-gb",
        "en-us",
        "es-es",
        "es-la",
        "fa-ir",
        "fi-fi",
        "fr-ca",
        "fr-fr",
        "he-il",
        "hi-in",
        "hr-hr",
        "hu-hu",
        "id-id",
        "it-it",
        "ja-jp",
        "km-kh",
        "ko-kr",
        "ms-my",
        "nb-no",
        "nl-nl",
        "pl-pl",
        "pt-br",
        "pt-pt",
        "ro-ro",
        "ru-ru",
        "sk-sk",
        "sv-se",
        "ta-in",
        "th-th",
        "tl-ph",
        "tr-tr",
        "uk-ua",
        "ur-pk",
        "vi-vn",
        "zh-cn",
        "zh-hk",
        "zh-tw",
        "ar",
        "cs",
        "da",
        "de",
        "el",
        "en",
        "es",
        "fa",
        "fi",
        "fr",
        "he",
        "hi",
        "hu",
        "id",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "no",
        "pl",
        "pt",
        "ro",
        "ru",
        "sv",
        "th",
        "tl",
        "tr",
        "uk",
        "vi",
        "zh",
    }
)
_CANONICAL_HOSTS = frozenset(
    {
        "facebook.com",
        "www.facebook.com",
        "m.facebook.com",
        "web.facebook.com",
        "mbasic.facebook.com",
        "touch.facebook.com",
        *(f"{locale}.facebook.com" for locale in _LOCALE_SUBDOMAINS),
    }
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


def _login_required(cookie: str | None) -> LoginRequiredError:
    return LoginRequiredError("Facebook 需要登录", cookie=SecretCookie(cookie) if cookie else None)


def _with_scheme(url: str) -> str:
    url = url.strip()
    return url if "://" in url else f"https://{url}"


def _is_canonical_facebook_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host in _CANONICAL_HOSTS


def _host_is_facebook(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host in ("fb.watch", "fb.me") or _is_canonical_facebook_host(host)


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


def is_facebook_story_url(url: str | None) -> bool:
    """Return True if url is a valid Facebook Story permalink (/stories/<bucket>/<token>)."""
    if not url:
        return False
    text = url.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        canonical = canonicalize_facebook_url(text)
    except (InvalidUrlError, UnsupportedError):
        return False
    return urlsplit(canonical).path.startswith("/stories/")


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


def _is_login_or_checkpoint_path(lower_path: str) -> bool:
    return lower_path in ("/login", "/login.php", "/checkpoint") or lower_path.startswith(("/login/", "/checkpoint/"))


def _is_login_or_checkpoint_url(url: str) -> bool:
    try:
        parts = urlsplit(_with_scheme(url))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not _host_is_facebook(host):
        return False
    return _is_login_or_checkpoint_path(_normalize_path(parts.path).lower())


def _single_fb_id_param(query_params: list[tuple[str, str]], name: str) -> str | None:
    values = [value for key, value in query_params if key == name and value]
    if not values:
        return None
    unique = dict.fromkeys(values)
    if len(unique) != 1:
        raise _invalid()
    value = next(iter(unique))
    if not _FB_ID_RE.fullmatch(value):
        raise _invalid()
    return value


def _watch_url(watch_id: str) -> str:
    if not _FB_ID_RE.fullmatch(watch_id):
        raise _invalid()
    return f"{FACEBOOK_ORIGIN}/watch/?{urlencode([('v', watch_id)])}"


def canonicalize_facebook_url(url: str) -> str:
    """Return the deterministic canonical URL for a Facebook video identity."""
    try:
        parts = urlsplit(_with_scheme(url))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError as e:
        raise _invalid() from e

    if parts.scheme.lower() not in ("http", "https") or not _is_canonical_facebook_host(host):
        raise _invalid()

    path = _normalize_path(parts.path)
    lower_path = path.lower()
    if lower_path == "/" or _is_login_or_checkpoint_path(lower_path):
        raise _invalid()
    if lower_path.startswith("/share/"):
        raise _invalid()
    if _is_static_photo_or_profile(lower_path):
        raise _unsupported()

    segments = [segment for segment in path.split("/") if segment]
    query_params = parse_qsl(parts.query, keep_blank_values=False)

    if lower_path == "/watch" or lower_path.startswith("/watch/"):
        rest = segments[1:]
        if len(rest) == 1 and rest[0].lower() != "live":
            return _watch_url(rest[0])
        if len(rest) <= 1:
            watch_id = _single_fb_id_param(query_params, "v")
            if watch_id is not None:
                return _watch_url(watch_id)
        raise _invalid()

    if segments and segments[0].lower() == "videos":
        if len(segments) == 2:
            return _watch_url(segments[1])
        raise _invalid()

    if lower_path in ("/video.php", "/video/video.php", "/video/embed"):
        watch_id = _single_fb_id_param(query_params, "v")
        if watch_id is None:
            raise _invalid()
        return _watch_url(watch_id)

    if segments and segments[0].lower() in ("reel", "reels"):
        if len(segments) == 2 and _REEL_ID_RE.fullmatch(segments[1]):
            return f"{FACEBOOK_ORIGIN}/reel/{segments[1]}"
        raise _invalid()

    if segments and segments[0].lower() == "stories":
        if (
            len(segments) == 3
            and segments[1] not in (".", "..")
            and segments[2] not in (".", "..")
            and _STORY_BUCKET_RE.fullmatch(segments[1])
            and _STORY_TOKEN_RE.fullmatch(segments[2])
        ):
            return f"{FACEBOOK_ORIGIN}/stories/{segments[1]}/{segments[2]}"
        raise _invalid()

    if lower_path in ("/story.php", "/permalink.php"):
        story_fbid = _single_fb_id_param(query_params, "story_fbid")
        owner_id = _single_fb_id_param(query_params, "id")
        if story_fbid is None or owner_id is None:
            raise _invalid()
        query = urlencode([("id", owner_id), ("story_fbid", story_fbid)])
        return f"{FACEBOOK_ORIGIN}{lower_path}?{query}"

    reserved = ("watch", "reel", "reels", "videos", "share", "stories")
    if (
        len(segments) in (3, 4)
        and segments[1].lower() == "videos"
        and segments[0].lower() not in reserved
        and _FB_ID_RE.fullmatch(segments[-1])
    ):
        return f"{FACEBOOK_ORIGIN}/{segments[0]}/videos/{segments[-1]}"

    if (
        len(segments) == 3
        and segments[1].lower() == "posts"
        and segments[0].lower() not in reserved
        and _FB_ID_RE.fullmatch(segments[2])
    ):
        return f"{FACEBOOK_ORIGIN}/{segments[0]}/posts/{segments[2]}"

    if (
        len(segments) in (4, 5)
        and segments[0].lower() == "groups"
        and segments[2].lower() in ("posts", "permalink")
        and _FB_ID_RE.fullmatch(segments[-1])
        and (len(segments) == 4 or _GROUP_SUBPATH_RE.fullmatch(segments[3]))
    ):
        return f"{FACEBOOK_ORIGIN}/groups/{segments[1]}/{segments[2].lower()}/{segments[-1]}"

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


def _is_html_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type in ("text/html", "application/xhtml+xml")


async def _read_capped_html(response: httpx.Response, max_bytes: int) -> str:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise _invalid()
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        if len(buf) + len(chunk) > max_bytes:
            raise _invalid()
        buf.extend(chunk)
    encoding = response.encoding or "utf-8"
    try:
        return buf.decode(encoding, errors="replace")
    except LookupError:
        return buf.decode("utf-8", errors="replace")


def _receives_facebook_cookie(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme.lower() == "https" and (host == "facebook.com" or host.endswith(".facebook.com"))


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
    cookie_sent = False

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
                if hops > 0 and _is_login_or_checkpoint_url(current):
                    raise _login_required(cookie if cookie_sent else None)
                return canonicalize_facebook_url(current)
            key = current.split("#", 1)[0]
            if key in visited:
                raise _invalid()
            visited.add(key)

            if cookie and _receives_facebook_cookie(current):
                cookie_sent = True

            try:
                async with client.stream("GET", current) as response:
                    status_code = response.status_code
                    if status_code in (301, 302, 303, 307, 308):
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

                    if status_code == 429 or status_code >= 500:
                        raise ParseError(f"解析 Facebook 链接失败 (HTTP {status_code})")
                    if status_code >= 400:
                        raise _invalid()

                    if not _is_html_content_type(response.headers.get("content-type", "")):
                        raise _invalid()

                    text = await _read_capped_html(response, MAX_RESOLVE_HTML_BYTES)
                    try:
                        base_url = str(response.url)
                    except RuntimeError:
                        base_url = current
            except httpx.HTTPError as e:
                raise ParseError("解析 Facebook 链接网络失败") from e

            target = extract_html_facebook_target(text)
            if target is None:
                raise _invalid()
            next_url = urljoin(base_url, target)
            _validate_owned_target(next_url)
            hops += 1
            if hops > MAX_RESOLVE_HOPS:
                raise _invalid()
            current = next_url
