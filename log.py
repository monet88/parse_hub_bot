import inspect
import logging
import sys
import traceback
from typing import TYPE_CHECKING, Any

import loguru

from utils.redaction import _error_cookie_secrets, redact_secrets

if TYPE_CHECKING:
    from loguru import Logger

logger: "Logger" = loguru.logger.bind(name="Main")


def _redact_record(record: Any) -> None:
    extra = record.setdefault("extra", {})
    extra.setdefault("name", "UNNAMED")
    if extra.get("_redacted"):
        return
    extra["_redacted"] = True
    exception = record.get("exception")
    exc_obj = exception[1] if exception and len(exception) > 1 else None
    extra_secrets = _error_cookie_secrets(exc_obj) if isinstance(exc_obj, BaseException) else ()
    record["message"] = redact_secrets(record["message"], extra_secrets)
    if exception:
        rendered = "".join(traceback.format_exception(*exception))
        record["message"] += "\n" + redact_secrets(rendered, extra_secrets).rstrip()
        record["exception"] = None


def formatter(record: Any) -> str:
    _redact_record(record)
    rid = record["extra"].get("req_id")
    if rid:
        return (
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}:{function}:{line}</cyan> | "
            "<level>[{extra[name]}][{extra[req_id]}] {message}</level>\n"
            "{exception}"
        )
    else:
        return (
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}:{function}:{line}</cyan> | "
            "<level>[{extra[name]}] {message}</level>\n"
            "{exception}"
        )


def setup_logging(debug: bool = False) -> None:
    loguru.logger.configure(patcher=_redact_record)
    logger.remove()

    level = "DEBUG" if debug else "INFO"
    logger.add(sys.stderr, level=level, format=formatter)

    logger.add(
        "logs/bot.log",
        rotation="10 MB",
        retention="14 days",
        compression="gz",
        level="INFO",
        format=formatter,
        enqueue=True,
    )

    if debug:
        logger.debug("调试模式已启用")


class InterceptHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        frame, depth = inspect.currentframe(), 0
        while frame:
            filename = frame.f_code.co_filename
            is_logging = filename == logging.__file__
            is_frozen = "importlib" in filename and "_bootstrap" in filename
            if depth > 0 and not (is_logging or is_frozen):
                break
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


logging.basicConfig(handlers=[InterceptHandler()], level="ERROR", force=True)
setup_logging()
