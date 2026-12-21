"""Fast MTProto file upload & concurrent media-group helpers for Kurigram."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import io
import math
import os
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from hashlib import md5
from typing import Any, BinaryIO, cast

import pyrogram
from pyrogram import Client, raw, types, utils

PART_SIZE = 512 * 1024
BIG_FILE_THRESHOLD = 10 * 1024 * 1024
BIG_POOL_THRESHOLD = 30 * 1024 * 1024
SMALL_FILE_WORKERS = 4
POOL_SIZE = 4
POOL_WORKERS_PER_SESSION = 2
POOL_IDLE_TIMEOUT = 300.0

type PathType = str | os.PathLike[str]


class MediaUploadPool:
    """Reusable pool of temporary media sessions for large (>30 MiB) MTProto uploads."""

    def __init__(
        self,
        client: Client,
        *,
        pool_size: int = POOL_SIZE,
        idle_timeout: float = POOL_IDLE_TIMEOUT,
    ) -> None:
        self._client = client
        self._pool_size = max(1, pool_size)
        self._idle_timeout = idle_timeout
        self._lock = asyncio.Lock()
        self._dc_id: int | None = None
        self._sessions: list[Any] = []
        self._active_refs: dict[Any, int] = {}
        self._retired: set[Any] = set()
        self._total_leases = 0
        self._last_used: float = 0.0
        self._closed = False
        self._idle_timer: asyncio.TimerHandle | None = None
        self._idle_close_task: asyncio.Task[None] | None = None

    @staticmethod
    def _is_alive(session: Any) -> bool:
        if getattr(session, "_must_stay_stopped", False):
            return False
        state = getattr(session, "state", None)
        state_name = getattr(state, "name", "")
        if state_name in {"STOPPING", "STOPPED"}:
            return False
        is_started = getattr(session, "is_started", None)
        if is_started is not None and hasattr(is_started, "is_set"):
            return bool(is_started.is_set())
        return True

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _on_idle_close_done(self, task: asyncio.Task[None]) -> None:
        if self._idle_close_task is task:
            self._idle_close_task = None
        if not task.cancelled():
            task.exception()

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_timer()
        if self._closed or self._idle_timeout <= 0 or not self._sessions:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _trigger() -> None:
            self._idle_timer = None
            if self._closed or self._total_leases > 0 or not self._sessions:
                return
            task = loop.create_task(self._drain_sessions())
            self._idle_close_task = task
            task.add_done_callback(self._on_idle_close_done)

        self._idle_timer = loop.call_later(self._idle_timeout, _trigger)

    def _retire_or_collect(self, sessions: list[Any]) -> list[Any]:
        to_stop: list[Any] = []
        for sess in sessions:
            if self._active_refs.get(sess, 0) > 0:
                self._retired.add(sess)
            else:
                self._retired.discard(sess)
                to_stop.append(sess)
        return to_stop

    async def _drain_sessions(self) -> None:
        self._cancel_idle_timer()
        async with self._lock:
            self._cancel_idle_timer()
            sessions = list(self._sessions)
            self._sessions.clear()
            self._dc_id = None
            to_stop = self._retire_or_collect(sessions)
        if to_stop:
            await asyncio.gather(*(s.stop() for s in to_stop), return_exceptions=True)

    @contextlib.asynccontextmanager
    async def lease(self, dc_id: int) -> AsyncIterator[list[Any]]:
        async with self._lock:
            if self._closed:
                raise RuntimeError("MediaUploadPool is closed")
            self._cancel_idle_timer()
            try:
                now = time.monotonic()
                expired = (
                    self._idle_timeout > 0
                    and bool(self._sessions)
                    and self._total_leases == 0
                    and (now - self._last_used) > self._idle_timeout
                )
                dc_changed = self._dc_id is not None and self._dc_id != dc_id
                to_stop: list[Any] = []
                if expired or dc_changed:
                    old = list(self._sessions)
                    self._sessions.clear()
                    to_stop.extend(self._retire_or_collect(old))
                else:
                    alive: list[Any] = []
                    dead: list[Any] = []
                    for sess in self._sessions:
                        if self._is_alive(sess):
                            alive.append(sess)
                        else:
                            dead.append(sess)
                    self._sessions = alive
                    to_stop.extend(self._retire_or_collect(dead))

                if to_stop:
                    await asyncio.gather(*(s.stop() for s in to_stop), return_exceptions=True)

                self._dc_id = dc_id
                while len(self._sessions) < self._pool_size:
                    if self._closed:
                        raise RuntimeError("MediaUploadPool is closed")
                    needed = self._pool_size - len(self._sessions)
                    tasks = [
                        asyncio.create_task(self._client.get_session(dc_id, is_media=True, temporary=True))
                        for _ in range(needed)
                    ]
                    try:
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                    except BaseException:
                        for task in tasks:
                            if not task.done() and task.cancelling() == 0:
                                task.cancel()
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                        created_partial = [res for res in results if not isinstance(res, BaseException)]
                        if created_partial:
                            await asyncio.gather(*(s.stop() for s in created_partial), return_exceptions=True)
                        raise
                    created: list[Any] = []
                    first_err: BaseException | None = None
                    for res in results:
                        if isinstance(res, BaseException):
                            if first_err is None:
                                first_err = res
                        else:
                            created.append(res)
                    if self._closed or first_err is not None:
                        if created:
                            await asyncio.gather(*(s.stop() for s in created), return_exceptions=True)
                        if first_err is not None:
                            raise first_err
                        raise RuntimeError("MediaUploadPool is closed")
                    self._sessions.extend(created)

                self._cancel_idle_timer()
                leased = list(self._sessions)
                for sess in leased:
                    self._active_refs[sess] = self._active_refs.get(sess, 0) + 1
                self._total_leases += 1
                self._last_used = time.monotonic()
            except BaseException:
                if self._total_leases == 0 and self._sessions and not self._closed:
                    self._schedule_idle_close()
                raise

        try:
            # shortcut: sessions are reused lazily until idle or error; no adaptive RTT scaling.
            yield leased
        finally:
            release_stop: list[Any] = []
            self._total_leases = max(0, self._total_leases - 1)
            for sess in leased:
                remaining = self._active_refs.get(sess, 0) - 1
                if remaining > 0:
                    self._active_refs[sess] = remaining
                else:
                    self._active_refs.pop(sess, None)
                    if sess in self._retired:
                        self._retired.discard(sess)
                        release_stop.append(sess)
            self._last_used = time.monotonic()
            if self._total_leases == 0 and self._sessions and not self._closed:
                self._schedule_idle_close()
            if release_stop:
                await asyncio.gather(*(s.stop() for s in release_stop), return_exceptions=True)

    async def discard(self, session: Any) -> None:
        if session in self._sessions:
            self._sessions.remove(session)
        if self._active_refs.get(session, 0) > 0:
            self._retired.add(session)
            return
        self._retired.discard(session)
        try:
            await session.stop()
        except Exception:
            pass

    async def close(self) -> None:
        self._closed = True
        self._cancel_idle_timer()
        idle_task = self._idle_close_task
        if idle_task is not None and not idle_task.done():
            await asyncio.gather(idle_task, return_exceptions=True)
        await self._drain_sessions()


async def fast_save_file(
    client: Client,
    pool: MediaUploadPool,
    path: PathType | BinaryIO | None,
    *,
    file_id: int | None = None,
    file_part: int = 0,
    progress: Callable[..., Any] | None = None,
    progress_args: tuple[Any, ...] = (),
) -> raw.types.InputFile | raw.types.InputFileBig | None:
    """Upload file parts in parallel for both <=10 MiB and >10 MiB payloads."""
    if path is None:
        return None
    if file_id is not None:
        await Client.save_file(
            client,
            path,
            file_id=file_id,
            file_part=file_part,
            progress=progress,
            progress_args=progress_args,
        )
        return None

    async with client.save_file_semaphore:
        is_path = isinstance(path, (str, os.PathLike))
        fp: BinaryIO
        if isinstance(path, (str, os.PathLike)):
            fp = cast(BinaryIO, open(path, "rb"))
        elif isinstance(path, io.IOBase):
            fp = cast(BinaryIO, path)
        else:
            raise ValueError("Invalid file. Expected a file path as string or a binary (not text) file pointer")

        try:
            raw_name: Any = os.fsdecode(path) if isinstance(path, (str, os.PathLike)) else getattr(fp, "name", None)
            file_name = (
                os.path.basename(os.fsdecode(raw_name)) if isinstance(raw_name, (str, bytes)) else ""
            ) or "file.jpg"
            fp.seek(0, os.SEEK_END)
            file_size = fp.tell()
            fp.seek(0)

            if file_size == 0:
                raise ValueError("File size equals to 0 B")

            is_premium = bool(client.me and client.me.is_premium)
            file_size_limit_mib = 4000 if is_premium else 2000
            if file_size > file_size_limit_mib * 1024 * 1024:
                raise ValueError(f"Can't upload files bigger than {file_size_limit_mib} MiB")

            total_parts = int(math.ceil(file_size / PART_SIZE))
            is_big = file_size > BIG_FILE_THRESHOLD
            use_pool = file_size > BIG_POOL_THRESHOLD
            upload_file_id = client.rnd_id()
            md5_hash = md5() if not is_big else None
            dc_id = await client.storage.dc_id()
            if dc_id is None:
                raise RuntimeError("Client storage has no active dc_id")

            async with contextlib.AsyncExitStack() as stack:
                if use_pool:
                    sessions = await stack.enter_async_context(pool.lease(dc_id))
                    workers_per_session = POOL_WORKERS_PER_SESSION
                    queue_size = len(sessions) * workers_per_session * 2
                else:
                    sessions = [await client.get_session(dc_id, is_media=True)]
                    workers_per_session = min(SMALL_FILE_WORKERS, max(1, total_parts))
                    queue_size = max(4, workers_per_session * 2)

                queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=queue_size)
                failures: list[Exception] = []
                failed_sessions: list[Any] = []

                async def worker(session: Any) -> None:
                    current_task = asyncio.current_task()
                    while True:
                        rpc = await queue.get()
                        if rpc is None:
                            return
                        if failures:
                            continue
                        try:
                            ok = await session.invoke(rpc)
                            if not ok:
                                raise RuntimeError(f"Telegram rejected file part {rpc.file_part}")
                        except asyncio.CancelledError:
                            if current_task is not None and current_task.cancelling() > 0:
                                raise
                            failures.append(RuntimeError("Upload RPC cancelled by session"))
                            if use_pool and session not in failed_sessions:
                                failed_sessions.append(session)
                        except Exception as exc:
                            failures.append(exc)
                            if use_pool and session not in failed_sessions:
                                failed_sessions.append(session)

                workers = [
                    asyncio.create_task(worker(session))
                    for session in sessions
                    for _ in range(workers_per_session)
                ]

                read_in_thread = is_path
                current_part = file_part
                aborted = False
                try:
                    fp.seek(PART_SIZE * current_part)
                    while True:
                        if failures:
                            break
                        chunk = await asyncio.to_thread(fp.read, PART_SIZE) if read_in_thread else fp.read(PART_SIZE)
                        if not chunk:
                            break

                        if is_big:
                            rpc_obj: Any = raw.functions.upload.SaveBigFilePart(
                                file_id=upload_file_id,
                                file_part=current_part,
                                file_total_parts=total_parts,
                                bytes=chunk,
                            )
                        else:
                            rpc_obj = raw.functions.upload.SaveFilePart(
                                file_id=upload_file_id,
                                file_part=current_part,
                                bytes=chunk,
                            )
                            if md5_hash is not None:
                                md5_hash.update(chunk)

                        await queue.put(rpc_obj)
                        current_part += 1

                        if progress is not None:
                            func = functools.partial(
                                progress,
                                min(current_part * PART_SIZE, file_size),
                                file_size,
                                *progress_args,
                            )
                            if inspect.iscoroutinefunction(progress):
                                await func()
                            else:
                                await asyncio.get_running_loop().run_in_executor(client.executor, func)
                except BaseException:
                    aborted = True
                    raise
                finally:
                    try:
                        if aborted or failures:
                            for w in workers:
                                if not w.done() and w.cancelling() == 0:
                                    w.cancel()
                            await asyncio.gather(*workers, return_exceptions=True)
                        else:
                            try:
                                for _ in workers:
                                    await queue.put(None)
                                await asyncio.gather(*workers)
                            except BaseException:
                                for w in workers:
                                    if not w.done() and w.cancelling() == 0:
                                        w.cancel()
                                await asyncio.gather(*workers, return_exceptions=True)
                                raise
                    finally:
                        for bad_sess in failed_sessions:
                            await pool.discard(bad_sess)

                if failures:
                    raise failures[0]

            if is_big:
                return raw.types.InputFileBig(id=upload_file_id, parts=total_parts, name=file_name)

            assert md5_hash is not None
            return raw.types.InputFile(
                id=upload_file_id,
                parts=total_parts,
                name=file_name,
                md5_checksum=md5_hash.hexdigest(),
            )
        finally:
            if is_path:
                fp.close()


async def fast_send_media_group(
    client: pyrogram.Client,
    chat_id: int | str,
    media: list[
        types.InputMediaPhoto
        | types.InputMediaVideo
        | types.InputMediaAudio
        | types.InputMediaDocument
    ],
    disable_notification: bool | None = None,
    message_thread_id: int | None = None,
    direct_messages_topic_id: int | None = None,
    effect_id: int | None = None,
    reply_parameters: types.ReplyParameters | None = None,
    schedule_date: datetime | timedelta | None = None,
    protect_content: bool | None = None,
    show_caption_above_media: bool | None = None,
    business_connection_id: str | None = None,
    allow_paid_broadcast: bool | None = None,
    paid_message_star_count: int | None = None,
) -> list[types.Message]:
    """Upload album items concurrently (order-preserving) before calling SendMultiMedia."""
    if len(media) <= 1:
        return await Client.send_media_group(
            client,
            chat_id=chat_id,
            media=media,
            disable_notification=disable_notification,
            message_thread_id=message_thread_id,
            direct_messages_topic_id=direct_messages_topic_id,
            effect_id=effect_id,
            reply_parameters=reply_parameters,
            schedule_date=schedule_date,
            protect_content=protect_content,
            show_caption_above_media=show_caption_above_media,
            business_connection_id=business_connection_id,
            allow_paid_broadcast=allow_paid_broadcast,
            paid_message_star_count=paid_message_star_count,
        )

    for item in media:
        if not isinstance(
            item,
            (
                types.InputMediaPhoto,
                types.InputMediaVideo,
                types.InputMediaAudio,
                types.InputMediaDocument,
            ),
        ):
            raise ValueError(f"{item.__class__.__name__} is not a supported type for send_media_group")

    tasks = [asyncio.create_task(item.write(client=client, chat_id=chat_id)) for item in media]
    try:
        uploaded_media = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done() and task.cancelling() == 0:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    multi_media: list[raw.types.InputSingleMedia] = []
    for item, uploaded in zip(media, uploaded_media, strict=True):
        parsed = await utils.parse_text_entities(
            client, item.caption, cast(Any, item.parse_mode), item.caption_entities
        )
        message_text = cast(str, parsed.get("message") or "")
        entities = cast(list[raw.base.MessageEntity] | None, parsed.get("entities"))
        multi_media.append(
            raw.types.InputSingleMedia(
                media=uploaded,
                random_id=client.rnd_id(),
                message=message_text,
                entities=entities,
            )
        )

    peer = await client.resolve_peer(chat_id)
    if peer is None:
        raise ValueError(f"Could not resolve peer: {chat_id}")
    r = await client.invoke(
        raw.functions.messages.SendMultiMedia(
            peer=peer,
            multi_media=multi_media,
            silent=disable_notification,
            reply_to=await utils.get_reply_to(
                client, reply_parameters, message_thread_id, direct_messages_topic_id
            ),
            schedule_date=utils.datetime_to_timestamp(schedule_date),
            noforwards=protect_content,
            invert_media=show_caption_above_media,
            allow_paid_floodskip=allow_paid_broadcast,
            allow_paid_stars=paid_message_star_count,
            effect=effect_id,
        ),
        sleep_threshold=60,
        business_connection_id=business_connection_id,
    )
    return cast(list[types.Message], await utils.parse_messages(client=client, messages=r))
