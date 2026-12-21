import errno
import os
import random
import re
import secrets
from contextlib import suppress
from pathlib import Path
from typing import Any

from parsehub.types import Platform as PPlatform
from pydantic import AnyUrl, BaseModel, ConfigDict, SecretStr, ValidationError, field_serializer
from yaml import YAMLError, safe_dump, safe_load

from log import logger
from utils.helpers import mask_secret
from utils.redaction import redact_secrets

from .config import bs

logger = logger.bind(name="PlatformConfig")

PLATFORM_CONFIG_FILE = bs.config_path / "platform_config.yaml"
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


class PlatformConfigError(ValueError):
    pass


class MaskedSecretStr(SecretStr):
    def _display(self) -> str:
        value = self._secret_value
        return mask_secret(value)


def url_str(url: AnyUrl) -> str:
    """去掉 AnyUrl 自动补上的根路径 `/`"""
    s = str(url)
    if url.path == "/" and not url.query and not url.fragment and s.endswith("/"):
        return s[:-1]
    return s


class Platform(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    disable_parser_proxy: bool = False
    disable_downloader_proxy: bool = False
    parser_proxies: list[AnyUrl] | None = None
    downloader_proxies: list[AnyUrl] | None = None
    cookies: list[MaskedSecretStr] | None = None

    @field_serializer("cookies")
    def serialize_cookies(self, cookies: list[SecretStr] | None) -> list[str] | None:
        if cookies is None:
            return None
        return ["[REDACTED]"] * len(cookies)

    def roll_cookie(self) -> MaskedSecretStr | None:
        if not self.cookies:
            return None
        return random.choice(self.cookies)

    def roll_parser_proxy(self) -> str | None:
        if not self.parser_proxies:
            return None
        return str(random.choice(self.parser_proxies))

    def roll_downloader_proxy(self) -> str | None:
        if not self.downloader_proxies:
            return None
        return str(random.choice(self.downloader_proxies))

    def to_data(self) -> dict[str, Any]:
        """导出为可写回 yaml 的数据, cookie 为明文"""
        data: dict[str, Any] = {}
        if self.disable_parser_proxy:
            data["disable_parser_proxy"] = True
        if self.disable_downloader_proxy:
            data["disable_downloader_proxy"] = True
        if self.parser_proxies is not None:
            data["parser_proxies"] = [url_str(u) for u in self.parser_proxies]
        if self.downloader_proxies is not None:
            data["downloader_proxies"] = [url_str(u) for u in self.downloader_proxies]
        if self.cookies:
            data["cookies"] = [c.get_secret_value() for c in self.cookies]
        return data


def _cookie_candidates(data: Any) -> list[str]:
    if not isinstance(data, dict) or not isinstance(platforms := data.get("platforms"), dict):
        return []
    candidates: list[str] = []
    for pdata in platforms.values():
        if not isinstance(pdata, dict):
            continue
        cookies = pdata.get("cookies")
        if isinstance(cookies, str):
            candidates.append(cookies)
        elif isinstance(cookies, (list, tuple)):
            candidates.extend(cookie for cookie in cookies if isinstance(cookie, str))
    return candidates


def _strip_yaml_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    if value and value[0] in ("'", '"'):
        return value[1:]
    if value and value[-1] in ("'", '"'):
        return value[:-1]
    return value


def _cookie_candidates_from_text(text: str) -> list[str]:
    """Best-effort cookie extraction from malformed YAML (block/inline lists, scalars, JSON)."""
    candidates: list[str] = []
    in_cookies_block = False
    cookies_indent = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if match := re.match(r"^cookies\s*:(.*)$", stripped):
            rest = match.group(1).strip()
            if rest:
                in_cookies_block = False
                inner = rest.lstrip("[").rstrip("]").strip()
                quoted = re.findall(r"""(['"])(.*?)\1""", inner)
                candidates.extend(val for _, val in quoted if val)
                if inner:
                    cleaned_inner = _strip_yaml_quotes(inner)
                    if cleaned_inner:
                        candidates.append(cleaned_inner)
                    for part in inner.split(","):
                        cleaned = _strip_yaml_quotes(part)
                        if cleaned:
                            candidates.append(cleaned)
            else:
                in_cookies_block = True
                cookies_indent = indent
            continue
        if in_cookies_block:
            if indent <= cookies_indent:
                in_cookies_block = False
            else:
                item = re.sub(r"^-\s*", "", stripped)
                cleaned = _strip_yaml_quotes(item)
                if cleaned:
                    candidates.append(cleaned)
    candidates.extend(re.findall(r"""(?m)^\s*-\s*["']?([^"'\n]*=[^"'\n]*)["']?\s*$""", text))
    return candidates


class PlatformsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    default_parser_proxies: list[AnyUrl] | None = None
    default_downloader_proxies: list[AnyUrl] | None = None
    platforms: dict[str, Platform] = {}

    @classmethod
    def load_config(cls, file: Path) -> "PlatformsConfig":
        try:
            return cls.read_file(file)
        except PlatformConfigError as e:
            logger.error(redact_secrets(str(e)))
            raise SystemExit(1) from e

    @classmethod
    def read_file(cls, file: Path) -> "PlatformsConfig":
        """读取配置文件, 配置有误时抛出 PlatformConfigError"""
        if not file.exists():
            logger.info("未找到 platform_config.yaml, 跳过加载")
            return cls()

        decode_error: str | None = None
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            decode_error = f"platform_config.yaml 编码错误: 无法按 UTF-8 解码 (字节偏移 {e.start})"
        if decode_error is not None:
            raise PlatformConfigError(decode_error)
        syntax_error: str | None = None
        data: Any = None
        try:
            data = safe_load(text)
        except YAMLError as e:
            syntax_error = redact_secrets(f"platform_config.yaml 格式错误:\n{e}", _cookie_candidates_from_text(text))
        if syntax_error is not None:
            raise PlatformConfigError(syntax_error)

        if not data:
            logger.info("platform_config.yaml 为空, 跳过加载")
            return cls()

        pc = cls.from_data(data)
        logger.debug(redact_secrets(f"已载入平台配置: {pc.model_dump_json(indent=4)}"))
        return pc

    @classmethod
    def parse_text(cls, text: str) -> "PlatformsConfig":
        """解析 yaml 文本, 配置有误时抛出 PlatformConfigError"""
        syntax_error: str | None = None
        data: Any = None
        try:
            data = safe_load(text)
        except YAMLError as e:
            syntax_error = redact_secrets(f"platform_config.yaml 格式错误:\n{e}", _cookie_candidates_from_text(text))
        if syntax_error is not None:
            raise PlatformConfigError(syntax_error)
        return cls.from_data(data) if data else cls()

    @classmethod
    def from_data(cls, data: Any) -> "PlatformsConfig":
        if not isinstance(data, dict):
            raise PlatformConfigError("platform_config.yaml 顶层必须是键值对")

        candidates = _cookie_candidates(data)
        platforms = {}
        raw_platforms = data.get("platforms")
        if raw_platforms is not None:
            if not isinstance(raw_platforms, dict):
                raise PlatformConfigError("platform_config.yaml 的 platforms 必须是键值对")
            pid_list = [p.id for p in PPlatform]
            for name, pdata in raw_platforms.items():
                if name not in pid_list:
                    raise PlatformConfigError(f"平台 [{name}] 不存在, 支持的平台id: {pid_list}")

                if not pdata:
                    continue

                platform_error: str | None = None
                try:
                    platforms[name] = Platform(**pdata)
                except (ValidationError, TypeError) as e:
                    platform_error = redact_secrets(f"平台 [{name}] 配置错误:\n{e}", candidates)
                if platform_error is not None:
                    raise PlatformConfigError(platform_error)

        config_error: str | None = None
        try:
            return cls(
                default_parser_proxies=cls._2l(data.get("default_parser_proxies", None)),
                default_downloader_proxies=cls._2l(data.get("default_downloader_proxies", None)),
                platforms=platforms,
            )
        except ValidationError as e:
            config_error = redact_secrets(f"全局默认代理配置错误:\n{e}", candidates)
        raise PlatformConfigError(config_error or "全局默认代理配置错误")

    def to_data(self) -> dict[str, Any]:
        """导出为可写回 yaml 的数据, cookie 为明文"""
        data: dict[str, Any] = {}
        if self.default_parser_proxies is not None:
            data["default_parser_proxies"] = [url_str(u) for u in self.default_parser_proxies]
        if self.default_downloader_proxies is not None:
            data["default_downloader_proxies"] = [url_str(u) for u in self.default_downloader_proxies]
        platforms = {pid: pdata for pid, p in self.platforms.items() if (pdata := p.to_data())}
        if platforms:
            data["platforms"] = platforms
        return data

    @staticmethod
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

    def save(self, file: Path) -> None:
        """原子写入配置文件; 文件被单独挂载 (Docker bind mount) 无法替换时退回直接覆盖写入"""
        file.parent.mkdir(parents=True, exist_ok=True)
        text = safe_dump(self.to_data(), allow_unicode=True, sort_keys=False)
        tmp = file.with_name(f".{file.name}.{secrets.token_hex(6)}.tmp")
        if os.name != "nt":
            self._write_posix_0600(tmp, text, exclusive=True)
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
                self._write_posix_0600(file, text, exclusive=False)
            else:
                file.write_text(text, encoding="utf-8")
        if os.name == "nt":
            with suppress(OSError):
                os.chmod(file, 0o600)

    def update_from(self, other: "PlatformsConfig") -> None:
        """原地替换为另一份配置, 已导入 pl_cfg 的模块会同步看到新值"""
        for name in type(self).model_fields:
            setattr(self, name, getattr(other, name))

    @staticmethod
    def _2l[T](v: T | list[T] | None) -> list[T] | None:
        if v is None:
            return None
        if isinstance(v, list):
            return v
        return [v]

    def get(self, platform_id: str) -> Platform | None:
        return self.platforms.get(platform_id)

    def roll_cookie(self, platform_id: str) -> MaskedSecretStr | None:
        if not (pc := self.get(platform_id)):
            return None
        return pc.roll_cookie()

    def roll_parser_proxy(self, platform_id: str) -> str | None:
        if not (pc := self.get(platform_id)):
            pc = Platform()
        if pc.disable_parser_proxy:
            return None

        if platform_proxy := pc.roll_parser_proxy():
            return platform_proxy
        if self.default_parser_proxies:
            return str(random.choice(self.default_parser_proxies))
        return None

    def roll_downloader_proxy(self, platform_id: str) -> str | None:
        if not (pc := self.get(platform_id)):
            pc = Platform()
        if pc.disable_downloader_proxy:
            return None

        if platform_proxy := pc.roll_downloader_proxy():
            return platform_proxy
        if self.default_downloader_proxies:
            return str(random.choice(self.default_downloader_proxies))
        return None


pl_cfg = PlatformsConfig.load_config(PLATFORM_CONFIG_FILE)
