"""Каждый ответ CRM Admin API проверяется так, как его проверяет Broad CRM.

Модели в ``crm_schemas`` — дословный снимок CRM (коммит ``5d0cf97b``). Помимо
``model_validate`` каждая проверка фиксирует разницу полей в обе стороны: поля,
которые бэк шлёт, а CRM игнорирует (``extra``), и поля CRM, которых бэк не шлёт
(``absent``). Иначе переименованное поле спряталось бы за дефолтом схемы.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text

from tests.conftest import ADMIN_HEADERS as H
from tests.conftest import ADMIN_PREFIX as P
from tests.contract.crm_schemas import backend_costs as costs
from tests.contract.crm_schemas import backend_economics as economics
from tests.contract.crm_schemas import backend_user as users
from tests.contract.crm_schemas import credentials as crm_credentials
from tests.integration.conftest import build_generate_payload

# Все имена фич, которые читает закреплённая версия CRM (кроме доменных `media.*`).
CRM_FEATURES = {
    "products.read",
    "products.write_tokens",
    "products.write_archived",
    "products.write_default",
    "products.create",
    "products.delete",
    "pricing.read",
    "pricing.write_tokens",
    "settings.write",
    "requests.costs",
    "promo_codes.read",
    "promo_codes.write",
    "promo_codes.custom_credits",
    "credentials.read",
    "credentials.write",
    "docs.basic_auth",
    "route_aliases",
    "legal_documents",
    "service_site",
    # CRM ADR-258 §2: пересылка клиентских событий продуктовой аналитики включена.
    "analytics_relay",
}
# То, что CRM добавляет сама, оборачивая строку бэка.
BACKEND_FIELDS = {
    "backend_id": uuid.UUID(int=0),
    "backend_code": "",
    "backend_name": "",
}
SUB_PRODUCT = "week_6.99_nottrial"
PACK_PRODUCT = "com.test.tokens_10"


def check(
    schema: type[BaseModel],
    raw: dict[str, Any],
    *,
    extra: set[str] = frozenset(),  # type: ignore[assignment]
    absent: set[str] = frozenset(),  # type: ignore[assignment]
) -> Any:
    fields = {field.alias or name for name, field in schema.model_fields.items()}
    assert set(raw) - fields == set(extra), f"{schema.__name__}: fields the CRM does not know"
    assert fields - set(raw) <= set(absent), f"{schema.__name__}: CRM fields not sent"
    return schema.model_validate(raw)


async def get(client, path: str, **params: Any) -> dict[str, Any]:
    response = await client.get(P + path, params=params, headers=H)
    assert response.status_code == 200, response.text
    return response.json()


async def adapty(client, **event: Any) -> None:
    now = datetime.now(tz=timezone.utc)
    body = {"event_datetime": now.isoformat(), **event}
    response = await client.post(
        "/v1/billing/adapty/webhook",
        content=json.dumps(body).encode(),
        headers={"Authorization": "Bearer test-adapty-secret"},
    )
    assert response.status_code == 200 and response.json() == {"status": "applied"}


async def seed(client, engine, fake_fal, beat_id: str) -> str:
    """Пользователь с подпиской, двумя платежами и двумя генерациями."""
    expires = (datetime.now(tz=timezone.utc) + timedelta(days=7)).isoformat()
    await adapty(
        client,
        event_type="subscription_started",
        profile_event_id="evt-sub",
        profile_id="contract-user",
        event_properties={
            "vendor_product_id": SUB_PRODUCT,
            "subscription_expires_at": expires,
            "price_usd": 6.99,
            "transaction_id": "tx-1",
        },
    )
    # Покупка без price_usd: сумма неизвестна и не превращается в ноль.
    await adapty(
        client,
        event_type="non_subscription_purchase",
        profile_event_id="evt-pack",
        profile_id="contract-user",
        event_properties={"vendor_product_id": PACK_PRODUCT, "transaction_id": "tx-2"},
    )
    headers = {"Authorization": "Bearer testkey", "X-User-Id": "contract-user"}
    for index in (1, 2):
        created = await client.post(
            "/v1/tracks/generate", headers=headers, json=build_generate_payload(beat_id)
        )
        assert created.status_code == 200, created.text
        if index == 1:
            done = await fake_fal.emit_webhook(
                client,
                request_id="fake-music-1",
                audio_url="https://cdn.test/a.mp3",
                duration_seconds=30.0,
            )
            assert done.status_code == 200
    async with engine.begin() as conn:
        user_id = await conn.scalar(
            text("SELECT id FROM music_users WHERE external_id = 'contract-user'")
        )
        # Учёт вызовов ведёт настоящий клиент fal; здесь он подменён, поэтому
        # строки пишутся напрямую: оценённый вызов и вызов без известной цены.
        await conn.execute(
            text(
                "INSERT INTO provider_calls (job_id, user_id, provider, endpoint, stage, "
                "status, cost_usd, cost_source, created_at) "
                "SELECT id, user_id, 'fal', provider_model, 'music_generation', "
                "CASE WHEN status = 'succeeded' THEN 'succeeded' ELSE 'pending' END, "
                "CASE WHEN status = 'succeeded' THEN 0.035 END, "
                "CASE WHEN status = 'succeeded' THEN 'list_price' END, "
                "'2026-01-02T12:00:00Z' FROM jobs"
            )
        )
    return str(user_id)


async def test_capabilities(app_client) -> None:
    raw = await get(app_client, "/capabilities")
    parsed = check(economics.BackendEconomicsCapabilities, raw)
    assert set(parsed.features) <= CRM_FEATURES
    assert len(parsed.features) == len(set(parsed.features))
    assert crm_credentials.features_of(raw) == frozenset(parsed.features)
    assert {"credentials.read", "credentials.write", "requests.costs"} <= set(parsed.features)
    check(
        economics.BackendEconomicsLimits,
        raw["limits"],
        absent={"product_avatar_tokens_max", "promo_credits_max"},
    )


async def test_products(app_client, seed_token_products) -> None:
    grantable = await get(app_client, "/products")
    assert set(grantable) == {"items"} and grantable["items"]
    for item in grantable["items"]:
        users.BackendProduct.model_validate(item)
        assert item["grantable"] is True
    listed = (await get(app_client, "/products", scope="all"))["items"]
    assert {item["product_id"] for item in listed} == {SUB_PRODUCT, PACK_PRODUCT}
    for item in listed:
        check(economics.BackendEconomicsProduct, item, absent={"is_default"})

    request = economics.CreateBackendProductRequest(
        product_id="contract.pack", name="Pack", purchase_kind="one_time", tokens=10
    )
    body = request.model_dump(mode="json", exclude_none=True)
    created = await app_client.post(P + "/products", json=body, headers=H)
    assert created.status_code == 201, created.text
    check(economics.BackendProductCreateResponse, created.json(), absent={"is_default"})

    patch = economics.UpdateBackendProductRequest(
        tokens=11, if_updated_at=created.json()["updated_at"]
    )
    updated = await app_client.patch(
        P + "/products/contract.pack",
        json=patch.model_dump(mode="json", exclude_none=True),
        headers=H,
    )
    assert updated.status_code == 200, updated.text
    parsed = check(
        economics.BackendProductUpdateResponse, updated.json(), absent={"is_default"}
    )
    assert (parsed.previous_tokens, parsed.tokens, parsed.changed) == (10, 11, True)

    duplicate = await app_client.post(P + "/products", json=body, headers=H)
    assert duplicate.status_code == 400 and isinstance(duplicate.json()["detail"], str)
    deleted = await app_client.delete(P + "/products/contract.pack", headers=H)
    assert deleted.status_code == 204 and deleted.content == b""


async def test_pricing(app_client, seed_pricing) -> None:
    items = (await get(app_client, "/pricing"))["items"]
    assert [item["tariff_id"] for item in items] == ["fal-ai:minimax-music"]
    for item in items:
        check(economics.BackendEconomicsTariff, item)
    tariff = items[0]
    patch = economics.UpdateBackendTariffRequest(
        tokens=3, if_updated_at=tariff["updated_at"]
    )
    updated = await app_client.patch(
        f"{P}/pricing/{tariff['tariff_id']}", json=patch.model_dump(mode="json"), headers=H
    )
    assert updated.status_code == 200, updated.text
    parsed = check(economics.BackendTariffUpdateResponse, updated.json())
    assert (parsed.previous_tokens, parsed.tokens, parsed.changed) == (1, 3, True)


async def test_settings(app_client) -> None:
    items = (await get(app_client, "/settings"))["items"]
    optional = {"options", "constraints"}
    for item in items:
        check(economics.BackendSetting, item, absent=optional)
        for option in item.get("options") or []:
            check(economics.BackendSettingOption, option)
    editable = next(item for item in items if item["setting_id"] == "fal_llm_model")
    patch = economics.UpdateBackendSettingRequest(value="openai/gpt-5-nano")
    updated = await app_client.patch(
        f"{P}/settings/fal_llm_model",
        json=patch.model_dump(mode="json", exclude_none=True),
        headers=H,
    )
    assert updated.status_code == 200, updated.text
    parsed = check(economics.BackendSettingUpdateResponse, updated.json(), absent=optional)
    assert parsed.previous_value == editable["value"] and parsed.changed is True
    assert parsed.value == "openai/gpt-5-nano"


async def test_users_and_stats(
    app_client, engine, fake_fal, seed_beats, seed_pricing, seed_token_products
) -> None:
    user_id = await seed(app_client, engine, fake_fal, seed_beats)
    page = await get(app_client, "/users", limit=100, offset=0)
    assert set(page) == {"total", "items"} and page["total"] == 1
    item = check(users.BackendUserItem, {**page["items"][0], **BACKEND_FIELDS})
    assert item.id == user_id and item.external_id == "contract-user"
    assert (item.is_paid, item.payments_count, item.renewals_count) == (True, 2, 0)
    # 30 (подписка) + 10 (пак) − 1 списан − 1 в резерве.
    assert item.tokens == 38
    assert item.subscription_active is True and item.plan_id == SUB_PRODUCT

    stats = check(
        users.BackendUsersStats,
        await get(app_client, "/stats"),
        extra={"payments_sum_usd_complete"},
        absent={"cr_percent"},  # считает CRM
    )
    assert (stats.users_total, stats.paid_users, stats.payments_sum_usd) == (1, 1, 6.99)


async def test_user_card_and_history(
    app_client, engine, fake_fal, seed_beats, seed_pricing, seed_token_products
) -> None:
    user_id = await seed(app_client, engine, fake_fal, seed_beats)
    raw_card = await get(app_client, f"/users/{user_id}")
    card = check(users.BackendUserDetailResponse, {**raw_card, **BACKEND_FIELDS})
    check(users.BackendUserBalance, raw_card["balance"])
    check(users.BackendUserSubscription, raw_card["subscription"])
    assert card.subscription.active is True and card.subscription.plan_id == SUB_PRODUCT
    assert card.subscription.price == "6.99 USD"
    assert (card.balance.tokens, card.balance.credited_total, card.balance.spent_total) == (
        38,
        40,
        1,
    )
    # Сумма одного платежа и цена одного вызова неизвестны → блок не выдумывается.
    assert card.revenue is None and card.media_stats is None

    payments = await get(app_client, f"/users/{user_id}/payments", limit=100, offset=0)
    assert set(payments) == {"total", "items"} and payments["total"] == 2
    parsed = [check(users.BackendUserPayment, row) for row in payments["items"]]
    assert sorted((p.amount, p.currency) for p in parsed if p.amount is not None) == [
        (6.99, "USD")
    ]
    assert [(p.amount, p.currency) for p in parsed if p.amount is None] == [(None, None)]

    requests = await get(app_client, f"/users/{user_id}/requests", limit=100, offset=0)
    assert set(requests) == {"total", "items"} and requests["total"] == 2
    rows = [
        check(users.BackendUserRequest, row, absent={"provider_cost_estimated"})
        for row in requests["items"]
    ]
    assert {r.endpoint for r in rows} == {"/v1/tracks/generate"}
    assert {(r.status_code, r.tokens_spent, r.provider_cost_usd, r.refunded) for r in rows} == {
        (200, 1, 0.035, False),
        (202, 1, None, False),  # ещё идёт: себестоимость не измерена, а не ноль
    }

    missing = await app_client.get(f"{P}/users/{uuid.uuid4()}", headers=H)
    assert missing.status_code == 404 and isinstance(missing.json()["detail"], str)


async def test_user_revenue_block(
    app_client, engine, fake_fal, seed_beats, seed_pricing, seed_token_products
) -> None:
    user_id = await seed(app_client, engine, fake_fal, seed_beats)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM billing_payments WHERE amount_usd IS NULL"))
        await conn.execute(text("DELETE FROM provider_calls WHERE cost_usd IS NULL"))
    raw = await get(app_client, f"/users/{user_id}")
    revenue = check(users.BackendUserRevenue, raw["revenue"])
    assert (revenue.income_usd, revenue.api_cost_usd) == (6.99, 0.035)
    assert revenue.providers == {"fal": 0.035}
    check(users.BackendUserDetailResponse, {**raw, **BACKEND_FIELDS})


async def test_operator_actions(app_client, engine, seed_token_products) -> None:
    await adapty(
        app_client,
        event_type="non_subscription_purchase",
        profile_event_id="evt-op",
        profile_id="op-user",
        event_properties={"vendor_product_id": PACK_PRODUCT, "price_usd": 0.99},
    )
    async with engine.begin() as conn:
        user_id = await conn.scalar(
            text("SELECT id FROM music_users WHERE external_id = 'op-user'")
        )
    tokens = users.AddBackendUserTokensRequest(amount=7)
    adjusted = await app_client.post(
        f"{P}/users/{user_id}/tokens", json=tokens.model_dump(mode="json"), headers=H
    )
    assert adjusted.status_code == 200, adjusted.text
    assert check(users.BackendUserTokensResponse, adjusted.json()).tokens == 17

    grant = users.GrantBackendUserSubscriptionRequest(
        product_id=SUB_PRODUCT, expires_in_days=30, grant_id="contract-grant"
    )
    for applied in (True, False):
        granted = await app_client.post(
            f"{P}/users/{user_id}/subscription",
            json=grant.model_dump(mode="json"),
            headers=H,
        )
        assert granted.status_code == 200, granted.text
        parsed = check(users.BackendUserGrantResponse, granted.json())
        assert parsed.applied is applied and parsed.subscription_active is True
        assert parsed.tokens == 47


async def test_daily_costs(
    app_client, engine, fake_fal, seed_beats, seed_pricing, seed_token_products
) -> None:
    await seed(app_client, engine, fake_fal, seed_beats)
    raw = await get(
        app_client,
        "/costs/daily",
        date_from="2026-01-02",
        date_to="2026-01-02",
        limit=1000,
        offset=0,
    )
    assert set(raw) == {"total", "items"}
    page = costs.BackendDailyCostsPage.model_validate(raw)
    assert page.total == 2
    for row in raw["items"]:
        check(costs.BackendDailyCostItem, row)
    # null — «не измерено», а не ноль; оценённые вызовы не обнуляются неоценёнными.
    assert [(i.provider, i.spend_usd, i.requests, i.tokens) for i in page.items] == [
        ("fal", 0.035, 1, None),
        ("fal-ai/minimax-music", None, 1, None),
    ]


def crm_credential_item(item: dict[str, Any]) -> economics.BackendCredentialItem:
    """``BackendCredentialsService._item`` CRM для креденшла без привязки."""
    return economics.BackendCredentialItem(
        credential_id=str(item["credential_id"]),
        label=crm_credentials._opt_str(item.get("label")) or item["credential_id"],
        group=crm_credentials._opt_str(item.get("group")),
        description=crm_credentials._opt_str(item.get("description")),
        configured=item.get("configured") is True,
        source=crm_credentials._opt_str(item.get("source")) or "unset",
        fingerprint=crm_credentials._opt_str(item.get("fingerprint")),
        updated_at=crm_credentials._parse_time(item.get("updated_at")),
        binding=None,
        drift=False,
        supported=True,
    )


async def test_credentials(app_client) -> None:
    raw = await get(app_client, "/credentials")
    items = crm_credentials.credential_items(raw)
    assert [item["credential_id"] for item in items] == [
        "fal.api_key",
        "analytics.relay_token",
        "analytics.relay_path",
        "cloudpayments.api_token",
    ]
    for item in items:
        crm_credential_item(item)
    value = "fal-contract-key"
    patched = await app_client.patch(
        f"{P}/credentials/fal.api_key", json={"value": value}, headers=H
    )
    assert patched.status_code == 200, patched.text
    assert value not in patched.text
    assert crm_credentials.verify_window(patched.json()) == 0.0
    stored = crm_credentials.find_item(await get(app_client, "/credentials"), "fal.api_key")
    assert stored is not None and crm_credentials.instance_matches(stored, value)
    parsed = crm_credential_item(stored)
    assert parsed.configured is True and parsed.source == "overlay"
    assert parsed.fingerprint == crm_credentials.value_fingerprint(value)

    disabled = await app_client.patch(
        f"{P}/credentials/fal.api_key", json={"value": ""}, headers=H
    )
    assert crm_credentials.instance_matches(disabled.json(), "")
    reset = await app_client.patch(
        f"{P}/credentials/fal.api_key", json={"value": None}, headers=H
    )
    assert reset.status_code == 200 and reset.json()["source"] in {"env", "unset"}
