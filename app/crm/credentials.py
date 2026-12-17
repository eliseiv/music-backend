"""Креденшлы инстанса, управляемые из CRM (contract v1.6).

Действующее значение: расшифровываемая строка `instance_credentials` → значение
из `.env` → пусто. Значение читается из БД в момент использования (без кэша),
поэтому запись из CRM видна всем воркерам на следующем вызове. Значения не
покидают память: в ответах, логах и журнале — только `configured` / `source` /
`fingerprint`.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.music.models import CrmChange, InstanceCredential

logger = logging.getLogger(__name__)

FAL_KEY_CREDENTIAL = "fal.api_key"
ANALYTICS_RELAY_TOKEN = "analytics.relay_token"
ANALYTICS_RELAY_PATH = "analytics.relay_path"
CLOUDPAYMENTS_API_TOKEN = "cloudpayments.api_token"
CREDENTIAL_MAX_LENGTH = 4096

_NONCE_BYTES = 12
_MASTER_KEY_BYTES = 32
_FINGERPRINT_HEX = 12
# Печатные ASCII без пробела: 0x21..0x7e.
_PRINTABLE_MIN, _PRINTABLE_MAX = 0x21, 0x7E


class CredentialUnavailableError(RuntimeError):
    """Записанное из CRM значение не расшифровывается (нет ключа, другой ключ, порча строки)."""


# Путь пересылки продуктовой аналитики (CRM ADR-258 §2, правила пути ADR-231 §2.3): без
# параметров и вне служебных путей инстанса, иначе его займёт маршрут или nginx.
_RELAY_PATH = re.compile(r"(/[a-z0-9][a-z0-9_-]{0,47})+")
_RELAY_PATH_MAX_LENGTH = 200
_RESERVED_FIRST_SEGMENTS = frozenset({"health", "healthz", "ready", "metrics", "static"})
_RESERVED_PREFIXES = ("docs", "redoc", "openapi")


def relay_path_error(value: str) -> str | None:
    """Текст отказа для пути пересылки или ``None``; значение в текст не попадает."""
    if len(value) > _RELAY_PATH_MAX_LENGTH or _RELAY_PATH.fullmatch(value) is None:
        return "Expected an absolute path of lowercase segments: /word/word/word"
    segments = value.split("/")[1:]
    if (
        segments[0] in _RESERVED_FIRST_SEGMENTS
        or segments[0].startswith(_RESERVED_PREFIXES)
        or segments[:2] == ["v1", "admin"]
    ):
        return "Path is reserved by the service"
    return None


@dataclass(frozen=True)
class CredentialDef:
    credential_id: str
    group: str
    label: str
    description: str
    default: Callable[[Settings], str]
    # Текст отказа для непустого значения неверного вида или None; значение не цитирует.
    value_error: Callable[[str], str | None] | None = None


CREDENTIALS: tuple[CredentialDef, ...] = (
    CredentialDef(
        credential_id=FAL_KEY_CREDENTIAL,
        group="Генерация",
        label="Ключ fal",
        description=(
            "Ключ fal.ai: генерация музыки, текста и голоса, загрузка файлов, учёт "
            "себестоимости. Пустое значение выключает генерацию (503). После записи "
            "из CRM значение из .env не действует, пока запись не удалена."
        ),
        default=lambda s: s.FAL_API_KEY.get_secret_value(),
    ),
    CredentialDef(
        credential_id=ANALYTICS_RELAY_TOKEN,
        group="Продуктовая аналитика",
        label="Ключ пересылки продуктовой аналитики",
        description=(
            "Bearer-ключ relay, с которым бэкенд пересылает клиентские события в сервис "
            "продуктовой аналитики. Пустое значение выключает пересылку."
        ),
        default=lambda s: s.ANALYTICS_RELAY_TOKEN.get_secret_value(),
    ),
    CredentialDef(
        credential_id=ANALYTICS_RELAY_PATH,
        group="Продуктовая аналитика",
        label="Путь пересылки продуктовой аналитики",
        description=(
            "Путь, на который приложение шлёт события; генерирует CRM, значение неизменно."
        ),
        default=lambda s: s.ANALYTICS_RELAY_PATH,
        value_error=relay_path_error,
    ),
    CredentialDef(
        credential_id=CLOUDPAYMENTS_API_TOKEN,
        group="CloudPayments",
        label="API KEY CloudPayments",
        description=(
            "Bearer-ключ приложения в платёжном агрегаторе BroadApps: ссылки на оплату картой, "
            "проверка платежей из колбэка, отмена автопродления. Оплата доступна, когда заданы "
            "и он, и UUID CloudPayments. Пустое значение выключает её."
        ),
        default=lambda s: s.CLOUDPAYMENTS_API_TOKEN.get_secret_value(),
    ),
)
_REGISTRY: dict[str, CredentialDef] = {d.credential_id: d for d in CREDENTIALS}


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:_FINGERPRINT_HEX]


def _load_master_key(settings: Settings) -> AESGCM | None:
    """Некорректный ключ равен отсутствующему и никогда не роняет старт."""
    raw = settings.KMS_LOCAL_MASTER_KEY.get_secret_value().strip()
    if not raw:
        return None
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != _MASTER_KEY_BYTES:
        logger.error("KMS_LOCAL_MASTER_KEY is invalid: expected base64 of 32 bytes")
        return None
    return AESGCM(key)


@dataclass(frozen=True)
class _Resolved:
    value: str
    source: str  # "overlay" | "env" | "unset"
    updated_at: datetime | None
    decrypted: str | None


class CredentialService:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._cipher = _load_master_key(settings)

    @property
    def writable(self) -> bool:
        return self._cipher is not None

    async def effective(self, credential_id: str, *, strict: bool = False) -> str:
        """Действующее значение. Сбой БД пробрасывается: откат на .env мог бы
        вернуть в работу ключ, выключенный из CRM.

        ``strict``: нерасшифровываемая запись из CRM — ``CredentialUnavailableError``
        (без лога: вызывающий решает сам) вместо отката на .env."""
        definition = _REGISTRY[credential_id]
        async with self._sessionmaker() as session:
            row = await session.get(InstanceCredential, credential_id)
        if strict and row is not None:
            value = self._decrypt(credential_id, row.ciphertext, log=False)
            if value is None:
                raise CredentialUnavailableError(credential_id)
            return value
        return self._resolve(definition, row).value

    async def list_items(self) -> list[dict[str, Any]]:
        async with self._sessionmaker() as session:
            rows = (
                await session.execute(
                    select(InstanceCredential).where(
                        InstanceCredential.credential_id.in_(list(_REGISTRY))
                    )
                )
            ).scalars().all()
        by_id = {row.credential_id: row for row in rows}
        return [
            self._item(d, self._resolve(d, by_id.get(d.credential_id)))
            for d in CREDENTIALS
        ]

    async def update(
        self, *, credential_id: str, value: str | None, actor: str | None
    ) -> dict[str, Any]:
        definition = _REGISTRY.get(credential_id)
        if definition is None:
            raise HTTPException(status_code=400, detail="Unknown credential")
        ciphertext: bytes | None = None
        if value is not None:
            if len(value) > CREDENTIAL_MAX_LENGTH:
                raise HTTPException(
                    status_code=400,
                    detail=f"Value is longer than {CREDENTIAL_MAX_LENGTH} characters",
                )
            if any(not _PRINTABLE_MIN <= ord(ch) <= _PRINTABLE_MAX for ch in value):
                raise HTTPException(
                    status_code=400,
                    detail="Value must contain only printable ASCII characters without spaces",
                )
            if value and definition.value_error is not None:
                problem = definition.value_error(value)
                if problem is not None:
                    raise HTTPException(status_code=400, detail=problem)
            if self._cipher is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "KMS_LOCAL_MASTER_KEY is not configured on this instance; "
                        "the credential cannot be stored encrypted"
                    ),
                )
            nonce = os.urandom(_NONCE_BYTES)
            ciphertext = nonce + self._cipher.encrypt(
                nonce, value.encode("utf-8"), credential_id.encode("utf-8")
            )

        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"instance_credentials:{credential_id}"},
            )
            row = await session.get(InstanceCredential, credential_id)
            before = self._resolve(definition, row)
            if value is None:
                changed = row is not None
                if changed:
                    await session.execute(
                        delete(InstanceCredential).where(
                            InstanceCredential.credential_id == credential_id
                        )
                    )
                after = self._resolve(definition, None) if changed else before
            else:
                changed = before.decrypted is None or before.decrypted != value
                after = before
                if changed:
                    insert = pg_insert(InstanceCredential).values(
                        credential_id=credential_id,
                        ciphertext=ciphertext,
                        updated_at=func.clock_timestamp(),
                    )
                    updated_at = (
                        await session.execute(
                            insert.on_conflict_do_update(
                                index_elements=[InstanceCredential.credential_id],
                                set_={
                                    "ciphertext": insert.excluded.ciphertext,
                                    "updated_at": func.clock_timestamp(),
                                },
                            ).returning(InstanceCredential.updated_at)
                        )
                    ).scalar_one()
                    after = _Resolved(
                        value=value, source="overlay", updated_at=updated_at, decrypted=value
                    )
            if changed:
                session.add(
                    CrmChange(
                        resource="credentials",
                        item_id=credential_id,
                        actor=(actor or "admin")[:255],
                        previous={
                            "source": before.source,
                            "fingerprint": self._fingerprint(before),
                        },
                        value={
                            "source": after.source,
                            "fingerprint": self._fingerprint(after),
                        },
                    )
                )
        return {
            **self._item(definition, after),
            "changed": changed,
            "effective_after_seconds": 0,
        }

    def _resolve(
        self, definition: CredentialDef, row: InstanceCredential | None
    ) -> _Resolved:
        if row is not None:
            decrypted = self._decrypt(definition.credential_id, row.ciphertext)
            if decrypted is not None:
                return _Resolved(
                    value=decrypted,
                    source="overlay",
                    updated_at=row.updated_at,
                    decrypted=decrypted,
                )
        env_value = definition.default(self._settings)
        return _Resolved(
            value=env_value,
            source="env" if env_value else "unset",
            updated_at=None,
            decrypted=None,
        )

    def _decrypt(
        self, credential_id: str, ciphertext: bytes, *, log: bool = True
    ) -> str | None:
        try:
            if self._cipher is None:
                raise LookupError("master key unavailable")
            if len(ciphertext) <= _NONCE_BYTES:
                raise ValueError("ciphertext too short")
            plain = self._cipher.decrypt(
                ciphertext[:_NONCE_BYTES],
                ciphertext[_NONCE_BYTES:],
                credential_id.encode("utf-8"),
            )
            return plain.decode("utf-8")
        except (LookupError, ValueError, InvalidTag) as exc:
            if not log:
                return None
            logger.error(
                "stored credential %s cannot be decrypted (%s); using .env",
                credential_id,
                exc.__class__.__name__,
            )
            return None

    @staticmethod
    def _fingerprint(resolved: _Resolved) -> str | None:
        return None if resolved.source == "unset" else fingerprint(resolved.value)

    def _item(self, definition: CredentialDef, resolved: _Resolved) -> dict[str, Any]:
        return {
            "credential_id": definition.credential_id,
            "label": definition.label,
            "group": definition.group,
            "description": definition.description,
            "constraints": {"max_length": CREDENTIAL_MAX_LENGTH},
            "configured": bool(resolved.value),
            "source": resolved.source,
            "fingerprint": self._fingerprint(resolved),
            "updated_at": resolved.updated_at,
        }
