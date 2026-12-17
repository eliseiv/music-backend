"""CRM Admin API: пользователи, экономика и расход поверх таблиц сервиса.

Ответы — словари в форме контракта Broad CRM. Понятия, которых у сервиса нет,
отдаются как `null` / пустые списки; записи, которые сервис не может исполнить,
отклоняются 400.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.crm import runtime
from app.music.enums import (
    BillingMode,
    BillingPlatform,
    SubscriptionStatus,
    TokenLedgerKind,
)
from app.music.models import (
    CrmChange,
    CrmSetting,
    MusicUser,
    PricingRule,
    TokenLedgerEntry,
    TokenProduct,
)
from app.music.repositories.ledger import LedgerRepository
from app.music.repositories.pricing import PricingRulesRepository
from app.music.repositories.subscriptions import SubscriptionsRepository
from app.music.repositories.wallets import WalletsRepository
from app.music.services import provider_costs
from app.music.services.pipeline import Pipeline
from app.music.services.pricing_service import PricingService

PRODUCT_TOKENS_MAX = 1_000_000_000
# pricing_rules.token_rate — Numeric(12, 4).
TARIFF_TOKENS_MAX = 99_999_999
TARIFF_DECIMAL_PLACES = 4
GENERATE_ENDPOINT = "/v1/tracks/generate"
# Генерация трека — это очередь из нескольких вызовов fal; дольше этого — «медленно».
SLOW_JOB_SECONDS = 300

_USER_SELECT = """
WITH p AS (
    SELECT user_id,
           count(*) FILTER (WHERE kind <> 'refund') AS payments_count,
           count(*) FILTER (WHERE kind = 'subscription') AS subscriptions_count
    FROM billing_payments GROUP BY user_id
)
SELECT u.id, u.external_id, u.created_at AS registered_at,
       coalesce(p.payments_count, 0) > 0 AS is_paid,
       coalesce(p.payments_count, 0) AS payments_count,
       greatest(coalesce(p.subscriptions_count, 0) - 1, 0) AS renewals_count,
       coalesce(w.available_tokens, 0) AS tokens,
       coalesce(s.status IN ('active', 'canceled') AND s.expires_at > now(), false)
           AS subscription_active,
       s.expires_at AS subscription_expires_at,
       s.product_external_id AS plan_id
FROM music_users u
LEFT JOIN p ON p.user_id = u.id
LEFT JOIN token_wallets w ON w.user_id = u.id
LEFT JOIN subscription_state s ON s.user_id = u.id
"""


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def _parse_bound(value: str | None, *, end: bool) -> datetime | None:
    if value is None:
        return None
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            return datetime.combine(day, time(), tzinfo=timezone.utc) + timedelta(
                days=int(end)
            )
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _bad("Invalid ISO date") from exc
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _bounds(
    date_from: str | None, date_to: str | None
) -> tuple[datetime | None, datetime | None]:
    start, end = _parse_bound(date_from, end=False), _parse_bound(date_to, end=True)
    if start and end and start >= end:
        raise _bad("Invalid date range")
    return start, end


def _plain(row: Any) -> dict[str, Any]:
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()}


def _price(product: TokenProduct | None) -> str | None:
    if product is None or product.price_minor is None or not product.currency:
        return None
    return f"{Decimal(product.price_minor) / 100:.2f} {product.currency}"


def _product_id(product: TokenProduct) -> str:
    if product.platform is BillingPlatform.adapty:
        return product.external_product_id
    return f"{product.platform.value}:{product.external_product_id}"


def _product_item(product: TokenProduct) -> dict[str, Any]:
    return {
        "product_id": _product_id(product),
        "name": product.name or product.code,
        "price": _price(product),
        "period": None,
        "purchase_kind": "subscription" if product.is_subscription else "one_time",
        "tokens": int(product.token_amount),
        "avatar_tokens": None,
        "grantable": product.is_subscription,
        "archived": product.archived,
        "updated_at": product.updated_at,
    }


def tariff_id_of(model: str) -> str:
    """Идентификатор тарифа — модель fal без `/` (он уходит в путь запроса)."""
    return model.replace("/", ":")


def _tariff_tokens(rule: PricingRule) -> float:
    """Ставка, по которой реально списывается: за трек — целое ≥ 1 после округления."""
    if rule.billing_mode is BillingMode.per_track:
        return float(PricingService.required_tokens_for_capture(rule, actual_duration_seconds=0))
    return float(rule.token_rate)


class CrmAdminService:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings

    # ---------- users ----------

    async def _page(
        self,
        session: AsyncSession,
        sql: str,
        params: dict[str, Any],
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        total = await session.scalar(
            text(f"SELECT count(*) FROM ({sql}) AS counted"), params
        )
        rows = (
            await session.execute(
                text(f"{sql} LIMIT :limit OFFSET :offset"),
                {**params, "limit": limit, "offset": offset},
            )
        ).mappings()
        return {"total": int(total or 0), "items": [_plain(row) for row in rows]}

    async def list_users(
        self,
        *,
        limit: int,
        offset: int,
        search: str | None,
        date_from: str | None,
        date_to: str | None,
        is_paid: bool | None,
    ) -> dict[str, Any]:
        start, end = _bounds(date_from, date_to)
        conditions: list[str] = []
        params: dict[str, Any] = {}
        if start:
            conditions.append("registered_at >= :start")
            params["start"] = start
        if end:
            conditions.append("registered_at < :end")
            params["end"] = end
        if is_paid is not None:
            conditions.append("is_paid = :paid")
            params["paid"] = is_paid
        if search:
            conditions.append(
                "(id::text ILIKE :search ESCAPE '\\' "
                "OR external_id ILIKE :search ESCAPE '\\')"
            )
            escaped = (
                search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            params["search"] = f"%{escaped}%"
        sql = f"SELECT * FROM ({_USER_SELECT}) AS users_view"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY registered_at DESC, id DESC"
        async with self._sessionmaker() as session:
            return await self._page(session, sql, params, limit, offset)

    async def stats(
        self, *, date_from: str | None, date_to: str | None
    ) -> dict[str, Any]:
        start, end = _bounds(date_from, date_to)
        user_conditions: list[str] = []
        payment_conditions: list[str] = []
        params: dict[str, Any] = {}
        if start:
            user_conditions.append("registered_at >= :start")
            payment_conditions.append("occurred_at >= :start")
            params["start"] = start
        if end:
            user_conditions.append("registered_at < :end")
            payment_conditions.append("occurred_at < :end")
            params["end"] = end
        users_sql = (
            "SELECT count(*) AS users_total, count(*) FILTER (WHERE is_paid) "
            f"AS paid_users FROM ({_USER_SELECT}) AS v"
        )
        if user_conditions:
            users_sql += " WHERE " + " AND ".join(user_conditions)
        money_sql = (
            "SELECT coalesce(sum(amount_usd), 0) AS amount, "
            "count(*) FILTER (WHERE amount_usd IS NULL AND amount IS NULL) AS unknown "
            "FROM billing_payments"
        )
        if payment_conditions:
            money_sql += " WHERE " + " AND ".join(payment_conditions)
        async with self._sessionmaker() as session:
            users = (await session.execute(text(users_sql), params)).mappings().one()
            money = (await session.execute(text(money_sql), params)).mappings().one()
        return {
            "users_total": int(users["users_total"]),
            "paid_users": int(users["paid_users"]),
            # Сумма платежей с известной суммой; платежи без суммы (до появления
            # учёта и события без price_usd) в неё не входят. Платежи в другой валюте
            # (рубли CloudPayments) сумма известна, но в USD-выручку они не входят.
            "payments_sum_usd": float(money["amount"]),
            "payments_sum_usd_complete": money["unknown"] == 0,
        }

    async def _require_user(
        self, session: AsyncSession, user_id: UUID, *, lock: bool = False
    ) -> MusicUser:
        stmt = select(MusicUser).where(MusicUser.id == user_id)
        if lock:
            stmt = stmt.with_for_update()
        user = (await session.execute(stmt)).scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        return user

    async def get_user(self, user_id: UUID) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            await self._require_user(session, user_id)
            item = (
                await session.execute(
                    text(f"SELECT * FROM ({_USER_SELECT}) AS v WHERE id = :id"),
                    {"id": user_id},
                )
            ).mappings().one()
            ledger = (
                await session.execute(
                    text(
                        "SELECT coalesce(sum(amount) FILTER (WHERE kind IN "
                        "('credit_purchase', 'credit_subscription_grant', "
                        "'credit_adjustment')), 0) AS credited, "
                        "coalesce(-sum(amount) FILTER (WHERE kind = 'debit_capture'), 0) "
                        "AS spent FROM token_ledger WHERE user_id = :id"
                    ),
                    {"id": user_id},
                )
            ).mappings().one()
            payments = (
                await session.execute(
                    text(
                        "SELECT amount_usd, amount, provider, occurred_at FROM billing_payments "
                        "WHERE user_id = :id ORDER BY occurred_at DESC, id DESC"
                    ),
                    {"id": user_id},
                )
            ).mappings().all()
            costs = (
                await session.execute(
                    text(
                        "SELECT provider, count(*) AS calls, count(cost_usd) AS costed, "
                        "sum(cost_usd) AS spend FROM provider_calls "
                        "WHERE user_id = :id GROUP BY provider"
                    ),
                    {"id": user_id},
                )
            ).mappings().all()
            product = None
            if item["plan_id"]:
                product = (
                    await session.execute(
                        select(TokenProduct)
                        .where(TokenProduct.external_product_id == item["plan_id"])
                        .order_by(TokenProduct.active.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
        revenue = None
        # Платёж в другой валюте (рубли CloudPayments) сумму не скрывает, но в USD-доход
        # не входит: курса у сервиса нет.
        if all(
            p["amount_usd"] is not None or p["amount"] is not None for p in payments
        ) and all(c["calls"] == c["costed"] for c in costs):
            providers = {str(c["provider"]): float(c["spend"]) for c in costs}
            revenue = {
                "income_usd": float(
                    sum(p["amount_usd"] for p in payments if p["amount_usd"] is not None)
                ),
                "api_cost_usd": float(sum(providers.values())),
                "providers": providers,
            }
        return {
            "id": str(user_id),
            "external_id": item["external_id"],
            "registered_at": item["registered_at"],
            "balance": {
                "tokens": float(item["tokens"]),
                "credited_total": float(ledger["credited"]),
                "spent_total": float(ledger["spent"]),
            },
            "subscription": {
                "plan_id": item["plan_id"],
                "plan_name": (product.name or product.code) if product else item["plan_id"],
                "price": _price(product),
                "active": item["subscription_active"],
                "expires_at": item["subscription_expires_at"],
                "last_payment_at": payments[0]["occurred_at"] if payments else None,
                "last_payment_method": payments[0]["provider"] if payments else None,
            },
            "revenue": revenue,
            # Сервис генерирует только аудио; фото и видео у него нет.
            "media_stats": None,
        }

    async def list_payments(
        self, user_id: UUID, *, limit: int, offset: int
    ) -> dict[str, Any]:
        sql = (
            "SELECT CASE WHEN b.kind = 'refund' THEN 'Refund: ' ELSE '' END || "
            "coalesce(tp.name, b.product_external_id, b.kind) AS title, "
            "b.provider || ' / ' || b.kind AS description, "
            "coalesce(b.amount_usd, b.amount) AS amount, "
            "CASE WHEN b.amount_usd IS NOT NULL THEN 'USD' "
            "WHEN b.amount IS NOT NULL THEN b.currency END AS currency, "
            "'success' AS status, b.occurred_at "
            "FROM billing_payments b LEFT JOIN LATERAL ("
            "SELECT coalesce(name, code) AS name FROM token_products "
            "WHERE external_product_id = b.product_external_id "
            "ORDER BY active DESC LIMIT 1) tp ON true "
            "WHERE b.user_id = :id ORDER BY b.occurred_at DESC, b.id DESC"
        )
        async with self._sessionmaker() as session:
            await self._require_user(session, user_id)
            return await self._page(session, sql, {"id": user_id}, limit, offset)

    async def list_requests(
        self, user_id: UUID, *, limit: int, offset: int
    ) -> dict[str, Any]:
        # Тексты промптов и ответы провайдера в операторское API не копируются.
        sql = (
            "SELECT :endpoint AS endpoint, NULL AS prompt_preview, "
            "CASE j.status WHEN 'succeeded' THEN 200 WHEN 'failed' THEN 502 "
            "WHEN 'canceled' THEN 499 ELSE 202 END AS status_code, "
            "CASE WHEN j.status IN ('failed', 'canceled') THEN 'error' "
            "WHEN extract(epoch FROM coalesce(j.finished_at, now()) - j.created_at) "
            ">= :slow THEN 'slow' ELSE 'ok' END AS status, "
            "CASE WHEN j.finished_at IS NOT NULL THEN "
            "extract(epoch FROM j.finished_at - j.created_at) END AS duration_sec, "
            "j.created_at AS sent_at, "
            "CASE WHEN j.status = 'succeeded' THEN j.captured_tokens "
            "ELSE j.reserved_tokens END AS tokens_spent, "
            "c.cost AS provider_cost_usd, "
            "EXISTS (SELECT 1 FROM token_ledger l WHERE l.idempotency_key = "
            "'job:' || j.id::text || '\\:credit_release') AS refunded "
            "FROM jobs j LEFT JOIN LATERAL ("
            "SELECT CASE WHEN count(*) > 0 AND count(*) = count(cost_usd) "
            "THEN sum(cost_usd) END AS cost FROM provider_calls "
            "WHERE job_id = j.id) c ON true "
            "WHERE j.user_id = :id ORDER BY j.created_at DESC, j.id DESC"
        )
        params = {"id": user_id, "endpoint": GENERATE_ENDPOINT, "slow": SLOW_JOB_SECONDS}
        async with self._sessionmaker() as session:
            await self._require_user(session, user_id)
            return await self._page(session, sql, params, limit, offset)

    async def adjust_tokens(self, user_id: UUID, amount: int) -> dict[str, Any]:
        if amount == 0:
            raise _bad("Amount must not be zero")
        async with self._sessionmaker() as session, session.begin():
            await self._require_user(session, user_id)
            wallet = await WalletsRepository(session).ensure_exists(user_id)
            if wallet.available_tokens + amount < 0:
                raise _bad("Insufficient tokens: the balance would become negative")
            wallet.available_tokens += amount
            await LedgerRepository(session).insert_or_get(
                user_id=user_id,
                wallet_id=wallet.id,
                kind=(
                    TokenLedgerKind.credit_adjustment
                    if amount > 0
                    else TokenLedgerKind.debit_adjustment
                ),
                amount=amount,
                balance_after_available=wallet.available_tokens,
                balance_after_reserved=wallet.reserved_tokens,
                ref_type="crm_adjustment",
                ref_id=str(uuid.uuid4()),
                meta={"source": "crm"},
            )
            return {"id": str(user_id), "tokens": float(wallet.available_tokens)}

    async def grant_subscription(
        self, user_id: UUID, *, product_id: str, expires_in_days: int, grant_id: str
    ) -> dict[str, Any]:
        ref_id = (
            grant_id
            if len(grant_id) <= 128
            else hashlib.sha256(grant_id.encode("utf-8")).hexdigest()
        )
        kind = TokenLedgerKind.credit_subscription_grant
        async with self._sessionmaker() as session, session.begin():
            await self._require_user(session, user_id)
            wallet = await WalletsRepository(session).ensure_exists(user_id)
            state = await SubscriptionsRepository(session).ensure_exists(user_id)
            ledger = LedgerRepository(session)
            existing = (
                await session.execute(
                    select(TokenLedgerEntry).where(
                        TokenLedgerEntry.idempotency_key
                        == ledger.make_idempotency_key("crm_subscription", ref_id, kind)
                    )
                )
            ).scalar_one_or_none()
            now = datetime.now(tz=timezone.utc)
            if existing is not None:
                meta = existing.meta or {}
                if (
                    existing.user_id != user_id
                    or meta.get("product_id") != product_id
                    or meta.get("days") != expires_in_days
                ):
                    raise HTTPException(
                        status_code=409, detail="Grant id reused with a different payload"
                    )
                return {
                    "id": str(user_id),
                    "tokens": float(wallet.available_tokens),
                    "subscription_active": _is_active(state, now),
                    "subscription_expires_at": state.expires_at,
                    "applied": False,
                }
            product = await self._find_product(session, product_id)
            if product is None or not product.is_subscription:
                raise _bad("Product is not a grantable subscription")
            base = state.expires_at if _is_active(state, now) else now
            assert base is not None
            state.status = SubscriptionStatus.active
            state.product_external_id = product.external_product_id
            state.expires_at = base + timedelta(days=expires_in_days)
            if state.started_at is None:
                state.started_at = now
            wallet.frozen = False
            wallet.available_tokens += int(product.token_amount)
            await ledger.insert_or_get(
                user_id=user_id,
                wallet_id=wallet.id,
                kind=kind,
                amount=int(product.token_amount),
                balance_after_available=wallet.available_tokens,
                balance_after_reserved=wallet.reserved_tokens,
                ref_type="crm_subscription",
                ref_id=ref_id,
                meta={"source": "crm", "product_id": product_id, "days": expires_in_days},
            )
            return {
                "id": str(user_id),
                "tokens": float(wallet.available_tokens),
                "subscription_active": True,
                "subscription_expires_at": state.expires_at,
                "applied": True,
            }

    # ---------- products ----------

    async def _find_product(
        self, session: AsyncSession, product_id: str, *, lock: bool = False
    ) -> TokenProduct | None:
        stmt = select(TokenProduct).where(TokenProduct.active.is_(True))
        if lock:
            stmt = stmt.with_for_update()
        for product in (await session.execute(stmt)).scalars():
            if _product_id(product) == product_id:
                return product
        return None

    async def list_products(self, *, scope: str) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            products = (
                await session.execute(
                    select(TokenProduct)
                    .where(TokenProduct.active.is_(True))
                    .order_by(
                        TokenProduct.is_subscription.desc(),
                        TokenProduct.token_amount,
                        TokenProduct.code,
                    )
                )
            ).scalars().all()
        items = [_product_item(p) for p in products]
        if scope == "grantable":
            items = [item for item in items if item["grantable"]]
        return {"items": items}

    @staticmethod
    def _audit(
        session: AsyncSession,
        *,
        resource: str,
        item_id: str,
        actor: str | None,
        previous: Any,
        value: Any,
    ) -> None:
        session.add(
            CrmChange(
                resource=resource,
                item_id=item_id[:255],
                actor=(actor or "admin")[:255],
                previous=previous,
                value=value,
            )
        )

    @staticmethod
    def _check_version(current: datetime | None, expected: datetime | None) -> None:
        if expected is not None and expected != current:
            raise HTTPException(
                status_code=409, detail="Configuration changed; reload and retry"
            )

    @staticmethod
    def _reject_unsupported(data: dict[str, Any]) -> None:
        if data.get("avatar_tokens") is not None or data.get("is_default") is not None:
            raise _bad("Avatar tokens and a default product are not supported")

    @staticmethod
    def _check_product_tokens(tokens: int) -> None:
        if not 1 <= tokens <= PRODUCT_TOKENS_MAX:
            raise _bad(f"Product tokens must be between 1 and {PRODUCT_TOKENS_MAX}")

    async def create_product(
        self, data: dict[str, Any], actor: str | None
    ) -> dict[str, Any]:
        product_id = data["product_id"]
        if any(ch.isspace() or ord(ch) < 32 for ch in product_id) or "/" in product_id:
            raise _bad("Invalid product id")
        self._reject_unsupported(data)
        self._check_product_tokens(data["tokens"])
        code = "crm_" + hashlib.sha256(product_id.encode("utf-8")).hexdigest()[:24]
        async with self._sessionmaker() as session, session.begin():
            # Покупки приходят через Adapty; продукт CRM — товар этого канала.
            inserted = await session.scalar(
                pg_insert(TokenProduct)
                .values(
                    code=code,
                    name=data["name"],
                    platform=BillingPlatform.adapty,
                    external_product_id=product_id,
                    token_amount=data["tokens"],
                    active=True,
                    archived=False,
                    is_subscription=data["purchase_kind"] == "subscription",
                )
                .on_conflict_do_nothing()
                .returning(TokenProduct.id)
            )
            if inserted is None:
                raise _bad("Product already exists")
            product = await session.get(TokenProduct, inserted)
            assert product is not None
            item = _product_item(product)
            self._audit(
                session,
                resource="products",
                item_id=product_id,
                actor=actor,
                previous=None,
                value={"tokens": item["tokens"], "purchase_kind": item["purchase_kind"]},
            )
        return {**item, "effective_after_seconds": 0}

    async def update_product(
        self, product_id: str, data: dict[str, Any], actor: str | None
    ) -> dict[str, Any]:
        self._reject_unsupported(data)
        tokens, archived = data.get("tokens"), data.get("archived")
        if tokens is None and archived is None:
            raise _bad("Specify tokens and/or archived")
        if tokens is not None:
            self._check_product_tokens(tokens)
        async with self._sessionmaker() as session, session.begin():
            product = await self._find_product(session, product_id, lock=True)
            if product is None:
                raise HTTPException(status_code=404, detail="Product not found")
            self._check_version(product.updated_at, data.get("if_updated_at"))
            previous = {"tokens": int(product.token_amount), "archived": product.archived}
            changed = (tokens is not None and tokens != previous["tokens"]) or (
                archived is not None and archived != previous["archived"]
            )
            if changed:
                if tokens is not None:
                    product.token_amount = tokens
                if archived is not None:
                    product.archived = archived
                product.updated_at = await session.scalar(text("SELECT clock_timestamp()"))
                await session.flush()
                self._audit(
                    session,
                    resource="products",
                    item_id=product_id,
                    actor=actor,
                    previous=previous,
                    value={
                        "tokens": int(product.token_amount),
                        "archived": product.archived,
                    },
                )
            item = _product_item(product)
        return {
            **item,
            "previous_tokens": previous["tokens"],
            "changed": changed,
            "effective_after_seconds": 0,
        }

    async def delete_product(self, product_id: str, actor: str | None) -> None:
        async with self._sessionmaker() as session, session.begin():
            product = await self._find_product(session, product_id, lock=True)
            if product is None:
                raise HTTPException(status_code=404, detail="Product not found")
            used = await session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM billing_payments "
                    "WHERE product_external_id = :ext) "
                    "OR EXISTS (SELECT 1 FROM subscription_state "
                    "WHERE product_external_id = :ext) "
                    "OR EXISTS (SELECT 1 FROM token_ledger "
                    "WHERE meta->>'product' = :ext OR meta->>'product_id' = :pid)"
                ),
                {"ext": product.external_product_id, "pid": product_id},
            )
            if used:
                raise _bad("Product has purchase history; archive it instead")
            self._audit(
                session,
                resource="products",
                item_id=product_id,
                actor=actor,
                previous={"tokens": int(product.token_amount)},
                value=None,
            )
            await session.delete(product)

    # ---------- pricing ----------

    def _tariff_models(self) -> list[tuple[str, str]]:
        models = [(self._settings.FAL_MUSIC_MODEL, "primary")]
        for model in (Pipeline.FALLBACK_VOCAL_MODEL, Pipeline.FALLBACK_MUSIC_MODEL):
            if model != self._settings.FAL_MUSIC_MODEL:
                models.append((model, "fallback"))
        return models

    @staticmethod
    def _tariff_item(model: str, role: str, rule: PricingRule) -> dict[str, Any]:
        per_track = rule.billing_mode is BillingMode.per_track
        return {
            "tariff_id": tariff_id_of(model),
            "kind": "music",
            "name": (
                "Генерация трека"
                if role == "primary"
                else "Генерация трека (резервная модель, не больше основного тарифа)"
            ),
            "provider": provider_costs.FAL_PROVIDER,
            "model": model,
            "unit": "track" if per_track else "minute",
            "options": {
                "role": role,
                "billing_mode": rule.billing_mode.value,
                "rounding_mode": rule.rounding_mode.value,
            },
            "tokens": _tariff_tokens(rule),
            "updated_at": rule.created_at,
        }

    async def _tariffs(self, session: AsyncSession) -> list[dict[str, Any]]:
        repo = PricingRulesRepository(session)
        items = []
        for model, role in self._tariff_models():
            rule = await repo.get_active_rule(provider_model=model)
            if rule is not None:
                items.append(self._tariff_item(model, role, rule))
        return items

    async def list_pricing(self) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            return {"items": await self._tariffs(session)}

    async def update_pricing(
        self, tariff_id: str, data: dict[str, Any], actor: str | None
    ) -> dict[str, Any]:
        tokens = Decimal(str(data["tokens"]))
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('crm-pricing'))")
            )
            model, role = next(
                (
                    (m, r)
                    for m, r in self._tariff_models()
                    if tariff_id_of(m) == tariff_id_of(tariff_id)
                ),
                (None, None),
            )
            rule = (
                await PricingRulesRepository(session).get_active_rule(
                    provider_model=model
                )
                if model is not None
                else None
            )
            if model is None or role is None or rule is None:
                raise HTTPException(status_code=404, detail="Tariff not found")
            previous = self._tariff_item(model, role, rule)
            self._check_version(previous["updated_at"], data.get("if_updated_at"))
            if rule.billing_mode is BillingMode.per_track:
                if tokens != tokens.to_integral_value() or not 1 <= tokens <= TARIFF_TOKENS_MAX:
                    raise _bad(
                        "A per-track tariff must be a whole number between 1 and "
                        f"{TARIFF_TOKENS_MAX}"
                    )
            elif (
                tokens <= 0
                or tokens > TARIFF_TOKENS_MAX
                or tokens != round(tokens, TARIFF_DECIMAL_PLACES)
            ):
                raise _bad(
                    f"A per-minute tariff must be above 0, at most {TARIFF_TOKENS_MAX} "
                    f"and have at most {TARIFF_DECIMAL_PLACES} decimal places"
                )
            changed = float(tokens) != previous["tokens"]
            current = previous
            if changed:
                # Тарифы версионируются: новая строка действует с этого момента,
                # прежние остаются историей для уже созданных job'ов.
                stamp = await session.scalar(text("SELECT clock_timestamp()"))
                new_rule = PricingRule(
                    provider_model=model,
                    billing_mode=rule.billing_mode,
                    token_rate=tokens,
                    rounding_mode=rule.rounding_mode,
                    precharge_default_units=rule.precharge_default_units,
                    active_from=stamp,
                    created_at=stamp,
                )
                session.add(new_rule)
                await session.flush()
                current = self._tariff_item(model, role, new_rule)
                self._audit(
                    session,
                    resource="pricing",
                    item_id=previous["tariff_id"],
                    actor=actor,
                    previous=previous["tokens"],
                    value=current["tokens"],
                )
        return {
            **current,
            "previous_tokens": previous["tokens"],
            "changed": changed,
            "effective_after_seconds": 0,
        }

    # ---------- settings ----------

    async def list_settings(self) -> dict[str, Any]:
        async with self._sessionmaker() as session:
            rows = await runtime.load_rows(session)
        return {
            "items": [
                runtime.describe(d, rows.get(d.setting_id), self._settings)
                for d in runtime.SETTINGS
            ]
        }

    async def update_setting(
        self, setting_id: str, data: dict[str, Any], actor: str | None
    ) -> dict[str, Any]:
        definition = runtime.find(setting_id)
        if definition is None:
            raise HTTPException(status_code=404, detail="Setting not found")
        if definition.readonly:
            raise _bad("Setting is read-only")
        value = data["value"]
        if definition.type == "string" and isinstance(value, str):
            value = value.strip()
        problem = runtime.validate(definition, value, self._settings)
        if problem is not None:
            raise _bad(problem)
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('crm-settings'))")
            )
            row = await session.get(CrmSetting, setting_id)
            previous = runtime.describe(definition, row, self._settings)
            self._check_version(previous["updated_at"], data.get("if_updated_at"))
            changed = value != previous["value"]
            current = previous
            if changed:
                stamp = await session.scalar(text("SELECT clock_timestamp()"))
                if row is None:
                    row = CrmSetting(setting_id=setting_id, value=value, updated_at=stamp)
                    session.add(row)
                else:
                    row.value = value
                    row.updated_at = stamp
                await session.flush()
                current = runtime.describe(definition, row, self._settings)
                self._audit(
                    session,
                    resource="settings",
                    item_id=setting_id,
                    actor=actor,
                    previous=previous["value"],
                    value=value,
                )
        return {
            **current,
            "previous_value": previous["value"],
            "changed": changed,
            "effective_after_seconds": 0,
        }

    # ---------- costs ----------

    async def daily_costs(
        self, *, date_from: str, date_to: str, limit: int, offset: int
    ) -> dict[str, Any]:
        try:
            if len(date_from) != 10 or len(date_to) != 10:
                raise ValueError
            start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
        except ValueError as exc:
            raise _bad("Use YYYY-MM-DD for date_from and date_to") from exc
        if start > end:
            raise _bad("date_from must not be after date_to")
        if (end - start).days + 1 > provider_costs.MAX_COST_PERIOD_DAYS:
            raise _bad(
                f"The period must not exceed {provider_costs.MAX_COST_PERIOD_DAYS} days"
            )
        async with self._sessionmaker() as session:
            total, rows = await provider_costs.daily_costs(
                session, date_from=start, date_to=end, limit=limit, offset=offset
            )
        return {
            "total": total,
            "items": [
                {
                    "date": row.date.isoformat(),
                    "provider": row.provider,
                    "spend_usd": row.spend_usd,
                    "requests": row.requests,
                    "tokens": row.tokens,
                }
                for row in rows
            ],
        }


def _is_active(state: Any, now: datetime) -> bool:
    return (
        state.status in (SubscriptionStatus.active, SubscriptionStatus.canceled)
        and state.expires_at is not None
        and state.expires_at > now
    )
