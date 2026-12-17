from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class CrmSetting(Base):
    """Значение настройки, записанное из CRM поверх `.env`."""

    __tablename__ = "crm_settings"

    setting_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CrmChange(Base):
    """Журнал правок из CRM (значения секретов сюда не попадают)."""

    __tablename__ = "crm_changes"
    __table_args__ = (
        Index("ix_crm_changes_resource_item", "resource", "item_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        default=uuid.uuid4,
    )
    resource: Mapped[str] = mapped_column(String(32), nullable=False)
    item_id: Mapped[str] = mapped_column(String(255), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    previous: Mapped[Any] = mapped_column(JSONB, nullable=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class InstanceCredential(Base):
    """Креденшл, записанный из CRM: nonce + AES-256-GCM шифротекст."""

    __tablename__ = "instance_credentials"

    credential_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BillingPayment(Base):
    """Платёж из биллинг-вебхука. `amount_usd IS NULL` — сумма неизвестна."""

    __tablename__ = "billing_payments"
    __table_args__ = (
        UniqueConstraint("ref_key", name="uq_billing_payments_ref_key"),
        Index("ix_billing_payments_user_id_occurred_at", "user_id", "occurred_at"),
        Index("ix_billing_payments_occurred_at", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("music_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    # "subscription" | "one_time" | "refund"
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    product_external_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    ref_key: Mapped[str] = mapped_column(String(255), nullable=False)
    amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    # Сумма в валюте платежа, когда она не USD (CloudPayments: рубли из сверки агрегатора).
    # В выручку USD не входит; CRM показывает её в списке платежей.
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProviderCall(Base):
    """Один платный вызов fal: исход, количество и себестоимость в USD.

    `cost_usd IS NULL` — себестоимость не измерена (вызов ещё идёт, исход
    неизвестен или цены нет); ноль пишется только там, где fal документирует
    бесплатность.
    """

    __tablename__ = "provider_calls"
    __table_args__ = (
        Index("ix_provider_calls_created_at", "created_at"),
        Index("ix_provider_calls_job_id", "job_id"),
        Index("ix_provider_calls_user_id", "user_id"),
        Index(
            "ix_provider_calls_request_id",
            "request_id",
            postgresql_where=text("request_id IS NOT NULL"),
        ),
        Index(
            "ix_provider_calls_unsettled",
            "next_settle_at",
            postgresql_where=text("settled_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        default=uuid.uuid4,
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("music_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # "pending" | "succeeded" | "failed" | "unknown"
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    cost_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    settle_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_settle_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CrmSite(Base):
    """Сайт сервиса из CRM (admin API v1.12): одна строка, `id = 1`."""

    __tablename__ = "crm_site"
    __table_args__ = (CheckConstraint("id = 1", name="ck_crm_site_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    app_name: Mapped[str] = mapped_column(Text, nullable=False)
    support_email: Mapped[str] = mapped_column(Text, nullable=False)
    default_language: Mapped[str] = mapped_column(Text, nullable=False)
    # [{code, name, labels}] в порядке переключателя языков.
    languages: Mapped[Any] = mapped_column(JSONB, nullable=False)
    revision: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CrmSitePage(Base):
    """Страница сайта на одном языке; `content` — Markdown или объект главной."""

    __tablename__ = "crm_site_pages"
    __table_args__ = (
        CheckConstraint(
            "page IN ('home', 'privacy', 'terms', 'support')",
            name="ck_crm_site_pages_page",
        ),
    )

    page: Mapped[str] = mapped_column(Text, primary_key=True)
    lang: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    content: Mapped[Any] = mapped_column(JSONB, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
