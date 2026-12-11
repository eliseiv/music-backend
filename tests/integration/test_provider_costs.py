"""Себестоимость вызовов fal: каждый вызов учтён, цена — из прайса или биллинга."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from sqlalchemy import text

from app.music.enums import JobStage
from app.music.services import provider_costs
from app.music.services.pipeline import Pipeline
from app.music.services.pricing_service import PricingService
from app.music.services.provider_costs import ProviderCostSettler
from app.music.services.wallet_service import WalletService
from tests.conftest import ADMIN_HEADERS as H
from tests.conftest import ADMIN_PREFIX as P
from tests.integration.conftest import build_generate_payload

AUDIO = {"audio": {"url": "https://cdn.test/a.mp3"}}


async def _calls(sm) -> list[dict]:
    async with sm() as session:
        rows = await session.execute(
            text(
                "SELECT endpoint, model, stage, status, status_code, quantity, cost_usd, "
                "cost_source, request_id, job_id, user_id, settled_at "
                "FROM provider_calls ORDER BY created_at, endpoint"
            )
        )
        return [dict(r) for r in rows.mappings()]


async def _generate(client, auth_headers, beat_id, user, **over):
    payload = {**build_generate_payload(beat_id), **over}
    return await client.post(
        "/v1/tracks/generate", headers=auth_headers(user), json=payload
    )


async def _today_costs(client) -> list[tuple]:
    today = datetime.now(tz=timezone.utc).date().isoformat()
    response = await client.get(
        P + "/costs/daily", params={"date_from": today, "date_to": today}, headers=H
    )
    return [
        (i["provider"], i["spend_usd"], i["requests"]) for i in response.json()["items"]
    ]


def test_price_table():
    cost = provider_costs.list_cost
    assert cost("fal-ai/minimax-music", None, Decimal(1)) == Decimal("0.035")
    assert cost("fal-ai/ace-step", None, Decimal(30)) == Decimal("0.006")
    assert cost("fal-ai/minimax/speech-02-turbo", None, Decimal("0.25")) == Decimal("0.015")
    assert cost("fal-ai/minimax/voice-clone", None, Decimal(1)) == Decimal("1.5")
    any_llm = "fal-ai/any-llm"
    assert cost(any_llm, "google/gemini-2.5-flash-lite", Decimal(1)) == Decimal("0.001")
    assert cost(any_llm, "anthropic/claude-haiku-5.5", Decimal(1)) == Decimal("0.01")
    # Нет цены или количества → не измерено, а не ноль.
    assert cost(any_llm, "unknown/model", Decimal(1)) is None
    assert cost("fal-ai/stable-audio", None, Decimal(10)) is None
    assert cost("fal-ai/ace-step", None, None) is None


async def test_job_is_costed_without_client_polling(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, provider, sm = real_fal
    await make_user_with_subscription("cost-user", tokens=10)
    response = await _generate(
        client, auth_headers, seed_beats, "cost-user", lyricsPrompt="summer night"
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["jobId"]

    llm, music = await _calls(sm)
    assert (llm["endpoint"], llm["model"], llm["stage"]) == (
        "fal-ai/any-llm",
        "google/gemini-2.5-flash-lite",
        "lyrics",
    )
    assert (llm["status"], llm["status_code"]) == ("succeeded", 200)
    assert (llm["cost_usd"], llm["cost_source"]) == (Decimal("0.001"), "list_price")
    assert (music["endpoint"], music["status"], music["cost_usd"]) == (
        "fal-ai/minimax-music",
        "pending",
        None,
    )
    assert str(music["job_id"]) == job_id and music["user_id"] == llm["user_id"]
    # Пока исход не известен, вызов «не измерен» и не занижает строку fal.
    assert await _today_costs(client) == [
        ("fal", 0.001, 1),
        ("fal-ai/minimax-music", None, 1),
    ]

    # Клиент не опрашивает job, вебхука нет: исход узнаёт сверка.
    mock_fal.complete(music["request_id"], body=AUDIO)
    settler = ProviderCostSettler(sm, provider)
    later = datetime.now(tz=timezone.utc) + timedelta(minutes=4)
    assert await settler.settle_batch(now=later) >= 1
    music = (await _calls(sm))[1]
    assert (music["status"], music["cost_usd"], music["cost_source"]) == (
        "succeeded",
        Decimal("0.035"),
        "list_price",
    )
    assert await _today_costs(client) == [("fal", 0.036, 2)]

    requests = await client.get(f"{P}/users/{music['user_id']}/requests", headers=H)
    assert requests.json()["items"][0]["provider_cost_usd"] == 0.036


async def test_billed_amount_replaces_list_price(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, provider, sm = real_fal
    await make_user_with_subscription("bill-user", tokens=10)
    await _generate(client, auth_headers, seed_beats, "bill-user")
    (music,) = await _calls(sm)
    mock_fal.complete(music["request_id"], body=AUDIO)
    mock_fal.billing_events = [
        {"request_id": music["request_id"], "cost_estimate_nano_usd": 42_000_000},
        {"request_id": "someone-else", "cost_estimate_nano_usd": 9_000_000_000},
    ]
    settler = ProviderCostSettler(sm, provider)
    await settler.settle_batch(now=datetime.now(tz=timezone.utc) + timedelta(minutes=4))
    (music,) = await _calls(sm)
    assert (music["cost_usd"], music["cost_source"]) == (Decimal("0.042"), "fal_billing")
    assert music["settled_at"] is not None
    assert mock_fal.billing_queries[-1]["request_id"] == music["request_id"]


async def test_unreadable_billing_keeps_list_price(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, provider, sm = real_fal
    await make_user_with_subscription("nobill-user", tokens=10)
    await _generate(client, auth_headers, seed_beats, "nobill-user")
    (music,) = await _calls(sm)
    mock_fal.complete(music["request_id"], body=AUDIO)
    mock_fal.billing_status = 403
    settler = ProviderCostSettler(sm, provider)
    now = datetime.now(tz=timezone.utc)
    await settler.settle_batch(now=now + timedelta(minutes=4))
    (music,) = await _calls(sm)
    assert (music["cost_usd"], music["settled_at"]) == (Decimal("0.035"), None)
    # После окна ожидания биллинга оценка по прайсу становится окончательной.
    await settler.settle_batch(now=now + timedelta(hours=49))
    (music,) = await _calls(sm)
    assert (music["cost_usd"], music["cost_source"]) == (Decimal("0.035"), "list_price")
    assert music["settled_at"] is not None


async def test_rejected_call_costs_zero_and_timeout_is_unmeasured(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, _, sm = real_fal
    await make_user_with_subscription("fail-user", tokens=10)

    # fal ответил HTTP-ошибкой на LLM и на постановку в очередь → оба вызова $0.
    mock_fal.llm_status = 422
    mock_fal.submit_status = 500
    response = await _generate(
        client, auth_headers, seed_beats, "fail-user", lyricsPrompt="rain"
    )
    assert response.status_code == 502
    llm, music = await _calls(sm)
    for call, code in ((llm, 422), (music, 500)):
        assert (call["status"], call["status_code"]) == ("failed", code)
        assert (call["cost_usd"], call["cost_source"]) == (Decimal(0), "fal_rejected")
    assert await _today_costs(client) == [("fal", 0.0, 2)]

    # Таймаут без ответа: исход неизвестен → null, не ноль.
    async with sm() as session, session.begin():
        await session.execute(text("DELETE FROM provider_calls"))
    mock_fal.llm_error = httpx.ReadTimeout("timed out")
    mock_fal.submit_status = 200
    response = await _generate(
        client, auth_headers, seed_beats, "fail-user", lyricsPrompt="rain"
    )
    assert response.status_code == 200
    llm, music = await _calls(sm)
    assert (llm["status"], llm["cost_usd"], llm["cost_source"]) == ("unknown", None, None)
    assert llm["settled_at"] is not None
    assert await _today_costs(client) == [
        ("fal-ai/any-llm", None, 1),
        ("fal-ai/minimax-music", None, 1),
    ]


async def test_failed_queue_request_and_fallback_are_costed(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, provider, sm = real_fal
    await make_user_with_subscription("fb-user", tokens=10)
    await _generate(client, auth_headers, seed_beats, "fb-user", lyricsPrompt="rain")
    async with sm() as session, session.begin():
        job_id = await session.scalar(text("SELECT id FROM jobs"))
        await session.execute(
            text(
                "INSERT INTO pricing_rules (provider_model, billing_mode, token_rate, "
                "rounding_mode, active_from) VALUES ('fal-ai/ace-step', 'per_track', 1, "
                "'ceil', '2026-01-01T00:00:00Z')"
            )
        )

    # Основная модель упала → пайплайн уходит на ace-step (цена за секунду выхода).
    settings = client._transport.app.state.settings
    pipeline = Pipeline(sm, provider, WalletService(sm), PricingService(sm), settings)
    await pipeline.fail(
        job_id=job_id,
        failed_stage=JobStage.music_generation,
        error_code="PROVIDER_FAILED",
        error_message="422 Unprocessable",
    )
    calls = {c["endpoint"]: c for c in await _calls(sm)}
    primary = calls["fal-ai/minimax-music"]
    assert (primary["status"], primary["cost_usd"]) == ("failed", Decimal(0))
    fallback = calls["fal-ai/ace-step"]
    assert (fallback["stage"], fallback["status"]) == ("music_fallback", "pending")
    assert fallback["job_id"] == job_id

    await pipeline.advance(
        job_id=job_id,
        completed_stage=JobStage.music_generation,
        audio_url="https://cdn.test/fb.mp3",
        duration_seconds=30.0,
        stems=None,
        event_id="poll:x",
    )
    fallback = {c["endpoint"]: c for c in await _calls(sm)}["fal-ai/ace-step"]
    assert (fallback["status"], fallback["quantity"], fallback["cost_usd"]) == (
        "succeeded",
        Decimal(30),
        Decimal("0.006"),
    )


async def test_vanished_request_stays_unmeasured(
    real_fal, mock_fal, auth_headers, seed_beats, seed_pricing, make_user_with_subscription
):
    client, provider, sm = real_fal
    await make_user_with_subscription("gone-user", tokens=10)
    await _generate(client, auth_headers, seed_beats, "gone-user")
    (music,) = await _calls(sm)
    mock_fal.outcomes[music["request_id"]] = (404, 0, {})
    settler = ProviderCostSettler(sm, provider)
    now = datetime.now(tz=timezone.utc)
    for hours in (1, 2, 3):
        await settler.settle_batch(now=now + timedelta(hours=hours))
    (music,) = await _calls(sm)
    assert (music["status"], music["cost_usd"]) == ("unknown", None)
