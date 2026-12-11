"""HTTP-двойник fal для `FalAiProvider` (httpx.MockTransport).

Отвечает на queue-, sync- и platform-запросы и запоминает их, чтобы тесты
проверяли реальный клиент вместе с учётом себестоимости.
"""
from __future__ import annotations

import json
from typing import Any

import httpx


class MockFal:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.submitted: list[dict[str, Any]] = []
        # request_id -> ("COMPLETED" | "IN_PROGRESS" | 404, http_code результата, тело)
        self.outcomes: dict[str, tuple[Any, int, dict[str, Any]]] = {}
        self.submit_status = 200
        self.llm_status = 200
        self.llm_error: Exception | None = None
        self.billing_status = 200
        self.billing_events: list[dict[str, Any]] = []
        self.billing_queries: list[dict[str, str]] = []
        self._seq = 0

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def complete(
        self, request_id: str, *, code: int = 200, body: dict[str, Any] | None = None
    ) -> None:
        self.outcomes[request_id] = ("COMPLETED", code, body or {})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "api.fal.ai":
            return self._billing(request)
        if host == "fal.run":
            if path.endswith("/any-llm"):
                if self.llm_error is not None:
                    raise self.llm_error
                if self.llm_status >= 400:
                    return httpx.Response(self.llm_status, json={"detail": "nope"})
                self._seq += 1
                return httpx.Response(
                    200,
                    json={"output": "Line one\nLine two\nLine three"},
                    headers={"x-fal-request-id": f"sync-{self._seq}"},
                )
            if path.endswith("/voice-clone"):
                self._seq += 1
                return httpx.Response(
                    200,
                    json={"custom_voice_id": "voice-1"},
                    headers={"x-fal-request-id": f"sync-{self._seq}"},
                )
        if host == "queue.fal.run":
            if request.method == "POST":
                if self.submit_status >= 400:
                    return httpx.Response(self.submit_status, json={"detail": "nope"})
                self._seq += 1
                request_id = f"req-{self._seq}"
                self.submitted.append(
                    {
                        "request_id": request_id,
                        "model": path.strip("/"),
                        "payload": json.loads(request.content),
                    }
                )
                return httpx.Response(
                    200, json={"request_id": request_id, "status": "IN_QUEUE"}
                )
            parts = path.strip("/").split("/")
            if parts[-1] == "status":
                state = self.outcomes.get(parts[-2], ("IN_PROGRESS", 0, {}))[0]
                if state == 404:
                    return httpx.Response(404, json={"detail": "not found"})
                return httpx.Response(200, json={"status": state})
            _, code, body = self.outcomes[parts[-1]]
            return httpx.Response(code, json=body)
        return httpx.Response(404, json={"detail": f"unexpected {request.url}"})

    def _billing(self, request: httpx.Request) -> httpx.Response:
        self.billing_queries.append(dict(request.url.params))
        if self.billing_status != 200:
            return httpx.Response(self.billing_status, json={"detail": "forbidden"})
        wanted = set(request.url.params.get("request_id", "").split(","))
        return httpx.Response(
            200,
            json={
                "billing_events": [
                    e for e in self.billing_events if e["request_id"] in wanted
                ],
                "next_cursor": None,
                "has_more": False,
            },
        )
