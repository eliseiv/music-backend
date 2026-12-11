"""CRM Admin API: авторизация и то, что записи из CRM реально действуют."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import create_app
from tests.conftest import ADMIN_HEADERS as H
from tests.conftest import ADMIN_PREFIX as P
from tests.integration.conftest import build_generate_payload


async def _adapty(client, **event):
    body = {"event_datetime": datetime.now(tz=timezone.utc).isoformat(), **event}
    response = await client.post(
        "/v1/billing/adapty/webhook",
        content=json.dumps(body).encode(),
        headers={"Authorization": "Bearer test-adapty-secret"},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _purchase(client, user: str, product: str, event_id: str, **props):
    return await _adapty(
        client,
        event_type="non_subscription_purchase",
        profile_event_id=event_id,
        profile_id=user,
        event_properties={"vendor_product_id": product, **props},
    )


def _mobile(user: str) -> dict[str, str]:
    return {"Authorization": "Bearer testkey", "X-User-Id": user}


async def _balance(client, user: str) -> int:
    response = await client.get("/v1/tokens/balance", headers=_mobile(user))
    return response.json()["available"]


async def _user_id(engine, external_id: str) -> str:
    async with engine.begin() as conn:
        return str(
            await conn.scalar(
                text("SELECT id FROM music_users WHERE external_id = :e"),
                {"e": external_id},
            )
        )


def _app(settings, engine, fake_fal, **update):
    return create_app(
        settings.model_copy(update=update),
        fal_factory=lambda _s: fake_fal,
        sessionmaker=async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        ),
        engine=engine,
    )


# --- auth ---


@pytest.mark.parametrize(
    "path",
    ["/capabilities", "/users", "/products", "/pricing", "/settings", "/credentials"],
)
async def test_admin_requires_key(app_client, path):
    for headers in ({}, {"X-Admin-Key": "wrong"}, {"X-Admin-Key": ""}):
        response = await app_client.get(P + path, headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid admin key"}
    # Ключ мобильного API админский не заменяет.
    response = await app_client.get(P + path, headers={"X-Admin-Key": "testkey"})
    assert response.status_code == 401


async def test_admin_fails_closed_without_configured_secret(settings, engine, fake_fal):
    app = _app(settings, engine, fake_fal, ADMIN_API_KEY=None)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for key in ("", "test-admin-key", "None"):
            response = await client.get(P + "/products", headers={"X-Admin-Key": key})
            assert response.status_code == 401
        assert (await client.get(P + "/products")).status_code == 401


async def test_admin_errors_use_detail_envelope(app_client):
    bad = await app_client.get(P + "/users", params={"limit": 101}, headers=H)
    assert bad.status_code == 400 and set(bad.json()) == {"detail"}
    missing = await app_client.get(P + "/costs/daily", headers=H)
    assert missing.status_code == 400 and set(missing.json()) == {"detail"}
    ok = await app_client.get(P + "/products", headers=H)
    assert ok.headers["cache-control"] == "no-store"


# --- products ---


async def test_created_product_grants_tokens_on_purchase(app_client):
    created = await app_client.post(
        P + "/products",
        json={
            "product_id": "crm_pack_55",
            "name": "CRM pack",
            "purchase_kind": "one_time",
            "tokens": 55,
        },
        headers=H,
    )
    assert created.status_code == 201, created.text

    catalog = await app_client.get("/v1/tokens/products", headers=_mobile("buyer"))
    assert [p["tokenAmount"] for p in catalog.json()["products"]] == [55]

    await _purchase(app_client, "buyer", "crm_pack_55", "buy-1", price_usd=4.99)
    assert await _balance(app_client, "buyer") == 55

    # Правка токенов действует на следующую покупку.
    patched = await app_client.patch(
        P + "/products/crm_pack_55", json={"tokens": 70}, headers=H
    )
    assert patched.json()["previous_tokens"] == 55 and patched.json()["changed"] is True
    await _purchase(app_client, "buyer", "crm_pack_55", "buy-2", price_usd=4.99)
    assert await _balance(app_client, "buyer") == 125

    # Продукт с историей покупок не удаляется, только архивируется.
    refused = await app_client.delete(P + "/products/crm_pack_55", headers=H)
    assert refused.status_code == 400

    archived = await app_client.patch(
        P + "/products/crm_pack_55", json={"archived": True}, headers=H
    )
    assert archived.json()["archived"] is True
    catalog = await app_client.get("/v1/tokens/products", headers=_mobile("buyer"))
    assert catalog.json()["products"] == []
    # Архивный продукт по-прежнему начисляет токены купившему.
    await _purchase(app_client, "buyer", "crm_pack_55", "buy-3")
    assert await _balance(app_client, "buyer") == 195


async def test_created_subscription_product_grants_on_adapty_event(app_client):
    created = await app_client.post(
        P + "/products",
        json={
            "product_id": "crm_sub_week",
            "name": "CRM week",
            "purchase_kind": "subscription",
            "tokens": 40,
        },
        headers=H,
    )
    assert created.status_code == 201 and created.json()["grantable"] is True
    expires = (datetime.now(tz=timezone.utc) + timedelta(days=7)).isoformat()
    await _adapty(
        app_client,
        event_type="subscription_started",
        profile_event_id="sub-1",
        profile_id="subscriber",
        event_properties={
            "vendor_product_id": "crm_sub_week",
            "subscription_expires_at": expires,
            "price_usd": 6.99,
        },
    )
    assert await _balance(app_client, "subscriber") == 40


async def test_product_validation(app_client, seed_token_products):
    def body(**over):
        return {
            "product_id": "p1",
            "name": "P",
            "purchase_kind": "one_time",
            "tokens": 5,
            **over,
        }

    for bad in (
        body(tokens=0),
        body(avatar_tokens=3),
        body(is_default=True),
        body(product_id="a b"),
        body(purchase_kind="weird"),
        body(product_id="com.test.tokens_10"),
    ):
        response = await app_client.post(P + "/products", json=bad, headers=H)
        assert response.status_code == 400, bad
    stale = await app_client.patch(
        P + "/products/com.test.tokens_10",
        json={"tokens": 11, "if_updated_at": "2020-01-01T00:00:00Z"},
        headers=H,
    )
    assert stale.status_code == 409
    unknown = await app_client.patch(P + "/products/nope", json={"tokens": 1}, headers=H)
    assert unknown.status_code == 404
    deleted = await app_client.delete(P + "/products/com.test.tokens_10", headers=H)
    assert deleted.status_code == 204


# --- pricing ---


async def test_changed_tariff_is_charged_on_next_generation(
    app_client, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    await make_user_with_subscription("tariff-user", tokens=10)
    headers = auth_headers("tariff-user")
    first = await app_client.post(
        "/v1/tracks/generate", headers=headers, json=build_generate_payload(seed_beats)
    )
    assert first.json()["tokensReserved"] == 1

    tariff = P + "/pricing/fal-ai:minimax-music"
    patched = await app_client.patch(tariff, json={"tokens": 3}, headers=H)
    assert patched.status_code == 200, patched.text
    assert patched.json()["effective_after_seconds"] == 0
    listed = await app_client.get(P + "/pricing", headers=H)
    assert listed.json()["items"][0]["tokens"] == 3

    second = await app_client.post(
        "/v1/tracks/generate", headers=headers, json=build_generate_payload(seed_beats)
    )
    assert second.json()["tokensReserved"] == 3
    assert await _balance(app_client, "tariff-user") == 6

    same = await app_client.patch(tariff, json={"tokens": 3}, headers=H)
    assert same.json()["changed"] is False
    for bad in (0, 1.5, -1):
        response = await app_client.patch(tariff, json={"tokens": bad}, headers=H)
        assert response.status_code == 400
    unknown = await app_client.patch(P + "/pricing/nope", json={"tokens": 2}, headers=H)
    assert unknown.status_code == 404


# --- settings ---


async def test_llm_model_setting_is_used_by_next_generation(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, _, _ = real_fal
    await make_user_with_subscription("llm-user", tokens=10)
    payload = build_generate_payload(seed_beats)
    payload["lyricsPrompt"] = "summer night"

    async def llm_model() -> str:
        before = len(mock_fal.requests)
        response = await client.post(
            "/v1/tracks/generate", headers=auth_headers("llm-user"), json=payload
        )
        assert response.status_code == 200, response.text
        call = next(
            r for r in mock_fal.requests[before:] if r.url.path.endswith("/any-llm")
        )
        return json.loads(call.content)["model"]

    assert await llm_model() == "google/gemini-2.5-flash-lite"
    patched = await client.patch(
        P + "/settings/fal_llm_model", json={"value": "openai/gpt-5-nano"}, headers=H
    )
    assert patched.status_code == 200 and patched.json()["changed"] is True
    assert await llm_model() == "openai/gpt-5-nano"

    for setting, value in (
        ("fal_llm_model", "not-a-model"),
        ("fal_llm_model", 5),
        ("music_url_check_enabled", "yes"),
        ("fal_music_model", "fal-ai/other"),
    ):
        response = await client.patch(
            f"{P}/settings/{setting}", json={"value": value}, headers=H
        )
        assert response.status_code == 400, setting
    unknown = await client.patch(P + "/settings/nope", json={"value": 1}, headers=H)
    assert unknown.status_code == 404


async def test_url_check_setting_is_honoured(
    app_client, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    await make_user_with_subscription("url-user", tokens=10)
    setting = P + "/settings/music_url_check_enabled"
    enabled = await app_client.patch(setting, json={"value": True}, headers=H)
    assert enabled.json()["previous_value"] is False
    # example.test не резолвится: с включённой проверкой генерация отклоняется.
    response = await app_client.post(
        "/v1/tracks/generate",
        headers=auth_headers("url-user"),
        json=build_generate_payload(seed_beats),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_SAMPLE_URL"
    await app_client.patch(setting, json={"value": False}, headers=H)
    response = await app_client.post(
        "/v1/tracks/generate",
        headers=auth_headers("url-user"),
        json=build_generate_payload(seed_beats),
    )
    assert response.status_code == 200


# --- operator actions ---


async def test_token_adjustment_rules(app_client, engine, make_user_with_subscription):
    await make_user_with_subscription("adj-user", tokens=5)
    url = f"{P}/users/{await _user_id(engine, 'adj-user')}/tokens"
    debit = await app_client.post(url, json={"amount": -3}, headers=H)
    assert debit.json()["tokens"] == 2
    # Не идемпотентно: повтор списывает ещё раз.
    again = await app_client.post(url, json={"amount": -2}, headers=H)
    assert again.json()["tokens"] == 0
    overdraft = await app_client.post(url, json={"amount": -1}, headers=H)
    assert overdraft.status_code == 400 and await _balance(app_client, "adj-user") == 0
    zero = await app_client.post(url, json={"amount": 0}, headers=H)
    assert zero.status_code == 400


async def test_subscription_grant_unlocks_generation(
    app_client, engine, auth_headers, seed_beats, seed_pricing, seed_token_products
):
    headers = auth_headers("grant-user")
    await app_client.get("/v1/tokens/balance", headers=headers)
    denied = await app_client.post(
        "/v1/tracks/generate", headers=headers, json=build_generate_payload(seed_beats)
    )
    assert denied.status_code == 402

    url = f"{P}/users/{await _user_id(engine, 'grant-user')}/subscription"
    body = {"product_id": "week_6.99_nottrial", "expires_in_days": 7, "grant_id": "g-1"}
    granted = await app_client.post(url, json=body, headers=H)
    assert granted.json()["applied"] is True and granted.json()["tokens"] == 30
    replay = await app_client.post(url, json=body, headers=H)
    assert replay.json()["applied"] is False and replay.json()["tokens"] == 30
    assert (
        replay.json()["subscription_expires_at"]
        == granted.json()["subscription_expires_at"]
    )
    conflict = await app_client.post(url, json={**body, "expires_in_days": 8}, headers=H)
    assert conflict.status_code == 409
    not_grantable = await app_client.post(
        url,
        json={**body, "product_id": "com.test.tokens_10", "grant_id": "g-2"},
        headers=H,
    )
    assert not_grantable.status_code == 400

    allowed = await app_client.post(
        "/v1/tracks/generate", headers=headers, json=build_generate_payload(seed_beats)
    )
    assert allowed.status_code == 200
    # Выдача из CRM — не платёж.
    listed = await app_client.get(P + "/users", headers=H)
    assert listed.json()["items"][0]["is_paid"] is False


async def test_users_filters_and_refund_payment(app_client, seed_token_products):
    pack = "com.test.tokens_10"
    await _purchase(app_client, "payer", pack, "f-1", price_usd=0.99, transaction_id="t-1")
    await _adapty(
        app_client,
        event_type="non_subscription_purchase_refunded",
        profile_event_id="f-2",
        profile_id="payer",
        event_properties={
            "vendor_product_id": pack,
            "price_usd": 0.99,
            "transaction_id": "t-1",
            "is_refund": True,
        },
    )
    await app_client.get("/v1/tokens/balance", headers=_mobile("free_rider"))
    paid = await app_client.get(P + "/users", params={"is_paid": "true"}, headers=H)
    assert [u["external_id"] for u in paid.json()["items"]] == ["payer"]
    found = await app_client.get(P + "/users", params={"search": "free_"}, headers=H)
    assert [u["external_id"] for u in found.json()["items"]] == ["free_rider"]
    ordered = await app_client.get(P + "/users", headers=H)
    assert [u["external_id"] for u in ordered.json()["items"]] == ["free_rider", "payer"]
    future = await app_client.get(
        P + "/users", params={"date_from": "2999-01-01"}, headers=H
    )
    assert future.json() == {"total": 0, "items": []}

    stats = await app_client.get(P + "/stats", headers=H)
    assert stats.json()["paid_users"] == 1
    assert stats.json()["payments_sum_usd"] == 0.0  # покупка 0.99 и возврат −0.99
    user_id = paid.json()["items"][0]["id"]
    payments = await app_client.get(f"{P}/users/{user_id}/payments", headers=H)
    assert sorted(p["amount"] for p in payments.json()["items"]) == [-0.99, 0.99]


async def test_daily_costs_validation(app_client):
    async def status(**params) -> int:
        response = await app_client.get(P + "/costs/daily", params=params, headers=H)
        return response.status_code

    assert await status(date_from="2026-01-01") == 400
    assert await status(date_from="2026-01-02", date_to="2026-01-01") == 400
    assert await status(date_from="2026-01-01", date_to="2026-04-03") == 400
    assert await status(date_from="2026-01-01T00:00:00Z", date_to="2026-01-02") == 400
    ok = await app_client.get(
        P + "/costs/daily",
        params={"date_from": "2026-01-01", "date_to": "2026-04-02"},  # 92 дня
        headers=H,
    )
    assert ok.status_code == 200 and ok.json() == {"total": 0, "items": []}


# --- credentials ---


async def test_fal_key_from_crm_is_used_by_provider(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, _, _ = real_fal
    await make_user_with_subscription("key-user", tokens=10)
    headers = auth_headers("key-user")
    payload = build_generate_payload(seed_beats)
    credential = P + "/credentials/fal.api_key"

    async def generate():
        before = len(mock_fal.requests)
        response = await client.post("/v1/tracks/generate", headers=headers, json=payload)
        sent = [r.headers.get("authorization") for r in mock_fal.requests[before:]]
        return response.status_code, sent

    assert await generate() == (200, ["Key env-fal-key"])

    patched = await client.patch(credential, json={"value": "crm-fal-key"}, headers=H)
    assert patched.status_code == 200 and "crm-fal-key" not in patched.text
    assert await generate() == (200, ["Key crm-fal-key"])

    # Пустое значение из CRM выключает генерацию, .env не подхватывается.
    await client.patch(credential, json={"value": ""}, headers=H)
    assert await generate() == (503, [])

    await client.patch(credential, json={"value": None}, headers=H)
    assert await generate() == (200, ["Key env-fal-key"])


async def test_credential_storage_and_validation(app_client, engine):
    credential = P + "/credentials/fal.api_key"
    await app_client.patch(credential, json={"value": "secret-value-1"}, headers=H)
    async with engine.begin() as conn:
        stored = await conn.scalar(text("SELECT ciphertext FROM instance_credentials"))
        audit = await conn.scalar(
            text("SELECT previous::text || value::text FROM crm_changes")
        )
    assert b"secret-value-1" not in bytes(stored) and "secret-value-1" not in audit
    for bad in ("with space", "x" * 4097, "тест"):
        response = await app_client.patch(credential, json={"value": bad}, headers=H)
        assert response.status_code == 400
    unknown = await app_client.patch(
        P + "/credentials/openai.api_key", json={"value": "k"}, headers=H
    )
    assert unknown.status_code == 400


async def test_credentials_write_needs_master_key(
    settings, engine, fake_fal, _truncate_music
):
    app = _app(settings, engine, fake_fal, KMS_LOCAL_MASTER_KEY=SecretStr(""))
    async with LifespanManager(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            caps = await client.get(P + "/capabilities", headers=H)
            features = caps.json()["features"]
            assert "credentials.read" in features and "credentials.write" not in features
            listed = await client.get(P + "/credentials", headers=H)
            assert listed.status_code == 200
            refused = await client.patch(
                P + "/credentials/fal.api_key", json={"value": "k"}, headers=H
            )
            assert refused.status_code == 400
