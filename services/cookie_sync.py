import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

from core import bs, pl_cfg
from core.config import BotSettings
from core.platform_config import MaskedSecretStr, Platform, PlatformsConfig
from log import logger
from services.cookie_health import CookieHealth, cookie_health
from services.facebook_url import canonicalize_facebook_url, is_short_share_url
from services.instagram_url import is_instagram_story_url
from services.parser import ParseService, classify_validation_error
from services.platform_config import platform_config_service
from utils.redaction import ephemeral_redaction_secrets

logger = logger.bind(name="CookieSync")

REQUIRED_SESSION_COOKIES: dict[str, tuple[str, ...]] = {
    "facebook": ("c_user", "xs"),
    "threads": ("sessionid",),
    "instagram": ("sessionid",),
}
PLATFORM_URL_PREFIXES: dict[str, tuple[str, ...]] = {
    "threads": ("https://www.threads.com/", "https://threads.com/"),
}
VALIDATION_TIMEOUT = 60.0

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

HEADER_LIMIT = 16 * 1024
BODY_LIMIT = 64 * 1024
READ_TIMEOUT = 10.0
EARLY_DRAIN_TIMEOUT = 0.05
HEADER_CHUNK = 4096

_TCHAR_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_ORIGIN_RE = re.compile(r"^chrome-extension://[A-Za-z0-9_-]+$")

_STATUS_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    422: "Unprocessable Entity",
    503: "Service Unavailable",
}


class CookieParseError(ValueError):
    pass


class CookieSyncError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _SyncConfigChanged(Exception):
    pass


@dataclass(frozen=True)
class CookieSyncResult:
    status: int
    ok: bool
    platform: str | None = None
    changed: bool | None = None
    error: str | None = None
    message: str | None = None

    def to_json(self) -> dict[str, Any]:
        if self.ok:
            return {"ok": True, "platform": self.platform, "changed": self.changed}
        return {"ok": False, "error": self.error, "message": self.message}


def _error_result(status: int, code: str, message: str) -> CookieSyncResult:
    return CookieSyncResult(status=status, ok=False, error=code, message=message)


def _parse_cookie_pairs(raw: Any) -> dict[str, str]:
    if not isinstance(raw, str):
        raise CookieParseError("Cookie header must be a string.")
    if not raw or not raw.strip():
        raise CookieParseError("Cookie header is required.")
    if _CONTROL_RE.search(raw):
        raise CookieParseError("Cookie header contains control characters.")
    stripped = raw.strip()
    if stripped[0] in '{["':
        raise CookieParseError("Cookie header must use name=value syntax.")
    pairs: dict[str, str] = {}
    for part in raw.split(";"):
        fragment = part.strip()
        if not fragment:
            raise CookieParseError("Cookie header contains an empty fragment.")
        if "=" not in fragment:
            raise CookieParseError("Each cookie must be name=value.")
        name, value = fragment.split("=", 1)
        if not name or any(ch.isspace() for ch in name) or name[0] in '{"':
            raise CookieParseError("Cookie header contains an invalid name.")
        if name in pairs:
            raise CookieParseError("Cookie header contains duplicate names.")
        pairs[name] = value
    return pairs


def normalize_candidate_cookie(platform: str, raw: Any) -> str:
    required = REQUIRED_SESSION_COOKIES.get(platform)
    if required is None:
        raise CookieSyncError(400, "unsupported_platform", "Unsupported platform.")
    pairs = _parse_cookie_pairs(raw)
    if any(not pairs.get(name) for name in required):
        raise CookieSyncError(400, "missing_session_cookie", "Candidate cookie is missing required session cookies.")
    return "; ".join(f"{name}={pairs[name]}" for name in sorted(pairs))


class CookieSyncService:
    def __init__(
        self,
        *,
        parse_service: Any | None = None,
        config_service: Any | None = None,
        health: CookieHealth | None = None,
        settings: BotSettings | None = None,
        config: PlatformsConfig | None = None,
    ) -> None:
        self._parse_service = parse_service
        self._config_service = config_service
        self._health = health
        self._settings = settings
        self._config = config
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_parse_service(self) -> Any:
        return self._parse_service if self._parse_service is not None else ParseService()

    def _get_config_service(self) -> Any:
        return self._config_service if self._config_service is not None else platform_config_service

    def _get_health(self) -> CookieHealth:
        return self._health if self._health is not None else cookie_health

    def _get_settings(self) -> Any:
        return self._settings if self._settings is not None else bs

    def _get_config(self) -> PlatformsConfig:
        return self._config if self._config is not None else pl_cfg

    async def handle_body(self, body: bytes) -> CookieSyncResult:
        try:
            text = body.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
            return _error_result(400, "invalid_json", "Request body must be valid UTF-8 JSON.")
        try:
            payload = json.loads(text)
        except (ValueError, RecursionError):
            return _error_result(400, "invalid_json", "Request body must be valid JSON.")
        return await self.handle_payload(payload)

    async def handle_payload(self, payload: object) -> CookieSyncResult:
        if not isinstance(payload, dict):
            return _error_result(400, "invalid_schema", "Request body must be a JSON object.")
        if set(payload.keys()) != {"platform", "cookies"}:
            return _error_result(400, "invalid_schema", "Request body must contain only platform and cookies.")
        platform = payload.get("platform")
        cookies = payload.get("cookies")
        if not isinstance(platform, str) or not isinstance(cookies, str):
            return _error_result(400, "invalid_schema", "platform and cookies must be strings.")
        return await self.sync(platform, cookies)

    async def sync(self, platform: str, cookies: str) -> CookieSyncResult:
        if platform not in REQUIRED_SESSION_COOKIES:
            return _error_result(400, "unsupported_platform", "Unsupported platform.")
        with ephemeral_redaction_secrets(cookies):
            try:
                normalized = normalize_candidate_cookie(platform, cookies)
            except CookieSyncError as e:
                return CookieSyncResult(status=e.status, ok=False, error=e.code, message=e.message)
            except CookieParseError as e:
                return _error_result(400, "invalid_cookie", str(e))
            with ephemeral_redaction_secrets(normalized):
                try:
                    return await self._sync_normalized(platform, normalized)
                except Exception as exc:
                    logger.warning(f"cookie sync failed platform={platform} error_type={type(exc).__name__}")
                    return _error_result(503, "validation_unavailable", "Cookie sync is temporarily unavailable.")

    async def _sync_normalized(self, platform: str, normalized: str) -> CookieSyncResult:
        lock = self._locks.setdefault(platform, asyncio.Lock())
        async with lock:
            health = self._get_health()
            config = self._get_config()
            if self._is_noop(platform, normalized, config, health):
                return CookieSyncResult(status=200, ok=True, platform=platform, changed=False)
            stored_before = self._stored_cookie_values(config.platforms.get(platform))
            selected = self._validation_urls(platform)
            if selected is None:
                outcome: int | None = None
                if platform in ("instagram", "facebook", "threads") and not self._has_invalid_configured_url(platform):
                    outcome = await self._validate_session(platform, normalized)
                if outcome is None:
                    return _error_result(
                        503,
                        "validation_not_configured",
                        "No valid validation URL is configured for this platform.",
                    )
            else:
                primary, fallback = selected
                outcome = await self._validate(primary, platform, normalized)
                if outcome == 422 and fallback is not None:
                    outcome = await self._validate(fallback, platform, normalized)
                elif (
                    outcome == 422
                    and primary != self._configured_validation_url(platform)
                    and platform in ("instagram", "facebook", "threads")
                    and not self._has_invalid_configured_url(platform)
                ):
                    probed = await self._validate_session(platform, normalized)
                    if probed is not None:
                        outcome = probed
            if outcome == 422:
                return _error_result(422, "validation_rejected", "Candidate cookie was rejected during validation.")
            if outcome != 200:
                return _error_result(503, "validation_unavailable", "Cookie validation is unavailable.")

            def replace(cfg: PlatformsConfig) -> None:
                target = cfg.platforms.get(platform)
                if self._stored_cookie_values(target) != stored_before:
                    raise _SyncConfigChanged
                if target is None:
                    target = Platform()
                    cfg.platforms[platform] = target
                target.cookies = [MaskedSecretStr(normalized)]

            try:
                await self._get_config_service().edit(replace)
            except _SyncConfigChanged:
                logger.warning(f"cookie sync aborted: config changed during validation platform={platform}")
                return _error_result(
                    503, "sync_conflict", "Cookie configuration changed during sync; please retry."
                )
            except Exception as exc:
                logger.warning(f"cookie sync config edit failed platform={platform} error_type={type(exc).__name__}")
                return _error_result(503, "sync_unavailable", "Cookie configuration update is unavailable.")
            health.record_success(normalized, platform_id=platform)
            logger.info(f"cookie sync replaced platform={platform}")
            return CookieSyncResult(status=200, ok=True, platform=platform, changed=True)

    async def _validate(self, url: str, platform: str, normalized: str) -> int:
        parse_service = self._get_parse_service()
        try:
            await asyncio.wait_for(
                parse_service.test_cookie(url, normalized, record_health=False),
                timeout=VALIDATION_TIMEOUT,
            )
            return 200
        except Exception as exc:
            try:
                status = classify_validation_error(exc)
            except Exception:
                status = 503
            logger.info(f"cookie sync validation failed platform={platform} status={status}")
            return status

    async def _validate_session(self, platform: str, normalized: str) -> int | None:
        parse_service = self._get_parse_service()
        probe = getattr(parse_service, f"probe_{platform}_session", None)
        if probe is None:
            return None
        try:
            result = await asyncio.wait_for(probe(normalized), timeout=VALIDATION_TIMEOUT)
            return 422 if result is False else 200
        except Exception as exc:
            try:
                status = classify_validation_error(exc)
            except Exception:
                status = 503
            logger.info(f"cookie sync validation failed platform={platform} status={status}")
            return status

    def _configured_validation_url(self, platform: str) -> str | None:
        urls_map = getattr(self._get_settings(), "cookie_sync_test_urls", None)
        if not isinstance(urls_map, dict):
            return None
        raw = urls_map.get(platform)
        return raw if self._is_platform_url(self._get_parse_service(), raw, platform) else None

    def _has_invalid_configured_url(self, platform: str) -> bool:
        settings = self._get_settings()
        urls_map = getattr(settings, "cookie_sync_test_urls", None)
        if not isinstance(urls_map, dict) or platform not in urls_map:
            return False
        configured_raw = urls_map.get(platform)
        if configured_raw is None or (isinstance(configured_raw, str) and not configured_raw.strip()):
            return False
        return not self._is_platform_url(self._get_parse_service(), configured_raw, platform)

    @staticmethod
    def _is_platform_url(parse_service: Any, url: Any, platform: str) -> bool:
        if not isinstance(url, str) or not url:
            return False
        try:
            classified = parse_service.classify(url)
        except Exception:
            return False
        if getattr(classified, "id", classified) != platform:
            return False
        prefixes = PLATFORM_URL_PREFIXES.get(platform)
        if prefixes is not None:
            return url.startswith(prefixes)
        if platform == "facebook":
            if is_short_share_url(url):
                return True
            try:
                canonicalize_facebook_url(url)
            except Exception:
                return False
            return True
        if platform == "instagram":
            return is_instagram_story_url(url)
        return True

    def _validation_urls(self, platform: str) -> tuple[str, str | None] | None:
        parse_service = self._get_parse_service()
        settings = self._get_settings()
        health = self._get_health()
        configured_raw: Any = None
        urls_map = getattr(settings, "cookie_sync_test_urls", None)
        if isinstance(urls_map, dict):
            configured_raw = urls_map.get(platform)
        configured = (
            configured_raw if self._is_platform_url(parse_service, configured_raw, platform) else None
        )
        last_failed_raw = health.last_failed_url(platform)
        last_failed = (
            last_failed_raw if self._is_platform_url(parse_service, last_failed_raw, platform) else None
        )
        if last_failed is not None:
            fallback = configured if configured is not None and configured != last_failed else None
            return last_failed, fallback
        if configured is not None:
            return configured, None
        return None

    @staticmethod
    def _stored_cookie_values(platform_cfg: Any) -> list[str]:
        cookies = getattr(platform_cfg, "cookies", None) or []
        values: list[str] = []
        for cookie in cookies:
            value = cookie.get_secret_value() if hasattr(cookie, "get_secret_value") else str(cookie)
            values.append(value)
        return values

    def _is_noop(self, platform: str, normalized: str, config: PlatformsConfig, health: CookieHealth) -> bool:
        platform_cfg = config.platforms.get(platform)
        if platform_cfg is None:
            return False
        stored = self._stored_cookie_values(platform_cfg)
        if len(stored) != 1 or stored[0] != normalized:
            return False
        stat = health.get(stored[0])
        return stat is None or stat.fail_streak == 0


class _SilentClose(Exception):
    pass


class _HttpError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _bad_request(message: str = "Malformed request.") -> _HttpError:
    return _HttpError(400, "bad_request", message)


class CookieSyncEndpoint:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8787,
        service: Any | None = None,
    ) -> None:
        if host not in ("127.0.0.1", "0.0.0.0"):
            raise ValueError("Cookie sync host must be 127.0.0.1 or 0.0.0.0")
        self.host = host
        self.port = port
        self._service = service if service is not None else cookie_sync_service
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        server = await asyncio.start_server(self._handle_client, host=self.host, port=self.port)
        self._server = server
        sockets = server.sockets or ()
        if sockets:
            self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        current = asyncio.current_task()
        tasks = [task for task in list(self._tasks) if task is not current and not task.done()]
        writers = list(self._writers)
        for writer in writers:
            self._close_writer(writer)
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=1.0)
            except TimeoutError:
                pass
        if writers:
            await asyncio.gather(*(self._wait_writer_closed(w) for w in writers), return_exceptions=True)
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)
            except TimeoutError:
                pass
        self._tasks.clear()
        self._writers.clear()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._writers.add(writer)
        try:
            await self._serve(reader, writer)
        except Exception as exc:
            logger.warning(f"cookie sync connection error: {type(exc).__name__}")
        finally:
            if task is not None:
                self._tasks.discard(task)
            self._writers.discard(writer)
            await self._close_writer_async(writer)

    @staticmethod
    def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
        except Exception:
            pass

    @staticmethod
    async def _wait_writer_closed(writer: asyncio.StreamWriter, *, timeout: float = 1.0) -> None:
        wait_closed = getattr(writer, "wait_closed", None)
        if wait_closed is None:
            return
        try:
            await asyncio.wait_for(wait_closed(), timeout=timeout)
        except TimeoutError:
            transport = getattr(writer, "transport", None)
            if transport is not None:
                try:
                    transport.abort()
                except Exception:
                    pass
        except (ConnectionError, OSError, RuntimeError):
            pass

    @classmethod
    async def _close_writer_async(cls, writer: asyncio.StreamWriter, *, timeout: float = 1.0) -> None:
        cls._close_writer(writer)
        await cls._wait_writer_closed(writer, timeout=timeout)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header_bytes, trailing = await self._read_headers(reader)
        except _SilentClose:
            return
        except _HttpError as err:
            await self._send_error(writer, reader, err, early=True)
            return
        try:
            method, target, headers, content_length = self._parse_head(header_bytes)
        except _HttpError as err:
            await self._send_error(writer, reader, err, early=True)
            return

        if len(trailing) > content_length:
            await self._send_error(
                writer, reader, _bad_request("Unexpected bytes after request body."), early=True
            )
            return
        need = content_length - len(trailing)
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                remainder = await reader.readexactly(need)
        except TimeoutError:
            return
        except asyncio.IncompleteReadError:
            await self._send_error(writer, reader, _bad_request("Request body ended early."), early=True)
            return
        body = trailing + remainder
        if getattr(reader, "_buffer", b""):
            await self._send_error(
                writer, reader, _bad_request("Unexpected bytes after request body."), early=True
            )
            return

        try:
            result = await self._service.handle_body(body)
        except Exception as exc:
            logger.warning(f"cookie sync handler error: {type(exc).__name__}")
            await self._send_json(
                writer,
                reader,
                503,
                {"ok": False, "error": "internal_error", "message": "Cookie sync is temporarily unavailable."},
                early=False,
            )
            return
        await self._send_json(writer, reader, result.status, result.to_json(), early=False)

    async def _read_headers(self, reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        buffer = b""
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                while True:
                    marker = buffer.find(b"\r\n\r\n")
                    if marker != -1:
                        header_end = marker + 4
                        if header_end > HEADER_LIMIT:
                            raise _HttpError(413, "headers_too_large", "Request headers are too large.")
                        return buffer[:header_end], buffer[header_end:]
                    if len(buffer) > HEADER_LIMIT:
                        raise _HttpError(413, "headers_too_large", "Request headers are too large.")
                    self._check_crlf(buffer)
                    chunk = await reader.read(HEADER_CHUNK)
                    if not chunk:
                        if not buffer:
                            raise _SilentClose()
                        raise _bad_request("Malformed request headers.")
                    buffer += chunk
        except TimeoutError:
            raise _SilentClose() from None

    @staticmethod
    def _check_crlf(buffer: bytes) -> None:
        for index, byte in enumerate(buffer):
            if byte == 0x0A:
                if index == 0 or buffer[index - 1] != 0x0D:
                    raise _bad_request("Malformed request framing.")
            elif byte == 0x0D:
                if index + 1 < len(buffer) and buffer[index + 1] != 0x0A:
                    raise _bad_request("Malformed request framing.")

    def _parse_head(self, header_bytes: bytes) -> tuple[str, str, dict[str, list[str]], int]:
        if not header_bytes.endswith(b"\r\n\r\n"):
            raise _bad_request()
        stripped = header_bytes[:-4]
        self._check_crlf(stripped)
        text = stripped.decode("latin-1")
        lines = text.split("\r\n")
        if not lines or not lines[0]:
            raise _bad_request()
        request_line = lines[0]
        if _CONTROL_RE.search(request_line):
            raise _bad_request()
        parts = request_line.split(" ")
        if len(parts) != 3 or any(not part for part in parts):
            raise _bad_request()
        method, target, version = parts
        if not _TCHAR_RE.fullmatch(method):
            raise _bad_request()
        if version not in ("HTTP/1.1", "HTTP/1.0"):
            raise _bad_request()
        if not target.startswith("/") or target.startswith("//"):
            raise _bad_request()

        headers: dict[str, list[str]] = {}
        for line in lines[1:]:
            if _CONTROL_RE.search(line):
                raise _bad_request()
            if line.startswith(" "):
                raise _bad_request()
            if ":" not in line:
                raise _bad_request()
            name, raw_value = line.split(":", 1)
            if not name or not _TCHAR_RE.fullmatch(name):
                raise _bad_request()
            headers.setdefault(name.lower(), []).append(raw_value.strip(" "))

        host_values = headers.get("host")
        allowed_hosts = {"127.0.0.1", f"127.0.0.1:{self.port}"}
        if host_values is None or len(host_values) != 1 or host_values[0] not in allowed_hosts:
            raise _bad_request("Invalid Host header.")
        origin_values = headers.get("origin")
        if origin_values is not None:
            if len(origin_values) != 1 or not _ORIGIN_RE.fullmatch(origin_values[0]):
                raise _bad_request("Invalid Origin header.")

        if target != "/cookie-sync":
            raise _HttpError(404, "not_found", "Not found.")
        if method != "POST":
            raise _HttpError(405, "method_not_allowed", "Method not allowed.")

        content_types = headers.get("content-type")
        if content_types is None or len(content_types) != 1:
            raise _bad_request("Content-Type must be application/json.")
        if content_types[0].split(";", 1)[0].strip().lower() != "application/json":
            raise _bad_request("Content-Type must be application/json.")

        if "transfer-encoding" in headers:
            raise _bad_request("Transfer-Encoding is not allowed.")
        length_values = headers.get("content-length")
        if length_values is None or len(length_values) != 1:
            raise _bad_request("Content-Length is required.")
        length_text = length_values[0]
        if not length_text or any(ch < "0" or ch > "9" for ch in length_text):
            raise _bad_request("Content-Length must be a non-negative integer.")
        digits = length_text.lstrip("0") or "0"
        limit_text = str(BODY_LIMIT)
        if len(digits) > len(limit_text) or (len(digits) == len(limit_text) and digits > limit_text):
            raise _HttpError(413, "body_too_large", "Request body is too large.")
        content_length = int(digits)
        return method, target, headers, content_length

    async def _send_error(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        err: _HttpError,
        *,
        early: bool,
    ) -> None:
        payload = {"ok": False, "error": err.code, "message": err.message}
        await self._send_json(writer, reader, err.status, payload, early=early)

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        status: int,
        payload: dict[str, Any],
        *,
        early: bool,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        reason = _STATUS_REASONS.get(status, "Error")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("latin-1")
        try:
            writer.write(head + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        if early and not writer.is_closing():
            try:
                can_eof = getattr(writer, "can_write_eof", None)
                if can_eof is None or can_eof():
                    writer.write_eof()
                await writer.drain()
            except (ConnectionError, OSError, RuntimeError, NotImplementedError):
                pass
            try:
                async with asyncio.timeout(EARLY_DRAIN_TIMEOUT):
                    await reader.read(HEADER_CHUNK)
            except (TimeoutError, ConnectionError, OSError):
                pass


cookie_sync_service = CookieSyncService()
