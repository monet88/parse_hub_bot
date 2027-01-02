from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from parsehub.types import Platform as ParseHubPlatform


@dataclass(frozen=True, slots=True)
class BotPlatform:
    id: str
    display_name: str

    def __str__(self) -> str:
        return self.display_name


SHOPEE = BotPlatform(id="shopee", display_name="Shopee Video")
BOT_PLATFORMS: tuple[BotPlatform, ...] = (SHOPEE,)
type AnyPlatform = ParseHubPlatform | BotPlatform

BOT_PLATFORM_HELP_ENTRIES: tuple[dict[str, Any], ...] = (
    {"id": SHOPEE.id, "name": SHOPEE.display_name, "supported_types": ["视频"]},
)


def all_platforms() -> tuple[AnyPlatform, ...]:
    return (*ParseHubPlatform, *BOT_PLATFORMS)
