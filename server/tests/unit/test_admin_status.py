"""Unit tests for the admin status helpers (issue #102, phase 2)."""

from __future__ import annotations

import json
import re

import pytest

from quinio_server.api.admin import (
    MASK,
    SECRET_SETTINGS,
    UNPARSEABLE_URL,
    URL_SETTINGS,
    settings_view,
)
from quinio_server.api.admin_page import render_page
from quinio_server.config import Settings, admin_user_ids


def _rows(settings: Settings) -> dict[str, dict]:
    return {row["name"]: row for row in settings_view(settings)}


def test_admin_user_ids_lowercases_and_drops_blanks():
    assert admin_user_ids(Settings(admin_users=" Alice, ,bob ")) == {"alice", "bob"}
    assert admin_user_ids(Settings(admin_users="")) == frozenset()


def test_settings_view_masks_secrets_and_url_passwords():
    settings = Settings(
        ai_api_key="sk-live-123",
        ai_token_secrets={"k1": "s" * 32},
        database_url="postgresql+asyncpg://quinio:hunter2@db:5432/quinio",
        ai_base_url="http://user:p%40ss@ollama:11434/v1",
    )
    rows = _rows(settings)

    assert rows["QUINIO_SERVER_AI_API_KEY"]["value"] == MASK
    assert rows["QUINIO_SERVER_AI_TOKEN_SECRETS"]["value"] == MASK
    assert (
        rows["QUINIO_SERVER_DATABASE_URL"]["value"]
        == "postgresql+asyncpg://quinio:***@db:5432/quinio"
    )
    assert rows["QUINIO_SERVER_AI_BASE_URL"]["value"] == "http://user:***@ollama:11434/v1"
    dumped = json.dumps(settings_view(settings))
    for secret in ("sk-live-123", "s" * 32, "hunter2", "p%40ss"):
        assert secret not in dumped


def test_settings_view_masks_query_values_and_fragments():
    rows = _rows(
        Settings(
            ai_base_url="https://api.example/v1?key=AIzaSecret&region=eu#token=frag",
            database_url="postgresql+asyncpg://quinio@db/quinio?password=hunter2",
        )
    )

    assert (
        rows["QUINIO_SERVER_AI_BASE_URL"]["value"]
        == "https://api.example/v1?key=***&region=***#***"
    )
    assert rows["QUINIO_SERVER_DATABASE_URL"]["value"] == (
        "postgresql+asyncpg://quinio@db/quinio?password=***"
    )


def test_settings_view_hides_url_settings_it_cannot_parse():
    rows = _rows(
        Settings(
            ai_base_url="http://[broken",
            cwa_base_url="calibre:secret@cwa:8083",
            database_url="//quinio:hunter2@db/quinio",
        )
    )

    for name in ("AI_BASE_URL", "CWA_BASE_URL", "DATABASE_URL"):
        assert rows[f"QUINIO_SERVER_{name}"]["value"] == UNPARSEABLE_URL, name


def test_settings_view_masks_a_password_containing_an_at_sign():
    rows = _rows(Settings(database_url="postgresql+asyncpg://quinio:hun@ter2@db/quinio"))

    assert (
        rows["QUINIO_SERVER_DATABASE_URL"]["value"] == "postgresql+asyncpg://quinio:***@db/quinio"
    )


def test_settings_view_leaves_unset_secrets_null_and_plain_urls_alone():
    rows = _rows(Settings(ai_api_key=None, cwa_base_url="http://calibre-web:8083"))

    assert rows["QUINIO_SERVER_AI_API_KEY"]["value"] is None
    assert rows["QUINIO_SERVER_AI_TOKEN_SECRETS"]["value"] is None
    assert rows["QUINIO_SERVER_CWA_BASE_URL"]["value"] == "http://calibre-web:8083"


def test_settings_view_says_which_values_were_set():
    rows = _rows(Settings(ai_model="llama3.2"))

    assert rows["QUINIO_SERVER_AI_MODEL"] == {
        "name": "QUINIO_SERVER_AI_MODEL",
        "value": "llama3.2",
        "source": "set",
    }
    assert rows["QUINIO_SERVER_AI_TIMEOUT_S"]["source"] == "default"


def test_settings_view_lists_every_setting():
    names = [row["name"] for row in settings_view(Settings())]

    assert names == [f"QUINIO_SERVER_{name.upper()}" for name in Settings.model_fields]


def test_every_url_setting_is_masked():
    """A new ``*_url`` setting must be added to URL_SETTINGS."""
    urls = {name for name in Settings.model_fields if name.endswith("_url")}

    assert urls <= URL_SETTINGS, f"unmasked: {sorted(urls - URL_SETTINGS)}"


def test_every_secret_looking_setting_is_masked():
    """A new setting named like a secret must be added to SECRET_SETTINGS."""
    pattern = re.compile(r"key|secret|password")
    # The path of the key file, not the key: an operator needs to see it.
    not_secret = {"catalog_key_file"}
    looks_secret = {name for name in Settings.model_fields if pattern.search(name)} - not_secret

    assert looks_secret <= SECRET_SETTINGS, f"unmasked: {sorted(looks_secret - SECRET_SETTINGS)}"


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------


def _status(**overrides) -> dict:
    status = {
        "version": "abc123",
        "modes": ["progress", "ai"],
        "warnings": [],
        "ai": {
            "configured": True,
            "health": {
                "provider_reachable": None,
                "provider_last_checked_at": None,
                "model_id": None,
                "last_failure_at": None,
                "last_failure_class": None,
                "retrieval_sources": [
                    {"name": "wikipedia", "reachable": None, "last_checked_at": None}
                ],
            },
        },
        "migrations": {"applied": ["ai_007"], "required": ["ai_007"], "missing": []},
        "catalogs": {"key_source": "environment", "saved": 0},
        "settings": settings_view(Settings(ai_model="llama3.2", ai_base_url="http://o/v1")),
    }
    status.update(overrides)
    return status


def test_render_page_escapes_every_value():
    status = _status(warnings=["<script>alert(1)</script>"])
    status["settings"].append({"name": "X", "value": '"><img src=x>', "source": "set"})

    page = render_page(status)

    assert "<script>" not in page
    assert "<img" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_background_choice_is_independent_and_validated():
    artwork = render_page(_status())
    plain = render_page(_status(), background_style="plain")
    invalid = render_page(_status(), background_style='plain" onload="alert(1)')
    assert '<body data-background-style="artwork">' in artwork
    assert '<body data-background-style="plain">' in plain
    assert '<option value="plain" selected>Plain</option>' in plain
    assert '<body data-background-style="artwork">' in invalid
    assert "onload" not in invalid
    assert "<script" not in artwork


def test_background_preference_cookie_survives_page_actions():
    from starlette.requests import Request

    from quinio_server.api.admin import _page_response

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/quinio-admin",
            "scheme": "https",
            "query_string": b"background=plain",
            "headers": [],
            "server": ("example.org", 443),
        }
    )
    response = _page_response(request, _status())
    assert 'data-background-style="plain"' in response.body.decode()
    assert "quire_background_style=plain" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/quinio-admin/probe",
            "scheme": "https",
            "query_string": b"",
            "headers": [(b"cookie", b"quire_background_style=plain")],
            "server": ("example.org", 443),
        }
    )
    response = _page_response(request, _status())
    assert 'data-background-style="plain"' in response.body.decode()


def test_render_page_says_when_the_provider_was_never_checked():
    page = render_page(_status())

    assert "Not checked since the server started." in page
    assert 'action="/quinio-admin/probe"' in page
    assert "llama3.2" in page
    assert "waits up to 120 seconds" in page


def test_render_page_shows_a_successful_probe():
    probe = {"ok": True, "model": "llama3.2", "elapsed_ms": 812, "error": None}

    page = render_page(_status(), probe=probe)

    assert "The AI provider answered in 0.8 s." in page


def test_render_page_shows_a_failed_probe_with_its_hint():
    probe = {
        "ok": False,
        "model": "llama3.2",
        "elapsed_ms": 10004,
        "error": {
            "code": "provider_rejected",
            "message": "The AI provider does not know the configured model.",
            "hint": "Check QUINIO_SERVER_AI_MODEL; for a local Ollama, run: ollama pull llama3.2",
            "provider_status": 404,
        },
    }

    page = render_page(_status(), probe=probe)

    assert "The AI provider does not know the configured model." in page
    assert "ollama pull llama3.2" in page
    assert "Code provider_rejected, provider answered HTTP 404, after 10.0 s." in page


def test_render_page_flags_missing_migrations_and_disabled_ai():
    migrations = {"applied": ["0004"], "required": ["ai_007"], "missing": ["ai_007"]}

    page = render_page(_status(ai=None, migrations=migrations))

    assert "Migrations are behind: ai_007 not applied." in page
    assert "AI insights are switched off" in page


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("environment", "The key comes from <code>QUINIO_SERVER_CATALOG_KEYS</code>"),
        ("file", "Back that file up together with the database"),
        ("none", "Off: the server has no key"),
    ],
)
def test_render_page_says_where_the_catalog_key_comes_from(source, expected):
    page = render_page(_status(catalogs={"key_source": source, "saved": 3}))

    assert expected in page
    assert "Catalogs saved, all accounts together: 3" in page
    if source == "file":
        assert "<code>/var/lib/quire/catalog.key</code>" in page
