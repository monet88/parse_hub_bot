from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from aiohttp import web
from aiohttp.typedefs import Middleware

from core.shortcut_tokens import ShortcutTokenStore, shortcut_token_store
from log import logger

logger = logger.bind(name="ShortcutAPI")

TOKEN_STORE_KEY = web.AppKey("token_store", ShortcutTokenStore)
BIND_ALL_KEY = web.AppKey("bind_all", bool)
AUTHENTICATED_TOKEN_ID_KEY = web.RequestKey("shortcut_token_id", str)


@dataclass(frozen=True)
class ShortcutExtension:
    register_routes: Callable[[web.Application], None]
    on_startup: Callable[[web.Application], Awaitable[None]] | None = None
    on_shutdown: Callable[[web.Application], Awaitable[None]] | None = None
    on_cleanup: Callable[[web.Application], Awaitable[None]] | None = None
    middlewares: Sequence[Middleware] = ()


def _extract_bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


@web.middleware
async def _auth_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    if not request.path.startswith("/api/v1/"):
        return await handler(request)

    store = request.app[TOKEN_STORE_KEY]
    if not store.has_tokens():
        return web.json_response(
            {"ok": False, "error": "service_unavailable", "message": "Shortcut API is not configured."},
            status=503,
        )

    auth_header = request.headers.get("Authorization")
    matched_handler = request.match_info.handler
    if (
        auth_header is None
        and getattr(matched_handler, "allow_dl_ticket", False)
        and request.query.get("dl")
    ):
        return await handler(request)

    token = _extract_bearer_token(auth_header)
    token_id = store.verify(token) if token is not None else None
    if token_id is None:
        return web.json_response(
            {"ok": False, "error": "unauthorized", "message": "Unauthorized."},
            status=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    request[AUTHENTICATED_TOKEN_ID_KEY] = token_id
    return await handler(request)


async def _health_handler(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def create_shortcut_app(
    *,
    token_store: ShortcutTokenStore | None = None,
    bind_all: bool = False,
    extensions: Sequence[ShortcutExtension] | None = None,
) -> web.Application:
    if extensions is None:
        from services.shortcut_jobs import create_jobs_extension

        ext_list: tuple[ShortcutExtension, ...] = (create_jobs_extension(),)
    else:
        ext_list = tuple(extensions)
    middlewares: list[Middleware] = [_auth_middleware]
    for ext in ext_list:
        middlewares.extend(ext.middlewares)

    app = web.Application(middlewares=middlewares)
    app[TOKEN_STORE_KEY] = token_store if token_store is not None else shortcut_token_store
    app[BIND_ALL_KEY] = bind_all

    app.router.add_get("/health", _health_handler)
    for ext in ext_list:
        ext.register_routes(app)
        if ext.on_startup is not None:
            app.on_startup.append(ext.on_startup)
        if ext.on_shutdown is not None:
            app.on_shutdown.append(ext.on_shutdown)
        if ext.on_cleanup is not None:
            app.on_cleanup.append(ext.on_cleanup)

    return app


class ShortcutEndpoint:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8788,
        *,
        token_store: ShortcutTokenStore | None = None,
        bind_all: bool = False,
        extensions: Sequence[ShortcutExtension] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.token_store = token_store
        self.bind_all = bind_all
        self.extensions = tuple(extensions) if extensions is not None else None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = create_shortcut_app(
            token_store=self.token_store,
            bind_all=self.bind_all,
            extensions=self.extensions,
        )
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, self.host, self.port)
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner = runner
        self._site = site
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) if server is not None else None
        if sockets:
            self.port = sockets[0].getsockname()[1]
        logger.info(f"Shortcut API listening on http://{self.host}:{self.port}")

    async def stop(self) -> None:
        runner = self._runner
        self._runner = None
        self._site = None
        if runner is not None:
            await runner.cleanup()
