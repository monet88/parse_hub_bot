import asyncio
import builtins
import errno
import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from yaml import MarkedYAMLError, YAMLError, safe_dump, safe_load

from core import bs
from core.config import (
    SHORTCUT_MIN_TOKEN_LENGTH,
    validate_shortcut_token_name,
    validate_shortcut_token_secret,
)
from log import logger
from utils.redaction import redact_secrets

SHORTCUT_TOKENS_FILE = bs.config_path / "shortcut_tokens.yaml"
MIN_TOKEN_LENGTH = SHORTCUT_MIN_TOKEN_LENGTH

_RAW_YAML_SCALAR_RE = re.compile(
    r"""(?m)(?:^[^:\n]+:[ \t]*|^[ \t]*-[ \t]+)(?:"([^"\n]+)"|'([^'\n]+)'|([^\n#]+))"""
)
_QUOTED_SCALAR_RE = re.compile(r"""(?:"([^"\n]+)"|'([^'\n]+)')""")
_YAML_INDICATOR_TOKEN_RE = re.compile(r"[*&!]+([^\s,\[\]{}'\"#:]+)")
_FLOW_SPLIT_RE = re.compile(r"[\[\]{},:]+")
_TRAILING_COMMENT_RE = re.compile(r"\s+#.*$")


class ShortcutTokenError(ValueError):
    pass


class ShortcutTokenDuplicateError(ShortcutTokenError):
    pass


@dataclass(frozen=True)
class ShortcutTokenInfo:
    name: str
    source: Literal["panel", "env"]
    token_id: str


def _make_token_info(source: Literal["panel", "env"], name: str, secret: str) -> ShortcutTokenInfo:
    token_id = hashlib.sha256(f"{source}:{name}:{secret}".encode()).hexdigest()[:24]
    return ShortcutTokenInfo(name=name, source=source, token_id=token_id)


def _extract_raw_yaml_scalars(raw_text: str) -> list[str]:
    values: set[str] = set()
    for match in _RAW_YAML_SCALAR_RE.finditer(raw_text):
        raw = next((g for g in match.groups() if g), "").strip()
        if len(raw) >= 3:
            values.add(raw)
            stripped = raw.strip("[]{}'\" \t*&!")
            if len(stripped) >= 3:
                values.add(stripped)
        for part in _FLOW_SPLIT_RE.split(raw):
            cleaned = _TRAILING_COMMENT_RE.sub("", part).strip("[]{}'\" \t*&!")
            if len(cleaned) >= 3:
                values.add(cleaned)
    for match in _QUOTED_SCALAR_RE.finditer(raw_text):
        raw = next((g for g in match.groups() if g), "").strip()
        if len(raw) >= 3:
            values.add(raw)
    for match in _YAML_INDICATOR_TOKEN_RE.finditer(raw_text):
        token = match.group(1).strip()
        if len(token) >= 3:
            values.add(token)
    return list(values)


def _redact_yaml_error(err: object, raw_text: str) -> str:
    extra = _extract_raw_yaml_scalars(raw_text)
    if isinstance(err, ValidationError):
        lines: list[str] = []
        for item in err.errors(include_input=False, include_url=False):
            raw_loc = item.get("loc", ())
            loc = (
                ".".join(
                    str(part) if idx == 0 and part == "tokens" else "[REDACTED]"
                    for idx, part in enumerate(raw_loc)
                )
                or "<root>"
            )
            msg = item.get("msg", "validation error")
            lines.append(f"{loc}: {msg} ([REDACTED])")
        return redact_secrets("\n".join(lines) or "Validation error ([REDACTED])", extra)
    if isinstance(err, MarkedYAMLError):
        lines = []
        if err.context:
            lines.append(str(err.context))
        if err.context_mark is not None:
            lines.append(f"  line {err.context_mark.line + 1}, column {err.context_mark.column + 1}: [REDACTED]")
        if err.problem:
            lines.append(str(err.problem))
        if err.problem_mark is not None:
            lines.append(f"  line {err.problem_mark.line + 1}, column {err.problem_mark.column + 1}: [REDACTED]")
        return redact_secrets("\n".join(lines) or "YAML parse error: [REDACTED]", extra)
    return redact_secrets(err, extra)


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


class ShortcutTokensConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    tokens: dict[str, str] = Field(default_factory=dict)

    @field_validator("tokens", mode="before")
    @classmethod
    def _validate_tokens(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("tokens must be a mapping of token names to secrets")
        out: dict[str, str] = {}
        for raw_name, raw_secret in value.items():
            name = validate_shortcut_token_name(raw_name)
            if name in out:
                raise ValueError(f"duplicate token name: {name!r}")
            out[name] = validate_shortcut_token_secret(raw_secret)
        return out

    @classmethod
    def load_config(cls, file: Path) -> "ShortcutTokensConfig":
        try:
            return cls.read_file(file)
        except ShortcutTokenError as e:
            logger.error(str(e))
            raise SystemExit(1) from e

    @classmethod
    def read_file(cls, file: Path) -> "ShortcutTokensConfig":
        if not file.exists():
            return cls()
        decode_error: str | None = None
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            decode_error = f"Invalid shortcut_tokens.yaml encoding: UTF-8 decode failed at byte offset {e.start}"
        if decode_error is not None:
            raise ShortcutTokenError(decode_error)
        syntax_error: str | None = None
        data: Any = None
        try:
            data = safe_load(text)
        except YAMLError as e:
            syntax_error = f"Invalid shortcut_tokens.yaml syntax:\n{_redact_yaml_error(e, text)}"
        if syntax_error is not None:
            raise ShortcutTokenError(syntax_error)
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ShortcutTokenError("shortcut_tokens.yaml top-level must be a mapping")
        config_error: str | None = None
        try:
            return cls(**data)
        except Exception as e:
            config_error = f"Invalid shortcut_tokens.yaml config:\n{_redact_yaml_error(e, text)}"
        raise ShortcutTokenError(config_error or "Invalid shortcut_tokens.yaml config")

    def save(self, file: Path) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        text = safe_dump({"tokens": self.tokens}, allow_unicode=True, sort_keys=False)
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


class ShortcutTokenStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._panel_tokens: dict[str, str] = dict(ShortcutTokensConfig.load_config(SHORTCUT_TOKENS_FILE).tokens)

    def _entries(self) -> builtins.list[tuple[ShortcutTokenInfo, str, bytes]]:
        entries: builtins.list[tuple[ShortcutTokenInfo, str, bytes]] = []
        for name, secret in self._panel_tokens.items():
            entries.append((_make_token_info("panel", name, secret), secret, hashlib.sha256(secret.encode()).digest()))
        for name, secret in bs.shortcut_api_tokens.items():
            entries.append((_make_token_info("env", name, secret), secret, hashlib.sha256(secret.encode()).digest()))
        return entries

    def list(self) -> builtins.list[ShortcutTokenInfo]:
        return [info for info, _, _ in self._entries()]

    def has_tokens(self) -> bool:
        return bool(self._panel_tokens or bs.shortcut_api_tokens)

    def is_active(self, token_id: str) -> bool:
        return any(info.token_id == token_id for info, _, _ in self._entries())

    def active_secrets(self) -> builtins.list[str]:
        return [secret for _, secret, _ in self._entries()]

    def verify(self, raw_token: str) -> str | None:
        if not raw_token or len(raw_token) < MIN_TOKEN_LENGTH:
            return None
        candidate = hashlib.sha256(raw_token.encode("utf-8", errors="surrogateescape")).digest()
        matched: str | None = None
        for info, _, expected in self._entries():
            if hmac.compare_digest(candidate, expected):
                matched = info.token_id
        return matched

    async def create(self, name: str, *, file: Path | None = None) -> tuple[ShortcutTokenInfo, str]:
        target = file or SHORTCUT_TOKENS_FILE
        try:
            clean_name = validate_shortcut_token_name(name)
        except ValueError as e:
            raise ShortcutTokenError(str(e)) from e
        async with self._lock:
            if clean_name in self._panel_tokens or clean_name in bs.shortcut_api_tokens:
                raise ShortcutTokenDuplicateError(f"Shortcut token {clean_name!r} already exists")
            secret = secrets.token_urlsafe(24)
            updated = ShortcutTokensConfig(tokens={**self._panel_tokens, clean_name: secret})
            updated.save(target)
            self._panel_tokens = dict(updated.tokens)
            return _make_token_info("panel", clean_name, secret), secret

    async def revoke(self, names: Iterable[str], *, file: Path | None = None) -> builtins.list[str]:
        target = file or SHORTCUT_TOKENS_FILE
        if isinstance(names, str):
            names = (names,)
        to_remove = {name.strip() for name in names if isinstance(name, str) and name.strip()}
        if not to_remove:
            return []
        async with self._lock:
            revoked = [name for name in self._panel_tokens if name in to_remove]
            if not revoked:
                return []
            remaining = {k: v for k, v in self._panel_tokens.items() if k not in to_remove}
            updated = ShortcutTokensConfig(tokens=remaining)
            updated.save(target)
            self._panel_tokens = dict(updated.tokens)
            return revoked

    async def reload(self, *, file: Path | None = None) -> None:
        target = file or SHORTCUT_TOKENS_FILE
        async with self._lock:
            loaded = ShortcutTokensConfig.read_file(target)
            self._panel_tokens = dict(loaded.tokens)


shortcut_token_store = ShortcutTokenStore()
