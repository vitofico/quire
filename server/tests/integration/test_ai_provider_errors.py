"""Issue #102: a provider failure must reach the phone as a status and a
sentence, not as a bare 500.

Drives the real app through ``client_factory`` with the orchestrator's
``AIClient`` swapped for one backed by ``httpx.MockTransport``. The helpers
mirror ``test_ai_health_endpoint.py``; ``_install_fake_ai`` here also takes
an ``api_key`` so a test can prove the key never reaches the response.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import text

from quinio_server.core.ai.client import AIClient
from quinio_server.core.ai.health_state import AiHealthState
from quinio_server.core.ai.service import InsightOrchestrator, ProfileGenerationError
from quinio_server.db.models import Document, LibraryItem, Progress

pytestmark = pytest.mark.requires_ai

LOOKUP_BODY = {"identity": {"content_hash": "ch-err"}, "bundle": {"title": "X"}}


def _basic_header(user: str, password: str = "p") -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


def _chat_response(content: str) -> dict:
    return {
        "id": "x",
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }


def _install_fake_ai(
    app, *, fake_handler, api_key: str | None = None, profile_timeout_s: float = 90.0
) -> InsightOrchestrator:
    # ``profile_timeout_s`` defaults to the production default; a test that wants the
    # outer profile budget to fire passes a small one here and the matching
    # ``ai_profile_timeout_s`` to ``client_factory`` (the route reads settings for the text).
    ai = AIClient(
        base_url="http://fake/v1",
        api_key=api_key,
        model="test-model",
        transport=httpx.MockTransport(fake_handler),
    )

    class _NoOpRetriever:
        async def lookup_wikipedia(self, **kw):
            return []

        async def lookup_openlibrary(self, **kw):
            return []

    health: AiHealthState = app.state.ai_health
    orch = InsightOrchestrator(
        ai=ai,
        retriever_factory=lambda s: _NoOpRetriever(),
        sources_enabled=(),
        model_id="test-model",
        prompt_version="t1",
        max_concurrency=4,
        ai_timeout_s=5.0,
        profile_timeout_s=profile_timeout_s,
        health_state=health,
    )
    app.state.ai_orchestrator = orch
    return orch


async def _seed_finished_book(session, *, user_id: str, content_hash: str = "ch-fin") -> None:
    """The minimum reading history that gets ``/profile/refresh`` past its
    low-data short-circuit: one alive library item bridged (user_id +
    content_hash) to a document with a finished progress row. With
    ``finished_count == 0`` the route answers a stats-only payload and never
    calls the provider. Mirrors the ``_seed_*`` helpers in
    ``test_reader_profile.py``.
    """
    now = datetime.now(UTC)
    session.add(
        LibraryItem(
            user_id=user_id,
            metadata_id="m-fin",
            content_hash=content_hash,
            title="Foundation",
            authors=["Isaac Asimov"],
        )
    )
    doc = Document(user_id=user_id, metadata_id="m-fin", content_hash=content_hash)
    session.add(doc)
    await session.flush()
    session.add(
        Progress(
            document_pk=doc.pk,
            locator="{}",
            percent=1.0,
            client_updated_at=now,
            finished_at=now,
        )
    )
    await session.commit()


async def _opted_in_lookup(client_factory, app, *, fake_handler, api_key=None):
    async with client_factory(ai_enabled=True, ai_base_url="http://x", ai_model="m") as client:
        _install_fake_ai(app, fake_handler=fake_handler, api_key=api_key)
        await client.put(
            "/ai/v1/preferences", headers=_basic_header("alice"), json={"ai_enabled": True}
        )
        return await client.post(
            "/ai/v1/insights/lookup", headers=_basic_header("alice"), json=LOOKUP_BODY
        )


async def test_timeout_returns_504_with_structured_detail(client_factory, app, session):
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 504
    detail = r.json()["detail"]
    assert detail == {
        "code": "provider_timeout",
        # 120 is the QUINIO_SERVER_AI_TIMEOUT_S default the app was built with;
        # the fake orchestrator's 5.0 is not what the handler reports.
        "message": "The AI provider did not answer within 120 seconds.",
        "hint": "Raise QUINIO_SERVER_AI_TIMEOUT_S for slow local models, or pick a faster model.",
        "provider_status": None,
    }


async def test_timeout_message_quotes_the_limit_saved_on_the_status_page(
    client_factory, app, session
):
    # Issue #102, phase 3: the status page can change the limit while the
    # server runs, so the message must quote the value in force, not the
    # one the app was built with.
    await session.execute(
        text(
            "INSERT INTO server_settings (key, value, updated_by) "
            "VALUES ('ai_timeout_s', '300', 'alice')"
        )
    )
    await session.commit()

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    try:
        r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    finally:
        await session.execute(text("DELETE FROM server_settings"))
        await session.commit()
    assert r.status_code == 504
    assert r.json()["detail"]["message"] == "The AI provider did not answer within 300 seconds."


async def test_unreachable_returns_502(client_factory, app, session):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="overloaded")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert detail["code"] == "provider_unreachable"
    assert detail["message"] == "The server could not reach the AI provider."
    assert "QUINIO_SERVER_AI_BASE_URL" in detail["hint"]
    assert detail["provider_status"] is None
    assert "overloaded" not in r.text


async def test_connect_timeout_returns_502_unreachable(client_factory, app, session):
    """Issue #102, first failure: a firewall fails the 10 s connect phase.
    That is unreachability, and the hint must not send anyone to the timeout."""

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert detail["code"] == "provider_unreachable"
    assert "QUINIO_SERVER_AI_BASE_URL" in detail["hint"]
    assert "QUINIO_SERVER_AI_TIMEOUT_S" not in r.text


async def test_rejected_401_hints_api_key_and_never_echoes_it(client_factory, app, session):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key sk-secret-test")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler, api_key="sk-secret-test")
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert detail["code"] == "provider_rejected"
    assert detail["message"] == "The AI provider rejected the server's credentials."
    assert detail["hint"] == "Check QUINIO_SERVER_AI_API_KEY."
    assert detail["provider_status"] == 401
    assert "sk-secret-test" not in r.text


async def test_rejected_404_hints_model(client_factory, app, session):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="model not found")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert detail["message"] == "The AI provider does not know the configured model."
    # "m" is the ai_model the app was built with (see client_factory kwargs).
    assert detail["hint"] == "Check QUINIO_SERVER_AI_MODEL; for a local Ollama, run: ollama pull m"
    assert detail["provider_status"] == 404


async def test_unparseable_output_returns_502_invalid_output(client_factory, app, session):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_response("I am not JSON"))

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert detail["code"] == "provider_invalid_output"
    assert detail["message"] == (
        "The AI provider answered, but not in the structured format Quinio needs."
    )
    assert "gpt-oss:120b-cloud" in detail["hint"]


async def test_non_json_provider_body_returns_502_invalid_output(client_factory, app, session):
    """Issue #102: a reverse proxy, a captive portal or a plain web server can
    answer 200 with HTML in place of the provider. Parsing that body raised
    ``json.JSONDecodeError``, which is not a ``ProviderError``, so it escaped the
    exception handler and the route died with a raw 500. It is invalid output
    like any other unparseable answer, and the page's own bytes never reach the
    caller.
    """

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>upstream</html>")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "provider_invalid_output"
    assert "<html>" not in r.text


async def test_error_response_still_carries_request_id(client_factory, app, session):
    """The handler runs inside the middleware stack, so X-Request-ID survives."""

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 504
    assert r.headers.get("x-request-id")


@pytest.mark.requires_progress
async def test_profile_refresh_timeout_names_the_profile_variable(client_factory, app, session):
    """``/profile/refresh`` catches ``ProfileGenerationError`` before the
    exception handler can see the provider failure, so the route maps
    ``__cause__`` itself. Same body shape as the insight routes, but the hint
    must name the profile budget rather than the insight one.
    """

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    async with client_factory(ai_enabled=True, ai_base_url="http://x", ai_model="m") as client:
        _install_fake_ai(app, fake_handler=handler)
        await _seed_finished_book(session, user_id="alice")
        await client.put(
            "/ai/v1/preferences", headers=_basic_header("alice"), json={"ai_enabled": True}
        )
        r = await client.post("/ai/v1/profile/refresh", headers=_basic_header("alice"))

    assert r.status_code == 504, r.text
    assert r.json()["detail"] == {
        "code": "provider_timeout",
        # 90 is the QUINIO_SERVER_AI_PROFILE_TIMEOUT_S default; the insight
        # tests above see 120 from QUINIO_SERVER_AI_TIMEOUT_S.
        "message": "The AI provider did not answer within 90 seconds.",
        "hint": (
            "Raise QUINIO_SERVER_AI_PROFILE_TIMEOUT_S for slow local models, "
            "or pick a faster model."
        ),
        "provider_status": None,
    }


@pytest.mark.requires_progress
async def test_profile_refresh_outer_budget_timeout_is_a_504(client_factory, app, session):
    """``refresh_profile`` wraps the client call in ``asyncio.wait_for`` as a
    backstop against a provider that trickles bytes past the per-read timeout,
    so that budget can expire with no provider exception in flight.
    The cause is then a bare ``TimeoutError`` whose ``str()`` is empty, which
    used to leave ``502`` with ``detail: ""``: exactly the illegible failure
    issue #102 is about, and a contradiction of the documented 504.
    """

    async def handler(req: httpx.Request) -> httpx.Response:
        # Far past the backstop, which is 2 * 0.2 + 1.0 == 1.4 s: the wait
        # cancels this sleep, so the test still takes about 1.4 s.
        await asyncio.sleep(3.0)
        return httpx.Response(200, json=_chat_response("{}"))

    async with client_factory(
        ai_enabled=True, ai_base_url="http://x", ai_model="m", ai_profile_timeout_s=0.2
    ) as client:
        # The mock transport never sees httpx's own timeout, so the orchestrator's
        # outer ``wait_for`` is the deterministic winner.
        _install_fake_ai(app, fake_handler=handler, profile_timeout_s=0.2)
        await _seed_finished_book(session, user_id="alice")
        await client.put(
            "/ai/v1/preferences", headers=_basic_header("alice"), json={"ai_enabled": True}
        )
        r = await client.post("/ai/v1/profile/refresh", headers=_basic_header("alice"))

    assert r.status_code == 504, r.text
    assert r.json()["detail"] == {
        "code": "provider_timeout",
        # ceil(0.2) == 1; the sentence is built from the budget, not from the
        # exception, so a bare TimeoutError still names the right number.
        "message": "The AI provider did not answer within 1 seconds.",
        "hint": (
            "Raise QUINIO_SERVER_AI_PROFILE_TIMEOUT_S for slow local models, "
            "or pick a faster model."
        ),
        "provider_status": None,
    }


@pytest.mark.requires_progress
async def test_profile_refresh_retry_fits_inside_the_backstop(client_factory, app, session):
    """Issue #102: the client retries once on malformed output, each attempt
    bounded by the per-call budget, so the orchestrator's backstop has to leave
    room for both. When it did not, a model that answers fast but off-schema was
    reported as ``provider_timeout`` ("raise the timeout") instead of
    ``provider_invalid_output`` ("the model does not follow the schema"), and the
    operator was sent up the wrong ladder rung.
    """
    calls: list[int] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        await asyncio.sleep(0.3)
        # A well-formed envelope whose content is not JSON: the client's own
        # malformed-output retry path, not a transport or status failure.
        return httpx.Response(200, json=_chat_response("not json"))

    async with client_factory(
        ai_enabled=True, ai_base_url="http://x", ai_model="m", ai_profile_timeout_s=0.5
    ) as client:
        _install_fake_ai(app, fake_handler=handler, profile_timeout_s=0.5)
        await _seed_finished_book(session, user_id="alice")
        await client.put(
            "/ai/v1/preferences", headers=_basic_header("alice"), json={"ai_enabled": True}
        )
        r = await client.post("/ai/v1/profile/refresh", headers=_basic_header("alice"))

    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "provider_invalid_output"
    # Two attempts at 0.3 s each: they fit only because the backstop is wider
    # than the per-call budget.
    assert len(calls) == 2


@pytest.mark.requires_progress
async def test_profile_refresh_non_provider_failure_keeps_a_string_detail(
    client_factory, app, session, monkeypatch
):
    """``/profile/refresh`` only builds the structured body when the generation
    failure was caused by a provider error. Everything else (a bug in the
    profile builder, a database hiccup) keeps the plain string ``detail`` older
    clients already decode. Issue #102 deliberately left that path alone, so pin
    it: a compatibility contract with no test is a compatibility contract that
    breaks silently.
    """

    def handler(req: httpx.Request) -> httpx.Response:  # never called
        return httpx.Response(200, json=_chat_response("{}"))

    async def _fail(**kwargs):
        # No ``from``: ``__cause__`` is None, so the route cannot find a
        # ProviderError to describe.
        raise ProfileGenerationError("profile builder failed")

    async with client_factory(ai_enabled=True, ai_base_url="http://x", ai_model="m") as client:
        _install_fake_ai(app, fake_handler=handler)
        monkeypatch.setattr(app.state.ai_orchestrator, "refresh_profile", _fail)
        await client.put(
            "/ai/v1/preferences", headers=_basic_header("alice"), json={"ai_enabled": True}
        )
        r = await client.post("/ai/v1/profile/refresh", headers=_basic_header("alice"))

    assert r.status_code == 502, r.text
    assert r.json()["detail"] == "profile builder failed"


async def test_failed_generation_logs_the_operator_hint(client_factory, app, session, caplog):
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    with caplog.at_level(logging.WARNING, logger="quinio_server.core.ai.service"):
        r = await _opted_in_lookup(client_factory, app, fake_handler=handler)
    assert r.status_code == 504
    lines = [
        rec.getMessage() for rec in caplog.records if "event=ai.generate.error" in rec.getMessage()
    ]
    assert len(lines) == 1
    assert "error_class=ProviderTimeout" in lines[0]
    assert re.search(r" prompt_chars=\d+ hint=", lines[0])
    assert lines[0].endswith(
        "hint=Raise QUINIO_SERVER_AI_TIMEOUT_S for slow local models, or pick a faster model."
    )
