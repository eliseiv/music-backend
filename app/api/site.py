"""Публичный сайт сервиса из CRM (admin API v1.12): GET/HEAD /, /privacy, /terms, /support.

До первого ``PUT /v1/admin/site`` все четыре страницы отвечают 404: прежнего контракта
«юридические документы» у инстанса не было.
"""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Request, Response

from app.crm import site
from app.crm.site_render import CSP, render_page

router = APIRouter(tags=["Сайт"])


async def _page(request: Request, page: str) -> Response:
    async with request.app.state.sessionmaker() as session:
        settings = await site.load_settings(session)
        if settings is None:
            raise HTTPException(status_code=404, detail="Site is not published")
        lang = request.query_params.get("lang")
        if lang not in settings.codes:
            lang = settings.default_language
        record = await site.load_page(session, page, lang)
    if record is None:
        raise HTTPException(status_code=404, detail="Site is not published")
    html = render_page(
        settings,
        record,
        base_url=request.app.state.settings.PUBLIC_BASE_URL.strip().rstrip("/"),
        year=dt.datetime.now(dt.UTC).year,
    ).encode()
    headers = {
        "X-Site-Sha256": record.sha256,
        "X-Site-Revision": settings.revision,
        "Content-Language": lang,
        "Cache-Control": "public, max-age=300",
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    media_type = "text/html; charset=utf-8"
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(html))
        return Response(b"", media_type=media_type, headers=headers)
    return Response(html, media_type=media_type, headers=headers)


@router.get("/", summary="Сайт сервиса: главная")
@router.head("/", include_in_schema=False)
async def home(request: Request) -> Response:
    return await _page(request, "home")


@router.get("/privacy", summary="Политика конфиденциальности")
@router.head("/privacy", include_in_schema=False)
async def privacy(request: Request) -> Response:
    return await _page(request, "privacy")


@router.get("/terms", summary="Условия использования")
@router.head("/terms", include_in_schema=False)
async def terms(request: Request) -> Response:
    return await _page(request, "terms")


@router.get("/support", summary="Поддержка")
@router.head("/support", include_in_schema=False)
async def support(request: Request) -> Response:
    return await _page(request, "support")
