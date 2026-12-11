"""Миграция 0006: история переносится как «не измерено», downgrade работает."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import PROJECT_ROOT


def _alembic(url: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-2000:]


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
                    "SELECT count(*) FROM information_schema.tables WHERE table_name IN "
                    "('provider_calls', 'billing_payments', 'crm_settings', "
                    "'crm_changes', 'instance_credentials')"
                )
            )
            assert left == 0 and await conn.scalar(text("SELECT count(*) FROM jobs")) == 2
        _alembic(url_str, "upgrade", "head")
    finally:
        await db.dispose()
        async with engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
