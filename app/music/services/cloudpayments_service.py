"""RU-оплата картой через агрегатор BroadApps (CloudPayments) — «как в Chat Bot».

| операция | кто вызывает | якорь доверия |
|---|---|---|
| `handle_webhook` | агрегатор, ПУБЛИЧНО | наш собственный verify-запрос к агрегатору |
| `checkout` / `check_payment` / `cancel` | клиент | API-ключ + `X-User-Id` |

Порядок вебхука, каждый шаг — защита:
0. конфиг: без API-токена → 500 (проверить нечем ⇒ начислять нельзя; агрегатор ретраит);
1. форма тела → `ignored` (без БД и исходящих вызовов);
2. гейт `Status=Completed` + `OperationType=Payment`;
3. пользователь: `AccountId` → fallback `Data.user_id`, поиск по `music_users.id`, затем по
   `external_id`; промах → `user_not_found` БЕЗ исходящего verify (endpoint публичный);
4. verify `GET /users/{id}/payments` нашим ключом; сбой → 500 (ретрай, платёж не теряется);
5. сверка: статус ∈ `CLOUDPAYMENTS_PAID_STATUSES`, `paid_at` в окне свежести, есть
   `payment_id`, `product.code`, `product.payment_type`;
6. начисление каждого платежа в СВОЕЙ транзакции.

Журнал оплат — `billing_payments` (`provider = 'cloudpayments'`, `ref_key =
cloudpayments:{payment_id}`, сумма и валюта из сверки): та же таблица, что у Adapty/RuStore,
поэтому оплата сразу видна в CRM (`/v1/admin/users/{id}/payments`, `payments_count`,
`is_paid`, последний платёж). Идемпотентность начисления — ledger-ключ `cp-txn:{payment_id}`.
`payment_id` — ИЗ VERIFY, никогда `TransactionId` колбэка.

Сколько токенов — только из серверной конфигурации, не из платежа: `token_products` (код
BroadApps = `external_product_id`, как у Adapty; без учёта регистра) →
`CLOUDPAYMENTS_PRODUCT_TOKENS` → для подписки `CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT`.
Разовый пак без настроенных токенов не начисляется (WARNING, статус `paid_not_credited`).
"""

from __future__ import annotations

import datetime
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import APIError
from app.config import Settings
from app.crm.credentials import (
    CLOUDPAYMENTS_API_TOKEN,
    CredentialService,
    CredentialUnavailableError,
)
from app.crm.runtime import CLOUDPAYMENTS_APP_ID, RuntimeSettings
from app.music.enums import (
    BillingPlatform,
    BillingProvider,
    SubscriptionStatus,
    TokenLedgerKind,
)
from app.music.models import (
    BillingPayment,
    CloudPaymentsCheckout,
    MusicUser,
    SubscriptionState,
    TokenLedgerEntry,
    TokenProduct,
)
from app.music.providers.billing import cloudpayments as cp
from app.music.repositories.subscriptions import SubscriptionsRepository
from app.music.repositories.wallets import WalletsRepository

logger = logging.getLogger(__name__)

_CLOCK_SKEW = datetime.timedelta(seconds=120)
_DEFAULT_API_BASE = "https://pay.broadapps.dev/api/v1"
LEDGER_REF_TYPE = "cloudpayments_payment"

PaymentStatus = Literal["pending", "credited", "paid_not_credited", "failed", "expired"]
PaymentKind = Literal["tokens", "subscription"]


# --- ошибки API (коды — как в Chat Bot, клиент различает их) ---


def not_configured() -> APIError:
    return APIError(
        "CloudPayments checkout is not configured on this instance",
        code="cloudpayments_checkout_not_configured",
        http_status=503,
    )


def _webhook_misconfigured() -> APIError:
    return APIError(
        "CloudPayments API token is not configured",
        code="cloudpayments_webhook_misconfigured",
        http_status=500,
    )


def _verification_unavailable() -> APIError:
    return APIError(
        "CloudPayments verification unavailable",
        code="cloudpayments_verification_unavailable",
        http_status=500,
    )


def _upstream() -> APIError:
    return APIError("Payment provider unavailable", code="upstream_error", http_status=502)


def _unknown_product() -> APIError:
    return APIError("Unknown product", code="unknown_product", http_status=422)


def _payment_not_found() -> APIError:
    return APIError("Payment not found", code="payment_not_found", http_status=404)


def journal_key(payment_id: str) -> str:
    return f"cloudpayments:{payment_id}"


def ledger_key(payment_id: str) -> str:
    return f"cp-txn:{payment_id}"


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


@dataclass(frozen=True)
class WebhookOutcome:
    result: str  # applied | duplicate | ignored | rejected | error
    reason: str | None = None


@dataclass(frozen=True)
class CheckoutResult:
    payment_id: str
    payment_url: str
    status: str
    expires_at: str | None


@dataclass(frozen=True)
class PaymentStatusResult:
    payment_id: str
    status: PaymentStatus
    product_id: str | None = None
    kind: PaymentKind | None = None
    credits_granted: int | None = None


@dataclass(frozen=True)
class CancelOutcome:
    canceled: bool
    status: str | None
    canceled_at: str | None
    already_canceled: bool | None
    will_renew: bool


@dataclass
class _StatusTrace:
    source: str = "journal"
    credited_now: bool = False
    product_id: str | None = None
    provider_status: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class _Grant:
    kind: str
    tokens: int
    period_days: int | None
    product_external_id: str


@dataclass
class _ApplyCounts:
    credited: int = 0
    duplicate: int = 0
    skipped: list[str] = field(default_factory=list)


def _is_active(state: SubscriptionState, now: datetime.datetime) -> bool:
    return (
        state.status in (SubscriptionStatus.active, SubscriptionStatus.canceled)
        and state.expires_at is not None
        and state.expires_at > now
    )


class CloudPaymentsService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        credentials: CredentialService,
        client: cp.BroadAppsClient,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._credentials = credentials
        self._runtime = RuntimeSettings(sessionmaker, settings)
        self._client = client

    # ------------------------------------------------------------------------------------------
    # Конфигурация: CRM-оверлей → env, на КАЖДЫЙ вызов (запись из CRM действует сразу)
    # ------------------------------------------------------------------------------------------

    async def config(self) -> cp.CloudPaymentsConfig:
        try:
            token = await self._credentials.effective(CLOUDPAYMENTS_API_TOKEN, strict=True)
        except CredentialUnavailableError:
            # Нерасшифровываемая запись = «не настроено» (громко), а не звонок с ключом из .env.
            logger.error("cloudpayments_api_token_unreadable")
            token = ""
        app_id = await self._runtime.get(CLOUDPAYMENTS_APP_ID)
        return cp.CloudPaymentsConfig(
            api_base=(self._settings.CLOUDPAYMENTS_API_BASE or "").strip().rstrip("/")
            or _DEFAULT_API_BASE,
            app_id=app_id.strip() if isinstance(app_id, str) else "",
            api_token=token.strip(),
            paid_statuses=self._settings.cloudpayments_paid_statuses(),
            freshness_hours=self._settings.CLOUDPAYMENTS_PAYMENT_FRESHNESS_HOURS,
        )

    async def require_checkout_config(self) -> cp.CloudPaymentsConfig:
        config = await self.config()
        if not config.checkout_configured():
            raise not_configured()
        return config

    # ------------------------------------------------------------------------------------------
    # Продукт → токены (серверная конфигурация, анти-подделка)
    # ------------------------------------------------------------------------------------------

    @staticmethod
    async def _catalog_product(session: AsyncSession, code: str) -> TokenProduct | None:
        """Активный продукт с этим store id (как Adapty: `external_product_id`), без регистра.

        Архивный продукт продолжает начислять (как у Adapty); при совпадении на нескольких
        платформах предпочитается Adapty, затем совпадение по внутреннему `code`.
        """
        lowered = code.lower()
        stmt = (
            select(TokenProduct)
            .where(
                TokenProduct.active.is_(True),
                or_(
                    func.lower(TokenProduct.external_product_id) == lowered,
                    func.lower(TokenProduct.code) == lowered,
                ),
            )
            .order_by(
                case(
                    (func.lower(TokenProduct.external_product_id) == lowered, 0), else_=1
                ),
                case((TokenProduct.platform == BillingPlatform.adapty, 0), else_=1),
                TokenProduct.code,
            )
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    def _mapped_tokens(self, code: str) -> int | None:
        return self._settings.cloudpayments_product_tokens().get(code.lower())

    async def validate_product(self, product_id: str) -> None:
        """Гейт checkout, симметричный вебхуку: ссылка — только на то, что вебхук начислит."""
        async with self._sessionmaker() as session:
            product = await self._catalog_product(session, product_id)
        if product is not None:
            return
        if self._mapped_tokens(product_id) or cp.looks_like_subscription(product_id):
            return
        raise _unknown_product()

    def _resolve_grant(
        self, payment: cp.CreditablePayment, product: TokenProduct | None
    ) -> _Grant | str:
        """Класс и сумма гранта; строка — причина пропуска."""
        kind = cp.kind_for_payment_type(payment.payment_type)
        if kind is None:
            return "unknown_payment_type"
        code = payment.product_code
        mapped = self._mapped_tokens(code)
        # Агрегатор бывает ошибается в классе (Chat Bot ADR-057: недельная подписка пришла как
        # one_time). Прежде чем потерять оплату — переклассифицировать по каталогу / имени.
        if kind == cp.KIND_TOKENS:
            is_sub_product = product is not None and product.is_subscription
            is_token_product = (
                product is not None and not product.is_subscription
            ) or mapped is not None
            if is_sub_product or (not is_token_product and cp.looks_like_subscription(code)):
                logger.warning(
                    "cloudpayments_payment_type_mismatch payment_id=%s product=%s",
                    payment.payment_id,
                    code,
                )
                kind = cp.KIND_SUBSCRIPTION
        catalog_tokens = int(product.token_amount) if product is not None else 0
        external_id = product.external_product_id if product is not None else code
        if kind == cp.KIND_TOKENS:
            tokens = catalog_tokens or mapped or 0
            if tokens <= 0:
                return "unknown_product"
            return _Grant(
                kind=kind, tokens=tokens, period_days=None, product_external_id=external_id
            )
        tokens = (
            catalog_tokens or mapped or self._settings.CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT
        )
        return _Grant(
            kind=kind,
            tokens=tokens,
            period_days=cp.interval_days(code),
            product_external_id=external_id,
        )

    # ------------------------------------------------------------------------------------------
    # Вебхук
    # ------------------------------------------------------------------------------------------

    def _log(self, outcome: WebhookOutcome, **fields: Any) -> WebhookOutcome:
        """Ровно одна запись на колбэк. Allowlist: ни карты, ни `Data`, ни bearer, ни email."""
        present = {"result": outcome.result, "reason": outcome.reason, **fields}
        level = logging.INFO
        if outcome.result in ("rejected", "error") or outcome.reason == "user_not_found":
            level = logging.WARNING
        logger.log(
            level,
            "cloudpayments_webhook_outcome %s",
            " ".join(f"{k}={v}" for k, v in present.items() if v is not None),
        )
        return outcome

    @staticmethod
    async def _resolve_user(session: AsyncSession, ref: str) -> uuid.UUID | None:
        """Наш `music_users.id` (его шлёт checkout), иначе `external_id` (`X-User-Id`)."""
        as_id = cp.as_uuid(ref)
        if as_id is not None:
            found = await session.scalar(select(MusicUser.id).where(MusicUser.id == as_id))
            if found is not None:
                return found
        return await session.scalar(select(MusicUser.id).where(MusicUser.external_id == ref))

    async def handle_webhook(self, raw: bytes) -> WebhookOutcome:
        config = await self.config()
        if not config.verify_configured():
            self._log(WebhookOutcome("error", "not_configured"))
            raise _webhook_misconfigured()

        if not raw:
            return self._log(WebhookOutcome("ignored", "empty_body"))
        try:
            body: Any = json.loads(raw)
        except ValueError:
            return self._log(WebhookOutcome("ignored", "invalid_json"))
        if not isinstance(body, dict):
            return self._log(WebhookOutcome("ignored", "not_an_object"))

        txn = cp.parse_transaction_id(body)
        if not cp.is_completed_payment(body):
            return self._log(WebhookOutcome("ignored", "not_a_completed_payment"), txn=txn)
        account_ref = cp.parse_account_ref(body)
        if account_ref is None:
            return self._log(WebhookOutcome("ignored", "invalid_account_id"), txn=txn)

        # Резолв ДО любого исходящего вызова; сессия закрывается до сетевого запроса.
        async with self._sessionmaker() as session:
            user_id = await self._resolve_user(session, account_ref)
        if user_id is None:
            return self._log(WebhookOutcome("ignored", "user_not_found"), txn=txn)

        try:
            data = await self._list_payments(config, user_id, cp.as_uuid(account_ref))
        except cp.ProviderUnavailable as exc:
            self._log(
                WebhookOutcome("error", "verify_failed"),
                txn=txn,
                user_id=user_id,
                provider_reason=exc.reason,
            )
            raise _verification_unavailable() from exc
        statuses = ",".join(cp.payment_statuses(data)) or None

        creditable = cp.select_creditable_payments(
            data,
            paid_statuses=config.paid_statuses,
            now=_now(),
            freshness_hours=config.freshness_hours,
        )
        if not creditable:
            return self._log(
                WebhookOutcome("ignored", "no_creditable_payment"),
                txn=txn,
                user_id=user_id,
                statuses=statuses,
            )

        counts = _ApplyCounts()
        for payment in creditable:
            status = await self._apply_payment(payment, user_id)
            if status == "credited":
                counts.credited += 1
            elif status == "duplicate":
                counts.duplicate += 1
            else:
                counts.skipped.append(status)

        if counts.credited:
            outcome = WebhookOutcome("applied", "granted")
        elif counts.skipped:
            # Наш verify подтвердил деньги, а токенов ноль — ошибка конфигурации продукта.
            outcome = WebhookOutcome("rejected", counts.skipped[0])
        else:
            outcome = WebhookOutcome("duplicate", "duplicate_delivery")
        return self._log(
            outcome, txn=txn, user_id=user_id, credited=counts.credited, statuses=statuses
        )

    async def _list_payments(
        self, config: cp.CloudPaymentsConfig, user_id: uuid.UUID, other: uuid.UUID | None
    ) -> list[dict[str, Any]]:
        """По нашему userId (его шлёт checkout) и по исходному AccountId, если он другой."""
        merged = list(await self._client.list_payments(config, account_id=user_id))
        if other is not None and other != user_id:
            merged.extend(await self._client.list_payments(config, account_id=other))
        return cp.dedup_unique(merged)

    async def _apply_payment(self, payment: cp.CreditablePayment, user_id: uuid.UUID) -> str:
        """Журнал + токены + подписка ОДНОГО платежа в одной транзакции.

        Возвращает `credited` / `duplicate` / причину пропуска. Сбой БД пробрасывается
        (rollback этого платежа → 500 → ретрай); уже начисленные платежи остаются.
        """
        async with self._sessionmaker() as session, session.begin():
            product = await self._catalog_product(session, payment.product_code)
            grant = self._resolve_grant(payment, product)
            if isinstance(grant, str):
                logger.warning(
                    "cloudpayments_payment_skipped reason=%s payment_id=%s product=%s "
                    "payment_type=%s user_id=%s",
                    grant,
                    payment.payment_id,
                    payment.product_code,
                    payment.payment_type,
                    user_id,
                )
                return grant

            is_sub = grant.kind == cp.KIND_SUBSCRIPTION
            usd = payment.amount if payment.currency == "USD" else None
            journal_id = await session.scalar(
                pg_insert(BillingPayment)
                .values(
                    user_id=user_id,
                    provider=cp.PROVIDER,
                    kind="subscription" if is_sub else "one_time",
                    product_external_id=grant.product_external_id,
                    ref_key=journal_key(payment.payment_id),
                    amount_usd=usd,
                    # Сумма — только для CRM (реальные рубли во вкладке «Платежи»).
                    amount=payment.amount,
                    currency=payment.currency,
                    occurred_at=payment.paid_at,
                )
                .on_conflict_do_nothing(index_elements=[BillingPayment.ref_key])
                .returning(BillingPayment.id)
            )
            if journal_id is None:
                return "duplicate"

            wallet = await WalletsRepository(session).ensure_exists(user_id)
            if is_sub:
                now = _now()
                state = await SubscriptionsRepository(session).ensure_exists(user_id)
                period = datetime.timedelta(
                    days=grant.period_days or cp.DEFAULT_SUBSCRIPTION_DAYS
                )
                new_expires = now + period
                # Никогда не укорачиваем более длинную действующую подписку (в т.ч. App Store).
                longer = (
                    _is_active(state, now)
                    and state.expires_at is not None
                    and state.expires_at > new_expires
                )
                if not longer:
                    state.status = SubscriptionStatus.active
                    state.provider = BillingProvider.cloudpayments
                    state.product_external_id = grant.product_external_id
                    state.expires_at = new_expires
                    state.canceled_at = None
                    if state.started_at is None:
                        state.started_at = now
                state.last_event_id = journal_key(payment.payment_id)[:160]
                wallet.frozen = False

            if grant.tokens > 0:
                inserted = await session.scalar(
                    pg_insert(TokenLedgerEntry)
                    .values(
                        user_id=user_id,
                        wallet_id=wallet.id,
                        kind=(
                            TokenLedgerKind.credit_subscription_grant
                            if is_sub
                            else TokenLedgerKind.credit_purchase
                        ),
                        amount=grant.tokens,
                        balance_after_available=wallet.available_tokens + grant.tokens,
                        balance_after_reserved=wallet.reserved_tokens,
                        ref_type=LEDGER_REF_TYPE,
                        ref_id=payment.payment_id,
                        idempotency_key=ledger_key(payment.payment_id),
                        meta={"product": grant.product_external_id, "source": cp.PROVIDER},
                    )
                    .on_conflict_do_nothing(index_elements=[TokenLedgerEntry.idempotency_key])
                    .returning(TokenLedgerEntry.id)
                )
                if inserted is not None:
                    wallet.available_tokens += grant.tokens
        return "credited"

    # ------------------------------------------------------------------------------------------
    # Checkout
    # ------------------------------------------------------------------------------------------

    async def checkout(
        self, *, user_id: uuid.UUID, product_id: str, customer_email: str
    ) -> CheckoutResult:
        config = await self.require_checkout_config()
        await self.validate_product(product_id)
        try:
            link = await self._client.create_payment_link(
                config, user_id=user_id, product_id=product_id, customer_email=customer_email
            )
        except cp.ProviderUnavailable as exc:
            logger.warning(
                "cloudpayments_checkout_outcome result=error reason=%s user_id=%s product=%s",
                exc.reason,
                user_id,
                product_id,
            )
            raise _upstream() from exc
        if link.payment_id and len(link.payment_id) <= cp.PAYMENT_ID_MAX_LENGTH:
            async with self._sessionmaker() as session, session.begin():
                await session.execute(
                    pg_insert(CloudPaymentsCheckout)
                    .values(
                        payment_id=link.payment_id,
                        user_id=user_id,
                        product_id=product_id[:160],
                        expires_at=cp.parse_instant(link.expires_at),
                    )
                    .on_conflict_do_nothing(index_elements=[CloudPaymentsCheckout.payment_id])
                )
        logger.info(
            "cloudpayments_checkout_outcome result=applied user_id=%s product=%s payment_id=%s",
            user_id,
            product_id,
            link.payment_id,
        )
        return CheckoutResult(
            payment_id=link.payment_id,
            payment_url=link.payment_url,
            status=link.status,
            expires_at=link.expires_at,
        )

    # ------------------------------------------------------------------------------------------
    # Статус платежа: журнал → ссылка checkout → провайдер; оплаченный — начислить сейчас
    # ------------------------------------------------------------------------------------------

    async def check_payment(self, *, user_id: uuid.UUID, payment_id: str) -> PaymentStatusResult:
        config = await self.require_checkout_config()
        trace = _StatusTrace()
        try:
            result = await self._check_payment(config, user_id, payment_id, trace)
        except APIError as exc:
            self._log_status(exc.code, trace, user_id, payment_id)
            raise
        self._log_status(result.status, trace, user_id, payment_id)
        return result

    async def _check_payment(
        self,
        config: cp.CloudPaymentsConfig,
        user_id: uuid.UUID,
        payment_id: str,
        trace: _StatusTrace,
    ) -> PaymentStatusResult:
        # 1. Журнал. Чужая строка → 404 без исходящего вызова.
        own = await self._journal_result(user_id, payment_id, payment_id)
        if own is not None:
            trace.product_id = own.product_id
            return own
        async with self._sessionmaker() as session:
            link = await session.get(CloudPaymentsCheckout, payment_id)
        if link is not None and link.user_id != user_id:
            raise _payment_not_found()
        provider_payment_id = payment_id
        if link is not None and link.provider_payment_id:
            provider_payment_id = link.provider_payment_id
            own = await self._journal_result(user_id, provider_payment_id, payment_id)
            if own is not None:
                trace.product_id = own.product_id
                return own

        # 2. Провайдер — по userId пользователя запроса (его же отправил checkout).
        trace.source = "provider"
        try:
            seen = await self._client.list_payments(config, account_id=user_id)
        except cp.ProviderUnavailable as exc:
            trace.reason = exc.reason
            raise _upstream() from exc
        item = cp.find_payment(seen, provider_payment_id)
        if item is None and link is not None and link.provider_payment_id is None:
            for candidate in self._candidates(link, seen):
                candidate_id = str(candidate["payment_id"]).strip()
                if await self._bind(link, candidate_id):
                    item = candidate
                    provider_payment_id = candidate_id
                    trace.reason = "bound_by_checkout"
                    break
        if item is None:
            if link is None:
                raise _payment_not_found()
            # Ссылка наша, оплаты у провайдера ещё нет (список содержит только оплаты).
            trace.product_id = link.product_id
            expired = link.expires_at is not None and _now() > link.expires_at
            return PaymentStatusResult(
                payment_id=payment_id,
                status="expired" if expired else "pending",
                product_id=link.product_id,
            )

        trace.provider_status = str(item.get("status"))[:32]
        trace.product_id = cp.product_code(item)
        status_class = cp.classify_provider_status(item, config.paid_statuses)
        if status_class in ("failed", "expired"):
            return PaymentStatusResult(
                payment_id=payment_id,
                status="failed" if status_class == "failed" else "expired",
                product_id=trace.product_id,
            )
        if status_class == "pending":
            return PaymentStatusResult(
                payment_id=payment_id, status="pending", product_id=trace.product_id
            )

        # 3. Оплачен, но не в журнале: начислить через тот же путь, что и колбэк.
        now = _now()
        creditable = cp.select_creditable_payments(
            [item],
            paid_statuses=config.paid_statuses,
            now=now,
            freshness_hours=config.freshness_hours,
        )
        if not creditable:
            rejection = cp.creditable_rejection(
                item, now=now, freshness_hours=config.freshness_hours
            )
            trace.reason = rejection or "incomplete_payment"
            status: PaymentStatus = (
                "pending" if rejection == "paid_at_missing" else "paid_not_credited"
            )
            return PaymentStatusResult(
                payment_id=payment_id, status=status, product_id=trace.product_id
            )
        applied = await self._apply_payment(creditable[0], user_id)
        if applied not in ("credited", "duplicate"):
            trace.reason = applied
            return PaymentStatusResult(
                payment_id=payment_id, status="paid_not_credited", product_id=trace.product_id
            )
        trace.credited_now = applied == "credited"
        own = await self._journal_result(user_id, provider_payment_id, payment_id)
        if own is None:  # pragma: no cover - _apply_payment всегда журналирует начисленное
            raise _payment_not_found()
        return own

    @staticmethod
    def _candidates(
        link: CloudPaymentsCheckout, payments: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Оплаты того же продукта после создания ссылки — самые ранние первыми."""
        found: list[tuple[datetime.datetime, dict[str, Any]]] = []
        for item in payments:
            paid_at = cp.parse_instant(item.get("paid_at"))
            if paid_at is None or paid_at < link.created_at - _CLOCK_SKEW:
                continue
            code = cp.product_code(item)
            if code is None or code.lower() != link.product_id.lower():
                continue
            pid = item.get("payment_id")
            if not pid or len(str(pid).strip()) > cp.PAYMENT_ID_MAX_LENGTH:
                continue
            found.append((paid_at, item))
        return [item for _, item in sorted(found, key=lambda pair: pair[0])]

    async def _bind(self, link: CloudPaymentsCheckout, provider_payment_id: str) -> bool:
        """Привязать оплату к ссылке; `False` — она уже привязана к другой ссылке."""
        async with self._sessionmaker() as session, session.begin():
            taken = await session.scalar(
                select(CloudPaymentsCheckout.payment_id).where(
                    CloudPaymentsCheckout.provider_payment_id == provider_payment_id
                )
            )
            if taken is not None:
                return taken == link.payment_id
            bound = await session.scalar(
                update(CloudPaymentsCheckout)
                .where(
                    CloudPaymentsCheckout.payment_id == link.payment_id,
                    CloudPaymentsCheckout.provider_payment_id.is_(None),
                )
                .values(provider_payment_id=provider_payment_id)
                .returning(CloudPaymentsCheckout.payment_id)
            )
            return bound is not None

    async def _journal_result(
        self, user_id: uuid.UUID, provider_payment_id: str, payment_id: str
    ) -> PaymentStatusResult | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(BillingPayment).where(
                    BillingPayment.ref_key == journal_key(provider_payment_id)
                )
            )
            if row is None:
                return None
            if row.user_id != user_id:
                raise _payment_not_found()
            credits = await session.scalar(
                select(TokenLedgerEntry.amount).where(
                    TokenLedgerEntry.idempotency_key == ledger_key(provider_payment_id)
                )
            )
        kind: PaymentKind = "subscription" if row.kind == "subscription" else "tokens"
        return PaymentStatusResult(
            payment_id=payment_id,
            status="credited",
            product_id=row.product_external_id,
            kind=kind,
            credits_granted=int(credits) if credits is not None else None,
        )

    @staticmethod
    def _log_status(
        result: str, trace: _StatusTrace, user_id: uuid.UUID, payment_id: str
    ) -> None:
        warning = result in ("paid_not_credited", "upstream_error")
        fields = {
            "result": result,
            "source": trace.source,
            "credited_now": trace.credited_now,
            "payment_id": payment_id,
            "user_id": user_id,
            "product": trace.product_id,
            "provider_status": trace.provider_status,
            "reason": trace.reason,
        }
        logger.log(
            logging.WARNING if warning else logging.INFO,
            "cloudpayments_payment_status_outcome %s",
            " ".join(f"{k}={v}" for k, v in fields.items() if v is not None),
        )

    # ------------------------------------------------------------------------------------------
    # Отмена автопродления
    # ------------------------------------------------------------------------------------------

    async def cancel(self, *, user_id: uuid.UUID) -> CancelOutcome:
        config = await self.require_checkout_config()
        try:
            result = await self._client.cancel_subscription(config, user_id=user_id)
        except cp.ProviderUnavailable as exc:
            logger.warning(
                "cloudpayments_cancel_outcome result=error reason=%s user_id=%s",
                exc.reason,
                user_id,
            )
            raise _upstream() from exc
        now = _now()
        async with self._sessionmaker() as session, session.begin():
            if result.found:
                # Только подписка этого канала: App Store/RuStore-подписка живёт своими
                # событиями, что бы ни ответил агрегатор. Доступ — до конца периода.
                await session.execute(
                    update(SubscriptionState)
                    .where(
                        SubscriptionState.user_id == user_id,
                        SubscriptionState.provider == BillingProvider.cloudpayments,
                        SubscriptionState.status == SubscriptionStatus.active,
                    )
                    .values(status=SubscriptionStatus.canceled, canceled_at=now)
                )
            state = await session.get(SubscriptionState, user_id)
            will_renew = bool(
                state is not None
                and state.status == SubscriptionStatus.active
                and state.expires_at is not None
                and state.expires_at > now
            )
        logger.info(
            "cloudpayments_cancel_outcome result=%s user_id=%s already_canceled=%s",
            "canceled" if result.found else "no_active_subscription",
            user_id,
            result.already_canceled,
        )
        return CancelOutcome(
            canceled=result.found,
            status=result.status,
            canceled_at=result.canceled_at,
            already_canceled=result.already_canceled,
            will_renew=will_renew,
        )
