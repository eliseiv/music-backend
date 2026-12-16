"""CRM Admin API (Broad CRM contract v1 + economics, daily costs, credentials, service site).

Префикс `/v1/admin`, авторизация — заголовок `X-Admin-Key` (= `ADMIN_API_KEY`).
Ошибки отдаются как `{"detail": ...}`, а не конвертом мобильного API.
"""
from __future__ import annotations

import hmac
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field

from app.api.errors import APIError
from app.crm import site
from app.crm.credentials import CredentialService
from app.crm.service import (
    PRODUCT_TOKENS_MAX,
    TARIFF_DECIMAL_PLACES,
    TARIFF_TOKENS_MAX,
    CrmAdminService,
)

crm_scheme = APIKeyHeader(
    name="X-Admin-Key",
    scheme_name="crmAdminKey",
    auto_error=False,
    description="Ключ CRM Admin API (ADMIN_API_KEY из .env)",
)


async def require_crm_admin(
    request: Request, key: Annotated[str | None, Depends(crm_scheme)]
) -> None:
    expected = request.app.state.settings.ADMIN_API_KEY
    # Пустой секрет на инстансе — отказ всем, а не «пускать без ключа».
    if not expected or not key or not hmac.compare_digest(
        key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid admin key")


class CrmRoute(APIRoute):
    def get_route_handler(self) -> Callable[..., Any]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except APIError as exc:
                raise HTTPException(
                    status_code=exc.http_status, detail=exc.message
                ) from exc
            except RequestValidationError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid request parameters"
                ) from exc
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


router = APIRouter(
    prefix="/admin",
    tags=["CRM Admin"],
    dependencies=[Depends(require_crm_admin)],
    route_class=CrmRoute,
)

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Actor = Annotated[str | None, Header(alias="X-Admin-Actor", max_length=255)]


def get_crm_service(request: Request) -> CrmAdminService:
    return CrmAdminService(request.app.state.sessionmaker, request.app.state.settings)


def get_credential_service(request: Request) -> CredentialService:
    return request.app.state.credential_service


Service = Annotated[CrmAdminService, Depends(get_crm_service)]
Credentials = Annotated[CredentialService, Depends(get_credential_service)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductCreate(StrictModel):
    product_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    purchase_kind: Literal["subscription", "one_time"]
    tokens: int = Field(strict=True)
    avatar_tokens: int | None = None
    is_default: bool | None = None


class ProductPatch(StrictModel):
    tokens: int | None = Field(default=None, strict=True)
    avatar_tokens: int | None = None
    archived: bool | None = Field(default=None, strict=True)
    is_default: bool | None = None
    if_updated_at: datetime | None = None


class TariffPatch(StrictModel):
    tokens: float = Field(ge=0, le=TARIFF_TOKENS_MAX, allow_inf_nan=False)
    if_updated_at: datetime | None = None


class SettingPatch(StrictModel):
    value: Any = Field(...)
    if_updated_at: datetime | None = None


class CredentialPatch(StrictModel):
    value: str | None = Field(...)


class TokenAdjustment(StrictModel):
    amount: int = Field(ge=-1_000_000_000, le=1_000_000_000, strict=True)


class SubscriptionGrant(StrictModel):
    product_id: str = Field(min_length=1, max_length=255)
    expires_in_days: int = Field(gt=0, le=3660, strict=True)
    grant_id: str = Field(min_length=1, max_length=255)


@router.get("/capabilities", summary="Возможности инстанса")
async def capabilities(request: Request, credentials: Credentials) -> dict[str, Any]:
    # Только то, что инстанс действительно исполняет: CRM включает свои
    # контролы по этому списку.
    features = [
        "products.read",
        "products.write_tokens",
        "products.write_archived",
        "products.create",
        "products.delete",
        "pricing.read",
        "pricing.write_tokens",
        "settings.write",
        "requests.costs",
        "credentials.read",
        "service_site",
    ]
    if credentials.writable:
        features.append("credentials.write")
    if await request.app.state.analytics_relay.advertised(request.app.router.routes):
        features.append("analytics_relay")
    return {
        "contract_version": 1,
        "features": features,
        "limits": {
            "product_tokens_max": PRODUCT_TOKENS_MAX,
            "tariff_tokens_max": TARIFF_TOKENS_MAX,
            "tariff_decimal_places": TARIFF_DECIMAL_PLACES,
        },
        "cache_effective_after_seconds": 0,
    }


@router.get("/users", summary="Пользователи")
async def list_users(
    service: Service,
    limit: Limit = 100,
    offset: Offset = 0,
    search: Annotated[str | None, Query(max_length=255)] = None,
    date_from: str | None = None,
    date_to: str | None = None,
    is_paid: bool | None = None,
) -> dict[str, Any]:
    return await service.list_users(
        limit=limit,
        offset=offset,
        search=search,
        date_from=date_from,
        date_to=date_to,
        is_paid=is_paid,
    )


@router.get("/stats", summary="Сводка по пользователям")
async def stats(
    service: Service, date_from: str | None = None, date_to: str | None = None
) -> dict[str, Any]:
    return await service.stats(date_from=date_from, date_to=date_to)


@router.get("/users/{user_id}", summary="Карточка пользователя")
async def get_user(user_id: UUID, service: Service) -> dict[str, Any]:
    return await service.get_user(user_id)


@router.get("/users/{user_id}/payments", summary="Платежи пользователя")
async def list_payments(
    user_id: UUID, service: Service, limit: Limit = 100, offset: Offset = 0
) -> dict[str, Any]:
    return await service.list_payments(user_id, limit=limit, offset=offset)


@router.get("/users/{user_id}/requests", summary="Генерации пользователя")
async def list_requests(
    user_id: UUID, service: Service, limit: Limit = 100, offset: Offset = 0
) -> dict[str, Any]:
    return await service.list_requests(user_id, limit=limit, offset=offset)


@router.post("/users/{user_id}/tokens", summary="Начислить или списать токены")
async def adjust_tokens(
    user_id: UUID, body: TokenAdjustment, service: Service
) -> dict[str, Any]:
    return await service.adjust_tokens(user_id, body.amount)


@router.post("/users/{user_id}/subscription", summary="Выдать подписку")
async def grant_subscription(
    user_id: UUID, body: SubscriptionGrant, service: Service
) -> dict[str, Any]:
    return await service.grant_subscription(
        user_id,
        product_id=body.product_id,
        expires_in_days=body.expires_in_days,
        grant_id=body.grant_id,
    )


@router.get("/products", summary="Каталог продуктов")
async def list_products(
    service: Service, scope: Literal["grantable", "all"] = "grantable"
) -> dict[str, Any]:
    return await service.list_products(scope=scope)


@router.post("/products", status_code=201, summary="Создать продукт")
async def create_product(
    body: ProductCreate, service: Service, actor: Actor = None
) -> dict[str, Any]:
    return await service.create_product(body.model_dump(), actor)


@router.patch("/products/{product_id}", summary="Изменить продукт")
async def update_product(
    product_id: str, body: ProductPatch, service: Service, actor: Actor = None
) -> dict[str, Any]:
    return await service.update_product(
        product_id, body.model_dump(exclude_unset=True), actor
    )


@router.delete("/products/{product_id}", status_code=204, summary="Удалить продукт")
async def delete_product(
    product_id: str, service: Service, actor: Actor = None
) -> Response:
    await service.delete_product(product_id, actor)
    return Response(status_code=204)


@router.get("/pricing", summary="Тарифы списания")
async def list_pricing(service: Service) -> dict[str, Any]:
    return await service.list_pricing()


@router.patch("/pricing/{tariff_id:path}", summary="Изменить тариф")
async def update_pricing(
    tariff_id: str, body: TariffPatch, service: Service, actor: Actor = None
) -> dict[str, Any]:
    return await service.update_pricing(tariff_id, body.model_dump(), actor)


@router.get("/settings", summary="Настройки инстанса")
async def list_settings(service: Service) -> dict[str, Any]:
    return await service.list_settings()


@router.patch("/settings/{setting_id}", summary="Изменить настройку")
async def update_setting(
    setting_id: str, body: SettingPatch, service: Service, actor: Actor = None
) -> dict[str, Any]:
    return await service.update_setting(setting_id, body.model_dump(), actor)


@router.get("/credentials", summary="Креденшлы инстанса")
async def list_credentials(credentials: Credentials) -> dict[str, Any]:
    return {"items": await credentials.list_items()}


@router.patch("/credentials/{credential_id}", summary="Записать креденшл")
async def update_credential(
    credential_id: str, body: CredentialPatch, credentials: Credentials, actor: Actor = None
) -> dict[str, Any]:
    return await credentials.update(
        credential_id=credential_id, value=body.value, actor=actor
    )


@router.get("/costs/daily", summary="Расход на провайдеров по дням")
async def daily_costs(
    service: Service,
    date_from: str,
    date_to: str,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    offset: Offset = 0,
) -> dict[str, Any]:
    return await service.daily_costs(
        date_from=date_from, date_to=date_to, limit=limit, offset=offset
    )


async def _body(request: Request, limit: int) -> bytes:
    """Тело, подсчитанное по мере чтения: у chunked-запроса нет Content-Length."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Request body exceeds limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _public_base(request: Request) -> str:
    base = request.app.state.settings.PUBLIC_BASE_URL.strip().rstrip("/")
    return base or f"https://{request.url.netloc}"


_SITE_BODY = {"requestBody": {"required": True, "content": {"application/json": {}}}}


@router.get("/site", summary="Сайт сервиса: ревизия и отпечатки страниц")
async def get_site(request: Request) -> dict[str, Any]:
    async with request.app.state.sessionmaker() as session:
        return await site.state(session)


@router.put("/site", summary="Опубликовать сайт сервиса", openapi_extra=_SITE_BODY)
async def put_site(request: Request, actor: Actor = None) -> dict[str, Any]:
    try:
        parsed = site.parse_site(await _body(request, site.BODY_LIMIT))
    except site.SiteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with request.app.state.sessionmaker() as session, session.begin():
        saved = await site.put(session, parsed, actor)
    base = _public_base(request)
    return {
        "revision": saved.revision,
        "updated_at": site.iso(saved.updated_at),
        "pages": [
            {
                "page": page.page,
                "lang": page.lang,
                "sha256": page.sha256,
                "public_url": base + site.public_path(page.page, page.lang),
            }
            for page in parsed.pages
        ],
    }


@router.put(
    "/site/settings",
    summary="Сменить название и email поддержки сайта",
    openapi_extra=_SITE_BODY,
)
async def put_site_settings(request: Request, actor: Actor = None) -> dict[str, Any]:
    try:
        app_name, support_email = site.parse_settings(
            await _body(request, site.SETTINGS_BODY_LIMIT)
        )
    except site.SiteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with request.app.state.sessionmaker() as session, session.begin():
        saved = await site.put_settings(session, app_name, support_email, actor)
    if saved is None:
        raise HTTPException(status_code=409, detail="Site is not published yet")
    return {"revision": saved.revision, "updated_at": site.iso(saved.updated_at)}
