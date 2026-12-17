"""RU-оплата картой через агрегатор BroadApps (CloudPayments) — `/v1/billing/cloudpayments`.

| endpoint | кто вызывает | якорь доверия |
|---|---|---|
| `POST /webhook` | кто угодно — ПУБЛИЧНЫЙ | наш собственный verify-запрос к агрегатору |
| `POST /checkout` | клиент | API-ключ + `X-User-Id` |
| `GET /payments/{paymentId}` | клиент | API-ключ + `X-User-Id` |
| `POST /cancel` | клиент | API-ключ + `X-User-Id` |

Каждый endpoint читает ДЕЙСТВУЮЩУЮ конфигурацию (CRM-оверлей → env): без app id + токена
клиентские ручки отвечают 503, без токена вебхук отвечает 500 (агрегатор ретраит).
Тело вебхука читается СЫРЫМ: Pydantic-модель дала бы 400 на кривой колбэк и вечный ретрай.
"""
from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request

from app.analytics.relay import client_ip
from app.api.errors import APIError, RateLimited
from app.api.v1.music._common import MUSIC_ERROR_RESPONSES
from app.deps import get_music_user
from app.music.models import MusicUser
from app.music.providers.billing.cloudpayments import PAYMENT_ID_MAX_LENGTH
from app.music.schemas.billing import (
    CloudPaymentsCancelResponse,
    CloudPaymentsCheckoutRequest,
    CloudPaymentsCheckoutResponse,
    CloudPaymentsPaymentStatusResponse,
    CloudPaymentsWebhookResponse,
)
from app.music.services.cloudpayments_service import CloudPaymentsService

router = APIRouter(prefix="/billing/cloudpayments", tags=["Оплата картой (CloudPayments)"])

_WINDOW_SECONDS = 60.0
_CLIENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    k: v for k, v in MUSIC_ERROR_RESPONSES.items() if k in {400, 401, 404, 422, 502}
}
_CLIENT_RESPONSES[503] = {
    "model": MUSIC_ERROR_RESPONSES[400]["model"],
    "description": "Оплата не настроена (`cloudpayments_checkout_not_configured`)",
}


class _PerIpWindow:
    """Лимит вызовов с IP за фиксированное окно 60 с, в памяти процесса."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._started = time.monotonic()
        self._counts: dict[str, int] = {}

    def allow(self, ip: str | None) -> bool:
        now = time.monotonic()
        if now - self._started >= _WINDOW_SECONDS:
            self._started = now
            self._counts.clear()
        key = ip or "unknown"
        self._counts[key] = self._counts.get(key, 0) + 1
        return self._counts[key] <= self._limit


def get_cloudpayments_service(request: Request) -> CloudPaymentsService:
    service = getattr(request.app.state, "cloudpayments_service", None)
    if not isinstance(service, CloudPaymentsService):
        raise RuntimeError("CloudPayments service is not configured")
    return service


def _webhook_limiter(request: Request) -> _PerIpWindow:
    limiter = getattr(request.app.state, "cloudpayments_webhook_limiter", None)
    if limiter is None:
        limiter = _PerIpWindow(
            request.app.state.settings.CLOUDPAYMENTS_WEBHOOK_RATE_LIMIT_PER_IP
        )
        request.app.state.cloudpayments_webhook_limiter = limiter
    return limiter


Service = Annotated[CloudPaymentsService, Depends(get_cloudpayments_service)]
User = Annotated[MusicUser, Depends(get_music_user)]


@router.post(
    "/webhook",
    response_model=CloudPaymentsWebhookResponse,
    summary="Колбэк платёжного агрегатора (RU)",
    description=(
        "Публичный колбэк агрегатора BroadApps (CloudPayments) — адрес для поля «Callback URL» "
        "приложения BroadApps. Это **триггер**: токены начисляются только после того, как "
        "сервер сам подтвердит платёж запросом к агрегатору своим ключом, поэтому поддельный "
        "колбэк безвреден.\n\n"
        'Ответ на любое обработанное событие — `200 {"code": 0}`. `429` — частые вызовы с одного '
        "IP; `500` — оплата не настроена, подтверждение недоступно или сбой БД (агрегатор пришлёт "
        "колбэк повторно, платёж не потеряется)."
    ),
)
async def cloudpayments_webhook(request: Request, service: Service) -> CloudPaymentsWebhookResponse:
    # Endpoint публичный: без per-IP лимита поддельные колбэки стали бы штормом НАШИХ
    # исходящих verify-запросов.
    if not _webhook_limiter(request).allow(client_ip(request)):
        raise RateLimited()
    await service.handle_webhook(await request.body())
    return CloudPaymentsWebhookResponse(code=0)


@router.post(
    "/checkout",
    response_model=CloudPaymentsCheckoutResponse,
    response_model_by_alias=True,
    summary="Создать ссылку на оплату (RU)",
    description=(
        "Создаёт ссылку на оплату продукта. Идентификатор пользователя уходит агрегатору с "
        "сервера, поэтому колбэк об оплате гарантированно находит пользователя.\n\n"
        "`422 unknown_product` — продукт не продаётся; `502 upstream_error` — агрегатор "
        "недоступен; `503 cloudpayments_checkout_not_configured` — оплата не настроена."
    ),
    responses=_CLIENT_RESPONSES,
)
async def cloudpayments_checkout(
    body: CloudPaymentsCheckoutRequest, user: User, service: Service
) -> CloudPaymentsCheckoutResponse:
    result = await service.checkout(
        user_id=user.id,
        product_id=body.product_id.strip(),
        customer_email=body.customer_email.strip(),
    )
    return CloudPaymentsCheckoutResponse(
        payment_id=result.payment_id,
        payment_url=result.payment_url,
        status=result.status,
        expires_at=result.expires_at,
    )


@router.get(
    "/payments/{paymentId}",
    response_model=CloudPaymentsPaymentStatusResponse,
    response_model_by_alias=True,
    summary="Статус оплаты (RU)",
    description=(
        "Статус платежа по `paymentId` из ответа checkout; виден только платёж этого "
        "пользователя. Опрашивайте после закрытия страницы оплаты, пока `status` = `pending`. "
        "Оплаченный, но ещё не начисленный платёж начисляется этим же вызовом; повторы "
        "безопасны.\n\n`404 payment_not_found`; `502 upstream_error`; `503` — оплата не настроена."
    ),
    responses=_CLIENT_RESPONSES,
)
async def cloudpayments_payment_status(
    user: User,
    service: Service,
    payment_id: Annotated[
        str, Path(alias="paymentId", description="`paymentId` из ответа checkout.")
    ],
) -> CloudPaymentsPaymentStatusResponse:
    value = payment_id.strip()
    if not value or len(value) > PAYMENT_ID_MAX_LENGTH:
        raise APIError("Invalid paymentId", code="INVALID_INPUT", http_status=400)
    result = await service.check_payment(user_id=user.id, payment_id=value)
    return CloudPaymentsPaymentStatusResponse(
        payment_id=result.payment_id,
        status=result.status,
        product_id=result.product_id,
        kind=result.kind,
        credits_granted=result.credits_granted,
    )


@router.post(
    "/cancel",
    response_model=CloudPaymentsCancelResponse,
    response_model_by_alias=True,
    summary="Отменить автопродление подписки (RU)",
    description=(
        "Выключает автопродление активной RU-подписки у агрегатора; доступ сохраняется до конца "
        "оплаченного периода. Подписки App Store / RuStore не затрагивает. Нет активной "
        "подписки у агрегатора — `canceled=false`.\n\n`502 upstream_error`; `503` — оплата не "
        "настроена."
    ),
    responses=_CLIENT_RESPONSES,
)
async def cloudpayments_cancel(user: User, service: Service) -> CloudPaymentsCancelResponse:
    result = await service.cancel(user_id=user.id)
    return CloudPaymentsCancelResponse(
        canceled=result.canceled,
        status=result.status,
        canceled_at=result.canceled_at,
        already_canceled=result.already_canceled,
        will_renew=result.will_renew,
    )
