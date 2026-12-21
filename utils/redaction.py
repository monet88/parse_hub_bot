import re
from collections.abc import Iterable

from parsehub.utils.helpers import SecretCookie

_COOKIE_LINE_RE = re.compile(r"^[^\n]*使用的 Cookie:[^\n]*(?:\n|$)", re.MULTILINE)
_PROXY_CREDENTIALS_RE = re.compile(r"""(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/?"'#]+@""")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[^\s]+")
_DL_TICKET_RE = re.compile(r"([?&]dl=)[^&\s\"'<>]+")


def _configured_shortcut_tokens() -> list[str]:
    secrets: list[str] = []
    min_len = 16
    try:
        from core.config import SHORTCUT_MIN_TOKEN_LENGTH

        min_len = SHORTCUT_MIN_TOKEN_LENGTH
    except Exception:
        pass
    try:
        from core import bs

        secrets.extend(v for v in bs.shortcut_api_tokens.values() if isinstance(v, str) and len(v) >= min_len)
    except Exception:
        pass
    try:
        from core.shortcut_tokens import shortcut_token_store

        secrets.extend(v for v in shortcut_token_store.active_secrets() if isinstance(v, str) and len(v) >= min_len)
    except Exception:
        pass
    return secrets


def _configured_cookie_strings() -> list[str]:
    # Lazy import: core.platform_config also logs through this helper while
    # pl_cfg itself is still being constructed.
    try:
        from core import pl_cfg
    except Exception:
        return []
    cookies: list[str] = []
    for platform in pl_cfg.platforms.values():
        for secret in platform.cookies or []:
            value = secret.get_secret_value()
            if value:
                cookies.append(value)
    return cookies


def _cookie_tokens(cookie: str) -> set[str]:
    tokens = {cookie}
    try:
        normalized = SecretCookie.normalize_cookie(cookie) or {}
    except Exception:
        normalized = {}
    for name, secret in normalized.items():
        value = secret.get_secret_value()
        if value:
            tokens.add(f"{name}={value}")
            # Keep non-secret one/two-character cookie values (e.g. ps_l=1)
            # from corrupting unrelated error text.
            if len(value) >= 4:
                tokens.add(value)
    return tokens


def redact_secrets(text: object, extra_secrets: Iterable[str] = ()) -> str:
    """Strip configured cookies, cookie header lines and proxy credentials from text."""
    result = str(text)
    result = _COOKIE_LINE_RE.sub("", result)

    if isinstance(extra_secrets, str):
        extra_secrets = (extra_secrets,)
    tokens: set[str] = {secret for secret in _configured_shortcut_tokens() if secret}
    for cookie in (*_configured_cookie_strings(), *extra_secrets):
        if cookie:
            tokens |= {token for token in _cookie_tokens(str(cookie)) if token}
    for token in sorted(tokens, key=len, reverse=True):
        result = result.replace(token, "[REDACTED]")

    result = _BEARER_RE.sub(r"\1 [REDACTED]", result)
    result = _DL_TICKET_RE.sub(r"\1[REDACTED]", result)
    return _PROXY_CREDENTIALS_RE.sub(r"\1[REDACTED]@", result)


def _error_cookie_secrets(error: BaseException) -> list[str]:
    secrets: list[str] = []
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        cookie = getattr(current, "cookie", None)
        if isinstance(cookie, SecretCookie):
            pairs = cookie.get_value() or {}
            if pairs:
                secrets.append("; ".join(f"{k}={v}" for k, v in pairs.items()))
        elif cookie is not None and hasattr(cookie, "get_secret_value"):
            value = cookie.get_secret_value()
            if isinstance(value, str) and value:
                secrets.append(value)
        elif isinstance(cookie, str) and cookie:
            secrets.append(cookie)
        for attempt in getattr(current, "attempts", ()) or ():
            attempt_error = getattr(attempt, "error", None)
            if isinstance(attempt_error, BaseException):
                stack.append(attempt_error)
        for chained in (current.__cause__, current.__context__):
            if isinstance(chained, BaseException):
                stack.append(chained)
    return secrets


def redact_error(error: BaseException, extra_secrets: Iterable[str] = ()) -> str:
    extras = [extra_secrets] if isinstance(extra_secrets, str) else list(extra_secrets)
    extras.extend(_error_cookie_secrets(error))
    return redact_secrets(str(error) or type(error).__name__, extras)
