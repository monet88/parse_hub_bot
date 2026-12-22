from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from parsehub.errors import InvalidUrlError, LoginRequiredError, ParseError
from parsehub.utils.helpers import UA, SecretCookie

from services.story_media import host_matches_suffixes, is_ip_or_private_host

MAX_SSR_HTML_BYTES = 15 * 1024 * 1024
MAX_SCRIPT_JSON_BYTES = 4 * 1024 * 1024
SSR_CHUNK_SIZE = 65536
MAX_SSR_REDIRECT_HOPS = 5
DEFAULT_SSR_TIMEOUT = 30.0
DEFAULT_JSON_MAX_DEPTH = 64
DEFAULT_JSON_MAX_NODES = 100_000

_XSSI_PREFIX = "for (;;);"
_XSSI_COMPACT_PREFIX = "for(;;);"

_DEFAULT_SSR_HEADERS: dict[str, str] = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


@dataclass(frozen=True)
class HostAllowlist:
    exact_hosts: frozenset[str] = frozenset()
    domain_suffixes: frozenset[str] = frozenset()

    def matches(self, host: str) -> bool:
        clean = (host or "").strip().lower().rstrip(".")
        if is_ip_or_private_host(clean):
            return False
        if self.exact_hosts and clean in {h.strip().lower().rstrip(".") for h in self.exact_hosts}:
            return True
        if self.domain_suffixes and host_matches_suffixes(clean, self.domain_suffixes):
            return True
        return False


@dataclass(frozen=True)
class SsrFetchResult:
    url: str
    status_code: int
    html: str
    headers: dict[str, str]
    cookie_sent: bool
    redirect_chain: tuple[str, ...]


def validate_ssr_url(url: str, allowlist: HostAllowlist) -> str:
    """Validate that an SSR target URL is HTTPS, non-IP, and within the caller's host allowlist."""
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise InvalidUrlError("SSR URL 无效")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError("SSR URL 无效") from exc
    if parts.scheme.lower() != "https":
        raise InvalidUrlError("SSR URL 必须使用 HTTPS")
    if port not in (None, 443):
        raise InvalidUrlError("SSR URL 仅允许默认 443 端口")
    if parts.username is not None or parts.password is not None:
        raise InvalidUrlError("SSR URL 不允许包含凭据")
    host = (parts.hostname or "").lower().rstrip(".")
    if not allowlist.matches(host):
        raise InvalidUrlError("SSR 目标主机不在允许列表中")
    return url


def _clean_cookie_domain(domain: str) -> str:
    clean = (domain or "").strip().lower().rstrip(".")
    if not clean:
        raise ValueError("Cookie domain must not be empty")
    return clean if clean.startswith(".") else f".{clean}"


def host_eligible_for_cookie_domain(host: str, cookie_domain: str) -> bool:
    clean_host = (host or "").strip().lower().rstrip(".")
    if is_ip_or_private_host(clean_host):
        return False
    base = _clean_cookie_domain(cookie_domain).lstrip(".")
    return clean_host == base or clean_host.endswith(f".{base}")


def build_domain_cookie_jar(cookie: str | None, *, domain: str) -> httpx.Cookies:
    """Build an RFC 6265 domain-bound, Secure httpx.Cookies jar."""
    jar = httpx.Cookies()
    if not cookie:
        return jar
    scoped_domain = _clean_cookie_domain(domain)
    try:
        normalized = SecretCookie.normalize_cookie(cookie) or {}
    except Exception:
        raise ParseError("Cookie 格式无效") from None
    for name, secret in normalized.items():
        clean_name = str(name).replace("\t", "").replace("\r", "").replace("\n", "")
        if not clean_name:
            continue
        clean_val = secret.get_secret_value().replace("\t", "").replace("\r", "").replace("\n", "")
        jar.set(clean_name, clean_val, domain=scoped_domain, path="/")
    for jar_cookie in jar.jar:
        jar_cookie.secure = True
    return jar


def _clone_cookie_jar(source: httpx.Cookies) -> httpx.Cookies:
    cloned = httpx.Cookies()
    for jar_cookie in source.jar:
        cloned.jar.set_cookie(copy.copy(jar_cookie))
    return cloned


async def read_capped_html(response: httpx.Response, max_bytes: int = MAX_SSR_HTML_BYTES) -> str:
    """Stream-read an HTTP response body up to max_bytes with LookupError UTF-8 charset fallback."""
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise ParseError("SSR 响应体积超过限制")
        except ValueError:
            pass

    buf = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=SSR_CHUNK_SIZE):
        if len(buf) + len(chunk) > max_bytes:
            raise ParseError("SSR 响应体积超过限制")
        buf.extend(chunk)

    encoding = response.encoding or "utf-8"
    try:
        return buf.decode(encoding, errors="replace")
    except LookupError:
        return buf.decode("utf-8", errors="replace")


async def fetch_ssr_html(
    url: str,
    *,
    allowlist: HostAllowlist,
    cookie: str | None = None,
    cookie_domain: str | None = None,
    proxy: str | None = None,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = MAX_SSR_HTML_BYTES,
    timeout: float = DEFAULT_SSR_TIMEOUT,
    is_login_url: Callable[[str], bool] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_404: bool = False,
) -> SsrFetchResult:
    """Fetch an SSR HTML page with strict HTTPS allowlist, redirect validation, domain-bound cookies, and size cap."""
    current = validate_ssr_url(url, allowlist)
    if cookie and not cookie_domain:
        raise ValueError("cookie_domain is required when cookie is provided")

    base_jar = (
        build_domain_cookie_jar(cookie, domain=cookie_domain) if (cookie and cookie_domain) else httpx.Cookies()
    )
    has_cookies = bool(base_jar)
    req_headers = dict(_DEFAULT_SSR_HEADERS)
    if headers:
        for key, value in headers.items():
            if key.lower() != "cookie":
                req_headers[key] = value

    visited: set[str] = set()
    chain: list[str] = []
    hops = 0
    cookie_sent = False

    async with httpx.AsyncClient(
        proxy=proxy,
        follow_redirects=False,
        timeout=timeout,
        headers=req_headers,
        transport=transport,
    ) as client:
        while True:
            visit_key = current.split("#", 1)[0]
            if visit_key in visited:
                raise InvalidUrlError("SSR 重定向循环")
            visited.add(visit_key)
            chain.append(current)
            client.cookies = _clone_cookie_jar(base_jar)

            current_host = (urlsplit(current).hostname or "").lower().rstrip(".")
            if has_cookies and cookie_domain and host_eligible_for_cookie_domain(current_host, cookie_domain):
                cookie_sent = True

            try:
                async with client.stream("GET", current) as response:
                    status_code = response.status_code
                    if status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise InvalidUrlError("SSR 重定向缺少 Location")
                        next_url = urljoin(current, location)
                        validate_ssr_url(next_url, allowlist)
                        if is_login_url is not None and is_login_url(next_url):
                            raise LoginRequiredError(
                                "需要登录",
                                cookie=SecretCookie(cookie) if (cookie and cookie_sent) else None,
                            )
                        hops += 1
                        if hops > MAX_SSR_REDIRECT_HOPS:
                            raise InvalidUrlError("SSR 重定向次数过多")
                        current = next_url
                        continue

                    if status_code in (401, 403):
                        raise LoginRequiredError(
                            f"需要登录 (HTTP {status_code})",
                            cookie=SecretCookie(cookie) if (cookie and cookie_sent) else None,
                        )
                    if status_code >= 400 and not (allow_404 and status_code == 404):
                        raise ParseError(f"SSR 请求失败 (HTTP {status_code})")

                    html_text = await read_capped_html(response, max_bytes=max_bytes)
                    resp_headers = {k.lower(): v for k, v in response.headers.items()}
                    return SsrFetchResult(
                        url=current,
                        status_code=status_code,
                        html=html_text,
                        headers=resp_headers,
                        cookie_sent=cookie_sent,
                        redirect_chain=tuple(chain),
                    )
            except httpx.HTTPError as exc:
                raise ParseError("SSR 网络请求失败") from exc


class _ScriptBodyParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._chunks: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self._in_script = True
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self._in_script = False
            body = "".join(self._chunks).strip()
            if body:
                self.scripts.append(body)
            self._chunks = []


def strip_xssi_prefix(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith(_XSSI_PREFIX):
        return stripped[len(_XSSI_PREFIX) :].lstrip()
    if stripped.startswith(_XSSI_COMPACT_PREFIX):
        return stripped[len(_XSSI_COMPACT_PREFIX) :].lstrip()
    return stripped


def extract_script_json_payloads(
    html: str,
    *,
    required_keys: Iterable[str] = (),
    max_payloads: int = 100,
) -> list[Any]:
    """Pre-filter <script> blocks by target container key(s), strip XSSI prefixes, and json.loads() matches."""
    keys = tuple(k for k in required_keys if k)
    parser = _ScriptBodyParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass

    payloads: list[Any] = []
    for raw_body in parser.scripts:
        if len(raw_body) > MAX_SCRIPT_JSON_BYTES:
            continue
        if keys and not any(key in raw_body for key in keys):
            continue
        cleaned = strip_xssi_prefix(raw_body)
        if not cleaned or cleaned[0] not in ("{", "["):
            continue
        try:
            payloads.append(json.loads(cleaned))
        except (json.JSONDecodeError, RecursionError):
            continue
        if len(payloads) >= max_payloads:
            break
    return payloads


def iter_json_nodes(
    root: Any,
    *,
    max_depth: int = DEFAULT_JSON_MAX_DEPTH,
    max_nodes: int = DEFAULT_JSON_MAX_NODES,
) -> Iterator[Any]:
    """Iteratively traverse a decoded JSON structure with strict depth and node-count bounds."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack and visited < max_nodes:
        node, depth = stack.pop()
        visited += 1
        yield node
        if depth >= max_depth:
            continue
        if isinstance(node, dict):
            values = list(node.values())
            for val in reversed(values):
                stack.append((val, depth + 1))
        elif isinstance(node, list):
            for item in reversed(node):
                stack.append((item, depth + 1))


def find_json_values_by_key(
    root: Any,
    key: str,
    *,
    max_depth: int = DEFAULT_JSON_MAX_DEPTH,
    max_nodes: int = DEFAULT_JSON_MAX_NODES,
) -> list[Any]:
    """Collect values for a given dict key within depth- and node-bounded JSON traversal."""
    matches: list[Any] = []
    for node in iter_json_nodes(root, max_depth=max_depth, max_nodes=max_nodes):
        if isinstance(node, dict) and key in node:
            matches.append(node[key])
    return matches
