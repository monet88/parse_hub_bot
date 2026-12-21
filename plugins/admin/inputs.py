"""解析管理员在面板里输入的代理、cookie 和允许用户 ID"""

import re

from easy_ai18n import PreLocaleSelector
from pydantic import AnyUrl, TypeAdapter, ValidationError

from core.config import SHORTCUT_MAX_TOKEN_NAME_LENGTH
from core.platform_config import PROXY_SCHEMES

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class InputError(ValueError):
    pass


_url_adapter = TypeAdapter(AnyUrl)


def parse_proxies(_t: PreLocaleSelector, raw: str) -> list[AnyUrl]:
    """一行一个代理地址"""
    result: list[AnyUrl] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            url = _url_adapter.validate_python(line)
        except ValidationError as e:
            raise InputError(_t(f"无效的代理地址: {line}")) from e
        if url.scheme not in PROXY_SCHEMES:
            raise InputError(_t(f"不支持的代理协议: {line}"))
        result.append(url)
    if not result:
        raise InputError(_t("没有收到代理地址"))
    return result


def parse_cookies(_t: PreLocaleSelector, raw: str) -> list[str]:
    """一行一条 cookie, 去掉空行和重复行"""
    cookies = list(dict.fromkeys(line.strip() for line in raw.lstrip("\ufeff").splitlines() if line.strip()))
    if not cookies:
        raise InputError(_t("没有收到 Cookie"))
    return cookies


def parse_user_ids(_t: PreLocaleSelector, raw: str) -> list[int]:
    """解析逗号、空格或换行分隔的正整数 Telegram 用户 ID"""
    tokens = [t for t in re.split(r"[\s,，]+", raw.lstrip("\ufeff").strip()) if t]
    if not tokens:
        raise InputError(_t("没有收到用户 ID"))
    ids: list[int] = []
    for token in tokens:
        if not token.isascii() or not token.isdigit() or (uid := int(token)) <= 0:
            raise InputError(_t(f"无效的用户 ID: {token}"))
        if uid not in ids:
            ids.append(uid)
    return ids


def parse_shortcut_token_name(_t: PreLocaleSelector, raw: str) -> str:
    """解析快捷指令令牌名称"""
    name = raw.strip()
    if not name:
        raise InputError(_t("没有收到令牌名称"))
    if len(name) > SHORTCUT_MAX_TOKEN_NAME_LENGTH:
        raise InputError(_t(f"令牌名称不能超过 {SHORTCUT_MAX_TOKEN_NAME_LENGTH} 个字符"))
    if "|" in name or _CONTROL_CHAR_RE.search(name):
        raise InputError(_t("令牌名称不能包含换行、竖线或控制字符"))
    return name
