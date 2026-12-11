from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

import httpx

from app.api.errors import FalProviderError, FalTimeout, WebhookPayloadInvalid
from app.logging_config import provider_var
from app.music.providers.fal.base import FalStatusResult, FalSubmitResult, FalWebhookEvent
from app.music.providers.fal.signature import body_digest, verify_signature
from app.music.services.provider_costs import (
    ANY_LLM_ENDPOINT,
    FalRequestOutcome,
    ProviderCallRecorder,
    characters_quantity,
)

logger = logging.getLogger(__name__)

VOICE_CLONE_ENDPOINT = "fal-ai/minimax/voice-clone"
REQUEST_ID_HEADER = "x-fal-request-id"
_NANO_USD = Decimal(1_000_000_000)
_MAX_BILLING_PAGES = 5


class FalAiProvider:
    """Async client for fal.ai queue API + storage uploads."""

    PROVIDER_NAME = "fal"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        music_model: str,
        refine_model: str,
        speech_model: str,
        webhook_secret: str,
        timeout_seconds: float = 30.0,
        llm_model: str = "google/gemini-2.5-flash-lite",
        platform_base_url: str = "https://api.fal.ai/v1",
        billing_api_key: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._billing_api_key = billing_api_key
        self._platform_base = platform_base_url.rstrip("/")
        self._key_resolver: Callable[[], Awaitable[str]] | None = None
        self._recorder: ProviderCallRecorder | None = None
        self._base_url = base_url.rstrip("/")
        self._music_model = music_model
        self._refine_model = refine_model
        self._speech_model = speech_model
        self._llm_model = llm_model
        self._webhook_secret = webhook_secret
        self._timeout = timeout_seconds
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds), transport=transport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def bind(
        self,
        *,
        key_resolver: Callable[[], Awaitable[str]] | None = None,
        recorder: ProviderCallRecorder | None = None,
    ) -> None:
        """Подключает действующий ключ (оверлей CRM поверх .env) и учёт вызовов."""
        self._key_resolver = key_resolver
        self._recorder = recorder

    async def _effective_key(self) -> str:
        if self._key_resolver is not None:
            return await self._key_resolver()
        return self._api_key

    async def is_configured(self) -> bool:
        return bool(await self._effective_key())

    async def _auth(self) -> dict[str, str]:
        key = await self._effective_key()
        if not key:
            raise FalProviderError("fal API key is not configured")
        return {"Authorization": f"Key {key}"}

    # ---------- public submit methods ----------

    async def submit_music_generation(
        self,
        *,
        prompt: str,
        duration_seconds: float | None,
        lyrics: str | None,
        reference_audio_url: str | None,
        webhook_url: str | None,
        idempotency_key: str,
    ) -> FalSubmitResult:
        payload: dict[str, Any] = {"prompt": prompt}
        if duration_seconds is not None:
            payload["duration_seconds"] = duration_seconds
        if lyrics:
            payload["lyrics"] = lyrics
        if reference_audio_url:
            payload["reference_audio_url"] = reference_audio_url
        return await self._submit(
            model=self._music_model,
            payload=payload,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            stage="music_generation",
        )

    async def submit_audio_to_audio_refine(
        self,
        *,
        source_audio_url: str,
        prompt: str,
        webhook_url: str | None,
        idempotency_key: str,
    ) -> FalSubmitResult:
        return await self._submit(
            model=self._refine_model,
            payload={"audio_url": source_audio_url, "prompt": prompt},
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            stage="audio_to_audio_refine",
        )

    async def submit_stable_audio(
        self,
        *,
        prompt: str,
        seconds_total: int,
        webhook_url: str | None,
        idempotency_key: str,
    ) -> FalSubmitResult:
        # stable-audio принимает 1..47 секунд, без reference_audio_url
        payload: dict[str, Any] = {
            "prompt": prompt,
            "seconds_total": max(1, min(47, int(seconds_total))),
        }
        return await self._submit(
            model="fal-ai/stable-audio",
            payload=payload,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            stage="music_fallback",
        )

    async def submit_ace_step_vocal(
        self,
        *,
        tags: str,
        lyrics: str,
        webhook_url: str | None,
        idempotency_key: str,
    ) -> FalSubmitResult:
        payload: dict[str, Any] = {"tags": tags, "lyrics": lyrics}
        return await self._submit(
            model="fal-ai/ace-step",
            payload=payload,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            stage="music_fallback",
        )

    async def generate_lyrics(
        self,
        *,
        prompt: str,
        language: str = "en",
        llm_model: str | None = None,
    ) -> str:
        """Sync-вызов fal-ai/any-llm для генерации текста песни."""
        model = llm_model or self._llm_model
        lang_name = {"en": "English", "ru": "Russian", "es": "Spanish",
                     "fr": "French", "de": "German", "pt": "Portuguese"}.get(
            language.lower()[:2], "English"
        )
        system = (
            f"You are a songwriter. Generate song lyrics in {lang_name} based on "
            f"the user's theme. Output ONLY the lyrics text — no preamble, no "
            f"commentary, no markdown, no quotes, no titles. Keep it to 4-12 "
            f"short lines suitable for a brief song. Each line on its own row."
        )
        full_prompt = f"{system}\n\nTheme: {prompt}\n\nLyrics:"

        url = f"https://fal.run/{ANY_LLM_ENDPOINT}"
        body = {"model": model, "prompt": full_prompt}
        token = provider_var.set(self.PROVIDER_NAME)
        try:
            resp = await self._sync_call(
                url,
                body,
                timeout_seconds=60.0,
                endpoint=ANY_LLM_ENDPOINT,
                stage="lyrics",
                model=model,
                error_prefix="fal LLM call failed",
            )
            if resp.status_code >= 400:
                raise FalProviderError(
                    f"fal LLM returned {resp.status_code}: {resp.text[:200]}"
                )
            data = resp.json()
            output = str(data.get("output") or "").strip()
            # Уберём типичный preamble "Here are the lyrics:\n\n" если LLM не послушал
            for marker in (
                "Lyrics:\n",
                "lyrics:\n",
                "Here are",
                "Here is",
                "Here's",
                "Sure,",
                "Sure!",
            ):
                if marker in output[:80]:
                    # Берём только то что после первой пустой строки
                    parts = output.split("\n\n", 1)
                    if len(parts) == 2:
                        output = parts[1].strip()
                    break
            # Убираем markdown ** _ ` если есть
            output = output.replace("**", "").replace("__", "").replace("`", "")
            # Триммируем кавычки на концах
            output = output.strip("\"'  \n")
            return output
        finally:
            provider_var.reset(token)

    async def submit_speech(
        self,
        *,
        text: str,
        voice_id: str | None,
        webhook_url: str | None,
        idempotency_key: str,
        pitch: int | None = None,
    ) -> FalSubmitResult:
        """TTS озвучка через minimax/speech-02-turbo.

        voice_id может быть либо preset из каталога minimax
        (например 'English_Trustworth_Man'), либо custom voice ID полученный
        из /minimax/voice-clone.

        pitch — сдвиг высоты голоса в полутонах, minimax принимает -12..12
        (см. app.music.tags.pitch_semitones). Уходит внутрь voice_setting,
        поэтому без voice_id не отправляется.
        """
        payload: dict[str, Any] = {"text": text}
        if voice_id:
            voice_setting: dict[str, Any] = {"voice_id": voice_id}
            if pitch:
                voice_setting["pitch"] = max(-12, min(12, int(pitch)))
            payload["voice_setting"] = voice_setting
        return await self._submit(
            model=self._speech_model,
            payload=payload,
            webhook_url=webhook_url,
            idempotency_key=idempotency_key,
            stage="vocal_tts",
            quantity=characters_quantity(text),
        )

    async def voice_clone(self, *, audio_url: str) -> str:
        """Клонирует голос пользователя через minimax/voice-clone.

        Sync вызов (не queue): принимает audio_url с референс-голосом,
        возвращает custom_voice_id для использования в submit_speech.
        """
        url = f"https://fal.run/{VOICE_CLONE_ENDPOINT}"
        body = {"audio_url": audio_url}
        token = provider_var.set(self.PROVIDER_NAME)
        try:
            resp = await self._sync_call(
                url,
                body,
                timeout_seconds=120.0,
                endpoint=VOICE_CLONE_ENDPOINT,
                stage="voice_clone",
                model=None,
                error_prefix="voice_clone failed",
            )
            if resp.status_code >= 400:
                raise FalProviderError(
                    f"voice_clone returned {resp.status_code}: {resp.text[:200]}"
                )
            data = resp.json()
            voice_id = data.get("custom_voice_id")
            if not voice_id:
                raise FalProviderError(
                    f"voice_clone no custom_voice_id in response: {data}"
                )
            return str(voice_id)
        finally:
            provider_var.reset(token)

    # fal storage API живёт на rest.alpha.fal.ai (не queue.fal.run).
    # Upload — two-step: initiate (получаем presigned URL) → PUT с файлом.
    REST_STORAGE_BASE = "https://rest.alpha.fal.ai"

    async def upload_to_storage(
        self,
        *,
        content: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        token = provider_var.set(self.PROVIDER_NAME)
        try:
            auth = await self._auth()
            # 1. initiate — получаем presigned upload_url + финальный file_url
            initiate_url = f"{self.REST_STORAGE_BASE}/storage/upload/initiate"
            try:
                init_resp = await self._client.post(
                    initiate_url,
                    json={"file_name": filename, "content_type": content_type},
                    headers=auth,
                )
            except httpx.TimeoutException as exc:
                raise FalTimeout() from exc
            except httpx.HTTPError as exc:
                raise FalProviderError(
                    f"fal storage initiate failed: {exc.__class__.__name__}"
                ) from exc
            if init_resp.status_code >= 400:
                raise FalProviderError(
                    f"fal storage initiate rejected ({init_resp.status_code}): "
                    f"{init_resp.text[:200]}"
                )
            init_data = init_resp.json()
            upload_url = init_data.get("upload_url")
            file_url = init_data.get("file_url")
            if not upload_url or not file_url:
                raise FalProviderError(
                    "fal storage initiate response missing upload_url/file_url"
                )

            # 2. PUT — загружаем файл по presigned URL. Authorization не нужен —
            # presigned URL уже содержит подпись.
            try:
                put_resp = await self._client.put(
                    upload_url,
                    content=content,
                    headers={**auth, "Content-Type": content_type},
                    # presigned URL не любит наш дефолтный Authorization
                )
            except httpx.TimeoutException as exc:
                raise FalTimeout() from exc
            except httpx.HTTPError as exc:
                raise FalProviderError(
                    f"fal storage PUT failed: {exc.__class__.__name__}"
                ) from exc
            if put_resp.status_code >= 400:
                raise FalProviderError(
                    f"fal storage PUT rejected ({put_resp.status_code}): "
                    f"{put_resp.text[:200]}"
                )
            return file_url
        finally:
            provider_var.reset(token)

    def parse_webhook_event(
        self, *, headers: Mapping[str, str], raw_body: bytes
    ) -> FalWebhookEvent:
        verify_signature(
            secret=self._webhook_secret, raw_body=raw_body, headers=headers
        )
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookPayloadInvalid(
                details={"reason": "not_json"}
            ) from exc
        if not isinstance(data, dict):
            raise WebhookPayloadInvalid(details={"reason": "not_object"})

        request_id = (
            data.get("request_id")
            or data.get("requestId")
            or data.get("id")
        )
        if not request_id:
            raise WebhookPayloadInvalid(details={"reason": "no_request_id"})

        status = (data.get("status") or "").lower()
        if status not in {"completed", "failed", "canceled", "in_progress"}:
            # Some fal events use 'OK'/'COMPLETED' — normalize.
            if status in {"ok", "success"}:
                status = "completed"
            else:
                raise WebhookPayloadInvalid(
                    details={"reason": "unknown_status", "status": status}
                )

        result = data.get("result") or data.get("output") or {}
        if not isinstance(result, dict):
            result = {}
        # Извлекаем audio_url из вариантов: result.audio_url / result.audio.url /
        # result.audio_file.url (stable-audio)
        audio_url = result.get("audio_url")
        for k in ("audio", "audio_file"):
            v = result.get(k)
            if isinstance(v, dict) and not audio_url:
                audio_url = v.get("url") or v.get("audio_url")
        duration_seconds = result.get("duration_seconds") or result.get(
            "duration"
        )
        stems = result.get("stems") if isinstance(result.get("stems"), dict) else None
        error_message = data.get("error") or data.get("error_message")

        event_id = (
            data.get("event_id")
            or data.get("eventId")
            or f"{request_id}:{status}"
        )

        return FalWebhookEvent(
            request_id=str(request_id),
            status=status,
            audio_url=audio_url,
            duration_seconds=(
                float(duration_seconds) if duration_seconds is not None else None
            ),
            stems=stems,
            error_message=str(error_message) if error_message else None,
            raw=data,
            event_id=str(event_id),
            payload_digest=body_digest(raw_body),
        )

    # ---------- private ----------

    async def _submit(
        self,
        *,
        model: str,
        payload: dict[str, Any],
        webhook_url: str | None,
        idempotency_key: str,
        stage: str,
        quantity: Decimal | None = None,
    ) -> FalSubmitResult:
        url = f"{self._base_url}/{model}"
        params = {}
        if webhook_url:
            params["fal_webhook"] = webhook_url
        token = provider_var.set(self.PROVIDER_NAME)
        try:
            headers = {**await self._auth(), "X-Idempotency-Key": idempotency_key}
            call_id = (
                await self._recorder.begin(
                    endpoint=model, stage=stage, quantity=quantity, sync=False
                )
                if self._recorder is not None
                else None
            )
            try:
                response = await self._client.post(
                    url, json=payload, params=params, headers=headers
                )
            except httpx.HTTPError as exc:
                await self._record_transport_error(call_id, exc)
                if isinstance(exc, httpx.TimeoutException):
                    raise FalTimeout() from exc
                raise FalProviderError(
                    f"fal submit failed: {exc.__class__.__name__}: {exc}"
                ) from exc
            if response.status_code >= 400 and self._recorder is not None:
                await self._recorder.finish(
                    call_id,
                    succeeded=False,
                    status_code=response.status_code,
                    request_id=response.headers.get(REQUEST_ID_HEADER),
                )
            if response.status_code >= 500:
                raise FalProviderError(
                    f"fal returned {response.status_code} for {model}"
                )
            if response.status_code >= 400:
                raise FalProviderError(
                    f"fal rejected submit ({response.status_code}): "
                    f"{response.text[:200]}"
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise FalProviderError("fal returned non-JSON body") from exc
            request_id = (
                data.get("request_id")
                or data.get("requestId")
                or data.get("id")
            )
            if not request_id:
                raise FalProviderError("fal response missing request_id")
            if self._recorder is not None:
                await self._recorder.accepted(call_id, request_id=str(request_id))
            return FalSubmitResult(
                request_id=str(request_id),
                status=(data.get("status") or "queued").lower(),
                audio_url=data.get("audio_url"),
                duration_seconds=data.get("duration_seconds"),
                raw=data,
            )
        finally:
            provider_var.reset(token)

    async def _sync_call(
        self,
        url: str,
        body: dict[str, Any],
        *,
        timeout_seconds: float,
        endpoint: str,
        stage: str,
        model: str | None,
        error_prefix: str,
    ) -> httpx.Response:
        """Sync-вызов fal.run с учётом исхода: строка пишется до запроса."""
        headers = await self._auth()
        call_id = (
            await self._recorder.begin(
                endpoint=endpoint, stage=stage, model=model, sync=True
            )
            if self._recorder is not None
            else None
        )
        try:
            resp = await self._client.post(
                url, json=body, timeout=timeout_seconds, headers=headers
            )
        except httpx.HTTPError as exc:
            await self._record_transport_error(call_id, exc)
            if isinstance(exc, httpx.TimeoutException):
                raise FalTimeout() from exc
            raise FalProviderError(
                f"{error_prefix}: {exc.__class__.__name__}: {exc}"
            ) from exc
        if self._recorder is not None:
            await self._recorder.finish(
                call_id,
                succeeded=resp.status_code < 400,
                status_code=resp.status_code,
                request_id=resp.headers.get(REQUEST_ID_HEADER),
            )
        return resp

    async def _record_transport_error(self, call_id, exc: httpx.HTTPError) -> None:
        """fal не ответил (таймаут, обрыв): исход вызова неизвестен."""
        if self._recorder is not None:
            await self._recorder.finish(
                call_id, succeeded=False, status_code=None, answered=False
            )

    # ---------- учёт себестоимости ----------

    async def fetch_request_outcome(
        self, *, endpoint: str, request_id: str
    ) -> FalRequestOutcome:
        """Исход queue-запроса для учёта: HTTP-код результата и выходной файл.

        В отличие от `fetch_status`, не сводит 429/5xx ответа fal к FAILED:
        временный сбой — исключение, вызывающий повторит позже.
        """
        auth = await self._auth()
        base = f"{self._base_url}/{endpoint.strip('/')}/requests/{request_id}"
        try:
            status_resp = await self._client.get(f"{base}/status", headers=auth)
        except httpx.HTTPError as exc:
            raise FalProviderError(
                f"fal status fetch failed: {exc.__class__.__name__}"
            ) from exc
        if status_resp.status_code == 404:
            return FalRequestOutcome(state="gone")
        if status_resp.status_code >= 400:
            raise FalProviderError(f"fal status returned {status_resp.status_code}")
        status = str(_json_object(status_resp).get("status") or "").upper()
        if status != "COMPLETED":
            return FalRequestOutcome(state="running")
        try:
            result_resp = await self._client.get(base, headers=auth)
        except httpx.HTTPError as exc:
            raise FalProviderError(
                f"fal result fetch failed: {exc.__class__.__name__}"
            ) from exc
        code = result_resp.status_code
        if code in {401, 403, 429}:
            raise FalProviderError(f"fal result returned {code}")
        if code == 404:
            # Результат истёк: исход по нему уже не узнать.
            return FalRequestOutcome(state="gone")
        if not 200 <= code < 300:
            return FalRequestOutcome(state="done", status_code=code)
        audio_url, duration = _audio_output(_json_object(result_resp))
        return FalRequestOutcome(
            state="done", status_code=code, audio_url=audio_url, duration_seconds=duration
        )

    async def billed_costs(
        self, *, request_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, Decimal] | None:
        """USD, списанные fal за каждый запрос (события биллинга).

        None — ключу нельзя читать биллинг: о списаниях ничего не известно.
        """
        key = self._billing_api_key or await self._effective_key()
        if not key:
            return None
        costs: dict[str, Decimal] = {}
        cursor: str | None = None
        for _ in range(_MAX_BILLING_PAGES):
            params: dict[str, str] = {
                "request_id": ",".join(request_ids),
                "start": _iso(start),
                "end": _iso(end),
                "limit": "1000",
            }
            if cursor:
                params["cursor"] = cursor
            try:
                response = await self._client.get(
                    f"{self._platform_base}/models/billing-events",
                    params=params,
                    headers={"Authorization": f"Key {key}"},
                )
            except httpx.HTTPError as exc:
                raise FalProviderError(
                    f"fal billing fetch failed: {exc.__class__.__name__}"
                ) from exc
            if response.status_code in {401, 403}:
                return None
            if not 200 <= response.status_code < 300:
                raise FalProviderError(
                    f"fal billing returned {response.status_code}"
                )
            data = _json_object(response)
            for event in data.get("billing_events") or []:
                amount = _event_cost(event)
                if amount is not None:
                    rid = str(event["request_id"])
                    costs[rid] = costs.get(rid, Decimal(0)) + amount
            next_cursor = data.get("next_cursor")
            cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
            if not cursor:
                return costs
        raise FalProviderError("fal billing returned too many pages")

    async def fetch_status(
        self, *, model: str, request_id: str
    ) -> FalStatusResult:
        """Polling fal queue API: GET /{model}/requests/{rid}/status.

        Если COMPLETED — дополнительно делает GET /{model}/requests/{rid}
        для получения результата (audio_url, duration_seconds, stems).
        """
        token = provider_var.set(self.PROVIDER_NAME)
        try:
            status_url = (
                f"{self._base_url}/{model}/requests/{request_id}/status"
            )
            auth = await self._auth()
            try:
                resp = await self._client.get(status_url, headers=auth)
            except httpx.TimeoutException as exc:
                raise FalTimeout() from exc
            except httpx.HTTPError as exc:
                raise FalProviderError(
                    f"fal status fetch failed: {exc.__class__.__name__}"
                ) from exc
            if resp.status_code == 404:
                # Job ещё не виден в очереди или истёк TTL
                return FalStatusResult(
                    request_id=request_id, status="IN_QUEUE", raw={}
                )
            if resp.status_code >= 400:
                raise FalProviderError(
                    f"fal status returned {resp.status_code}: {resp.text[:200]}"
                )
            data = resp.json()
            status = str(data.get("status") or "").upper()

            if status != "COMPLETED":
                return FalStatusResult(
                    request_id=request_id,
                    status=status or "IN_QUEUE",
                    raw=data,
                )

            # Забираем результат
            result_url = f"{self._base_url}/{model}/requests/{request_id}"
            try:
                result_resp = await self._client.get(result_url, headers=auth)
            except (httpx.TimeoutException, httpx.HTTPError) as exc:
                raise FalProviderError(
                    f"fal result fetch failed: {exc.__class__.__name__}"
                ) from exc
            if result_resp.status_code == 422:
                # fal приняла задачу в очередь, но при обработке отбросила
                # её как невалидную — это финальный failed.
                detail = result_resp.text[:300]
                return FalStatusResult(
                    request_id=request_id,
                    status="FAILED",
                    error_message=f"422 Unprocessable: {detail}",
                    raw={"status_code": 422, "body": detail},
                )
            if result_resp.status_code >= 400:
                return FalStatusResult(
                    request_id=request_id,
                    status="FAILED",
                    error_message=f"result {result_resp.status_code}: {result_resp.text[:200]}",
                    raw={},
                )
            result_data = result_resp.json()
            # Достаём audio_url из разных вариантов формата ответа
            audio_url = None
            duration = None
            stems = None
            # Возможные форматы: audio.url / audio_file.url (stable-audio) /
            # output.url / result.url / просто строка audio_url
            for key in ("audio", "audio_file", "audio_url", "output", "result"):
                v = result_data.get(key)
                if isinstance(v, dict):
                    audio_url = audio_url or v.get("url") or v.get("audio_url")
                    duration = duration or v.get("duration") or v.get("duration_seconds")
                elif isinstance(v, str):
                    audio_url = audio_url or v
            audio_url = audio_url or result_data.get("audio_url")
            duration = duration or result_data.get("duration_seconds")
            stems_field = result_data.get("stems")
            if isinstance(stems_field, dict):
                stems = stems_field

            return FalStatusResult(
                request_id=request_id,
                status="COMPLETED",
                audio_url=audio_url,
                duration_seconds=float(duration) if duration is not None else None,
                stems=stems,
                raw=result_data,
            )
        finally:
            provider_var.reset(token)


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise FalProviderError("fal returned non-JSON body") from exc
    if not isinstance(data, dict):
        raise FalProviderError("fal returned non-object JSON")
    return data


def _audio_output(result: dict[str, Any]) -> tuple[str | None, float | None]:
    audio_url: str | None = None
    duration: Any = None
    for key in ("audio", "audio_file", "audio_url", "output", "result"):
        value = result.get(key)
        if isinstance(value, dict):
            audio_url = audio_url or value.get("url") or value.get("audio_url")
            duration = duration or value.get("duration") or value.get("duration_seconds")
        elif isinstance(value, str):
            audio_url = audio_url or value
    duration = duration or result.get("duration_seconds")
    try:
        seconds = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        seconds = None
    return (audio_url if isinstance(audio_url, str) else None), seconds


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_cost(event: object) -> Decimal | None:
    """Сумма одного события биллинга после скидок."""
    if not isinstance(event, dict) or not isinstance(event.get("request_id"), str):
        return None
    nano = event.get("cost_estimate_nano_usd")
    total = event.get("cost_total")
    try:
        if isinstance(nano, int | float) and not isinstance(nano, bool):
            return Decimal(str(nano)) / _NANO_USD
        if isinstance(total, int | float) and not isinstance(total, bool):
            return Decimal(str(total))
    except InvalidOperation:
        return None
    return None
