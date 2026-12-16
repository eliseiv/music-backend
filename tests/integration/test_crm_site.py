"""Service site (admin API v1.12) against real PostgreSQL: storage, revisions, public pages."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crm import site
from app.crm.site import page_sha256
from app.main import create_app
from tests.conftest import ADMIN_HEADERS as H
from tests.conftest import ADMIN_PREFIX as P
from tests.support.site_bodies import find, site_body

ISO_Z = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")
PATHS = {"home": "/", "privacy": "/privacy", "terms": "/terms", "support": "/support"}
SETTINGS = {"app_name": "Moviraq Pro", "support_email": "help@example.org"}
CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)


async def put_site(client: AsyncClient, body: dict[str, Any], **headers: str) -> Any:
    return await client.put(P + "/site", json=body, headers={**H, **headers})


async def put_raw(client: AsyncClient, path: str, content: Any) -> Any:
    return await client.put(
        P + path, content=content, headers={**H, "Content-Type": "application/json"}
    )


def digest(body: dict[str, Any], page: str, lang: str = "en") -> str:
    item = find(body, page, lang)
    return page_sha256(item["title"], item["content"], item["effective_date"])


@pytest.fixture
def site_client(settings, engine, fake_fal, _truncate_music) -> Callable[[str], Any]:
    """An application with its own ``PUBLIC_BASE_URL``."""

    @asynccontextmanager
    async def make(public_base_url: str) -> AsyncIterator[AsyncClient]:
        app = create_app(
            settings.model_copy(update={"PUBLIC_BASE_URL": public_base_url}),
            fal_factory=lambda _s: fake_fal,
            sessionmaker=async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession),
            engine=engine,
        )
        async with LifespanManager(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client

    return make


# --- Admin API --------------------------------------------------------------------------------


async def test_site_endpoints_require_the_admin_key(app_client: AsyncClient) -> None:
    for headers in ({}, {"X-Admin-Token": "test-admin-key"}, {"X-Admin-Key": "wrong"}):
        assert (await app_client.get(P + "/site", headers=headers)).status_code == 401
        response = await app_client.put(P + "/site", json=site_body(), headers=headers)
        assert response.status_code == 401
        settings = await app_client.put(P + "/site/settings", json=SETTINGS, headers=headers)
        assert settings.status_code == 401


async def test_capabilities_announce_service_site(app_client: AsyncClient) -> None:
    features = (await app_client.get(P + "/capabilities", headers=H)).json()["features"]
    assert "service_site" in features


async def test_site_lifecycle(app_client: AsyncClient, db_session: AsyncSession) -> None:
    empty = await app_client.get(P + "/site", headers=H)
    assert empty.status_code == 200
    assert empty.json() == {"revision": None, "updated_at": None, "settings": None, "pages": []}

    body = site_body(("en", "de"))
    # Stored and returned as sent, without normalisation.
    body["support_email"] = "Support.Team@Example.COM"
    first = await put_site(app_client, body)
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    saved = first.json()
    assert set(saved) == {"revision", "updated_at", "pages"}
    assert isinstance(saved["revision"], str) and 0 < len(saved["revision"]) <= 64
    assert ISO_Z.fullmatch(saved["updated_at"])
    assert [set(p) for p in saved["pages"]] == [{"page", "lang", "sha256", "public_url"}] * 8
    for item in saved["pages"]:
        assert item["sha256"] == digest(body, item["page"], item["lang"])
        assert re.fullmatch(r"[0-9a-f]{64}", item["sha256"])

    state = (await app_client.get(P + "/site", headers=H)).json()
    assert state == {
        "revision": saved["revision"],
        "updated_at": saved["updated_at"],
        "settings": {
            "app_name": "Moviraq",
            "support_email": "Support.Team@Example.COM",
            "default_language": "en",
            "languages": ["en", "de"],
        },
        "pages": [{k: p[k] for k in ("page", "lang", "sha256")} for p in saved["pages"]],
    }

    # Idempotent: the same body keeps revision and updated_at and writes nothing.
    repeat = await put_site(app_client, body)
    assert repeat.json() == saved
    trail = "SELECT count(*) FROM crm_changes WHERE resource='site'"
    assert await db_session.scalar(text(trail)) == 1

    find(body, "terms")["content"] = "## 1. Terms v2"
    changed = (await put_site(app_client, body)).json()
    assert changed["revision"] != saved["revision"]
    assert changed["updated_at"] != saved["updated_at"]
    terms = next(p for p in changed["pages"] if (p["page"], p["lang"]) == ("terms", "en"))
    assert terms["sha256"] == digest(body, "terms")
    assert await db_session.scalar(text(trail)) == 2
    # The journal keeps revisions and digests, never the texts.
    values = (await db_session.execute(text("SELECT value::text FROM crm_changes"))).scalars().all()
    assert values and not any("Terms v2" in value or "Moviraq" in value for value in values)


async def test_revision_a_b_a(app_client: AsyncClient) -> None:
    a = site_body()
    b = site_body()
    find(b, "privacy")["content"] = "## Changed"
    first = (await put_site(app_client, a)).json()["revision"]
    second = (await put_site(app_client, b)).json()["revision"]
    third = (await put_site(app_client, a)).json()["revision"]
    assert second != first and third != second
    # Returning to A may give A's revision back (content-addressed) — the contract allows it.
    assert isinstance(third, str) and 0 < len(third) <= 64


async def test_invalid_put_keeps_the_previous_site(app_client: AsyncClient) -> None:
    body = site_body()
    saved = (await put_site(app_client, body)).json()
    find(body, "privacy")["content"] = "contains \x00 NUL"
    rejected = await put_site(app_client, body)
    assert rejected.status_code == 422 and "U+0000" in rejected.json()["detail"]
    find(body, "privacy")["content"] = "ok"
    find(body, "home")["content"]["cta"] = {"label": "Get", "url": "http://apps.apple.com/x"}
    assert (await put_site(app_client, body)).status_code == 422
    assert (await app_client.get(P + "/site", headers=H)).json()["revision"] == saved["revision"]


def _body_text() -> str:
    return json.dumps(site_body())


STRICT_JSON = {
    "duplicate key": lambda s: s.replace(
        '"app_name": "Moviraq"', '"app_name": "A", "app_name": "B"'
    ),
    "NaN": lambda s: s.replace('"app_name": "Moviraq"', '"app_name": NaN'),
    "Infinity": lambda s: s.replace('"app_name": "Moviraq"', '"app_name": Infinity'),
    "lone surrogate": lambda s: s.replace('"app_name": "Moviraq"', '"app_name": "\\ud800"'),
    "U+0000": lambda s: s.replace('"title": "Moviraq"', '"title": "a\\u0000"'),
    "unknown top-level key": lambda s: '{"theme": "dark", ' + s[1:],
    "unknown hero key": lambda s: s.replace('"hero": {', '"hero": {"image": "x", '),
    "missing cta": lambda s: s.replace('"cta": {', '"cta_": {'),
    "missing effective_date": lambda s: s.replace('"effective_date": null, ', "", 1),
    # Regressions: parser limits and an undecodable key must be 422, never 500.
    # Far past the recursion limit, yet under SETTINGS_BODY_LIMIT so it reaches the parser.
    "deep nesting": lambda s: "[" * 50_000,
    "5000-digit integer": lambda s: s.replace(
        '"app_name": "Moviraq"', '"app_name": 1' + "0" * 5000
    ),
    "unknown surrogate key": lambda s: '{"\\ud800": 1, ' + s[1:],
    "unknown surrogate key in hero": lambda s: s.replace('"hero": {', '"hero": {"\\ud800": 1, '),
}


@pytest.mark.parametrize("case", sorted(STRICT_JSON))
async def test_strict_json_is_422(app_client: AsyncClient, case: str) -> None:
    source = _body_text()
    payload = STRICT_JSON[case](source)
    assert payload != source
    response = await put_raw(app_client, "/site", payload.encode())
    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], str) and response.json()["detail"]


@pytest.mark.parametrize("case", ["deep nesting", "5000-digit integer", "unknown surrogate key"])
async def test_strict_json_settings_is_422(app_client: AsyncClient, case: str) -> None:
    source = json.dumps({"app_name": "Moviraq", "support_email": "a@example.com"})
    payload = STRICT_JSON[case](source)
    assert len(payload.encode()) <= site.SETTINGS_BODY_LIMIT
    await put_site(app_client, site_body())
    response = await put_raw(app_client, "/site/settings", payload.encode())
    assert response.status_code == 422, response.text


async def test_admin_actor_longer_than_255_is_400(
    app_client: AsyncClient, db_session: AsyncSession
) -> None:
    too_long = {"X-Admin-Actor": "a" * 256}
    assert (await put_site(app_client, site_body(), **too_long)).status_code == 400
    settings = await app_client.put(P + "/site/settings", json=SETTINGS, headers={**H, **too_long})
    assert settings.status_code == 400
    assert (await app_client.get(P + "/site", headers=H)).json()["revision"] is None

    actor = "b" * 255
    assert (await put_site(app_client, site_body(), **{"X-Admin-Actor": actor})).status_code == 200
    stored = await db_session.scalar(text("SELECT updated_by FROM crm_site"))
    trail = await db_session.scalar(text("SELECT actor FROM crm_changes WHERE resource='site'"))
    assert stored == trail == actor


# --- Body limits ------------------------------------------------------------------------------


async def _stream(total: int, chunk: int = 1024 * 1024) -> AsyncIterator[bytes]:
    while total > 0:
        size = min(chunk, total)
        total -= size
        yield b" " * size


async def test_put_site_body_limit(app_client: AsyncClient) -> None:
    limit = site.BODY_LIMIT
    assert limit == 4 * 1024 * 1024
    over = await put_raw(app_client, "/site", b" " * (limit + 1))
    assert over.status_code == 413
    # No Content-Length: the stream itself is counted.
    chunked = await put_raw(app_client, "/site", _stream(limit + 1))
    assert chunked.status_code == 413
    # Exactly at the limit the body reaches validation.
    at_limit = await put_raw(app_client, "/site", b" " * limit)
    assert at_limit.status_code == 422


async def test_put_site_accepts_a_large_valid_body(app_client: AsyncClient) -> None:
    codes = [chr(97 + i) * 2 for i in range(10)]
    body = site_body()
    body["languages"] = [
        {**body["languages"][0], "code": code, "name": code.upper()} for code in codes
    ]
    body["default_language"] = "aa"
    template = body["pages"]
    body["pages"] = [{**page, "lang": code} for code in codes for page in template]
    for page in body["pages"]:
        if page["page"] != "home":
            page["content"] = "✨" * 20000
    raw = json.dumps(body, ensure_ascii=False).encode()
    assert 1024 * 1024 < len(raw) < site.BODY_LIMIT
    response = await put_raw(app_client, "/site", raw)
    assert response.status_code == 200, response.text
    assert len(response.json()["pages"]) == 40


async def test_put_site_settings_body_limit(app_client: AsyncClient) -> None:
    await put_site(app_client, site_body())
    limit = site.SETTINGS_BODY_LIMIT
    assert limit == 64 * 1024
    assert (await put_raw(app_client, "/site/settings", b" " * (limit + 1))).status_code == 413
    chunked = await put_raw(app_client, "/site/settings", _stream(limit + 1, 16 * 1024))
    assert chunked.status_code == 413
    assert (await put_raw(app_client, "/site/settings", b" " * limit)).status_code == 422
    # The 4 MiB raise is point-wise: a body the site path accepts is too big for settings.
    padded = json.dumps({**SETTINGS, "x": "a" * limit}).encode()
    assert (await put_raw(app_client, "/site/settings", padded)).status_code == 413


# --- Languages and settings -------------------------------------------------------------------


async def test_language_removed_with_its_pages(
    app_client: AsyncClient, db_session: AsyncSession
) -> None:
    await put_site(app_client, site_body(("en", "de")))
    assert (await app_client.get("/privacy?lang=de")).headers["content-language"] == "de"
    only_english = await put_site(app_client, site_body(("en",)))
    assert [p["lang"] for p in only_english.json()["pages"]] == ["en"] * 4
    state = (await app_client.get(P + "/site", headers=H)).json()
    assert state["settings"]["languages"] == ["en"]
    assert {p["lang"] for p in state["pages"]} == {"en"}
    assert await db_session.scalar(text("SELECT count(*) FROM crm_site_pages")) == 4
    fallback = await app_client.get("/privacy?lang=de")
    assert fallback.headers["content-language"] == "en"
    assert 'class="langs"' not in fallback.text


async def test_settings_change_name_and_email(app_client: AsyncClient) -> None:
    early = await app_client.put(P + "/site/settings", json=SETTINGS, headers=H)
    assert early.status_code == 409 and isinstance(early.json()["detail"], str)
    assert (await app_client.get(P + "/site", headers=H)).json()["settings"] is None

    saved = (await put_site(app_client, site_body())).json()
    response = await app_client.put(P + "/site/settings", json=SETTINGS, headers=H)
    assert response.status_code == 200, response.text
    changed = response.json()
    assert set(changed) == {"revision", "updated_at"}
    assert ISO_Z.fullmatch(changed["updated_at"])
    assert changed["revision"] != saved["revision"]
    assert changed["updated_at"] != saved["updated_at"]
    state = (await app_client.get(P + "/site", headers=H)).json()
    assert state["revision"] == changed["revision"]
    assert state["settings"]["app_name"] == "Moviraq Pro"
    assert state["settings"]["support_email"] == "help@example.org"
    # Page fingerprints do not depend on the name or the email.
    assert [p["sha256"] for p in state["pages"]] == [p["sha256"] for p in saved["pages"]]
    again = await app_client.put(P + "/site/settings", json=SETTINGS, headers=H)
    assert again.json() == changed

    support = await app_client.get("/support")
    assert support.headers["x-site-revision"] == changed["revision"]
    assert '<a href="mailto:help@example.org">help@example.org</a>' in support.text
    assert "Moviraq Pro" in support.text and "support@example.com" not in support.text

    invalid = await app_client.put(
        P + "/site/settings", json={"app_name": "X", "support_email": "nope"}, headers=H
    )
    assert invalid.status_code == 422 and invalid.json()["detail"].startswith("support_email")
    extra = await app_client.put(
        P + "/site/settings", json={**SETTINGS, "default_language": "en"}, headers=H
    )
    assert extra.status_code == 422


# --- Public pages -----------------------------------------------------------------------------


async def test_pages_are_404_before_publication(app_client: AsyncClient) -> None:
    # This instance never had the v1.9 legal documents: everything is 404 until PUT /site.
    for path in PATHS.values():
        assert (await app_client.get(path)).status_code == 404
        assert (await app_client.head(path)).status_code == 404
        assert (await app_client.get(path, params={"lang": "en"})).status_code == 404


async def test_public_pages(app_client: AsyncClient) -> None:
    body = site_body(("en", "de"), default="de")
    saved = (await put_site(app_client, body)).json()
    for page, path in PATHS.items():
        response = await app_client.get(path, params={"v": saved["revision"]})
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["x-site-sha256"] == digest(body, page, "de")
        assert response.headers["x-site-revision"] == saved["revision"]
        assert response.headers["content-language"] == "de"
        assert response.headers["cache-control"] == "public, max-age=300"
        assert response.headers["content-security-policy"] == CSP
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert '<html lang="de">' in response.text
        english = await app_client.get(path, params={"lang": "en"})
        assert english.headers["x-site-sha256"] == digest(body, page, "en")
        assert english.headers["content-language"] == "en"
        head = await app_client.head(path)
        assert head.status_code == 200 and head.content == b""
        assert head.headers["x-site-sha256"] == response.headers["x-site-sha256"]
        assert head.headers["content-length"] == str(len(response.content))
    for unknown in ("fr", "DE", "", "de-DE", "<x>"):
        response = await app_client.get("/terms", params={"lang": unknown})
        assert response.headers["content-language"] == "de"


async def test_language_switcher(app_client: AsyncClient) -> None:
    await put_site(app_client, site_body(("en", "de")))
    html = (await app_client.get("/terms?lang=de")).text
    switcher = html.split('<nav class="langs"')[1].split("</nav>")[0]
    assert '<a href="/terms?lang=en" hreflang="en" lang="en">English</a>' in switcher
    assert (
        '<a href="/terms?lang=de" hreflang="de" lang="de" aria-current="true">Deutsch</a>'
        in switcher
    )
    await put_site(app_client, site_body())
    assert 'class="langs"' not in (await app_client.get("/terms")).text


async def test_stored_values_are_escaped(app_client: AsyncClient) -> None:
    payload = '<script>alert("x")</script>'
    escaped = "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;"
    body = site_body(("en", "de"))
    body["app_name"] = payload
    for language in body["languages"]:
        language["name"] = payload
        language["labels"]["nav_home"] = payload
    home = find(body, "home")
    home["title"] = payload
    home["content"]["hero"] = {"title": payload, "subtitle": payload}
    home["content"]["steps"] = [{"title": payload, "text": payload}]
    home["content"]["features"] = [{"title": payload, "text": payload}]
    home["content"]["faq"] = [{"question": payload, "answer": payload}]
    find(body, "support")["content"] = (
        f"{payload} {{{{support_email}}}} [x](javascript:alert(1)) [d](data:text/html,x) "
        "[h](https:example.com) ![alt text](https://e.test/i.png) "
        "[{{support_email}}](https://e.test/) `{{support_email}}`"
    )
    assert (await put_site(app_client, body)).status_code == 200
    for path in ("/", "/support"):
        html = (await app_client.get(path)).text
        assert "<script" not in html and "javascript:" not in html and "<img" not in html
        assert escaped in html
    assert f"<title>{escaped} — {escaped}</title>" in (await app_client.get("/")).text
    support = (await app_client.get("/support")).text
    assert '<a href="mailto:support@example.com">support@example.com</a>' in support
    assert "data:text" not in support and 'href="https:example.com"' not in support
    assert " x d h alt text " in support
    assert ">{{support_email}}</a>" in support and "<code>{{support_email}}</code>" in support


async def test_footer_labels_are_nav_labels(app_client: AsyncClient) -> None:
    body = site_body()
    labels = body["languages"][0]["labels"]
    labels.update(nav_privacy="Datenschutz", nav_terms="AGB", nav_support="Hilfe")
    await put_site(app_client, body)
    footer = (await app_client.get("/")).text.split("<footer")[1]
    assert '<a href="/privacy?lang=en">Datenschutz</a>' in footer
    assert '<a href="/terms?lang=en">AGB</a>' in footer
    assert '<a href="/support?lang=en">Hilfe</a>' in footer


async def test_hreflang_and_public_url_from_public_base_url(site_client) -> None:
    body = site_body(("en", "de"))
    async with site_client("https://api.example.test/") as client:
        saved = (await put_site(client, body)).json()
        assert [p["public_url"] for p in saved["pages"]][:4] == [
            "https://api.example.test/?lang=en",
            "https://api.example.test/privacy?lang=en",
            "https://api.example.test/terms?lang=en",
            "https://api.example.test/support?lang=en",
        ]
        html = (await client.get("/privacy", headers={"Host": "evil.test"})).text
        for code in ("en", "de"):
            assert (
                f'<link rel="alternate" hreflang="{code}" '
                f'href="https://api.example.test/privacy?lang={code}">'
            ) in html
        assert "evil.test" not in html


async def test_hreflang_is_relative_without_public_base_url(site_client) -> None:
    async with site_client("") as client:
        saved = (await put_site(client, site_body(("en", "de")))).json()
        # The response URL falls back to the request host; the page itself never uses it.
        assert saved["pages"][0]["public_url"] == "https://test/?lang=en"
        html = (await client.get("/terms", headers={"Host": "evil.test"})).text
        assert '<link rel="alternate" hreflang="en" href="/terms?lang=en">' in html
        assert '<link rel="alternate" hreflang="de" href="/terms?lang=de">' in html
        assert "evil.test" not in html
