"""Пересылка клиентских событий продуктовой аналитики в приём сервиса (CRM ADR-258 §2).

Путь пересылки — креденшл CRM ``analytics.relay_path``, свой у каждого бэкенда, поэтому
маршрута у него нет: пересылка — ``default`` роутера, до неё доходит только запрос, не
совпавший ни с одним маршрутом, и она обслуживает ``POST`` ровно на действующий путь. Любой
другой запрос, как и путь пересылки при выключенной пересылке, получает собственный ``404``
фреймворка. Путь и ключ читаются из БД на каждом запросе: запись из CRM действует без рестарта.

Без авторизации, без записи в БД, без повторов: тело клиента уходит в приём байт в байт.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
import uuid
from collections.abc import Sequence

import httpx
from sqlalchemy.exc import SQLAlchemyError
from starlette._utils import get_route_path  # функция пути самого роутера, не реэкспортируется
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings
from app.crm.credentials import (
    ANALYTICS_RELAY_PATH,
    ANALYTICS_RELAY_TOKEN,
    CredentialService,
    CredentialUnavailableError,
    relay_path_error,
)

logger = logging.getLogger("app.analytics.relay")

APP_ID_HEADER = "X-Analytics-App-Id"
BODY_LIMIT = 1024 * 1024
# Дольше `proxy_read_timeout 30s` nginx сервиса: медленный приём кончается его собственным 504.
DEADLINE_SECONDS = 45.0
_TIMEOUT = httpx.Timeout(connect=3.0, read=40.0, write=5.0, pool=1.0)
_PASSED_THROUGH = frozenset({200, 400, 401, 403, 413, 429, 503})
_FORWARDED_HEADERS = ("content-type", "content-encoding")
RATE_WINDOW_SECONDS = 60
_BUSY_RETRY_AFTER_SECONDS = 5
_UNAVAILABLE_RETRY_AFTER_SECONDS = 30
_CONFIG_LOG_INTERVAL_SECONDS = 60.0


def _enabled(ingest_url: str, token: str, path: str) -> bool:
    return bool(ingest_url and token and path) and relay_path_error(path) is None


def _shadowed(routes: Sequence[BaseRoute], path: str) -> bool:
    """Маршрут (или его редирект на слэш) забирает ``path`` раньше пересылки."""
    for candidate in (path, path + "/"):
        scope: Scope = {"type": "http", "method": "POST", "path": candidate, "root_path": ""}
        if any(route.matches(scope)[0] is not Match.NONE for route in routes):
            return True
    return False


def _error(status: int, code: str, retry_after: int | None = None) -> Response:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def _app_id(raw: str | None) -> uuid.UUID | None:
    """Только канонический UUID (регистр не важен): без скобок, URN и без дефисов."""
    if raw is None:
        return None
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        return None
    return parsed if str(parsed) == raw.lower() else None


def _trusted_hop(raw: str) -> bool:
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def client_ip(request: Request) -> str | None:
    """IP клиента за цепочкой Traefik → nginx внутри docker-сети.

    Прокси в частных сетях; первый справа адрес ``X-Forwarded-For`` вне частных сетей
    поставил Traefik (недоверенный входящий ``X-Forwarded-For`` он заменяет своим).
    Прямое подключение из публичной сети заголовкам не доверяет.
    """
    peer = request.client.host if request.client else None
    if peer is None or not _trusted_hop(peer):
        return peer
    for hop in reversed(request.headers.get("x-forwarded-for", "").split(",")):
        hop = hop.strip()
        if hop and not _trusted_hop(hop):
            return hop
    return peer


class _IpWindow:
    """Лимит запросов с IP за фиксированное окно 60 с, в памяти процесса (Redis в репо нет)."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._counts: dict[str, int] = {}

    def allow(self, ip: str | None, limit: int) -> bool:
        now = time.monotonic()
        if now - self._started >= RATE_WINDOW_SECONDS:
            # Сброс всего окна держит словарь в пределах числа IP за минуту.
            self._started = now
            self._counts.clear()
        key = ip or "unknown"
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        return count <= limit


def _declared_too_large(request: Request) -> bool:
    try:
        return int(request.headers.get("content-length", "0")) > BODY_LIMIT
    except ValueError:
        return False  # тело всё равно ограничено проверкой при чтении


async def _read_body(request: Request) -> bytes | None:
    """Тело или ``None``, как только оно превысило ``BODY_LIMIT``."""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > BODY_LIMIT:
            return None
    return bytes(body)


def _json_object(content: bytes) -> bool:
    try:
        return isinstance(json.loads(content), dict)
    except ValueError:
        return False


class AnalyticsRelay:
    """Состояние пересылки процесса: клиент httpx, счётчик пересылок, лимит по IP."""

    def __init__(
        self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._credentials: CredentialService | None = None
        self._client: httpx.AsyncClient | None = None
        self._inflight = 0
        self._rate = _IpWindow()
        self._config_logged_at = -_CONFIG_LOG_INTERVAL_SECONDS

    def bind(self, credentials: CredentialService) -> None:
        self._credentials = credentials

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        self._client = None

    async def advertised(self, routes: Sequence[BaseRoute]) -> bool:
        """Фича ``analytics_relay``: пересылка включена и путь не занят маршрутом."""
        if self._credentials is None:
            return False
        try:
            token = await self._credentials.effective(ANALYTICS_RELAY_TOKEN, strict=True)
            path = await self._credentials.effective(ANALYTICS_RELAY_PATH, strict=True)
        except (SQLAlchemyError, OSError, CredentialUnavailableError):
            return False
        return _enabled(self._settings.ANALYTICS_INGEST_URL, token, path) and not _shadowed(
            routes, path
        )

    def handler(self, not_found: ASGIApp) -> ASGIApp:
        """``default`` роутера: пересылка на действующем пути, ``not_found`` везде ещё."""

        async def relay(scope: Scope, receive: Receive, send: Send) -> None:
            ingest_url = self._settings.ANALYTICS_INGEST_URL
            path = get_route_path(scope) if scope["type"] == "http" else ""
            # Дешёвые фильтры сначала: чужой путь не стоит запроса в БД.
            if (
                scope.get("method") != "POST"
                or not ingest_url
                or self._credentials is None
                or relay_path_error(path)
            ):
                await not_found(scope, receive, send)
                return
            # Пока путь не признан путём пересылки, сбой обязан выглядеть как неизвестный путь:
            # собственный ответ был бы общим признаком всех бэкендов.
            relay_path = await self._resolve(ANALYTICS_RELAY_PATH)
            if relay_path is None or relay_path != path:
                await not_found(scope, receive, send)
                return
            token = await self._resolve(ANALYTICS_RELAY_TOKEN)
            if token is None:
                response = _error(503, "relay_unavailable", _UNAVAILABLE_RETRY_AFTER_SECONDS)
            elif not _enabled(ingest_url, token, relay_path):
                await not_found(scope, receive, send)
                return
            else:
                response = await self._relay(Request(scope, receive), ingest_url, token)
            await response(scope, receive, send)

        return relay

    async def _resolve(self, credential_id: str) -> str | None:
        """Действующее значение или ``None``, если БД или записанное значение не читаются."""
        assert self._credentials is not None
        try:
            return await self._credentials.effective(credential_id, strict=True)
        except (SQLAlchemyError, OSError, CredentialUnavailableError) as exc:
            # Во время сбоя сюда попадает каждый подходящий по виду POST: лог раз в минуту.
            now = time.monotonic()
            if now - self._config_logged_at >= _CONFIG_LOG_INTERVAL_SECONDS:
                self._config_logged_at = now
                logger.error(
                    "analytics_relay_config_unavailable",
                    extra={"credential_id": credential_id, "error_type": type(exc).__name__},
                )
            return None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            size = self._settings.ANALYTICS_RELAY_MAX_INFLIGHT
            self._client = httpx.AsyncClient(
                timeout=_TIMEOUT,
                limits=httpx.Limits(max_connections=size, max_keepalive_connections=size),
                verify=True,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            )
        return self._client

    async def _relay(self, request: Request, ingest_url: str, token: str) -> Response:
        app_id = _app_id(request.headers.get(APP_ID_HEADER))
        if app_id is None:
            return _error(400, "invalid_body")
        if not self._rate.allow(
            client_ip(request), self._settings.ANALYTICS_RELAY_RATE_LIMIT_PER_IP
        ):
            return _error(429, "rate_limited", RATE_WINDOW_SECONDS)
        if _declared_too_large(request):
            return _error(413, "payload_too_large")
        try:
            body = await _read_body(request)
        except ClientDisconnect:
            return _error(400, "invalid_body")
        if body is None:
            return _error(413, "payload_too_large")
        # Семафор без ожидания: проверка и увеличение идут без await между ними.
        if self._inflight >= self._settings.ANALYTICS_RELAY_MAX_INFLIGHT:
            return _error(503, "relay_busy", _BUSY_RETRY_AFTER_SECONDS)
        self._inflight += 1
        try:
            return await self._forward(request, body, app_id, ingest_url, token)
        finally:
            self._inflight -= 1

    async def _forward(
        self, request: Request, body: bytes, app_id: uuid.UUID, ingest_url: str, token: str
    ) -> Response:
        headers = {"Authorization": f"Bearer {token}", APP_ID_HEADER: str(app_id)}
        for name in _FORWARDED_HEADERS:
            value = request.headers.get(name)
            if value:
                headers[name] = value
        try:
            async with asyncio.timeout(DEADLINE_SECONDS):
                upstream = await self._get_client().post(
                    f"{ingest_url.rstrip('/')}/v1/events", content=body, headers=headers
                )
        except httpx.PoolTimeout:
            return _error(503, "relay_busy", _BUSY_RETRY_AFTER_SECONDS)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            return _unavailable(type(exc).__name__, None)
        if upstream.status_code not in _PASSED_THROUGH or not _json_object(upstream.content):
            return _unavailable("unexpected_response", upstream.status_code)
        retry_after = upstream.headers.get("retry-after")
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type="application/json",
            headers={"Retry-After": retry_after} if retry_after else None,
        )


def _unavailable(error_type: str, upstream_status: int | None) -> Response:
    # Без тела, IP и заголовков X-Analytics-* (ADR-258 §2 «Наблюдаемость»).
    logger.warning(
        "analytics_relay_upstream_failed",
        extra={"error_type": error_type, "upstream_status": upstream_status},
    )
    return _error(503, "relay_unavailable", _UNAVAILABLE_RETRY_AFTER_SECONDS)
