from __future__ import annotations

import asyncio

import pytest
from parsehub.errors import LoginRequiredError, ParseError

from services.threads_session import (
    THREADS_ACTIVITY_URL,
    ThreadsProbeResponse,
    has_authenticated_threads_viewer,
    probe_threads_session,
)


def test_has_authenticated_threads_viewer_markers() -> None:
    assert has_authenticated_threads_viewer('{"NON_FACEBOOK_USER_ID":"123456"}') is True
    assert has_authenticated_threads_viewer('{"viewer":{"id":"98765"}}') is True
    assert has_authenticated_threads_viewer('{"NON_FACEBOOK_USER_ID":"0"}') is False
    assert has_authenticated_threads_viewer('{"NON_FACEBOOK_USER_ID":"123456","is_logged_in":false}') is False
    assert has_authenticated_threads_viewer("<html>anonymous</html>") is False
    assert has_authenticated_threads_viewer("") is False


def test_probe_threads_session_states_and_redirects() -> None:
    async def ok_fetch(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(200, url, None, '{"NON_FACEBOOK_USER_ID":"123456"}')

    assert asyncio.run(probe_threads_session("sessionid=s; ds_user_id=1", fetcher=ok_fetch)) is True

    async def anon_fetch(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(200, url, None, '{"NON_FACEBOOK_USER_ID":"0"}')

    assert asyncio.run(probe_threads_session("sessionid=s; ds_user_id=1", fetcher=anon_fetch)) is False

    async def login_redirect(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(302, url, "https://www.threads.com/login?next=/activity", "")

    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_threads_session("sessionid=s", fetcher=login_redirect))

    async def root_redirect(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(302, url, "https://www.threads.com/#", "")

    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_threads_session("sessionid=s", fetcher=root_redirect))

    async def unauth_status(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(403, url, None, "")

    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_threads_session("sessionid=s", fetcher=unauth_status))

    async def rate_limited(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(429, url, None, "")

    with pytest.raises(ParseError):
        asyncio.run(probe_threads_session("sessionid=s", fetcher=rate_limited))

    async def evil_redirect(url: str, cookie: str, proxy: str | None) -> ThreadsProbeResponse:
        return ThreadsProbeResponse(302, url, "https://evil.example/activity", "")

    with pytest.raises(ParseError):
        asyncio.run(probe_threads_session("sessionid=s", fetcher=evil_redirect))

    with pytest.raises(LoginRequiredError):
        asyncio.run(probe_threads_session("", fetcher=ok_fetch))

    with pytest.raises(ParseError):
        asyncio.run(probe_threads_session("sessionid=s", url="https://evil.example/activity", fetcher=ok_fetch))

    assert THREADS_ACTIVITY_URL == "https://www.threads.com/activity"
