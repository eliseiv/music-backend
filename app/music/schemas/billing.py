"""Формы `/v1/billing/cloudpayments/*` — как в Chat Bot (camelCase)."""
from __future__ import annotations

from pydantic import Field

from app.schemas.common import CamelModel


class CloudPaymentsCheckoutRequest(CamelModel):
    """Тело создания ссылки на оплату. Пользователь берётся из `X-User-Id`, не из тела."""

    product_id: str = Field(
        min_length=1,
        max_length=160,
        description=(
            "Код продукта BroadApps (= store product id из `token_products`, подписка или "
            "пак токенов). Неизвестный — `422 unknown_product`."
        ),
        examples=["week_6.99_nottrial"],
    )
    # str, а не EmailStr — как в Chat Bot: требования к адресу предъявляет платёжная форма
    # агрегатора, строгая проверка ломала реальные покупки. Не логируется и не хранится.
    customer_email: str = Field(
        default="",
        max_length=320,
        description="Email покупателя для платёжной формы и чека. Необязателен.",
        examples=["user@example.com"],
    )


class CloudPaymentsCheckoutResponse(CamelModel):
    payment_id: str = Field(description="Идентификатор платежа — для опроса статуса.")
    payment_url: str = Field(description="Ссылка на оплату — открыть в браузере / веб-вью.")
    status: str = Field(description="Статус на момент создания ссылки.", examples=["pending"])
    expires_at: str | None = Field(default=None, description="Срок действия ссылки или `null`.")


class CloudPaymentsPaymentStatusResponse(CamelModel):
    payment_id: str
    status: str = Field(
        description="`pending` | `credited` | `paid_not_credited` | `failed` | `expired`."
    )
    product_id: str | None = None
    kind: str | None = Field(default=None, description="`tokens` | `subscription` | `null`.")
    credits_granted: int | None = Field(default=None, description="Начислено токенов.")


class CloudPaymentsCancelResponse(CamelModel):
    canceled: bool = Field(description="`false` — у агрегатора нет активной подписки.")
    status: str | None = None
    canceled_at: str | None = None
    already_canceled: bool | None = None
    will_renew: bool = Field(description="Продлится ли подписка автоматически после отмены.")


class CloudPaymentsWebhookResponse(CamelModel):
    code: int = Field(default=0, description="`0` — колбэк принят (обработан или пропущен).")
