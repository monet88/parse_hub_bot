import asyncio
import errno
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator
from yaml import YAMLError, safe_dump, safe_load

from core import bs
from log import logger

ACCESS_CONFIG_FILE = bs.config_path / "access.yaml"
_access_lock = asyncio.Lock()


class AccessConfigError(ValueError):
    pass


class AccessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_user_ids: list[int] = []

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _validate_ids(cls, value: Any) -> list[int]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("allowed_user_ids must be a list of positive integers")
        out: list[int] = []
        for item in value:
            if type(item) is not int or item <= 0:
                raise ValueError(f"invalid user id: {item!r}")
            if item not in out:
                out.append(item)
        return out

    @classmethod
    def load_config(cls, file: Path) -> "AccessConfig":
        try:
            return cls.read_file(file)
        except AccessConfigError as e:
            logger.error(str(e))
            raise SystemExit(1) from e

    @classmethod
    def read_file(cls, file: Path) -> "AccessConfig":
        if not file.exists():
            return cls()
        text = file.read_text(encoding="utf-8")
        try:
            data = safe_load(text)
        except YAMLError as e:
            raise AccessConfigError(f"Invalid access.yaml syntax:\n{e}") from e
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise AccessConfigError("access.yaml top-level must be a mapping")
        try:
            return cls(**data)
        except Exception as e:
            raise AccessConfigError(f"Invalid access.yaml config:\n{e}") from e

    def save(self, file: Path) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        text = safe_dump({"allowed_user_ids": self.allowed_user_ids}, allow_unicode=True, sort_keys=False)
        tmp = file.with_name(f"{file.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.replace(tmp, file)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            if e.errno != errno.EBUSY:
                raise
            file.write_text(text, encoding="utf-8")

    def update_from(self, other: "AccessConfig") -> None:
        self.allowed_user_ids = list(other.allowed_user_ids)


access_cfg = AccessConfig.load_config(ACCESS_CONFIG_FILE)


def effective_allowed_user_ids() -> list[int]:
    configured = list(dict.fromkeys([*bs.allowed_user_ids, *access_cfg.allowed_user_ids]))
    return configured or list(dict.fromkeys(bs.admin_ids))


def is_parse_allowed(user_id: int | None) -> bool:
    """Return whether Telegram user ID may use team-member media features."""
    if not user_id:
        return False
    return user_id in effective_allowed_user_ids()


async def add_allowed_users(user_ids: Iterable[int], *, file: Path | None = None) -> list[int]:
    """Persist new allowed Telegram user IDs atomically and apply immediately."""
    target = file or ACCESS_CONFIG_FILE
    async with _access_lock:
        before = set(effective_allowed_user_ids())
        env_ids = set(bs.allowed_user_ids)
        current = list(access_cfg.allowed_user_ids)
        if not env_ids and not current and bs.admin_ids:
            for admin_id in bs.admin_ids:
                if admin_id > 0 and admin_id not in current:
                    current.append(admin_id)
        added: list[int] = []
        for uid in user_ids:
            if type(uid) is not int or uid <= 0:
                continue
            if uid in env_ids or uid in current:
                continue
            current.append(uid)
            if uid not in before:
                added.append(uid)
        if not added:
            return []
        updated = AccessConfig(allowed_user_ids=current)
        updated.save(target)
        access_cfg.update_from(updated)
        return added


async def remove_allowed_users(user_ids: Iterable[int], *, file: Path | None = None) -> int:
    """Remove panel-managed allowed user IDs atomically and apply immediately."""
    target = file or ACCESS_CONFIG_FILE
    to_remove = set(user_ids)
    if not to_remove:
        return 0
    async with _access_lock:
        remaining = [uid for uid in access_cfg.allowed_user_ids if uid not in to_remove]
        removed = len(access_cfg.allowed_user_ids) - len(remaining)
        if not removed:
            return 0
        updated = AccessConfig(allowed_user_ids=remaining)
        updated.save(target)
        access_cfg.update_from(updated)
        return removed


async def reload_access_config(*, file: Path | None = None) -> None:
    target = file or ACCESS_CONFIG_FILE
    async with _access_lock:
        access_cfg.update_from(AccessConfig.read_file(target))
