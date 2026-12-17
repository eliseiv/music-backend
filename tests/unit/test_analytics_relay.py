"""Пересылка продуктовой аналитики (CRM ADR-258 §2) без HTTP: правила пути, заголовки, IP."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from pydantic import SecretStr
from starlette.requests import Request

from app.analytics import relay
from app.crm import credentials


@pytest.mark.parametrize(
    "value",
    [
        "/tavomu/kepari/sodune",
        "/v1/analytics/events",
        "/a/b/c",
        "/abc_d-e/0x9/z",
        "/healthy/kepari/sodune",  # зарезервирован только первый сегмент `health` целиком
        "/statics/kepari",
        "/v1/adminx/sodune",  # зарезервировано только поддерево `/v1/admin`
        "/" + "a" * 48,
    ],
)
def test_relay_path_valid_values_are_accepted(value: str) -> None:
    assert credentials.relay_path_error(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "tavomu/kepari/sodune",
        "/Tavomu/kepari/sodune",
        "/tavomu/kepari/sodune/",
        "/tavomu//sodune",
        "/tavomu/{id}/sodune",
        "/tavomu/kepari.json",
        "/-tavomu/kepari",
        "/_tavomu/kepari",
        "/tavomu/kepari?x=1",
        "/",
        "",
        "/" + "a" * 49,
        "/" + "/".join(["abcdefghi"] * 21),  # сегменты верные, путь длиннее 200 символов
    ],
)
def test_relay_path_bad_syntax_is_rejected(value: str) -> None:
    assert credentials.relay_path_error(value) == (
        "Expected an absolute path of lowercase segments: /word/word/word"
    )


@pytest.mark.parametrize(
    "value",
    [
        "/health",
        "/healthz/kepari",
        "/ready/kepari/sodune",
        "/metrics",
        "/static/kepari/sodune",  # раздаёт nginx, в api не доходит
        "/docs/kepari",
        "/docsfoo/kepari",
        "/redoc",
        "/openapi/kepari",
        "/v1/admin",
        "/v1/admin/kepari/sodune",
    ],
)
def test_relay_path_reserved_values_are_rejected(value: str) -> None:
    assert credentials.relay_path_error(value) == "Path is reserved by the service"


def _definition(credential_id: str) -> credentials.CredentialDef:
    [definition] = [d for d in credentials.CREDENTIALS if d.credential_id == credential_id]
    return definition


def test_relay_credentials_are_declared_with_env_fallbacks(settings) -> None:
    ids = [d.credential_id for d in credentials.CREDENTIALS]
    assert ids[:3] == ["fal.api_key", "analytics.relay_token", "analytics.relay_path"]
    token = _definition(credentials.ANALYTICS_RELAY_TOKEN)
    path = _definition(credentials.ANALYTICS_RELAY_PATH)
    assert token.value_error is None
    assert path.value_error is credentials.relay_path_error
    configured = settings.model_copy(
        update={
            "ANALYTICS_RELAY_TOKEN": SecretStr("par_env"),
            "ANALYTICS_RELAY_PATH": "/tavomu/kepari/sodune",
        }
    )
    assert token.default(configured) == "par_env"
    assert path.default(configured) == "/tavomu/kepari/sodune"


def test_relay_settings_defaults(settings) -> None:
    fresh = type(settings)(DATABASE_URL="postgresql+asyncpg://x/y", _env_file=None)
    assert fresh.ANALYTICS_INGEST_URL == "https://oteahirwu.shop"
    assert fresh.ANALYTICS_RELAY_TOKEN.get_secret_value() == ""
    assert fresh.ANALYTICS_RELAY_PATH == ""
    assert fresh.ANALYTICS_RELAY_RATE_LIMIT_PER_IP == 1200
    assert fresh.ANALYTICS_RELAY_MAX_INFLIGHT == 16


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90", "3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90"),
        ("3F0C2A8E-5B7D-4C1E-9A6F-2D8B7E4C1A90", "3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90"),
        (None, None),
        ("", None),
        ("not-a-uuid", None),
        ("{3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90}", None),
        ("urn:uuid:3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90", None),
        ("3f0c2a8e5b7d4c1e9a6f2d8b7e4c1a90", None),
    ],
)
def test_app_id_header_accepts_only_a_canonical_uuid(raw: str | None, expected: str | None) -> None:
    parsed = relay._app_id(raw)
    assert (str(parsed) if parsed is not None else None) == expected


def _request(peer: str | None, forwarded: str | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if forwarded is not None:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": headers,
        "client": (peer, 1234) if peer is not None else None,
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        # Traefik → nginx → api: справа адрес Traefik, перед ним — клиент.
        ("172.18.0.5", "93.184.216.7, 172.18.0.2", "93.184.216.7"),
        ("172.18.0.5", "8.8.4.4, 93.184.216.7, 172.18.0.2", "93.184.216.7"),
        ("172.18.0.5", None, "172.18.0.5"),
        ("172.18.0.5", "10.0.0.1, 172.18.0.2", "172.18.0.5"),
        ("127.0.0.1", "garbage, 93.184.216.9", "93.184.216.9"),
        # Прямое подключение из публичной сети: заголовку не доверяем.
        ("93.184.216.50", "8.8.4.4", "93.184.216.50"),
        (None, "8.8.4.4", None),
    ],
)
def test_client_ip_behind_private_proxies(
    peer: str | None, forwarded: str | None, expected: str | None
) -> None:
    assert relay.client_ip(_request(peer, forwarded)) == expected


def test_ip_window_limits_each_ip_and_resets_after_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(relay.time, "monotonic", lambda: now[0])
    window = relay._IpWindow()
    assert [window.allow("93.184.216.7", 2) for _ in range(3)] == [True, True, False]
    assert window.allow("93.184.216.8", 2) is True
    now[0] += 59.9
    assert window.allow("93.184.216.7", 2) is False
    now[0] += 0.2
    assert window.allow("93.184.216.7", 2) is True


def test_shadowed_by_a_route_or_its_trailing_slash() -> None:
    app = FastAPI()
    taken = APIRouter()

    @taken.get("/privacy")
    async def privacy() -> dict[str, str]:
        return {}

    @taken.post("/tavomu/kepari/")
    async def slash() -> dict[str, str]:
        return {}

    app.include_router(taken)
    routes = app.router.routes
    assert relay._shadowed(routes, "/privacy")  # GET-маршрут: POST получит 405, не пересылку
    assert relay._shadowed(routes, "/tavomu/kepari")  # редирект на слэш
    assert not relay._shadowed(routes, "/tavomu/kepari/sodune")


@pytest.mark.parametrize(
    ("ingest_url", "token", "path", "expected"),
    [
        ("https://ingest.example.test", "par_x", "/tavomu/kepari/sodune", True),
        ("", "par_x", "/tavomu/kepari/sodune", False),
        ("https://ingest.example.test", "", "/tavomu/kepari/sodune", False),
        ("https://ingest.example.test", "par_x", "", False),
        ("https://ingest.example.test", "par_x", "/docs/kepari/sodune", False),
    ],
)
def test_enabled_needs_url_token_and_a_valid_path(
    ingest_url: str, token: str, path: str, expected: bool
) -> None:
    assert relay._enabled(ingest_url, token, path) is expected
