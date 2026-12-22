import json
import re
from pathlib import Path
from typing import Annotated, Any

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import make_url

from utils.instagram_url import is_instagram_story_url

load_dotenv()

_TOKEN_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SHORTCUT_MIN_TOKEN_LENGTH = 16
SHORTCUT_MAX_TOKEN_NAME_LENGTH = 64


def validate_shortcut_token_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise ValueError("Shortcut token name must be a string")
    name = raw_name.strip()
    if not name or len(name) > SHORTCUT_MAX_TOKEN_NAME_LENGTH:
        raise ValueError(f"Shortcut token name must be 1..{SHORTCUT_MAX_TOKEN_NAME_LENGTH} characters")
    if "|" in name or _TOKEN_CONTROL_RE.search(name):
        raise ValueError("Shortcut token name contains forbidden characters")
    return name


def validate_shortcut_token_secret(raw_secret: Any) -> str:
    if not isinstance(raw_secret, str):
        raise ValueError("Shortcut token secret must be a string")
    if len(raw_secret) < SHORTCUT_MIN_TOKEN_LENGTH:
        raise ValueError(f"Shortcut token secret must be at least {SHORTCUT_MIN_TOKEN_LENGTH} characters")
    if _TOKEN_CONTROL_RE.search(raw_secret) or any(ch.isspace() for ch in raw_secret):
        raise ValueError("Shortcut token secret must not contain whitespace or control characters")
    return raw_secret


class BotSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    bot_token: str = Field(...)
    api_id: str = Field(...)
    api_hash: str = Field(...)
    bot_proxy: str | None = Field(default=None)
    data_path: Path = Field(default=Path("data"))
    language: str = Field(default="en-us")
    admin_ids: Annotated[list[int], NoDecode] = Field(default=[], description="Bot 管理员 ID, 逗号分隔")
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(
        default=[], description="允许使用解析功能的 Telegram 用户 ID, 逗号分隔"
    )
    cache_max_entries: int = Field(default=30000, ge=0, description="缓存最大条数, 0 为不限制")
    cache_disabled: bool = Field(default=False, description="禁用缓存")

    rate_limit_enabled: bool = Field(default=False, description="启用解析速率限制")
    rate_limit_burst: int = Field(default=5, ge=0, description="突发请求阈值, 0 为不限制")
    rate_limit_burst_window: float = Field(default=60, gt=0, description="突发请求统计窗口, 单位秒")
    rate_limit_cooldown: float = Field(default=180, gt=0, description="触发限速后的冷却时间, 单位秒")
    rate_limit_throttle: int = Field(default=1, ge=0, description="冷却期内允许解析次数, 0 为禁止解析")
    rate_limit_throttle_window: float = Field(default=5, gt=0, description="冷却期内允许解析次数对应的统计窗口, 单位秒")
    # chat_id 在 RATE_LIMIT_BURST_WINDOW 秒内达到 RATE_LIMIT_BURST 次解析后，进入 RATE_LIMIT_COOLDOWN 秒冷却期;
    # 冷却期内每 RATE_LIMIT_THROTTLE_WINDOW 秒最多允许 RATE_LIMIT_THROTTLE 次解析.

    download_dir: Path = Path("downloads")

    database_url: str = Field(default="sqlite+aiosqlite:///data/db/database.db")

    debug: bool = Field(default=False)
    debug_skip_cleanup: bool = Field(default=False, description="跳过资源清理")

    demo_mode: bool = Field(default=False, description="启用演示模式")

    cookie_sync_test_urls: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, description="Cookie 同步校验链接, JSON 对象: 平台 -> URL"
    )
    shortcut_api_tokens: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, description="Shortcut API 令牌, JSON 对象: 名称 -> 密钥"
    )
    shortcut_trust_cf_header: bool = Field(
        default=False,
        description="仅在使用 Cloudflared Tunnel 转发 Shortcut API 时启用，信任 CF-Connecting-IP",
    )

    def model_post_init(self, __context: Any) -> None:
        """模型初始化后的操作"""
        self.sessions_path.mkdir(parents=True, exist_ok=True)
        self.config_path.mkdir(parents=True, exist_ok=True)

        url = make_url(self.database_url)
        if url.get_backend_name() == "sqlite" and url.database:
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)

    @property
    def sessions_path(self) -> Path:
        return self.data_path / "sessions"

    @property
    def config_path(self) -> Path:
        return self.data_path / "config"

    @property
    def bot_session_name(self) -> str:
        return f"bot_{self.bot_token.split(':')[0]}"

    @field_validator("bot_proxy", mode="before")
    @classmethod
    def bot_proxy_init(cls, v: str | None) -> str | None:
        """BOT_PROXY= 空串视为未配置"""
        return v or None

    @field_validator("admin_ids", "allowed_user_ids", mode="before")
    @classmethod
    def id_list_init(cls, v: str | list[int]) -> list[int] | list[str]:
        if isinstance(v, str):
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

    @field_validator("data_path", mode="before")
    @classmethod
    def data_path_init(cls, v: str | Path) -> Path:
        p = Path(v) if isinstance(v, str) else v
        p.mkdir(exist_ok=True, parents=True)
        return p

    @field_validator("cookie_sync_test_urls", mode="before")
    @classmethod
    def cookie_sync_test_urls_init(cls, v: Any) -> dict[str, str]:
        if v is None:
            return {}
        if isinstance(v, str):
            if not v.strip():
                return {}
            try:
                v = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError("COOKIE_SYNC_TEST_URLS must be a JSON object") from e
        if not isinstance(v, dict):
            raise ValueError("COOKIE_SYNC_TEST_URLS must be a JSON object mapping platform IDs to URLs")
        urls: dict[str, str] = {}
        for key, value in v.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("COOKIE_SYNC_TEST_URLS must map platform IDs to URL strings")
            urls[key] = value
        unknown = sorted(set(urls) - {"facebook", "threads", "instagram"})
        if unknown:
            raise ValueError(f"COOKIE_SYNC_TEST_URLS contains unsupported platforms: {', '.join(unknown)}")
        if "instagram" in urls and not is_instagram_story_url(urls["instagram"]):
            raise ValueError("COOKIE_SYNC_TEST_URLS['instagram'] must be a valid Instagram Story or Highlight URL")
        return urls

    @field_validator("shortcut_api_tokens", mode="before")
    @classmethod
    def shortcut_api_tokens_init(cls, v: Any) -> dict[str, str]:
        if v is None:
            return {}
        if isinstance(v, str):
            if not v.strip():
                return {}
            try:
                v = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError("SHORTCUT_API_TOKENS must be a JSON object") from e
        if not isinstance(v, dict):
            raise ValueError("SHORTCUT_API_TOKENS must be a JSON object mapping token names to secrets")
        tokens: dict[str, str] = {}
        for raw_name, raw_secret in v.items():
            name = validate_shortcut_token_name(raw_name)
            if name in tokens:
                raise ValueError(f"SHORTCUT_API_TOKENS contains duplicate token name: {name!r}")
            tokens[name] = validate_shortcut_token_secret(raw_secret)
        return tokens


bs = BotSettings()  # type: ignore[call-arg]
