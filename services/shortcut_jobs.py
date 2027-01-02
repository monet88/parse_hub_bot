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
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from aiohttp import web
from parsehub.errors import (
    ContentUnavailableError,
    DownloadError,
    LoginRequiredError,
    ParseError,
    ParseHubError,
    UnsupportedError,
)
from parsehub.types import MusicFile, MusicRef, PostType

from core import bs
from core.shortcut_tokens import ShortcutTokenStore, shortcut_token_store
from i18n import t_
from log import logger
from services.gallery_media import GalleryMediaError, GalleryMediaNormalizer, UnsupportedGalleryMediaError
from services.instagram_story import StoryItemLimitError
from services.instagram_url import is_instagram_story_url
from services.parser import ParseService, classify_validation_error
from services.pipeline import ParsePipeline, StatusReporter
from services.shopee_video import is_shopee_url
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
    alias_urls: set[str] = field(default_factory=set)
    deduped_to: _SpoolJob | None = None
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
_HOST_PATH_RE = re.compile(
    r"""(?:[A-Za-z]:\\[^\s"'<>]+|\\\\[A-Za-z0-9._$-]+\\[^\s"'<>]+|"""
    r"""/(?:var|tmp|home|Users|root|etc|opt|srv|mnt|private|run|usr|working_dir)/[^\s"'<>]*)"""
)


def _sanitize_client_message(text: str, *, fallback: str = "Download job failed.") -> str:
    cleaned = _HOST_PATH_RE.sub("[path]", redact_secrets(text)).strip()
    return cleaned or fallback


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
        return exc.status, exc.code, _sanitize_client_message(exc.message, fallback="Request exceeds job limits.")
    if isinstance(exc, StoryItemLimitError):
        return 413, "too_many_items", "Story or highlight exceeds the maximum of 30 items."
    if isinstance(exc, (UnsupportedError, UnsupportedGalleryMediaError)):
        return 422, "unsupported_media", "Unsupported media or post type."
    if isinstance(exc, LoginRequiredError):
        return 502, "upstream_auth_required", "Upstream platform requires authentication."
    if isinstance(exc, ContentUnavailableError):
        return 422, "content_unavailable", "Requested content is unavailable."
    if isinstance(exc, ValueError):
        return 422, "unprocessable_content", "Unable to process the requested URL."
    if isinstance(exc, TimeoutError):
        return 503, "upstream_timeout", "Upstream media fetch timed out."
    if isinstance(exc, (DownloadError, ParseError)):
        status = classify_validation_error(exc)
        if status == 503:
            return 503, "upstream_unavailable", "Upstream platform is temporarily unavailable."
        return 502, "upstream_error", "Failed to fetch media from upstream platform."
    if isinstance(exc, ParseHubError):
        status = classify_validation_error(exc)
        if status == 503:
            return 503, "upstream_unavailable", "Upstream platform is temporarily unavailable."
        return 422, "unprocessable_content", "Unable to process the requested URL."
    if isinstance(exc, (httpx.HTTPError, ConnectionError, socket.gaierror)):
        return 503, "upstream_unavailable", "Upstream platform is temporarily unavailable."
    if isinstance(exc, GalleryMediaError):
        return 502, "media_processing_error", "Failed to process media for gallery delivery."
    return 500, "internal_error", "Internal server error."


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
        self._job_aliases: dict[str, str] = {}
        self._pinned_jobs: dict[str, _SpoolJob] = {}
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._sweeper_task: asyncio.Task[None] | None = None
        self._started: bool = False
        self._shutting_down: bool = False
        self._active_stream_count: int = 0
        self._streams_idle: asyncio.Event = asyncio.Event()
        self._streams_idle.set()

    @property
    def spool_dir(self) -> Path:
        return self._download_dir / SPOOL_DIR_NAME

    def _track_cleanup_task(self, task: asyncio.Task[Any], *, label: str) -> asyncio.Task[Any]:
        self._cleanup_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._cleanup_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                raw_err = redact_error(exc) or type(exc).__name__
                logger.warning(f"Shortcut cleanup task failed ({label}): {raw_err}")

        task.add_done_callback(_on_done)
        return task

    def _schedule_rmtree(self, path: Path) -> asyncio.Task[Any]:
        return self._track_cleanup_task(
            asyncio.create_task(asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)),
            label=f"rmtree({path.name})",
        )

    async def _rmtree_async(self, path: Path) -> None:
        rm_task = self._schedule_rmtree(path)
        await asyncio.shield(rm_task)

    async def _remove_dirs(self, paths: list[Path]) -> None:
        if not paths:
            return
        await asyncio.gather(*(self._rmtree_async(p) for p in paths), return_exceptions=True)

    async def startup(self) -> None:
        self._shutting_down = False
        await self._rmtree_async(self.spool_dir)
        await asyncio.to_thread(self.spool_dir.mkdir, parents=True, exist_ok=True)
        async with self._lock:
            if self._shutting_down:
                return
            self._started = True
        if self._sweeper_task is None or self._sweeper_task.done():
            self._sweeper_task = asyncio.create_task(self._sweep_loop())

    async def shutdown(self) -> None:
        was_started = self._started
        self._started = False
        sweeper = self._sweeper_task
        self._sweeper_task = None
        if sweeper is not None and not sweeper.done():
            sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await sweeper

        async with self._lock:
            self._started = False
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
            self._job_aliases.clear()
            self._pinned_jobs.clear()
        pending_cleanups = list(self._cleanup_tasks)
        if pending_cleanups:
            await asyncio.gather(*pending_cleanups, return_exceptions=True)
        if was_started:
            await self._rmtree_async(self.spool_dir)

    async def _sweep_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_SWEEP_INTERVAL_SECONDS)
                deferred_dirs: list[Path] = []
                async with self._lock:
                    self._evict_locked(now=self._clock(), deferred_dirs=deferred_dirs)
                if deferred_dirs:
                    await self._remove_dirs(deferred_dirs)
        except asyncio.CancelledError:
            raise

    def _total_spool_bytes_locked(self) -> int:
        active = sum(job.total_bytes for job in self._jobs.values())
        pinned = sum(job.total_bytes for job in self._pinned_jobs.values())
        return active + pinned

    def _resolve_job_id_locked(self, job_id: str) -> str:
        cur = job_id
        seen: set[str] = {cur}
        while cur in self._job_aliases:
            nxt = self._job_aliases[cur]
            if nxt in seen:
                break
            seen.add(nxt)
            cur = nxt
        return cur

    def _resolve_dedupe_chain_locked(self, job: _SpoolJob) -> _SpoolJob:
        cur = job
        seen: set[str] = {cur.job_id}
        while cur.deduped_to is not None:
            nxt = cur.deduped_to
            if nxt.job_id in seen:
                break
            seen.add(nxt.job_id)
            cur = nxt
        return cur

    def _record_job_alias_locked(self, alias_id: str, target_id: str) -> None:
        final_target = self._resolve_job_id_locked(target_id)
        if final_target == alias_id:
            return
        for existing_alias, existing_target in list(self._job_aliases.items()):
            if existing_target == alias_id:
                self._job_aliases[existing_alias] = final_target
        self._job_aliases[alias_id] = final_target
        max_aliases = max(16, self._max_jobs * 4)
        while len(self._job_aliases) > max_aliases:
            oldest_key = next(iter(self._job_aliases))
            self._job_aliases.pop(oldest_key, None)

    def _prune_aliases_locked(self) -> None:
        stale = [alias for alias in self._job_aliases if self._resolve_job_id_locked(alias) not in self._jobs]
        for alias in stale:
            self._job_aliases.pop(alias, None)

    def _resolve_job_locked(self, job_id: str) -> _SpoolJob | None:
        return self._jobs.get(self._resolve_job_id_locked(job_id))

    def _find_dedupe_job_locked(
        self,
        url: str,
        *,
        now: float,
        exclude_job: _SpoolJob | None = None,
    ) -> _SpoolJob | None:
        for j in self._jobs.values():
            if j is exclude_job:
                continue
            if (
                (j.canonical_url == url or url in j.alias_urls)
                and j.status in ("queued", "running", "ready")
                and (j.expires_at - now) > DEDUPE_MIN_REMAINING_TTL_SECONDS
            ):
                return j
        return None

    def _retire_job_locked(
        self,
        job: _SpoolJob,
        *,
        reason: str = "evicted",
        deferred_dirs: list[Path] | None = None,
    ) -> None:
        self._jobs.pop(job.job_id, None)
        self._prune_aliases_locked()
        job.retired_reason = reason
        if job.task is not None and not job.task.done():
            job.task.cancel()
        if job.active_streams > 0:
            job.pending_delete = True
            self._pinned_jobs[job.job_id] = job
            return
        job.total_bytes = 0
        if job.spool_dir is not None:
            spool_path = job.spool_dir
            job.spool_dir = None
            if deferred_dirs is not None:
                deferred_dirs.append(spool_path)
            else:
                self._schedule_rmtree(spool_path)

    async def _release_stream(self, job: _SpoolJob) -> None:
        spool_to_remove: Path | None = None
        async with self._lock:
            job.active_streams = max(0, job.active_streams - 1)
            self._active_stream_count = max(0, self._active_stream_count - 1)
            if self._active_stream_count == 0:
                self._streams_idle.set()
            if job.active_streams == 0 and job.pending_delete:
                self._pinned_jobs.pop(job.job_id, None)
                job.total_bytes = 0
                if job.spool_dir is not None:
                    spool_to_remove = job.spool_dir
                    job.spool_dir = None
        if spool_to_remove is not None:
            await self._rmtree_async(spool_to_remove)

    def _evict_locked(
        self,
        now: float,
        *,
        reserve_job_slot: bool = False,
        protect_job_id: str | None = None,
        deferred_dirs: list[Path] | None = None,
    ) -> None:
        expired = [job for job in self._jobs.values() if now >= job.expires_at]
        for job in expired:
            self._retire_job_locked(job, reason="expired", deferred_dirs=deferred_dirs)
        self._prune_aliases_locked()

        max_allowed = self._max_jobs - 1 if reserve_job_slot else self._max_jobs
        if max_allowed < 0:
            max_allowed = 0

        def _is_evictable_idle(j: _SpoolJob) -> bool:
            return (
                j.job_id != protect_job_id
                and j.status in ("failed", "ready")
                and j.active_streams == 0
            )

        def _eviction_order(j: _SpoolJob) -> tuple[int, float]:
            tier = 0 if j.status == "failed" else 1
            return (tier, j.created_at)

        while len(self._jobs) > max_allowed:
            candidates = [j for j in self._jobs.values() if _is_evictable_idle(j)]
            if not candidates:
                break
            victim = min(candidates, key=_eviction_order)
            self._retire_job_locked(victim, deferred_dirs=deferred_dirs)

        while self._total_spool_bytes_locked() > self._max_spool_bytes and self._jobs:
            candidates = [j for j in self._jobs.values() if j.total_bytes > 0 and _is_evictable_idle(j)]
            if not candidates:
                break
            victim = min(candidates, key=_eviction_order)
            self._retire_job_locked(victim, deferred_dirs=deferred_dirs)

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
                    "message": _sanitize_client_message(job.error_message or "Download job failed."),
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

        if not self._token_store.is_active(token_id):
            return _unauthorized_response()

        deferred_dirs: list[Path] = []
        capacity_exhausted = False
        job: _SpoolJob | None = None
        async with self._lock:
            if self._shutting_down or not self._started:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "service_unavailable",
                        "message": "Service is shutting down." if self._shutting_down else "Service is starting up.",
                    },
                    status=503,
                )
            now = self._clock()
            self._evict_locked(now=now, deferred_dirs=deferred_dirs)
            existing = self._find_dedupe_job_locked(candidate_url, now=now)
            if existing is not None:
                job = existing
            else:
                self._evict_locked(now=now, reserve_job_slot=True, deferred_dirs=deferred_dirs)
                if len(self._jobs) >= self._max_jobs:
                    capacity_exhausted = True
                else:
                    job_id = secrets.token_hex(12)
                    job = _SpoolJob(
                        job_id=job_id,
                        canonical_url=candidate_url,
                        pipeline_url=candidate_url,
                        created_at=now,
                        expires_at=now + self._job_ttl,
                        alias_urls={candidate_url},
                    )
                    self._jobs[job_id] = job
                    job.task = asyncio.create_task(self._run_job(job, ps))
        if deferred_dirs:
            await self._remove_dirs(deferred_dirs)
        if capacity_exhausted or job is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "service_unavailable",
                    "message": "Too many active download jobs. Please retry shortly.",
                },
                status=503,
            )

        if wait > 0:
            deadline = time.monotonic() + wait
            while job.task is not None and not job.task.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(job.task), timeout=remaining)
                except TimeoutError:
                    break
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        raise
                    if not self._token_store.is_active(token_id):
                        return _unauthorized_response()
                    async with self._lock:
                        job = self._resolve_dedupe_chain_locked(job)
                        return self._retired_response(job)
                async with self._lock:
                    resolved = self._resolve_dedupe_chain_locked(job)
                if resolved is not job:
                    job = resolved
                else:
                    break

        if not self._token_store.is_active(token_id):
            return _unauthorized_response()
        async with self._lock:
            job = self._resolve_dedupe_chain_locked(job)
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

    @staticmethod
    def _cleanup_raw_item_sync(processed: Any, output_dir: Path | None) -> None:
        if output_dir is None or bs.debug_skip_cleanup:
            return
        try:
            out_root = output_dir.resolve()
        except OSError:
            return
        candidates: list[Path] = []
        src = getattr(processed, "source", None)
        for attr in ("path", "video_path"):
            raw = getattr(src, attr, None)
            if raw:
                candidates.append(Path(raw))
        for extra in getattr(processed, "files", ()) or ():
            if extra:
                candidates.append(Path(extra))
        for candidate in candidates:
            with suppress(OSError):
                if candidate.resolve().is_relative_to(out_root):
                    candidate.unlink(missing_ok=True)

    async def _run_job(self, job: _SpoolJob, ps: ParseService) -> None:
        job_spool_dir = self.spool_dir / job.job_id
        tmp_norm_dir = self.spool_dir / f".tmp-{job.job_id}"
        try:
            async with self._semaphore:
                async with asyncio.timeout(self._job_timeout):
                    job.status = "running"
                    candidate_url = job.pipeline_url
                    raw_url = await ps.get_raw_url(candidate_url)
                    is_fb = ps.is_facebook(candidate_url) or ps.is_facebook(raw_url)
                    pipeline_url = (
                        raw_url
                        if (is_fb or is_instagram_story_url(raw_url) or is_shopee_url(raw_url))
                        else candidate_url
                    )

                    dedupe_dirs: list[Path] = []
                    deduped = False
                    retired_early = False
                    async with self._lock:
                        if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
                            retired_early = True
                        else:
                            now = self._clock()
                            self._evict_locked(now=now, protect_job_id=job.job_id, deferred_dirs=dedupe_dirs)
                            existing = self._find_dedupe_job_locked(raw_url, now=now, exclude_job=job)
                            if existing is not None:
                                existing.alias_urls.add(candidate_url)
                                existing.alias_urls.add(raw_url)
                                job.deduped_to = existing
                                self._jobs.pop(job.job_id, None)
                                self._record_job_alias_locked(job.job_id, existing.job_id)
                                deduped = True
                            else:
                                job.canonical_url = raw_url
                                job.pipeline_url = pipeline_url
                                job.alias_urls.add(raw_url)
                    if dedupe_dirs:
                        await self._remove_dirs(dedupe_dirs)
                    if retired_early or deduped:
                        return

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

                    spool_items: list[SpoolItem] = []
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
                        try:
                            result = await pipeline.run()
                            if result is None:
                                err = reporter.error or RuntimeError("Download pipeline failed.")
                                raise err

                            normalizer = self._normalizer_factory(tmp_norm_dir)
                            await asyncio.to_thread(job_spool_dir.mkdir, parents=True, exist_ok=True)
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
                                await asyncio.to_thread(self._cleanup_raw_item_sync, processed, result.output_dir)
                                if norm.size_bytes > self._max_file_bytes:
                                    await asyncio.to_thread(norm.path.unlink, True)
                                    raise _JobLimitError(
                                        413,
                                        "file_too_large",
                                        f"Media item exceeds maximum size of {self._max_file_bytes} bytes.",
                                    )
                                cumulative_bytes += norm.size_bytes
                                if cumulative_bytes > self._max_spool_bytes:
                                    await asyncio.to_thread(norm.path.unlink, True)
                                    raise _JobLimitError(
                                        413,
                                        "file_too_large",
                                        f"Post exceeds maximum spool size of {self._max_spool_bytes} bytes.",
                                    )

                                step_evict_dirs: list[Path] = []
                                step_retired = False
                                budget_exceeded = False
                                async with self._lock:
                                    if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
                                        step_retired = True
                                        job.total_bytes = 0
                                    else:
                                        job.total_bytes = cumulative_bytes
                                        self._evict_locked(
                                            now=self._clock(),
                                            protect_job_id=job.job_id,
                                            deferred_dirs=step_evict_dirs,
                                        )
                                        if self._total_spool_bytes_locked() > self._max_spool_bytes:
                                            job.total_bytes = cumulative_bytes - norm.size_bytes
                                            budget_exceeded = True
                                if step_evict_dirs:
                                    await self._remove_dirs(step_evict_dirs)
                                if step_retired:
                                    await asyncio.to_thread(norm.path.unlink, True)
                                    break
                                if budget_exceeded:
                                    await asyncio.to_thread(norm.path.unlink, True)
                                    raise _JobLimitError(
                                        503,
                                        "service_unavailable",
                                        "Spool storage is temporarily busy. Please retry shortly.",
                                    )

                                safe_name = _safe_spool_filename(norm.filename, index=item_idx, used=used_names)
                                dest = job_spool_dir / safe_name
                                if dest.resolve().parent != job_spool_dir.resolve():
                                    await asyncio.to_thread(norm.path.unlink, True)
                                    raise _JobLimitError(422, "unsupported_media", "Invalid normalized filename.")
                                await asyncio.to_thread(os.replace, norm.path, dest)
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
                            if not spool_items and not (
                                job.retired_reason is not None or self._jobs.get(job.job_id) is not job
                            ):
                                raise _JobLimitError(
                                    422,
                                    "unsupported_media",
                                    "No downloadable photo or video found.",
                                )
                        finally:
                            cleanup_fn = getattr(pipeline, "cleanup", None)
                            if callable(cleanup_fn):
                                await asyncio.to_thread(cleanup_fn)

                    retired = False
                    ready_evict_dirs: list[Path] = []
                    async with self._lock:
                        if job.retired_reason is not None or self._jobs.get(job.job_id) is not job:
                            retired = True
                            job.total_bytes = 0
                        else:
                            now = self._clock()
                            job.items = spool_items
                            job.spool_dir = job_spool_dir
                            job.total_bytes = sum(i.size_bytes for i in spool_items)
                            job.expires_at = now + self._job_ttl
                            job.status = "ready"
                            self._evict_locked(
                                now=now,
                                protect_job_id=job.job_id,
                                deferred_dirs=ready_evict_dirs,
                            )
                    if ready_evict_dirs:
                        await self._remove_dirs(ready_evict_dirs)
                    if retired:
                        await self._rmtree_async(job_spool_dir)
        except asyncio.CancelledError:
            try:
                async with self._lock:
                    job.spool_dir = None
                    job.total_bytes = 0
            finally:
                rm_task = self._schedule_rmtree(job_spool_dir)
                with suppress(BaseException):
                    await asyncio.shield(rm_task)
            raise
        except Exception as exc:
            with suppress(BaseException):
                await self._rmtree_async(job_spool_dir)
            try:
                status, code, msg = _map_error(exc)
            except Exception:
                status, code, msg = 500, "internal_error", "Internal server error."
            with suppress(Exception):
                raw_err = redact_error(exc) or type(exc).__name__
                logger.warning(
                    f"Shortcut job failed: job_id={job.job_id}, status={status}, code={code}, error={raw_err}"
                )
            async with self._lock:
                if job.retired_reason is None and self._jobs.get(job.job_id) is job:
                    job.status = "failed"
                    job.error_status = status
                    job.error_code = code
                    job.error_message = msg
                    job.spool_dir = None
                    job.total_bytes = 0
                else:
                    job.total_bytes = 0
        finally:
            with suppress(BaseException):
                await self._rmtree_async(tmp_norm_dir)

    async def handle_get_job(self, request: web.Request) -> web.StreamResponse:
        token_id: str = request[AUTHENTICATED_TOKEN_ID_KEY]
        if not self._token_store.is_active(token_id):
            return web.json_response(
                {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        job_id = request.match_info["job_id"]
        deferred_dirs: list[Path] = []
        async with self._lock:
            if self._shutting_down or not self._started:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "service_unavailable",
                        "message": "Service is shutting down." if self._shutting_down else "Service is starting up.",
                    },
                    status=503,
                )
            now = self._clock()
            protect_id = self._resolve_job_id_locked(job_id)
            self._evict_locked(now=now, protect_job_id=protect_id, deferred_dirs=deferred_dirs)
            job = self._resolve_job_locked(job_id)
            if job is None:
                resp: web.Response = web.json_response(
                    {"ok": False, "error": "not_found", "message": "Job not found or expired."},
                    status=404,
                )
            else:
                resp = self._serialize_job(job, token_id=token_id)
        if deferred_dirs:
            await self._remove_dirs(deferred_dirs)
        return resp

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

        deferred_dirs: list[Path] = []
        error_resp: web.Response | None = None
        resp: _OnceFileResponse | None = None
        job: _SpoolJob | None = None
        used_bearer = AUTHENTICATED_TOKEN_ID_KEY in request
        async with self._lock:
            if self._shutting_down or not self._started:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "service_unavailable",
                        "message": "Service is shutting down." if self._shutting_down else "Service is starting up.",
                    },
                    status=503,
                )
            protect_id = self._resolve_job_id_locked(job_id) if used_bearer else job_id
            self._evict_locked(now=now, protect_job_id=protect_id, deferred_dirs=deferred_dirs)
            job = self._resolve_job_locked(job_id) if used_bearer else self._jobs.get(job_id)
            if job is None or job.status != "ready" or index >= len(job.items):
                error_resp = web.json_response(
                    {"ok": False, "error": "not_found", "message": "File not found."},
                    status=404,
                )
            else:
                item = job.items[index]
                if not item.path.is_file():
                    error_resp = web.json_response(
                        {"ok": False, "error": "not_found", "message": "File not found."},
                        status=404,
                    )
                else:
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

        if error_resp is not None or resp is None or job is None:
            if deferred_dirs:
                await self._remove_dirs(deferred_dirs)
            assert error_resp is not None
            return error_resp

        try:
            if deferred_dirs:
                await self._remove_dirs(deferred_dirs)
            await resp.prepare(request)
        except (ConnectionResetError, OSError):
            pass
        finally:
            release_task = self._track_cleanup_task(
                asyncio.create_task(self._release_stream(job)),
                label=f"release_stream({job.job_id})",
            )
            cancelled = False
            while not release_task.done():
                try:
                    await asyncio.shield(release_task)
                except asyncio.CancelledError:
                    cancelled = True
                except BaseException:
                    break
            if cancelled:
                raise asyncio.CancelledError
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

    async def on_post_bind(_app: web.Application) -> None:
        await job_manager.startup()

    async def on_shutdown(_app: web.Application) -> None:
        await job_manager.shutdown()

    return ShortcutExtension(
        register_routes=register_routes,
        on_post_bind=on_post_bind,
        on_shutdown=on_shutdown,
    )
