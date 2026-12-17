from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Set test env BEFORE importing app modules
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://music:music@localhost:5433/music_test",
)
os.environ.setdefault("API_KEY", "testkey")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("FAL_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("FAL_USE_STUB", "false")
os.environ.setdefault("ADAPTY_WEBHOOK_SECRET", "test-adapty-secret")
os.environ.setdefault("RF_BILLING_WEBHOOK_SECRET", "test-rf-secret")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key")
# base64 от 32 нулевых байт — только для тестов шифрования креденшлов.
os.environ.setdefault(
    "KMS_LOCAL_MASTER_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)
os.environ.setdefault("PROVIDER_COST_SETTLE_INTERVAL_SECONDS", "0")
# disable HEAD-checks by default in tests (avoid network calls)
os.environ.setdefault("MUSIC_URL_CHECK_ENABLED", "false")

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def settings():
    from app.config import get_settings

    get_settings.cache_clear()
    return get_settings()


@pytest_asyncio.fixture(scope="session")
async def engine(settings) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(
        settings.DATABASE_URL, echo=False, pool_pre_ping=True
    )
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _migrate(engine: AsyncEngine):
    from app.models import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    sm = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with sm() as session:
        yield session


@pytest_asyncio.fixture
async def _truncate_music(engine: AsyncEngine):
    """Очистка music-таблиц между тестами. Yields ничего; truncate в teardown.

    Используем CASCADE и включаем все таблицы, чтобы порядок teardown'а
    fixture'ов (seed_pricing, seed_beats, ...) не вызывал FK-конфликтов.
    """
    yield
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "TRUNCATE TABLE cloudpayments_checkouts, provider_calls, billing_payments, "
            "crm_settings, crm_changes, instance_credentials, crm_site, crm_site_pages, "
            "job_stage_log, tracks, jobs, token_ledger, "
            "token_wallets, subscription_state, processed_webhooks, "
            "samples, beats, token_products, pricing_rules, "
            "music_users RESTART IDENTITY CASCADE"
        )


@pytest.fixture
def fake_fal():
    from tests.fakes.fake_fal import FakeFal

    return FakeFal()


@pytest_asyncio.fixture
async def app_client(
    settings, engine, fake_fal, _truncate_music
) -> AsyncIterator[AsyncClient]:
    from app.main import create_app

    sm = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    def fal_factory(_settings):
        return fake_fal

    app = create_app(
        settings,
        fal_factory=fal_factory,
        sessionmaker=sm,
        engine=engine,
    )

    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Authorization": "Bearer testkey"},
        ) as client:
            yield client


@pytest.fixture
def auth_headers():
    def _make(user_id: str = "test-user-1") -> dict[str, str]:
        return {
            "Authorization": "Bearer testkey",
            "X-User-Id": user_id,
        }

    return _make


ADMIN_HEADERS = {"X-Admin-Key": "test-admin-key", "X-Admin-Actor": "crm:test"}
ADMIN_PREFIX = "/v1/admin"


@pytest.fixture
def mock_fal():
    from tests.fakes.mock_fal import MockFal

    return MockFal()


@pytest_asyncio.fixture
async def real_fal(settings, engine, mock_fal, _truncate_music):
    """Приложение с настоящим `FalAiProvider` поверх HTTP-двойника fal."""
    from app.main import create_app
    from app.music.providers.fal.client import FalAiProvider

    sm = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    provider = FalAiProvider(
        api_key="env-fal-key",
        base_url=settings.FAL_BASE_URL,
        music_model=settings.FAL_MUSIC_MODEL,
        refine_model=settings.FAL_REFINE_MODEL,
        speech_model=settings.FAL_SPEECH_MODEL,
        llm_model=settings.FAL_LLM_MODEL,
        webhook_secret=settings.FAL_WEBHOOK_SECRET.get_secret_value(),
        transport=mock_fal.transport,
    )
    app = create_app(
        settings.model_copy(
            update={
                "MUSIC_POLL_ENABLED": False,
                "FAL_API_KEY": SecretStr("env-fal-key"),
            }
        ),
        fal_factory=lambda _settings: provider,
        sessionmaker=sm,
        engine=engine,
    )
    async with LifespanManager(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer testkey"},
        ) as client:
            yield client, provider, sm
