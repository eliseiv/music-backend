from __future__ import annotations

import json
import uuid
from functools import lru_cache
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_API_KEY_NAMESPACE = uuid.UUID("6f9ea6e8-5d3c-4d2b-9b6e-2e5b4f4a7d10")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    APP_ENV: Literal["dev", "prod", "test"] = "dev"
    LOG_LEVEL: str = "INFO"
    HTTP_HOST: str = "0.0.0.0"
    HTTP_PORT: int = 8000

    DATABASE_URL: str
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_ECHO: bool = False

    API_KEY: str | None = None
    # CRM Admin API (/v1/admin, заголовок X-Admin-Key). Пусто → все запросы 401.
    ADMIN_API_KEY: str | None = None
    # base64 от 32 случайных байт: шифрование креденшлов, записанных из CRM.
    # Пусто или некорректно → запись креденшлов отклоняется, чтение работает.
    KMS_LOCAL_MASTER_KEY: SecretStr = SecretStr("")

    RATE_LIMIT_PER_MINUTE: int = 0
    RATE_LIMIT_BURST: int = 60

    # --- Music module ---
    PUBLIC_BASE_URL: str = ""

    FAL_API_KEY: SecretStr = SecretStr("")
    FAL_BASE_URL: str = "https://queue.fal.run"
    FAL_HTTP_TIMEOUT_SECONDS: float = 30.0
    FAL_WEBHOOK_SECRET: SecretStr = SecretStr("")
    FAL_USE_STUB: bool = False  # dev-only: подменить fal на in-process stub
    FAL_MUSIC_MODEL: str = "fal-ai/minimax-music"
    FAL_REFINE_MODEL: str = "fal-ai/ace-step/audio-to-audio"
    FAL_SPEECH_MODEL: str = "fal-ai/minimax/speech-02-turbo"
    # lyrics via fal-ai/any-llm; claude-3-5-haiku currently 404 on fal
    FAL_LLM_MODEL: str = "google/gemini-2.5-flash-lite"

    # Учёт себестоимости вызовов fal. FAL_BILLING_API_KEY — ключ с правом
    # billing:usage:read (пресет BILLING/FULL); пусто → используется ключ генерации.
    FAL_PLATFORM_BASE_URL: str = "https://api.fal.ai/v1"
    FAL_BILLING_API_KEY: SecretStr = SecretStr("")
    # Пауза между проходами сверки себестоимости; 0 = выкл.
    PROVIDER_COST_SETTLE_INTERVAL_SECONDS: int = 60

    ADAPTY_WEBHOOK_SECRET: SecretStr = SecretStr("")
    RF_BILLING_WEBHOOK_SECRET: SecretStr = SecretStr("")

    # --- Пересылка клиентских событий продуктовой аналитики (CRM ADR-258 §2) ---
    # Приём сервиса продуктовой аналитики; пусто выключает пересылку.
    ANALYTICS_INGEST_URL: str = "https://oteahirwu.shop"
    # Значения из .env для креденшлов CRM `analytics.relay_token` и `analytics.relay_path`.
    ANALYTICS_RELAY_TOKEN: SecretStr = SecretStr("")
    ANALYTICS_RELAY_PATH: str = ""
    ANALYTICS_RELAY_RATE_LIMIT_PER_IP: int = Field(default=1200, ge=1)
    # Одновременных пересылок на процесс (и размер пула соединений к приёму).
    ANALYTICS_RELAY_MAX_INFLIGHT: int = Field(default=16, ge=1)

    # --- CloudPayments через платёжный агрегатор BroadApps (RU-оплата картой, как в Chat Bot) ---
    # Бэкенд не ходит в CloudPayments напрямую: каталог RUB-цен, страница оплаты, рекуррент и
    # чеки 54-ФЗ — на стороне BroadApps. APP_ID и API_TOKEN — значения по умолчанию для CRM
    # (`cloudpayments.app_id` — настройка, `cloudpayments.api_token` — креденшл): запись из CRM
    # перекрывает их. Пусто → канал выключен: checkout/status/cancel 503, вебхук 500.
    CLOUDPAYMENTS_API_BASE: str = "https://pay.broadapps.dev/api/v1"
    CLOUDPAYMENTS_APP_ID: str = ""
    CLOUDPAYMENTS_API_TOKEN: SecretStr = SecretStr("")
    # Статусы платежа агрегатора, считающиеся оплатой (CSV, без учёта регистра).
    CLOUDPAYMENTS_PAID_STATUSES: str = "succeeded"
    # Начисляются только платежи с paid_at не старше N часов.
    CLOUDPAYMENTS_PAYMENT_FRESHNESS_HOURS: int = Field(default=72, ge=1)
    # Колбэков в минуту с одного IP на процесс (публичный endpoint).
    CLOUDPAYMENTS_WEBHOOK_RATE_LIMIT_PER_IP: int = Field(default=120, ge=1)
    # JSON {код продукта BroadApps: токены} для кодов, которых нет в `token_products`.
    CLOUDPAYMENTS_PRODUCT_TOKENS: str = "{}"
    # Токены за период подписки, когда код не нашёлся ни в каталоге, ни в карте выше.
    CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT: int = Field(default=100, ge=0)

    MUSIC_MAX_CONCURRENT_GENERATIONS: int = 8
    MUSIC_VOICE_MAX_BYTES: int = 26_214_400  # 25 MiB
    MUSIC_VOICE_ALLOWED_CONTENT_TYPES: str = (
        "audio/mpeg,audio/wav,audio/mp4,audio/x-m4a"
    )
    MUSIC_VOICE_MAX_CONCURRENT_UPLOADS: int = 4
    MUSIC_DEFAULT_TRACK_DURATION_SECONDS: int = 60
    MUSIC_JOB_HARD_TIMEOUT_SECONDS: int = 1800

    MUSIC_URL_CHECK_ENABLED: bool = True
    MUSIC_URL_CHECK_TIMEOUT_SECONDS: float = 3.0

    # Polling fal queue API (fallback к webhook'ам). 0 = выкл (только webhook).
    MUSIC_POLL_INTERVAL_SECONDS: int = 10
    MUSIC_POLL_ENABLED: bool = True

    @field_validator("API_KEY", "ADMIN_API_KEY", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v: object) -> object:
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @computed_field  # type: ignore[prop-decorator]
    @property
    def api_user_id(self) -> UUID | None:
        if not self.API_KEY:
            return None
        return uuid.uuid5(_API_KEY_NAMESPACE, self.API_KEY)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def api_key_map(self) -> dict[str, UUID]:
        if not self.API_KEY:
            return {}
        user_id = self.api_user_id
        assert user_id is not None
        return {self.API_KEY: user_id}

    def cloudpayments_paid_statuses(self) -> frozenset[str]:
        """CSV → множество в нижнем регистре; пусто → `{"succeeded"}`."""
        parsed = frozenset(
            s.strip().lower() for s in self.CLOUDPAYMENTS_PAID_STATUSES.split(",") if s.strip()
        )
        return parsed or frozenset({"succeeded"})

    def cloudpayments_product_tokens(self) -> dict[str, int]:
        """`CLOUDPAYMENTS_PRODUCT_TOKENS` → {код в нижнем регистре: токены > 0}.

        Кривой JSON или не объект → `{}`; значения не-int (и bool) и ≤ 0 отбрасываются.
        """
        try:
            parsed = json.loads(self.CLOUDPAYMENTS_PRODUCT_TOKENS or "{}")
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            key.strip().lower(): value
            for key, value in parsed.items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
