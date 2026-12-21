import asyncio
import functools
import tarfile
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from log import logger
from utils.redaction import redact_error

_tracked_tasks: set[asyncio.Task[Any]] = set()


def _on_tracked_task_done(task: asyncio.Task[Any]) -> None:
    _tracked_tasks.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error(f"后台定时任务异常: {redact_error(exc)}")


def track_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Keep a strong reference to a fire-and-forget asyncio task until completion."""
    task = asyncio.get_running_loop().create_task(coro)
    _tracked_tasks.add(task)
    task.add_done_callback(_on_tracked_task_done)
    return task


async def cancel_tracked_tasks() -> None:
    """Cancel and drain tracked background tasks during shutdown."""
    tasks = list(_tracked_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_cmd(*cmd: str, timeout: float = 30) -> str:
    """运行外部命令并异步读取输出"""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        return ""
    except BaseException:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        raise
    return stdout.decode().strip()


def to_list[T](v: T | Sequence[T]) -> Sequence[T]:
    return v if isinstance(v, Sequence) else [v]


def pack_dir_to_tar_gz(dir_path: str | Path, output_path: str | Path | None = None) -> Path:
    """
    将目录打包为 tar.gz，返回压缩包路径。

    Args:
        dir_path: 要打包的目录
        output_path: 输出压缩包路径；不传则默认生成同名 .tar.gz

    Returns:
        生成的 tar.gz 文件路径
    """
    source_dir = Path(dir_path).resolve()
    if not source_dir.is_dir():
        raise ValueError(f"不是有效目录: {source_dir}")

    if output_path is None:
        output_path = source_dir.with_suffix(".tar.gz")
    else:
        output_path = Path(output_path).resolve()

    with tarfile.open(output_path, "w:gz") as tar:
        tar.add(source_dir, arcname=source_dir.name)

    return output_path


def with_request_id[T](func: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> T:
        request_id = str(uuid.uuid4())[:8]
        with logger.contextualize(req_id=request_id):
            return await func(*args, **kwargs)

    return wrapper


def mask_secret(value: str, stars: int = 6) -> str:
    if not value:
        return ""
    c = min(len(value) // 3, 4)
    return f"{value[:c]}{'*' * stars}{value[-c:]}"


def is_private_chat_type(chat_type: Any) -> bool:
    return str(getattr(chat_type, "name", chat_type)).lower() == "private"
