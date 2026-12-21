import asyncio
import builtins
import errno
import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from yaml import YAMLError, safe_dump, safe_load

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

_RAW_YAML_VALUE_RE = re.compile(r":[ \t]*['\"]?([^\s#,\[\]{}'\"]+)")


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


def _redact_yaml_error(err: object, raw_text: str) -> str:
    extra = [m.group(1) for m in _RAW_YAML_VALUE_RE.finditer(raw_text) if len(m.group(1)) >= MIN_TOKEN_LENGTH]
    return redact_secrets(err, extra)


class ShortcutTokensConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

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
        text = file.read_text(encoding="utf-8")
        try:
            data = safe_load(text)
        except YAMLError as e:
            raise ShortcutTokenError(f"Invalid shortcut_tokens.yaml syntax:\n{_redact_yaml_error(e, text)}") from e
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ShortcutTokenError("shortcut_tokens.yaml top-level must be a mapping")
        try:
            return cls(**data)
        except Exception as e:
            raise ShortcutTokenError(f"Invalid shortcut_tokens.yaml config:\n{_redact_yaml_error(e, text)}") from e

    def save(self, file: Path) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        text = safe_dump({"tokens": self.tokens}, allow_unicode=True, sort_keys=False)
        tmp = file.with_name(f"{file.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        try:
            os.replace(tmp, file)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            if e.errno != errno.EBUSY:
                raise
            file.write_text(text, encoding="utf-8")
        try:
            os.chmod(file, 0o600)
        except OSError:
            pass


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
