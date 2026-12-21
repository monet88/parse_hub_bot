from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from aiohttp import web
from parsehub.errors import ContentUnavailableError, DownloadError, LoginRequiredError, ParseError, UnsupportedError
from parsehub.types import MusicFile, MusicRef, PostType

from core import bs
from core.shortcut_tokens import ShortcutTokenStore, shortcut_token_store
from i18n import t_
from log import logger
from services.gallery_media import GalleryMediaError, GalleryMediaNormalizer, UnsupportedGalleryMediaError
from services.parser import ParseService, classify_validation_error
from services.pipeline import ParsePipeline, StatusReporter
from services.shortcut_api import AUTHENTICATED_TOKEN_ID_KEY, ShortcutExtension
from utils.helpers import to_list
from utils.redaction import redact_error, redact_secrets

logger = logger.bind(name="ShortcutJobs")


def _unauthorized_response() -> web.Response:
    return web.json_response(
        {"ok": False, "error": "unauthorized", "message": "Invalid or revoked bearer token."},
        status=401,
        headers={"WWW-Authenticate": "Bearer"},
    )

MAX_BODY_BYTES = 16 * 1024
DEFAULT_WAIT_SECONDS = 15.0
MAX_WAIT_SECONDS = 15.0
POLL_AFTER_SECONDS = 2
MAX_CONCURRENT_JOBS = 2
JOB_EXECUTION_TIMEOUT_SECONDS = 300.0
JOB_TTL_SECONDS = 600.0
DEDUPE_MIN_REMAINING_TTL_SECONDS = 30.0
MAX_JOBS = 20
MAX_ITEMS_PER_POST = 30
MAX_FILE_SIZE_BYTES = 500 * 1024 * 1024
PHOTOS_SAVE_LIMIT_BYTES = 250 * 1024 * 1024
MAX_SPOOL_BYTES = 2 * 1024 * 1024 * 1024
SPOOL_DIR_NAME = ".shortcut_spool"
_SWEEP_INTERVAL_SECONDS = 30.0


class _RequestPayloadTooLarge(Exception):
    pass


class _RequestBadJSON(Exception):
    pass


class _JobLimitError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class HeadlessStatusReporter(StatusReporter):
    """Lightweight StatusReporter without Telegram I/O."""

    def __init__(self) -> None:
        self.failed_stage: str | None = None
        self.error: Exception | None = None

    async def report(self, text: str) -> None:
        return None

    async def report_error(self, stage: str, error: Exception) -> None:
        self.failed_stage = stage
        self.error = error

    async def dismiss(self) -> None:
        return None


@dataclass(frozen=True)
class SpoolItem:
    index: int
    kind: Literal["image", "video"]
    filename: str
    content_type: str
    size_bytes: int
    path: Path


@dataclass
class _SpoolJob:
    job_id: str
    canonical_url: str
    pipeline_url: str
    created_at: float
    expires_at: float
    status: Literal["queued", "running", "ready", "failed"] = "queued"
    items: list[SpoolItem] = field(default_factory=list)
    spool_dir: Path | None = None
    total_bytes: int = 0
    active_streams: int = 0
    pending_delete: bool = False
    error_status: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    retired_reason: str | None = None
    task: asyncio.Task[None] | None = None


class _OnceFileResponse(web.FileResponse):
    """FileResponse prepared directly inside the handler so stream refcount releases deterministically."""

    def __init__(self, path: Path, *, headers: dict[str, str]) -> None:
        super().__init__(path, headers=headers)
        self._prepared_once = False
        self._stream_error: ConnectionError | None = None

    async def prepare(self, request: web.BaseRequest) -> Any:
        if self._prepared_once:
            if self._stream_error is not None:
                raise self._stream_error
            return self._payload_writer
        self._prepared_once = True
        try:
            return await super().prepare(request)
        except OSError as exc:
            self._stream_error = exc if isinstance(exc, ConnectionError) else ConnectionResetError(str(exc))
            raise


_SAFE_FILENAME_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]")


def _safe_spool_filename(raw_name: str, *, index: int, used: set[str]) -> str:
    base = Path(raw_name).name if raw_name else ""
    cleaned = _SAFE_FILENAME_CHAR_RE.sub("_", base).strip(".")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"item_{index:03d}.bin"
    stem = Path(cleaned).stem or f"item_{index:03d}"
    suffix = Path(cleaned).suffix
    candidate = cleaned
    if candidate in used:
        candidate = f"{stem}_{index:03d}{suffix}"
    while candidate in used:
        candidate = f"{stem}_{index:03d}_{secrets.token_hex(2)}{suffix}"
    used.add(candidate)
    return candidate


def _sign_dl_ticket(key: bytes, *, job_id: str, index: int, token_id: str, exp_ms: int) -> str:
    encoded_tid = base64.urlsafe_b64encode(token_id.encode("utf-8")).decode("ascii").rstrip("=")
    payload = json.dumps([job_id, index, token_id, exp_ms], separators=(",", ":")).encode("utf-8")
    sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return f"{exp_ms}.{encoded_tid}.{sig}"


def _verify_dl_ticket(key: bytes, ticket: str, *, job_id: str, index: int, now: float) -> str | None:
    parts = ticket.split(".")
    if len(parts) != 3:
        return None
    exp_raw, encoded_tid, provided_sig = parts
    if not encoded_tid or not provided_sig:
        return None
    try:
        exp_ms = int(exp_raw)
        padded = encoded_tid + ("=" * ((-len(encoded_tid)) % 4))
        token_id = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if not token_id or int(now * 1000) >= exp_ms:
        return None
    payload = json.dumps([job_id, index, token_id, exp_ms], separators=(",", ":")).encode("utf-8")
    expected_sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    if not provided_sig.isascii() or not hmac.compare_digest(expected_sig, provided_sig):
        return None
    return token_id


def _map_error(exc: BaseException) -> tuple[int, str, str]:
    if isinstance(exc, _JobLimitError):
        return exc.status, exc.code, redact_secrets(exc.message)
    msg = redact_error(exc) or type(exc).__name__
    if isinstance(exc, (UnsupportedError, UnsupportedGalleryMediaError)):
        return 422, "unsupported_media", msg
    if isinstance(exc, LoginRequiredError):
        return 502, "upstream_auth_required", msg
    if isinstance(exc, ContentUnavailableError):
        return 422, "content_unavailable", msg
    if isinstance(exc, ValueError):
        return 422, "unprocessable_content", msg
    if isinstance(exc, TimeoutError):
        return 503, "upstream_timeout", msg
    if isinstance(exc, (DownloadError, ParseError)):
        status = classify_validation_error(exc)
        return (503, "upstream_unavailable", msg) if status == 503 else (502, "upstream_error", msg)
    if isinstance(exc, GalleryMediaError):
        return 502, "media_processing_error", msg
    status = classify_validation_error(exc)
    code = "upstream_unavailable" if status == 503 else "unprocessable_content"
    return status, code, msg


class ShortcutJobManager:
    def __init__(
        self,
        *,
        token_store: ShortcutTokenStore | None = None,
        parse_service_factory: Callable[[], ParseService] = ParseService,
        pipeline_factory: Callable[..., ParsePipeline] = ParsePipeline,
        normalizer_factory: Callable[[Path], GalleryMediaNormalizer] = GalleryMediaNormalizer,
        download_dir: Path | None = None,
        job_ttl: float = JOB_TTL_SECONDS,
        max_spool_bytes: int = MAX_SPOOL_BYTES,
        max_jobs: int = MAX_JOBS,
        max_items: int = MAX_ITEMS_PER_POST,
        max_file_bytes: int = MAX_FILE_SIZE_BYTES,
        photos_limit_bytes: int = PHOTOS_SAVE_LIMIT_BYTES,
        job_timeout: float = JOB_EXECUTION_TIMEOUT_SECONDS,
        concurrency: int = MAX_CONCURRENT_JOBS,
        clock: Callable[[], float] = time.time,
        post_job_guard: Callable[[web.Request], Awaitable[web.StreamResponse | None]] | None = None,
    ) -> None:
        self._token_store = token_store if token_store is not None else shortcut_token_store
        self._parse_service_factory = parse_service_factory
        self._pipeline_factory = pipeline_factory
        self._normalizer_factory = normalizer_factory
        self._download_dir = Path(download_dir) if download_dir is not None else Path(bs.download_dir)
        self._job_ttl = job_ttl
        self._max_spool_bytes = max_spool_bytes
        self._max_jobs = max_jobs
        self._max_items = max_items
        self._max_file_bytes = max_file_bytes
        self._photos_limit_bytes = photos_limit_bytes
        self._job_timeout = job_timeout
        self._semaphore = asyncio.Semaphore(concurrency)
        self._clock = clock
        self._post_job_guard = post_job_guard

        self._ticket_key = secrets.token_bytes(32)
        self._lock = asyncio.Lock()
        self._jobs: dict[str, _SpoolJob] = {}
        self._pinned_jobs: dict[str, _SpoolJob] = {}
        self._sweeper_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False
        self._active_stream_count: int = 0
        self._streams_idle: asyncio.Event = asyncio.Event()
        self._streams_idle.set()

    @property
    def spool_dir(self) -> Path:
        return self._download_dir / SPOOL_DIR_NAME

    async def startup(self) -> None:
        self._shutting_down = False
        shutil.rmtree(self.spool_dir, ignore_errors=True)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        if self._sweeper_task is None or self._sweeper_task.done():
            self._sweeper_task = asyncio.create_task(self._sweep_loop())

    async def shutdown(self) -> None:
        sweeper = self._sweeper_task
        self._sweeper_task = None
        if sweeper is not None and not sweeper.done():
            sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await sweeper

        async with self._lock:
            self._shutting_down = True
            tasks: list[asyncio.Task[None]] = []
            for job in list(self._jobs.values()):
                job.retired_reason = "shutdown"
                if job.task is not None and not job.task.done():
                    job.task.cancel()
                    tasks.append(job.task)
                if job.active_streams > 0:
                    job.pending_delete = True
                    self._pinned_jobs[job.job_id] = job
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not self._streams_idle.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self._streams_idle.wait(), timeout=5.0)

        async with self._lock:
            self._jobs.clear()
            self._pinned_jobs.clear()
        shutil.rmtree(self.spool_dir, ignore_errors=True)

    async def _sweep_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_SWEEP_INTERVAL_SECONDS)
                async with self._lock:
                    self._evict_locked(now=self._clock())
        except asyncio.CancelledError:
            raise

    def _total_spool_bytes_locked(self) -> int:
        active = sum(job.total_bytes for job in self._jobs.values())
        pinned = sum(job.total_bytes for job in self._pinned_jobs.values())
        return active + pinned

    def _retire_job_locked(self, job: _SpoolJob, *, reason: str = "evicted") -> None:
        self._jobs.pop(job.job_id, None)
        job.retired_reason = reason
        if job.task is not None and not job.task.done():
            job.task.cancel()
        if job.active_streams > 0:
            job.pending_delete = True
            self._pinned_jobs[job.job_id] = job
            return
        if job.spool_dir is not None:
            shutil.rmtree(job.spool_dir, ignore_errors=True)
            job.spool_dir = None

    async def _release_stream(self, job: _SpoolJob) -> None:
        spool_to_remove: Path | None = None
        async with self._lock:
            job.active_streams = max(0, job.active_streams - 1)
            self._active_stream_count = max(0, self._active_stream_count - 1)
            if self._active_stream_count == 0:
                self._streams_idle.set()
            if job.active_streams == 0 and job.pending_delete:
                self._pinned_jobs.pop(job.job_id, None)
                if job.spool_dir is not None:
                    spool_to_remove = job.spool_dir
                    job.spool_dir = None
        if spool_to_remove is not None:
            shutil.rmtree(spool_to_remove, ignore_errors=True)

    def _evict_locked(
        self,
        now: float,
        *,
        reserve_job_slot: bool = False,
        protect_job_id: str | None = None,
    ) -> None:
        expired = [job for job in self._jobs.values() if now >= job.expires_at]
        for job in expired:
            self._retire_job_locked(job, reason="expired")

        max_allowed = self._max_jobs - 1 if reserve_job_slot else self._max_jobs
        if max_allowed < 0:
            max_allowed = 0

        def _eviction_order(j: _SpoolJob) -> tuple[int, float]:
            in_flight = 1 if j.status in ("queued", "running") else 0
            return (in_flight, j.created_at)

        while len(self._jobs) > max_allowed:
            candidates = [j for j in self._jobs.values() if j.job_id != protect_job_id]
            if not candidates:
                break
            victim = min(candidates, key=_eviction_order)
            self._retire_job_locked(victim)

        while self._total_spool_bytes_locked() > self._max_spool_bytes and self._jobs:
            candidates = [j for j in self._jobs.values() if j.total_bytes > 0 and j.job_id != protect_job_id]
            if not candidates:
                break
            victim = min(candidates, key=_eviction_order)
            self._retire_job_locked(victim)

    async def _read_json_body(self, request: web.Request) -> dict[str, Any]:
        if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
            raise _RequestPayloadTooLarge()
        buf = bytearray()
        async for chunk in request.content.iter_chunked(4096):
            buf.extend(chunk)
            if len(buf) > MAX_BODY_BYTES:
                raise _RequestPayloadTooLarge()
        if not buf:
            raise _RequestBadJSON()
        try:
            payload = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _RequestBadJSON() from exc
        if not isinstance(payload, dict):
            raise _RequestBadJSON()
        return payload

    def _serialize_job(self, job: _SpoolJob, *, token_id: str) -> web.Response:
        if job.status in ("queued", "running"):
            return web.json_response(
                {
                    "ok": True,
                    "job_id": job.job_id,
                    "status": job.status,
                    "poll_after_seconds": POLL_AFTER_SECONDS,
                },
                status=200,
            )
        if job.status == "failed":
            return web.json_response(
                {
                    "ok": False,
                    "job_id": job.job_id,
                    "status": "failed",
                    "error": job.error_code or "job_failed",
                    "message": job.error_message or "Download job failed.",
                },
                status=job.error_status or 502,
            )

        exp_ms = math.floor(job.expires_at * 1000)
        items_payload = []
        for item in job.items:
            ticket = _sign_dl_ticket(
                self._ticket_key,
                job_id=job.job_id,
                index=item.index,
                token_id=token_id,
                exp_ms=exp_ms,
            )
            dl_path = f"/api/v1/jobs/{job.job_id}/files/{item.index}"
            save_target = "photos" if item.size_bytes <= self._photos_limit_bytes else "files"
            items_payload.append(
                {
                    "index": item.index,
                    "kind": item.kind,
                    "filename": item.filename,
                    "content_type": item.content_type,
                    "size_bytes": item.size_bytes,
                    "save_target": save_target,
                    "download_path": dl_path,
                    "ticket_download_path": f"{dl_path}?dl={ticket}",
                }
            )
        return web.json_response(
            {
                "ok": True,
                "job_id": job.job_id,
                "status": "ready",
                "items": items_payload,
            },
            status=200,
        )

    def _retired_response(self, job: _SpoolJob) -> web.Response:
        if job.retired_reason == "expired" or self._clock() >= job.expires_at:
            return web.json_response(
                {"ok": False, "error": "not_found", "message": "Job not found or expired."},
                status=404,
            )
        return web.json_response(
            {
                "ok": False,
                "error": "job_evicted",
                "message": "Download job was cancelled or evicted before completion.",
            },
            status=503,
        )

    async def handle_create_job(self, request: web.Request) -> web.StreamResponse:
        if self._post_job_guard is not None:
            guard_resp = await self._post_job_guard(request)
            if guard_resp is not None:
                return guard_resp

        token_id: str = request[AUTHENTICATED_TOKEN_ID_KEY]

        raw_wait = request.query.get("wait")
        if raw_wait is None:
            wait = DEFAULT_WAIT_SECONDS
        else:
            try:
                wait = float(raw_wait)
            except ValueError:
                return web.json_response(
                    {"ok": False, "error": "invalid_wait", "message": "Invalid wait parameter."},
                    status=400,
                )
            if not math.isfinite(wait):
                return web.json_response(
                    {"ok": False, "error": "invalid_wait", "message": "Invalid wait parameter."},
                    status=400,
                )
            wait = max(0.0, min(MAX_WAIT_SECONDS, wait))

        try:
            payload = await self._read_json_body(request)
        except _RequestPayloadTooLarge:
            return web.json_response(
                {"ok": False, "error": "payload_too_large", "message": "Request body exceeds 16 KiB limit."},
                status=413,
            )
        except _RequestBadJSON:
            return web.json_response(
                {"ok": False, "error": "invalid_json", "message": "Request body must be a JSON object."},
                status=400,
            )

        url_val = payload.get("url")
        text_val = payload.get("text")
        raw_input = url_val if isinstance(url_val, str) and url_val.strip() else text_val
        if not isinstance(raw_input, str) or not raw_input.strip():
            return web.json_response(
                {"ok": False, "error": "unsupported_url", "message": "No supported URL found."},
                status=422,
            )

        ps = self._parse_service_factory()
        candidates = ps.extract_candidate_urls(raw_input, limit=1)
        if not candidates:
            return web.json_response(
                {"ok": False, "error": "unsupported_url", "message": "No supported URL found."},
                status=422,
            )
        candidate_url = candidates[0]

        try:
            raw_url = await ps.get_raw_url(candidate_url)
        except Exception as exc:
            status, code, msg = _map_error(exc)
            return web.json_response({"ok": False, "error": code, "message": msg}, status=status)

        is_fb = ps.is_facebook(candidate_url) or ps.is_facebook(raw_url)
        pipeline_url = raw_url if is_fb else candidate_url

        if not self._token_store.is_active(token_id):
            return _unauthorized_response()

        async with self._lock:
            if self._shutting_down:
                return web.json_response(
                    {"ok": False, "error": "service_unavailable", "message": "Service is shutting down."},
                    status=503,
                )
            now = self._clock()
            self._evict_locked(now=now)
            existing = next(
                (
                    j
                    for j in self._jobs.values()
                    if j.canonical_url == raw_url
                    and j.status in ("queued", "running", "ready")
                    and (j.expires_at - now) > DEDUPE_MIN_REMAINING_TTL_SECONDS
                ),
                None,
            )
            if existing is not None:
                job = existing
            else:
                self._evict_locked(now=now, reserve_job_slot=True)
                job_id = secrets.token_hex(12)
                job = _SpoolJob(
                    job_id=job_id,
                    canonical_url=raw_url,
                    pipeline_url=pipeline_url,
                    created_at=now,
                    expires_at=now + self._job_ttl,
                )
                self._jobs[job_id] = job
                job.task = asyncio.create_task(self._run_job(job, ps))

        if wait > 0 and job.task is not None and not job.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(job.task), timeout=wait)
            except TimeoutError:
                if not self._token_store.is_active(token_id):
                    return _unauthorized_response()
                if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
                    return self._retired_response(job)
                return web.json_response(
                    {
                        "ok": True,
                        "job_id": job.job_id,
                        "status": job.status,
                        "poll_after_seconds": POLL_AFTER_SECONDS,
                    },
                    status=202,
                )
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
                if not self._token_store.is_active(token_id):
                    return _unauthorized_response()
                return self._retired_response(job)

        if not self._token_store.is_active(token_id):
            return _unauthorized_response()
        if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
            return self._retired_response(job)
        if job.status in ("queued", "running"):
            return web.json_response(
                {
                    "ok": True,
                    "job_id": job.job_id,
                    "status": job.status,
                    "poll_after_seconds": POLL_AFTER_SECONDS,
                },
                status=202,
            )
        return self._serialize_job(job, token_id=token_id)

    async def _run_job(self, job: _SpoolJob, ps: ParseService) -> None:
        job_spool_dir = self.spool_dir / job.job_id
        tmp_norm_dir = self.spool_dir / f".tmp-{job.job_id}"
        try:
            async with self._semaphore:
                async with asyncio.timeout(self._job_timeout):
                    job.status = "running"
                    parse_result = await ps.parse(job.pipeline_url)

                    media_items = (
                        [m for m in to_list(parse_result.media) if m is not None]
                        if parse_result.media is not None
                        else []
                    )
                    non_music_items = [m for m in media_items if not isinstance(m, (MusicFile, MusicRef))]
                    if parse_result.type in (PostType.RICHTEXT, PostType.MUSIC):
                        raise _JobLimitError(
                            422,
                            "unsupported_media",
                            "Richtext or audio-only posts are not supported.",
                        )
                    if not non_music_items:
                        raise _JobLimitError(
                            422,
                            "unsupported_media",
                            "No downloadable photo or video found.",
                        )
                    if len(non_music_items) > self._max_items:
                        raise _JobLimitError(
                            413,
                            "too_many_items",
                            f"Post exceeds maximum of {self._max_items} items.",
                        )

                    reporter = HeadlessStatusReporter()
                    with self._pipeline_factory(
                        job.pipeline_url,
                        job.canonical_url,
                        reporter,
                        parse_result=parse_result,
                        singleflight=False,
                        skip_media_processing=True,
                        t=t_["en-us"],
                    ) as pipeline:
                        result = await pipeline.run()
                        if result is None:
                            err = reporter.error or RuntimeError("Download pipeline failed.")
                            raise err

                        normalizer = self._normalizer_factory(tmp_norm_dir)
                        job_spool_dir.mkdir(parents=True, exist_ok=True)
                        spool_items: list[SpoolItem] = []
                        used_names: set[str] = set()
                        cumulative_bytes = 0
                        for processed in result.processed_list:
                            if processed.source is None or isinstance(processed.source, (MusicFile, MusicRef)):
                                continue
                            item_idx = len(spool_items)
                            if item_idx >= self._max_items:
                                raise _JobLimitError(
                                    413,
                                    "too_many_items",
                                    f"Post exceeds maximum of {self._max_items} items.",
                                )
                            norm = await normalizer.normalize_media_file(processed.source, index=item_idx)
                            if norm.size_bytes > self._max_file_bytes:
                                raise _JobLimitError(
                                    413,
                                    "file_too_large",
                                    f"Media item exceeds maximum size of {self._max_file_bytes} bytes.",
                                )
                            cumulative_bytes += norm.size_bytes
                            if cumulative_bytes > self._max_spool_bytes:
                                raise _JobLimitError(
                                    413,
                                    "file_too_large",
                                    f"Post exceeds maximum spool size of {self._max_spool_bytes} bytes.",
                                )
                            safe_name = _safe_spool_filename(norm.filename, index=item_idx, used=used_names)
                            dest = job_spool_dir / safe_name
                            if dest.resolve().parent != job_spool_dir.resolve():
                                raise _JobLimitError(422, "unsupported_media", "Invalid normalized filename.")
                            os.replace(norm.path, dest)
                            spool_items.append(
                                SpoolItem(
                                    index=item_idx,
                                    kind=norm.kind,
                                    filename=safe_name,
                                    content_type=norm.content_type,
                                    size_bytes=norm.size_bytes,
                                    path=dest,
                                )
                            )
                        if not spool_items:
                            raise _JobLimitError(
                                422,
                                "unsupported_media",
                                "No downloadable photo or video found.",
                            )

                    retired = False
                    async with self._lock:
                        if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
                            retired = True
                        else:
                            now = self._clock()
                            job.items = spool_items
                            job.spool_dir = job_spool_dir
                            job.total_bytes = sum(i.size_bytes for i in spool_items)
                            job.expires_at = now + self._job_ttl
                            job.status = "ready"
                            self._evict_locked(now=now, protect_job_id=job.job_id)
                    if retired:
                        shutil.rmtree(job_spool_dir, ignore_errors=True)
        except asyncio.CancelledError:
            shutil.rmtree(job_spool_dir, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(job_spool_dir, ignore_errors=True)
            status, code, msg = _map_error(exc)
            logger.warning(f"Shortcut job failed: job_id={job.job_id}, status={status}, error={msg}")
            async with self._lock:
                if job.retired_reason is None and self._jobs.get(job.job_id) is job:
                    job.status = "failed"
                    job.error_status = status
                    job.error_code = code
                    job.error_message = msg
                    job.spool_dir = None
                    job.total_bytes = 0
        finally:
            shutil.rmtree(tmp_norm_dir, ignore_errors=True)

    async def handle_get_job(self, request: web.Request) -> web.StreamResponse:
        token_id: str = request[AUTHENTICATED_TOKEN_ID_KEY]
        if not self._token_store.is_active(token_id):
            return web.json_response(
                {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        job_id = request.match_info["job_id"]
        async with self._lock:
            now = self._clock()
            self._evict_locked(now=now, protect_job_id=job_id)
            job = self._jobs.get(job_id)
            if job is None:
                return web.json_response(
                    {"ok": False, "error": "not_found", "message": "Job not found or expired."},
                    status=404,
                )
            return self._serialize_job(job, token_id=token_id)

    async def handle_get_file(self, request: web.Request) -> web.StreamResponse:
        job_id = request.match_info["job_id"]
        raw_index = request.match_info["index"]
        try:
            index = int(raw_index)
        except ValueError:
            return web.json_response({"ok": False, "error": "not_found", "message": "File not found."}, status=404)
        if index < 0:
            return web.json_response({"ok": False, "error": "not_found", "message": "File not found."}, status=404)

        now = self._clock()
        token_id = request.get(AUTHENTICATED_TOKEN_ID_KEY)
        if token_id is None:
            ticket = request.query.get("dl")
            if not ticket:
                return web.json_response(
                    {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
                    status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            token_id = _verify_dl_ticket(self._ticket_key, ticket, job_id=job_id, index=index, now=now)
            if token_id is None or not self._token_store.is_active(token_id):
                return web.json_response(
                    {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
                    status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        elif not self._token_store.is_active(token_id):
            return web.json_response(
                {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        async with self._lock:
            if self._shutting_down:
                return web.json_response(
                    {"ok": False, "error": "service_unavailable", "message": "Service is shutting down."},
                    status=503,
                )
            self._evict_locked(now=now, protect_job_id=job_id)
            job = self._jobs.get(job_id)
            if job is None or job.status != "ready" or index >= len(job.items):
                return web.json_response(
                    {"ok": False, "error": "not_found", "message": "File not found."},
                    status=404,
                )
            item = job.items[index]
            if not item.path.is_file():
                return web.json_response(
                    {"ok": False, "error": "not_found", "message": "File not found."},
                    status=404,
                )
            resp = _OnceFileResponse(
                item.path,
                headers={
                    "Content-Type": item.content_type,
                    "Content-Disposition": f'inline; filename="{item.filename}"',
                    "Cache-Control": "private, no-store",
                    "Accept-Ranges": "bytes",
                },
            )
            job.active_streams += 1
            self._active_stream_count += 1
            self._streams_idle.clear()

        try:
            await resp.prepare(request)
        except (ConnectionResetError, OSError):
            pass
        finally:
            release_task = asyncio.create_task(self._release_stream(job))
            release_task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            try:
                await asyncio.shield(release_task)
            except asyncio.CancelledError:
                with suppress(BaseException):
                    await release_task
                raise
        return resp


def create_jobs_extension(manager: ShortcutJobManager | None = None) -> ShortcutExtension:
    if manager is not None:
        job_manager = manager
    else:
        from services.shortcut_rate_limit import make_post_job_rate_limit_guard

        job_manager = ShortcutJobManager(post_job_guard=make_post_job_rate_limit_guard())

    async def get_file_handler(request: web.Request) -> web.StreamResponse:
        return await job_manager.handle_get_file(request)

    get_file_handler.allow_dl_ticket = True  # type: ignore[attr-defined]

    def register_routes(app: web.Application) -> None:
        app.router.add_post("/api/v1/jobs", job_manager.handle_create_job)
        app.router.add_get("/api/v1/jobs/{job_id}", job_manager.handle_get_job)
        app.router.add_get("/api/v1/jobs/{job_id}/files/{index}", get_file_handler)

    async def on_startup(_app: web.Application) -> None:
        await job_manager.startup()

    async def on_shutdown(_app: web.Application) -> None:
        await job_manager.shutdown()

    return ShortcutExtension(
        register_routes=register_routes,
        on_startup=on_startup,
        on_shutdown=on_shutdown,
    )
