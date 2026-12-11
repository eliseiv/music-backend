"""Себестоимость вызовов fal: таблица цен и учёт каждого платного вызова.

Цены живут только здесь. Неизвестная цена не превращается в ноль: `cost_usd`
остаётся NULL («не измерено»).

Как оценивается вызов, от самого точного источника к менее точному:

1. Сумма, которую fal списал за запрос, — события биллинга
   `GET /v1/models/billing-events` (нужен ключ с правом `billing:usage:read`).
2. Официальная цена за единицу × измеренное количество (`FAL_PRICES`).
3. Вызов, отклонённый fal с HTTP-статусом ошибки, — 0 (решение владельца
   продукта; fal: «Server errors (HTTP 500+) are never charged», а 422 «may
   still be charged» — такое списание, если оно было, придёт из п.1).
4. Таймаут или обрыв без ответа — NULL: исход вызова неизвестен.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import random
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.music.services.audio_duration import probe_duration_seconds

logger = logging.getLogger(__name__)

FAL_PROVIDER = "fal"
MAX_COST_PERIOD_DAYS = 92

UNIT_GENERATION = "generation"
UNIT_REQUEST = "request"
UNIT_SECOND = "second"
UNIT_1000_CHARACTERS = "1000_characters"

SOURCE_BILLING = "fal_billing"  # сумма из событий биллинга fal
SOURCE_LIST_PRICE = "list_price"  # официальная цена × количество
SOURCE_REJECTED = "fal_rejected"  # fal отклонил вызов с HTTP-статусом ошибки

STATUS_PENDING = "pending"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"

STAGE_LEGACY = "legacy"  # вызов до появления учёта: известен только запрос job'а


@dataclass(frozen=True)
class FalPrice:
    unit_price: Decimal
    unit: str
    source: str


# Цены fal.ai в USD со страниц моделей (блок Pricing), сверено 2026-12-11.
# fal-ai/stable-audio здесь нет: страница показывает «$0 per compute second»
# (округление), точной цены на ней нет — вызов оценивается только по биллингу.
FAL_PRICES: dict[str, FalPrice] = {
    "fal-ai/minimax-music": FalPrice(
        Decimal("0.035"), UNIT_GENERATION, "https://fal.ai/models/fal-ai/minimax-music"
    ),
    "fal-ai/ace-step": FalPrice(
        Decimal("0.0002"), UNIT_SECOND, "https://fal.ai/models/fal-ai/ace-step"
    ),
    "fal-ai/ace-step/audio-to-audio": FalPrice(
        Decimal("0.0002"),
        UNIT_SECOND,
        "https://fal.ai/models/fal-ai/ace-step/audio-to-audio",
    ),
    "fal-ai/minimax/speech-02-turbo": FalPrice(
        Decimal("0.06"),
        UNIT_1000_CHARACTERS,
        "https://fal.ai/models/fal-ai/minimax/speech-02-turbo",
    ),
    "fal-ai/minimax/voice-clone": FalPrice(
        Decimal("1.5"), UNIT_REQUEST, "https://fal.ai/models/fal-ai/minimax/voice-clone"
    ),
    "fal-ai/any-llm": FalPrice(
        Decimal("0.001"), UNIT_REQUEST, "https://fal.ai/models/fal-ai/any-llm"
    ),
}

ANY_LLM_ENDPOINT = "fal-ai/any-llm"
# `AnyLlmInput.model` из https://fal.ai/api/openapi/queue/openapi.json?endpoint_id=fal-ai/any-llm
# (2026-12-11): «Premium models are charged at 10x the rate of standard models».
ANY_LLM_PREMIUM_MULTIPLIER = Decimal(10)
ANY_LLM_PREMIUM_MODELS: frozenset[str] = frozenset(
    {
        "anthropic/claude-3-5-haiku",
        "openai/gpt-4o",
        "google/gemini-2.5-pro",
        "openai/gpt-4.1",
        "anthropic/claude-3.5-sonnet",
        "anthropic/claude-3.7-sonnet",
        "google/gemini-pro-1.5",
        "anthropic/claude-sonnet-4.5",
        "meta-llama/llama-3.2-90b-vision-instruct",
        "deepseek/deepseek-v3.1-terminus",
        "anthropic/claude-haiku-5.5",
        "openai/gpt-5-chat",
        "openai/o3",
    }
)
ANY_LLM_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v3.1-terminus",
    "deepseek/deepseek-v4.1-flash",
    "anthropic/claude-sonnet-4.5",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-3.7-sonnet",
    "anthropic/claude-3.5-sonnet",
    "anthropic/claude-3-5-haiku",
    "anthropic/claude-3-haiku",
    "google/gemini-pro-1.5",
    "google/gemini-flash-1.5",
    "google/gemini-flash-1.5-8b",
    "google/gemini-2.0-flash-001",
    "google/gemini-2.5-flash",
    "google/gemini-2.5-flash-lite",
    "google/gemini-2.5-pro",
    "google/gemini-3.1-flash-lite",
    "meta-llama/llama-3.2-1b-instruct",
    "meta-llama/llama-3.2-3b-instruct",
    "meta-llama/llama-3.1-8b-instruct",
    "meta-llama/llama-3.1-70b-instruct",
    "openai/gpt-oss-120b",
    "openai/gpt-4o-mini",
    "openai/gpt-4o",
    "openai/gpt-4.1",
    "openai/o3",
    "openai/gpt-5-chat",
    "openai/gpt-5-mini",
    "openai/gpt-5-nano",
    "meta-llama/llama-4-maverick",
    "meta-llama/llama-4-scout",
    "moonshotai/kimi-k2.5",
)

# fal хранит историю запросов и отдаёт события биллинга за 90 дней.
FAL_LOOKBACK = timedelta(days=89)
# Сколько завершённый вызов ждёт события биллинга, прежде чем цена станет окончательной.
BILLING_WINDOW = timedelta(hours=48)
FIRST_BILLING_CHECK = timedelta(minutes=5)
MAX_SETTLE_DELAY = timedelta(hours=6)
MAX_SETTLE_BATCH = 50  # fal принимает до 50 request_id за запрос
SETTLE_LEASE = timedelta(minutes=5)
# Когда сверка сама спрашивает у fal исход queue-вызова, не дождавшись хука.
FIRST_OUTCOME_CHECK = timedelta(minutes=3)
# Sync-вызов без исхода дольше этого — процесс упал, исход неизвестен.
SYNC_LOST_AFTER = timedelta(minutes=10)
OUTCOME_GIVE_UP = timedelta(hours=24)
GONE_ATTEMPTS = 3

_PROBE_HOST = "fal.media"


def unit_of(endpoint: str) -> str | None:
    price = FAL_PRICES.get(endpoint.strip("/"))
    return price.unit if price else None


def list_cost(
    endpoint: str, model: str | None, quantity: Decimal | None
) -> Decimal | None:
    """Официальная цена × количество; неизвестная цена или количество → None."""
    price = FAL_PRICES.get(endpoint.strip("/"))
    if price is None or quantity is None or quantity < 0:
        return None
    unit_price = price.unit_price
    if endpoint.strip("/") == ANY_LLM_ENDPOINT:
        if model not in ANY_LLM_MODELS:
            return None
        if model in ANY_LLM_PREMIUM_MODELS:
            unit_price *= ANY_LLM_PREMIUM_MULTIPLIER
    return (unit_price * quantity).quantize(Decimal("0.00000001"))


def finished_cost(
    *,
    endpoint: str,
    model: str | None,
    quantity: Decimal | None,
    status: str,
    status_code: int | None,
) -> tuple[Decimal | None, str | None]:
    """Себестоимость завершённого вызова: успех — по прайсу, отказ fal — 0,
    неизвестный исход — None."""
    if status == STATUS_SUCCEEDED:
        cost = list_cost(endpoint, model, quantity)
        return (cost, SOURCE_LIST_PRICE) if cost is not None else (None, None)
    if status == STATUS_FAILED:
        return Decimal(0), SOURCE_REJECTED
    return None, None


def settle_delay(attempts: int) -> timedelta:
    return min(FIRST_BILLING_CHECK * 2 ** min(max(attempts, 0), 16), MAX_SETTLE_DELAY)


def characters_quantity(text_value: str) -> Decimal:
    return Decimal(len(text_value)) / Decimal(1000)


@dataclass(frozen=True)
class UsageScope:
    job_id: UUID | None = None
    user_id: UUID | None = None


_NO_SCOPE = UsageScope()
_scope: contextvars.ContextVar[UsageScope | None] = contextvars.ContextVar(
    "provider_usage_scope", default=None
)


@contextmanager
def usage_scope(*, job_id: UUID | None, user_id: UUID | None) -> Iterator[None]:
    """К какому job'у и пользователю относить вызовы fal внутри блока."""
    token = _scope.set(UsageScope(job_id=job_id, user_id=user_id))
    try:
        yield
    finally:
        _scope.reset(token)


async def measure_seconds(
    duration_seconds: float | None, audio_url: str | None
) -> Decimal | None:
    """Длительность выхода: из ответа fal, иначе из файла в хранилище fal."""
    if duration_seconds is not None and duration_seconds > 0:
        return Decimal(str(duration_seconds))
    if not audio_url:
        return None
    parts = urlsplit(audio_url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (
        host == _PROBE_HOST or host.endswith("." + _PROBE_HOST)
    ):
        return None
    probed = await probe_duration_seconds(audio_url)
    return Decimal(str(probed)) if probed and probed > 0 else None


class ProviderCallRecorder:
    """Пишет строку на каждый платный вызов fal и оценивает её по исходу.

    Сбой учёта не должен ломать генерацию: методы логируют ошибку и возвращают
    управление; незавершённую строку закроет `ProviderCostSettler`.
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def begin(
        self,
        *,
        endpoint: str,
        stage: str,
        model: str | None = None,
        quantity: Decimal | None = None,
        sync: bool,
    ) -> UUID | None:
        scope = _scope.get() or _NO_SCOPE
        endpoint = endpoint.strip("/")
        delay = SYNC_LOST_AFTER if sync else FIRST_OUTCOME_CHECK
        try:
            async with self._sessionmaker() as session, session.begin():
                return await session.scalar(
                    text(
                        "INSERT INTO provider_calls (job_id, user_id, provider, endpoint, "
                        "model, stage, status, quantity, unit, next_settle_at) VALUES "
                        "(:job_id, :user_id, :provider, :endpoint, :model, :stage, "
                        ":status, :quantity, :unit, now() + CAST(:delay AS interval)) RETURNING id"
                    ),
                    {
                        "job_id": scope.job_id,
                        "user_id": scope.user_id,
                        "provider": FAL_PROVIDER,
                        "endpoint": endpoint,
                        "model": model,
                        "stage": stage,
                        "status": STATUS_PENDING,
                        "quantity": quantity,
                        "unit": unit_of(endpoint),
                        "delay": delay,
                    },
                )
        except Exception:
            logger.exception("provider call accounting failed (begin %s)", endpoint)
            return None

    async def accepted(self, call_id: UUID | None, *, request_id: str) -> None:
        """Queue-вызов принят fal: исход придёт позже."""
        if call_id is None:
            return
        try:
            async with self._sessionmaker() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE provider_calls SET request_id = :request_id "
                        "WHERE id = :id AND status = :pending"
                    ),
                    {"id": call_id, "request_id": request_id, "pending": STATUS_PENDING},
                )
        except Exception:
            logger.exception("provider call accounting failed (accepted)")

    async def finish(
        self,
        call_id: UUID | None,
        *,
        succeeded: bool,
        status_code: int | None,
        request_id: str | None = None,
        answered: bool = True,
    ) -> None:
        """Исход sync-вызова или отказ при постановке в очередь.

        `answered=False` — fal не ответил (таймаут, обрыв): исход неизвестен.
        """
        if call_id is None:
            return
        try:
            async with self._sessionmaker() as session, session.begin():
                row = (
                    await session.execute(
                        text(
                            "SELECT id, endpoint, model, quantity, unit FROM provider_calls "
                            "WHERE id = :id AND status = :pending FOR UPDATE"
                        ),
                        {"id": call_id, "pending": STATUS_PENDING},
                    )
                ).mappings().first()
                if row is None:
                    return
                await _finish_row(
                    session,
                    row,
                    succeeded=succeeded,
                    status_code=status_code,
                    request_id=request_id,
                    status=None if answered else STATUS_UNKNOWN,
                )
        except Exception:
            logger.exception("provider call accounting failed (finish)")

    async def finish_request(
        self,
        request_id: str | None,
        *,
        succeeded: bool,
        status_code: int | None = None,
        duration_seconds: float | None = None,
        audio_url: str | None = None,
    ) -> None:
        """Исход queue-вызова, пришедший вебхуком или поллером."""
        if not request_id:
            return
        try:
            async with self._sessionmaker() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT id, endpoint, model, quantity, unit FROM provider_calls "
                            "WHERE request_id = :request_id AND status = :pending"
                        ),
                        {"request_id": request_id, "pending": STATUS_PENDING},
                    )
                ).mappings().first()
            if row is None:
                return
            quantity = row["quantity"]
            if succeeded and row["unit"] == UNIT_SECOND:
                quantity = await measure_seconds(duration_seconds, audio_url)
            async with self._sessionmaker() as session, session.begin():
                await _finish_row(
                    session,
                    row,
                    succeeded=succeeded,
                    status_code=status_code,
                    quantity=quantity,
                )
        except Exception:
            logger.exception("provider call accounting failed (finish_request)")


async def _finish_row(
    session: AsyncSession,
    row: Any,
    *,
    succeeded: bool,
    status_code: int | None,
    request_id: str | None = None,
    quantity: Decimal | None = None,
    status: str | None = None,
) -> None:
    status = status or (STATUS_SUCCEEDED if succeeded else STATUS_FAILED)
    if quantity is None:
        quantity = row["quantity"]
    if succeeded and quantity is None and row["unit"] in (UNIT_GENERATION, UNIT_REQUEST):
        quantity = Decimal(1)
    cost, source = finished_cost(
        endpoint=row["endpoint"],
        model=row["model"],
        quantity=quantity,
        status=status,
        status_code=status_code,
    )
    await session.execute(
        text(
            "UPDATE provider_calls SET status = :status, status_code = :status_code, "
            "quantity = :quantity, cost_usd = :cost, cost_source = :source, "
            "request_id = COALESCE(request_id, CAST(:request_id AS varchar)), "
            "finished_at = now(), "
            "settle_attempts = 0, "
            "next_settle_at = CASE "
            "WHEN COALESCE(request_id, CAST(:request_id AS varchar)) IS NULL "
            "THEN NULL ELSE now() + CAST(:delay AS interval) END, "
            "settled_at = CASE "
            "WHEN COALESCE(request_id, CAST(:request_id AS varchar)) IS NULL "
            "THEN now() END "
            "WHERE id = :id AND status = :pending"
        ),
        {
            "id": row["id"],
            "status": status,
            "status_code": status_code,
            "quantity": quantity,
            "cost": cost,
            "source": source,
            "request_id": request_id,
            "delay": FIRST_BILLING_CHECK,
            "pending": STATUS_PENDING,
        },
    )


@dataclass(frozen=True)
class FalRequestOutcome:
    """Что fal сообщает о queue-запросе.

    `state`: "running" — ещё не завершён; "gone" — запрос неизвестен fal или
    результат истёк; "done" — завершён, `status_code` — HTTP-код результата.
    """

    state: str
    status_code: int | None = None
    audio_url: str | None = None
    duration_seconds: float | None = None


class FalAccounting(Protocol):
    async def fetch_request_outcome(
        self, *, endpoint: str, request_id: str
    ) -> FalRequestOutcome: ...

    async def billed_costs(
        self, *, request_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, Decimal] | None: ...


class ProviderCostSettler:
    """Доводит себестоимость вызовов fal до окончательной.

    Каждый проход: (1) узнаёт у fal исход queue-вызовов, которых не закрыл ни
    вебхук, ни поллер, — вызов оценивается, даже если клиент не опрашивал job;
    (2) заменяет оценку по прайсу суммой из событий биллинга fal. Строки
    берутся в аренду через `FOR UPDATE SKIP LOCKED`, поэтому воркеры не
    обрабатывают одну строку дважды.
    """

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], fal: FalAccounting
    ) -> None:
        self._sessionmaker = sessionmaker
        self._fal = fal

    async def settle_batch(
        self, *, limit: int = MAX_SETTLE_BATCH, now: datetime | None = None
    ) -> int:
        now = now or datetime.now(tz=timezone.utc)
        rows = await self._claim(limit=limit, now=now)
        if not rows:
            return 0
        for row in rows:
            if row["status"] == STATUS_PENDING:
                await self._reconcile_outcome(row, now)
        finished = [r for r in rows if r["status"] != STATUS_PENDING]
        for row in finished:
            row["reachable"] = bool(
                row["request_id"] and row["created_at"] > now - FAL_LOOKBACK
            )
        billed, transient = await self._billed(
            [r for r in finished if r["reachable"]], now
        )
        for row in rows:
            if row["status"] == STATUS_PENDING:
                await self._defer(row, now)
                continue
            if row["request_id"] in billed:
                await self._settle(
                    row, cost=billed[row["request_id"]], source=SOURCE_BILLING, now=now
                )
                continue
            age = now - (row["finished_at"] or row["created_at"])
            if row["reachable"] and (
                age < BILLING_WINDOW or (transient and age < 2 * BILLING_WINDOW)
            ):
                await self._defer(row, now)
                continue
            await self._settle(
                row, cost=row["cost_usd"], source=row["cost_source"], now=now
            )
        return len(rows)

    async def _claim(self, *, limit: int, now: datetime) -> list[dict[str, Any]]:
        async with self._sessionmaker() as session, session.begin():
            result = await session.execute(
                text(
                    "UPDATE provider_calls SET next_settle_at = :lease, "
                    "settle_attempts = settle_attempts + 1 WHERE id IN ("
                    "SELECT id FROM provider_calls WHERE settled_at IS NULL "
                    "AND provider = :provider "
                    "AND (next_settle_at IS NULL OR next_settle_at <= :now) "
                    "ORDER BY next_settle_at NULLS FIRST, created_at "
                    "LIMIT :limit FOR UPDATE SKIP LOCKED) "
                    "RETURNING id, endpoint, model, stage, request_id, status, "
                    "status_code, quantity, unit, cost_usd, cost_source, created_at, "
                    "finished_at, settle_attempts"
                ),
                {
                    "provider": FAL_PROVIDER,
                    "now": now,
                    "lease": now + SETTLE_LEASE,
                    "limit": max(1, min(limit, MAX_SETTLE_BATCH)),
                },
            )
            return [dict(row) for row in result.mappings()]

    async def _reconcile_outcome(self, row: dict[str, Any], now: datetime) -> None:
        age = now - row["created_at"]
        if not row["request_id"]:
            if age >= SYNC_LOST_AFTER:
                await self._close(row, status=STATUS_UNKNOWN, status_code=None, now=now)
            return
        try:
            outcome = await self._fal.fetch_request_outcome(
                endpoint=row["endpoint"], request_id=row["request_id"]
            )
        except Exception as exc:
            logger.warning(
                "fal outcome lookup failed for request %s: %s",
                row["request_id"],
                exc.__class__.__name__,
            )
            if age >= OUTCOME_GIVE_UP:
                await self._close(row, status=STATUS_UNKNOWN, status_code=None, now=now)
            return
        if outcome.state == "done":
            code = outcome.status_code
            succeeded = code is not None and 200 <= code < 300
            quantity = row["quantity"]
            if succeeded and row["unit"] == UNIT_SECOND:
                quantity = await measure_seconds(
                    outcome.duration_seconds, outcome.audio_url
                )
            await self._close(
                row,
                status=STATUS_SUCCEEDED if succeeded else STATUS_FAILED,
                status_code=code,
                now=now,
                quantity=quantity,
            )
        elif (outcome.state == "gone" and row["settle_attempts"] >= GONE_ATTEMPTS) or (
            age >= OUTCOME_GIVE_UP
        ):
            await self._close(row, status=STATUS_UNKNOWN, status_code=None, now=now)

    async def _close(
        self,
        row: dict[str, Any],
        *,
        status: str,
        status_code: int | None,
        now: datetime,
        quantity: Decimal | None = None,
    ) -> None:
        """Записывает исход вызова; оплата сверяется на следующих шагах прохода."""
        if quantity is None:
            quantity = row["quantity"]
        if (
            status == STATUS_SUCCEEDED
            and quantity is None
            and row["unit"] in (UNIT_GENERATION, UNIT_REQUEST)
        ):
            quantity = Decimal(1)
        cost, source = finished_cost(
            endpoint=row["endpoint"],
            model=row["model"],
            quantity=quantity,
            status=status,
            status_code=status_code,
        )
        async with self._sessionmaker() as session, session.begin():
            updated = await session.execute(
                text(
                    "UPDATE provider_calls SET status = :status, status_code = :code, "
                    "quantity = :quantity, cost_usd = :cost, cost_source = :source, "
                    "finished_at = :now WHERE id = :id AND status = :pending "
                    "RETURNING id"
                ),
                {
                    "id": row["id"],
                    "status": status,
                    "code": status_code,
                    "quantity": quantity,
                    "cost": cost,
                    "source": source,
                    "now": now,
                    "pending": STATUS_PENDING,
                },
            )
            if updated.first() is None:
                # Хук вебхука/поллера успел раньше — берём его запись.
                fresh = (
                    await session.execute(
                        text(
                            "SELECT status, status_code, quantity, cost_usd, cost_source, "
                            "finished_at FROM provider_calls WHERE id = :id"
                        ),
                        {"id": row["id"]},
                    )
                ).mappings().one()
                row.update(dict(fresh))
                return
        row.update(
            status=status,
            status_code=status_code,
            quantity=quantity,
            cost_usd=cost,
            cost_source=source,
            finished_at=now,
        )

    async def _billed(
        self, rows: list[dict[str, Any]], now: datetime
    ) -> tuple[dict[str, Decimal], bool]:
        """Списанные суммы и был ли временный сбой запроса."""
        if not rows:
            return {}, False
        try:
            billed = await self._fal.billed_costs(
                request_ids=sorted({str(r["request_id"]) for r in rows}),
                start=max(
                    min(r["created_at"] for r in rows) - timedelta(hours=1),
                    now - timedelta(days=90),
                ),
                end=now + timedelta(minutes=1),
            )
        except Exception as exc:
            logger.warning("fal billing lookup failed: %s", exc.__class__.__name__)
            return {}, True
        return billed or {}, False

    async def _defer(self, row: dict[str, Any], now: datetime) -> None:
        if row["status"] == STATUS_PENDING:
            delay = min(
                FIRST_OUTCOME_CHECK * 2 ** min(max(row["settle_attempts"] - 1, 0), 8),
                timedelta(minutes=10),
            )
        else:
            delay = settle_delay(row["settle_attempts"] - 1)
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE provider_calls SET next_settle_at = :next "
                    "WHERE id = :id AND settled_at IS NULL"
                ),
                {"id": row["id"], "next": now + delay},
            )

    async def _settle(
        self,
        row: dict[str, Any],
        *,
        cost: Decimal | None,
        source: str | None,
        now: datetime,
    ) -> None:
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE provider_calls SET cost_usd = :cost, cost_source = :source, "
                    "settled_at = :now, next_settle_at = NULL "
                    "WHERE id = :id AND settled_at IS NULL"
                ),
                {"id": row["id"], "cost": cost, "source": source, "now": now},
            )

    async def run_forever(self, interval_seconds: float) -> None:
        while True:
            await asyncio.sleep(interval_seconds * random.uniform(0.8, 1.2))
            try:
                while await self.settle_batch() >= MAX_SETTLE_BATCH:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("provider cost settle pass failed")


@dataclass(frozen=True)
class DailyCost:
    date: date
    provider: str
    spend_usd: float | None
    requests: int
    tokens: float | None


async def daily_costs(
    session: AsyncSession,
    *,
    date_from: date,
    date_to: date,
    limit: int,
    offset: int,
) -> tuple[int, list[DailyCost]]:
    """Строка на (день UTC, ключ провайдера), по дате и провайдеру.

    Вызовы без известной себестоимости (ещё идут, исход неизвестен, нет цены)
    отдаются отдельной строкой под именем эндпоинта с `spend_usd = null`:
    строка `fal` суммирует только оценённые вызовы — она не занижена и не
    обнулена ими. Вызов, который fal документирует бесплатным, — оценённый 0.
    """
    params: dict[str, Any] = {
        "start": datetime.combine(date_from, time(), tzinfo=timezone.utc),
        "end": datetime.combine(
            date_to + timedelta(days=1), time(), tzinfo=timezone.utc
        ),
    }
    grouped = (
        "SELECT day, provider, "
        "CASE WHEN count(*) = count(cost_usd) THEN sum(cost_usd) END AS spend_usd, "
        "count(*) AS requests, "
        "CASE WHEN count(*) = count(tokens) THEN sum(tokens) END AS tokens "
        "FROM (SELECT (created_at AT TIME ZONE 'UTC')::date AS day, "
        "CASE WHEN cost_usd IS NULL THEN endpoint ELSE provider END AS provider, "
        "cost_usd, tokens FROM provider_calls "
        "WHERE created_at >= :start AND created_at < :end) usage "
        "GROUP BY day, provider"
    )
    total = await session.scalar(
        text(f"SELECT count(*) FROM ({grouped}) days"), params
    )
    rows = (
        await session.execute(
            text(f"{grouped} ORDER BY day, provider LIMIT :limit OFFSET :offset"),
            params | {"limit": limit, "offset": offset},
        )
    ).mappings()
    return int(total or 0), [
        DailyCost(
            date=row["day"],
            provider=str(row["provider"]),
            spend_usd=None if row["spend_usd"] is None else float(row["spend_usd"]),
            requests=int(row["requests"]),
            tokens=None if row["tokens"] is None else float(row["tokens"]),
        )
        for row in rows
    ]
