"""Пересылка продуктовой аналитики (CRM ADR-258 §2) на настоящем PostgreSQL.

Путь и ключ пересылки — креденшлы CRM, читаемые из БД на каждом запросе, поэтому весь HTTP-путь
идёт через приложение и БД; приём сервиса аналитики — ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics import relay
from app.crm import credentials
from app.main import create_app
from tests.conftest import ADMIN_HEADERS as ADMIN
from tests.conftest import ADMIN_PREFIX

INGEST = "https://ingest.example.test"
TOKEN = "par_" + "R3lay" * 8
PATH = "/tavomu/kepari/sodune"
APP_ID = "3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90"
SEND = {"Content-Type": "application/json", "X-Analytics-App-Id": APP_ID}
CREDENTIALS = ADMIN_PREFIX + "/credentials"
EVENTS = b'{"events":[{"name":"app_first_open","installation_id":"i-1"}]}'
MIB = 1024 * 1024

Reply = Callable[[httpx.Request], "httpx.Response | Awaitable[httpx.Response]"]


class Ingest:
    """Приём сервиса аналитики: запоминает пришедшее, отвечает по сценарию."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: Reply = lambda _request: httpx.Response(200, json={"accepted": 1})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.reply(request)
        if not isinstance(answer, httpx.Response):
            answer = await answer
        return answer


class Relay:
    def __init__(self, app: FastAPI, client: AsyncClient, ingest: Ingest) -> None:
        self.app = app
        self.client = client
        self.ingest = ingest

    async def post(self, path: str = PATH, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("content", EVENTS)
        kwargs.setdefault("headers", SEND)
        return await self.client.post(path, **kwargs)


RELAY_ON: dict[str, Any] = {
    "ANALYTICS_INGEST_URL": INGEST,
    "ANALYTICS_RELAY_TOKEN": SecretStr(TOKEN),
    "ANALYTICS_RELAY_PATH": PATH,
    "ANALYTICS_RELAY_RATE_LIMIT_PER_IP": 1200,
    "ANALYTICS_RELAY_MAX_INFLIGHT": 16,
}


@pytest.fixture
def start(settings, engine, fake_fal, _truncate_music):
    """Приложение с пересылкой, включённой через .env (запасные значения креденшлов CRM)."""

    @asynccontextmanager
    async def _start(**update: Any) -> AsyncIterator[Relay]:
        ingest = Ingest()
        app = create_app(
            settings.model_copy(update={**RELAY_ON, **update}),
            fal_factory=lambda _s: fake_fal,
            sessionmaker=async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession),
            engine=engine,
            analytics_transport=httpx.MockTransport(ingest.handle),
        )
        async with LifespanManager(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield Relay(app, client, ingest)

    return _start


@pytest.fixture
async def on(start) -> AsyncIterator[Relay]:
    async with start() as relay_app:
        yield relay_app


@pytest.fixture
def relay_logs() -> Iterator[list[logging.LogRecord]]:
    """Записи логгера пересылки (корневые обработчики заменяет ``setup_logging``)."""
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Collect(level=logging.DEBUG)
    relay.logger.addHandler(handler)
    try:
        yield records
    finally:
        relay.logger.removeHandler(handler)


async def store_raw(engine, credential_id: str, ciphertext: bytes) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO instance_credentials (credential_id, ciphertext) VALUES (:id, :c)"),
            {"id": credential_id, "c": ciphertext},
        )


# Расшифровка AES-GCM этого значения не проходит: записанное из CRM не читается.
UNREADABLE = b"\x00" * 12 + b"\x01" * 32


async def assert_plain_404(on: Relay, response: httpx.Response) -> None:
    """404 пересылки — собственный 404 фреймворка, неотличимый от неизвестного пути."""
    reference = await on.client.post("/NoSuchRoute", content=EVENTS, headers=SEND)
    assert reference.status_code == 404
    assert response.status_code == 404
    assert response.content == reference.content
    assert response.headers["content-type"] == reference.headers["content-type"]
    assert "retry-after" not in response.headers


async def features(on: Relay) -> list[str]:
    response = await on.client.get(ADMIN_PREFIX + "/capabilities", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()["features"]


# --- выключена: 404 ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "off",
    [
        {"ANALYTICS_INGEST_URL": ""},
        {"ANALYTICS_RELAY_TOKEN": SecretStr("")},
        {"ANALYTICS_RELAY_PATH": ""},
    ],
)
async def test_relay_off_without_url_token_or_path_is_404(start, off: dict[str, Any]) -> None:
    async with start(**off) as off_app:
        await assert_plain_404(off_app, await off_app.post())
        assert "analytics_relay" not in await features(off_app)
        assert off_app.ingest.requests == []


async def test_relay_off_is_indistinguishable_from_an_unknown_path(start) -> None:
    async with start(ANALYTICS_RELAY_TOKEN=SecretStr("")) as off_app:
        for method in ("GET", "POST", "PUT", "DELETE"):
            response = await off_app.client.request(method, PATH, headers=SEND)
            reference = await off_app.client.request(method, "/zzz/unknown", headers=SEND)
            assert response.status_code == reference.status_code == 404
            assert response.content == reference.content
        large = await off_app.post(content=b" " * (2 * MIB))
        await assert_plain_404(off_app, large)
        no_app_id = await off_app.post(headers={"Content-Type": "application/json"})
        await assert_plain_404(off_app, no_app_id)
        assert off_app.ingest.requests == []


async def test_relay_disabled_in_crm_overrides_env_and_is_404(on: Relay) -> None:
    assert "analytics_relay" in await features(on)
    written = await on.client.patch(
        f"{CREDENTIALS}/{credentials.ANALYTICS_RELAY_TOKEN}", json={"value": ""}, headers=ADMIN
    )
    assert written.status_code == 200, written.text
    await assert_plain_404(on, await on.post())
    assert "analytics_relay" not in await features(on)
    assert on.ingest.requests == []


async def test_relay_has_no_fixed_events_route(on: Relay) -> None:
    await assert_plain_404(on, await on.post("/v1/analytics/events"))
    assert on.ingest.requests == []


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
async def test_relay_path_answers_only_post(on: Relay, method: str) -> None:
    response = await on.client.request(method, PATH, headers=SEND)
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert on.ingest.requests == []


async def test_relay_other_post_paths_stay_404(on: Relay) -> None:
    for path in (PATH + "x", "/tavomu/kepari", PATH + "/extra"):
        await assert_plain_404(on, await on.post(path))
    assert on.ingest.requests == []


async def test_routes_are_untouched_by_the_relay(on: Relay) -> None:
    assert (await on.client.get("/healthz")).json() == {"status": "ok"}
    # Маршрут API без ключа: свой отказ конвертом API, а не 404 и не пересылка.
    response = await on.client.get("/v1/tokens/balance", headers=SEND)
    assert response.status_code in {400, 401}
    assert "error" in response.json()
    assert on.ingest.requests == []


# --- сбои конфигурации ------------------------------------------------------------------------
async def test_relay_database_failure_reading_path_is_404_and_logged_once_a_minute(
    on: Relay, monkeypatch: pytest.MonkeyPatch, relay_logs: list[logging.LogRecord]
) -> None:
    async def broken(credential_id: str, *, strict: bool = False) -> str:
        raise OperationalError("SELECT 1", {}, OSError("connection refused"))

    monkeypatch.setattr(on.app.state.credential_service, "effective", broken)
    state = on.app.state.analytics_relay
    for _ in range(3):
        await assert_plain_404(on, await on.post())
    # Путь, который пересылка не может обслужить, до БД не доходит.
    assert (await on.post("/Upper/Case")).status_code == 404

    def config_records() -> list[logging.LogRecord]:
        return [r for r in relay_logs if r.getMessage() == "analytics_relay_config_unavailable"]

    [record] = config_records()
    assert record.levelno == logging.ERROR
    assert record.credential_id == "analytics.relay_path"  # type: ignore[attr-defined]
    assert record.error_type == "OperationalError"  # type: ignore[attr-defined]

    # Через минуту сбой снова попадает в лог.
    state._config_logged_at -= 61
    await assert_plain_404(on, await on.post())
    assert len(config_records()) == 2
    assert "analytics_relay" not in await features(on)
    assert on.ingest.requests == []


async def test_relay_undecryptable_path_is_404(on: Relay, engine) -> None:
    await store_raw(engine, credentials.ANALYTICS_RELAY_PATH, UNREADABLE)
    await assert_plain_404(on, await on.post())
    assert "analytics_relay" not in await features(on)
    assert on.ingest.requests == []


async def test_relay_undecryptable_token_on_matched_path_is_503(on: Relay, engine) -> None:
    await store_raw(engine, credentials.ANALYTICS_RELAY_TOKEN, UNREADABLE)
    response = await on.post()
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
    assert on.ingest.requests == []


async def test_relay_path_change_in_crm_applies_to_the_next_request(on: Relay) -> None:
    assert (await on.post()).status_code == 200
    new_path = "/morivu/tesako/lunebi"
    written = await on.client.patch(
        f"{CREDENTIALS}/{credentials.ANALYTICS_RELAY_PATH}",
        json={"value": new_path},
        headers=ADMIN,
    )
    assert written.status_code == 200, written.text
    assert written.json()["effective_after_seconds"] == 0

    await assert_plain_404(on, await on.post(PATH))
    new = await on.post(new_path)
    assert new.status_code == 200, new.text
    assert len(on.ingest.requests) == 2


@pytest.mark.parametrize(
    "value",
    [
        "/Morivu/tesako/lunebi",
        "morivu/tesako/lunebi",
        "/morivu/tesako/lunebi/",
        "/morivu/{id}/lunebi",
        "/docs/tesako/lunebi",
        "/static/tesako/lunebi",
        "/health",
        "/v1/admin/tesako",
    ],
)
async def test_relay_path_bad_value_is_400_without_echo(on: Relay, value: str) -> None:
    response = await on.client.patch(
        f"{CREDENTIALS}/{credentials.ANALYTICS_RELAY_PATH}", json={"value": value}, headers=ADMIN
    )
    assert response.status_code == 400
    assert value not in response.text
    # Ничего не записано: пересылка по-прежнему на пути из .env.
    assert (await on.post()).status_code == 200


async def test_relay_credentials_are_listed_without_values(on: Relay) -> None:
    response = await on.client.get(CREDENTIALS, headers=ADMIN)
    assert response.status_code == 200
    items = {item["credential_id"]: item for item in response.json()["items"]}
    assert items[credentials.ANALYTICS_RELAY_TOKEN]["source"] == "env"
    assert items[credentials.ANALYTICS_RELAY_PATH]["configured"] is True
    assert TOKEN not in response.text and PATH not in response.text


# --- capabilities -----------------------------------------------------------------------------
async def test_capability_advertised_only_while_relay_is_on(on: Relay, start) -> None:
    assert (await features(on)).count("analytics_relay") == 1
    # Путь занят GET-маршрутом сайта: POST получил бы 405, а не пересылку.
    async with start(ANALYTICS_RELAY_PATH="/privacy") as shadowed:
        assert "analytics_relay" not in await features(shadowed)
    async with start(ANALYTICS_RELAY_PATH="/docs/kepari/sodune") as reserved:
        assert "analytics_relay" not in await features(reserved)


async def test_capability_follows_the_crm_overlay(start) -> None:
    async with start(ANALYTICS_RELAY_TOKEN=SecretStr(""), ANALYTICS_RELAY_PATH="") as crm:
        assert "analytics_relay" not in await features(crm)
        for credential_id, value in (
            (credentials.ANALYTICS_RELAY_TOKEN, "par_from-crm"),
            (credentials.ANALYTICS_RELAY_PATH, PATH),
        ):
            written = await crm.client.patch(
                f"{CREDENTIALS}/{credential_id}", json={"value": value}, headers=ADMIN
            )
            assert written.status_code == 200, written.text
        assert "analytics_relay" in await features(crm)
        assert (await crm.post()).status_code == 200
        assert crm.ingest.requests[0].headers["authorization"] == "Bearer par_from-crm"


# --- проверки клиента до приёма ---------------------------------------------------------------
@pytest.mark.parametrize(
    "app_id",
    [None, "", "not-a-uuid", "{3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90}", APP_ID.replace("-", "")],
)
async def test_relay_without_canonical_app_id_is_400(on: Relay, app_id: str | None) -> None:
    headers = {"Content-Type": "application/json"}
    if app_id is not None:
        headers["X-Analytics-App-Id"] = app_id
    response = await on.post(headers=headers)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_body"}
    assert on.ingest.requests == []


async def test_relay_rate_limit_is_per_ip_and_answers_429(start) -> None:
    async with start(ANALYTICS_RELAY_RATE_LIMIT_PER_IP=2) as limited_app:
        # ASGITransport подключается с 127.0.0.1 (частная сеть): IP клиента — из X-Forwarded-For.
        first = {**SEND, "X-Forwarded-For": "93.184.216.7, 172.18.0.2"}
        second = {**SEND, "X-Forwarded-For": "93.184.216.8, 172.18.0.2"}
        for _ in range(2):
            assert (await limited_app.post(headers=first)).status_code == 200
        limited = await limited_app.post(headers=first)
        assert limited.status_code == 429
        assert limited.json() == {"error": "rate_limited"}
        assert limited.headers["retry-after"] == "60"
        assert (await limited_app.post(headers=second)).status_code == 200
        assert len(limited_app.ingest.requests) == 3


async def test_relay_declared_body_over_1_mib_is_413(on: Relay) -> None:
    response = await on.post(content=b" " * (MIB + 1))
    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
    assert on.ingest.requests == []


async def test_relay_streamed_body_over_1_mib_is_413(on: Relay) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b" " * (512 * 1024)

    response = await on.post(content=chunks())
    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
    assert on.ingest.requests == []


async def test_relay_body_of_exactly_1_mib_is_forwarded(on: Relay) -> None:
    body = b" " * MIB
    response = await on.post(content=body)
    assert response.status_code == 200, response.text
    assert on.ingest.requests[0].content == body


async def test_relay_busy_when_inflight_is_exhausted(start) -> None:
    async with start(ANALYTICS_RELAY_MAX_INFLIGHT=1) as busy_app:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def held(_request: httpx.Request) -> httpx.Response:
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"accepted": 1})

        busy_app.ingest.reply = held
        first = asyncio.create_task(busy_app.post())
        try:
            async with asyncio.timeout(10):
                await entered.wait()
            busy = await busy_app.post()
        finally:
            release.set()
        assert (await first).status_code == 200
        assert busy.status_code == 503
        assert busy.json() == {"error": "relay_busy"}
        assert busy.headers["retry-after"] == "5"
        assert len(busy_app.ingest.requests) == 1

        # Слот освобождается по окончании первой пересылки.
        busy_app.ingest.reply = lambda _request: httpx.Response(200, json={"accepted": 1})
        assert (await busy_app.post()).status_code == 200


async def test_relay_busy_on_upstream_pool_timeout(on: Relay) -> None:
    def pool_exhausted(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("no free connection", request=request)

    on.ingest.reply = pool_exhausted
    response = await on.post()
    assert response.status_code == 503
    assert response.json() == {"error": "relay_busy"}
    assert response.headers["retry-after"] == "5"


# --- запрос к приёму --------------------------------------------------------------------------
async def test_relay_forwards_body_bytes_and_encoding_unchanged(on: Relay) -> None:
    body = gzip.compress(EVENTS)
    response = await on.post(
        content=body,
        headers={
            **SEND,
            "X-Analytics-App-Id": APP_ID.upper(),
            "Content-Encoding": "gzip",
            "Authorization": "Bearer client-jwt",
            "X-Analytics-Installation": "i-1",
            "Cookie": "session=1",
        },
    )
    assert response.status_code == 200, response.text

    [sent] = on.ingest.requests
    assert sent.method == "POST"
    assert str(sent.url) == f"{INGEST}/v1/events"
    assert sent.content == body  # по-прежнему gzip: пересылка не распаковывает
    assert sent.headers["content-encoding"] == "gzip"
    assert sent.headers["content-type"] == "application/json"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["x-analytics-app-id"] == APP_ID
    for header in ("x-analytics-installation", "cookie"):
        assert header not in sent.headers
    assert not any("client-jwt" in value for value in sent.headers.values())


async def test_relay_without_content_encoding_sends_none(on: Relay) -> None:
    assert (await on.post()).status_code == 200
    [sent] = on.ingest.requests
    assert sent.content == EVENTS
    assert "content-encoding" not in sent.headers


async def test_relay_uses_the_crm_token_over_env(on: Relay) -> None:
    crm_token = "par_" + "Crm" * 13 + "x"
    written = await on.client.patch(
        f"{CREDENTIALS}/{credentials.ANALYTICS_RELAY_TOKEN}",
        json={"value": crm_token},
        headers=ADMIN,
    )
    assert written.status_code == 200, written.text
    assert crm_token not in written.text
    assert (await on.post()).status_code == 200
    assert on.ingest.requests[0].headers["authorization"] == f"Bearer {crm_token}"


async def test_relay_writes_nothing_to_the_database(on: Relay, engine) -> None:
    assert (await on.post()).status_code == 200
    async with engine.connect() as conn:
        changes = await conn.scalar(text("SELECT count(*) FROM crm_changes"))
        stored = await conn.scalar(text("SELECT count(*) FROM instance_credentials"))
    assert (changes, stored) == (0, 0)


# --- ответ клиенту ----------------------------------------------------------------------------
@pytest.mark.parametrize("status", [200, 400, 401, 403, 413, 429, 503])
async def test_relay_passes_through_ingest_json_object_answers(on: Relay, status: int) -> None:
    body = b'{"accepted": 2,  "rejected": [{"index": 0, "reason": "app_mismatch"}]}'
    on.ingest.reply = lambda _request: httpx.Response(
        status,
        content=body,
        headers={"Content-Type": "application/json; charset=utf-8", "Retry-After": "17"},
    )
    response = await on.post()
    assert response.status_code == status
    assert response.content == body
    assert response.headers["content-type"] == "application/json"
    assert response.headers["retry-after"] == "17"


async def test_relay_passes_through_without_retry_after_when_ingest_sent_none(
    on: Relay,
) -> None:
    response = await on.post()
    assert response.status_code == 200
    assert response.json() == {"accepted": 1}
    assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    ("status", "content"),
    [
        (200, b"<html>ok</html>"),
        (502, b"<html><body>502 Bad Gateway</body></html>"),
        (200, b"[1, 2]"),
        (200, b'"accepted"'),
        (200, b""),
        (500, b'{"error": "internal"}'),
        (404, b'{"detail": "Not Found"}'),
        (302, b"{}"),
    ],
)
async def test_relay_other_ingest_answers_are_503_unavailable(
    on: Relay, relay_logs: list[logging.LogRecord], status: int, content: bytes
) -> None:
    on.ingest.reply = lambda _request: httpx.Response(
        status, content=content, headers={"Retry-After": "17"}
    )
    response = await on.post()
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
    [record] = [r for r in relay_logs if r.getMessage() == "analytics_relay_upstream_failed"]
    assert record.levelno == logging.WARNING
    assert record.error_type == "unexpected_response"  # type: ignore[attr-defined]
    assert record.upstream_status == status  # type: ignore[attr-defined]
    logged = str(record.__dict__)
    assert APP_ID not in logged and "installation_id" not in logged


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timeout"),
        httpx.ReadTimeout("read timeout"),
        httpx.ReadError("connection reset by peer"),
        httpx.RemoteProtocolError("server disconnected without sending a response"),
    ],
)
async def test_relay_transport_failures_are_503_unavailable(
    on: Relay, error: httpx.HTTPError
) -> None:
    def fail(_request: httpx.Request) -> httpx.Response:
        raise error

    on.ingest.reply = fail
    response = await on.post()
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"


async def test_relay_overall_deadline_is_503_unavailable(
    on: Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "DEADLINE_SECONDS", 0.05)
    never = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        await never.wait()
        return httpx.Response(200, json={})

    on.ingest.reply = hang
    response = await on.post()
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
