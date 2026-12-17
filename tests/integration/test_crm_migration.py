"""Миграции: 0006 — история как «не измерено», 0007 — сайт, 0008 — CloudPayments; downgrade."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import PROJECT_ROOT


def _alembic(url: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


CRM_TABLES = (
    "'provider_calls', 'billing_payments', 'crm_settings', 'crm_changes', "
    "'instance_credentials', 'crm_site', 'crm_site_pages'"
)


async def test_migration_backfills_history_as_unmeasured(settings, engine):
    name = f"mig_{uuid.uuid4().hex[:12]}"
    async with engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(settings.DATABASE_URL).set(database=name)
    url_str = url.render_as_string(hide_password=False)
    db = create_async_engine(url)
    try:
        _alembic(url_str, "upgrade", "0005")
        async with db.begin() as conn:
            user = await conn.scalar(
                text("INSERT INTO music_users (external_id) VALUES ('old') RETURNING id")
            )
            wallet = await conn.scalar(
                text("INSERT INTO token_wallets (user_id) VALUES (:u) RETURNING id"),
                {"u": user},
            )
            rule = await conn.scalar(text("SELECT id FROM pricing_rules LIMIT 1"))
            await conn.execute(
                text(
                    "INSERT INTO jobs (user_id, status, provider_model, "
                    "provider_request_id, pricing_rule_id, input_payload) VALUES "
                    "(:u, 'succeeded', 'fal-ai/minimax-music', 'old-req', :r, '{}'), "
                    "(:u, 'failed', 'fal-ai/stable-audio', NULL, :r, '{}')"
                ),
                {"u": user, "r": rule},
            )
            await conn.execute(
                text(
                    "INSERT INTO token_ledger (user_id, wallet_id, kind, amount, "
                    "balance_after_available, balance_after_reserved, ref_type, ref_id, "
                    "idempotency_key, meta) VALUES "
                    "(:u, :w, 'credit_purchase', 100, 100, 0, 'purchase', 'e1', 'k1', "
                    "'{\"product\": \"100_tokens_9.99\"}'), "
                    "(:u, :w, 'credit_subscription_grant', 100, 200, 0, "
                    "'subscription_period', 'p1', 'k2', '{\"product\": \"week\"}'), "
                    "(:u, :w, 'debit_reserve', -1, 199, 1, 'job', 'j1', 'k3', NULL)"
                ),
                {"u": user, "w": wallet},
            )

        _alembic(url_str, "upgrade", "head")
        async with db.connect() as conn:
            calls = (
                await conn.execute(
                    text(
                        "SELECT endpoint, stage, status, request_id, cost_usd, "
                        "settled_at IS NOT NULL FROM provider_calls ORDER BY endpoint"
                    )
                )
            ).all()
            payments = (
                await conn.execute(
                    text(
                        "SELECT kind, product_external_id, amount_usd "
                        "FROM billing_payments ORDER BY kind"
                    )
                )
            ).all()
            products = await conn.scalar(
                text("SELECT count(*) FROM token_products WHERE archived OR name IS NOT NULL")
            )
        assert calls == [
            ("fal-ai/minimax-music", "legacy", "succeeded", "old-req", None, True),
            ("fal-ai/stable-audio", "legacy", "failed", None, None, True),
        ]
        assert payments == [
            ("one_time", "100_tokens_9.99", None),
            ("subscription", "week", None),
        ]
        assert products == 0

        _alembic(url_str, "downgrade", "0005")
        async with db.connect() as conn:
            left = await conn.scalar(
                text(
                    f"SELECT count(*) FROM information_schema.tables WHERE table_name IN "
                    f"({CRM_TABLES})"
                )
            )
            assert left == 0 and await conn.scalar(text("SELECT count(*) FROM jobs")) == 2
        _alembic(url_str, "upgrade", "head")
    finally:
        await db.dispose()
        async with engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


def _head_from_versions() -> str:
    """The newest revision by the numbered file names in migrations/versions."""
    names = sorted((PROJECT_ROOT / "migrations" / "versions").glob("[0-9][0-9][0-9][0-9]_*.py"))
    source = names[-1].read_text(encoding="utf-8")
    match = re.search(r'^revision = "([^"]+)"', source, re.MULTILINE)
    assert match is not None
    return match.group(1)


async def test_migration_0007_site_up_and_down(settings, engine):
    name = f"mig_{uuid.uuid4().hex[:12]}"
    async with engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(settings.DATABASE_URL).set(database=name)
    url_str = url.render_as_string(hide_password=False)
    db = create_async_engine(url)
    site_tables = (
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_name IN ('crm_site', 'crm_site_pages')"
    )
    try:
        heads = _alembic(url_str, "heads").split()
        assert heads == [_head_from_versions(), "(head)"]

        _alembic(url_str, "upgrade", "0007")
        async with db.begin() as conn:
            assert await conn.scalar(text(site_tables)) == 2
            await conn.execute(
                text(
                    "INSERT INTO crm_site (id, app_name, support_email, default_language, "
                    "languages, revision) VALUES (1, 'A', 'a@example.com', 'en', '[]', 'r')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO crm_site_pages (page, lang, title, content, sha256) "
                    "VALUES ('home', 'en', 'T', '{}', 's')"
                )
            )
        # The singleton and the page set are enforced by the schema.
        for statement in (
            "INSERT INTO crm_site (id, app_name, support_email, default_language, languages, "
            "revision) VALUES (2, 'B', 'b@example.com', 'en', '[]', 'r')",
            "INSERT INTO crm_site_pages (page, lang, title, content, sha256) "
            "VALUES ('blog', 'en', 'T', '{}', 's')",
        ):
            async with db.connect() as conn:
                with pytest.raises(IntegrityError, match="check constraint"):
                    await conn.execute(text(statement))

        _alembic(url_str, "downgrade", "0006")
        async with db.connect() as conn:
            assert await conn.scalar(text(site_tables)) == 0
            assert await conn.scalar(text("SELECT to_regclass('crm_changes') IS NOT NULL"))
            assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "0006"
        _alembic(url_str, "upgrade", "head")
        async with db.connect() as conn:
            assert await conn.scalar(text(site_tables)) == 2
            assert await conn.scalar(text("SELECT count(*) FROM crm_site")) == 0
    finally:
        await db.dispose()
        async with engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


async def test_migration_0008_cloudpayments_up_down_up(settings, engine):
    name = f"mig_{uuid.uuid4().hex[:12]}"
    async with engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(settings.DATABASE_URL).set(database=name)
    url_str = url.render_as_string(hide_password=False)
    db = create_async_engine(url)
    try:
        _alembic(url_str, "upgrade", "0008")
        async with db.begin() as conn:
            user = await conn.scalar(
                text("INSERT INTO music_users (external_id) VALUES ('cp') RETURNING id")
            )
            await conn.execute(
                text(
                    "INSERT INTO subscription_state (user_id, status, provider) "
                    "VALUES (:u, 'active', 'cloudpayments')"
                ),
                {"u": user},
            )
            await conn.execute(
                text(
                    "INSERT INTO billing_payments (user_id, provider, kind, ref_key, amount, "
                    "currency, occurred_at) VALUES (:u, 'cloudpayments', 'one_time', "
                    "'cloudpayments:p1', 799.00, 'RUB', now())"
                ),
                {"u": user},
            )
            await conn.execute(
                text(
                    "INSERT INTO cloudpayments_checkouts (payment_id, user_id, product_id) "
                    "VALUES ('link-1', :u, 'week')"
                ),
                {"u": user},
            )

        _alembic(url_str, "downgrade", "0007")
        async with db.connect() as conn:
            assert await conn.scalar(text("SELECT provider FROM subscription_state")) is None
            labels = (
                await conn.execute(
                    text(
                        "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                        "WHERE t.typname = 'billing_provider' ORDER BY e.enumsortorder"
                    )
                )
            ).scalars().all()
            assert labels == ["adapty", "rustore"]
            assert await conn.scalar(text("SELECT count(*) FROM billing_payments")) == 1
            assert await conn.scalar(
                text("SELECT to_regclass('cloudpayments_checkouts') IS NULL")
            )

        _alembic(url_str, "upgrade", "head")
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE subscription_state SET provider = 'cloudpayments'")
            )
            assert await conn.scalar(text("SELECT count(*) FROM cloudpayments_checkouts")) == 0
    finally:
        await db.dispose()
        async with engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
