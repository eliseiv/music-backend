"""Ссылки на оплату CloudPayments (агрегатор BroadApps), созданные checkout.

Нужны статусу платежа: `paymentId` ссылки может не совпадать с `payment_id` оплаты в списке
агрегатора, а до оплаты список её вовсе не содержит. Строка привязывает ссылку к пользователю
и продукту, а `provider_payment_id` — к оплате, когда та нашлась.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class CloudPaymentsCheckout(Base):
    __tablename__ = "cloudpayments_checkouts"
    __table_args__ = (
        Index(
            "uq_cloudpayments_checkouts_provider_payment_id",
            "provider_payment_id",
            unique=True,
        ),
        Index("ix_cloudpayments_checkouts_user_id", "user_id"),
    )

    payment_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("music_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    product_id: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
