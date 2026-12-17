"""CloudPayments (агрегатор BroadApps): провайдер подписки, сумма платежа в валюте, ссылки checkout

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-17

- `billing_provider` += 'cloudpayments' (ADD VALUE в autocommit_block: PostgreSQL не даёт
  использовать новое значение в транзакции, где оно добавлено);
- `billing_payments.amount` / `currency` — сумма в валюте платежа (рубли CloudPayments);
- `cloudpayments_checkouts` — ссылки на оплату для статуса платежа.

Downgrade убирает значение из enum пересозданием типа: подписки провайдера 'cloudpayments'
остаются, но без провайдера (NULL).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE billing_provider ADD VALUE IF NOT EXISTS 'cloudpayments'")

    op.add_column("billing_payments", sa.Column("amount", sa.Numeric(12, 2), nullable=True))
    op.add_column("billing_payments", sa.Column("currency", sa.String(length=3), nullable=True))

    op.create_table(
        "cloudpayments_checkouts",
        sa.Column("payment_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.String(length=160), nullable=False),
        sa.Column("provider_payment_id", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["music_users.id"],
            name="fk_cloudpayments_checkouts_user_id_music_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("payment_id", name="pk_cloudpayments_checkouts"),
    )
    op.create_index(
        "uq_cloudpayments_checkouts_provider_payment_id",
        "cloudpayments_checkouts",
        ["provider_payment_id"],
        unique=True,
    )
    op.create_index(
        "ix_cloudpayments_checkouts_user_id", "cloudpayments_checkouts", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_cloudpayments_checkouts_user_id", table_name="cloudpayments_checkouts")
    op.drop_index(
        "uq_cloudpayments_checkouts_provider_payment_id", table_name="cloudpayments_checkouts"
    )
    op.drop_table("cloudpayments_checkouts")
    op.drop_column("billing_payments", "currency")
    op.drop_column("billing_payments", "amount")

    op.execute(
        "UPDATE subscription_state SET provider = NULL WHERE provider = 'cloudpayments'"
    )
    op.execute("ALTER TYPE billing_provider RENAME TO billing_provider_old")
    op.execute("CREATE TYPE billing_provider AS ENUM ('adapty', 'rustore')")
    op.execute(
        "ALTER TABLE subscription_state ALTER COLUMN provider TYPE billing_provider "
        "USING provider::text::billing_provider"
    )
    op.execute("DROP TYPE billing_provider_old")
