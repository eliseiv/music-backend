"""CRM: сайт сервиса (admin API v1.12)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "crm_site",
        sa.Column("id", sa.SmallInteger(), nullable=False),
        sa.Column("app_name", sa.Text(), nullable=False),
        sa.Column("support_email", sa.Text(), nullable=False),
        sa.Column("default_language", sa.Text(), nullable=False),
        sa.Column("languages", postgresql.JSONB(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_crm_site"),
        sa.CheckConstraint("id = 1", name="ck_crm_site_singleton"),
    )
    op.create_table(
        "crm_site_pages",
        sa.Column("page", sa.Text(), nullable=False),
        sa.Column("lang", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("page", "lang", name="pk_crm_site_pages"),
        sa.CheckConstraint(
            "page IN ('home', 'privacy', 'terms', 'support')",
            name="ck_crm_site_pages_page",
        ),
    )


def downgrade() -> None:
    # С потерей данных: опубликованный сайт удаляется, публичные страницы отдают 404.
    op.drop_table("crm_site_pages")
    op.drop_table("crm_site")
