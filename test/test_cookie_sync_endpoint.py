import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from loguru import logger as loguru_logger
from parsehub import Platform
from parsehub.errors import ParseError

from core.config import BotSettings
from core.platform_config import PlatformsConfig, url_str
from services.cookie_health import CookieHealth
from services.cookie_sync import (
    HEADER_LIMIT,
    CookieSyncEndpoint,
    CookieSyncResult,
    CookieSyncService,
)
from services.platform_config import PlatformConfigService

DEFAULT_BODY = b'{"platform":"facebook","cookies":"c_user=1; xs=2"}'
FB_URL = "https://www.facebook.com/watch/?v=1"


class StubService:
    def __init__(self, result: CookieSyncResult | None = None, exc: BaseException | None = None) -> None:
        self.result = result or CookieSyncResult(status=200, ok=True, platform="facebook", changed=True)
        self.exc = exc
        self.bodies: list[bytes] = []

    async def handle_body(self, body: bytes) -> CookieSyncResult:
        self.bodies.append(body)
        if self.exc is not None:
            raise self.exc
        return self.result


class CaptureWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


async def direct_exchange(endpoint: CookieSyncEndpoint, data: bytes) -> bytes:
    """Feed raw bytes straight into the transport handler.

    Host-level HTTP filtering (AdGuard on this machine) rewrites malformed loopback
    requests before they reach a socket listener, so framing edge cases go through
    the same asyncio StreamReader/StreamWriter handler in-process.
    """
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    writer = CaptureWriter()
    await endpoint._handle_client(reader, writer)  # type: ignore[arg-type]
    return bytes(writer.data)


@contextlib.asynccontextmanager
async def running_endpoint(
    service: Any | None = None,
) -> AsyncIterator[tuple[CookieSyncEndpoint, StubService]]:
    stub = service if service is not None else StubService()
    endpoint = CookieSyncEndpoint(host="127.0.0.1", port=0, service=stub)
    await endpoint.start()
    try:
        yield endpoint, stub
    finally:
        await endpoint.stop()


def headers_for(port: int, body_len: int = 0) -> list[str]:
    return [
        f"Host: 127.0.0.1:{port}",
        "Content-Type: application/json",
        f"Content-Length: {body_len}",
    ]


def build_request(
    port: int,
    body: bytes = DEFAULT_BODY,
    *,
    request_line: str = "POST /cookie-sync HTTP/1.1",
    headers: list[str] | None = None,
    extra_headers: list[str] | None = None,
    header_sep: str = "\r\n",
) -> bytes:
    hs = headers_for(port, len(body)) if headers is None else list(headers)
    if extra_headers:
        hs.extend(extra_headers)
    raw = request_line + header_sep + "".join(h + header_sep for h in hs) + header_sep
    try:
        encoded = raw.encode("latin-1")
    except UnicodeEncodeError:
        encoded = raw.encode("utf-8")
    return encoded + body


def replace_header(headers: list[str], name: str, replacements: list[str]) -> list[str]:
    prefix = name.lower() + ":"
    return [h for h in headers if not h.lower().startswith(prefix)] + list(replacements)


def drop_header(headers: list[str], name: str) -> list[str]:
    prefix = name.lower() + ":"
    return [h for h in headers if not h.lower().startswith(prefix)]


async def exchange(
    port: int,
    data: bytes,
    *,
    half_close: bool = False,
    timeout: float = 3.0,
) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        if data:
            writer.write(data)
            await writer.drain()
        if half_close:
            writer.write_eof()
        chunks: list[bytes] = []
        async with asyncio.timeout(timeout):
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def parse_response(raw: bytes) -> tuple[int, dict[str, str], dict[str, Any]]:
    assert raw, "expected an HTTP response"
    head, sep, body = raw.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n"
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, value = line.split(":", 1)
        headers[name.lower()] = value.strip()
    return status, headers, json.loads(body.decode("utf-8"))


def test_success_changed_true_and_false_and_wire_headers() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            raw = await exchange(endpoint.port, build_request(endpoint.port))
            status, headers, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": True}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"
            assert not any(k.startswith("access-control-") for k in headers)
            assert stub.bodies == [DEFAULT_BODY]

            stub.result = CookieSyncResult(status=200, ok=True, platform="facebook", changed=False)
            raw = await exchange(endpoint.port, build_request(endpoint.port))
            status, headers, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": False}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"

    asyncio.run(scenario())


def test_endpoint_defaults_to_loopback_fixed_port_and_validates_host() -> None:
    endpoint = CookieSyncEndpoint()
    assert endpoint.host == "127.0.0.1"
    assert endpoint.port == 8787
    assert CookieSyncEndpoint(host="0.0.0.0", port=0).host == "0.0.0.0"
    for host in ("localhost", "::1", "192.168.1.2", "127.0.0.2"):
        with pytest.raises(ValueError, match="127.0.0.1 or 0.0.0.0"):
            CookieSyncEndpoint(host=host, port=0)


def test_post_without_authorization_is_accepted() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            raw = await exchange(endpoint.port, build_request(endpoint.port))
            status, headers, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": True}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"
            assert stub.bodies == [DEFAULT_BODY]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "content_types",
    [
        [],
        ["Content-Type: text/plain"],
        ["Content-Type: application/x-www-form-urlencoded"],
        ["Content-Type: application/json", "Content-Type: application/json"],
    ],
)
def test_post_requires_single_json_content_type(content_types: list[str]) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = replace_header(headers_for(endpoint.port, len(DEFAULT_BODY)), "Content-Type", content_types)
            raw = await exchange(endpoint.port, build_request(endpoint.port, headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400
            assert payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_http_1_0_is_accepted_and_header_names_case_insensitive() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hdrs = [
                f"hOsT: 127.0.0.1:{endpoint.port}",
                "aUtHoRiZaTiOn: Bearer ignored-header-value",
                "cOnTeNt-TyPe: application/json; charset=utf-8",
                f"cOnTeNt-LeNgTh: {len(DEFAULT_BODY)}",
                "X_Custom!~: value",
                "X-Custom!~: second",
            ]
            raw = await exchange(
                endpoint.port,
                build_request(
                    endpoint.port,
                    request_line="POST /cookie-sync HTTP/1.0",
                    headers=hdrs,
                ),
            )
            status, headers, payload = parse_response(raw)
            assert status == 200 and payload["ok"] is True
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status", "result"),
    [
        (
            422,
            CookieSyncResult(
                status=422,
                ok=False,
                error="validation_rejected",
                message="Candidate cookie was rejected during validation.",
            ),
        ),
        (
            503,
            CookieSyncResult(
                status=503,
                ok=False,
                error="validation_unavailable",
                message="Cookie validation is unavailable.",
            ),
        ),
    ],
)
def test_service_error_outcomes_map_to_json(status: int, result: CookieSyncResult) -> None:
    async def scenario() -> None:
        stub = StubService(result)
        async with running_endpoint(stub) as (endpoint, _):
            raw = await exchange(endpoint.port, build_request(endpoint.port))
            got_status, headers, payload = parse_response(raw)
            assert got_status == status
            assert payload == {"ok": False, "error": result.error, "message": result.message}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"
            assert not any(k.startswith("access-control-") for k in headers)

    asyncio.run(scenario())


def test_uncaught_service_exception_is_503_sanitized_and_logged_without_secrets() -> None:
    async def scenario() -> None:
        secret = "c_user=1; xs=newsecret-sync-cookie"
        bearer_secret = "ignored-bearer-leak-value"
        stub = StubService(exc=RuntimeError(f"boom Authorization: Bearer {bearer_secret} {secret}"))
        records: list[Any] = []
        sink_id = loguru_logger.add(records.append, level="DEBUG")
        try:
            async with running_endpoint(stub) as (endpoint, _):
                raw = await exchange(endpoint.port, build_request(endpoint.port))
        finally:
            loguru_logger.remove(sink_id)
        status, headers, payload = parse_response(raw)
        assert status == 503
        assert payload["ok"] is False
        assert payload["error"] == "internal_error"
        assert payload["message"] == "Cookie sync is temporarily unavailable."
        blob = raw.decode("latin-1") + "\n" + "\n".join(r.record["message"] for r in records)
        assert bearer_secret not in blob
        assert "newsecret-sync-cookie" not in blob
        assert "boom" not in blob
        assert "c_user=1" not in blob
        assert headers["content-type"] == "application/json"
        assert headers["connection"] == "close"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "auth_header",
    [
        "Bearer arbitrary-token",
        "Bearer wrong-token",
        "Bearer ",
        "Bearer",
        "Basic dXNlcjpwYXNz",
        "bearer lower-case",
        "tökén-secret",
        "",
    ],
)
def test_authorization_header_is_ignored(auth_header: str) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = headers_for(endpoint.port, len(DEFAULT_BODY)) + [f"Authorization: {auth_header}"]
            raw = await exchange(endpoint.port, build_request(endpoint.port, headers=hs))
            status, headers, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": True}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"
            assert stub.bodies == [DEFAULT_BODY]

    asyncio.run(scenario())


def test_duplicate_and_non_ascii_authorization_are_ignored_without_crashing() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = headers_for(endpoint.port, len(DEFAULT_BODY)) + [
                "Authorization: Bearer first",
                "Authorization: Bearer second",
            ]
            raw = await exchange(endpoint.port, build_request(endpoint.port, headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 200 and payload["ok"] is True

            hs = headers_for(endpoint.port, len(DEFAULT_BODY)) + ["Authorization: Bearer tökén-secret"]
            raw = await exchange(endpoint.port, build_request(endpoint.port, headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 200 and payload["ok"] is True

            raw_bytes = build_request(endpoint.port, headers=hs)
            raw_bytes = raw_bytes.replace("tökén-secret".encode("latin-1"), "tökén-secret".encode())
            raw = await exchange(endpoint.port, raw_bytes)
            status, _, payload = parse_response(raw)
            assert status == 200 and payload["ok"] is True
            assert stub.bodies == [DEFAULT_BODY, DEFAULT_BODY, DEFAULT_BODY]

    asyncio.run(scenario())


def test_authorization_does_not_bypass_transfer_encoding_missing_length_or_body_limit() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            auth = ["Authorization: Bearer wrong"]

            hs = drop_header(headers_for(port, 0), "Content-Length") + auth
            raw = await exchange(port, build_request(port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400 and payload["error"] == "bad_request"

            hs = headers_for(port, 0) + auth + ["Transfer-Encoding: chunked"]
            raw = await exchange(port, build_request(port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400 and payload["error"] == "bad_request"

            hs = replace_header(headers_for(port, 0) + auth, "Content-Length", ["Content-Length: 999999"])
            raw = await exchange(port, build_request(port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 413 and payload["error"] == "body_too_large"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_check_order_between_errors() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            base = headers_for(port, len(DEFAULT_BODY))

            giant = build_request(
                port,
                headers=replace_header(base, "Host", ["Host: bad.example"]),
                extra_headers=[f"X-Fill: {'a' * 20000}"],
            )
            status, _, _ = parse_response(await exchange(port, giant))
            assert status == 413

            hs = replace_header(base, "Host", ["Host: bad.example"])
            raw = build_request(port, request_line="POST /other HTTP/1.1", headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = replace_header(base, "Host", ["Host: bad.example"])
            raw = build_request(port, request_line="POST /cookie-sync?x=1 HTTP/1.1", headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = base + ["Origin: https://evil.example"]
            raw = build_request(port, request_line="POST /other HTTP/1.1", headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = base
            for target in ("/other", "/cookie-sync?x=1", "/cookie-sync/"):
                raw = build_request(port, request_line=f"POST {target} HTTP/1.1", headers=hs)
                status, _, payload = parse_response(await exchange(port, raw))
                assert status == 404
                assert payload["error"] == "not_found"

            raw = build_request(port, request_line="GET /cookie-sync HTTP/1.1", headers=hs)
            status, _, payload = parse_response(await exchange(port, raw))
            assert status == 405
            assert payload["error"] == "method_not_allowed"

            raw = build_request(port, request_line="OPTIONS /cookie-sync HTTP/1.1", headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 405

            raw = build_request(port, request_line="GET /other HTTP/1.1", headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 404

            hs = replace_header(base, "Host", ["Host: bad.example"])
            raw = build_request(port, headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = base + ["Origin: null"]
            raw = build_request(port, headers=hs)
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = drop_header(base, "Content-Length") + ["Transfer-Encoding: chunked"]
            raw = build_request(port, b"", headers=hs)
            status, _, payload = parse_response(await exchange(port, raw))
            assert status == 400 and payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_host_validation_cases() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            base = headers_for(port, len(DEFAULT_BODY))

            raw = build_request(port, headers=drop_header(base, "Host"))
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400

            hs = base + [f"Host: 127.0.0.1:{port}"]
            status, _, _ = parse_response(await exchange(port, build_request(port, headers=hs)))
            assert status == 400

            for host in (
                "localhost",
                f"localhost:{port}",
                f"127.0.0.1:{port + 1}",
                "127.0.0.1:0",
                f"[::1]:{port}",
                "evil.example",
                f"127.0.0.1:{port}, evil.example",
                f"user@127.0.0.1:{port}",
            ):
                hs = replace_header(base, "Host", [f"Host: {host}"])
                status, _, payload = parse_response(await exchange(port, build_request(port, headers=hs)))
                assert status == 400, host
                assert payload["error"] == "bad_request"

            hs = replace_header(base, "Host", ["Host: 127.0.0.1"])
            status, _, _ = parse_response(await exchange(port, build_request(port, headers=hs)))
            assert status == 200

            hs = replace_header(base, "Host", [f"Host: 127.0.0.1:{port}"])
            status, _, _ = parse_response(await exchange(port, build_request(port, headers=hs)))
            assert status == 200
            assert len(stub.bodies) == 2

    asyncio.run(scenario())


def test_origin_validation_cases() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            base = headers_for(port, len(DEFAULT_BODY))

            for origin in (
                "chrome-extension://abcdefghijklmnop",
                "chrome-extension://AbC_123-xyz",
            ):
                raw = build_request(port, headers=base + [f"Origin: {origin}"])
                status, _, _ = parse_response(await exchange(port, raw))
                assert status == 200, origin

            for origin in (
                "",
                "null",
                "https://evil.example",
                "chrome-extension://",
                "chrome-extension://abc/",
                "chrome-extension://abc def",
                "chrome-extension://abc, chrome-extension://def",
                "Chrome-Extension://abc",
                "chrome-extension://abc?x=1",
                "http://chrome-extension://abc",
            ):
                raw = build_request(port, headers=base + [f"Origin: {origin}"])
                status, _, payload = parse_response(await exchange(port, raw))
                assert status == 400, origin
                assert payload["error"] == "bad_request"

            raw = build_request(
                port,
                headers=base + ["Origin: chrome-extension://abc", "Origin: chrome-extension://abc"],
            )
            status, _, _ = parse_response(await exchange(port, raw))
            assert status == 400
            assert len(stub.bodies) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "length_lines",
    [
        [],
        ["Content-Length: 1", "Content-Length: 1"],
        ["Content-Length: 1", "Content-Length: 2"],
        ["Content-Length: "],
        ["Content-Length: -1"],
        ["Content-Length: +1"],
        ["Content-Length: abc"],
        ["Content-Length: 0x10"],
        ["Content-Length: 1 0"],
        ["Content-Length: 1.0"],
        ["Content-Length: １２"],
        ["Content-Length: ٥"],
    ],
)
def test_content_length_invalid_or_duplicate_returns_400(length_lines: list[str]) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = drop_header(headers_for(endpoint.port, 0), "Content-Length") + length_lines
            raw = await direct_exchange(endpoint, build_request(endpoint.port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400, length_lines
            assert payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "te_line",
    ["Transfer-Encoding: chunked", "Transfer-Encoding: identity", "Transfer-Encoding: ", "transfer-encoding: gzip"],
)
def test_transfer_encoding_always_400(te_line: str) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = headers_for(endpoint.port, 0) + [te_line]
            raw = await exchange(endpoint.port, build_request(endpoint.port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400
            assert payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_body_limits_and_pipelined_bytes() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            hs = headers_for(port, 65537)
            raw = await exchange(port, build_request(port, b"", headers=hs), timeout=1.5)
            status, _, payload = parse_response(raw)
            assert status == 413
            assert payload["error"] == "body_too_large"
            assert stub.bodies == []

            hs = headers_for(port, 999999999999999999)
            status, _, _ = parse_response(await exchange(port, build_request(port, b"", headers=hs)))
            assert status == 413

            big_body = b"x" * 65536
            raw = await exchange(port, build_request(port, big_body), timeout=5.0)
            status, _, _ = parse_response(raw)
            assert status == 200
            assert len(stub.bodies) == 1 and len(stub.bodies[0]) == 65536

            stub.bodies.clear()
            pipelined = build_request(
                port,
                b"{}" + b"POST /cookie-sync HTTP/1.1\r\nHost: x\r\n\r\n",
                headers=headers_for(port, 2),
            )
            status, _, payload = parse_response(await direct_exchange(endpoint, pipelined))
            assert status == 400 and payload["error"] == "bad_request"
            assert stub.bodies == []

            pipelined_zero = build_request(port, b"", headers=headers_for(port, 0)) + b"\r\n"
            status, _, _ = parse_response(await direct_exchange(endpoint, pipelined_zero))
            assert status == 400
            assert stub.bodies == []

            long_headers = headers_for(port, len(DEFAULT_BODY)) + [f"X-Pad: {'a' * 5000}"]
            long_pipelined = build_request(port, DEFAULT_BODY + b"GET / HTTP/1.1\r\n\r\n", headers=long_headers)
            status, _, _ = parse_response(await direct_exchange(endpoint, long_pipelined))
            assert status == 400
            assert stub.bodies == []

    asyncio.run(scenario())


def test_header_size_limit_exact_and_over() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port

            def request_with_total_header_size(total: int) -> bytes:
                prefix = (
                    "POST /cookie-sync HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    "Content-Type: application/json\r\n"
                    "Content-Length: 0\r\n"
                    "X-Pad: "
                )
                suffix = "\r\n\r\n"
                pad_len = total - len(prefix.encode("latin-1")) - len(suffix.encode("latin-1"))
                assert pad_len >= 0
                return (prefix + "a" * pad_len + suffix).encode("latin-1")

            exact = request_with_total_header_size(HEADER_LIMIT)
            assert len(exact) == HEADER_LIMIT
            status, _, _ = parse_response(await exchange(port, exact))
            assert status == 200
            assert stub.bodies == [b""]

            over = request_with_total_header_size(HEADER_LIMIT + 1)
            status, _, payload = parse_response(await exchange(port, over))
            assert status == 413
            assert payload["error"] == "headers_too_large"

            overlong_line = (
                "POST /cookie-sync HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "X-Long: " + "a" * 20000 + "\r\n\r\n"
            ).encode("latin-1")
            status, _, payload = parse_response(await exchange(port, overlong_line, timeout=5.0))
            assert status == 413
            assert payload["error"] == "headers_too_large"
            assert len(stub.bodies) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "raw_request",
    [
        b"POST /cookie-sync HTTP/1.1\nHost: 127.0.0.1\nContent-Length: 0\n\n",
        b"POST /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\nContent-Length: 0\r\n\r\n",
        b"POST /cookie-sync HTTP/1.1\rHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync HTTP/1.1 extra\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST  /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b" POST /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST\t/cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync HTTP/2.0\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync HTTP/1.2\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync http/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync HTTPS/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST http://127.0.0.1/cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST * HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST //127.0.0.1/cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST cookie-sync HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"POST /cookie-sync HTTP/1.1 extra\r\nHost: 127.0.0.1\r\n\r\n",
    ],
)
def test_framing_request_line_rejections(raw_request: bytes) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            data = raw_request.replace(b"127.0.0.1", f"127.0.0.1:{endpoint.port}".encode("ascii"))
            raw = await direct_exchange(endpoint, data)
            status, headers, payload = parse_response(raw)
            assert status == 400
            assert payload["error"] == "bad_request"
            assert headers["connection"] == "close"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_framing_header_rejections() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            base = headers_for(port, len(DEFAULT_BODY))

            bad_header_sets: list[list[str]] = [
                ["X-Test: one", " continued"] + base,
                [" X-Bad: leading"] + base,
                ["Bad Header: x"] + base,
                ["Bad@Header: x"] + base,
                [": value"] + base,
                ["Header : value"] + base,
                ["NoColon"] + base,
                ["Bad(Header): x"] + base,
                ["X-Ctl: a\x01b"] + base,
                ["X-Ctl: a\x00b"] + base,
                ["X-Ctl: a\x7fb"] + base,
                ["X-Ctl: a\tb"] + base,
            ]
            for hs in bad_header_sets:
                raw = await direct_exchange(endpoint, build_request(port, headers=hs))
                status, headers, payload = parse_response(raw)
                assert status == 400, hs
                assert payload["error"] == "bad_request"
                assert headers["connection"] == "close"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_framing_edge_cases_over_real_loopback() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            host = f"Host: 127.0.0.1:{port}"
            request_lines = [
                "POST /cookie-sync",
                "POST /cookie-sync HTTP/1.1 extra",
                "POST /cookie-sync HTTP/2.0",
                "POST /cookie-sync HTTP/1.2",
                "POST /cookie-sync HTTPS/1.1",
                f"POST http://127.0.0.1:{port}/cookie-sync HTTP/1.1",
                "POST * HTTP/1.1",
                "POST //127.0.0.1/cookie-sync HTTP/1.1",
            ]
            for request_line in request_lines:
                raw = await exchange(port, (f"{request_line}\r\n{host}\r\n\r\n").encode("latin-1"))
                status, _, payload = parse_response(raw)
                assert status == 400, request_line
                assert payload["error"] == "bad_request"

            base = headers_for(port, 0)
            for bad_header in [
                "Bad@Header: x",
                "Header : value",
                "Bad(Header): x",
                "X-Ctl: a\tb",
                " X-Bad: leading",
            ]:
                raw = await exchange(port, build_request(port, b"", headers=base + [bad_header]))
                status, _, payload = parse_response(raw)
                assert status == 400, bad_header
                assert payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "length_lines",
    [
        [],
        ["Content-Length: 1", "Content-Length: 1"],
        ["Content-Length: 1", "Content-Length: 2"],
        ["Content-Length: "],
    ],
)
def test_missing_or_duplicate_content_length_over_real_loopback(length_lines: list[str]) -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            hs = drop_header(headers_for(endpoint.port, 0), "Content-Length") + length_lines
            raw = await exchange(endpoint.port, build_request(endpoint.port, b"", headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 400
            assert payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_zero_byte_eof_is_silent_and_server_stays_healthy() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            reader, writer = await asyncio.open_connection("127.0.0.1", endpoint.port)
            writer.write_eof()
            async with asyncio.timeout(2):
                data = await reader.read(4096)
            assert data == b""
            writer.close()

            raw = await exchange(endpoint.port, build_request(endpoint.port))
            status, _, _ = parse_response(raw)
            assert status == 200
            assert len(stub.bodies) == 1

    asyncio.run(scenario())


def test_truncated_eof_mid_header_and_mid_body_return_400() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            partial_header = b"POST /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1"
            status, _, payload = parse_response(await direct_exchange(endpoint, partial_header))
            assert status == 400 and payload["error"] == "bad_request"

            hs = headers_for(port, 10)
            partial_body = build_request(port, b"abc", headers=hs)
            status, _, payload = parse_response(await direct_exchange(endpoint, partial_body))
            assert status == 400 and payload["error"] == "bad_request"
            assert stub.bodies == []

    asyncio.run(scenario())


def test_read_timeouts_silently_close_without_408(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module

        monkeypatch.setattr(cookie_sync_module, "READ_TIMEOUT", 0.15)
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"POST /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1")
            await writer.drain()
            async with asyncio.timeout(2):
                data = await reader.read(4096)
            assert data == b""
            writer.close()

            hs = headers_for(port, 10)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(build_request(port, b"ab", headers=hs))
            await writer.drain()
            async with asyncio.timeout(2):
                data = await reader.read(4096)
            assert data == b""
            writer.close()
            assert stub.bodies == []

            raw = await exchange(port, build_request(port))
            status, _, _ = parse_response(raw)
            assert status == 200

    asyncio.run(scenario())


def test_early_errors_close_gracefully_on_windows_loopback_with_unread_body() -> None:
    async def scenario() -> None:
        async with running_endpoint() as (endpoint, stub):
            port = endpoint.port
            body = b'{"platform":"facebook","cookies":"' + b"x" * 100 + b'"}'
            hs = replace_header(headers_for(port, len(body)), "Host", ["Host: bad.example"])
            raw = await exchange(port, build_request(port, body, headers=hs), timeout=3.0)
            status, _, payload = parse_response(raw)
            assert status == 400 and payload["error"] == "bad_request"
            assert stub.bodies == []

            overlong = (
                "POST /cookie-sync HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "X-Fill: " + "b" * 30000 + "\r\n\r\n"
            ).encode("latin-1")
            raw = await exchange(port, overlong, timeout=5.0)
            status, _, payload = parse_response(raw)
            assert status == 413 and payload["error"] == "headers_too_large"

    asyncio.run(scenario())


def test_early_response_calls_write_eof_drain_and_one_bounded_read() -> None:
    async def scenario() -> None:
        class FakeWriter:
            def __init__(self) -> None:
                self.closed = False
                self.eof = False
                self.drains = 0
                self.data = b""

            def write(self, data: bytes) -> None:
                self.data += data

            async def drain(self) -> None:
                self.drains += 1

            def is_closing(self) -> bool:
                return self.closed

            def can_write_eof(self) -> bool:
                return True

            def write_eof(self) -> None:
                self.eof = True

            def close(self) -> None:
                self.closed = True

        class FakeReader:
            def __init__(self) -> None:
                self.reads: list[int] = []

            async def read(self, n: int) -> bytes:
                self.reads.append(n)
                await asyncio.sleep(5)
                return b""

        endpoint = CookieSyncEndpoint("127.0.0.1", 0, StubService())
        writer = FakeWriter()
        reader = FakeReader()
        await endpoint._send_json(
            writer,  # type: ignore[arg-type]
            reader,  # type: ignore[arg-type]
            413,
            {"ok": False, "error": "body_too_large", "message": "Request body is too large."},
            early=True,
        )
        assert writer.data.startswith(b"HTTP/1.1 413 Payload Too Large\r\n")
        assert writer.eof is True
        assert writer.drains >= 2
        assert reader.reads == [4096]

    asyncio.run(scenario())


def test_endpoint_stop_closes_listener_and_active_connections_idempotently() -> None:
    async def scenario() -> None:
        stub = StubService()
        endpoint = CookieSyncEndpoint("127.0.0.1", 0, stub)
        await endpoint.start()
        port = endpoint.port

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"POST /cookie-sync HTTP/1.1\r\nHost: 127.0.0.1")
        await writer.drain()
        await asyncio.sleep(0.05)

        await asyncio.wait_for(endpoint.stop(), 2.0)
        async with asyncio.timeout(1.0):
            assert await reader.read(4096) == b""
        writer.close()

        with pytest.raises(OSError):
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
        await asyncio.wait_for(endpoint.stop(), 1.0)

    asyncio.run(scenario())


def test_request_logs_never_contain_authorization_cookie_or_body_values() -> None:
    async def scenario() -> None:
        bearer_secret = "ignored-bearer-secret"
        cookie = "c_user=987654; xs=super-secret-cookie-value"
        body = json.dumps({"platform": "facebook", "cookies": cookie}).encode()
        records: list[Any] = []
        sink_id = loguru_logger.add(records.append, level="DEBUG")
        try:
            async with running_endpoint() as (endpoint, stub):
                port = endpoint.port
                hs = headers_for(port, len(body)) + [f"Authorization: Bearer {bearer_secret}"]
                raw = await exchange(port, build_request(port, body, headers=hs))
                assert parse_response(raw)[0] == 200
                bad_body = b"not-json-secret-value"
                stub.result = CookieSyncResult(
                    status=400, ok=False, error="invalid_json", message="Request body must be valid JSON."
                )
                raw = await exchange(port, build_request(port, bad_body))
                assert parse_response(raw)[0] == 400
        finally:
            loguru_logger.remove(sink_id)
        logged = "\n".join(r.record["message"] for r in records)
        for secret in (
            bearer_secret,
            "super-secret-cookie-value",
            "987654",
            "not-json-secret-value",
        ):
            assert secret not in logged

    asyncio.run(scenario())


def test_manual_request_facebook_replacement_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module
        import services.platform_config as platform_config_module

        old_cookie = "c_user=100000000000001; xs=old-browser-cookie"
        normalized = "c_user=100000000000001; datr=keep; xs=new-browser-cookie"
        seed_yaml = (
            "default_parser_proxies:\n"
            "- http://default.example:8080\n"
            "platforms:\n"
            "  facebook:\n"
            "    disable_parser_proxy: true\n"
            "    parser_proxies:\n"
            "    - http://fb-proxy.example:8080\n"
            "    downloader_proxies:\n"
            "    - socks5://fb-dl.example:1080\n"
            "    cookies:\n"
            f"    - '{old_cookie}'\n"
            "  threads:\n"
            "    cookies:\n"
            "    - sessionid=threads-old\n"
            "  tiktok:\n"
            "    cookies:\n"
            "    - tiktok=keepme\n"
        )
        pl_file = tmp_path / "platform_config.yaml"
        pl_file.write_text(seed_yaml, encoding="utf-8")
        access_file = tmp_path / "access.yaml"
        access_file.write_text("allowed_user_ids:\n- 10\n", encoding="utf-8")
        access_before = access_file.read_bytes()

        config = PlatformsConfig.parse_text(seed_yaml)
        health = CookieHealth()
        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)

        class FakeParseService:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str, bool]] = []

            def classify(self, text: str) -> Platform | None:
                return Platform.FACEBOOK if text == FB_URL else None

            async def test_cookie(self, url: str, cookie: str, *, record_health: bool = True) -> None:
                self.calls.append((url, cookie, record_health))

        parse = FakeParseService()
        settings = BotSettings(  # type: ignore[call-arg]
            bot_token="123:placeholder",
            api_id="123",
            api_hash="abc",
            data_path=tmp_path / "data",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
            cookie_sync_test_urls={"facebook": FB_URL},
            _env_file=None,
        )
        service = CookieSyncService(
            parse_service=parse,
            config_service=PlatformConfigService(),
            health=health,
            settings=settings,
            config=config,
        )
        endpoint = CookieSyncEndpoint("127.0.0.1", 0, service)
        await endpoint.start()
        try:
            port = endpoint.port
            raw_candidate = "xs=new-browser-cookie; datr=keep; c_user=100000000000001"
            body = json.dumps({"platform": "facebook", "cookies": raw_candidate}).encode()
            hs = [
                f"Host: 127.0.0.1:{port}",
                "Content-Type: application/json",
                f"Content-Length: {len(body)}",
                "Origin: chrome-extension://abcdefghijklmnop",
            ]
            raw = await exchange(port, build_request(port, body, headers=hs))
            status, headers, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": True}
            assert headers["content-type"] == "application/json"
            assert headers["connection"] == "close"
            assert parse.calls == [(FB_URL, normalized, False)]
            saved = PlatformsConfig.parse_text(pl_file.read_text(encoding="utf-8"))
            assert [c.get_secret_value() for c in saved.platforms["facebook"].cookies or []] == [normalized]
            assert saved.platforms["facebook"].disable_parser_proxy is True
            assert [url_str(u) for u in saved.platforms["facebook"].parser_proxies or []] == [
                "http://fb-proxy.example:8080"
            ]
            assert [url_str(u) for u in saved.platforms["facebook"].downloader_proxies or []] == [
                "socks5://fb-dl.example:1080"
            ]
            assert [c.get_secret_value() for c in saved.platforms["threads"].cookies or []] == [
                "sessionid=threads-old"
            ]
            assert [c.get_secret_value() for c in saved.platforms["tiktok"].cookies or []] == ["tiktok=keepme"]
            assert access_file.read_bytes() == access_before
            assert health.last_failed_url("facebook") is None
            stat = health.get(normalized)
            assert stat is not None and stat.fail_streak == 0

            written = pl_file.read_text(encoding="utf-8")
            raw = await exchange(port, build_request(port, body, headers=hs))
            status, _, payload = parse_response(raw)
            assert status == 200
            assert payload == {"ok": True, "platform": "facebook", "changed": False}
            assert len(parse.calls) == 1
            assert pl_file.read_text(encoding="utf-8") == written
        finally:
            await endpoint.stop()

    asyncio.run(scenario())


def test_manual_request_rejected_candidate_returns_422_and_leaves_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        import services.cookie_sync as cookie_sync_module
        import services.platform_config as platform_config_module

        seed_yaml = "platforms:\n  facebook:\n    cookies:\n    - c_user=1; xs=old\n"
        pl_file = tmp_path / "platform_config.yaml"
        pl_file.write_text(seed_yaml, encoding="utf-8")
        before = pl_file.read_bytes()
        config = PlatformsConfig.parse_text(seed_yaml)
        health = CookieHealth()
        monkeypatch.setattr(platform_config_module, "PLATFORM_CONFIG_FILE", pl_file)
        monkeypatch.setattr(platform_config_module, "pl_cfg", config)
        monkeypatch.setattr(platform_config_module, "cookie_health", health)
        monkeypatch.setattr(cookie_sync_module, "pl_cfg", config)

        class RejectingParseService:
            def classify(self, text: str) -> Platform | None:
                return Platform.FACEBOOK

            async def test_cookie(self, url: str, cookie: str, *, record_health: bool = True) -> None:
                raise ParseError("deleted post")

        settings = BotSettings(  # type: ignore[call-arg]
            bot_token="123:placeholder",
            api_id="123",
            api_hash="abc",
            data_path=tmp_path / "data",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
            cookie_sync_test_urls={"facebook": FB_URL},
            _env_file=None,
        )
        service = CookieSyncService(
            parse_service=RejectingParseService(),
            config_service=PlatformConfigService(),
            health=health,
            settings=settings,
            config=config,
        )
        endpoint = CookieSyncEndpoint("127.0.0.1", 0, service)
        await endpoint.start()
        try:
            body = json.dumps(
                {"platform": "facebook", "cookies": "c_user=1; xs=new-cookie-secret"}
            ).encode()
            raw = await exchange(endpoint.port, build_request(endpoint.port, body))
            status, _, payload = parse_response(raw)
            assert status == 422
            assert payload["ok"] is False
            raw_text = raw.decode("latin-1")
            assert "new-cookie-secret" not in raw_text
            assert "xs=old" not in raw_text
            assert "c_user=1" not in raw_text
            assert pl_file.read_bytes() == before
            assert health.get("c_user=1; xs=new-cookie-secret") is None
        finally:
            await endpoint.stop()

    asyncio.run(scenario())


def test_cookie_sync_endpoint_awaits_writer_wait_closed_and_suppresses_errors() -> None:
    async def scenario() -> None:
        class TrackingTransport:
            def __init__(self, *, fail_abort: bool = False) -> None:
                self.aborted = False
                self._fail_abort = fail_abort

            def abort(self) -> None:
                self.aborted = True
                if self._fail_abort:
                    raise RuntimeError("abort boom")

        class TrackingWriter:
            def __init__(
                self,
                *,
                error: Exception | None = None,
                hang: bool = False,
                transport: TrackingTransport | None = None,
            ) -> None:
                self.closed = False
                self.waited = False
                self._error = error
                self._hang = hang
                self.transport = transport

            def close(self) -> None:
                self.closed = True

            async def wait_closed(self) -> None:
                self.waited = True
                if self._error is not None:
                    raise self._error
                if self._hang:
                    await asyncio.sleep(5)

        class EmptyReader:
            async def read(self, _n: int) -> bytes:
                return b""

        endpoint = CookieSyncEndpoint("127.0.0.1", 0, StubService())
        w_ok = TrackingWriter()
        await endpoint._handle_client(EmptyReader(), w_ok)  # type: ignore[arg-type]
        assert w_ok.closed is True and w_ok.waited is True

        w_err = TrackingWriter(error=ConnectionResetError("peer reset"))
        await endpoint._handle_client(EmptyReader(), w_err)  # type: ignore[arg-type]
        assert w_err.closed is True and w_err.waited is True

        w_rt = TrackingWriter(error=RuntimeError("loop closed"))
        await endpoint._close_writer_async(w_rt, timeout=0.05)  # type: ignore[arg-type]
        assert w_rt.closed is True and w_rt.waited is True

        t_hang = TrackingTransport()
        w_hang = TrackingWriter(hang=True, transport=t_hang)
        await endpoint._close_writer_async(w_hang, timeout=0.05)  # type: ignore[arg-type]
        assert w_hang.closed is True and w_hang.waited is True
        assert t_hang.aborted is True

        t_fail = TrackingTransport(fail_abort=True)
        w_hang_fail = TrackingWriter(hang=True, transport=t_fail)
        await endpoint._close_writer_async(w_hang_fail, timeout=0.05)  # type: ignore[arg-type]
        assert t_fail.aborted is True

        w_stop = TrackingWriter(error=OSError("broken pipe"))
        endpoint._writers.add(w_stop)  # type: ignore[arg-type]
        await endpoint.stop()
        assert w_stop.closed is True and w_stop.waited is True

    asyncio.run(scenario())
