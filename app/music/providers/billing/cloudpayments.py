"""BroadApps-агрегатор (CloudPayments): разбор колбэка, сверка платежей и HTTP-клиент.

Перенос из Chat Bot (`billing_cloudpayments/{parser,verify,checkout}.py`).

Бэкенд никогда не ходит в CloudPayments напрямую и не проверяет HMAC: всё идёт через агрегатор
BroadApps (`CLOUDPAYMENTS_API_BASE`). Колбэк агрегатор шлёт БЕЗ подписи и авторизации, поэтому он
только ТРИГГЕР: «деньги пришли» подтверждает исключительно наш собственный запрос
`GET /users/{id}/payments` с нашим ключом. Поддельный колбэк безвреден — сверка ничего не
подтвердит, токены не начислятся.

Модуль чистый от БД: разбор и сверка — чистые функции, клиент — тонкая обёртка над httpx, которая
никогда не логирует bearer, email покупателя и тело ответа агрегатора.
"""

from __future__ import annotations

import datetime
import decimal
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

# `billing_payments.provider` строк журнала оплат этого канала.
PROVIDER = "cloudpayments"
KIND_TOKENS = "tokens"
KIND_SUBSCRIPTION = "subscription"
PAYMENT_TYPE_ONE_TIME = "one_time"
PAYMENT_TYPE_SUBSCRIPTION = "subscription"

_INTERVAL_KEYWORDS = ("week", "month", "year", "day")
_INTERVAL_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
DEFAULT_SUBSCRIPTION_DAYS = 30

FAILED_PROVIDER_STATUSES = frozenset({"canceled", "cancelled", "failed"})
ProviderStatusClass = Literal["paid", "failed", "expired", "pending"]
CreditableRejection = Literal["paid_at_missing", "outside_window", "incomplete_payment"]

PAYMENT_ID_MAX_LENGTH = 128
_TIMEOUT_SECONDS = 15.0
_AMOUNT_LIMIT = decimal.Decimal("9999999999.99")
_CENTS = decimal.Decimal("0.01")


# --------------------------------------------------------------------------------------------
# Колбэк: только поля-триггеры. Карточные данные (CardFirstSix/LastFour/...) не читаются вовсе.
# --------------------------------------------------------------------------------------------


def _first_str(*candidates: Any) -> str | None:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return str(candidate)
    return None


def parse_data(body: dict[str, Any]) -> dict[str, Any]:
    """`Data` в реальном payload — JSON-СТРОКА (иногда объект). Никогда не бросает."""
    raw = body.get("Data")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def is_completed_payment(body: dict[str, Any]) -> bool:
    """Триггер — только `Status=Completed` + `OperationType=Payment`."""
    status = str(body.get("Status") or "").strip().lower()
    operation = str(body.get("OperationType") or "").strip().lower()
    return status == "completed" and operation == "payment"


def parse_transaction_id(body: dict[str, Any]) -> str | None:
    """Только контекст лога: колбэку не доверяем, его id не ключует деньги."""
    return _first_str(body.get("TransactionId"))


def parse_account_ref(body: dict[str, Any]) -> str | None:
    """`AccountId` → fallback `Data.user_id`. Только для поиска пользователя в БД, не для URL."""
    raw = _first_str(body.get("AccountId"), parse_data(body).get("user_id"))
    if raw is None or len(raw) > 128:
        return None
    return raw


def as_uuid(raw: str) -> uuid.UUID | None:
    """Канонический UUID или None: в путь verify попадает только он (анти-SSRF)."""
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


# --------------------------------------------------------------------------------------------
# Сверка (чистые функции над ответом GET /users/{id}/payments)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditablePayment:
    """Платёж, ПОДТВЕРЖДЁННЫЙ агрегатором. `payment_id` (из verify!) ключует оба слоя дедупа."""

    payment_id: str
    product_code: str
    payment_type: str
    status: str
    paid_at: datetime.datetime
    # Информационно (CRM показывает реальные рубли) — никогда не источник токенов.
    amount: decimal.Decimal | None = None
    currency: str | None = None


def parse_instant(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def product_code(item: dict[str, Any]) -> str | None:
    product = item.get("product")
    code = product.get("code") if isinstance(product, dict) else None
    return code.strip() if isinstance(code, str) and code.strip() else None


def _product_field(item: dict[str, Any], key: str) -> Any:
    product = item.get("product")
    return product.get(key) if isinstance(product, dict) else None


def _parse_amount(raw: Any) -> decimal.Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        value = decimal.Decimal(str(raw).strip())
    except decimal.InvalidOperation:
        return None
    if not value.is_finite() or value < 0 or value > _AMOUNT_LIMIT:
        return None
    return value.quantize(_CENTS, rounding=decimal.ROUND_HALF_UP)


def _parse_currency(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    return code if len(code) == 3 and code.isalpha() else None


def payment_amount(item: dict[str, Any]) -> decimal.Decimal | None:
    """Сумма в рублях: собственное `amount` платежа, иначе `product.price_amount`."""
    own = _parse_amount(item.get("amount"))
    return own if own is not None else _parse_amount(_product_field(item, "price_amount"))


def payment_currency(item: dict[str, Any]) -> str | None:
    """ISO-4217: `currency` платежа, иначе `product.price_currency`."""
    own = _parse_currency(item.get("currency"))
    return own if own is not None else _parse_currency(_product_field(item, "price_currency"))


def _payment_id(item: dict[str, Any]) -> str | None:
    raw = item.get("payment_id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    return value if len(value) <= PAYMENT_ID_MAX_LENGTH else None


def creditable_rejection(
    item: dict[str, Any], *, now: datetime.datetime, freshness_hours: int
) -> CreditableRejection | None:
    """Почему ОПЛАЧЕННЫЙ элемент не кредитуется (`None` — кредитуется)."""
    paid_at = parse_instant(item.get("paid_at"))
    if paid_at is None:
        return "paid_at_missing"
    if paid_at < now - datetime.timedelta(hours=freshness_hours):
        return "outside_window"
    if _payment_id(item) is None or product_code(item) is None:
        return "incomplete_payment"
    payment_type = _product_field(item, "payment_type")
    if not isinstance(payment_type, str) or not payment_type.strip():
        return "incomplete_payment"
    return None


def select_creditable_payments(
    data: list[dict[str, Any]],
    *,
    paid_statuses: frozenset[str],
    now: datetime.datetime,
    freshness_hours: int,
) -> list[CreditablePayment]:
    """Статус ∈ paid, `paid_at` в окне свежести, есть id платежа, код и класс продукта."""
    result: list[CreditablePayment] = []
    for item in data:
        status = str(item.get("status") or "").strip().lower()
        if status not in paid_statuses:
            continue
        if creditable_rejection(item, now=now, freshness_hours=freshness_hours) is not None:
            continue
        paid_at = parse_instant(item.get("paid_at"))
        payment_id = _payment_id(item)
        code = product_code(item)
        assert paid_at is not None and payment_id is not None and code is not None
        result.append(
            CreditablePayment(
                payment_id=payment_id,
                product_code=code,
                payment_type=str(_product_field(item, "payment_type")).strip().lower(),
                status=status,
                paid_at=paid_at,
                amount=payment_amount(item),
                currency=payment_currency(item),
            )
        )
    return result


def payment_statuses(data: list[dict[str, Any]]) -> list[str]:
    """Сырые статусы — для лога и калибровки `CLOUDPAYMENTS_PAID_STATUSES`."""
    return [str(item.get("status"))[:32] for item in data]


def find_payment(data: list[dict[str, Any]], payment_id: str) -> dict[str, Any] | None:
    for item in data:
        raw = item.get("payment_id")
        if raw is not None and str(raw).strip() == payment_id:
            return item
    return None


def classify_provider_status(
    item: dict[str, Any], paid_statuses: frozenset[str]
) -> ProviderStatusClass:
    status = str(item.get("status") or "").strip().lower()
    if status in paid_statuses:
        return "paid"
    if status in FAILED_PROVIDER_STATUSES:
        return "failed"
    if status == "expired":
        return "expired"
    return "pending"


def kind_for_payment_type(payment_type: str) -> str | None:
    if payment_type == PAYMENT_TYPE_ONE_TIME:
        return KIND_TOKENS
    if payment_type == PAYMENT_TYPE_SUBSCRIPTION:
        return KIND_SUBSCRIPTION
    return None


def infer_interval_unit(code: str) -> str | None:
    lowered = code.lower()
    return next((k for k in _INTERVAL_KEYWORDS if k in lowered), None)


def looks_like_subscription(code: str) -> bool:
    """Подписка по имени кода (`week_6.99_nottrial`, `yearly_49.99`)."""
    return infer_interval_unit(code) is not None


def interval_days(code: str) -> int:
    return _INTERVAL_DAYS.get(infer_interval_unit(code) or "", DEFAULT_SUBSCRIPTION_DAYS)


def dedup_unique(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Один платёж может прийти по двум идентификаторам — оставляем первое вхождение."""
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        key = item.get("payment_id")
        if key is not None:
            if str(key) in seen:
                continue
            seen.add(str(key))
        unique.append(item)
    return unique


# --------------------------------------------------------------------------------------------
# HTTP-клиент агрегатора
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CloudPaymentsConfig:
    """Действующие значения на ОДИН запрос. Пустые `app_id` / `api_token` — канал выключен."""

    api_base: str
    app_id: str
    api_token: str
    paid_statuses: frozenset[str]
    freshness_hours: int

    def checkout_configured(self) -> bool:
        return bool(self.app_id and self.api_token)

    def verify_configured(self) -> bool:
        return bool(self.api_token)

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_token}", "Accept": "application/json"}


class ProviderUnavailable(Exception):
    """Агрегатор недоступен / ответил не-2xx / мусором. `reason` — без тела и токена."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PaymentLink:
    payment_id: str
    payment_url: str
    status: str
    expires_at: str | None


@dataclass(frozen=True)
class CancelResult:
    found: bool
    status: str | None = None
    canceled_at: str | None = None
    already_canceled: bool | None = None


class BroadAppsClient:
    """Тонкий клиент агрегатора. `transport` — для тестов (httpx.MockTransport)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, transport=self._transport)

    async def create_payment_link(
        self,
        config: CloudPaymentsConfig,
        *,
        user_id: uuid.UUID,
        product_id: str,
        customer_email: str,
    ) -> PaymentLink:
        # multipart/form-data через files= (httpx сам ставит boundary), как в Chat Bot.
        files: dict[str, tuple[None, str]] = {
            "app_id": (None, config.app_id),
            "product_id": (None, product_id),
            "user_id": (None, str(user_id)),  # из сессии, НИКОГДА из тела запроса
            "customer_email": (None, customer_email),  # PII: пересылается, не логируется
        }
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{config.api_base}/payments/link", files=files, headers=config.auth_headers()
                )
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(type(exc).__name__) from exc
        if not 200 <= response.status_code < 300:
            raise ProviderUnavailable(f"status_{response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("malformed") from exc
        if not isinstance(body, dict):
            raise ProviderUnavailable("malformed")
        payment_url = body.get("payment_url")
        if not isinstance(payment_url, str) or not payment_url:
            raise ProviderUnavailable("malformed")
        payment_id = body.get("payment_id")
        status = body.get("status")
        expires_at = body.get("expires_at")
        return PaymentLink(
            payment_id=str(payment_id).strip() if payment_id is not None else "",
            payment_url=payment_url,
            status=str(status) if status is not None else "pending",
            expires_at=expires_at if isinstance(expires_at, str) else None,
        )

    async def list_payments(
        self, config: CloudPaymentsConfig, *, account_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        """Платежи аккаунта. `404` — «платежей нет» (постоянно) → `[]`, не ретрай."""
        try:
            async with self._client() as client:
                response = await client.get(
                    f"{config.api_base}/users/{account_id}/payments",
                    headers=config.auth_headers(),
                )
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(type(exc).__name__) from exc
        if response.status_code == 404:
            return []
        if not 200 <= response.status_code < 300:
            raise ProviderUnavailable(f"status_{response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("malformed") from exc
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            raise ProviderUnavailable("malformed")
        return [item for item in data if isinstance(item, dict)]

    async def cancel_subscription(
        self, config: CloudPaymentsConfig, *, user_id: uuid.UUID
    ) -> CancelResult:
        """`GET /users/{id}/subscriptions` → первая `active` → `POST /subscriptions/{id}/cancel`."""
        headers = config.auth_headers()
        try:
            async with self._client() as client:
                listing = await client.get(
                    f"{config.api_base}/users/{user_id}/subscriptions", headers=headers
                )
                if listing.status_code == 404:
                    return CancelResult(found=False)
                if not 200 <= listing.status_code < 300:
                    raise ProviderUnavailable(f"list_status_{listing.status_code}")
                sub_id = _active_subscription_id(listing.json())
                if sub_id is None:
                    return CancelResult(found=False)
                cancel = await client.post(
                    f"{config.api_base}/subscriptions/{sub_id}/cancel", json={}, headers=headers
                )
                if not 200 <= cancel.status_code < 300:
                    raise ProviderUnavailable(f"cancel_status_{cancel.status_code}")
                body = cancel.json()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(type(exc).__name__) from exc
        except ValueError as exc:
            raise ProviderUnavailable("malformed") from exc
        data = body if isinstance(body, dict) else {}
        status = data.get("status")
        canceled_at = data.get("canceled_at")
        already = data.get("already_canceled")
        return CancelResult(
            found=True,
            status=status if isinstance(status, str) else None,
            canceled_at=canceled_at if isinstance(canceled_at, str) else None,
            already_canceled=already if isinstance(already, bool) else None,
        )


def _active_subscription_id(listing: Any) -> str | None:
    data = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(data, list):
        return None
    for item in data:
        if not isinstance(item, dict):
            continue
        sub_id = item.get("subscription_id")
        if item.get("status") == "active" and isinstance(sub_id, str) and sub_id.strip():
            # Только безопасный сегмент пути: id агрегатора — UUID/slug.
            value = sub_id.strip()
            if all(c.isalnum() or c in "-_" for c in value) and len(value) <= 128:
                return value
    return None
