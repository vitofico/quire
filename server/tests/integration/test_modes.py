"""Mode-gated router mounting tests.

Verifies that QUINIO_SERVER_PROGRESS_ENABLED / QUINIO_SERVER_AI_ENABLED correctly
include or exclude the per-domain routers while keeping /health and /readyz
always mounted.
"""

from __future__ import annotations

import base64

from httpx import ASGITransport, AsyncClient


def _basic_header(user: str, password: str = "x") -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _build_app(
    managed_app_factory, monkeypatch, postgres_url: str, *, progress_enabled: bool, ai_enabled: bool
):
    """Build a fresh app with the given mode flags."""
    monkeypatch.setenv("QUINIO_SERVER_DATABASE_URL", postgres_url)
    monkeypatch.setenv("QUINIO_SERVER_CWA_BASE_URL", "http://test-cwa")
    monkeypatch.setenv("QUINIO_SERVER_PROGRESS_ENABLED", "true" if progress_enabled else "false")
    monkeypatch.setenv("QUINIO_SERVER_AI_ENABLED", "true" if ai_enabled else "false")
    from quinio_server.config import get_settings

    get_settings.cache_clear()
    return managed_app_factory()


async def _assert_health(client, modes):
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["modes"] == modes
    assert body["ready"] is True
    assert isinstance(body["warnings"], list)


async def test_full_mode_mounts_everything(
    managed_app_factory, monkeypatch, postgres_url: str, alembic_upgrade
):
    app = _build_app(
        managed_app_factory, monkeypatch, postgres_url, progress_enabled=True, ai_enabled=True
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _assert_health(c, ["progress", "ai"])
        assert (await c.get("/sync/v1/healthz")).status_code == 404

        # Progress router mounted: any response other than 404 confirms routing.
        prog = await c.get("/sync/v1/progress", headers=_basic_header("alice"))
        assert prog.status_code != 404

        # Library router also rides on the progress gate.
        lib = await c.get("/library/v1/items", headers=_basic_header("alice"))
        assert lib.status_code != 404

        # PR9 stats endpoint is part of the same router.
        stats = await c.get("/library/v1/stats", headers=_basic_header("alice"))
        assert stats.status_code != 404

        assert (await c.get("/sync/v1/highlights")).status_code != 404

        # AI router mounted: any response other than 404 confirms routing.
        ai = await c.get("/ai/v1/config", headers=_basic_header("alice"))
        assert ai.status_code != 404


async def test_sync_only_mode_excludes_ai(
    managed_app_factory, monkeypatch, postgres_url: str, alembic_upgrade
):
    app = _build_app(
        managed_app_factory, monkeypatch, postgres_url, progress_enabled=True, ai_enabled=False
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _assert_health(c, ["progress"])

        assert (await c.get("/sync/v1/highlights")).status_code != 404

        # AI namespace entirely unmounted.
        ai = await c.get("/ai/v1/config", headers=_basic_header("alice"))
        assert ai.status_code == 404


async def test_ai_only_mode_excludes_progress(
    managed_app_factory, monkeypatch, postgres_url: str, alembic_upgrade
):
    app = _build_app(
        managed_app_factory, monkeypatch, postgres_url, progress_enabled=False, ai_enabled=True
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _assert_health(c, ["ai"])

        # Sync namespace unmounted.
        prog = await c.get("/sync/v1/progress", headers=_basic_header("alice"))
        assert prog.status_code == 404

        assert (await c.get("/sync/v1/highlights")).status_code == 404

        # Library namespace unmounted in AI-only mode.
        lib = await c.get("/library/v1/items", headers=_basic_header("alice"))
        assert lib.status_code == 404
        # PR9 stats endpoint also rides on the progress gate.
        stats = await c.get("/library/v1/stats", headers=_basic_header("alice"))
        assert stats.status_code == 404


async def test_neither_mode_only_mounts_health(
    managed_app_factory, monkeypatch, postgres_url: str, alembic_upgrade
):
    app = _build_app(
        managed_app_factory, monkeypatch, postgres_url, progress_enabled=False, ai_enabled=False
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _assert_health(c, [])

        r = await c.get("/readyz")
        assert r.status_code == 200

        # All mode-gated namespaces unmounted.
        assert (await c.get("/sync/v1/highlights")).status_code == 404
        prog = await c.get("/sync/v1/progress", headers=_basic_header("alice"))
        assert prog.status_code == 404
        lib = await c.get("/library/v1/items", headers=_basic_header("alice"))
        assert lib.status_code == 404
        stats = await c.get("/library/v1/stats", headers=_basic_header("alice"))
        assert stats.status_code == 404
        ai = await c.get("/ai/v1/config", headers=_basic_header("alice"))
        assert ai.status_code == 404
