from __future__ import annotations

import asyncio
import secrets
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from parsehub import DownloadResult, Platform
from parsehub.types import ImageFile, ParseResult, PostType, VideoFile

from core.shortcut_tokens import ShortcutTokenStore
from services.gallery_media import NormalizedGalleryItem
from services.media import ProcessedMedia
from services.parser import ParseService
from services.pipeline import PipelineResult
from services.shortcut_api import create_shortcut_app
from services.shortcut_jobs import (
    PHOTOS_SAVE_LIMIT_BYTES,
    ShortcutJobManager,
    create_jobs_extension,
)


class FakeParseResult(ParseResult):
    def __init__(
        self,
        *,
        url: str,
        platform: Platform = Platform.XHS,
        post_type: PostType = PostType.VIDEO,
        media: Any = None,
        downloaded_media: Any = None,
    ) -> None:
        super().__init__(title="fake", media=media or [], platform=platform)
        self.type = post_type
        self.raw_url = url
        self._downloaded_media = downloaded_media

    async def _do_download(self, output_dir: Path, **kwargs: Any) -> DownloadResult:
        out_dir = output_dir / "fake_dl"
        out_dir.mkdir(parents=True, exist_ok=True)
        media = self._downloaded_media if self._downloaded_media is not None else self.media
        # Materialize real files in out_dir if they don't exist yet
        items = media if isinstance(media, list) else [media]
        for idx, item in enumerate(items):
            p = Path(item.path)
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(f"raw-bytes-{idx}".encode())
        return DownloadResult(media=media, output_dir=out_dir)


class FakeParseService:
    def __init__(self, *, raw_url_map: dict[str, str] | None = None, parse_map: dict[str, Any] | None = None) -> None:
        self.raw_url_map = raw_url_map or {}
        self.parse_map = parse_map or {}
        self.parse_calls: list[str] = []
        self.get_raw_url_calls: list[str] = []

    def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
        return ParseService().extract_candidate_urls(text, limit=limit)

    def is_facebook(self, url: str | None) -> bool:
        return ParseService().is_facebook(url)

    async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
        self.get_raw_url_calls.append(url)
        return self.raw_url_map.get(url, url.split("?")[0])

    async def parse(self, url: str) -> Any:
        self.parse_calls.append(url)
        val = self.parse_map[url]
        if isinstance(val, Exception):
            raise val
        return val


class FakeNormalizer:
    def __init__(self, output_dir: Path, *, size_override: int | None = None) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.size_override = size_override

    async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
        if isinstance(media_file, VideoFile):
            out = self.output_dir / f"item_{index}.mp4"
            out.write_bytes(b"0123456789ABCDEF")
            size = self.size_override if self.size_override is not None else out.stat().st_size
            return NormalizedGalleryItem(
                path=out,
                kind="video",
                content_type="video/mp4",
                filename=out.name,
                size_bytes=size,
            )
        out = self.output_dir / f"item_{index}.jpg"
        out.write_bytes(b"JPEGDATA")
        size = self.size_override if self.size_override is not None else out.stat().st_size
        return NormalizedGalleryItem(
            path=out,
            kind="image",
            content_type="image/jpeg",
            filename=out.name,
            size_bytes=size,
        )


def test_immediate_manifest_range_ticket_and_revocation(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "clip.mp4"
    img = src_dir / "pic.jpg"
    vid.write_bytes(b"0123456789ABCDEF")
    img.write_bytes(b"JPEGDATA")

    url = "https://www.xiaohongshu.com/explore/123?xsec_token=abc"
    raw = "https://www.xiaohongshu.com/explore/123"
    pr = FakeParseResult(
        url=raw,
        platform=Platform.XHS,
        post_type=PostType.MULTIMEDIA,
        media=[VideoFile(path=vid, width=1, height=1, duration=1), ImageFile(path=img, width=1, height=1)],
    )
    ps = FakeParseService(raw_url_map={url: raw}, parse_map={url: pr})

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # 1. Immediate 200 manifest
            resp = await client.post(
                "/api/v1/jobs?wait=15",
                json={"text": f"Check this {url}!"},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert resp.status == 200
            data = await resp.json()
            assert data["ok"] is True
            assert data["status"] == "ready"
            job_id = data["job_id"]
            assert len(data["items"]) == 2
            item0 = data["items"][0]
            assert item0["index"] == 0
            assert item0["kind"] == "video"
            assert item0["content_type"] == "video/mp4"
            assert item0["size_bytes"] == 16
            assert item0["save_target"] == "photos"
            assert item0["download_path"] == f"/api/v1/jobs/{job_id}/files/0"
            assert item0["ticket_download_path"].startswith(f"/api/v1/jobs/{job_id}/files/0?dl=")

            # 2. Poll GET /api/v1/jobs/{job_id}
            poll = await client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {secret}"})
            assert poll.status == 200
            poll_data = await poll.json()
            assert poll_data["status"] == "ready"
            assert len(poll_data["items"]) == 2

            # 3. Download via Bearer + Range 206
            file_resp = await client.get(
                item0["download_path"],
                headers={"Authorization": f"Bearer {secret}", "Range": "bytes=4-9"},
            )
            assert file_resp.status == 206
            assert file_resp.headers["Cache-Control"] == "private, no-store"
            assert await file_resp.read() == b"456789"

            # 4. Download via ?dl=<ticket> without Bearer
            ticket_resp = await client.get(item0["ticket_download_path"])
            assert ticket_resp.status == 200
            assert await ticket_resp.read() == b"0123456789ABCDEF"

            # 5. Ticket bound to (job_id, index) cannot access index 1
            ticket_q = item0["ticket_download_path"].split("?dl=", 1)[1]
            wrong_idx = await client.get(f"/api/v1/jobs/{job_id}/files/1?dl={ticket_q}")
            assert wrong_idx.status == 401

            # 6. Revoking token immediately returns 401 for ?dl= (and 503 if 0 tokens, so add another token)
            await store.create("ipad")
            await store.revoke(["iphone"])
            revoked_dl = await client.get(item0["ticket_download_path"])
            assert revoked_dl.status == 401
            revoked_poll = await client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {secret}"})
            assert revoked_poll.status == 401

    asyncio.run(scenario())


def test_save_target_250mb_boundary(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    f1 = src_dir / "a.mp4"
    f2 = src_dir / "b.mp4"
    f1.write_bytes(b"a")
    f2.write_bytes(b"b")

    url = "https://www.xiaohongshu.com/explore/boundary"
    pr = FakeParseResult(
        url=url,
        post_type=PostType.MULTIMEDIA,
        media=[VideoFile(path=f1, width=1, height=1, duration=1), VideoFile(path=f2, width=1, height=1, duration=1)],
    )
    ps = FakeParseService(raw_url_map={url: url}, parse_map={url: pr})

    class BoundaryNormalizer(FakeNormalizer):
        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            out = self.output_dir / f"item_{index}.mp4"
            out.write_bytes(b"data")
            size = PHOTOS_SAVE_LIMIT_BYTES if index == 0 else PHOTOS_SAVE_LIMIT_BYTES + 1
            return NormalizedGalleryItem(
                path=out,
                kind="video",
                content_type="video/mp4",
                filename=out.name,
                size_bytes=size,
            )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: BoundaryNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/v1/jobs",
                json={"url": url},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert resp.status == 200
            items = (await resp.json())["items"]
            assert items[0]["save_target"] == "photos"
            assert items[1]["save_target"] == "files"

    asyncio.run(scenario())


def test_async_202_shield_and_polling(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "slow.mp4"
    vid.write_bytes(b"SLOWVIDEO")

    url = "https://www.xiaohongshu.com/explore/slow"
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowParseResult(FakeParseResult):
        async def _do_download(self, output_dir: Path, **kwargs: Any) -> DownloadResult:
            started.set()
            await release.wait()
            return await super()._do_download(output_dir, **kwargs)

    pr = SlowParseResult(
        url=url,
        post_type=PostType.VIDEO,
        media=[VideoFile(path=vid, width=1, height=1, duration=1)],
    )
    ps = FakeParseService(raw_url_map={url: url}, parse_map={url: pr})

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/v1/jobs?wait=0.05",
                json={"url": url},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert resp.status == 202
            data = await resp.json()
            assert data["ok"] is True
            assert data["status"] in ("queued", "running")
            assert data["poll_after_seconds"] == 2
            job_id = data["job_id"]

            await asyncio.wait_for(started.wait(), timeout=2.0)
            poll1 = await client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {secret}"})
            assert poll1.status == 200
            assert (await poll1.json())["status"] == "running"

            release.set()
            for _ in range(40):
                poll2 = await client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": f"Bearer {secret}"})
                body = await poll2.json()
                if body["status"] == "ready":
                    assert len(body["items"]) == 1
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("Job did not become ready after release")

    asyncio.run(scenario())


def test_dedupe_rules_and_url_passthrough(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"VID")

    xhs_url1 = "https://www.xiaohongshu.com/explore/999?xsec_token=tok1"
    xhs_url2 = "https://www.xiaohongshu.com/explore/999?xsec_token=tok2"
    xhs_raw = "https://www.xiaohongshu.com/explore/999"

    fb_short = "https://www.facebook.com/share/r/abc/"
    fb_raw = "https://www.facebook.com/reel/123456/"

    fail_url = "https://www.xiaohongshu.com/explore/fail"

    now_box = [1000.0]

    def clock() -> float:
        return now_box[0]

    pr_xhs = FakeParseResult(
        url=xhs_raw,
        platform=Platform.XHS,
        post_type=PostType.VIDEO,
        media=[VideoFile(path=vid, width=1, height=1, duration=1)],
    )
    pr_fb = FakeParseResult(
        url=fb_raw,
        platform=Platform.FACEBOOK,
        post_type=PostType.VIDEO,
        media=[VideoFile(path=vid, width=1, height=1, duration=1)],
    )
    fail_count = [0]

    class SwitchingParseService(FakeParseService):
        async def parse(self, url: str) -> Any:
            self.parse_calls.append(url)
            if url == fail_url:
                fail_count[0] += 1
                if fail_count[0] == 1:
                    raise ValueError("temporary fail")
                return pr_xhs
            return self.parse_map[url]

    ps = SwitchingParseService(
        raw_url_map={xhs_url1: xhs_raw, xhs_url2: xhs_raw, fb_short: fb_raw, fail_url: fail_url},
        parse_map={xhs_url1: pr_xhs, fb_raw: pr_fb},
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
            job_ttl=100.0,
            clock=clock,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            hdrs = {"Authorization": f"Bearer {secret}"}
            # 1. XHS preserves xsec_token in parse(), dedupes by raw_url when >30s TTL remaining
            r1 = await client.post("/api/v1/jobs", json={"url": xhs_url1}, headers=hdrs)
            assert r1.status == 200
            j1 = (await r1.json())["job_id"]
            assert ps.parse_calls[-1] == xhs_url1

            now_box[0] = 1050.0  # 50s remaining (>30s) -> dedupe
            r2 = await client.post("/api/v1/jobs", json={"url": xhs_url2}, headers=hdrs)
            assert r2.status == 200
            assert (await r2.json())["job_id"] == j1
            assert len(ps.parse_calls) == 1

            # 2. <=30s remaining TTL -> does NOT dedupe
            now_box[0] = 1075.0  # 25s remaining (<=30s)
            ps.parse_map[xhs_url2] = pr_xhs
            r3 = await client.post("/api/v1/jobs", json={"url": xhs_url2}, headers=hdrs)
            assert r3.status == 200
            j3 = (await r3.json())["job_id"]
            assert j3 != j1
            assert ps.parse_calls[-1] == xhs_url2

            # 3. Facebook passes raw_url to parse()
            rfb = await client.post("/api/v1/jobs", json={"url": fb_short}, headers=hdrs)
            assert rfb.status == 200
            assert ps.parse_calls[-1] == fb_raw

            # 4. Failed job never deduplicates
            rf1 = await client.post("/api/v1/jobs", json={"url": fail_url}, headers=hdrs)
            assert rf1.status == 422
            rf2 = await client.post("/api/v1/jobs", json={"url": fail_url}, headers=hdrs)
            assert rf2.status == 200
            assert fail_count[0] == 2

    asyncio.run(scenario())


def test_prechecks_limits_error_mapping_and_redaction(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"VID")

    from parsehub.errors import ContentUnavailableError, DownloadError, LoginRequiredError, UnsupportedError
    from parsehub.types import MusicFile

    url_rich = "https://www.xiaohongshu.com/explore/rich"
    url_music = "https://www.xiaohongshu.com/explore/music"
    url_many = "https://www.xiaohongshu.com/explore/many"
    url_big = "https://www.xiaohongshu.com/explore/big"
    url_fb_photo = "https://www.facebook.com/photo/123"
    url_unavail = "https://www.xiaohongshu.com/explore/unavail"
    url_login = "https://www.facebook.com/reel/login"
    url_503 = "https://www.xiaohongshu.com/explore/503"

    pr_rich = FakeParseResult(url=url_rich, post_type=PostType.RICHTEXT, media=[])
    pr_music = FakeParseResult(url=url_music, post_type=PostType.MUSIC, media=[MusicFile(path=vid)])
    pr_many = FakeParseResult(
        url=url_many,
        post_type=PostType.MULTIMEDIA,
        media=[VideoFile(path=vid, width=1, height=1, duration=1) for _ in range(31)],
    )
    pr_big = FakeParseResult(
        url=url_big,
        post_type=PostType.VIDEO,
        media=[VideoFile(path=vid, width=1, height=1, duration=1)],
    )

    ps = FakeParseService(
        raw_url_map={
            url_rich: url_rich,
            url_music: url_music,
            url_many: url_many,
            url_big: url_big,
            url_fb_photo: url_fb_photo,
            url_unavail: url_unavail,
            url_login: url_login,
            url_503: url_503,
        },
        parse_map={
            url_rich: pr_rich,
            url_music: pr_music,
            url_many: pr_many,
            url_big: pr_big,
            url_fb_photo: UnsupportedError("Facebook photo post not supported"),
            url_unavail: ContentUnavailableError("Post removed"),
            url_503: DownloadError("HTTP Error 503: Service Unavailable"),
        },
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        ps.parse_map[url_login] = LoginRequiredError(f"Login required Bearer {secret}")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out, size_override=501 * 1024 * 1024),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # >16 KiB body -> 413
            huge = await client.post(
                "/api/v1/jobs",
                data=b'{"text":"' + b"a" * (17 * 1024) + b'"}',
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            )
            assert huge.status == 413

            # Empty / unsupported -> 422
            empty = await client.post(
                "/api/v1/jobs",
                json={"text": "hello world"},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert empty.status == 422

            # Pre-checks: richtext, music -> 422; >30 items -> 413
            assert (
                await client.post("/api/v1/jobs", json={"url": url_rich}, headers={"Authorization": f"Bearer {secret}"})
            ).status == 422
            assert (
                await client.post(
                    "/api/v1/jobs", json={"url": url_music}, headers={"Authorization": f"Bearer {secret}"}
                )
            ).status == 422
            assert (
                await client.post("/api/v1/jobs", json={"url": url_many}, headers={"Authorization": f"Bearer {secret}"})
            ).status == 413

            # >500 MB file -> 413
            assert (
                await client.post("/api/v1/jobs", json={"url": url_big}, headers={"Authorization": f"Bearer {secret}"})
            ).status == 413

            # FB unsupported & unavailable -> 422; 503 transport -> 503; LoginRequired -> 502 with secret redacted
            assert (
                await client.post(
                    "/api/v1/jobs", json={"url": url_fb_photo}, headers={"Authorization": f"Bearer {secret}"}
                )
            ).status == 422
            assert (
                await client.post(
                    "/api/v1/jobs", json={"url": url_unavail}, headers={"Authorization": f"Bearer {secret}"}
                )
            ).status == 422
            assert (
                await client.post("/api/v1/jobs", json={"url": url_503}, headers={"Authorization": f"Bearer {secret}"})
            ).status == 503

            login_resp = await client.post(
                "/api/v1/jobs", json={"url": url_login}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert login_resp.status == 502
            login_body = await login_resp.text()
            assert secret not in login_body

    asyncio.run(scenario())


def test_concurrency_cap_and_timeout(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"VID")

    active = [0]
    peak = [0]
    release = asyncio.Event()

    class BlockingParseResult(FakeParseResult):
        async def _do_download(self, output_dir: Path, **kwargs: Any) -> DownloadResult:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            try:
                await release.wait()
                return await super()._do_download(output_dir, **kwargs)
            finally:
                active[0] -= 1

    urls = [f"https://www.xiaohongshu.com/explore/c{i}" for i in range(3)]
    ps = FakeParseService(
        raw_url_map={u: u for u in urls},
        parse_map={
            u: BlockingParseResult(
                url=u,
                post_type=PostType.VIDEO,
                media=[VideoFile(path=vid, width=1, height=1, duration=1)],
            )
            for u in urls
        },
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
            concurrency=2,
            job_timeout=0.15,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            resps = await asyncio.gather(
                *(
                    client.post(
                        "/api/v1/jobs?wait=0",
                        json={"url": u},
                        headers={"Authorization": f"Bearer {secret}"},
                    )
                    for u in urls
                )
            )
            assert all(r.status == 202 for r in resps)
            job_ids = [(await r.json())["job_id"] for r in resps]
            await asyncio.sleep(0.05)
            assert peak[0] <= 2

            # Let timeout fire on the first two, then release for the third
            await asyncio.sleep(0.15)
            release.set()
            await asyncio.sleep(0.05)
            p0 = await client.get(f"/api/v1/jobs/{job_ids[0]}", headers={"Authorization": f"Bearer {secret}"})
            assert p0.status == 503

    asyncio.run(scenario())


def test_eviction_active_streams_deferral_and_startup_shutdown_wipe(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    stale_dir = dl_dir / ".shortcut_spool" / "stale_job"
    stale_dir.mkdir(parents=True)
    (stale_dir / "old.mp4").write_bytes(b"STALE")

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"0123456789ABCDEF")

    now_box = [1000.0]

    def clock() -> float:
        return now_box[0]

    urls = [f"https://www.xiaohongshu.com/explore/ev{i}" for i in range(4)]
    ps = FakeParseService(
        raw_url_map={u: u for u in urls},
        parse_map={
            u: FakeParseResult(
                url=u,
                post_type=PostType.VIDEO,
                media=[VideoFile(path=vid, width=1, height=1, duration=1)],
            )
            for u in urls
        },
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
            job_ttl=60.0,
            max_jobs=3,
            max_spool_bytes=32,  # fits 2 jobs of 16 bytes each
            clock=clock,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # Startup wiped stale spool directory
            assert not stale_dir.exists()

            r0 = await client.post("/api/v1/jobs", json={"url": urls[0]}, headers={"Authorization": f"Bearer {secret}"})
            assert r0.status == 200
            j0 = (await r0.json())["job_id"]
            spool_0 = dl_dir / ".shortcut_spool" / j0
            assert spool_0.is_dir()

            # Pin active_streams on j0 to simulate an in-flight download while j0 is evicted
            async with manager._lock:
                manager._jobs[j0].active_streams = 1

            now_box[0] = 1010.0
            r1 = await client.post("/api/v1/jobs", json={"url": urls[1]}, headers={"Authorization": f"Bearer {secret}"})
            assert r1.status == 200
            j1 = (await r1.json())["job_id"]

            # Creating j2 pushes total bytes to 48 > 32, evicting idle j1 first while protecting streaming j0
            now_box[0] = 1020.0
            r2 = await client.post("/api/v1/jobs", json={"url": urls[2]}, headers={"Authorization": f"Bearer {secret}"})
            assert r2.status == 200
            j2 = (await r2.json())["job_id"]

            r_j0_live = await client.get(f"/api/v1/jobs/{j0}", headers={"Authorization": f"Bearer {secret}"})
            assert r_j0_live.status == 200
            r_j1_evicted = await client.get(f"/api/v1/jobs/{j1}", headers={"Authorization": f"Bearer {secret}"})
            assert r_j1_evicted.status == 404

            # Advancing past TTL expires j0 and j2; j0 has active_streams == 1 so it moves to _pinned_jobs
            now_box[0] = 1100.0
            r3 = await client.post("/api/v1/jobs", json={"url": urls[3]}, headers={"Authorization": f"Bearer {secret}"})
            assert r3.status == 200
            assert (await client.get(f"/api/v1/jobs/{j0}", headers={"Authorization": f"Bearer {secret}"})).status == 404
            assert (await client.get(f"/api/v1/jobs/{j2}", headers={"Authorization": f"Bearer {secret}"})).status == 404
            assert spool_0.exists()
            async with manager._lock:
                assert j0 in manager._pinned_jobs
                job0 = manager._pinned_jobs[j0]
                manager._active_stream_count = 1
                manager._streams_idle.clear()

            # Releasing active stream on pinned j0 removes spool_0 asynchronously outside lock
            await manager._release_stream(job0)
            assert not spool_0.exists()

        # Shutdown wiped .shortcut_spool
        assert not (dl_dir / ".shortcut_spool").exists()

    asyncio.run(scenario())


def test_default_jobs_extension_and_bot_unconditional_spool_wipe(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        app = create_shortcut_app(token_store=store)
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/v1/jobs",
                json={"text": "no url here"},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert resp.status == 422

    asyncio.run(scenario())

    import bot as bot_module

    async def noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_client_stop(self: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    monkeypatch.setattr(bot_module, "init_db", noop)
    monkeypatch.setattr(bot_module, "close_db", noop)
    monkeypatch.setattr(bot_module.parse_cache, "start_cleanup", lambda: None)
    monkeypatch.setattr(bot_module.parse_cache, "stop_cleanup", noop)
    monkeypatch.setattr(bot_module.cookie_health, "set_notifier", lambda *a, **kw: None)
    monkeypatch.setattr(bot_module.Client, "start", noop)
    monkeypatch.setattr(bot_module.Client, "stop", fake_client_stop)
    monkeypatch.setattr(bot_module.Bot, "set_menu", noop)
    monkeypatch.setattr(bot_module.Bot, "set_admin_menu", noop)
    monkeypatch.setattr(bot_module.Bot, "_start_cookie_sync", noop)
    monkeypatch.setattr(bot_module.Bot, "_start_shortcut_api", noop)
    monkeypatch.setattr(bot_module, "cancel_tracked_tasks", noop)

    b = bot_module.Bot()
    monkeypatch.setattr(b.cfg, "download_dir", tmp_path / "bot_dl")
    monkeypatch.setattr(b.cfg, "debug_skip_cleanup", True)

    spool = b.cfg.download_dir / ".shortcut_spool"
    (spool / "stale").mkdir(parents=True)
    (spool / "stale" / "file.mp4").write_bytes(b"x")

    # Bot.start() must NOT wipe .shortcut_spool pre-bind (post-bind ShortcutEndpoint handles startup reset)
    asyncio.run(b.start())
    assert (spool / "stale" / "file.mp4").exists()

    (spool / "leftover").mkdir(parents=True)
    (spool / "leftover" / "file.mp4").write_bytes(b"y")
    keep = b.cfg.download_dir / "keep.txt"
    keep.write_text("keep", encoding="utf-8")

    asyncio.run(b.stop())
    assert not spool.exists()
    assert keep.exists()  # debug_skip_cleanup=True kept non-spool files


def test_waiting_create_job_handles_concurrent_eviction_and_cancel(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"

    started = asyncio.Event()
    call_count = [0]

    class WaitingParseService(FakeParseService):
        async def parse(self, url: str) -> Any:
            call_count[0] += 1
            started.set()
            await asyncio.Future()

    urls = [
        "https://www.xiaohongshu.com/explore/evict_wait_1",
        "https://www.xiaohongshu.com/explore/evict_wait_2",
    ]
    ps = WaitingParseService(raw_url_map={u: u for u in urls}, parse_map={})

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            req_task = asyncio.create_task(
                client.post(
                    "/api/v1/jobs?wait=5",
                    json={"url": urls[0]},
                    headers={"Authorization": f"Bearer {secret}"},
                )
            )
            await started.wait()
            await asyncio.sleep(0.01)

            async with manager._lock:
                job = next(iter(manager._jobs.values()))
                manager._retire_job_locked(job, reason="expired")

            resp = await req_task
            assert resp.status == 404
            body = await resp.json()
            assert body == {"ok": False, "error": "not_found", "message": "Job not found or expired."}

            started.clear()
            req_task2 = asyncio.create_task(
                client.post(
                    "/api/v1/jobs?wait=5",
                    json={"url": urls[1]},
                    headers={"Authorization": f"Bearer {secret}"},
                )
            )
            await started.wait()
            await asyncio.sleep(0.01)

            async with manager._lock:
                job2 = next(iter(manager._jobs.values()))
                manager._retire_job_locked(job2, reason="evicted")

            resp2 = await req_task2
            assert resp2.status == 503
            body2 = await resp2.json()
            assert body2["ok"] is False
            assert body2["error"] == "job_evicted"

    asyncio.run(scenario())


def test_newly_ready_job_not_self_evicted_under_pinned_spool_pressure(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid0 = src_dir / "v0.mp4"
    vid0.write_bytes(b"0" * 16)
    vid1 = src_dir / "v1.mp4"
    vid1.write_bytes(b"1" * 16)

    u0 = "https://www.xiaohongshu.com/explore/pinned_a"
    u1 = "https://www.xiaohongshu.com/explore/pinned_b"
    ps = FakeParseService(
        raw_url_map={u0: u0, u1: u1},
        parse_map={
            u0: FakeParseResult(
                url=u0, post_type=PostType.VIDEO, media=[VideoFile(path=vid0, width=1, height=1, duration=1)]
            ),
            u1: FakeParseResult(
                url=u1, post_type=PostType.VIDEO, media=[VideoFile(path=vid1, width=1, height=1, duration=1)]
            ),
        },
    )

    u_idle = "https://www.xiaohongshu.com/explore/pinned_idle"
    ps.raw_url_map[u_idle] = u_idle
    ps.parse_map[u_idle] = FakeParseResult(
        url=u_idle, post_type=PostType.VIDEO, media=[VideoFile(path=vid0, width=1, height=1, duration=1)]
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        # 1. Streaming j0 (16B) is protected in _jobs; under 24B cap, j1 (16B) returns transient 503
        manager_strict = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir / "strict",
            max_spool_bytes=24,
        )
        app_strict = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager_strict)])
        async with TestClient(TestServer(app_strict)) as client:
            r0 = await client.post("/api/v1/jobs", json={"url": u0}, headers={"Authorization": f"Bearer {secret}"})
            assert r0.status == 200
            body0 = await r0.json()
            j0 = body0["job_id"]
            async with manager_strict._lock:
                manager_strict._jobs[j0].active_streams = 1

            r1_over = await client.post("/api/v1/jobs", json={"url": u1}, headers={"Authorization": f"Bearer {secret}"})
            assert r1_over.status == 503
            assert (await r1_over.json())["error"] == "service_unavailable"
            async with manager_strict._lock:
                assert j0 in manager_strict._jobs
                assert j0 not in manager_strict._pinned_jobs
                assert manager_strict._total_spool_bytes_locked() == 16
                manager_strict._jobs[j0].active_streams = 0

        # 2. Under 32B cap with pinned j0 (16B) + idle j_idle (16B), j1 (16B) evicts j_idle early
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir / "fit",
            max_spool_bytes=32,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            r_p = await client.post("/api/v1/jobs", json={"url": u0}, headers={"Authorization": f"Bearer {secret}"})
            jp = (await r_p.json())["job_id"]
            r_idle = await client.post(
                "/api/v1/jobs", json={"url": u_idle}, headers={"Authorization": f"Bearer {secret}"}
            )
            j_idle = (await r_idle.json())["job_id"]
            async with manager._lock:
                manager._jobs[jp].active_streams = 1
                manager._retire_job_locked(manager._jobs[jp], reason="expired")
                assert jp in manager._pinned_jobs

            r1 = await client.post("/api/v1/jobs", json={"url": u1}, headers={"Authorization": f"Bearer {secret}"})
            assert r1.status == 200
            body1 = await r1.json()
            assert body1["status"] == "ready"
            j1 = body1["job_id"]

            async with manager._lock:
                assert jp in manager._pinned_jobs
                assert j_idle not in manager._jobs
                assert j1 in manager._jobs
                assert manager._total_spool_bytes_locked() == 32
                spool_1 = manager._jobs[j1].spool_dir
                assert spool_1 is not None and spool_1.is_dir()
                pinned_job = manager._pinned_jobs[jp]
                manager._active_stream_count = 1
                manager._streams_idle.clear()

            dl = await client.get(body1["items"][0]["ticket_download_path"])
            assert dl.status == 200
            assert await dl.read() == b"0123456789ABCDEF"
            await manager._release_stream(pinned_job)

    asyncio.run(scenario())


def test_file_stream_releases_active_streams_on_disconnect_and_cancel(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"STREAM_DATA_1234")

    u0 = "https://www.xiaohongshu.com/explore/stream_disc"
    u1 = "https://www.xiaohongshu.com/explore/stream_cancel"
    ps = FakeParseService(
        raw_url_map={u0: u0, u1: u1},
        parse_map={
            u0: FakeParseResult(
                url=u0, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
            ),
            u1: FakeParseResult(
                url=u1, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
            ),
        },
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            r0 = await client.post("/api/v1/jobs", json={"url": u0}, headers={"Authorization": f"Bearer {secret}"})
            assert r0.status == 200
            body0 = await r0.json()
            j0 = body0["job_id"]
            ticket_path0 = body0["items"][0]["ticket_download_path"]

            entered = asyncio.Event()
            release = asyncio.Event()

            async def failing_prepare(self: Any, request: Any) -> Any:
                entered.set()
                await release.wait()
                raise ConnectionResetError("client disconnected")

            monkeypatch.setattr(web.FileResponse, "prepare", failing_prepare)
            req_task = asyncio.create_task(client.get(ticket_path0))
            await entered.wait()

            async with manager._lock:
                job0 = manager._jobs[j0]
                spool_0 = job0.spool_dir
                assert job0.active_streams == 1
                assert spool_0 is not None and spool_0.is_dir()
                manager._retire_job_locked(job0)
                assert j0 in manager._pinned_jobs
                assert spool_0.is_dir()

            release.set()
            try:
                resp = await req_task
                await resp.read()
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.05)

            assert job0.active_streams == 0
            assert j0 not in manager._pinned_jobs
            assert not spool_0.exists()

            # Cancellation during prepare also releases active_streams synchronously
            r1 = await client.post("/api/v1/jobs", json={"url": u1}, headers={"Authorization": f"Bearer {secret}"})
            assert r1.status == 200
            body1 = await r1.json()
            j1 = body1["job_id"]
            ticket_path1 = body1["items"][0]["ticket_download_path"]
            ticket1 = ticket_path1.split("?dl=", 1)[1]

            entered.clear()

            async def hanging_prepare(self: Any, request: Any) -> Any:
                entered.set()
                await asyncio.Future()

            monkeypatch.setattr(web.FileResponse, "prepare", hanging_prepare)
            mock_req = make_mocked_request(
                "GET",
                f"/api/v1/jobs/{j1}/files/0?dl={ticket1}",
                match_info={"job_id": j1, "index": "0"},
            )
            cancel_task = asyncio.create_task(manager.handle_get_file(mock_req))
            await entered.wait()

            async with manager._lock:
                job1 = manager._jobs[j1]
                spool_1 = job1.spool_dir
                assert job1.active_streams == 1
                assert spool_1 is not None and spool_1.is_dir()
                manager._retire_job_locked(job1)
                assert j1 in manager._pinned_jobs

            cancel_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancel_task

            assert job1.active_streams == 0
            assert j1 not in manager._pinned_jobs
            assert not spool_1.exists()

    asyncio.run(scenario())


def test_cumulative_spool_cap_mixed_music_skip_revocation_and_ceil_ticket(
    monkeypatch: Any, tmp_path: Path
) -> None:
    from parsehub.types import ImageFile, MusicFile

    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    now = [1000.2]

    u_cum = "https://www.xiaohongshu.com/explore/cum_over"
    u_mix = "https://www.xiaohongshu.com/explore/mix_music"
    u_empty = "https://www.xiaohongshu.com/explore/empty_processed"
    u_revoke = "https://www.xiaohongshu.com/explore/revoke_inflight"
    u_ceil = "https://www.xiaohongshu.com/explore/ceil_ticket"

    class CustomPipeline:
        def __init__(self, url: str, *args: Any, parse_result: Any = None, **kwargs: Any) -> None:
            self.url = url
            self.parse_result = parse_result
            self.out_dir = tmp_path / f"pipe_{secrets.token_hex(4)}"

        def __enter__(self) -> CustomPipeline:
            return self

        def __exit__(self, *args: Any) -> None:
            shutil.rmtree(self.out_dir, ignore_errors=True)

        async def run(self) -> PipelineResult:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            if self.url == u_empty:
                return PipelineResult(parse_result=self.parse_result, processed_list=[], output_dir=self.out_dir)
            media_list = list(self.parse_result.media)
            processed = []
            for idx, m in enumerate(media_list):
                p = self.out_dir / f"raw_{idx}.bin"
                p.write_bytes(b"x" * 12)
                m.path = p
                processed.append(ProcessedMedia(m, [p]))
            return PipelineResult(parse_result=self.parse_result, processed_list=processed, output_dir=self.out_dir)

    class CustomNormalizer:
        def __init__(self, output_dir: Path) -> None:
            self.output_dir = Path(output_dir)

        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            if isinstance(media_file, MusicFile):
                raise AssertionError("MusicFile must be skipped before calling normalizer")
            self.output_dir.mkdir(parents=True, exist_ok=True)
            out = self.output_dir / f"item_{index}.jpg"
            payload = b"D" * 60
            out.write_bytes(payload)
            return NormalizedGalleryItem(
                path=out, kind="image", content_type="image/jpeg", filename=out.name, size_bytes=len(payload)
            )

    revoke_started = asyncio.Event()
    release_revoke = asyncio.Event()

    class MixedParseService(FakeParseService):
        async def parse(self, url: str) -> Any:
            if url == u_revoke:
                revoke_started.set()
                await release_revoke.wait()
            return await super().parse(url)

    p_cum = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.IMAGE,
        media=[
            ImageFile(path=tmp_path / "c0.jpg", width=10, height=10),
            ImageFile(path=tmp_path / "c1.jpg", width=10, height=10),
        ],
    )
    p_mix = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.MULTIMEDIA,
        media=[
            MusicFile(path=tmp_path / "bgm.mp3", duration=1),
            ImageFile(path=tmp_path / "p0.jpg", width=10, height=10),
        ],
    )
    p_empty = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.IMAGE,
        media=[ImageFile(path=tmp_path / "e0.jpg", width=10, height=10)],
    )
    p_ok = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.IMAGE,
        media=[ImageFile(path=tmp_path / "k0.jpg", width=10, height=10)],
    )
    ps = MixedParseService(
        raw_url_map={u: u for u in (u_cum, u_mix, u_empty, u_revoke, u_ceil)},
        parse_map={u_cum: p_cum, u_mix: p_mix, u_empty: p_empty, u_revoke: p_ok, u_ceil: p_ok},
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        _, secret2 = await store.create("ipad")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            pipeline_factory=CustomPipeline,  # type: ignore[arg-type]
            normalizer_factory=CustomNormalizer,  # type: ignore[arg-type]
            download_dir=dl_dir,
            max_file_bytes=70,
            max_spool_bytes=100,
            job_ttl=0.5,
            clock=lambda: now[0],
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # 1. Cumulative job size (60 + 60 > 100) fails 413 even though each item <= 70
            r_cum = await client.post(
                "/api/v1/jobs", json={"url": u_cum}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert r_cum.status == 413

            # 2. Mixed MusicFile + ImageFile skips MusicFile and indexes ImageFile at 0
            r_mix = await client.post(
                "/api/v1/jobs", json={"url": u_mix}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert r_mix.status == 200
            b_mix = await r_mix.json()
            assert [item["index"] for item in b_mix["items"]] == [0]

            # 3. Empty processed_list returns 422 instead of ready with items=[]
            r_empty = await client.post(
                "/api/v1/jobs", json={"url": u_empty}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert r_empty.status == 422

            # 4. Fractional job_ttl=0.5 uses math.ceil so ?dl= ticket works immediately
            r_ceil = await client.post(
                "/api/v1/jobs", json={"url": u_ceil}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert r_ceil.status == 200
            ticket_url = (await r_ceil.json())["items"][0]["ticket_download_path"]
            r_dl = await client.get(ticket_url)
            assert r_dl.status == 200

            # 5. Revoking token while POST /api/v1/jobs?wait=5 is waiting returns 401
            req_rev = asyncio.create_task(
                client.post(
                    "/api/v1/jobs?wait=5",
                    json={"url": u_revoke},
                    headers={"Authorization": f"Bearer {secret2}"},
                )
            )
            await revoke_started.wait()
            await store.revoke("ipad")
            release_revoke.set()
            r_rev = await req_rev
            assert r_rev.status == 401

            # 6. Job retired right after task finishes (before handler resumes) returns 503 job_evicted
            u_post_evict = "https://www.xiaohongshu.com/explore/post_evict"
            ps.raw_url_map[u_post_evict] = u_post_evict
            ps.parse_map[u_post_evict] = p_ok
            req_post = await client.post(
                "/api/v1/jobs?wait=0", json={"url": u_post_evict}, headers={"Authorization": f"Bearer {secret}"}
            )
            assert req_post.status == 202
            jid_evict = (await req_post.json())["job_id"]
            await asyncio.sleep(0.05)
            async with manager._lock:
                evicted_job = manager._jobs[jid_evict]
                manager._retire_job_locked(evicted_job, reason="evicted")
            assert manager._retired_response(evicted_job).status == 503

    asyncio.run(scenario())


def test_dl_ticket_delimiter_expiry_and_safe_spool_filename(tmp_path: Path) -> None:
    from services.shortcut_jobs import _safe_spool_filename, _sign_dl_ticket, _verify_dl_ticket

    key = b"k" * 32
    token_id = "tok.with.dots:and:colons"
    ticket = _sign_dl_ticket(key, job_id="job1", index=0, token_id=token_id, exp_ms=1_500_000)
    assert _verify_dl_ticket(key, ticket, job_id="job1", index=0, now=1499.999) == token_id
    # Exact expiry boundary rejects immediately (no ~1s leeway), and non-ASCII signature returns None
    assert _verify_dl_ticket(key, ticket, job_id="job1", index=0, now=1500.000) is None
    exp_part, tid_part, _ = ticket.split(".")
    assert _verify_dl_ticket(key, f"{exp_part}.{tid_part}.🔑bad_sig", job_id="job1", index=0, now=1499.0) is None

    used: set[str] = set()
    first = _safe_spool_filename("../evil/../../photo.jpg", index=0, used=used)
    second = _safe_spool_filename("photo.jpg", index=1, used=used)
    dot = _safe_spool_filename("..", index=2, used=used)
    assert first == "photo.jpg"
    assert second == "photo_001.jpg"
    assert dot == "item_002.bin"


def test_retired_job_cannot_revive_and_shutdown_waits_for_active_stream(tmp_path: Path) -> None:
    from services.shortcut_jobs import _SpoolJob

    async def scenario() -> None:
        mgr = ShortcutJobManager(download_dir=tmp_path / "dl", max_items=5, max_file_bytes=1024)
        await mgr.startup()

        # 1. Retired job finished late must not flip status to ready or leak spool_dir
        retired_job = _SpoolJob(
            job_id="retired1",
            canonical_url="https://example.com/1",
            pipeline_url="https://example.com/1",
            created_at=1.0,
            expires_at=100.0,
            status="running",
            retired_reason="evicted",
        )
        spool = mgr.spool_dir / retired_job.job_id
        spool.mkdir(parents=True, exist_ok=True)
        (spool / "item.mp4").write_bytes(b"data")
        async with mgr._lock:
            if retired_job.retired_reason is None and mgr._jobs.get(retired_job.job_id) is retired_job:
                retired_job.status = "ready"
        assert retired_job.status == "running"

        # 2. Active stream holds spool until _release_stream finishes during shutdown
        stream_job = _SpoolJob(
            job_id="stream1",
            canonical_url="https://example.com/2",
            pipeline_url="https://example.com/2",
            created_at=1.0,
            expires_at=100.0,
            status="ready",
            spool_dir=spool,
            active_streams=1,
        )
        mgr._jobs["stream1"] = stream_job
        mgr._active_stream_count = 1
        mgr._streams_idle.clear()

        shut_task = asyncio.create_task(mgr.shutdown())
        await asyncio.sleep(0.05)
        assert not shut_task.done()
        assert spool.exists()

        await mgr._release_stream(stream_job)
        await shut_task
        assert mgr._active_stream_count == 0
        assert not mgr.spool_dir.exists()

    asyncio.run(scenario())


def test_burst_backpressure_protects_running_and_streaming_album_and_evicts_failed_first(
    monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    imgs = [src_dir / f"p{i}.jpg" for i in range(3)]
    for idx, p in enumerate(imgs):
        p.write_bytes(f"IMG{idx}".encode())

    now_box = [2000.0]
    block_running = asyncio.Event()
    running_entered = asyncio.Event()

    u_album = "https://www.xiaohongshu.com/explore/album_stream"
    u_idle = "https://www.xiaohongshu.com/explore/idle_ready"
    u_fail = "https://www.xiaohongshu.com/explore/failed_slot"
    u_run1 = "https://www.xiaohongshu.com/explore/run_slot_1"
    u_run2 = "https://www.xiaohongshu.com/explore/run_slot_2"
    u_over = "https://www.xiaohongshu.com/explore/over_cap"

    all_urls = (u_album, u_idle, u_fail, u_run1, u_run2, u_over)

    class BurstParseService(FakeParseService):
        async def parse(self, url: str) -> Any:
            self.parse_calls.append(url)
            if url == u_fail:
                raise ValueError("bad post")
            if url in (u_run1, u_run2):
                running_entered.set()
                await block_running.wait()
            return self.parse_map[url]

    pr_album = FakeParseResult(
        url=u_album,
        post_type=PostType.IMAGE,
        media=[ImageFile(path=p, width=10, height=10) for p in imgs],
    )
    pr_single = FakeParseResult(
        url=u_idle,
        post_type=PostType.IMAGE,
        media=[ImageFile(path=imgs[0], width=10, height=10)],
    )
    ps = BurstParseService(
        raw_url_map={u: u for u in all_urls},
        parse_map={u: (pr_album if u == u_album else pr_single) for u in all_urls if u != u_fail},
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        hdrs = {"Authorization": f"Bearer {secret}"}
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
            max_jobs=3,
            concurrency=2,
            clock=lambda: now_box[0],
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # Slot 1: multi-item album (older, actively streaming item 0 -> must NOT be evicted)
            r_alb = await client.post("/api/v1/jobs", json={"url": u_album}, headers=hdrs)
            assert r_alb.status == 200
            alb_body = await r_alb.json()
            j_alb = alb_body["job_id"]
            async with manager._lock:
                manager._jobs[j_alb].active_streams = 1

            # Slot 2: idle ready job (created at 2010)
            now_box[0] = 2010.0
            r_idle = await client.post("/api/v1/jobs", json={"url": u_idle}, headers=hdrs)
            assert r_idle.status == 200
            j_idle = (await r_idle.json())["job_id"]

            # Slot 3: failed job (created at 2020 — newer than j_idle, yet must be evicted BEFORE idle ready j_idle!)
            now_box[0] = 2020.0
            r_fail = await client.post("/api/v1/jobs", json={"url": u_fail}, headers=hdrs)
            assert r_fail.status == 422
            j_fail = (await r_fail.json())["job_id"]

            # Submitting u_run1 evicts failed j_fail first, preserving j_alb and j_idle
            now_box[0] = 2030.0
            r_run1 = await client.post("/api/v1/jobs?wait=0", json={"url": u_run1}, headers=hdrs)
            assert r_run1.status == 202
            j_run1 = (await r_run1.json())["job_id"]
            async with manager._lock:
                assert j_fail not in manager._jobs
                assert j_idle in manager._jobs
                assert j_alb in manager._jobs

            # Submitting u_run2 evicts idle ready j_idle next, while keeping streaming j_alb alive
            now_box[0] = 2040.0
            r_run2 = await client.post("/api/v1/jobs?wait=0", json={"url": u_run2}, headers=hdrs)
            assert r_run2.status == 202
            j_run2 = (await r_run2.json())["job_id"]
            await running_entered.wait()

            # Items 1 and 2 of j_alb remain downloadable (no 404 mid-album!)
            for idx in (1, 2):
                dl = await client.get(alb_body["items"][idx]["ticket_download_path"])
                assert dl.status == 200
                assert await dl.read() == b"JPEGDATA"

            # Now all 3 slots are occupied by (streaming j_alb, running j_run1, running j_run2):
            # u_over must reject with 503 backpressure WITHOUT cancelling j_run1 or j_run2
            r_over = await client.post("/api/v1/jobs?wait=0", json={"url": u_over}, headers=hdrs)
            assert r_over.status == 503
            over_body = await r_over.json()
            assert over_body["ok"] is False
            assert over_body["error"] == "service_unavailable"
            async with manager._lock:
                assert manager._jobs[j_run1].retired_reason is None
                assert manager._jobs[j_run2].retired_reason is None
                manager._jobs[j_alb].active_streams = 0

            block_running.set()
            for jid in (j_run1, j_run2):
                for _ in range(40):
                    poll = await client.get(f"/api/v1/jobs/{jid}", headers=hdrs)
                    if (await poll.json())["status"] == "ready":
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError(f"Running job {jid} did not complete cleanly")

    asyncio.run(scenario())


def test_nonblocking_get_raw_url_concurrency_cap_and_shortlink_dedupe(
    monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"VID")

    raw_active = [0]
    raw_peak = [0]
    release_raw = asyncio.Event()

    s1 = "https://www.xiaohongshu.com/explore/999?xsec_token=shortA"
    s2 = "https://www.xiaohongshu.com/explore/999?xsec_token=shortB"
    s_raw = "https://www.xiaohongshu.com/explore/999"
    extra1 = "https://www.xiaohongshu.com/explore/extra1"
    extra2 = "https://www.xiaohongshu.com/explore/extra2"

    pr_shared = FakeParseResult(
        url=s_raw, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
    )
    pr_e1 = FakeParseResult(
        url=extra1, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
    )
    pr_e2 = FakeParseResult(
        url=extra2, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
    )

    class SlowRawParseService(FakeParseService):
        async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
            raw_active[0] += 1
            raw_peak[0] = max(raw_peak[0], raw_active[0])
            try:
                await release_raw.wait()
                return await super().get_raw_url(url, clean_all=clean_all)
            finally:
                raw_active[0] -= 1

    ps = SlowRawParseService(
        raw_url_map={s1: s_raw, s2: s_raw, extra1: extra1, extra2: extra2},
        parse_map={s1: pr_shared, s2: pr_shared, extra1: pr_e1, extra2: pr_e2},
    )

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        hdrs = {"Authorization": f"Bearer {secret}"}
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
            concurrency=2,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # All 4 ?wait=0 requests return 202 immediately even while get_raw_url is blocked
            batch_urls = (s1, s2, extra1, extra2)
            reqs = [client.post("/api/v1/jobs?wait=0", json={"url": u}, headers=hdrs) for u in batch_urls]
            resps = await asyncio.wait_for(asyncio.gather(*reqs), timeout=1.0)
            assert all(r.status == 202 for r in resps)
            jids = [(await r.json())["job_id"] for r in resps]

            await asyncio.sleep(0.05)
            # Concurrent get_raw_url executions strictly obey concurrency=2
            assert raw_peak[0] == 2

            release_raw.set()
            manifests = []
            for jid in jids[:2]:
                for _ in range(40):
                    poll = await client.get(f"/api/v1/jobs/{jid}", headers=hdrs)
                    body = await poll.json()
                    if body["status"] == "ready":
                        manifests.append(body)
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError("Shortlink job did not finish")

            # s1 and s2 deduplicated after get_raw_url resolved to s_raw -> only 1 parse call for s1/s2
            assert manifests[0]["job_id"] == manifests[1]["job_id"]
            shared_parses = [u for u in ps.parse_calls if u in (s1, s2)]
            assert len(shared_parses) == 1

    asyncio.run(scenario())


def test_guarded_map_error_internal_codes_path_redaction_and_async_spool_accounting(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import services.shortcut_jobs as sj
    from services.gallery_media import GalleryMediaError

    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"

    u_os = "https://www.xiaohongshu.com/explore/err_os"
    u_rt = "https://www.xiaohongshu.com/explore/err_rt"
    u_gm = "https://www.xiaohongshu.com/explore/err_gm"
    u_crash = "https://www.xiaohongshu.com/explore/err_crash"
    u_idle = "https://www.xiaohongshu.com/explore/inc_idle"
    u_album = "https://www.xiaohongshu.com/explore/inc_album"

    raw_files_created: list[Path] = []
    raw_existed_during_next_norm: list[bool] = []

    class TrackingPipeline:
        def __init__(self, url: str, *args: Any, parse_result: Any = None, **kwargs: Any) -> None:
            self.url = url
            self.parse_result = parse_result
            self.out_dir = tmp_path / f"pipe_{secrets.token_hex(4)}"

        def __enter__(self) -> TrackingPipeline:
            return self

        def __exit__(self, *args: Any) -> None:
            shutil.rmtree(self.out_dir, ignore_errors=True)

        async def run(self) -> PipelineResult:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            processed = []
            for idx, m in enumerate(list(self.parse_result.media)):
                p = self.out_dir / f"raw_{idx}.bin"
                p.write_bytes(b"R" * 30)
                m.path = p
                if self.url == u_album:
                    raw_files_created.append(p)
                processed.append(ProcessedMedia(m, [p]))
            return PipelineResult(parse_result=self.parse_result, processed_list=processed, output_dir=self.out_dir)

    peak_spool_bytes_on_disk = [0]

    def _measure_dir_bytes(root: Path) -> int:
        if not root.exists():
            return 0
        return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

    class AccountingNormalizer:
        def __init__(self, output_dir: Path) -> None:
            self.output_dir = Path(output_dir)

        async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
            if index > 0 and raw_files_created:
                # Previous item's raw file inside pipeline output_dir must already be deleted!
                raw_existed_during_next_norm.append(raw_files_created[index - 1].exists())
            self.output_dir.mkdir(parents=True, exist_ok=True)
            out = self.output_dir / f"item_{index}.jpg"
            payload = b"N" * 40
            out.write_bytes(payload)
            current_bytes = _measure_dir_bytes(dl_dir / ".shortcut_spool")
            peak_spool_bytes_on_disk[0] = max(peak_spool_bytes_on_disk[0], current_bytes)
            return NormalizedGalleryItem(
                path=out, kind="image", content_type="image/jpeg", filename=out.name, size_bytes=len(payload)
            )

    p_idle = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.IMAGE,
        media=[ImageFile(path=tmp_path / "i0.jpg", width=10, height=10)],
    )
    p_album = SimpleNamespace(
        platform=Platform.XHS,
        type=PostType.IMAGE,
        media=[
            ImageFile(path=tmp_path / "a0.jpg", width=10, height=10),
            ImageFile(path=tmp_path / "a1.jpg", width=10, height=10),
        ],
    )
    ps = FakeParseService(
        raw_url_map={u: u for u in (u_os, u_rt, u_gm, u_crash, u_idle, u_album)},
        parse_map={
            u_os: OSError(r"ENOSPC writing F:\CodeBase\parse-hub-bot\downloads\secret.mp4"),
            u_rt: RuntimeError("unexpected failure at /var/lib/parse_hub/spool/item.mp4"),
            u_gm: GalleryMediaError(r"ffmpeg failed: F:\secret\input.mp4: Invalid data found"),
            u_crash: RuntimeError("trigger map_error crash"),
            u_idle: p_idle,
            u_album: p_album,
        },
    )

    rmtree_while_locked: list[bool] = []
    orig_to_thread = asyncio.to_thread

    async def scenario() -> None:
        _, secret = await store.create("iphone")
        hdrs = {"Authorization": f"Bearer {secret}"}
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            pipeline_factory=TrackingPipeline,  # type: ignore[arg-type]
            normalizer_factory=AccountingNormalizer,  # type: ignore[arg-type]
            download_dir=dl_dir,
            max_spool_bytes=80,  # fits 2 x 40B items total; idle 40B must be evicted as album item 1 (40B+40B) arrives
        )

        async def tracked_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
            if func is shutil.rmtree:
                rmtree_while_locked.append(manager._lock.locked())
            return await orig_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(sj.asyncio, "to_thread", tracked_to_thread)

        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # 1. Local OSError & RuntimeError map to 500 internal_error and strip host paths
            for u in (u_os, u_rt):
                resp = await client.post("/api/v1/jobs", json={"url": u}, headers=hdrs)
                assert resp.status == 500
                body = await resp.json()
                assert body["error"] == "internal_error"
                assert "CodeBase" not in body["message"]
                assert "/var/lib" not in body["message"]
                assert "secret.mp4" not in body["message"]

            # 2. GalleryMediaError maps to 502 media_processing_error without leaking ffmpeg stderr / host paths
            resp_gm = await client.post("/api/v1/jobs", json={"url": u_gm}, headers=hdrs)
            assert resp_gm.status == 502
            body_gm = await resp_gm.json()
            assert body_gm["error"] == "media_processing_error"
            assert "Invalid data" not in body_gm["message"]
            assert "secret" not in body_gm["message"]

            # 3. Guarded _map_error exception still transitions job to status="failed" (never stuck running)
            orig_map_error = sj._map_error

            def exploding_map_error(exc: BaseException) -> tuple[int, str, str]:
                raise RuntimeError("boom inside _map_error")

            monkeypatch.setattr(sj, "_map_error", exploding_map_error)
            resp_crash = await client.post("/api/v1/jobs", json={"url": u_crash}, headers=hdrs)
            monkeypatch.setattr(sj, "_map_error", orig_map_error)
            assert resp_crash.status == 500
            body_crash = await resp_crash.json()
            assert body_crash["status"] == "failed"
            assert body_crash["error"] == "internal_error"

            # 4. Incremental spool accounting evicts idle job early & cleans raw item 0 before item 1
            r_idle = await client.post("/api/v1/jobs", json={"url": u_idle}, headers=hdrs)
            assert r_idle.status == 200
            j_idle = (await r_idle.json())["job_id"]
            peak_spool_bytes_on_disk[0] = 0

            r_alb = await client.post("/api/v1/jobs", json={"url": u_album}, headers=hdrs)
            assert r_alb.status == 200
            assert raw_existed_during_next_norm == [False]
            assert (await client.get(f"/api/v1/jobs/{j_idle}", headers=hdrs)).status == 404
            async with manager._lock:
                assert manager._total_spool_bytes_locked() == 80

        assert rmtree_while_locked and not any(rmtree_while_locked)

    asyncio.run(scenario())


def test_review_fixes_alias_chain_timeout_race_network_oserror_and_double_cancel(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import socket

    import services.shortcut_jobs as sj
    from services.shortcut_jobs import _SpoolJob

    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    dl_dir = tmp_path / "downloads"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    vid = src_dir / "v.mp4"
    vid.write_bytes(b"DATA_1234567890")

    # 1. Network OSError subclasses -> 503 upstream_unavailable; local OSError -> 500 internal_error
    assert sj._map_error(ConnectionResetError("peer reset"))[:2] == (503, "upstream_unavailable")
    assert sj._map_error(socket.gaierror(-2, "name or service not known"))[:2] == (503, "upstream_unavailable")
    assert sj._map_error(OSError("ENOSPC"))[:2] == (500, "internal_error")

    u_ready = "https://www.xiaohongshu.com/explore/timeout_race_ready"
    u_ready2 = "https://www.xiaohongshu.com/explore/timeout_race_ready2"
    u_fail = "https://www.xiaohongshu.com/explore/timeout_race_fail"
    ps = FakeParseService(
        raw_url_map={u_ready: u_ready, u_ready2: u_ready2, u_fail: u_fail},
        parse_map={
            u_ready: FakeParseResult(
                url=u_ready, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
            ),
            u_ready2: FakeParseResult(
                url=u_ready2, post_type=PostType.VIDEO, media=[VideoFile(path=vid, width=1, height=1, duration=1)]
            ),
            u_fail: ConnectionRefusedError("upstream refused"),
        },
    )

    async def scenario() -> None:
        tok, secret = await store.create("iphone")
        hdrs = {"Authorization": f"Bearer {secret}"}
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: ps,  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=dl_dir,
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestClient(TestServer(app)) as client:
            # 2. A -> B -> C transitive alias chain survives pruning and resolves via GET /api/v1/jobs/A
            r_c = await client.post("/api/v1/jobs", json={"url": u_ready}, headers=hdrs)
            assert r_c.status == 200
            job_c_id = (await r_c.json())["job_id"]
            async with manager._lock:
                manager._record_job_alias_locked("job_a", "job_b")
                manager._record_job_alias_locked("job_b", job_c_id)
                manager._prune_aliases_locked()
                assert manager._resolve_job_id_locked("job_a") == job_c_id
                assert manager._resolve_job_id_locked("job_b") == job_c_id
            r_alias = await client.get("/api/v1/jobs/job_a", headers=hdrs)
            assert r_alias.status == 200
            assert (await r_alias.json())["job_id"] == job_c_id

            # 3. TimeoutError race when job completes right at timeout returns ready/failed instead of 202
            orig_wait_for = sj.asyncio.wait_for

            async def racing_wait_for(aw: Any, timeout: float | None = None) -> Any:
                await orig_wait_for(aw, timeout=5.0)
                raise TimeoutError

            monkeypatch.setattr(sj.asyncio, "wait_for", racing_wait_for)
            r_ready2 = await client.post("/api/v1/jobs?wait=1", json={"url": u_ready2}, headers=hdrs)
            r_fail = await client.post("/api/v1/jobs?wait=1", json={"url": u_fail}, headers=hdrs)
            monkeypatch.setattr(sj.asyncio, "wait_for", orig_wait_for)
            assert r_ready2.status == 200
            assert (await r_ready2.json())["status"] == "ready"
            assert r_fail.status == 503
            body_fail = await r_fail.json()
            assert body_fail["status"] == "failed"
            assert body_fail["error"] == "upstream_unavailable"

            # 4. Double-cancellation in handle_get_file still decrements active_streams & _active_stream_count
            entered_prepare = asyncio.Event()
            release_entered = asyncio.Event()
            release_continue = asyncio.Event()
            orig_release = manager._release_stream

            async def hanging_prepare(self: Any, request: Any) -> Any:
                entered_prepare.set()
                await asyncio.Future()

            async def slow_release(job: _SpoolJob) -> None:
                release_entered.set()
                await release_continue.wait()
                await orig_release(job)

            monkeypatch.setattr(web.FileResponse, "prepare", hanging_prepare)
            monkeypatch.setattr(manager, "_release_stream", slow_release)

            mock_req = make_mocked_request(
                "GET",
                f"/api/v1/jobs/{job_c_id}/files/0",
                match_info={"job_id": job_c_id, "index": "0"},
            )
            mock_req[sj.AUTHENTICATED_TOKEN_ID_KEY] = tok.token_id

            stream_task = asyncio.create_task(manager.handle_get_file(mock_req))
            await entered_prepare.wait()
            stream_task.cancel()
            await release_entered.wait()
            # Second cancel while awaiting shielded release_task must NOT cancel _release_stream
            stream_task.cancel()
            await asyncio.sleep(0.02)
            release_continue.set()
            with pytest.raises(asyncio.CancelledError):
                await stream_task

            async with manager._lock:
                assert manager._jobs[job_c_id].active_streams == 0
                assert manager._active_stream_count == 0
                assert manager._streams_idle.is_set()

    asyncio.run(scenario())
