"""Настройки инстанса, изменяемые из CRM без передеплоя.

Значение: строка `crm_settings` → значение из `.env`. Читается из БД в момент
использования, поэтому правка видна всем воркерам на следующем запросе, а
опубликованное в CRM значение и применяемое кодом берутся из одного источника.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.music.models import CrmSetting
from app.music.services.provider_costs import ANY_LLM_MODELS

FAL_LLM_MODEL = "fal_llm_model"
MUSIC_URL_CHECK_ENABLED = "music_url_check_enabled"
CLOUDPAYMENTS_APP_ID = "cloudpayments.app_id"
CLOUDPAYMENTS_APP_ID_MAX_LENGTH = 128


@dataclass(frozen=True)
class SettingDef:
    setting_id: str
    type: str  # "enum" | "bool" | "string"
    label: str
    group: str
    description: str
    default: Callable[[Settings], Any]
    readonly: bool = False
    max_length: int | None = None


SETTINGS: tuple[SettingDef, ...] = (
    SettingDef(
        setting_id=FAL_LLM_MODEL,
        type="enum",
        label="Модель текста песни (fal any-llm)",
        group="Генерация",
        description=(
            "Модель fal-ai/any-llm для стадии lyrics. Premium-модели fal "
            "тарифицирует в 10 раз дороже стандартных."
        ),
        default=lambda s: s.FAL_LLM_MODEL,
    ),
    SettingDef(
        setting_id=MUSIC_URL_CHECK_ENABLED,
        type="bool",
        label="Проверять доступность URL сэмплов и голоса",
        group="Генерация",
        description="HEAD-проверка всех URL запроса перед резервом токенов.",
        default=lambda s: s.MUSIC_URL_CHECK_ENABLED,
    ),
    SettingDef(
        setting_id=CLOUDPAYMENTS_APP_ID,
        type="string",
        label="UUID CloudPayments",
        group="CloudPayments",
        description=(
            "Идентификатор приложения (app_id) в платёжном агрегаторе BroadApps. Оплата картой "
            "доступна, когда заданы и он, и API KEY CloudPayments. Пустое значение выключает её. "
            "Callback URL для приложения BroadApps: "
            "https://<домен сервиса>/v1/billing/cloudpayments/webhook."
        ),
        default=lambda s: s.CLOUDPAYMENTS_APP_ID,
        max_length=CLOUDPAYMENTS_APP_ID_MAX_LENGTH,
    ),
    SettingDef(
        setting_id="fal_music_model",
        type="string",
        label="Модель музыки",
        group="Инстанс",
        description="Задаётся в .env (FAL_MUSIC_MODEL).",
        default=lambda s: s.FAL_MUSIC_MODEL,
        readonly=True,
    ),
    SettingDef(
        setting_id="fal_speech_model",
        type="string",
        label="Модель озвучки голосом",
        group="Инстанс",
        description="Задаётся в .env (FAL_SPEECH_MODEL).",
        default=lambda s: s.FAL_SPEECH_MODEL,
        readonly=True,
    ),
    SettingDef(
        setting_id="fal_refine_model",
        type="string",
        label="Модель audio-to-audio",
        group="Инстанс",
        description="Задаётся в .env (FAL_REFINE_MODEL).",
        default=lambda s: s.FAL_REFINE_MODEL,
        readonly=True,
    ),
)
_REGISTRY: dict[str, SettingDef] = {d.setting_id: d for d in SETTINGS}


def find(setting_id: str) -> SettingDef | None:
    return _REGISTRY.get(setting_id)


def llm_model_options(settings: Settings) -> list[str]:
    """Модели any-llm; значение из .env остаётся допустимым, даже если его нет в списке."""
    options = list(ANY_LLM_MODELS)
    if settings.FAL_LLM_MODEL not in options:
        options.append(settings.FAL_LLM_MODEL)
    return options


def validate(definition: SettingDef, value: Any, settings: Settings) -> str | None:
    """Текст отказа или None."""
    if definition.type == "bool":
        return None if isinstance(value, bool) else "Expected true or false"
    if definition.type == "string" and not definition.readonly:
        if not isinstance(value, str):
            return "Expected a string"
        if definition.max_length is not None and len(value) > definition.max_length:
            return f"Value is longer than {definition.max_length} characters"
        return None
    if definition.setting_id == FAL_LLM_MODEL:
        if not isinstance(value, str) or value not in llm_model_options(settings):
            return "Unknown model"
        return None
    return "Unsupported setting"


def effective_value(
    definition: SettingDef, row: CrmSetting | None, settings: Settings
) -> Any:
    if row is not None and not definition.readonly:
        if validate(definition, row.value, settings) is None:
            return row.value
    return definition.default(settings)


class RuntimeSettings:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings

    async def get(self, setting_id: str) -> Any:
        definition = _REGISTRY[setting_id]
        if definition.readonly:
            return definition.default(self._settings)
        async with self._sessionmaker() as session:
            row = await session.get(CrmSetting, setting_id)
        return effective_value(definition, row, self._settings)


async def load_rows(session: AsyncSession) -> dict[str, CrmSetting]:
    rows = (await session.execute(select(CrmSetting))).scalars().all()
    return {row.setting_id: row for row in rows}


def describe(
    definition: SettingDef, row: CrmSetting | None, settings: Settings
) -> dict[str, Any]:
    updated_at: datetime | None = (
        row.updated_at if row is not None and not definition.readonly else None
    )
    item: dict[str, Any] = {
        "setting_id": definition.setting_id,
        "type": definition.type,
        "label": definition.label,
        "value": effective_value(definition, row, settings),
        "group": definition.group,
        "description": definition.description,
        "readonly": definition.readonly,
        "updated_at": updated_at,
    }
    if definition.max_length is not None:
        item["constraints"] = {"max_length": definition.max_length}
    if definition.setting_id == FAL_LLM_MODEL:
        item["options"] = [
            {"value": model, "label": model} for model in llm_model_options(settings)
        ]
    return item
