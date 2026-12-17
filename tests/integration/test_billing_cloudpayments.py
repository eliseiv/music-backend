"""CloudPayments через агрегатор BroadApps: checkout, вебхук, статус, отмена, CRM.

Агрегатор подменён `httpx.MockTransport` (`FakeBroadApps`) с wire-форматом
`pay.broadapps.dev/api/v1`: multipart `POST /payments/link`, `GET /users/{id}/payments` →
`{"data": [...]}`, `GET /users/{id}/subscriptions`, `POST /subscriptions/{id}/cancel`.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from tests.conftest import ADMIN_HEADERS, ADMIN_PREFIX

API_BASE = "https://pay.test/api/v1"
APP_ID = "app-uuid-1"
TOKEN = "broadapps-token"
BASE = "/v1/billing/cloudpayments"
USER = {"Authorization": "Bearer testkey", "X-User-Id": "adapty-profile-cp"}


class FakeBroadApps:
    def __init__(self) -> None:
        self.payments: dict[str, list[dict[str, Any]]] = {}
        self.subscriptions: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[httpx.Request] = []
        self.down = False
        self.link_id = "link-1"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            return httpx.Response(503, json={"error": "down"})
        path = request.url.path.removeprefix("/api/v1")
        if request.method == "POST" and path == "/payments/link":
            return httpx.Response(
                200,
                json={
                    "payment_id": self.link_id,
                    "payment_url": "https://pay.test/p/link-1",
                    "status": "pending",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        m = re.fullmatch(r"/users/([^/]+)/payments", path)
        if m:
            return httpx.Response(200, json={"data": self.payments.get(m.group(1), [])})
        m = re.fullmatch(r"/users/([^/]+)/subscriptions", path)
        if m:
            return httpx.Response(200, json={"data": self.subscriptions.get(m.group(1), [])})
        m = re.fullmatch(r"/subscriptions/([^/]+)/cancel", path)
        if m and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "status": "canceled",
                    "canceled_at": "2026-12-17T10:00:00Z",
                    "already_canceled": False,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    def calls(self, method: str, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


@dataclass
class Env:
    client: AsyncClient
    fake: FakeBroadApps
    sm: async_sessionmaker[AsyncSession]


def _settings(base: Settings, **overrides: Any) -> Settings:
    update: dict[str, Any] = {
        "CLOUDPAYMENTS_API_BASE": API_BASE,
        "CLOUDPAYMENTS_APP_ID": APP_ID,
        "CLOUDPAYMENTS_API_TOKEN": SecretStr(TOKEN),
        "MUSIC_POLL_ENABLED": False,
    }
    update.update(overrides)
    return base.model_copy(update=update)


async def _start(settings: Settings, engine, fake: FakeBroadApps, fake_fal):
    from app.main import create_app

    sm = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    app = create_app(
        settings,
        fal_factory=lambda _s: fake_fal,
        sessionmaker=sm,
        engine=engine,
        cloudpayments_transport=httpx.MockTransport(fake.handler),
    )
    return app, sm


@pytest_asyncio.fixture
async def cp_env(settings, engine, fake_fal, _truncate_music) -> AsyncIterator[Env]:
    fake = FakeBroadApps()
    app, sm = await _start(_settings(settings), engine, fake, fake_fal)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield Env(c, fake, sm)


@pytest_asyncio.fixture
async def cp_off(settings, engine, fake_fal, _truncate_music) -> AsyncIterator[Env]:
    fake = FakeBroadApps()
    off = _settings(
        settings, CLOUDPAYMENTS_APP_ID="", CLOUDPAYMENTS_API_TOKEN=SecretStr("")
    )
    app, sm = await _start(off, engine, fake, fake_fal)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield Env(c, fake, sm)


async def _seed_products(sm) -> None:
    async with sm() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO token_products (code, platform, external_product_id, token_amount, "
                "is_subscription, name) VALUES "
                "('tokens_50', 'adapty', 'com.app.tokens_50', 50, false, 'Пак 50'), "
                "('sub_week', 'adapty', 'week_6.99_nottrial', 30, true, 'Неделя')"
            )
        )


async def _user_id(env: Env) -> str:
    """Создаёт пользователя (как первый запрос приложения) и возвращает его music_users.id."""
    resp = await env.client.get("/v1/tokens/balance", headers=USER)
    assert resp.status_code == 200, resp.text
    async with env.sm() as session:
        return str(
            await session.scalar(
                text("SELECT id FROM music_users WHERE external_id = :e"),
                {"e": USER["X-User-Id"]},
            )
        )


def _payment(
    *,
    payment_id: str = "pay-1",
    code: str = "com.app.tokens_50",
    payment_type: str = "one_time",
    status: str = "succeeded",
    paid_at: dt.datetime | None = None,
    amount: str | None = "799.00",
    currency: str | None = "RUB",
) -> dict[str, Any]:
    paid = paid_at or dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    item: dict[str, Any] = {
        "payment_id": payment_id,
        "status": status,
        "paid_at": paid.isoformat().replace("+00:00", "Z"),
        "product": {
            "code": code,
            "payment_type": payment_type,
            "price_amount": "1.00",
            "price_currency": "RUB",
        },
    }
    if amount is not None:
        item["amount"] = amount
    if currency is not None:
        item["currency"] = currency
    return item


def _callback(account: str, *, status: str = "Completed", op: str = "Payment") -> bytes:
    return json.dumps(
        {
            "TransactionId": 3141592,
            "AccountId": account,
            "Status": status,
            "OperationType": op,
            "Data": json.dumps({"user_id": account}),
            "CardLastFour": "4242",
        }
    ).encode()


async def _webhook(env: Env, body: bytes) -> httpx.Response:
    return await env.client.post(
        f"{BASE}/webhook", content=body, headers={"Content-Type": "application/json"}
    )


async def _balance(env: Env) -> int:
    resp = await env.client.get("/v1/tokens/balance", headers=USER)
    return int(resp.json()["available"])


async def _subscription(env: Env, user_id: str) -> dict[str, Any] | None:
    async with env.sm() as session:
        row = (
            await session.execute(
                text(
                    "SELECT status, provider, product_external_id, expires_at, canceled_at "
                    "FROM subscription_state WHERE user_id = :u"
                ),
                {"u": user_id},
            )
        ).mappings().one_or_none()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------- checkout


async def test_checkout_creates_link_with_our_user_id(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    resp = await cp_env.client.post(
        f"{BASE}/checkout",
        json={"productId": "com.app.tokens_50", "customerEmail": "a@b.c"},
        headers=USER,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "paymentId": "link-1",
        "paymentUrl": "https://pay.test/p/link-1",
        "status": "pending",
        "expiresAt": "2099-01-01T00:00:00Z",
    }
    [call] = cp_env.fake.calls("POST", "/payments/link")
    assert call.headers["Authorization"] == f"Bearer {TOKEN}"
    body = call.content.decode()
    assert call.headers["Content-Type"].startswith("multipart/form-data")
    for name, value in (
        ("app_id", APP_ID),
        ("product_id", "com.app.tokens_50"),
        ("user_id", user_id),
        ("customer_email", "a@b.c"),
    ):
        assert f'name="{name}"\r\n\r\n{value}\r\n' in body


async def test_checkout_unknown_product_is_422(cp_env: Env) -> None:
    resp = await cp_env.client.post(
        f"{BASE}/checkout", json={"productId": "nope_pack"}, headers=USER
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "unknown_product"
    assert cp_env.fake.requests == []


async def test_not_configured_is_503_and_webhook_500(cp_off: Env) -> None:
    for method, path, body in (
        ("POST", f"{BASE}/checkout", {"productId": "week_6.99_nottrial"}),
        ("GET", f"{BASE}/payments/link-1", None),
        ("POST", f"{BASE}/cancel", None),
    ):
        resp = await cp_off.client.request(method, path, json=body, headers=USER)
        assert resp.status_code == 503, path
        assert resp.json()["error"]["code"] == "cloudpayments_checkout_not_configured"
    resp = await _webhook(cp_off, _callback("whoever"))
    assert resp.status_code == 500
    assert cp_off.fake.requests == []


async def test_crm_overlay_turns_the_channel_on(cp_off: Env) -> None:
    patched = await cp_off.client.patch(
        f"{ADMIN_PREFIX}/credentials/cloudpayments.api_token",
        json={"value": "crm-token"},
        headers=ADMIN_HEADERS,
    )
    assert patched.status_code == 200, patched.text
    assert "crm-token" not in patched.text
    # Только ключ — checkout всё ещё выключен.
    resp = await cp_off.client.post(
        f"{BASE}/checkout", json={"productId": "week_6.99_nottrial"}, headers=USER
    )
    assert resp.status_code == 503
    setting = await cp_off.client.patch(
        f"{ADMIN_PREFIX}/settings/cloudpayments.app_id",
        json={"value": "  crm-app  "},
        headers=ADMIN_HEADERS,
    )
    assert setting.status_code == 200, setting.text
    assert setting.json()["value"] == "crm-app"
    resp = await cp_off.client.post(
        f"{BASE}/checkout", json={"productId": "week_6.99_nottrial"}, headers=USER
    )
    assert resp.status_code == 200, resp.text
    [call] = cp_off.fake.calls("POST", "/payments/link")
    assert call.headers["Authorization"] == "Bearer crm-token"
    assert 'name="app_id"\r\n\r\ncrm-app\r\n' in call.content.decode()

    # Пустое значение из CRM выключает канал поверх .env.
    await cp_off.client.patch(
        f"{ADMIN_PREFIX}/settings/cloudpayments.app_id",
        json={"value": ""},
        headers=ADMIN_HEADERS,
    )
    resp = await cp_off.client.post(
        f"{BASE}/checkout", json={"productId": "week_6.99_nottrial"}, headers=USER
    )
    assert resp.status_code == 503


async def test_crm_declarations(cp_env: Env) -> None:
    creds = (await cp_env.client.get(f"{ADMIN_PREFIX}/credentials", headers=ADMIN_HEADERS)).json()
    item = next(i for i in creds["items"] if i["credential_id"] == "cloudpayments.api_token")
    assert item["label"] == "API KEY CloudPayments"
    assert item["group"] == "CloudPayments"
    assert item["configured"] is True and item["source"] == "env"
    settings = (await cp_env.client.get(f"{ADMIN_PREFIX}/settings", headers=ADMIN_HEADERS)).json()
    app_id = next(i for i in settings["items"] if i["setting_id"] == "cloudpayments.app_id")
    assert app_id["type"] == "string"
    assert app_id["label"] == "UUID CloudPayments"
    assert app_id["group"] == "CloudPayments"
    assert app_id["value"] == APP_ID
    assert app_id["constraints"] == {"max_length": 128}
    assert app_id["readonly"] is False
    too_long = await cp_env.client.patch(
        f"{ADMIN_PREFIX}/settings/cloudpayments.app_id",
        json={"value": "x" * 129},
        headers=ADMIN_HEADERS,
    )
    assert too_long.status_code == 400
    caps = (await cp_env.client.get(f"{ADMIN_PREFIX}/capabilities", headers=ADMIN_HEADERS)).json()
    assert {"credentials.read", "credentials.write", "settings.write"} <= set(caps["features"])


# ---------------------------------------------------------------- webhook


async def test_webhook_grants_pack_once_and_crm_shows_rubles(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment()]

    resp = await _webhook(cp_env, _callback(user_id))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert await _balance(cp_env) == 50
    [verify] = cp_env.fake.calls("GET", f"/users/{user_id}/payments")
    assert verify.headers["Authorization"] == f"Bearer {TOKEN}"

    again = await _webhook(cp_env, _callback(user_id))
    assert again.status_code == 200 and again.json() == {"code": 0}
    assert await _balance(cp_env) == 50

    async with cp_env.sm() as session:
        key = await session.scalar(
            text("SELECT idempotency_key FROM token_ledger WHERE user_id = :u"), {"u": user_id}
        )
    assert key == "cp-txn:pay-1"

    payments = (
        await cp_env.client.get(
            f"{ADMIN_PREFIX}/users/{user_id}/payments", headers=ADMIN_HEADERS
        )
    ).json()
    assert payments["total"] == 1
    [item] = payments["items"]
    assert item["title"] == "Пак 50"
    assert item["amount"] == 799.0 and item["currency"] == "RUB"
    assert item["status"] == "success"

    card = (
        await cp_env.client.get(f"{ADMIN_PREFIX}/users/{user_id}", headers=ADMIN_HEADERS)
    ).json()
    assert card["subscription"]["last_payment_method"] == "cloudpayments"
    assert card["subscription"]["last_payment_at"] is not None
    # Рубли не входят в USD-доход и не делают его «неизвестным».
    assert card["revenue"] is not None and card["revenue"]["income_usd"] == 0.0

    users = (
        await cp_env.client.get(f"{ADMIN_PREFIX}/users?is_paid=true", headers=ADMIN_HEADERS)
    ).json()
    [paid] = [u for u in users["items"] if u["id"] == user_id]
    assert paid["is_paid"] is True and paid["payments_count"] == 1
    stats = (await cp_env.client.get(f"{ADMIN_PREFIX}/stats", headers=ADMIN_HEADERS)).json()
    assert stats["payments_sum_usd"] == 0.0 and stats["payments_sum_usd_complete"] is True


async def test_webhook_amount_falls_back_to_product_price(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment(amount=None, currency=None)]
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    async with cp_env.sm() as session:
        row = (
            await session.execute(
                text("SELECT amount, currency, amount_usd FROM billing_payments")
            )
        ).one()
    assert (float(row.amount), row.currency, row.amount_usd) == (1.0, "RUB", None)


@pytest.mark.parametrize(
    ("status", "op"), [("Declined", "Payment"), ("Completed", "Refund")]
)
async def test_webhook_ignores_non_completed_payment(cp_env: Env, status: str, op: str) -> None:
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment()]
    resp = await _webhook(cp_env, _callback(user_id, status=status, op=op))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert cp_env.fake.requests == []
    assert await _balance(cp_env) == 0


async def test_webhook_unknown_user_is_200_without_verify(cp_env: Env) -> None:
    resp = await _webhook(cp_env, _callback("0b8f8b0e-1111-4222-8333-444455556666"))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    resp = await _webhook(cp_env, b"not json")
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert cp_env.fake.requests == []


async def test_webhook_resolves_external_id(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment()]
    resp = await _webhook(cp_env, _callback(USER["X-User-Id"]))
    assert resp.status_code == 200
    assert await _balance(cp_env) == 50


async def test_webhook_provider_down_is_500_then_retry_credits(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment()]
    cp_env.fake.down = True
    resp = await _webhook(cp_env, _callback(user_id))
    assert resp.status_code == 500
    assert await _balance(cp_env) == 0
    cp_env.fake.down = False
    resp = await _webhook(cp_env, _callback(user_id))
    assert resp.status_code == 200
    assert await _balance(cp_env) == 50


async def test_webhook_skips_stale_unpaid_and_unconfigured(cp_env: Env) -> None:
    user_id = await _user_id(cp_env)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=73)
    cp_env.fake.payments[user_id] = [
        _payment(payment_id="old", paid_at=old),
        _payment(payment_id="pending", status="pending"),
        _payment(payment_id="unknown", code="mystery_pack"),
    ]
    resp = await _webhook(cp_env, _callback(user_id))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert await _balance(cp_env) == 0
    async with cp_env.sm() as session:
        assert await session.scalar(text("SELECT count(*) FROM billing_payments")) == 0


async def test_webhook_product_tokens_map(settings, engine, fake_fal, _truncate_music) -> None:
    fake = FakeBroadApps()
    mapped = _settings(settings, CLOUDPAYMENTS_PRODUCT_TOKENS='{"Mystery_Pack": 7}')
    app, sm = await _start(mapped, engine, fake, fake_fal)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            env = Env(c, fake, sm)
            user_id = await _user_id(env)
            fake.payments[user_id] = [_payment(code="mystery_pack")]
            assert (await _webhook(env, _callback(user_id))).status_code == 200
            assert await _balance(env) == 7


# ---------------------------------------------------------------- subscriptions


async def test_subscription_activates_with_interval_from_code(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [
        _payment(payment_id="sub-1", code="week_6.99_nottrial", payment_type="subscription")
    ]
    before = dt.datetime.now(dt.UTC)
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    state = await _subscription(cp_env, user_id)
    assert state is not None
    assert state["status"] == "active" and state["provider"] == "cloudpayments"
    assert state["product_external_id"] == "week_6.99_nottrial"
    expires = state["expires_at"]
    assert before + dt.timedelta(days=7) - dt.timedelta(minutes=1) < expires
    assert expires < before + dt.timedelta(days=7, minutes=1)
    assert await _balance(cp_env) == 30  # token_products.token_amount подписки


async def test_subscription_fallback_grant_and_yearly_interval(cp_env: Env) -> None:
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [
        # Агрегатор ошибся в классе: годовая подписка пришла как one_time.
        _payment(payment_id="sub-y", code="yearly_49.99", payment_type="one_time")
    ]
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    state = await _subscription(cp_env, user_id)
    assert state is not None and state["status"] == "active"
    assert state["expires_at"] > dt.datetime.now(dt.UTC) + dt.timedelta(days=364)
    assert await _balance(cp_env) == 100  # CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT


async def test_subscription_never_shortens_longer_active_one(cp_env: Env) -> None:
    user_id = await _user_id(cp_env)
    far = dt.datetime.now(dt.UTC) + dt.timedelta(days=200)
    async with cp_env.sm() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO subscription_state (user_id, status, provider, "
                "product_external_id, expires_at) VALUES "
                "(:u, 'active', 'adapty', 'com.app.yearly', :e)"
            ),
            {"u": user_id, "e": far},
        )
    cp_env.fake.payments[user_id] = [
        _payment(payment_id="sub-w", code="week_6.99_nottrial", payment_type="subscription")
    ]
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    state = await _subscription(cp_env, user_id)
    assert state is not None
    assert state["expires_at"] == far and state["provider"] == "adapty"
    assert await _balance(cp_env) == 100  # токены периода всё равно начислены


# ---------------------------------------------------------------- status


async def test_status_pending_then_credited_via_provider(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    created = await cp_env.client.post(
        f"{BASE}/checkout", json={"productId": "com.app.tokens_50"}, headers=USER
    )
    assert created.status_code == 200
    pending = await cp_env.client.get(f"{BASE}/payments/link-1", headers=USER)
    assert pending.status_code == 200
    assert pending.json() == {
        "paymentId": "link-1",
        "status": "pending",
        "productId": "com.app.tokens_50",
        "kind": None,
        "creditsGranted": None,
    }
    # Оплата пришла с другим payment_id, колбэка ещё не было — статус начисляет сам.
    cp_env.fake.payments[user_id] = [
        _payment(payment_id="txn-77", paid_at=dt.datetime.now(dt.UTC))
    ]
    credited = await cp_env.client.get(f"{BASE}/payments/link-1", headers=USER)
    assert credited.json() == {
        "paymentId": "link-1",
        "status": "credited",
        "productId": "com.app.tokens_50",
        "kind": "tokens",
        "creditsGranted": 50,
    }
    assert await _balance(cp_env) == 50
    # Колбэк после этого — дубликат.
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    assert await _balance(cp_env) == 50
    # Из журнала, без похода к провайдеру.
    calls = len(cp_env.fake.requests)
    again = await cp_env.client.get(f"{BASE}/payments/txn-77", headers=USER)
    assert again.json()["status"] == "credited"
    assert len(cp_env.fake.requests) == calls


async def test_status_foreign_unknown_and_failed(cp_env: Env) -> None:
    await _seed_products(cp_env.sm)
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [_payment(payment_id="bad", status="failed")]
    failed = await cp_env.client.get(f"{BASE}/payments/bad", headers=USER)
    assert failed.json()["status"] == "failed"
    missing = await cp_env.client.get(f"{BASE}/payments/nothing", headers=USER)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "payment_not_found"

    cp_env.fake.payments[user_id] = [_payment(payment_id="mine")]
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    other = {**USER, "X-User-Id": "someone-else"}
    foreign = await cp_env.client.get(f"{BASE}/payments/mine", headers=other)
    assert foreign.status_code == 404


async def test_status_provider_down_is_502(cp_env: Env) -> None:
    await _user_id(cp_env)
    cp_env.fake.down = True
    resp = await cp_env.client.get(f"{BASE}/payments/x", headers=USER)
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_error"


# ---------------------------------------------------------------- cancel


async def test_cancel_turns_off_renewal_but_keeps_access(cp_env: Env) -> None:
    user_id = await _user_id(cp_env)
    cp_env.fake.payments[user_id] = [
        _payment(payment_id="sub-1", code="week_6.99_nottrial", payment_type="subscription")
    ]
    assert (await _webhook(cp_env, _callback(user_id))).status_code == 200
    cp_env.fake.subscriptions[user_id] = [
        {"subscription_id": "old-sub", "status": "canceled"},
        {"subscription_id": "sub-abc", "status": "active"},
    ]
    resp = await cp_env.client.post(f"{BASE}/cancel", headers=USER)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "canceled": True,
        "status": "canceled",
        "canceledAt": "2026-12-17T10:00:00Z",
        "alreadyCanceled": False,
        "willRenew": False,
    }
    assert cp_env.fake.calls("POST", "/subscriptions/sub-abc/cancel")
    state = await _subscription(cp_env, user_id)
    assert state is not None
    assert state["status"] == "canceled" and state["canceled_at"] is not None
    assert state["expires_at"] > dt.datetime.now(dt.UTC)
    # Доступ к генерации сохраняется до конца периода.
    assert (await cp_env.client.get("/v1/tokens/balance", headers=USER)).json()["frozen"] is False


async def test_cancel_without_active_subscription(cp_env: Env) -> None:
    await _user_id(cp_env)
    resp = await cp_env.client.post(f"{BASE}/cancel", headers=USER)
    assert resp.status_code == 200
    assert resp.json()["canceled"] is False and resp.json()["willRenew"] is False
    assert not cp_env.fake.calls("POST", "/cancel")


async def test_webhook_rate_limit_per_ip(settings, engine, fake_fal, _truncate_music) -> None:
    fake = FakeBroadApps()
    limited = _settings(settings, CLOUDPAYMENTS_WEBHOOK_RATE_LIMIT_PER_IP=2)
    app, sm = await _start(limited, engine, fake, fake_fal)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            env = Env(c, fake, sm)
            codes = [(await _webhook(env, b"{}")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
