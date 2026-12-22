import re
import sys
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from urllib.parse import quote, unquote

from parsehub.utils.helpers import SecretCookie

_EPHEMERAL_SECRETS_LOCK = threading.Lock()
_EPHEMERAL_SECRETS: Counter[str] = Counter()

_COOKIE_LINE_RE = re.compile(r"^[^\n]*使用的 Cookie:[^\n]*(?:\n|$)", re.MULTILINE)
_PROXY_CREDENTIALS_RE = re.compile(r"""(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/?"'#]+@""")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[^\s]+")
_DL_TICKET_RE = re.compile(r"([?&]dl=)[^&\s\"'<>]+")


def _loaded_bs() -> object | None:
    for mod_name in ("core", "core.config"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "bs"):
            return getattr(mod, "bs", None)
    return None


def _configured_shortcut_tokens() -> list[str]:
    secrets: list[str] = []
    min_len = 16
    cfg_mod = sys.modules.get("core.config")
    if cfg_mod is not None:
        configured_min = getattr(cfg_mod, "SHORTCUT_MIN_TOKEN_LENGTH", None)
        if isinstance(configured_min, int) and configured_min > 0:
            min_len = configured_min

    bs_obj = _loaded_bs()
    api_tokens = getattr(bs_obj, "shortcut_api_tokens", None) if bs_obj is not None else None
    if isinstance(api_tokens, dict):
        secrets.extend(v for v in api_tokens.values() if isinstance(v, str) and len(v) >= min_len)

    tokens_mod = sys.modules.get("core.shortcut_tokens")
    store = getattr(tokens_mod, "shortcut_token_store", None) if tokens_mod is not None else None
    if store is not None:
        try:
            secrets.extend(v for v in store.active_secrets() if isinstance(v, str) and len(v) >= min_len)
        except Exception:
            pass
    return secrets


def _configured_bot_secrets() -> list[str]:
    bs_obj = _loaded_bs()
    if bs_obj is None:
        return []
    secrets: list[str] = []
    for attr in ("bot_token", "api_hash"):
        value = getattr(bs_obj, attr, None)
        if isinstance(value, str) and len(value) >= 8:
            secrets.append(value)
    return secrets


def _configured_cookie_strings() -> list[str]:
    pl_cfg = None
    for mod_name in ("core", "core.platform_config"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "pl_cfg"):
            pl_cfg = getattr(mod, "pl_cfg", None)
            break
    if pl_cfg is None or not hasattr(pl_cfg, "platforms"):
        return []
    cookies: list[str] = []
    for platform in pl_cfg.platforms.values():
        for secret in platform.cookies or []:
            value = secret.get_secret_value()
            if value:
                cookies.append(value)
    return cookies


def _ephemeral_secret_strings() -> list[str]:
    with _EPHEMERAL_SECRETS_LOCK:
        return list(_EPHEMERAL_SECRETS.keys())


@contextmanager
def ephemeral_redaction_secrets(secrets: Iterable[str] | str) -> Iterator[None]:
    """Temporarily register unpersisted secrets (such as candidate cookies) for redaction.

    Reference-counted under a lock so overlapping async validations and background
    logging sinks scrub active candidate secrets until every holder exits.
    """
    raw_items = (secrets,) if isinstance(secrets, str) else tuple(secrets)
    registered = [str(item) for item in raw_items if item]
    if not registered:
        yield
        return
    with _EPHEMERAL_SECRETS_LOCK:
        for item in registered:
            _EPHEMERAL_SECRETS[item] += 1
    try:
        yield
    finally:
        with _EPHEMERAL_SECRETS_LOCK:
            for item in registered:
                remaining = _EPHEMERAL_SECRETS.get(item, 0) - 1
                if remaining > 0:
                    _EPHEMERAL_SECRETS[item] = remaining
                else:
                    _EPHEMERAL_SECRETS.pop(item, None)


def _cookie_tokens(cookie: str) -> set[str]:
    tokens = {cookie}
    decoded_cookie = unquote(cookie)
    if decoded_cookie and decoded_cookie != cookie and len(decoded_cookie) >= 4:
        tokens.add(decoded_cookie)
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
            decoded = unquote(value)
            if decoded and decoded != value:
                tokens.add(f"{name}={decoded}")
                if len(decoded) >= 4:
                    tokens.add(decoded)
            encoded = quote(value, safe="")
            if encoded and encoded != value:
                tokens.add(f"{name}={encoded}")
                if len(value) >= 4 and len(encoded) >= 4:
                    tokens.add(encoded)
    return tokens


def redact_secrets(text: object, extra_secrets: Iterable[str] = ()) -> str:
    """Strip configured cookies, cookie header lines and proxy credentials from text."""
    result = str(text)
    result = _COOKIE_LINE_RE.sub("", result)

    if isinstance(extra_secrets, str):
        extra_secrets = (extra_secrets,)
    tokens: set[str] = {secret for secret in (*_configured_shortcut_tokens(), *_configured_bot_secrets()) if secret}
    for cookie in (*_configured_cookie_strings(), *_ephemeral_secret_strings(), *extra_secrets):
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
