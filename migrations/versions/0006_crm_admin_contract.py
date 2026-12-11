"""CRM Admin API: настройки, креденшлы, платежи, себестоимость вызовов fal

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11

Исторические данные переносятся как «не измерено», а не как ноль:
* покупки до появления `billing_payments` восстанавливаются из `token_ledger`
  без суммы (`amount_usd IS NULL`);
* на каждый прежний job пишется строка `provider_calls` со стадией `legacy` и
  `cost_usd IS NULL` — сколько и каких вызовов fal он сделал, уже не узнать.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "token_products", sa.Column("name", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "token_products",
        sa.Column(
            "archived", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )

    op.create_table(
        "crm_settings",
        sa.Column("setting_id", sa.String(length=64), nullable=False),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("setting_id", name="pk_crm_settings"),
    )
    op.create_table(
        "crm_changes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("resource", sa.String(length=32), nullable=False),
        sa.Column("item_id", sa.String(length=255), nullable=False),
        sa.Column("actor", sa.String(length=255), nullable=True),
        sa.Column("previous", postgresql.JSONB(), nullable=True),
        sa.Column("value", postgresql.JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_crm_changes"),
    )
    op.create_index(
        "ix_crm_changes_resource_item",
        "crm_changes",
        ["resource", "item_id", "created_at"],
    )
    op.create_table(
        "instance_credentials",
        sa.Column("credential_id", sa.String(length=64), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("credential_id", name="pk_instance_credentials"),
    )

    op.create_table(
        "billing_payments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("product_external_id", sa.String(length=160), nullable=True),
        sa.Column("ref_key", sa.String(length=255), nullable=False),
        sa.Column("amount_usd", sa.Numeric(12, 4), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_billing_payments"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["music_users.id"],
            name="fk_billing_payments_user_id_music_users",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("ref_key", name="uq_billing_payments_ref_key"),
    )
    op.create_index(
        "ix_billing_payments_user_id_occurred_at",
        "billing_payments",
        ["user_id", "occurred_at"],
    )
    op.create_index(
        "ix_billing_payments_occurred_at", "billing_payments", ["occurred_at"]
    )

    op.create_table(
        "provider_calls",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("endpoint", sa.String(length=128), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("request_id", sa.String(length=160), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("quantity", sa.Numeric(18, 6), nullable=True),
        sa.Column("unit", sa.String(length=32), nullable=True),
        sa.Column("tokens", sa.BigInteger(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(14, 8), nullable=True),
        sa.Column("cost_source", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "settle_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("next_settle_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_provider_calls"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name="fk_provider_calls_job_id_jobs",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["music_users.id"],
            name="fk_provider_calls_user_id_music_users",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_provider_calls_created_at", "provider_calls", ["created_at"])
    op.create_index("ix_provider_calls_job_id", "provider_calls", ["job_id"])
    op.create_index("ix_provider_calls_user_id", "provider_calls", ["user_id"])
    op.create_index(
        "ix_provider_calls_request_id",
        "provider_calls",
        ["request_id"],
        postgresql_where=sa.text("request_id IS NOT NULL"),
    )
    op.create_index(
        "ix_provider_calls_unsettled",
        "provider_calls",
        ["next_settle_at"],
        postgresql_where=sa.text("settled_at IS NULL"),
    )

    op.execute(
        """
        INSERT INTO billing_payments (
            user_id, provider, kind, product_external_id, ref_key, amount_usd,
            occurred_at
        )
        SELECT l.user_id,
               'unknown',
               CASE WHEN l.kind = 'credit_purchase' THEN 'one_time'
                    ELSE 'subscription' END,
               l.meta->>'product',
               'ledger:' || l.id::text,
               NULL,
               l.created_at
        FROM token_ledger l
        WHERE l.kind IN ('credit_purchase', 'credit_subscription_grant')
          AND l.ref_type IN ('purchase', 'subscription_period', 'subscription_event')
        """
    )
    op.execute(
        """
        INSERT INTO provider_calls (
            job_id, user_id, provider, endpoint, stage, request_id, status,
            created_at, finished_at, settled_at
        )
        SELECT j.id, j.user_id, 'fal', j.provider_model, 'legacy',
               j.provider_request_id,
               CASE j.status::text WHEN 'succeeded' THEN 'succeeded'
                                   WHEN 'failed' THEN 'failed'
                                   WHEN 'canceled' THEN 'failed'
                                   ELSE 'unknown' END,
               j.created_at, coalesce(j.finished_at, j.updated_at), now()
        FROM jobs j
        """
    )


def downgrade() -> None:
    op.drop_table("provider_calls")
    op.drop_table("billing_payments")
    op.drop_table("instance_credentials")
    op.drop_table("crm_changes")
    op.drop_table("crm_settings")
    op.drop_column("token_products", "archived")
    op.drop_column("token_products", "name")
