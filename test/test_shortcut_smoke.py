from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestServer
from parsehub import DownloadResult, Platform
from parsehub.types import ParseResult, PostType, VideoFile

from core.shortcut_tokens import ShortcutTokenStore
from scripts.shortcut_smoke import main, run_smoke
from services.gallery_media import NormalizedGalleryItem
from services.parser import ParseService
from services.shortcut_api import create_shortcut_app
from services.shortcut_jobs import ShortcutJobManager, create_jobs_extension


class _FakeParseResult(ParseResult):
    def __init__(self, *, url: str, media: list[VideoFile]) -> None:
        super().__init__(title="smoke", media=media, platform=Platform.XHS)
        self.type = PostType.VIDEO
        self.raw_url = url

    async def _do_download(self, output_dir: Path, **kwargs: Any) -> DownloadResult:
        out_dir = output_dir / "dl"
        out_dir.mkdir(parents=True, exist_ok=True)
        return DownloadResult(media=self.media, output_dir=out_dir)


class _FakeParseService:
    def __init__(self, url: str, video_path: Path) -> None:
        self._url = url
        self._video_path = video_path

    def extract_candidate_urls(self, text: str | None, limit: int = 10) -> list[str]:
        return ParseService().extract_candidate_urls(text, limit=limit)

    def is_facebook(self, url: str | None) -> bool:
        return False

    async def get_raw_url(self, url: str, clean_all: bool = True) -> str:
        return url.split("?")[0]

    async def parse(self, url: str) -> Any:
        return _FakeParseResult(
            url=url,
            media=[VideoFile(path=self._video_path, width=1, height=1, duration=1)],
        )


class _FakeNormalizer:
    def __init__(self, output_dir: Path) -> None:
        self._output_dir = Path(output_dir)
        self._output_dir.mkdir(parents=True, exist_ok=True)

    async def normalize_media_file(self, media_file: Any, *, index: int = 0) -> NormalizedGalleryItem:
        out = self._output_dir / f"item_{index}.mp4"
        out.write_bytes(b"SMOKEVIDEO0123456789")
        return NormalizedGalleryItem(
            path=out,
            kind="video",
            content_type="video/mp4",
            filename=out.name,
            size_bytes=out.stat().st_size,
        )


def test_run_smoke_against_in_process_server_hides_secrets(
    monkeypatch: Any,
    tmp_path: Path,
    capsys: Any,
) -> None:
    monkeypatch.setattr("core.shortcut_tokens.SHORTCUT_TOKENS_FILE", tmp_path / "tokens.yaml")
    store = ShortcutTokenStore()
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"raw")
    test_url = "https://www.xiaohongshu.com/explore/smoke123"
    out_dir = tmp_path / "smoke_out"

    async def scenario() -> tuple[str, dict[str, Any]]:
        _, secret = await store.create("smoke-cli")
        manager = ShortcutJobManager(
            token_store=store,
            parse_service_factory=lambda: _FakeParseService(test_url, src_video),  # type: ignore[arg-type, return-value]
            normalizer_factory=lambda out: _FakeNormalizer(out),  # type: ignore[arg-type, return-value]
            download_dir=tmp_path / "downloads",
        )
        app = create_shortcut_app(token_store=store, extensions=[create_jobs_extension(manager)])
        async with TestServer(app) as server:
            base_url = str(server.make_url("")).rstrip("/")
            result = await run_smoke(
                base_url=base_url,
                token=secret,
                url=test_url,
                wait=0,
                poll_timeout=10.0,
                output_dir=out_dir,
            )
            return secret, result

    secret, result = asyncio.run(scenario())
    captured = capsys.readouterr()
    combined_output = captured.out + captured.err

    assert result["status"] == "ready"
    assert result["items_count"] == 1
    assert result["range_status"] == 206
    assert result["ticket_status"] == 200
    assert (out_dir / "item_0.mp4").read_bytes() == b"SMOKEVIDEO0123456789"
    assert secret not in combined_output
    assert "?dl=" not in combined_output
    assert "dl=" not in combined_output


def test_smoke_main_requires_token(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.delenv("SHORTCUT_SMOKE_TOKEN", raising=False)
    rc = main(["--url", "https://www.xiaohongshu.com/explore/123"])
    assert rc == 2
    captured = capsys.readouterr()
    assert "token" in (captured.out + captured.err).lower()


def test_smoke_main_redacts_secrets_and_dl_tickets_in_errors(monkeypatch: Any, capsys: Any) -> None:
    secret = "smoke-secret-value-123456"
    ticket_url = "https://example.ts.net/api/v1/jobs/j1/files/0?dl=supersecretticket999"

    async def failing_smoke(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(f"failed Authorization: Bearer {secret} at {ticket_url}")

    monkeypatch.setattr("scripts.shortcut_smoke.run_smoke", failing_smoke)
    rc = main(["--token", secret, "--url", "https://www.xiaohongshu.com/explore/123"])
    assert rc == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert secret not in combined
    assert "supersecretticket999" not in combined
    assert "[REDACTED]" in combined


def test_smoke_validates_whitespace_token_args_and_degenerate_filenames(monkeypatch: Any) -> None:
    import pytest

    from scripts.shortcut_smoke import _safe_output_filename, parse_args

    monkeypatch.delenv("SHORTCUT_SMOKE_TOKEN", raising=False)
    assert main(["--token", "   \n  ", "--url", "https://www.xiaohongshu.com/explore/123"]) == 2
    assert _safe_output_filename(".") == "item_0.bin"
    assert _safe_output_filename("..") == "item_0.bin"
    assert _safe_output_filename("/") == "item_0.bin"
    assert _safe_output_filename("../nested/video.mp4") == "video.mp4"

    with pytest.raises(SystemExit):
        parse_args(["--url", "https://www.xiaohongshu.com/explore/123", "--wait", "-1"])
    with pytest.raises(SystemExit):
        parse_args(["--url", "https://www.xiaohongshu.com/explore/123", "--poll-timeout", "0"])
