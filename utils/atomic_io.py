import errno
import os
import secrets
from contextlib import suppress
from pathlib import Path


def _write_posix_0600(path: Path, text: str, *, exclusive: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            with suppress(OSError):
                fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
    except BaseException:
        if fd != -1:
            os.close(fd)
        if exclusive:
            path.unlink(missing_ok=True)
        raise


def atomic_write_secret(file: Path, text: str) -> None:
    """Atomically write secret text with 0o600; fall back to direct overwrite on EBUSY (Docker bind mount)."""
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(f".{file.name}.{secrets.token_hex(6)}.tmp")
    if os.name != "nt":
        _write_posix_0600(tmp, text, exclusive=True)
    else:
        try:
            tmp.write_text(text, encoding="utf-8")
            with suppress(OSError):
                os.chmod(tmp, 0o600)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, file)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        if e.errno != errno.EBUSY:
            raise
        if os.name != "nt":
            _write_posix_0600(file, text, exclusive=False)
        else:
            file.write_text(text, encoding="utf-8")
    if os.name == "nt":
        with suppress(OSError):
            os.chmod(file, 0o600)
